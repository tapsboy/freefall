"""Phase III-B stale-approval protection: bind a confirmed action to the target the user reviewed.

Flow for any action that needs confirmation:

1. ``capture_expectation`` observes the target with ``ax.target`` *before* the approval prompt
   and checks it against the accessibility snapshot the model planned from.
2. While the HUD prompt is up, ``freefall-core`` cancels voice approval if the focused window or
   control changes (``VoiceApproval.swift``).
3. The action is dispatched with ``expect``; ``freefall-core`` re-observes the target immediately
   before injecting input and refuses with ``TARGET_CHANGED`` or ``TARGET_UNVERIFIED``.

Every path that cannot verify the target refuses to act. ``ax.target`` never replaces the
``ax.snapshot`` element cache, so ``ax_press`` ids stay bound to the planned snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .brain.base import Action
from .protocol import AXElement, AXSnapshot, FreefallError, FreefallRPCError

# Must match TargetGuard.frameTolerance in core/Sources/FreefallCoreLib/TargetGuard.swift.
FRAME_TOLERANCE = 4.0


def target_query(action: Action) -> dict[str, Any] | None:
    """What ``ax.target`` should resolve for this action; ``None`` when it has no UI target.

    Must name every place the input will actually land: both drag endpoints, the pointer for a
    scroll without coordinates, and the focused control for keyboard input.
    """
    if action.kind in ("click", "double_click", "right_click") and action.x is not None and action.y is not None:
        return {"x": action.x, "y": action.y}
    if action.kind == "drag" and None not in (action.from_x, action.from_y, action.to_x, action.to_y):
        return {"x": action.from_x, "y": action.from_y, "toX": action.to_x, "toY": action.to_y}
    if action.kind == "ax_press" and action.element_id is not None:
        return {"id": action.element_id}
    if action.kind == "scroll":
        if action.x is not None and action.y is not None:
            return {"x": action.x, "y": action.y}
        return {"pointer": True}  # scrolling lands under the pointer, not in the frontmost app
    if action.kind in ("type", "key"):
        return {"keyboard": True}  # requires a focused control as positive evidence
    return None  # open_app, move, wait: no UI target to bind


def _same_frame(a: Any, b: Any) -> bool:
    try:
        return all(abs(float(a[k]) - float(getattr(b, k))) <= FRAME_TOLERANCE for k in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return False


def plan_mismatch(observed: dict[str, Any], action: Action, ax_snapshot: AXSnapshot | None) -> str | None:
    """Reason the observed target differs from the screen the model planned on, or ``None``."""
    if ax_snapshot is None:
        return "No accessibility snapshot from planning, so the target cannot be verified."
    if observed.get("pid") != ax_snapshot.pid:
        return "The frontmost app changed since planning."
    if observed.get("windowTitle") != ax_snapshot.window_title:
        return "The window or document changed since planning."
    if action.kind == "ax_press":
        planned: AXElement | None = next((e for e in ax_snapshot.elements if e.id == action.element_id), None)
        element = observed.get("element") or {}
        # The id cache is shared: another ax.snapshot may have renumbered it.
        if planned is None or element.get("role") != planned.role or not _same_frame(element.get("frame"), planned.frame):
            return "The planned element is no longer the element with that id."
    return None


@dataclass(frozen=True, slots=True)
class TargetCheck:
    """Result of observing a target before asking for approval.

    * ``expect`` set: send it with the action.
    * neither set: the action has no UI target to bind (``open_app``, ``move``, ``wait``).
    * ``refusal`` set: do not ask for approval or act. ``replan`` says whether the screen merely
      moved on since planning (safe to observe and plan again) or the target is unverifiable.
    """

    expect: dict[str, Any] | None = None
    refusal: str | None = None
    replan: bool = False


async def capture_expectation(
    client: Any, action: Action, ax_snapshot: AXSnapshot | None, *, same_as: str | None = None
) -> TargetCheck:
    """Observe the target an action will hit. Yield and Stop errors propagate unchanged.

    With `same_as` (an earlier binding token for this action), freefall-core binds only if the
    target is still that earlier native target.
    """
    query = target_query(action)
    if query is None:
        return TargetCheck()
    if not hasattr(client, "ax_target"):
        return TargetCheck(refusal="This freefall-core cannot verify targets. Rebuild and restart the daemon.")
    try:
        continuity = {"sameAs": same_as} if same_as else {}
        observed = await client.ax_target(**query, bind=True, **continuity)
    except FreefallRPCError as exc:
        if exc.is_yielded or exc.is_stopped:
            raise
        return TargetCheck(refusal=f"The target could not be verified: {exc.message}")
    except (FreefallError, OSError) as exc:
        return TargetCheck(refusal=f"The target could not be verified: {exc}")
    if not isinstance(observed, dict) or not isinstance(observed.get("token"), str):
        return TargetCheck(refusal="The target could not be verified: unexpected ax.target response.")
    if query.get("keyboard") and not observed.get("focused"):
        return TargetCheck(refusal="No focused control is known to receive the keyboard input.")
    reason = plan_mismatch(observed, action, ax_snapshot)
    if reason:
        return TargetCheck(refusal=reason, replan=ax_snapshot is not None)
    return TargetCheck(expect={"query": query, "target": observed})
