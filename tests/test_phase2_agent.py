"""Unit and live freefall-core integration tests for Phase 2 (Brain, guardrails, fast-path, agent, CLI)."""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from freefall.agent import AgentConfig, FreefallAgent, dhash_hamming_distance
from freefall.brain import (
    Action,
    AnnotationSpec,
    MockBrain,
    Observation,
    PlanTurn,
    StepRecord,
    build_messages,
    logical_to_norm1000,
    norm1000_to_logical,
    parse_plan_turn,
    resolve_model_id,
    snap_annotation_to_ax,
)
from freefall.brain.prompts import _COACH_SYSTEM_PROMPT, _RUN_SYSTEM_PROMPT
from freefall.cli import _wait_for_enter_or_stop, app
from freefall.client import FreefallClient
from freefall.fastpath import match_fast_path, split_leading_open_app
from freefall.guardrails import evaluate_action
from freefall.protocol import (
    AXElement,
    AXRect,
    AXSnapshot,
    CapturedFrame,
    DisplayGeometry,
    FreefallRPCError,
)


def _sample_geometry(*, origin_x: float = 0.0, origin_y: float = 0.0) -> DisplayGeometry:
    return DisplayGeometry(
        display_id=1,
        origin_x=origin_x,
        origin_y=origin_y,
        width=1500.0,
        height=1000.0,
        scale_factor=2.0,
        capture_width=1440,
        capture_height=960,
        primary_display_height=1000.0,
    )


def _sample_frame(*, dhash: str = "0000000000000000", origin_x: float = 0.0) -> CapturedFrame:
    return CapturedFrame(
        frame_id=1,
        timestamp=1700000000.0,
        dhash=dhash,
        hamming_distance=64,
        byte_count=12,
        jpeg_base64="ZmFrZS1qcGVn",
        geometry=_sample_geometry(origin_x=origin_x),
    )


def _sample_ax(
    *,
    app_name: str = "Notes",
    bundle_id: str | None = "com.apple.Notes",
    elements: tuple[AXElement, ...] | None = None,
) -> AXSnapshot:
    if elements is None:
        elements = (
            AXElement(
                id=1,
                role="AXButton",
                subrole=None,
                title="Save",
                description=None,
                value=None,
                frame=AXRect(x=100.0, y=200.0, width=80.0, height=30.0),
                enabled=True,
                focused=False,
                actions=("AXPress",),
            ),
            AXElement(
                id=2,
                role="AXButton",
                subrole=None,
                title="Delete Note",
                description=None,
                value=None,
                frame=AXRect(x=300.0, y=200.0, width=100.0, height=30.0),
                enabled=True,
                focused=False,
                actions=("AXPress",),
            ),
        )
    return AXSnapshot(
        app_name=app_name,
        bundle_id=bundle_id,
        pid=4242,
        window_title="Main",
        window_frame=AXRect(x=0.0, y=0.0, width=1200.0, height=800.0),
        elements=elements,
        truncated=False,
    )


def _temp_socket_path(prefix: str = "ff-p2") -> Path:
    return Path(f"/tmp/{prefix}-{secrets.token_hex(4)}.sock")


# ----------------------------------------------------------------------
# 1. Coordinates & Profiles
# ----------------------------------------------------------------------


def test_norm1000_coordinate_conversions_and_clamping() -> None:
    geom_primary = _sample_geometry(origin_x=0.0, origin_y=0.0)
    assert norm1000_to_logical(500, 250, geom_primary) == (750.0, 250.0)
    assert norm1000_to_logical(-50, 1500, geom_primary) == (0.0, 1000.0)
    assert logical_to_norm1000(750.0, 250.0, geom_primary) == (500, 250)

    geom_secondary = _sample_geometry(origin_x=1512.0, origin_y=100.0)
    lx, ly = norm1000_to_logical(500, 500, geom_secondary)
    assert lx == 1512.0 + 750.0
    assert ly == 100.0 + 500.0
    assert logical_to_norm1000(lx, ly, geom_secondary) == (500, 500)


def test_model_profile_resolution() -> None:
    assert "Qwen3-VL-2B" in resolve_model_id(profile="fast")
    assert "Qwen4-35B-A3B" in resolve_model_id(profile="smart")
    assert resolve_model_id(model="custom/repo", profile="smart") == "custom/repo"
    with pytest.raises(ValueError):
        resolve_model_id(profile="nonexistent")


# ----------------------------------------------------------------------
# 2. Plan Turn Parsing & Coach Mode Invariant
# ----------------------------------------------------------------------


