"""Phase III-B: a confirmed action must not land on a target that changed during review.

``FakeDesktop`` models one app with document windows and mirrors ``freefall-core``:
``ax.target`` with ``bind`` returns a description plus a token for a native identity
(window object, document, focused control, editor value, selection, element, drop target);
input carrying ``expect`` is refused unless the description, the native identity and the
element actually under each injection point still match. The Swift rules have their own
tests in ``TargetGuardTests.swift``.

The confirmation callback stands in for the physical HUD approval and changes the document,
window, focus or element inside the same app before approving.
"""

from __future__ import annotations

import itertools
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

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
from freefall.voice import VoiceLoop

NOTES_PID = 4242
TERMINAL_PID = 77
_tokens = itertools.count(1)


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


def _element(eid: int, role: str, title: str, x: float, y: float, *, pressable: bool = True) -> AXElement:
    return AXElement(
        id=eid, role=role, subrole=None, title=title, description=None, value=None,
        frame=AXRect(x=x, y=y, width=100.0, height=30.0), enabled=True, focused=False,
        actions=("AXPress",) if pressable else (),
    )


def _rect(r: AXRect) -> dict[str, float]:
    return {"x": r.x, "y": r.y, "width": r.width, "height": r.height}


def _describe(pid: int, e: AXElement | None) -> dict[str, Any] | None:
    if e is None:
        return None
    return {"pid": pid, "role": e.role, "label": e.title, "frame": _rect(e.frame)}


FULL = AXRect(x=0.0, y=0.0, width=1200.0, height=800.0)


@dataclass(eq=False)  # identity, like an AXUIElement for a window
class Window:
    title: str
    frame: AXRect
    elements: tuple[AXElement, ...]
    focused_id: int | None = None
    document: str | None = None
    value: str = ""  # contents of the focused editor (Swift keeps only a digest)
    selection: tuple[int, ...] = ()


