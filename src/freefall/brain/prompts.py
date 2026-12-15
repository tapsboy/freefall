"""Compact, GUI-grounded prompts for local open-weight VLMs."""

from __future__ import annotations

from freefall.brain.base import Observation, logical_to_norm1000
from freefall.protocol import AXSnapshot, DisplayGeometry

_COACH_SYSTEM_PROMPT = """You are freefall Coach, a local macOS desktop assistant.
You are in COACH MODE: you MUST NOT click, type, or control the user's cursor.
Instead, inspect the screenshot and accessibility elements to guide the user visually with on-screen annotations.

Coordinate system:
- Use normalized [0, 1000] integers for screen coordinates: (0, 0) is top-left, (1000, 1000) is bottom-right.
- When an element in the Accessibility List matches your target, include its `element_id` so the annotation snaps cleanly.

Reply with ONE valid JSON object ONLY (no markdown prose outside the JSON):
{
  "explanation": "1-2 concise sentences telling the user what to do next",
  "annotations": [
    {"type": "circle", "x": 500, "y": 300, "radius": 35, "text": "Click here", "color": "amber", "element_id": 4},
    {"type": "highlight", "x": 100, "y": 200, "width": 120, "height": 40, "text": "Target", "color": "cyan", "element_id": 7},
    {"type": "arrow", "from_x": 450, "from_y": 250, "to_x": 500, "to_y": 300, "color": "amber"},
    {"type": "label", "x": 500, "y": 150, "text": "Step 1", "color": "amber"}
  ],
  "done": false,
  "summary": "optional short summary when done=true"
}"""

_RUN_SYSTEM_PROMPT = """You are freefall, a local macOS desktop control agent.
Given the user's goal, current screenshot, accessibility tree, and recent steps, output the next safe step(s).

Coordinate system:
- Use normalized [0, 1000] integers for screen coordinates: (0, 0) is top-left, (1000, 1000) is bottom-right.
- Prefer `ax_press` with `element_id` when a clear matching element exists in the Accessibility List; otherwise use pixel `click` / `double_click` / `right_click`.
- You may batch up to 4 tightly coupled actions in one turn (for example: click a text field, type text, press return). Stop batching whenever the screen layout will change significantly (opening a dialog, switching apps, submitting a form).
- If an action could delete data, send a message/email, make a payment/purchase, or run a destructive shell command, set `"risk": "confirm"`.

Allowed action objects:
- {"type": "ax_press", "element_id": 4}
- {"type": "click", "x": 500, "y": 300}
- {"type": "double_click", "x": 500, "y": 300}
- {"type": "right_click", "x": 500, "y": 300}
- {"type": "type", "text": "hello"}
- {"type": "key", "key": "return", "modifiers": ["cmd"]}
- {"type": "scroll", "delta_y": -300, "x": 500, "y": 500}
- {"type": "drag", "from_x": 200, "from_y": 200, "to_x": 400, "to_y": 400}
- {"type": "wait", "wait_ms": 600}

Reply with ONE valid JSON object ONLY (no markdown prose outside the JSON):
{
  "explanation": "Brief reason for this step",
  "actions": [ ... ],
  "annotations": [ {"type": "circle", "x": 500, "y": 300, "color": "cyan"} ],
  "risk": "low",
  "done": false,
  "summary": "optional final result when done=true"
}"""


def format_ax_elements(
    ax_snapshot: AXSnapshot | None,
    geometry: DisplayGeometry,
    *,
    max_elements: int = 80,
) -> str:
    """Formats pruned accessibility nodes in `0-1000` normalized coordinates."""
    if ax_snapshot is None:
        return "(Accessibility tree unavailable)"

    header = f"Frontmost App: {ax_snapshot.app_name}"
    if ax_snapshot.bundle_id:
        header += f" ({ax_snapshot.bundle_id})"
    if ax_snapshot.window_title:
        header += f" | Window: {ax_snapshot.window_title}"

    if not ax_snapshot.elements:
        return f"{header}\n(No interactive AX elements reported)"

    lines = [header, "Accessibility Elements (id | role | label | [x, y, w, h] in 0-1000):"]
    for el in ax_snapshot.elements[:max_elements]:
        role = el.role.removeprefix("AX")
        label = (el.display_label or "").replace("\n", " ").strip()
        if len(label) > 60:
            label = label[:57] + "..."
        nx, ny = logical_to_norm1000(el.frame.x, el.frame.y, geometry)
        nw = int(round((el.frame.width / max(1.0, geometry.width)) * 1000.0))
        nh = int(round((el.frame.height / max(1.0, geometry.height)) * 1000.0))
        flags: list[str] = []
        if el.focused:
            flags.append("focused")
        if not el.enabled:
            flags.append("disabled")
        if "AXPress" in el.actions:
            flags.append("press")
        flag_str = f" ({','.join(flags)})" if flags else ""
        lines.append(f'#{el.id} {role} "{label}" [{nx},{ny},{nw},{nh}]{flag_str}')

    if len(ax_snapshot.elements) > max_elements or ax_snapshot.truncated:
        lines.append(f"... ({len(ax_snapshot.elements)} elements shown)")
    return "\n".join(lines)


def build_messages(obs: Observation, *, max_ax_elements: int = 80) -> tuple[str, str]:
    """Builds `(system_prompt, user_prompt)` for the current observation."""
    system_prompt = _COACH_SYSTEM_PROMPT if obs.mode == "coach" else _RUN_SYSTEM_PROMPT

    geom = obs.frame.geometry
    parts = [
        f"Goal: {obs.goal}",
        f"Display: {geom.width:.0f}x{geom.height:.0f} logical pts (capture {geom.capture_width}x{geom.capture_height}px)",
        "",
        format_ax_elements(obs.ax_snapshot, geom, max_elements=max_ax_elements),
    ]

    if obs.history:
        parts.append("")
        parts.append("Recent Steps:")
        for rec in obs.history:
            acts = ", ".join(rec.actions) if rec.actions else "(observe/annotate)"
            parts.append(f"- Step {rec.step} [{rec.outcome}]: {acts} — {rec.explanation}")

    if obs.stall_count >= 2:
        parts.append("")
        parts.append(
            f"WARNING: Screen dHash has barely changed for {obs.stall_count} step(s). "
            "Do NOT repeat the exact same click/action; try a different UI element, shortcut, or scroll."
        )

    return system_prompt, "\n".join(parts)