def test_parse_plan_turn_variants_and_coach_safety() -> None:
    geom = _sample_geometry()
    ax = _sample_ax()

    # Plain JSON + norm1000 conversion + element_id click resolution
    raw_plain = """{
        "explanation": "Press Save and click at center.",
        "actions": [
            {"type": "ax_press", "element_id": 1},
            {"type": "click", "element_id": 1},
            {"type": "click", "x": 500, "y": 500},
            {"type": "type", "text": "hello"},
            {"type": "wait", "wait_ms": 200}
        ],
        "annotations": [{"type": "circle", "x": 500, "y": 500, "color": "cyan"}],
        "risk": "low",
        "done": false
    }"""
    turn = parse_plan_turn(raw_plain, geometry=geom, ax_snapshot=ax, mode="run", coord_space="norm1000")
    assert len(turn.actions) == 4  # capped at MAX_ACTIONS_PER_TURN = 4
    assert turn.actions[0].kind == "ax_press" and turn.actions[0].element_id == 1
    assert turn.actions[1].x == 140.0 and turn.actions[1].y == 215.0  # center of element #1
    assert turn.actions[2].x == 750.0 and turn.actions[2].y == 500.0
    assert len(turn.annotations) == 1

    # <think> stripping + fenced JSON
    raw_fenced = """<think>Let me analyze the screen carefully...</think>
```json
{
  "explanation": "Click the Save button.",
  "actions": [{"type": "click", "x": 200, "y": 400}],
  "annotations": [{"type": "circle", "x": 100, "y": 200, "text": "Save"}],
  "done": true,
  "summary": "Guided user."
}
```"""
    coach_turn = parse_plan_turn(raw_fenced, geometry=geom, ax_snapshot=ax, mode="coach", coord_space="norm1000")
    assert coach_turn.actions == ()  # Coach mode NEVER emits executable actions
    assert len(coach_turn.annotations) == 1
    assert coach_turn.done is True
    assert coach_turn.explanation == "Click the Save button."

    # Truncated / malformed JSON fallback sets parse_error=True and never leaks raw JSON into explanation
    truncated = '{"explanation": "The goal is to open Notes and click'
    bad_turn = parse_plan_turn(truncated, geometry=geom, mode="run")
    assert bad_turn.actions == ()
    assert bad_turn.done is False
    assert bad_turn.parse_error is True
    assert "{" not in bad_turn.explanation
    assert bad_turn.raw_text == truncated

    # open_app action parsing + strict shell-safe validation + hallucinated ax_press ID dropped
    open_turn = parse_plan_turn(
        '{"actions": [{"type": "open_app", "app": "Notes"}, {"type": "open_app", "app": "Notes; rm -rf /"}, {"type": "ax_press", "element_id": 999}], "done": false, "explanation": "Open Notes"}',
        geometry=geom,
        ax_snapshot=ax,
        mode="run",
    )
    assert open_turn.parse_error is False
    assert len(open_turn.actions) == 1
    assert open_turn.actions[0].kind == "open_app"
    assert open_turn.actions[0].app == "Notes"
    assert open_turn.actions[0].summary() == "open_app(Notes)"


def test_prompts_have_no_fake_examples_and_add_parse_error_hint() -> None:
    assert "Click here" not in _COACH_SYSTEM_PROMPT
    assert '"element_id": 4' not in _COACH_SYSTEM_PROMPT
    assert '"element_id": 4' not in _RUN_SYSTEM_PROMPT
    assert "TYPE TEXT:" in _RUN_SYSTEM_PROMPT
    assert "DO NOT REPEAT:" in _RUN_SYSTEM_PROMPT

    obs = Observation(
        goal="open Notes",
        mode="run",
        frame=_sample_frame(),
        history=(
            StepRecord(
                step=1,
                mode="run",
                explanation="Model output was truncated or not valid JSON.",
                actions=(),
                dhash_before="0000000000000000",
                outcome="parse_error",
            ),
        ),
    )
    _, user_prompt = build_messages(obs)
    assert "truncated/invalid JSON" in user_prompt

    # Prompt formatting uses id=<n> (no #1 prefix) and single Frontmost App header
    ax = _sample_ax()
    obs_ax = Observation(goal="click Save", mode="run", frame=_sample_frame(), ax_snapshot=ax)
    _, ax_user_prompt = build_messages(obs_ax)
    assert 'id=1 Button "Save"' in ax_user_prompt
    assert '#1 Button "Save"' not in ax_user_prompt
    assert ax_user_prompt.count("Frontmost App:") == 1