@dataclass
class FakeDesktop:
    windows: dict[str, Window]
    current: str = "A"
    frontmost: int = NOTES_PID
    bundle_id: str = "com.apple.Notes"
    app_name: str = "Notes"
    pointer: tuple[float, float] = (350.0, 215.0)
    ax_cache: dict[int, tuple[Window, AXElement]] = field(default_factory=dict)
    bindings: dict[str, tuple[dict[str, Any], tuple]] = field(default_factory=dict)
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

    # --- the freefall-core contract ---------------------------------------------
    def _observe(self, query: dict[str, Any]) -> tuple[dict[str, Any], tuple]:
        """Description for Python and native identity, like AccessibilityInspector.observeTarget."""
        if self.frontmost != NOTES_PID:
            desc = {"pid": TERMINAL_PID, "bundleId": "com.apple.Terminal", "windowTitle": "zsh",
                    "windowFrame": _rect(FULL), "focused": None, "element": None, "drop": None}
            return desc, ("terminal", None, None, None, None, None, None)
        w = self.window
        focused = next((e for e in w.elements if e.id == w.focused_id), None)
        element = elem_id = drop = drop_id = None
        if "id" in query:
            if query["id"] in self.ax_cache:
                owner, element = self.ax_cache[query["id"]]
                elem_id = (id(owner), element.id)
        elif "x" in query or query.get("pointer"):
            x, y = (query["x"], query["y"]) if "x" in query else self.pointer
            element = self._hit(x, y)
            elem_id = None if element is None else (id(w), element.id)
        if "toX" in query:
            drop = self._hit(query["toX"], query["toY"])
            drop_id = None if drop is None else (id(w), drop.id)
        desc = {"pid": NOTES_PID, "bundleId": self.bundle_id, "windowTitle": w.title, "windowFrame": _rect(w.frame),
                "focused": _describe(NOTES_PID, focused), "element": _describe(NOTES_PID, element),
                "drop": _describe(NOTES_PID, drop)}
        native = (id(w), w.document, None if focused is None else (id(w), focused.id),
                  hash(w.value) if focused else None, w.selection, elem_id, drop_id)
        return desc, native

    @staticmethod
    def _refusal(query: dict[str, Any], native: tuple) -> str | None:
        window, _doc, focused, _digest, _sel, element, drop = native
        if window is None:
            return "No focused window."
        if query.get("keyboard") and focused is None:
            return "No focused control."
        if ("id" in query or "x" in query or query.get("pointer")) and element is None:
            return "No element."
        if "toX" in query and drop is None:
            return "No drop target."
        return None

    def _native_at(self, x: float, y: float) -> tuple | None:
        hit = self._hit(x, y) if self.frontmost == NOTES_PID else None
        return None if hit is None else (id(self.window), hit.id)

    def _guard(self, kind: str, payload: Any, expect: dict[str, Any] | None,
               start: tuple[float, float] | None = None, end: tuple[float, float] | None = None) -> None:
        if self.safety != "ready":
            raise FreefallRPCError(self.safety.upper(), "safety")
        self.expects.append(expect)
        if expect is not None:
            query, target = expect["query"], expect["target"]
            bound = self.bindings.get(target.get("token") or "")
            if bound is None or bound[0] != query:
                raise FreefallRPCError("TARGET_UNVERIFIED", "not bound")
            desc, native = self._observe(query)
            if self._refusal(query, native) or desc != {k: v for k, v in target.items() if k != "token"} \
                    or native != bound[1]:
                raise FreefallRPCError("TARGET_CHANGED", "The target changed.")
            if start is not None and self._native_at(*start) != bound[1][5]:
                raise FreefallRPCError("TARGET_CHANGED", "Element at the input point changed.")
            if end is not None and self._native_at(*end) != bound[1][6]:
                raise FreefallRPCError("TARGET_CHANGED", "Element at the drop point changed.")
        self.dispatched.append((kind, (self.current, payload)))

    # --- capture --------------------------------------------------------------------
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
        self.ax_cache = {e.id: (w, e) for e in w.elements}
        return AXSnapshot(app_name=self.app_name, bundle_id=self.bundle_id, pid=NOTES_PID, window_title=w.title,
                          window_frame=w.frame, elements=w.elements, truncated=False)

    async def ax_element_at(self, x: float, y: float) -> AXElement | None:
        return self._hit(x, y)

    async def ax_target(self, *, bind: bool = False, sameAs: str | None = None, **query: Any) -> dict[str, Any]:
        self.target_calls += 1
        if self.target_error is not None:
            raise self.target_error
        desc, native = self._observe(query)
        if not bind:
            return desc
        if self._refusal(query, native):
            raise FreefallRPCError("TARGET_UNVERIFIED", self._refusal(query, native) or "")
        if sameAs is not None:  # second approval of one action: must still be the first target
            earlier = self.bindings.get(sameAs)
            if earlier is None or earlier[0] != query:
                raise FreefallRPCError("TARGET_UNVERIFIED", "earlier binding missing")
            if earlier[1] != native:
                raise FreefallRPCError("TARGET_CHANGED", "Changed since the task was approved.")
        token = f"t{next(_tokens)}"
        self.bindings[token] = (dict(query), native)
        return {**desc, "token": token}

    # --- voice task approval: the physical approval, then any change the user makes right after
    on_voice_confirm: Any = None
    voice_prompts: list[str] = field(default_factory=list)

    async def safety_status(self) -> Any:
        return SimpleNamespace(state=self.safety)

    async def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        assert method == "voice.confirm"
        self.voice_prompts.append(params["text"])
        if self.on_voice_confirm:
            self.on_voice_confirm()
        return "approved"

    async def open_app(self, name: str) -> None:
        self._guard("open_app", name, None)

    async def app_activate(self, pid: int) -> dict[str, Any]:
        self.activated.append(pid)
        self.frontmost = pid
        return {"activated": True}

    async def events(self):
        if False:
            yield None

    # --- input -------------------------------------------------------------------------
    async def click(self, x: float, y: float, *, expect: dict[str, Any] | None = None, **_: Any) -> None:
        self._guard("click", (x, y), expect, start=(x, y))

    async def drag(self, fx: float, fy: float, tx: float, ty: float, *, expect: dict[str, Any] | None = None,
                   **_: Any) -> None:
        self._guard("drag", (fx, fy, tx, ty), expect, start=(fx, fy), end=(tx, ty))

    async def scroll(self, *, delta_x: int = 0, delta_y: int = 0, x: float | None = None, y: float | None = None,
                     expect: dict[str, Any] | None = None) -> None:
        point = (x, y) if x is not None and y is not None else self.pointer
        self._guard("scroll", (point, delta_y), expect, start=point if expect else None)

    async def type_text(self, text: str, *, expect: dict[str, Any] | None = None, **_: Any) -> None:
        self._guard("type", (self.window.focused_id, text), expect)

    async def press_key(self, key: str, *, expect: dict[str, Any] | None = None, **kw: Any) -> None:
        self._guard("key", (key, tuple(kw.get("modifiers") or ())), expect)

    async def ax_press(self, element_id: int, *, expect: dict[str, Any] | None = None) -> None:
        self._guard("ax_press", element_id, expect)


