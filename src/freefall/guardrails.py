"""Three-layer destructive-action guardrails (Model Risk + AX Inspection + Terminal Patterns)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from freefall.brain.base import Action
from freefall.protocol import AXElement, AXSnapshot, FreefallError

if TYPE_CHECKING:
    from freefall.client import FreefallClient

TERMINAL_BUNDLE_IDS: frozenset[str] = frozenset(
    {
        "com.apple.Terminal",
        "com.googlecode.iterm2",
        "com.mitchellh.ghostty",
        "dev.warp.Warp-Stable",
        "net.kovidgoyal.kitty",
        "org.alacritty",
        "co.zeit.hyper",
        "com.github.wez.wezterm",
        "com.microsoft.VSCode",
        "com.todesktop.230313mzl4w4u92",
    }
)

_TERMINAL_NAME_RE = re.compile(r"(terminal|iterm|ghostty|warp|kitty|alacritty)", re.IGNORECASE)

_DESTRUCTIVE_UI_RE = re.compile(
    r"\b(delete|remove|erase|trash|destroy|format|send|pay|purchase|"
    r"buy\s+now|place\s+order|checkout|submit\s+order|transfer|wire|"
    r"unsubscribe|revoke|empty\s+trash)\b",
    re.IGNORECASE,
)

_DANGEROUS_SHELL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm command", re.compile(r"\brm\s+", re.IGNORECASE)),
    ("sudo privilege escalation", re.compile(r"\bsudo\b", re.IGNORECASE)),
    ("forced git push", re.compile(r"\bgit\s+push\b.*(--force|-f\b)", re.IGNORECASE)),
    ("filesystem mkfs", re.compile(r"\bmkfs\b", re.IGNORECASE)),
    ("raw block copy dd", re.compile(r"\bdd\s+if=", re.IGNORECASE)),
    ("piped remote script execution", re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh)\b", re.IGNORECASE)),
    ("recursive world-writable chmod 777", re.compile(r"\bchmod\s+-R\s+777\b", re.IGNORECASE)),
    ("diskutil erase", re.compile(r"\bdiskutil\s+erase\b", re.IGNORECASE)),
    ("device redirection", re.compile(r">\s*/dev/", re.IGNORECASE)),
)


@dataclass(frozen=True, slots=True)
class GuardrailDecision:
    """Result of evaluating an action across all three guardrail layers."""

    requires_confirmation: bool
    reasons: tuple[str, ...] = ()
    target_label: str | None = None


def is_terminal_app(ax_snapshot: AXSnapshot | None) -> bool:
    if ax_snapshot is None:
        return False
    if ax_snapshot.bundle_id and ax_snapshot.bundle_id in TERMINAL_BUNDLE_IDS:
        return True
    return bool(_TERMINAL_NAME_RE.search(ax_snapshot.app_name))


def _find_ax_element_by_id(ax_snapshot: AXSnapshot | None, element_id: int | None) -> AXElement | None:
    if ax_snapshot is None or element_id is None:
        return None
    for el in ax_snapshot.elements:
        if el.id == element_id:
            return el
    return None


def _find_ax_element_at(ax_snapshot: AXSnapshot | None, x: float, y: float) -> AXElement | None:
    if ax_snapshot is None:
        return None
    best: AXElement | None = None
    best_area = float("inf")
    for el in ax_snapshot.elements:
        f = el.frame
        if f.x <= x <= (f.x + f.width) and f.y <= y <= (f.y + f.height):
            area = f.width * f.height
            if area < best_area:
                best_area = area
                best = el
    return best


async def evaluate_action(
    action: Action,
    *,
    turn_risk: str = "low",
    ax_snapshot: AXSnapshot | None = None,
    client: FreefallClient | None = None,
) -> GuardrailDecision:
    """Inspects an action across model risk, AX target labels, and terminal/Finder patterns."""
    reasons: list[str] = []
    target_label: str | None = None

    # Layer 1: Model-emitted risk signal
    if turn_risk == "confirm" or action.risk == "confirm":
        reasons.append(action.reason or "Model flagged this step as high-consequence.")

    # Layer 2: AXUIElement target inspection
    target_elem: AXElement | None = None
    if action.kind == "ax_press" and action.element_id is not None:
        target_elem = _find_ax_element_by_id(ax_snapshot, action.element_id)
    elif action.kind in ("click", "double_click", "right_click") and action.x is not None and action.y is not None:
        if client is not None:
            try:
                target_elem = await client.ax_element_at(action.x, action.y)
            except (FreefallError, OSError):
                target_elem = _find_ax_element_at(ax_snapshot, action.x, action.y)
        else:
            target_elem = _find_ax_element_at(ax_snapshot, action.x, action.y)

    if target_elem is not None:
        combined_parts = [p for p in (target_elem.title, target_elem.description, target_elem.value) if p]
        combined = " ".join(combined_parts).strip()
        if combined:
            target_label = combined
            match = _DESTRUCTIVE_UI_RE.search(combined)
            if match:
                reasons.append(f'Target UI element "{combined}" matched destructive keyword "{match.group(1)}".')

    # Layer 3: Terminal command & Finder shortcut patterns
    if action.kind == "type" and action.text and is_terminal_app(ax_snapshot):
        for desc, pattern in _DANGEROUS_SHELL_PATTERNS:
            if pattern.search(action.text):
                reasons.append(f"Dangerous terminal command ({desc}): {action.text.strip()}")
                break

    if (
        action.kind == "key"
        and action.key in ("delete", "backspace")
        and "cmd" in action.modifiers
        and ax_snapshot is not None
        and ax_snapshot.bundle_id == "com.apple.finder"
    ):
        reasons.append("Finder Cmd+Delete moves selected items to Trash.")

    return GuardrailDecision(
        requires_confirmation=bool(reasons),
        reasons=tuple(reasons),
        target_label=target_label,
    )