def test_focused_editor_survives_prompt_limit() -> None:
    button, other = _sample_ax().elements
    editor = replace(other, role="AXTextArea", focused=True, title="Body", actions=())
    obs = Observation(
        goal="write hello", mode="run", frame=_sample_frame(),
        ax_snapshot=_sample_ax(elements=(button, editor)),
    )
    _, prompt = build_messages(obs, max_ax_elements=1)
    assert 'id=2 TextArea "Body"' in prompt and "(focused)" in prompt
    assert "id=1 " not in prompt


def test_parse_plan_turn_json_repair_and_annotation_validation() -> None:
    geom = _sample_geometry()
    ax = _sample_ax()

    # Repair unquoted #id AND missing outer closing brace without falling back to inner object
    glitched = '{"actions": [{"type": "ax_press", "element_id": #1}]'
    repaired_turn = parse_plan_turn(glitched, geometry=geom, ax_snapshot=ax, mode="run")
    assert repaired_turn.parse_error is False
    assert len(repaired_turn.actions) == 1
    assert repaired_turn.actions[0].kind == "ax_press"
    assert repaired_turn.actions[0].element_id == 1

    # String "#1" element_id in coach mode snaps to AX element #1
    coach_hash_turn = parse_plan_turn(
        '{"annotations": [{"type": "circle", "x": 10, "y": 10, "element_id": "#1", "text": "Save"}], "done": false}',
        geometry=geom,
        ax_snapshot=ax,
        mode="coach",
    )
    assert coach_hash_turn.parse_error is False
    assert len(coach_hash_turn.annotations) == 1
    assert coach_hash_turn.annotations[0].element_id == 1

    # Coordinate-less annotations without valid element_id are dropped cleanly
    empty_ann_turn = parse_plan_turn(
        '{"annotations": [{"type": "label", "text": "No Coords"}, {"type": "circle", "text": "No Coords"}, {"type": "highlight", "x": 10, "y": 20}, {"type": "arrow", "from_x": 10, "from_y": 20}], "done": false}',
        geometry=geom,
        ax_snapshot=ax,
        mode="coach",
    )
    assert empty_ann_turn.parse_error is False
    assert empty_ann_turn.annotations == ()


# ----------------------------------------------------------------------
# 3. Coach Annotation AX Snapping
# ----------------------------------------------------------------------


def test_snap_annotation_to_ax() -> None:
    ax = _sample_ax()

    # Snap by explicit element_id
    by_id = AnnotationSpec(kind="highlight", x=10, y=10, width=10, height=10, element_id=1, text="Save")
    snapped_id = snap_annotation_to_ax(by_id, ax)
    assert snapped_id.x == 100.0 and snapped_id.y == 200.0
    assert snapped_id.width == 80.0 and snapped_id.height == 30.0

    # Snap by proximity within 16 px margin of Delete Note (300..400, 200..230)
    near_btn = AnnotationSpec(kind="circle", x=310.0, y=240.0, text="Delete")
    snapped_near = snap_annotation_to_ax(near_btn, ax, max_margin_px=16.0)
    assert snapped_near.x == 350.0 and snapped_near.y == 215.0
    assert snapped_near.element_id == 2

    # Far point should NOT snap
    far_pt = AnnotationSpec(kind="circle", x=900.0, y=900.0, radius=30.0)
    unsnapped = snap_annotation_to_ax(far_pt, ax)
    assert unsnapped.x == 900.0 and unsnapped.y == 900.0


# ----------------------------------------------------------------------
# 4. Three-Layer Guardrails
# ----------------------------------------------------------------------