DELETE = _element(1, "AXButton", "Delete Note", 300, 200)
BODY = _element(2, "AXTextArea", "Note body", 300, 300)
SEARCH = _element(3, "AXSearchField", "Search", 20, 10)
FOLDER = _element(5, "AXRow", "Archive folder", 20, 400)


def _desktop(**windows: Window) -> FakeDesktop:
    return FakeDesktop(windows=windows or {
        "A": Window("Scratch note", FULL, (DELETE, BODY, SEARCH, FOLDER), focused_id=2, value="scratch"),
        # Same app, same layout: a different document now sits under the same point.
        "B": Window("Tax records", FULL, (DELETE, BODY, SEARCH, FOLDER), focused_id=2, value="taxes"),
    })


def _agent(desktop: FakeDesktop, turns: list[PlanTurn], on_confirm=None, **cfg: Any) -> FreefallAgent:
    config = AgentConfig(max_steps=len(turns) + 1, settle_delay_s=0.0, enable_fast_path=False)
    config = replace(config, **cfg)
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


def _switch_to(desktop: FakeDesktop, name: str):
    return lambda: setattr(desktop, "current", name)


# ----------------------------------------------------------------------------------
# Reproduction and same-app switches during review
# ----------------------------------------------------------------------------------


async def test_document_switch_during_review_refuses_click() -> None:
    """Reproduces the Phase III-B issue: on main, this click landed on "Tax records"."""
    desktop = _desktop()
    result = await _agent(desktop, [_risky(CLICK_DELETE)], _approve_after(_switch_to(desktop, "B"))).run("delete")

    assert desktop.dispatched == []
    assert result.status == "declined" and "approved target changed" in result.summary
    assert desktop.expects[0]["target"]["windowTitle"] == "Scratch note"


async def test_window_switch_with_same_title_refuses_click() -> None:
    desktop = _desktop(
        A=Window("Untitled", FULL, (DELETE,)),
        B=Window("Untitled", AXRect(x=80.0, y=60.0, width=900.0, height=700.0), (DELETE,)),
    )
    result = await _agent(desktop, [_risky(CLICK_DELETE)], _approve_after(_switch_to(desktop, "B"))).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_identical_looking_windows_refuse_click() -> None:
    """Codex probe 3: same title, bounds and controls; only native identity differs."""
    desktop = _desktop(
        A=Window("Untitled", FULL, (DELETE, BODY), focused_id=2),
        B=Window("Untitled", FULL, (DELETE, BODY), focused_id=2),
    )
    result = await _agent(desktop, [_risky(CLICK_DELETE)], _approve_after(_switch_to(desktop, "B"))).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_document_swapped_into_reused_editor_refuses_typing() -> None:
    """Codex probe 3: the same window and editor show a different note."""
    desktop = _desktop()

    def swap_note() -> None:
        desktop.window.value = "a different note"

    result = await _agent(desktop, [_risky(Action(kind="type", text="rm -rf ~"))], _approve_after(swap_note)).run("t")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_selected_document_change_refuses_click() -> None:
    desktop = _desktop()
    desktop.window.selection = (1,)

    def select_other() -> None:
        desktop.window.selection = (2,)

    result = await _agent(desktop, [_risky(CLICK_DELETE)], _approve_after(select_other)).run("delete")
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


