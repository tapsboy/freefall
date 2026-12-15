"""Pluggable Brain protocol, model profiles, coordinate conversion, and turn parser."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from freefall.protocol import AXElement, AXSnapshot, CapturedFrame, DisplayGeometry

BrainMode = Literal["coach", "run"]
RiskLevel = Literal["low", "confirm"]
CoordSpace = Literal["norm1000", "logical"]

MAX_ACTIONS_PER_TURN = 4
MAX_ANNOTATIONS_PER_TURN = 6

MODEL_PROFILES: dict[str, str] = {
    "fast": "mlx-community/Qwen3-VL-2B-Instruct-4bit",
    "balanced": "mlx-community/Qwen3-VL-4B-Instruct-4bit",
    "smart": "mlx-community/Qwen4-35B-A3B-4bit",
    "gui": "mlx-community/UI-TARS-1.5-7B-4bit",
}


def resolve_model_id(model: str | None = None, profile: str = "fast") -> str:
    """Resolves a Hugging Face MLX model repo ID from an explicit `--model` or preset profile."""
    if model and model.strip():
        return model.strip()
    key = profile.strip().lower()
    if key not in MODEL_PROFILES:
        valid = ", ".join(MODEL_PROFILES)
        raise ValueError(f"Unknown model profile '{profile}'. Expected one of: {valid}")
    return MODEL_PROFILES[key]


@dataclass(frozen=True, slots=True)
class StepRecord:
    """Compact summary of one completed agent turn for sliding-window context."""

    step: int
    mode: BrainMode
    explanation: str
    actions: tuple[str, ...]
    dhash_before: str
    dhash_after: str | None = None
    outcome: str = "ok"


@dataclass(frozen=True, slots=True)
class Observation:
    """Everything the Brain needs to plan the next turn."""

    goal: str
    mode: BrainMode
    frame: CapturedFrame
    ax_snapshot: AXSnapshot | None = None
    history: tuple[StepRecord, ...] = ()
    stall_count: int = 0
    voice: bool = False
    conversation: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Action:
    """A single desktop control action in canonical logical display points."""

    kind: Literal[
        "open_app",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "ax_press",
        "wait",
    ]
    app: str | None = None
    x: float | None = None
    y: float | None = None
    from_x: float | None = None
    from_y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    element_id: int | None = None
    text: str | None = None
    key: str | None = None
    modifiers: tuple[str, ...] = ()
    delta_x: int = 0
    delta_y: int = 0
    duration_ms: int = 250
    wait_ms: int = 500
    risk: RiskLevel = "low"
    reason: str | None = None

    def dedup_key(self) -> tuple[Any, ...]:
        """Quantizes coordinates to 4 px buckets for duplicate-action suppression."""

        def _q(val: float | None) -> int | None:
            return round(val / 4.0) * 4 if val is not None else None

        return (
            self.kind,
            self.app,
            _q(self.x),
            _q(self.y),
            _q(self.from_x),
            _q(self.from_y),
            _q(self.to_x),
            _q(self.to_y),
            self.element_id,
            self.text,
            self.key,
            self.modifiers,
            self.delta_x,
            self.delta_y,
        )

    def summary(self) -> str:
        """Human-readable single-line description for logs and confirmation prompts."""
        if self.kind == "open_app":
            return f"open_app({self.app})"
        if self.kind in ("click", "double_click", "right_click", "move"):
            if self.x is not None and self.y is not None:
                return f"{self.kind}({self.x:.0f}, {self.y:.0f})"
            if self.element_id is not None:
                return f"{self.kind}(#{self.element_id})"
            return self.kind
        if self.kind == "drag":
            return (
                f"drag({(self.from_x or 0):.0f},{(self.from_y or 0):.0f}"
                f"->{(self.to_x or 0):.0f},{(self.to_y or 0):.0f})"
            )
        if self.kind == "scroll":
            return f"scroll(dx={self.delta_x}, dy={self.delta_y})"
        if self.kind == "type":
            preview = (self.text or "").replace("\n", "\\n")
            if len(preview) > 36:
                preview = preview[:33] + "..."
            return f'type("{preview}")'
        if self.kind == "key":
            combo = "+".join([*self.modifiers, self.key or ""])
            return f"key({combo})"
        if self.kind == "ax_press":
            return f"ax_press(#{self.element_id})"
        if self.kind == "wait":
            return f"wait({self.wait_ms}ms)"
        return self.kind


@dataclass(frozen=True, slots=True)
class AnnotationSpec:
    """HUD annotation specification in canonical logical display points."""

    kind: Literal["circle", "highlight", "arrow", "label", "reticle"]
    x: float | None = None
    y: float | None = None
    width: float | None = None
    height: float | None = None
    radius: float | None = None
    from_x: float | None = None
    from_y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    text: str | None = None
    color: str | None = None
    ttl_ms: int | None = None
    element_id: int | None = None


@dataclass(frozen=True, slots=True)
class PlanTurn:
    """Structured plan emitted by a Brain backend for one observation."""

    explanation: str
    actions: tuple[Action, ...] = ()
    annotations: tuple[AnnotationSpec, ...] = ()
    done: bool = False
    parse_error: bool = False
    summary: str | None = None
    risk: RiskLevel = "low"
    raw_text: str = ""
    latency_ms: float = 0.0
    tokens_per_sec: float | None = None


@runtime_checkable
class Brain(Protocol):
    """Protocol implemented by all swappable local/mock VLM backends."""

    model_id: str

    async def plan(self, obs: Observation) -> PlanTurn: ...

    async def close(self) -> None: ...


# ----------------------------------------------------------------------
# Coordinate Helpers (0-1000 VLM Space <-> Canonical Logical Points)
# ----------------------------------------------------------------------


def norm1000_to_logical(nx: float, ny: float, geom: DisplayGeometry) -> tuple[float, float]:
    """Converts normalized `[0, 1000]` coordinates into canonical top-left logical points."""
    clamped_x = min(max(float(nx), 0.0), 1000.0)
    clamped_y = min(max(float(ny), 0.0), 1000.0)
    return (
        geom.origin_x + (clamped_x / 1000.0) * geom.width,
        geom.origin_y + (clamped_y / 1000.0) * geom.height,
    )


def logical_to_norm1000(x: float, y: float, geom: DisplayGeometry) -> tuple[int, int]:
    """Converts canonical logical points into clamped `[0, 1000]` integers."""
    if geom.width <= 0 or geom.height <= 0:
        return (0, 0)
    nx = ((float(x) - geom.origin_x) / geom.width) * 1000.0
    ny = ((float(y) - geom.origin_y) / geom.height) * 1000.0
    return (
        int(round(min(max(nx, 0.0), 1000.0))),
        int(round(min(max(ny, 0.0), 1000.0))),
    )


def _find_ax_element(ax_snapshot: AXSnapshot | None, element_id: int | None) -> AXElement | None:
    if ax_snapshot is None or element_id is None:
        return None
    for elem in ax_snapshot.elements:
        if elem.id == element_id:
            return elem
    return None


def snap_annotation_to_ax(
    spec: AnnotationSpec,
    ax_snapshot: AXSnapshot | None,
    *,
    max_margin_px: float = 16.0,
) -> AnnotationSpec:
    """Snaps a model-proposed annotation onto matching `AXUIElement` bounds when clear."""
    if ax_snapshot is None or not ax_snapshot.elements:
        return spec

    target: AXElement | None = _find_ax_element(ax_snapshot, spec.element_id)

    if target is None and spec.kind in ("circle", "highlight", "reticle") and spec.x is not None and spec.y is not None:
        cx, cy = spec.x, spec.y
        if spec.kind == "highlight" and spec.width is not None and spec.height is not None:
            cx = spec.x + spec.width / 2.0
            cy = spec.y + spec.height / 2.0

        best_area = float("inf")
        for elem in ax_snapshot.elements:
            f = elem.frame
            # Skip huge container/scroll rects so we only snap onto compact UI controls.
            if f.width <= 1 or f.height <= 1 or f.width > 450 or f.height > 160:
                continue
            if (
                (f.x - max_margin_px) <= cx <= (f.x + f.width + max_margin_px)
                and (f.y - max_margin_px) <= cy <= (f.y + f.height + max_margin_px)
            ):
                area = f.width * f.height
                if area < best_area:
                    best_area = area
                    target = elem

    if target is None:
        return spec

    f = target.frame
    if spec.kind == "highlight":
        return AnnotationSpec(
            kind=spec.kind,
            x=f.x,
            y=f.y,
            width=f.width,
            height=f.height,
            text=spec.text,
            color=spec.color,
            ttl_ms=spec.ttl_ms,
            element_id=target.id,
        )
    if spec.kind in ("circle", "label", "reticle"):
        radius = spec.radius
        if spec.kind == "circle" and radius is None:
            radius = min(max(max(f.width, f.height) / 2.0 + 8.0, 22.0), 64.0)
        return AnnotationSpec(
            kind=spec.kind,
            x=f.center_x,
            y=f.center_y,
            radius=radius,
            text=spec.text,
            color=spec.color,
            ttl_ms=spec.ttl_ms,
            element_id=target.id,
        )
    return spec


# ----------------------------------------------------------------------
# Tolerant JSON Output Parsing
# ----------------------------------------------------------------------

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)

_OPEN_APP_NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,50}$")

_ALLOWED_ACTIONS = frozenset(
    {
        "open_app",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "ax_press",
        "wait",
    }
)
_ALLOWED_ANNOTATIONS = frozenset({"circle", "highlight", "arrow", "label", "reticle"})


_PLAN_KEYS = frozenset({"actions", "annotations", "done", "explanation", "summary"})


def _repair_json_candidate(raw: str) -> str:
    """Repairs common lightweight VLM JSON glitches (`#1` unquoted ints, trailing commas, unclosed brackets)."""
    text = re.sub(r":\s*#(\d+)\b", r": \1", raw)
    text = re.sub(r",\s*([}\]])", r"\1", text)

    stack: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_str:
            escaped = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]"):
                if stack and stack[-1] == ch:
                    stack.pop()

    if not in_str and 1 <= len(stack) <= 4:
        text = text + "".join(reversed(stack))
    return text


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    if not cleaned:
        return None

    fenced = _FENCED_JSON_RE.search(cleaned)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(cleaned)

    for candidate in candidates:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    for candidate in candidates:
        repaired = _repair_json_candidate(candidate)
        if repaired != candidate:
            try:
                obj = json.loads(repaired)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass

    first_brace = cleaned.find("{")
    if first_brace != -1:
        tail = cleaned[first_brace:]
        repaired_tail = _repair_json_candidate(tail)
        try:
            obj = json.loads(repaired_tail)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # Fallback: scan for embedded balanced JSON objects `{ ... }`, preferring plan dicts.
    found_dicts: list[dict[str, Any]] = []
    start = first_brace
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for idx in range(start, len(cleaned)):
            ch = cleaned[idx]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_str:
                escaped = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        snippet = cleaned[start : idx + 1]
                        for attempt in (snippet, _repair_json_candidate(snippet)):
                            try:
                                obj = json.loads(attempt)
                                if isinstance(obj, dict):
                                    found_dicts.append(obj)
                                    if _PLAN_KEYS.intersection(obj.keys()):
                                        return obj
                                    break
                            except json.JSONDecodeError:
                                pass
                        break
        start = cleaned.find("{", start + 1)

    return found_dicts[0] if found_dicts else None


def _as_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _as_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        val = val.strip().lstrip("#")
        if not val:
            return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _convert_point(
    raw_x: float | None,
    raw_y: float | None,
    geom: DisplayGeometry,
    coord_space: CoordSpace,
) -> tuple[float | None, float | None]:
    if raw_x is None or raw_y is None:
        return (None, None)
    if coord_space == "norm1000":
        return norm1000_to_logical(raw_x, raw_y, geom)
    return (raw_x, raw_y)


def _convert_size(
    raw_w: float | None,
    raw_h: float | None,
    geom: DisplayGeometry,
    coord_space: CoordSpace,
) -> tuple[float | None, float | None]:
    if raw_w is None or raw_h is None:
        return (None, None)
    if coord_space == "norm1000":
        return (
            max(1.0, (float(raw_w) / 1000.0) * geom.width),
            max(1.0, (float(raw_h) / 1000.0) * geom.height),
        )
    return (max(1.0, float(raw_w)), max(1.0, float(raw_h)))


def _parse_action(
    item: dict[str, Any],
    geom: DisplayGeometry,
    ax_snapshot: AXSnapshot | None,
    coord_space: CoordSpace,
) -> Action | None:
    raw_kind = str(item.get("type") or item.get("kind") or item.get("action") or "").strip().lower()
    if raw_kind not in _ALLOWED_ACTIONS:
        return None

    app_name: str | None = None
    if raw_kind == "open_app":
        raw_app = str(item.get("app") or item.get("name") or item.get("text") or "").strip()
        if not _OPEN_APP_NAME_RE.match(raw_app):
            return None
        app_name = raw_app

    elem_id = _as_int(item.get("element_id") if "element_id" in item else item.get("id"))
    if raw_kind == "ax_press":
        if elem_id is None:
            return None
        if ax_snapshot is not None and _find_ax_element(ax_snapshot, elem_id) is None:
            return None

    x, y = _convert_point(_as_float(item.get("x")), _as_float(item.get("y")), geom, coord_space)

    if (x is None or y is None) and elem_id is not None and raw_kind in ("click", "double_click", "right_click", "move"):
        elem = _find_ax_element(ax_snapshot, elem_id)
        if elem is not None:
            x, y = elem.frame.center_x, elem.frame.center_y

    fx, fy = _convert_point(_as_float(item.get("from_x") or item.get("fromX")), _as_float(item.get("from_y") or item.get("fromY")), geom, coord_space)
    tx, ty = _convert_point(_as_float(item.get("to_x") or item.get("toX")), _as_float(item.get("to_y") or item.get("toY")), geom, coord_space)

    raw_mods = item.get("modifiers") or item.get("mods") or ()
    modifiers = tuple(str(m).strip().lower() for m in raw_mods if str(m).strip()) if isinstance(raw_mods, (list, tuple)) else ()

    raw_risk = str(item.get("risk") or "low").strip().lower()
    risk: RiskLevel = "confirm" if raw_risk == "confirm" else "low"

    return Action(
        kind=raw_kind,  # type: ignore[arg-type]
        app=app_name,
        x=x,
        y=y,
        from_x=fx,
        from_y=fy,
        to_x=tx,
        to_y=ty,
        element_id=elem_id,
        text=str(item["text"]) if item.get("text") is not None else None,
        key=str(item["key"]).strip().lower() if item.get("key") is not None else None,
        modifiers=modifiers,
        delta_x=_as_int(item.get("delta_x") or item.get("deltaX")) or 0,
        delta_y=_as_int(item.get("delta_y") or item.get("deltaY")) or 0,
        duration_ms=max(50, min(_as_int(item.get("duration_ms") or item.get("durationMs")) or 250, 2000)),
        wait_ms=max(50, min(_as_int(item.get("wait_ms") or item.get("waitMs")) or 500, 5000)),
        risk=risk,
        reason=str(item["reason"]) if item.get("reason") else None,
    )


def _parse_annotation(
    item: dict[str, Any],
    geom: DisplayGeometry,
    ax_snapshot: AXSnapshot | None,
    coord_space: CoordSpace,
) -> AnnotationSpec | None:
    raw_kind = str(item.get("type") or item.get("kind") or "").strip().lower()
    if raw_kind not in _ALLOWED_ANNOTATIONS:
        return None

    elem_id = _as_int(item.get("element_id") if "element_id" in item else item.get("id"))
    if elem_id is not None and ax_snapshot is not None and _find_ax_element(ax_snapshot, elem_id) is None:
        elem_id = None

    x, y = _convert_point(_as_float(item.get("x")), _as_float(item.get("y")), geom, coord_space)
    w, h = _convert_size(_as_float(item.get("width")), _as_float(item.get("height")), geom, coord_space)
    fx, fy = _convert_point(_as_float(item.get("from_x") or item.get("fromX")), _as_float(item.get("from_y") or item.get("fromY")), geom, coord_space)
    tx, ty = _convert_point(_as_float(item.get("to_x") or item.get("toX")), _as_float(item.get("to_y") or item.get("toY")), geom, coord_space)

    if (x is None or y is None) and elem_id is not None:
        elem = _find_ax_element(ax_snapshot, elem_id)
        if elem is not None:
            if raw_kind == "highlight":
                x, y, w, h = elem.frame.x, elem.frame.y, elem.frame.width, elem.frame.height
            else:
                x, y = elem.frame.center_x, elem.frame.center_y

    radius = _as_float(item.get("radius"))
    if radius is not None and coord_space == "norm1000":
        radius = min(max((radius / 1000.0) * min(geom.width, geom.height), 24.0), 80.0)

    text_val = str(item["text"]).strip() if item.get("text") else None
    if not text_val:
        text_val = None

    if raw_kind in ("circle", "reticle") and (x is None or y is None):
        return None
    if raw_kind == "label" and (x is None or y is None or not text_val):
        return None
    if raw_kind == "highlight" and (x is None or y is None or w is None or h is None):
        return None
    if raw_kind == "arrow" and (fx is None or fy is None or tx is None or ty is None):
        return None

    ttl_ms = _as_int(item.get("ttl_ms") or item.get("ttlMs"))
    return AnnotationSpec(
        kind=raw_kind,  # type: ignore[arg-type]
        x=x,
        y=y,
        width=w,
        height=h,
        radius=radius,
        from_x=fx,
        from_y=fy,
        to_x=tx,
        to_y=ty,
        text=text_val,
        color=str(item["color"]) if item.get("color") else None,
        ttl_ms=ttl_ms,
        element_id=elem_id,
    )


def parse_plan_turn(
    raw_text: str,
    *,
    geometry: DisplayGeometry,
    ax_snapshot: AXSnapshot | None = None,
    mode: BrainMode = "run",
    coord_space: CoordSpace = "norm1000",
    voice: bool = False,
) -> PlanTurn:
    """Parses raw VLM text into a validated `PlanTurn` in canonical logical coordinates."""
    data = _extract_json_dict(raw_text)
    if data is None:
        # Small models sometimes answer aloud in plain prose. This fallback
        # is speech-only and never interprets malformed JSON as an action.
        if voice and mode == "coach":
            answer = raw_text.strip()
            if answer and not any(c in answer for c in "{}[]`<>"):
                return PlanTurn(explanation=answer, done=True, raw_text=raw_text)
            return PlanTurn(explanation="Could you rephrase that?", done=True, raw_text=raw_text)
        return PlanTurn(
            explanation="Model output was truncated or not valid JSON.",
            actions=(),
            annotations=(),
            done=False,
            parse_error=True,
            raw_text=raw_text,
        )

    explanation = str(data.get("explanation") or data.get("thought") or data.get("message") or "").strip()
    summary = str(data["summary"]).strip() if data.get("summary") else None
    done = bool(data.get("done", False))
    raw_risk = str(data.get("risk") or "low").strip().lower()
    risk: RiskLevel = "confirm" if raw_risk == "confirm" else "low"

    annotations: list[AnnotationSpec] = []
    raw_anns = data.get("annotations")
    if isinstance(raw_anns, list):
        for entry in raw_anns[:MAX_ANNOTATIONS_PER_TURN]:
            if isinstance(entry, dict):
                parsed_ann = _parse_annotation(entry, geometry, ax_snapshot, coord_space)
                if parsed_ann is not None:
                    annotations.append(parsed_ann)

    actions: list[Action] = []
    # Hard invariant: coach mode never emits executable mouse/keyboard/AX actions.
    if mode == "run":
        raw_actions = data.get("actions")
        if isinstance(raw_actions, list):
            for entry in raw_actions[:MAX_ACTIONS_PER_TURN]:
                if isinstance(entry, dict):
                    parsed_act = _parse_action(entry, geometry, ax_snapshot, coord_space)
                    if parsed_act is not None:
                        actions.append(parsed_act)

    if voice and mode == "coach":
        explanation = explanation or summary or "Could you rephrase that?"
        summary = None
    if not explanation:
        explanation = summary or ("Done." if done else "Next step.")

    return PlanTurn(
        explanation=explanation,
        actions=tuple(actions),
        annotations=tuple(annotations),
        done=done,
        summary=summary,
        risk=risk,
        raw_text=raw_text,
    )