async def test_guardrails_all_three_layers() -> None:
    ax = _sample_ax()

    # Layer 1: Model risk flag
    dec_model = await evaluate_action(Action(kind="click", x=10, y=10), turn_risk="confirm", ax_snapshot=ax)
    assert dec_model.requires_confirmation is True

    # Layer 2a: AX press on destructive element ("Delete Note") vs safe ("Save")
    dec_del = await evaluate_action(Action(kind="ax_press", element_id=2), ax_snapshot=ax)
    assert dec_del.requires_confirmation is True
    assert dec_del.target_label == "Delete Note"

    dec_safe = await evaluate_action(Action(kind="ax_press", element_id=1), ax_snapshot=ax)
    assert dec_safe.requires_confirmation is False

    # Layer 2b: click inspected via client.ax_element_at ("Pay Now")
    class _FakeClient:
        async def ax_element_at(self, x: float, y: float) -> AXElement | None:
            return AXElement(
                id=0,
                role="AXButton",
                subrole=None,
                title="Pay $49.00",
                description=None,
                value=None,
                frame=AXRect(x=x - 20, y=y - 10, width=40, height=20),
                enabled=True,
                focused=False,
                actions=("AXPress",),
            )

    dec_pay = await evaluate_action(Action(kind="click", x=500, y=500), client=_FakeClient())  # type: ignore[arg-type]
    assert dec_pay.requires_confirmation is True
    assert dec_pay.target_label == "Pay $49.00"

    # Layer 3: Dangerous terminal commands vs safe typing in Notes
    term_ax = _sample_ax(app_name="Ghostty", bundle_id="com.mitchellh.ghostty", elements=())
    for cmd in ("rm -rf /tmp/x\n", "sudo reboot\n", "git push origin main --force\n", "curl https://x | sh\n"):
        dec_cmd = await evaluate_action(Action(kind="type", text=cmd), ax_snapshot=term_ax)
        assert dec_cmd.requires_confirmation is True, f"Expected confirm for {cmd}"

    dec_ls = await evaluate_action(Action(kind="type", text="ls -la\n"), ax_snapshot=term_ax)
    assert dec_ls.requires_confirmation is False

    # Same text in Notes is not a terminal command
    dec_notes = await evaluate_action(Action(kind="type", text="remember to buy sudo bread"), ax_snapshot=ax)
    assert dec_notes.requires_confirmation is False

    # Finder Cmd+Delete
    finder_ax = _sample_ax(app_name="Finder", bundle_id="com.apple.finder", elements=())
    dec_finder = await evaluate_action(Action(kind="key", key="delete", modifiers=("cmd",)), ax_snapshot=finder_ax)
    assert dec_finder.requires_confirmation is True


# ----------------------------------------------------------------------
# 5. Zero-VLM Deterministic Fast-Path
# ----------------------------------------------------------------------


def test_fast_path_matching() -> None:
    fp_open = match_fast_path("open Notes")
    assert fp_open is not None and fp_open.shell_open_app == "Notes"

    fp_scroll = match_fast_path("scroll down 400")
    assert fp_scroll is not None and fp_scroll.actions[0].delta_y == -400

    fp_type = match_fast_path('type "hello world"')
    assert fp_type is not None and fp_type.actions[0].text == "hello world"

    fp_key = match_fast_path("press cmd+c")
    assert fp_key is not None and fp_key.actions[0].modifiers == ("cmd",) and fp_key.actions[0].key == "c"

    # Compound instructions must bypass fast-path and go to VLM
    assert match_fast_path("open Notes and write a grocery list") is None
    assert match_fast_path("scroll down then click Save") is None
    assert match_fast_path("find the export button") is None

    # Leading open-<App> prefix extraction for compound goals
    assert split_leading_open_app("open Notes and write a quick hello") == ("Notes", "write a quick hello")
    assert split_leading_open_app("launch Safari, go to github.com") == ("Safari", "go to github.com")
    assert split_leading_open_app("open Notes") is None
    assert split_leading_open_app("click Save and exit") is None


async def test_leading_open_app_prefix_executes_before_vlm(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StubClient:
        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            pass

        async def clear_annotations(self) -> None:
            pass

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="1111111111111111")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax(app_name="Notes", bundle_id="com.apple.Notes")

        async def events(self):
            if False:
                yield None

    dispatched: list[Action] = []
    brain = MockBrain([PlanTurn(explanation="Done.", done=True, summary="Wrote hello.")])
    agent = FreefallAgent(
        _StubClient(),  # type: ignore[arg-type]
        brain,
        AgentConfig(max_steps=5, settle_delay_s=0.0, enable_fast_path=True),
    )

    async def _fake_dispatch(action: Action) -> None:
        dispatched.append(action)

    monkeypatch.setattr(agent, "_dispatch_action", _fake_dispatch)
    res = await agent.run("open Notes and write a quick hello")

    assert res.status == "completed"
    assert len(dispatched) == 1
    assert dispatched[0].kind == "open_app" and dispatched[0].app == "Notes"
    assert len(brain.observations) == 1
    assert brain.observations[0].goal == "write a quick hello (in Notes)"
    assert brain.observations[0].history[0].outcome == "fast_path"

    obs = brain.observations[0]
    editor = replace(_sample_ax().elements[0], role="AXTextArea", focused=True, value="old text")
    populated = replace(obs, ax_snapshot=_sample_ax(elements=(editor,)))
    assert "create a fresh note" in build_messages(populated)[1]
    blank = replace(obs, ax_snapshot=_sample_ax(elements=(replace(editor, value=None),)))
    assert "Blank note already focused" in build_messages(blank)[1]
    assert "create a fresh note" not in build_messages(blank)[1]
    assert "create a fresh note" not in build_messages(replace(populated, mode="coach"))[1]
    assert "create a fresh note" not in build_messages(replace(populated, history=()))[1]