async def test_unchanged_target_dispatches_once_with_bound_expectation() -> None:
    desktop = _desktop()
    approve = _approve_after(lambda: None)
    result = await _agent(desktop, [_risky(CLICK_DELETE)], approve).run("delete")
    assert result.status == "completed"
    assert desktop.dispatched == [("click", ("A", (350.0, 215.0)))]
    expect = desktop.expects[0]
    assert expect["query"] == {"x": 350.0, "y": 215.0} and expect["target"]["token"] in desktop.bindings
    assert approve.asked == [CLICK_DELETE.summary()]


async def test_ax_press_is_bound_to_cached_element_across_document_switch() -> None:
    desktop = _desktop()
    press = Action(kind="ax_press", element_id=DELETE.id)
    result = await _agent(desktop, [_risky(press)], _approve_after(_switch_to(desktop, "B"))).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"


async def test_ax_press_fallback_click_refuses_replaced_element_at_center() -> None:
    """Codex probe 4: the cached element lacks AXPress and another element now sits at its center."""
    unpressable = _element(1, "AXButton", "Delete Note", 300, 200, pressable=False)
    impostor = _element(4, "AXButton", "Delete Note", 300, 200)
    desktop = _desktop(A=Window("Scratch note", FULL, (unpressable, BODY), focused_id=2))

    def replace_button() -> None:
        desktop.window.elements = (impostor, BODY)

    press = Action(kind="ax_press", element_id=1)
    result = await _agent(desktop, [_risky(press)], _approve_after(replace_button)).run("delete")
    assert desktop.dispatched == [] and result.status == "declined"
    assert desktop.expects == [{"query": {"id": 1}, "target": desktop.expects[0]["target"]}]


async def test_ax_press_fallback_click_proceeds_on_unchanged_element() -> None:
    unpressable = _element(1, "AXButton", "Delete Note", 300, 200, pressable=False)
    desktop = _desktop(A=Window("Scratch note", FULL, (unpressable, BODY), focused_id=2))
    result = await _agent(desktop, [_risky(Action(kind="ax_press", element_id=1))], _approve_after(lambda: None)).run("d")
    assert result.status == "completed" and desktop.dispatched == [("click", ("A", (350.0, 215.0)))]


# ----------------------------------------------------------------------------------
# Every place input lands is bound: drag endpoints, pointer scrolling, keyboard focus
# ----------------------------------------------------------------------------------

DRAG = Action(kind="drag", from_x=350.0, from_y=215.0, to_x=70.0, to_y=415.0)


async def test_drag_binds_both_endpoints() -> None:
    desktop = _desktop()
    trash = _element(5, "AXRow", "Recently Deleted", 20, 400)

    def change_drop() -> None:
        desktop.window.elements = (DELETE, BODY, SEARCH, trash)

    result = await _agent(desktop, [_risky(DRAG)], _approve_after(change_drop)).run("drag")
    assert desktop.dispatched == [] and result.status == "declined"

    desktop = _desktop()
    result = await _agent(desktop, [_risky(DRAG)], _approve_after(lambda: None)).run("drag")
    assert result.status == "completed" and desktop.dispatched[0][0] == "drag"


async def test_scroll_without_coordinates_binds_the_element_under_the_pointer() -> None:
    desktop = _desktop()
    scroll = Action(kind="scroll", delta_y=-300)
    result = await _agent(desktop, [_risky(scroll)], _approve_after(lambda: setattr(desktop, "pointer", (50.0, 20.0)))).run("s")
    assert desktop.dispatched == [] and result.status == "declined"
    assert desktop.target_calls == 1  # bound with {"pointer": True}, not the frontmost app alone


