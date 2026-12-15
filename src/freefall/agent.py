"""Autonomous and Coach-mode perceive -> plan -> guardrail -> act/annotate agent loop."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from freefall.brain.base import (
    Action,
    AnnotationSpec,
    Brain,
    BrainMode,
    Observation,
    PlanTurn,
    StepRecord,
    snap_annotation_to_ax,
)
from freefall.client import FreefallClient
from freefall.fastpath import match_fast_path, split_leading_open_app
from freefall.guardrails import GuardrailDecision, evaluate_action
from freefall.protocol import AXElement, AXSnapshot, CapturedFrame, FreefallError, FreefallRPCError
from freefall.targets import capture_expectation, target_query

Context = tuple[CapturedFrame, AXSnapshot | None]
ConfirmCallback = Callable[[Action, GuardrailDecision], Awaitable[bool]]
YieldCallback = Callable[[str], Awaitable[bool]]
StepCallback = Callable[[int, PlanTurn, tuple[str, ...]], Awaitable[None] | None]
CoachWaitCallback = Callable[[PlanTurn, asyncio.Event], Awaitable[None]]
StatusCallback = Callable[[str], Awaitable[None] | None]


def dhash_hamming_distance(a: str, b: str) -> int:
    """Computes Hamming distance between two 64-bit hex `dHash` strings."""
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return 64


@dataclass(slots=True)
class AgentConfig:
    """Runtime settings for `FreefallAgent` (`coach` and `run` modes)."""

    max_steps: int = 15
    max_dimension: int = 1440
    jpeg_quality: float = 0.78
    history_window: int = 8
    settle_delay_s: float = 0.35
    follow: bool = False
    follow_poll_s: float = 0.75
    follow_settle_s: float = 0.45
    follow_dhash_threshold: int = 6
    max_consecutive_parse_errors: int = 3
    auto_approve: bool = False
    enable_fast_path: bool = True
    excluded_bundle_ids: tuple[str, ...] = ()
    trace_dir: Path | None = None
    # A terminal confirmation leaves the terminal frontmost. When set, reactivate the approved
    # app before dispatch; freefall-core still verifies window, focus and element. Voice
    # approval cancels on any app switch instead, so it leaves this off.
    restore_target_after_confirm: bool = False


@dataclass(frozen=True, slots=True)
class AgentResult:
    """Outcome summary returned after a `coach` or `run` session completes."""

    status: Literal["completed", "stopped", "declined", "max_steps"]
    mode: BrainMode
    steps: int
    summary: str
    history: tuple[StepRecord, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class ApprovedTarget:
    """Target bound before a voice task approval, for its first target-dependent fast-path action."""

    action: Action | None = None
    expect: dict[str, Any] | None = None
    refusal: str | None = None


@dataclass(frozen=True, slots=True)
class _Review:
    """Outcome of the Phase III-B review of one action."""

    outcome: Literal["proceed", "replan", "refused", "declined"]
    expect: dict[str, Any] | None = None
    reason: str = ""

    def summary(self, action: Action) -> str:
        if self.outcome == "declined":
            return f"Declined confirmation for {action.summary()}."
        return f"Did not ask to {action.summary()}: {self.reason}"


def _find_ax_element(ax_snapshot: AXSnapshot | None, element_id: int | None) -> AXElement | None:
    if ax_snapshot is None or element_id is None:
        return None
    for el in ax_snapshot.elements:
        if el.id == element_id:
            return el
    return None


def _describe_action(action: Action, ax_snapshot: AXSnapshot | None) -> str:
    """Formats an executed action for step history, enriching `ax_press` with its element label."""
    if action.kind == "ax_press" and action.element_id is not None:
        el = _find_ax_element(ax_snapshot, action.element_id)
        if el is not None:
            label = (el.display_label or "").replace("\n", " ").strip()
            if label:
                return f'ax_press(#{action.element_id} "{label[:40]}")'
    return action.summary()


class FreefallAgent:
    """Orchestrates `freefall-core`, a swappable `Brain`, and destructive-action guardrails."""

    def __init__(
        self,
        client: FreefallClient,
        brain: Brain,
        config: AgentConfig | None = None,
        *,
        on_confirm: ConfirmCallback | None = None,
        on_yield: YieldCallback | None = None,
        on_step: StepCallback | None = None,
        on_coach_wait: CoachWaitCallback | None = None,
        on_status: StatusCallback | None = None,
    ) -> None:
        self.client = client
        self.brain = brain
        self.config = config or AgentConfig()
        self.on_confirm = on_confirm
        self.on_yield = on_yield
        self.on_step = on_step
        self.on_coach_wait = on_coach_wait
        self.on_status = on_status
        self._approved_target: ApprovedTarget | None = None

        self._safety_state: str = "ready"
        self._safety_reason: str = ""
        self._yield_event = asyncio.Event()
        self._stop_event = asyncio.Event()

    async def coach(self, goal: str) -> AgentResult:
        """Zero-click collaborative mode: perceives screen + AX tree and draws HUD annotations."""
        return await self._execute_session(goal, mode="coach")

    async def run(self, goal: str) -> AgentResult:
        """Autonomous control mode: perceive -> plan/batch -> guardrail -> act -> verify."""
        return await self._execute_session(goal, mode="run")

    async def configure_capture(self) -> None:
        await self.client.configure_capture(
            max_dimension=self.config.max_dimension,
            jpeg_quality=self.config.jpeg_quality,
            excluded_bundle_ids=list(self.config.excluded_bundle_ids) or None,
        )

    async def coach_prefetched(
        self, goal: str, context: Context, conversation: tuple[tuple[str, str], ...] = ()
    ) -> AgentResult:
        """Continue an armed voice session without rearming Yield or Stop."""
        return await self._execute_session(goal, mode="coach", initial=context, conversation=conversation)

    async def bind_voice_command(self, goal: str) -> ApprovedTarget:
        """Bind the target a fast-path voice command will act on, before its task approval.

        The spoken task is approved once. Without this, a plain `type hello` is not risky, gets no
        second review, and would land on whatever is focused after approval. Commands planned by
        the VLM observe afresh after approval instead, and opening an app is an intentional target
        change, so neither is bound here.
        """
        fp = match_fast_path(goal) if self.config.enable_fast_path else None
        action = next((a for a in fp.actions if target_query(a) is not None), None) if fp else None
        if action is None:
            return ApprovedTarget()
        try:
            ax_snapshot = await self.client.ax_snapshot(max_elements=40)
        except FreefallError:
            ax_snapshot = None
        check = await capture_expectation(self.client, action, ax_snapshot)
        return ApprovedTarget(action=action, expect=check.expect, refusal=check.refusal)

    async def run_voice_command(self, goal: str, approved: ApprovedTarget | None = None) -> AgentResult:
        """Use fresh observations after approval. Never resume a yielded voice session.

        `approved` (from `bind_voice_command`) is verified on the fast-path action it was bound for.
        """
        if self.config.auto_approve or self.on_yield is not None:
            raise FreefallError("Voice commands cannot bypass confirmation or resume takeover.")
        if approved is not None and approved.refusal:
            return AgentResult(status="declined", mode="run", steps=0,
                               summary=f"Nothing was done: {approved.refusal}")
        self._approved_target = approved
        try:
            return await self._execute_session(goal, mode="run", rearm=False)
        finally:
            self._approved_target = None

    async def _execute_session(
        self, goal: str, *, mode: BrainMode, initial: Context | None = None,
        conversation: tuple[tuple[str, str], ...] = (), rearm: bool = True,
    ) -> AgentResult:
        self._safety_state = "ready"
        self._safety_reason = ""
        self._yield_event.clear()
        self._stop_event.clear()

        if initial is None:
            await self.configure_capture()

        watcher = asyncio.create_task(self._watch_safety_events(), name="freefall-agent-safety")
        keep_coach_annotations = False
        try:
            if mode == "coach":
                result = await self._run_coach_loop(goal, initial, conversation)
                keep_coach_annotations = (
                    not self.config.follow
                    and self.on_coach_wait is None
                    and not self._stop_event.is_set()
                    and self._safety_state != "stopped"
                )
                return result
            if rearm:
                await self.client.resume()
            elif (await self.client.safety_status()).state != "ready":
                return AgentResult("stopped", "run", 0, "Control paused.")
            return await self._run_autonomous_loop(goal)
        finally:
            watcher.cancel()
            try:
                await watcher
            except BaseException:
                pass

            async def _cleanup_overlay() -> None:
                try:
                    if not keep_coach_annotations:
                        await self.client.clear_annotations()
                    await self.client.set_overlay_mode("idle")
                except (FreefallError, OSError):
                    pass

            cleanup_task = asyncio.create_task(_cleanup_overlay())
            try:
                await asyncio.wait_for(asyncio.shield(cleanup_task), timeout=1.5)
            except BaseException:
                pass

    async def _watch_safety_events(self) -> None:
        try:
            async for evt in self.client.events():
                if evt.event == "safety.state_changed":
                    state = str(evt.data.get("state", "ready"))
                    reason = str(evt.data.get("reason", ""))
                    self._safety_state = state
                    self._safety_reason = reason
                    if state == "yielded":
                        self._yield_event.set()
                    elif state == "stopped":
                        self._stop_event.set()
                    elif state == "ready":
                        self._yield_event.clear()
        except asyncio.CancelledError:
            raise
        except (FreefallError, OSError):
            pass

    async def capture_context(self) -> tuple[CapturedFrame, AXSnapshot | None]:
        frame = await self.client.snapshot(include_image=True)
        try:
            ax_snapshot = await self.client.ax_snapshot(max_elements=150)
        except FreefallError:
            ax_snapshot = None
        return frame, ax_snapshot

    async def _notify_step(self, step: int, turn: PlanTurn, labels: tuple[str, ...]) -> None:
        if self.on_step is not None:
            res = self.on_step(step, turn, labels)
            if asyncio.iscoroutine(res):
                await res

    async def _notify_status(self, message: str) -> None:
        if self.on_status is not None:
            res = self.on_status(message)
            if asyncio.iscoroutine(res):
                await res

    def _write_trace(
        self,
        step: int,
        obs: Observation,
        turn: PlanTurn,
        executed_labels: tuple[str, ...],
    ) -> None:
        if self.config.trace_dir is None:
            return
        self.config.trace_dir.mkdir(parents=True, exist_ok=True)
        img_path = self.config.trace_dir / f"step_{step:03d}.jpg"
        json_path = self.config.trace_dir / f"step_{step:03d}.json"
        img_path.write_bytes(obs.frame.jpeg_bytes())
        ax = obs.ax_snapshot
        target_ids = {action.element_id for action in turn.actions if action.kind == "ax_press"}
        payload = {
            "step": step,
            "mode": obs.mode,
            "goal": obs.goal,
            "model_id": self.brain.model_id,
            "dhash": obs.frame.dhash,
            "stall_count": obs.stall_count,
            "ax_before": None if ax is None else {
                "bundle_id": ax.bundle_id,
                "truncated": ax.truncated,
                "elements": [
                    {
                        "id": el.id,
                        "role": el.role,
                        "frame": asdict(el.frame),
                        "focused": el.focused,
                        "enabled": el.enabled,
                        "pressable": "AXPress" in el.actions,
                    }
                    for el in ax.elements if el.focused or el.id in target_ids
                ],
            },
            "turn": {
                "explanation": turn.explanation,
                "done": turn.done,
                "summary": turn.summary,
                "risk": turn.risk,
                "latency_ms": round(turn.latency_ms, 2),
                "tokens_per_sec": turn.tokens_per_sec,
                "annotations": [asdict(a) for a in turn.annotations],
                "actions": [asdict(a) for a in turn.actions],
                "executed": list(executed_labels),
                "raw_text": turn.raw_text,
            },
        }
        json_path.write_text(json.dumps(payload, indent=2))

    async def _draw_annotations(
        self,
        annotations: tuple[AnnotationSpec, ...],
        ax_snapshot: AXSnapshot | None,
        *,
        default_ttl_ms: int | None,
        clear_first: bool,
    ) -> tuple[str, ...]:
        if clear_first:
            await self.client.clear_annotations()
        labels: list[str] = []
        for raw_spec in annotations:
            spec = snap_annotation_to_ax(raw_spec, ax_snapshot)
            ttl = spec.ttl_ms if spec.ttl_ms is not None else default_ttl_ms
            await self.client.annotate(
                spec.kind,
                x=spec.x,
                y=spec.y,
                width=spec.width,
                height=spec.height,
                radius=spec.radius,
                from_x=spec.from_x,
                from_y=spec.from_y,
                to_x=spec.to_x,
                to_y=spec.to_y,
                text=spec.text,
                color=spec.color or "amber",
                ttl_ms=ttl,
            )
            desc = f"{spec.kind}({spec.text})" if spec.text else spec.kind
            labels.append(desc)
        return tuple(labels)

    # ------------------------------------------------------------------
    # Coach Mode (Zero Clicks / Live Visual Guidance)
    # ------------------------------------------------------------------

    async def _run_coach_loop(
        self, goal: str, initial: Context | None, conversation: tuple[tuple[str, str], ...]
    ) -> AgentResult:
        if initial is None:
            await self.client.resume()
        elif (await self.client.safety_status()).state == "stopped":
            return AgentResult("stopped", "coach", 0, "Voice stopped.")
        await self.client.set_overlay_mode("coaching", message="freefall · Coach Mode · Esc×2 to clear")
        history: list[StepRecord] = []
        last_dhash: str | None = None
        consecutive_parse_errors = 0

        for step in range(1, self.config.max_steps + 1):
            if self._stop_event.is_set() or self._safety_state == "stopped":
                return AgentResult(
                    status="stopped",
                    mode="coach",
                    steps=len(history),
                    summary="Coaching stopped by user.",
                    history=tuple(history),
                )

            await self._notify_status("Capturing screen...")
            frame, ax_snapshot = initial if step == 1 and initial else await self.capture_context()
            last_dhash = frame.dhash
            obs = Observation(
                goal=goal,
                mode="coach",
                frame=frame,
                ax_snapshot=ax_snapshot,
                history=tuple(history[-self.config.history_window :]),
                stall_count=0,
                voice=initial is not None,
                conversation=conversation,
            )
            await self._notify_status(f"Thinking ({self.brain.model_id})...")
            turn = await self.brain.plan(obs)

            if self._stop_event.is_set() or self._safety_state == "stopped":
                return AgentResult(
                    status="stopped",
                    mode="coach",
                    steps=len(history),
                    summary="Coaching stopped by user.",
                    history=tuple(history),
                )

            # Coach mode default TTL: persistent if waiting/following, else 15s auto-expire.
            ttl = None if (self.config.follow or self.on_coach_wait is not None) else 15000
            drawn = await self._draw_annotations(
                turn.annotations,
                ax_snapshot,
                default_ttl_ms=ttl,
                clear_first=True,
            )
            self._write_trace(step, obs, turn, drawn)
            await self._notify_step(step, turn, drawn)

            history.append(
                StepRecord(
                    step=step,
                    mode="coach",
                    explanation=turn.explanation,
                    actions=drawn,
                    dhash_before=frame.dhash,
                    outcome="parse_error" if turn.parse_error else ("done" if turn.done else "guided"),
                )
            )

            consecutive_parse_errors = consecutive_parse_errors + 1 if turn.parse_error else 0
            if consecutive_parse_errors >= self.config.max_consecutive_parse_errors:
                return AgentResult(
                    status="stopped",
                    mode="coach",
                    steps=len(history),
                    summary=(
                        f"Aborted after {consecutive_parse_errors} consecutive invalid model outputs. "
                        "Try --profile balanced."
                    ),
                    history=tuple(history),
                )

            if turn.done:
                if not self.config.follow and self.on_coach_wait is not None:
                    await self.on_coach_wait(turn, self._stop_event)
                return AgentResult(
                    status="completed",
                    mode="coach",
                    steps=step,
                    summary=turn.summary or turn.explanation,
                    history=tuple(history),
                )

            if not self.config.follow:
                if self.on_coach_wait is not None:
                    await self.on_coach_wait(turn, self._stop_event)
                return AgentResult(
                    status="completed",
                    mode="coach",
                    steps=step,
                    summary=turn.summary or turn.explanation,
                    history=tuple(history),
                )

            # In --follow mode, print status first, settle briefly so terminal logs don't self-trigger,
            # then capture a fresh post-log baseline dHash before polling for user actions.
            await self._notify_status(
                "Watching for screen changes — switch apps or click (Esc×2 / Ctrl+C to stop)..."
            )
            if self.config.follow_settle_s > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.follow_settle_s)
                    break
                except asyncio.TimeoutError:
                    pass
            if self._stop_event.is_set() or self._safety_state == "stopped":
                break

            try:
                baseline_probe = await asyncio.wait_for(self.client.snapshot(include_image=False), timeout=4.0)
                baseline_dhash: str | None = baseline_probe.dhash
            except (asyncio.TimeoutError, FreefallError):
                baseline_dhash = last_dhash

            while not self._stop_event.is_set() and self._safety_state != "stopped":
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.follow_poll_s)
                    break
                except asyncio.TimeoutError:
                    pass
                if self._stop_event.is_set() or self._safety_state == "stopped":
                    break
                try:
                    probe = await asyncio.wait_for(self.client.snapshot(include_image=False), timeout=4.0)
                except (asyncio.TimeoutError, FreefallError):
                    continue
                if baseline_dhash is not None and dhash_hamming_distance(baseline_dhash, probe.dhash) >= self.config.follow_dhash_threshold:
                    break

        return AgentResult(
            status="stopped" if self._stop_event.is_set() else "max_steps",
            mode="coach",
            steps=len(history),
            summary="Reached maximum coaching steps.",
            history=tuple(history),
        )

    # ------------------------------------------------------------------
    # Autonomous Mode (Fast-Path + Perceive/Plan/Guardrail/Act Loop)
    # ------------------------------------------------------------------

    async def _run_autonomous_loop(self, goal: str) -> AgentResult:
        await self.client.set_overlay_mode("active")
        history: list[StepRecord] = []

        effective_goal = goal
        start_step = 1

        if self.config.enable_fast_path:
            fp = match_fast_path(goal)
            if fp is not None:
                return await self._execute_fast_path(fp, history)

            leading = split_leading_open_app(goal)
            if leading is not None:
                app_name, remaining_goal = leading
                open_action = Action(kind="open_app", app=app_name)
                try:
                    await self._dispatch_action(open_action)
                except FreefallRPCError:
                    # Fall back to full VLM planning if the leading phrase wasn't a valid macOS app.
                    pass
                else:
                    synth_turn = PlanTurn(
                        explanation=f"Opened {app_name} directly (fast-path).",
                        actions=(open_action,),
                        done=False,
                    )
                    await self._notify_step(1, synth_turn, (open_action.summary(),))
                    history.append(
                        StepRecord(
                            step=1,
                            mode="run",
                            explanation=f"Opened {app_name}.",
                            actions=(open_action.summary(),),
                            dhash_before="",
                            outcome="fast_path",
                        )
                    )
                    effective_goal = (
                        remaining_goal
                        if app_name.lower() in remaining_goal.lower()
                        else f"{remaining_goal} (in {app_name})"
                    )
                    start_step = 2

        last_dhash: str | None = None
        last_action_key: tuple[Any, ...] | None = None
        stall_count = 0
        consecutive_parse_errors = 0

        for step in range(start_step, self.config.max_steps + 1):
            if self._stop_event.is_set() or self._safety_state == "stopped":
                return AgentResult(
                    status="stopped",
                    mode="run",
                    steps=len(history),
                    summary="Stopped by user.",
                    history=tuple(history),
                )

            if self._yield_event.is_set() or self._safety_state == "yielded":
                resumed = await self._handle_yield()
                if not resumed:
                    return AgentResult(
                        status="stopped",
                        mode="run",
                        steps=len(history),
                        summary="Stopped after human takeover.",
                        history=tuple(history),
                    )

            await self._notify_status("Capturing screen...")
            frame, ax_snapshot = await self.capture_context()
            if last_dhash is not None and dhash_hamming_distance(last_dhash, frame.dhash) <= 1:
                stall_count += 1
            else:
                stall_count = 0
            last_dhash = frame.dhash

            obs = Observation(
                goal=effective_goal,
                mode="run",
                frame=frame,
                ax_snapshot=ax_snapshot,
                history=tuple(history[-self.config.history_window :]),
                stall_count=stall_count,
            )
            await self._notify_status(f"Thinking ({self.brain.model_id})...")
            turn = await self.brain.plan(obs)

            if self._stop_event.is_set() or self._safety_state == "stopped":
                return AgentResult(
                    status="stopped",
                    mode="run",
                    steps=len(history),
                    summary="Stopped by user.",
                    history=tuple(history),
                )

            if turn.annotations:
                await self._draw_annotations(
                    turn.annotations,
                    ax_snapshot,
                    default_ttl_ms=1500,
                    clear_first=False,
                )

            if turn.done and not turn.actions:
                self._write_trace(step, obs, turn, ())
                await self._notify_step(step, turn, ())
                history.append(
                    StepRecord(
                        step=step,
                        mode="run",
                        explanation=turn.explanation,
                        actions=(),
                        dhash_before=frame.dhash,
                        outcome="done",
                    )
                )
                return AgentResult(
                    status="completed",
                    mode="run",
                    steps=step,
                    summary=turn.summary or turn.explanation,
                    history=tuple(history),
                )

            executed: list[str] = []
            batch_outcome = "ok"

            for idx, action in enumerate(turn.actions):
                if self._stop_event.is_set() or self._safety_state == "stopped":
                    return AgentResult(
                        status="stopped",
                        mode="run",
                        steps=len(history),
                        summary="Stopped by user.",
                        history=tuple(history),
                    )

                if self._yield_event.is_set() or self._safety_state == "yielded":
                    batch_outcome = "yielded"
                    break

                # Suppress identical consecutive actions when screen didn't change.
                act_key = action.dedup_key()
                if last_action_key is not None and act_key == last_action_key and stall_count >= 1:
                    executed.append(f"skipped-duplicate:{action.summary()}")
                    continue

                decision = await evaluate_action(
                    action,
                    turn_risk=turn.risk,
                    ax_snapshot=ax_snapshot,
                    client=self.client,
                )
                try:
                    review = await self._review(action, decision, ax_snapshot)
                except FreefallRPCError as exc:
                    if exc.is_stopped:
                        return AgentResult(
                            status="stopped",
                            mode="run",
                            steps=len(history),
                            summary="Stopped by user.",
                            history=tuple(history),
                        )
                    if not exc.is_yielded:
                        raise
                    self._safety_state = "yielded"
                    self._yield_event.set()
                    batch_outcome = "yielded"
                    break
                if review.outcome == "replan":
                    # Nothing has been approved: drop the rest of this batch and plan again.
                    executed.append(f"stale-plan:{action.summary()}")
                    batch_outcome = "target_changed"
                    break
                if review.outcome != "proceed":
                    executed.append(f"{review.outcome}:{action.summary()}")
                    self._write_trace(step, obs, turn, tuple(executed))
                    return AgentResult(
                        status="declined",
                        mode="run",
                        steps=len(history),
                        summary=review.summary(action),
                        history=tuple(history),
                    )

                try:
                    executed.append(await self._dispatch_reviewed(action, review.expect, ax_snapshot))
                    last_action_key = act_key

                    if (
                        idx + 1 < len(turn.actions)
                        and action.kind in ("click", "double_click", "ax_press", "key")
                        and self.config.settle_delay_s > 0
                    ):
                        await asyncio.sleep(0.15)
                except FreefallRPCError as exc:
                    if exc.is_yielded:
                        self._safety_state = "yielded"
                        self._yield_event.set()
                        batch_outcome = "yielded"
                        break
                    if exc.is_stopped:
                        return AgentResult(
                            status="stopped",
                            mode="run",
                            steps=len(history),
                            summary="Stopped by user.",
                            history=tuple(history),
                        )
                    if exc.is_target_error:
                        executed.append(f"refused-stale-target:{action.summary()}")
                        self._write_trace(step, obs, turn, tuple(executed))
                        return AgentResult(
                            status="declined",
                            mode="run",
                            steps=len(history),
                            summary=f"Nothing was done because the approved target changed: {exc.message}",
                            history=tuple(history),
                        )
                    executed.append(f"error:{action.summary()}({exc.code})")
                    batch_outcome = exc.code
                    break

            executed_tuple = tuple(executed)
            if turn.parse_error and batch_outcome == "ok":
                batch_outcome = "parse_error"
            self._write_trace(step, obs, turn, executed_tuple)
            await self._notify_step(step, turn, executed_tuple)

            await asyncio.sleep(self.config.settle_delay_s)
            try:
                post_frame = await self.client.snapshot(include_image=False)
                dhash_after = post_frame.dhash
            except FreefallError:
                dhash_after = None

            history.append(
                StepRecord(
                    step=step,
                    mode="run",
                    explanation=turn.explanation,
                    actions=executed_tuple,
                    dhash_before=frame.dhash,
                    dhash_after=dhash_after,
                    outcome=batch_outcome,
                )
            )

            consecutive_parse_errors = consecutive_parse_errors + 1 if turn.parse_error else 0
            if consecutive_parse_errors >= self.config.max_consecutive_parse_errors:
                return AgentResult(
                    status="stopped",
                    mode="run",
                    steps=len(history),
                    summary=(
                        f"Aborted after {consecutive_parse_errors} consecutive invalid model outputs. "
                        "Try --profile balanced or --trace-dir to inspect."
                    ),
                    history=tuple(history),
                )

            if turn.done and batch_outcome == "ok":
                return AgentResult(
                    status="completed",
                    mode="run",
                    steps=step,
                    summary=turn.summary or turn.explanation,
                    history=tuple(history),
                )

        return AgentResult(
            status="max_steps",
            mode="run",
            steps=len(history),
            summary=f"Reached max steps ({self.config.max_steps}) before completion.",
            history=tuple(history),
        )

    async def _execute_fast_path(self, fp: Any, history: list[StepRecord]) -> AgentResult:
        if fp.shell_open_app:
            try:
                await self._dispatch_action(Action(kind="open_app", app=fp.shell_open_app))
            except FreefallRPCError as exc:
                return AgentResult(status="stopped", mode="run", steps=1, summary=exc.message)
            turn = PlanTurn(explanation=fp.explanation, done=True, summary=f"Opened {fp.shell_open_app}.")
            await self._notify_step(1, turn, (f"open({fp.shell_open_app})",))
            return AgentResult(
                status="completed",
                mode="run",
                steps=1,
                summary=turn.summary or fp.explanation,
                history=(
                    StepRecord(
                        step=1,
                        mode="run",
                        explanation=fp.explanation,
                        actions=(f"open({fp.shell_open_app})",),
                        dhash_before="",
                        outcome="fast_path",
                    ),
                ),
            )

        try:
            ax_snapshot = await self.client.ax_snapshot(max_elements=40)
        except FreefallError:
            ax_snapshot = None

        labels: list[str] = []
        for action in fp.actions:
            decision = await evaluate_action(action, turn_risk="low", ax_snapshot=ax_snapshot, client=self.client)
            try:
                # Carry the task approval's binding to the action it was taken for.
                approved, self._approved_target = self._approved_target, None
                carried = approved.expect if approved is not None and approved.action == action else None
                review = await self._review(action, decision, ax_snapshot, approved=carried)
                if review.outcome != "proceed":
                    # No planner to fall back on: any refusal ends the fast path.
                    return AgentResult(status="declined", mode="run", steps=0, summary=review.summary(action))
                labels.append(await self._dispatch_reviewed(action, review.expect, ax_snapshot))
            except FreefallRPCError as exc:
                if exc.is_stopped or exc.is_yielded:
                    return AgentResult(status="stopped", mode="run", steps=0, summary=exc.message)
                if exc.is_target_error:
                    return AgentResult(
                        status="declined",
                        mode="run",
                        steps=0,
                        summary=f"Nothing was done because the approved target changed: {exc.message}",
                    )
                raise

        turn = PlanTurn(explanation=fp.explanation, actions=fp.actions, done=True, summary=fp.explanation)
        await self._notify_step(1, turn, tuple(labels))
        return AgentResult(
            status="completed",
            mode="run",
            steps=1,
            summary=fp.explanation,
            history=(
                StepRecord(
                    step=1,
                    mode="run",
                    explanation=fp.explanation,
                    actions=tuple(labels),
                    dhash_before="",
                    outcome="fast_path",
                ),
            ),
        )

    async def _handle_yield(self) -> bool:
        if self.on_yield is None:
            return False
        resume = await self.on_yield(self._safety_reason or "human_takeover")
        if not resume or self._stop_event.is_set() or self._safety_state == "stopped":
            return False
        await self.client.resume()
        self._safety_state = "ready"
        self._yield_event.clear()
        await self.client.set_overlay_mode("active")
        return True

    async def _review(
        self, action: Action, decision: GuardrailDecision, ax_snapshot: AXSnapshot | None,
        approved: dict[str, Any] | None = None,
    ) -> _Review:
        """Phase III-B review shared by the VLM loop and the fast path.

        Bind the target on screen now, then ask. Unconfirmed and auto-approved actions proceed
        with `approved` (a binding from an earlier approval of this action) or unbound. A second
        approval binds only if the target is still the one `approved` covers. Yield and Stop
        errors propagate to the caller.
        """
        if not decision.requires_confirmation or self.config.auto_approve:
            return _Review("proceed", expect=approved)
        same_as = approved["target"]["token"] if approved else None
        check = await capture_expectation(self.client, action, ax_snapshot, same_as=same_as)
        if check.refusal:
            return _Review("replan" if check.replan else "refused", reason=check.refusal)
        if not await self._confirm_action(action, decision):
            return _Review("declined")
        return _Review("proceed", expect=check.expect)

    async def _dispatch_reviewed(
        self, action: Action, expect: dict[str, Any] | None, ax_snapshot: AXSnapshot | None
    ) -> str:
        """Dispatch one action, with the AXPress click fallbacks, and return its trace label.

        Every path sends the same `expect`; freefall-core then checks the element actually under
        the fallback click against the approved element, not just the cached id.
        """
        if expect is not None and self.config.restore_target_after_confirm:
            await self._restore_target_app(expect)
        elem = _find_ax_element(ax_snapshot, action.element_id) if action.kind == "ax_press" else None
        clickable = elem is not None and elem.frame.width > 0 and elem.frame.height > 0
        if action.kind == "ax_press" and clickable and "AXPress" not in elem.actions:
            await self._dispatch_action(Action(kind="click", x=elem.frame.center_x, y=elem.frame.center_y), expect=expect)
            label = (elem.display_label or "").replace("\n", " ").strip()
            return f'click(#{elem.id} "{label[:40]}")' if label else f"click(#{elem.id})"
        try:
            await self._dispatch_action(action, expect=expect)
            return _describe_action(action, ax_snapshot)
        except FreefallRPCError as exc:
            if exc.code == "AX_FAILED" and action.kind == "ax_press" and clickable:
                await self.client.click(elem.frame.center_x, elem.frame.center_y, **_expect_kwargs(expect))
                return f"click-fallback(#{elem.id})"
            raise

    async def _restore_target_app(self, expect: dict[str, Any]) -> None:
        """Reactivate the approved app after a terminal confirmation took focus.

        This only changes which app is in front. freefall-core still refuses the action unless
        the window, document, focused control and element match what was reviewed.
        """
        pid = expect.get("target", {}).get("pid")
        if not isinstance(pid, int) or not hasattr(self.client, "app_activate"):
            return
        try:
            current = await self.client.ax_target()
        except FreefallRPCError as exc:
            if exc.is_yielded or exc.is_stopped:
                raise
            return
        except (FreefallError, OSError):
            return
        if current.get("pid") != pid:
            await self.client.app_activate(pid)
            await asyncio.sleep(0.3)

    async def _confirm_action(self, action: Action, decision: GuardrailDecision) -> bool:
        if self.on_confirm is None:
            return False
        return await self.on_confirm(action, decision)

    async def _open_application(self, app_name: str) -> None:
        if hasattr(self.client, "open_app"):
            try:
                await self.client.open_app(app_name)
                await asyncio.sleep(0.25)
                return
            except FreefallRPCError as exc:
                if exc.code != "UNKNOWN_METHOD":
                    raise

        proc = await asyncio.create_subprocess_exec(
            "open",
            "-a",
            app_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            msg = stderr.decode("utf-8", errors="replace").strip() or f"Failed to open {app_name}"
            raise FreefallRPCError("INPUT_FAILED", msg)
        await asyncio.sleep(0.6)

    async def _dispatch_action(self, action: Action, *, expect: dict[str, Any] | None = None) -> None:
        kw = _expect_kwargs(expect)
        if action.kind == "open_app":
            if not action.app:
                raise FreefallRPCError("INVALID_PARAMS", "open_app requires app name.")
            await self._open_application(action.app)
            return
        if action.kind == "click":
            if action.x is None or action.y is None:
                raise FreefallRPCError("INVALID_PARAMS", "click requires x and y coordinates.")
            await self.client.click(action.x, action.y, modifiers=list(action.modifiers) or None, **kw)
        elif action.kind == "double_click":
            if action.x is None or action.y is None:
                raise FreefallRPCError("INVALID_PARAMS", "double_click requires x and y coordinates.")
            await self.client.click(action.x, action.y, clicks=2, modifiers=list(action.modifiers) or None, **kw)
        elif action.kind == "right_click":
            if action.x is None or action.y is None:
                raise FreefallRPCError("INVALID_PARAMS", "right_click requires x and y coordinates.")
            await self.client.click(
                action.x, action.y, button="right", modifiers=list(action.modifiers) or None, **kw
            )
        elif action.kind == "move":
            if action.x is None or action.y is None:
                raise FreefallRPCError("INVALID_PARAMS", "move requires x and y coordinates.")
            await self.client.move(action.x, action.y)
        elif action.kind == "drag":
            if None in (action.from_x, action.from_y, action.to_x, action.to_y):
                raise FreefallRPCError("INVALID_PARAMS", "drag requires from_x, from_y, to_x, to_y.")
            await self.client.drag(
                float(action.from_x),
                float(action.from_y),
                float(action.to_x),
                float(action.to_y),
                duration_ms=action.duration_ms,
                **kw,
            )
        elif action.kind == "scroll":
            await self.client.scroll(
                delta_x=action.delta_x,
                delta_y=action.delta_y,
                x=action.x,
                y=action.y,
                **kw,
            )
        elif action.kind == "type":
            if action.text is None:
                raise FreefallRPCError("INVALID_PARAMS", "type requires text.")
            await self.client.type_text(action.text, **kw)
        elif action.kind == "key":
            if not action.key:
                raise FreefallRPCError("INVALID_PARAMS", "key requires key name.")
            await self.client.press_key(action.key, modifiers=list(action.modifiers) or None, **kw)
        elif action.kind == "ax_press":
            if action.element_id is None:
                raise FreefallRPCError("INVALID_PARAMS", "ax_press requires element_id.")
            await self.client.ax_press(action.element_id, **kw)
        elif action.kind == "wait":
            await asyncio.sleep(action.wait_ms / 1000.0)


def _expect_kwargs(expect: dict[str, Any] | None) -> dict[str, Any]:
    """Only confirmed actions carry an expectation; others keep the original client call."""
    return {"expect": expect} if expect is not None else {}
