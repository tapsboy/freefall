"""Zero-VLM deterministic fast-path for trivial single-step desktop commands."""

from __future__ import annotations

import re
from dataclasses import dataclass

from freefall.brain.base import Action

_COMPOUND_RE = re.compile(r"(\band\b|\bthen\b|[;,\n])", re.IGNORECASE)
_OPEN_APP_RE = re.compile(r"^(?:open|launch)\s+([A-Za-z0-9 ._-]{1,40})$", re.IGNORECASE)
_LEADING_OPEN_RE = re.compile(
    r"^(?:open|launch)\s+([A-Za-z0-9 ._-]{1,40}?)(?:\s+(?:and|then)\s+|\s*,\s*)(.+)$",
    re.IGNORECASE,
)
_SCROLL_RE = re.compile(r"^scroll\s+(up|down|left|right)(?:\s+(\d+))?$", re.IGNORECASE)
_TYPE_RE = re.compile(r'^type\s+["\']?(.+?)["\']?$', re.IGNORECASE)
_PRESS_RE = re.compile(r"^press\s+([a-z0-9+_-]+)$", re.IGNORECASE)

_MODIFIER_ALIASES = {
    "cmd": "cmd",
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "shift": "shift",
    "alt": "alt",
    "opt": "alt",
    "option": "alt",
    "ctrl": "ctrl",
    "control": "ctrl",
}


@dataclass(frozen=True, slots=True)
class FastPathPlan:
    """Deterministic single-turn plan executed without loading or invoking the VLM."""

    explanation: str
    shell_open_app: str | None = None
    actions: tuple[Action, ...] = ()


def match_fast_path(goal: str) -> FastPathPlan | None:
    """Matches trivial single-step instructions; returns `None` for anything needing vision."""
    text = goal.strip()
    if not text or _COMPOUND_RE.search(text):
        return None

    m_open = _OPEN_APP_RE.match(text)
    if m_open:
        app_name = m_open.group(1).strip()
        if app_name:
            return FastPathPlan(
                explanation=f"Opening {app_name} directly (zero-VLM fast-path).",
                shell_open_app=app_name,
            )

    m_scroll = _SCROLL_RE.match(text)
    if m_scroll:
        direction = m_scroll.group(1).lower()
        amount = max(20, min(int(m_scroll.group(2) or 320), 2000))
        dx, dy = 0, 0
        if direction == "down":
            dy = -amount
        elif direction == "up":
            dy = amount
        elif direction == "right":
            dx = -amount
        elif direction == "left":
            dx = amount
        return FastPathPlan(
            explanation=f"Scrolling {direction} by {amount}px (zero-VLM fast-path).",
            actions=(Action(kind="scroll", delta_x=dx, delta_y=dy),),
        )

    m_type = _TYPE_RE.match(text)
    if m_type:
        payload = m_type.group(1)
        if payload:
            return FastPathPlan(
                explanation="Typing text directly (zero-VLM fast-path).",
                actions=(Action(kind="type", text=payload),),
            )

    m_press = _PRESS_RE.match(text)
    if m_press:
        raw_parts = [p.strip().lower() for p in m_press.group(1).split("+") if p.strip()]
        if raw_parts:
            mods: list[str] = []
            key = raw_parts[-1]
            valid = True
            for p in raw_parts[:-1]:
                mapped = _MODIFIER_ALIASES.get(p)
                if mapped is None:
                    valid = False
                    break
                mods.append(mapped)
            if valid and key not in _MODIFIER_ALIASES:
                return FastPathPlan(
                    explanation=f"Pressing {m_press.group(1).lower()} (zero-VLM fast-path).",
                    actions=(Action(kind="key", key=key, modifiers=tuple(mods)),),
                )

    return None


def split_leading_open_app(goal: str) -> tuple[str, str] | None:
    """Extracts a leading `open <App> and/then <rest>` prefix so the target app opens before VLM turn 1."""
    text = goal.strip()
    m = _LEADING_OPEN_RE.match(text)
    if not m:
        return None
    app_name = m.group(1).strip()
    remaining = m.group(2).strip()
    if not app_name or not remaining:
        return None
    if re.search(r"\b(?:and|then)\b", app_name, re.IGNORECASE):
        return None
    return (app_name, remaining)