async def test_missing_focus_refuses_keyboard_input_without_asking() -> None:
    """Codex probe 2: no focused control at capture and through approval."""
    desktop = _desktop()
    desktop.window.focused_id = None
    approve = _approve_after(lambda: None)
    result = await _agent(desktop, [_risky(Action(kind="type", text="hello"))], approve).run("type")
    assert approve.asked == [] and desktop.dispatched == []
    assert result.status == "declined" and "could not be verified" in result.summary


# ----------------------------------------------------------------------------------
# Fast path uses the same review and binding (Codex probe 1)
# ----------------------------------------------------------------------------------


def _finder() -> FakeDesktop:
    files = _element(6, "AXOutline", "Files", 0, 50)
    desktop = _desktop(
        A=Window("Documents", FULL, (files,), focused_id=6, selection=(11,)),
        B=Window("Taxes", FULL, (files,), focused_id=6, selection=(11,)),
    )
    desktop.bundle_id, desktop.app_name = "com.apple.finder", "Finder"
    return desktop


async def test_fast_path_cmd_delete_is_bound_and_refused_after_switch() -> None:
    desktop = _finder()
    approve = _approve_after(_switch_to(desktop, "B"))
    result = await _agent(desktop, [], approve, enable_fast_path=True).run("press cmd+delete")
    assert approve.asked, "Finder Cmd+Delete must still be reviewed"
    assert desktop.dispatched == [] and result.status == "declined"
    assert desktop.expects and desktop.expects[0]["query"] == {"keyboard": True}


async def test_fast_path_cmd_delete_proceeds_on_unchanged_target() -> None:
    desktop = _finder()
    result = await _agent(desktop, [], _approve_after(lambda: None), enable_fast_path=True).run("press cmd+delete")
    assert result.status == "completed" and desktop.dispatched == [("key", ("A", ("delete", ("cmd",))))]


async def test_fast_path_risky_terminal_typing_is_bound() -> None:
    prompt = _element(7, "AXTextArea", "shell", 0, 0)
    desktop = _desktop(A=Window("zsh — 1", FULL, (prompt,), focused_id=7),
                       B=Window("zsh — 2", FULL, (prompt,), focused_id=7))
    desktop.bundle_id, desktop.app_name = "com.apple.Terminal", "Terminal"
    approve = _approve_after(_switch_to(desktop, "B"))
    result = await _agent(desktop, [], approve, enable_fast_path=True).run("type rm -rf ~/Documents")
    assert approve.asked and desktop.dispatched == [] and result.status == "declined"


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
        desktop.current = "B"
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
        desktop.ax_cache = {DELETE.id: (desktop.window, SEARCH)}  # e.g. a voice prefetch replaced the cache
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
    plain = PlanTurn(explanation="Save", actions=(Action(kind="click", x=150.0, y=315.0),), done=True)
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
    assert target_query(DRAG) == {"x": 350.0, "y": 215.0, "toX": 70.0, "toY": 415.0}
    assert target_query(Action(kind="type", text="hi")) == {"keyboard": True}
    assert target_query(Action(kind="key", key="return")) == {"keyboard": True}
    assert target_query(Action(kind="scroll", delta_y=-3)) == {"pointer": True}
    assert target_query(Action(kind="scroll", delta_y=-3, x=1.0, y=2.0)) == {"x": 1.0, "y": 2.0}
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


# ----------------------------------------------------------------------------------
# Voice task approval carries its binding to the fast-path action (Codex follow-up 1)
# ----------------------------------------------------------------------------------


async def _voice(desktop: FakeDesktop, goal: str, change=None) -> str:
    desktop.on_voice_confirm = change
    agent = _agent(desktop, [], enable_fast_path=True)
    with ThreadPoolExecutor(max_workers=1) as worker:
        return await VoiceLoop(agent, Mock(), worker).command(goal, 0)