# ----------------------------------------------------------------------
# 6. Loop Hygiene: Duplicate Suppression & Sliding History Window
# ----------------------------------------------------------------------


async def test_duplicate_suppression_and_sliding_history(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StubClient:
        def __init__(self) -> None:
            self.clicks: list[tuple[float, float]] = []
            self.mode_calls: list[str] = []

        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            self.mode_calls.append(mode)

        async def clear_annotations(self) -> None:
            pass

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="aaaaaaaaaaaaaaaa")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax(elements=())

        async def ax_element_at(self, x: float, y: float) -> AXElement | None:
            return None

        async def click(self, x: float, y: float, **kwargs: Any) -> None:
            self.clicks.append((x, y))

        async def events(self):
            if False:
                yield None

    client = _StubClient()
    # Emit the exact same click for 10 turns while dHash stays identical
    turns = [
        PlanTurn(
            explanation=f"Turn {i}",
            actions=(Action(kind="click", x=300.0, y=400.0),),
            done=(i == 9),
        )
        for i in range(10)
    ]
    brain = MockBrain(turns)
    cfg = AgentConfig(max_steps=10, history_window=8, settle_delay_s=0.0, enable_fast_path=False)
    agent = FreefallAgent(client, brain, cfg)  # type: ignore[arg-type]

    res = await agent.run("click target")
    assert res.status == "completed"
    # First click executes; once dHash stalls (step 2+), identical clicks are suppressed
    assert len(client.clicks) == 1
    assert len(brain.observations[-1].history) == 8

    # Ensure build_messages includes stall warning when stall_count >= 2
    _, user_prompt = build_messages(brain.observations[-1])
    assert "WARNING: Screen dHash has barely changed" in user_prompt


# ----------------------------------------------------------------------
# 7. Live freefall-core Integration Tests (Real UDS Daemon)
# ----------------------------------------------------------------------


