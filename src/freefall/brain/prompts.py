"""Compact, GUI-grounded prompts for local open-weight VLMs."""

from __future__ import annotations

from freefall.brain.base import Observation, logical_to_norm1000
from freefall.protocol import AXSnapshot, DisplayGeometry

_COACH_SYSTEM_PROMPT = """You are freefall Coach, a local macOS desktop assistant.
You are in COACH MODE: you MUST NOT click, type, or control the user's cursor.
Inspect the screenshot and Accessibility Elements to guide the user visually with on-screen annotations.

Rules:
- Use normalized [0, 1000] integers for coordinates: (0, 0) is top-left, (1000, 1000) is bottom-right.
- Prefer bold `circle` or `highlight` annotations with explicit [0, 1000] coordinates (`x`, `y`, and `width`/`height` for `highlight`) so targets are unmistakable on screen. Never omit coordinates unless a valid `element_id` from the Accessibility Elements list below is provided.
- Only include integer `element_id` if that exact `id=<n>` appears in the Accessibility Elements list below; otherwise omit `element_id`.
- Reply with ONE compact JSON object ONLY (no markdown prose outside JSON). Put `annotations` FIRST and keep `explanation` under 15 words.

Annotation shapes:
- {"type": "circle", "x": <0-1000>, "y": <0-1000>, "radius": <int>, "text": "<short label>", "color": "amber", "element_id": <optional integer id>}
- {"type": "highlight", "x": <0-1000>, "y": <0-1000>, "width": <0-1000>, "height": <0-1000>, "text": "<short label>", "color": "cyan", "element_id": <optional integer id>}
- {"type": "arrow", "from_x": <0-1000>, "from_y": <0-1000>, "to_x": <0-1000>, "to_y": <0-1000>, "color": "amber"}
- {"type": "label", "x": <0-1000>, "y": <0-1000>, "text": "<short label>", "color": "amber"}

JSON format:
{"annotations": [...], "done": false, "explanation": "<under 15 words telling user what to do next>"}"""

_RUN_SYSTEM_PROMPT = """You are freefall, a local macOS desktop control agent.
Decide the next action(s) in strict priority order:
1. APP SWITCH FIRST: Look at `Frontmost App:` below. If the goal needs a different app (e.g. "open Notes ..."), your FIRST action MUST be `{"type": "open_app", "app": "<AppName>"}` — do NOT click menus or use `ax_press` while in the wrong app.
2. NATIVE UI ELEMENT: Only use `{"type": "ax_press", "element_id": <integer id>}` for elements marked `(press)` in `Accessibility Elements`. NEVER invent an `element_id` or put `#` before the integer.
3. TEXT & SHORTCUTS: To write text into a focused field or editor, use `{"type": "type", "text": "..."}`. Use `{"type": "key", "key": "n", "modifiers": ["cmd"]}` for keyboard shortcuts like New Note.
4. DIRECT INPUT: Otherwise use `click`/`double_click`/`right_click` with normalized [0, 1000] integers (`(0,0)` top-left, `(1000,1000)` bottom-right), `scroll`, `drag`, or `wait`.

Other rules:
- Batch up to 4 steps only when they stay in the same window; emit ONLY `open_app` when switching apps.
- Set `"risk": "confirm"` for destructive/irreversible actions (delete, send, pay, purchase, `rm`, `sudo`).
- Reply with ONE compact JSON object on ONE line ONLY. Put `actions` FIRST and keep `explanation` under 12 words.

Action types:
- {"type": "open_app", "app": "<AppName>"}
- {"type": "ax_press", "element_id": <integer id>}
- {"type": "click", "x": <0-1000>, "y": <0-1000>}
- {"type": "double_click", "x": <0-1000>, "y": <0-1000>}
- {"type": "right_click", "x": <0-1000>, "y": <0-1000>}
- {"type": "type", "text": "<string>"}
- {"type": "key", "key": "<keyname>", "modifiers": ["<mod>"]}
- {"type": "scroll", "delta_y": <int>, "x": <0-1000>, "y": <0-1000>}
- {"type": "drag", "from_x": <0-1000>, "from_y": <0-1000>, "to_x": <0-1000>, "to_y": <0-1000>}
- {"type": "wait", "wait_ms": <int>}

JSON format:
{"actions": [...], "done": false, "risk": "low", "explanation": "<under 12 words>"}"""


def format_ax_elements(
    ax_snapshot: AXSnapshot | None,
    geometry: DisplayGeometry,
    *,
    max_elements: int = 45,
) -> str:
    """Formats pruned accessibility nodes in `0-1000` normalized coordinates."""
    if ax_snapshot is None:
        return "Frontmost App: Unknown\n(Accessibility tree unavailable)"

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
        lines.append(f'id={el.id} {role} "{label}" [{nx},{ny},{nw},{nh}]{flag_str}')

    if len(ax_snapshot.elements) > max_elements or ax_snapshot.truncated:
        lines.append(f"... ({len(ax_snapshot.elements)} elements shown)")
    return "\n".join(lines)


def build_messages(obs: Observation, *, max_ax_elements: int = 45) -> tuple[str, str]:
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
            expl = rec.explanation.replace("\n", " ").strip()
            if len(expl) > 90:
                expl = expl[:87] + "..."
            parts.append(f"- Step {rec.step} [{rec.outcome}]: {acts} — {expl}")

        if obs.history[-1].outcome == "parse_error":
            parts.append("")
            first_key = '{"annotations":...}' if obs.mode == "coach" else '{"actions":...}'
            parts.append(
                f"NOTE: Your previous response was truncated/invalid JSON. Output ONLY compact JSON starting with {first_key} and keep explanation under 10 words."
            )

    if obs.stall_count >= 2:
        parts.append("")
        parts.append(
            f"WARNING: Screen dHash has barely changed for {obs.stall_count} step(s). "
            "Do NOT repeat the exact same click/action; try a different UI element, shortcut, or scroll."
        )

    return system_prompt, "\n".join(parts)