async def test_voice_typing_refused_when_reused_editor_shows_another_document() -> None:
    """Codex's probe: plain typing is not risky, so only the task approval reviews it."""
    desktop = _desktop()

    def swap_note() -> None:
        desktop.window.document, desktop.window.value = "file:///taxes", "a different note"

    reply = await _voice(desktop, "type hello", swap_note)
    assert desktop.voice_prompts == ["Run task: type hello"]
    assert desktop.dispatched == [] and reply == "Task cancelled."


async def test_voice_typing_refused_after_window_switch_between_approval_and_dispatch() -> None:
    desktop = _desktop()
    reply = await _voice(desktop, "type hello", _switch_to(desktop, "B"))
    assert desktop.dispatched == [] and reply == "Task cancelled."


async def test_voice_typing_dispatches_once_on_the_approved_target() -> None:
    desktop = _desktop()
    await _voice(desktop, "type hello")
    assert desktop.voice_prompts == ["Run task: type hello"]  # no second review for plain typing
    assert desktop.dispatched == [("type", ("A", (BODY.id, "hello")))]
    assert desktop.expects[0]["query"] == {"keyboard": True}


async def test_voice_typing_without_focus_is_refused_before_asking() -> None:
    desktop = _desktop()
    desktop.window.focused_id = None
    reply = await _voice(desktop, "type hello")
    assert desktop.voice_prompts == [] and desktop.dispatched == []
    assert "could not be verified" in reply


async def test_voice_app_launch_is_not_bound() -> None:
    """Opening an app is an intentional target change: nothing to bind, and it still works."""
    desktop = _desktop()
    desktop.window.focused_id = None
    await _voice(desktop, "open Notes", _switch_to(desktop, "B"))
    assert desktop.target_calls == 0 and desktop.dispatched == [("open_app", ("B", "Notes"))]


# ----------------------------------------------------------------------------------
# Two approvals (voice task, then risky step) must cover one native target (Codex follow-up 2)
# ----------------------------------------------------------------------------------


def _between_prompts(desktop: FakeDesktop, change) -> None:
    """Runs `change` after the task approval returns and before the step binding is captured."""
    original = desktop.configure_capture

    async def configure_then_change(**kw: Any) -> dict[str, Any]:
        change()
        return await original(**kw)

    desktop.configure_capture = configure_then_change  # type: ignore[method-assign]


async def test_voice_risky_step_refused_after_window_switch_between_prompts() -> None:
    desktop = _finder()
    _between_prompts(desktop, _switch_to(desktop, "B"))
    reply = await _voice(desktop, "press cmd+delete")
    assert desktop.dispatched == [] and reply == "Task cancelled."
    assert desktop.voice_prompts == ["Run task: press cmd+delete"]  # the step prompt never appears


async def test_voice_risky_step_refused_after_selection_change_between_prompts() -> None:
    desktop = _finder()

    def select_other() -> None:
        desktop.window.selection = (12,)

    _between_prompts(desktop, select_other)
    reply = await _voice(desktop, "press cmd+delete")
    assert desktop.dispatched == [] and reply == "Task cancelled."
    assert len(desktop.voice_prompts) == 1


async def test_voice_risky_step_refused_after_switch_during_step_prompt() -> None:
    desktop = _finder()
    changes = iter([lambda: None, _switch_to(desktop, "B")])  # task prompt, then step prompt
    reply = await _voice(desktop, "press cmd+delete", lambda: next(changes)())
    assert desktop.dispatched == [] and reply == "Task cancelled."
    assert len(desktop.voice_prompts) == 2


async def test_voice_risky_step_on_unchanged_target_asks_twice_and_dispatches_once() -> None:
    desktop = _finder()
    await _voice(desktop, "press cmd+delete")
    assert len(desktop.voice_prompts) == 2
    assert desktop.dispatched == [("key", ("A", ("delete", ("cmd",))))]