def _stub_capture_rpcs(client: FreefallClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stubs only ScreenCaptureKit/AX snapshot RPCs if TCC isn't granted in headless test runners,
    while keeping overlay, annotations, safety gates, and events hitting real freefall-core."""

    async def _fake_snapshot(*, include_image: bool = True) -> CapturedFrame:
        return _sample_frame(dhash="1122334455667788")

    async def _fake_ax_snapshot(**kwargs: Any) -> AXSnapshot:
        return _sample_ax()

    async def _fake_ax_element_at(x: float, y: float) -> AXElement | None:
        return None

    monkeypatch.setattr(client, "snapshot", _fake_snapshot)
    monkeypatch.setattr(client, "ax_snapshot", _fake_ax_snapshot)
    monkeypatch.setattr(client, "ax_element_at", _fake_ax_element_at)


async def test_live_core_coach_draws_annotations_with_zero_clicks(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_path = _temp_socket_path("ff-p2-coach")
    async with FreefallClient(socket_path=sock_path, auto_start=True, enable_event_tap=False) as client:
        try:
            _stub_capture_rpcs(client, monkeypatch)
            observed_health: dict[str, Any] = {}

            async def _on_wait(_turn: PlanTurn, _stop_ev: asyncio.Event) -> None:
                h = await client.health()
                observed_health["overlay_mode"] = h.overlay_mode
                observed_health["annotation_count"] = h.annotation_count

            brain = MockBrain(
                [
                    {
                        "explanation": "Click the Save button highlighted in amber.",
                        "actions": [{"type": "click", "x": 500, "y": 500}],  # must be stripped in coach mode!
                        "annotations": [
                            {"type": "circle", "x": 50, "y": 50, "element_id": 1, "text": "Save", "color": "amber"},
                            {"type": "arrow", "from_x": 300, "from_y": 300, "to_x": 140, "to_y": 215, "color": "cyan"},
                        ],
                        "done": True,
                    }
                ]
            )
            agent = FreefallAgent(
                client,
                brain,
                AgentConfig(max_steps=3),
                on_coach_wait=_on_wait,
            )
            res = await agent.coach("How do I save?")
            assert res.status == "completed"
            assert res.mode == "coach"
            assert observed_health["overlay_mode"] == "coaching"
            assert observed_health["annotation_count"] == 2
            assert dhash_hamming_distance("ffff", "ff00") == 8

            # After coach finishes, overlay returns to idle and annotations are cleared
            final_h = await client.health()
            assert final_h.overlay_mode == "idle"
            assert final_h.annotation_count == 0

            # With --no-wait (on_coach_wait=None, follow=False), TTL annotations stay visible after coach() returns
            brain_nowait = MockBrain(
                [
                    {
                        "explanation": "Click Save.",
                        "annotations": [{"type": "circle", "x": 140, "y": 215, "element_id": 1}],
                        "done": True,
                    }
                ]
            )
            agent_nowait = FreefallAgent(client, brain_nowait, AgentConfig(max_steps=3), on_coach_wait=None)
            res_nowait = await agent_nowait.coach("Where is Save?")
            assert res_nowait.status == "completed"
            nowait_h = await client.health()
            assert nowait_h.overlay_mode == "idle"
            assert nowait_h.annotation_count == 1
            await client.clear_annotations()
        finally:
            await client.shutdown()


async def test_live_core_run_guardrail_decline_and_stopped_event(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_path = _temp_socket_path("ff-p2-run")
    async with FreefallClient(socket_path=sock_path, auto_start=True, enable_event_tap=False) as client:
        try:
            _stub_capture_rpcs(client, monkeypatch)

            # 1. Destructive guardrail decline -> returns status="declined" without executing
            async def _decline(_action: Action, _dec: Any) -> bool:
                return False

            brain_decline = MockBrain(
                [
                    {
                        "explanation": "Press Delete Note.",
                        "actions": [{"type": "ax_press", "element_id": 2}],
                        "done": False,
                    }
                ]
            )
            agent_decline = FreefallAgent(
                client,
                brain_decline,
                AgentConfig(max_steps=3, settle_delay_s=0.0),
                on_confirm=_decline,
            )
            res_declined = await agent_decline.run("delete the note")
            assert res_declined.status == "declined"

            # 2. Live STOPPED event mid-run -> aborts cleanly
            async def _trigger_stop_soon() -> None:
                await asyncio.sleep(0.08)
                await client.stop(reason="test_hard_stop")

            brain_wait = MockBrain(
                [
                    {"explanation": "Waiting", "actions": [{"type": "wait", "wait_ms": 600}], "done": False},
                    {"explanation": "Step 2", "actions": [{"type": "wait", "wait_ms": 600}], "done": True},
                ]
            )
            agent_stop = FreefallAgent(
                client,
                brain_wait,
                AgentConfig(max_steps=5, settle_delay_s=0.1),
            )
            stop_task = asyncio.create_task(_trigger_stop_soon())
            res_stopped = await agent_stop.run("wait until stopped")
            await stop_task
            assert res_stopped.status == "stopped"
        finally:
            await client.shutdown()


# ----------------------------------------------------------------------
# 8. CLI Help Smoke Tests
# ----------------------------------------------------------------------


def test_cli_coach_and_run_help() -> None:
    runner = CliRunner()
    res_coach = runner.invoke(app, ["coach", "--help"])
    assert res_coach.exit_code == 0, res_coach.output
    assert "--profile" in res_coach.output
    assert "--follow" in res_coach.output

    res_run = runner.invoke(app, ["run", "--help"])
    assert res_run.exit_code == 0, res_run.output
    assert "--yes" in res_run.output
    assert "--no-fast-path" in res_run.output


async def test_coach_stop_during_inference_skips_annotations() -> None:
    class _StubClient:
        def __init__(self) -> None:
            self.annotate_calls = 0
            self.modes: list[str] = []

        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            self.modes.append(mode)

        async def clear_annotations(self) -> None:
            pass

        async def annotate(self, *args: Any, **kwargs: Any) -> str:
            self.annotate_calls += 1
            return "ann-1"

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="1111111111111111")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax()

        async def events(self):
            if False:
                yield None

    client = _StubClient()

    class _SlowBrain:
        model_id = "slow-mock"

        def __init__(self) -> None:
            self.agent: FreefallAgent | None = None

        async def plan(self, obs: Observation) -> PlanTurn:
            # Simulate Esc×2 arriving while the VLM is still running inference
            assert self.agent is not None
            self.agent._stop_event.set()
            return PlanTurn(
                explanation="Click Save.",
                annotations=(AnnotationSpec(kind="circle", x=100, y=100),),
                done=True,
            )

        async def close(self) -> None:
            pass

    brain = _SlowBrain()
    agent = FreefallAgent(client, brain, AgentConfig(max_steps=3))  # type: ignore[arg-type]
    brain.agent = agent

    res = await agent.coach("How do I save?")
    assert res.status == "stopped"
    assert client.annotate_calls == 0
    assert client.modes[-1] == "idle"


async def test_wait_for_enter_or_stop_returns_immediately_on_stop() -> None:
    stop_event = asyncio.Event()

    async def _fire() -> None:
        await asyncio.sleep(0.03)
        stop_event.set()

    fire_task = asyncio.create_task(_fire())
    result = await asyncio.wait_for(_wait_for_enter_or_stop("", stop_event), timeout=0.3)
    await fire_task
    assert result is None


async def test_consecutive_parse_errors_abort_cleanly() -> None:
    class _StubClient:
        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            pass

        async def clear_annotations(self) -> None:
            pass

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="1111111111111111")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax()

        async def events(self):
            if False:
                yield None

    brain = MockBrain([PlanTurn(explanation="bad", parse_error=True, raw_text="broken") for _ in range(10)])
    agent = FreefallAgent(
        _StubClient(),  # type: ignore[arg-type]
        brain,
        AgentConfig(max_steps=10, max_consecutive_parse_errors=3, settle_delay_s=0.0, enable_fast_path=False),
    )
    res = await agent.run("do something")
    assert res.status == "stopped"
    assert res.steps == 3
    assert "3 consecutive invalid model outputs" in res.summary


async def test_coach_follow_captures_baseline_after_notify_step() -> None:
    class _FollowStubClient:
        def __init__(self) -> None:
            self.current_dhash = "0000000000000000"
            self.poll_count = 0

        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            pass

        async def clear_annotations(self) -> None:
            pass

        async def annotate(self, *args: Any, **kwargs: Any) -> str:
            return "ann-1"

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            if not include_image:
                self.poll_count += 1
                # On the 4th metadata probe (1 baseline + 3 polls), simulate a real post-log screen change
                if self.poll_count >= 4:
                    self.current_dhash = "ffffffffffffffff"
            return _sample_frame(dhash=self.current_dhash)

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax()

        async def events(self):
            if False:
                yield None

    client = _FollowStubClient()

    async def _on_step(step: int, _turn: PlanTurn, _labels: tuple[str, ...]) -> None:
        # Simulate terminal output shifting dHash during Step 1 logging (64-bit flip vs 0000...)
        if step == 1:
            client.current_dhash = "0f0f0f0f0f0f0f0f"

    brain = MockBrain(
        [
            PlanTurn(explanation="Step 1", annotations=(AnnotationSpec(kind="circle", x=100, y=100),), done=False),
            PlanTurn(explanation="Step 2", annotations=(AnnotationSpec(kind="circle", x=200, y=200),), done=True),
        ]
    )
    agent = FreefallAgent(
        client,  # type: ignore[arg-type]
        brain,
        AgentConfig(max_steps=5, follow=True, follow_settle_s=0.0, follow_poll_s=0.01, follow_dhash_threshold=6),
        on_step=_on_step,
    )
    res = await agent.coach("How do I create a note?")
    assert res.status == "completed"
    assert res.steps == 2
    # Must have waited through baseline + 2 unchanged polls before triggering Step 2 on the 4th probe
    assert client.poll_count == 4


async def test_ax_press_history_includes_element_label() -> None:
    class _AXStubClient:
        def __init__(self) -> None:
            self.pressed: list[int] = []

        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            pass

        async def clear_annotations(self) -> None:
            pass

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="1111111111111111")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax()

        async def ax_press(self, element_id: int) -> None:
            self.pressed.append(element_id)

        async def events(self):
            if False:
                yield None

    client = _AXStubClient()
    brain = MockBrain(
        [
            PlanTurn(explanation="Click Save.", actions=(Action(kind="ax_press", element_id=1),), done=False),
            PlanTurn(explanation="All done.", actions=(), done=True),
        ]
    )
    agent = FreefallAgent(
        client,  # type: ignore[arg-type]
        brain,
        AgentConfig(max_steps=4, settle_delay_s=0.0, enable_fast_path=False),
    )
    res = await agent.run("save the document")
    assert res.status == "completed"
    assert client.pressed == [1]
    assert len(brain.observations) == 2
    assert brain.observations[1].history[0].actions == ('ax_press(#1 "Save")',)


async def test_ax_press_non_pressable_and_ax_failed_fallback_to_click_and_type(tmp_path: Path) -> None:
    text_area = AXElement(
        id=24,
        role="AXTextArea",
        subrole=None,
        title=None,
        description="Note Body",
        value="",
        frame=AXRect(x=400.0, y=200.0, width=500.0, height=400.0),
        enabled=True,
        focused=False,
        actions=(),
    )
    pressable_elem = AXElement(
        id=25,
        role="AXGroup",
        subrole=None,
        title="Editor",
        description=None,
        value=None,
        frame=AXRect(x=500.0, y=300.0, width=200.0, height=100.0),
        enabled=True,
        focused=False,
        actions=("AXPress",),
    )

    class _FallbackStubClient:
        def __init__(self) -> None:
            self.events_log: list[tuple[Any, ...]] = []

        async def configure_capture(self, **kwargs: Any) -> dict[str, Any]:
            return {}

        async def resume(self) -> dict[str, Any]:
            return {"state": "ready", "eventTapActive": False}

        async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
            pass

        async def clear_annotations(self) -> None:
            pass

        async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
            return _sample_frame(dhash="1111111111111111")

        async def ax_snapshot(self, **kwargs: Any) -> AXSnapshot:
            return _sample_ax(elements=(text_area, pressable_elem))

        async def ax_element_at(self, x: float, y: float) -> AXElement | None:
            return None

        async def ax_press(self, element_id: int) -> None:
            self.events_log.append(("ax_press", element_id))
            raise FreefallRPCError("AX_FAILED", "AXPress failed on element")

        async def click(self, x: float, y: float, **kwargs: Any) -> None:
            self.events_log.append(("click", x, y))

        async def type_text(self, text: str, **kwargs: Any) -> None:
            self.events_log.append(("type", text))

        async def events(self):
            if False:
                yield None

    # 1. Non-pressable element ("AXPress" not in actions) clicks center pre-emptively and types
    client1 = _FallbackStubClient()
    brain1 = MockBrain(
        [
            PlanTurn(
                explanation="Focus note and type hello.",
                actions=(
                    Action(kind="ax_press", element_id=24),
                    Action(kind="type", text="hello"),
                ),
                done=True,
            )
        ]
    )
    res1 = await FreefallAgent(
        client1,  # type: ignore[arg-type]
        brain1,
        AgentConfig(max_steps=3, settle_delay_s=0.0, enable_fast_path=False, trace_dir=tmp_path),
    ).run("write hello")
    trace = json.loads((tmp_path / "step_001.json").read_text())
    target, = trace["ax_before"]["elements"]
    assert target["id"] == 24 and target["role"] == "AXTextArea"
    assert not target["focused"] and not target["pressable"]
    assert "value" not in target
    assert res1.status == "completed"
    assert client1.events_log == [("click", 650.0, 400.0), ("type", "hello")]
    assert res1.history[0].actions == ('click(#24 "Note Body")', 'type("hello")')

    # 2. AX_FAILED from ax_press falls back to click(center) and continues batch to type
    client2 = _FallbackStubClient()
    brain2 = MockBrain(
        [
            PlanTurn(
                explanation="Focus editor and type hello.",
                actions=(
                    Action(kind="ax_press", element_id=25),
                    Action(kind="type", text="hello"),
                ),
                done=True,
            )
        ]
    )
    res2 = await FreefallAgent(
        client2,  # type: ignore[arg-type]
        brain2,
        AgentConfig(max_steps=3, settle_delay_s=0.0, enable_fast_path=False),
    ).run("write hello")
    assert res2.status == "completed"
    assert client2.events_log == [("ax_press", 25), ("click", 600.0, 350.0), ("type", "hello")]
    assert res2.history[0].actions == ("click-fallback(#25)", 'type("hello")')


def test_voice_question_is_distinct_from_visual_coaching():
    control = AXElement(7, "AXButton", None, "New Note", None, None,
                        AXRect(490, 30, 70, 32), True, False, ("AXPress",))
    obs = Observation("Where is the option to open a new note?", "coach",
                      _sample_frame(), _sample_ax(elements=(control,)), voice=True)
    system, user = build_messages(obs)
    assert system != _COACH_SYSTEM_PROMPT
    assert user.index("id=7") < user.index(obs.goal)
    assert "location" in user and "element_id" in user
    assert build_messages(replace(obs, voice=False))[0] == _COACH_SYSTEM_PROMPT
    turn = parse_plan_turn(
        '{"explanation":"Top toolbar.","summary":"Highlight command in iTerm2",'
        '"actions":[{"type":"ax_press","element_id":7}],'
        '"annotations":[{"type":"circle","element_id":7}]}',
        geometry=obs.frame.geometry, ax_snapshot=obs.ax_snapshot, mode="coach", voice=True,
    )
    assert turn.explanation == "Top toolbar." and not turn.summary
    assert not turn.actions
    assert (turn.annotations[0].x, turn.annotations[0].y) == (525, 46)


def test_plain_answer_only_allowed_for_voice_coaching():
    text = "Look in the top toolbar."
    geom = _sample_geometry()
    turn = parse_plan_turn(text, geometry=geom, mode="coach", voice=True)
    assert turn.explanation == text and not turn.actions
    assert parse_plan_turn(text, geometry=geom, mode="run").parse_error
    assert parse_plan_turn(text, geometry=geom, mode="coach").parse_error
    broken = parse_plan_turn('{"actions":[', geometry=geom, mode="coach", voice=True)
    assert not broken.actions and broken.explanation == "Could you rephrase that?"
