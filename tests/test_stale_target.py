"""Phase III-B: a confirmed action must not land on a target that changed during review.

``FakeDesktop`` models one app with several document windows. Like ``freefall-core`` it
answers ``ax.target`` and refuses input whose ``expect`` no longer matches (see
``TargetGuard.swift``; the Swift rules have their own tests in ``TargetGuardTests.swift``).
The confirmation callback stands in for the physical HUD approval and changes the document,
window or focused control inside the same app before approving, as a user or the app could.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from freefall.agent import AgentConfig, FreefallAgent
from freefall.brain import Action, MockBrain, PlanTurn
from freefall.protocol import (
    AXElement,
    AXRect,
    AXSnapshot,
    CapturedFrame,
    DisplayGeometry,
    FreefallRPCError,
)
from freefall.targets import plan_mismatch, target_query

NOTES_PID = 4242
TERMINAL_PID = 77


def _frame() -> CapturedFrame:
    return CapturedFrame(
        frame_id=1,
        timestamp=1700000000.0,
        dhash="0000000000000000",
        hamming_distance=64,
        byte_count=12,
        jpeg_base64="ZmFrZS1qcGVn",
        geometry=DisplayGeometry(
            display_id=1, origin_x=0.0, origin_y=0.0, width=1500.0, height=1000.0,
            scale_factor=2.0, capture_width=1440, capture_height=960, primary_display_height=1000.0,
        ),
    )


def _element(eid: int, role: str, title: str, x: float, y: float) -> AXElement:
    return AXElement(
        id=eid, role=role, subrole=None, title=title, description=None, value=None,
        frame=AXRect(x=x, y=y, width=100.0, height=30.0), enabled=True, focused=False,
        actions=("AXPress",),
    )


def _rect(r: AXRect) -> dict[str, float]:
    return {"x": r.x, "y": r.y, "width": r.width, "height": r.height}


def _target(pid: int, e: AXElement | None) -> dict[str, Any] | None:
    if e is None:
        return None
    return {"pid": pid, "role": e.role, "label": e.title, "frame": _rect(e.frame)}


FULL = AXRect(x=0.0, y=0.0, width=1200.0, height=800.0)


@dataclass
class Window:
    title: str
    frame: AXRect
    elements: tuple[AXElement, ...]
    focused_id: int | None = None


@dataclass
class FakeDesktop:
    windows: dict[str, Window]
    current: str = "A"
    frontmost: int = NOTES_PID
    ax_cache: dict[int, AXElement] = field(default_factory=dict)
    dispatched: list[tuple[str, Any]] = field(default_factory=list)
    expects: list[dict[str, Any] | None] = field(default_factory=list)
    target_calls: int = 0
    activated: list[int] = field(default_factory=list)
    target_error: FreefallRPCError | None = None
    safety: str = "ready"

    @property
    def window(self) -> Window:
        return self.windows[self.current]

    def _hit(self, x: float, y: float) -> AXElement | None:
        for e in self.window.elements:
            f = e.frame
            if f.x <= x <= f.x + f.width and f.y <= y <= f.y + f.height:
                return e
        return None

    def _observe(self, query: dict[str, Any]) -> dict[str, Any]:
        if self.frontmost != NOTES_PID:
            return {"pid": TERMINAL_PID, "bundleId": "com.apple.Terminal", "windowTitle": "zsh",
                    "windowFrame": _rect(FULL), "focused": None, "element": None}
        w = self.window
        focused = next((e for e in w.elements if e.id == w.focused_id), None)
        element = None
        if "id" in query:
            cached = self.ax_cache.get(query["id"])
            # A cached AX element from another window is still readable, like a real AXUIElement.
            element = _target(NOTES_PID, cached)
        elif "x" in query:
            element = _target(NOTES_PID, self._hit(query["x"], query["y"]))
        return {"pid": NOTES_PID, "bundleId": "com.apple.Notes", "windowTitle": w.title,
                "windowFrame": _rect(w.frame), "focused": _target(NOTES_PID, focused), "element": element}

    def _guard(self, kind: str, payload: Any, expect: dict[str, Any] | None) -> None:
        if self.safety != "ready":
            raise FreefallRPCError(self.safety.upper(), "safety")
        self.expects.append(expect)
        if expect is not None and self._observe(expect["query"]) != expect["target"]:
            raise FreefallRPCError("TARGET_CHANGED", "The window or document changed.")
        self.dispatched.append((kind, (self.current, payload)))

    # --- capture -----------------------------------------------------------------
    async def configure_capture(self, **_: Any) -> dict[str, Any]:
        return {}

    async def resume(self) -> dict[str, Any]:
        return {"state": "ready"}

    async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
        pass

    async def clear_annotations(self) -> None:
        pass

    async def annotate(self, *args: Any, **kwargs: Any) -> str:
        return "a1"

    async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
        return _frame()

    async def ax_snapshot(self, **_: Any) -> AXSnapshot:
        w = self.window
        self.ax_cache = {e.id: e for e in w.elements}
        return AXSnapshot(app_name="Notes", bundle_id="com.apple.Notes", pid=NOTES_PID, window_title=w.title,
                          window_frame=w.frame, elements=w.elements, truncated=False)

    async def ax_element_at(self, x: float, y: float) -> AXElement | None:
        return self._hit(x, y)

    async def ax_target(self, **query: Any) -> dict[str, Any]:
        self.target_calls += 1
        if self.target_error is not None:
            raise self.target_error
        return self._observe(query)

    async def app_activate(self, pid: int) -> dict[str, Any]:
        self.activated.append(pid)
        self.frontmost = pid
        return {"activated": True}

    async def events(self):
        if False:
            yield None

    # --- input -------------------------------------------------------------------
    async def click(self, x: float, y: float, *, expect: dict[str, Any] | None = None, **_: Any) -> None:
        self._guard("click", (x, y), expect)

    async def type_text(self, text: str, *, expect: dict[str, Any] | None = None, **_: Any) -> None:
        self._guard("type", (self.window.focused_id, text), expect)

    async def press_key(self, key: str, *, expect: dict[str, Any] | None = None, **_: Any) -> None:
        self._guard("key", key, expect)

    async def ax_press(self, element_id: int, *, expect: dict[str, Any] | None = None) -> None:
        self._guard("ax_press", element_id, expect)


DELETE = _element(1, "AXButton", "Delete Note", 300, 200)
BODY = _element(2, "AXTextArea", "Note body", 300, 300)
SEARCH = _element(3, "AXSearchField", "Search", 20, 10)


def _desktop(**windows: Window) -> FakeDesktop:
    return FakeDesktop(windows=windows or {
        "A": Window("Scratch note", FULL, (DELETE, BODY, SEARCH), focused_id=2),
        # Same app, same layout: a different document now sits under the same point.
        "B": Window("Tax records", FULL, (DELETE, BODY, SEARCH), focused_id=2),
    })


def _agent(desktop: FakeDesktop, turns: list[PlanTurn], on_confirm=None, **cfg: Any) -> FreefallAgent:
    config = AgentConfig(max_steps=len(turns) + 1, settle_delay_s=0.0, enable_fast_path=False, **cfg)
    return FreefallAgent(desktop, MockBrain(turns), config, on_confirm=on_confirm)  # type: ignore[arg-type]


def _risky(*actions: Action, done: bool = True) -> PlanTurn:
    return PlanTurn(explanation="Needs review", actions=actions, risk="confirm", done=done)


CLICK_DELETE = Action(kind="click", x=350.0, y=215.0)


def _approve_after(change) -> Any:
    asked: list[str] = []

    async def approve(action: Action, _decision: Any) -> bool:
        asked.append(action.summary())
        change()
        return True

    approve.asked = asked  # type: ignore[attr-defined]
    return approve


# ----------------------------------------------------------------------------------
# Reproduction and same-app switches during review
# ----------------------------------------------------------------------------------


async def test_document_switch_during_review_refuses_click() -> None:
    """Reproduces the Phase III-B issue: on main, this click landed on "Tax records"."""
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop, "current", "B"))
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete the scratch note")

    assert desktop.dispatched == []
    assert result.status == "declined" and "approved target changed" in result.summary
    assert desktop.expects[0]["target"]["windowTitle"] == "Scratch note"


async def test_window_switch_with_same_title_refuses_click() -> None:
    desktop = _desktop(
        A=Window("Untitled", FULL, (DELETE,)),
        B=Window("Untitled", AXRect(x=80.0, y=60.0, width=900.0, height=700.0), (DELETE,)),
    )
    approve = _approve_after(lambda: setattr(desktop, "current", "B"))
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_focused_control_switch_refuses_typing() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop.windows["A"], "focused_id", SEARCH.id))
    result = await _agent(desktop, [_risky(Action(kind="type", text="rm -rf ~"))], approve).run("type")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_element_change_under_point_refuses_click() -> None:
    archive = _element(1, "AXButton", "Archive", 300, 200)
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop.windows["A"], "elements", (archive, BODY, SEARCH)))
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_unchanged_target_dispatches_once_with_expectation() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: None)
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert result.status == "completed"
    assert desktop.dispatched == [("click", ("A", (350.0, 215.0)))]
    assert desktop.expects[0] == {"query": {"x": 350.0, "y": 215.0}, "target": desktop._observe({"x": 350.0, "y": 215.0})}
    assert approve.asked == [CLICK_DELETE.summary()]


async def test_ax_press_is_bound_to_cached_element_across_document_switch() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop, "current", "B"))
    press = Action(kind="ax_press", element_id=DELETE.id)
    result = await _agent(desktop, [_risky(press)], approve).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


# ----------------------------------------------------------------------------------
# Failing safely before approval is requested
# ----------------------------------------------------------------------------------


async def test_unverifiable_target_is_refused_without_asking() -> None:
    desktop = _desktop()
    desktop.target_error = FreefallRPCError("TARGET_UNVERIFIED", "No readable element at the target point.")
    approve = _approve_after(lambda: None)
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert approve.asked == [] and desktop.dispatched == []
    assert result.status == "declined" and "could not be verified" in result.summary


async def test_screen_moved_on_since_planning_replans_without_asking() -> None:
    desktop = _desktop()
    real_snapshot = desktop.ax_snapshot

    async def snapshot_then_switch(**kw: Any) -> AXSnapshot:
        snap = await real_snapshot(**kw)
        desktop.current = "B" if desktop.current == "A" else desktop.current
        return snap

    desktop.ax_snapshot = snapshot_then_switch  # type: ignore[method-assign]
    approve = _approve_after(lambda: None)
    turns = [_risky(CLICK_DELETE, done=False), _risky(CLICK_DELETE)]
    result = await _agent(desktop, turns, approve).run("delete")
    # Step 1 is dropped unasked; step 2 plans on "Tax records" and is reviewed there.
    assert approve.asked == [CLICK_DELETE.summary()]
    assert result.history[0].outcome == "target_changed"
    assert desktop.dispatched == [("click", ("B", (350.0, 215.0)))]


async def test_renumbered_ax_cache_is_not_pressed() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: None)
    agent = _agent(desktop, [_risky(Action(kind="ax_press", element_id=DELETE.id))], approve)
    real_snapshot = desktop.ax_snapshot

    async def snapshot_then_renumber(**kw: Any) -> AXSnapshot:
        snap = await real_snapshot(**kw)
        desktop.ax_cache = {DELETE.id: SEARCH}  # e.g. a voice prefetch replaced the shared cache
        return snap

    desktop.ax_snapshot = snapshot_then_renumber  # type: ignore[method-assign]
    result = await agent.run("delete")
    assert approve.asked == [] and desktop.dispatched == []
    assert result.history[0].outcome == "target_changed"


# ----------------------------------------------------------------------------------
# Safety precedence and unchanged behaviour
# ----------------------------------------------------------------------------------


async def test_yield_while_capturing_target_stops_without_asking() -> None:
    desktop = _desktop()
    desktop.target_error = FreefallRPCError("YIELDED", "human takeover")
    approve = _approve_after(lambda: None)
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert approve.asked == [] and desktop.dispatched == []
    assert result.status == "stopped" and "takeover" in result.summary


async def test_stop_during_review_keeps_stop_precedence() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: (setattr(desktop, "safety", "stopped"), setattr(desktop, "current", "B")))
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert desktop.dispatched == [] and result.status == "stopped"


async def test_declined_review_dispatches_nothing() -> None:
    desktop = _desktop()

    async def decline(_a: Action, _d: Any) -> bool:
        return False

    result = await _agent(desktop, [_risky(CLICK_DELETE)], decline).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_unconfirmed_and_auto_approved_actions_are_unchanged() -> None:
    desktop = _desktop()
    plain = PlanTurn(explanation="Save", actions=(Action(kind="click", x=150.0, y=215.0),), done=True)
    assert (await _agent(desktop, [plain]).run("save")).status == "completed"
    assert desktop.target_calls == 0 and desktop.expects == [None]

    desktop = _desktop()
    result = await _agent(desktop, [_risky(CLICK_DELETE)], auto_approve=True).run("delete")
    assert result.status == "completed" and desktop.target_calls == 0 and desktop.expects == [None]


# ----------------------------------------------------------------------------------
# Terminal confirmation (`freefall run`) restores the approved app, then verifies it
# ----------------------------------------------------------------------------------


async def test_terminal_confirmation_restores_app_then_verifies() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop, "frontmost", TERMINAL_PID))
    agent = _agent(desktop, [_risky(CLICK_DELETE)], approve, restore_target_after_confirm=True)
    result = await agent.run("delete")
    assert desktop.activated == [NOTES_PID]
    assert result.status == "completed" and desktop.dispatched == [("click", ("A", (350.0, 215.0)))]


async def test_terminal_confirmation_restore_still_refuses_changed_document() -> None:
    desktop = _desktop()

    def switch() -> None:
        desktop.frontmost = TERMINAL_PID
        desktop.current = "B"

    agent = _agent(desktop, [_risky(CLICK_DELETE)], _approve_after(switch), restore_target_after_confirm=True)
    result = await agent.run("delete")
    assert desktop.activated == [NOTES_PID] and desktop.dispatched == [] and result.status == "declined"


async def test_voice_style_confirmation_never_reactivates_apps() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: setattr(desktop, "frontmost", TERMINAL_PID))
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert desktop.activated == [] and desktop.dispatched == [] and result.status == "declined"


# ----------------------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------------------


def test_target_query_per_action_kind() -> None:
    assert target_query(CLICK_DELETE) == {"x": 350.0, "y": 215.0}
    assert target_query(Action(kind="ax_press", element_id=4)) == {"id": 4}
    assert target_query(Action(kind="drag", from_x=1.0, from_y=2.0, to_x=3.0, to_y=4.0)) == {"x": 1.0, "y": 2.0}
    assert target_query(Action(kind="type", text="hi")) == {}
    assert target_query(Action(kind="key", key="return")) == {}
    assert target_query(Action(kind="scroll", delta_y=-3)) == {}
    assert target_query(Action(kind="open_app", app="Notes")) is None
    assert target_query(Action(kind="wait", wait_ms=100)) is None


def test_plan_mismatch_requires_a_planning_snapshot() -> None:
    snap = AXSnapshot(app_name="Notes", bundle_id="com.apple.Notes", pid=NOTES_PID, window_title="Scratch note",
                      window_frame=FULL, elements=(DELETE,), truncated=False)
    observed = {"pid": NOTES_PID, "windowTitle": "Scratch note"}
    assert plan_mismatch(observed, CLICK_DELETE, snap) is None
    assert plan_mismatch(observed, CLICK_DELETE, None) is not None
    assert plan_mismatch({**observed, "pid": TERMINAL_PID}, CLICK_DELETE, snap) == "The frontmost app changed since planning."
    assert plan_mismatch({**observed, "windowTitle": "Tax records"}, CLICK_DELETE, snap) is not None
