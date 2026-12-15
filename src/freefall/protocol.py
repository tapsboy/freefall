"""Typed protocol models for the freefall <-> freefall-core UDS JSON-RPC boundary."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any


class FreefallError(Exception):
    """Base exception for freefall client errors."""


class CoreNotFoundError(FreefallError):
    """Raised when the compiled `freefall-core` binary cannot be located."""


class CoreConnectionError(FreefallError):
    """Raised when connecting to or starting `freefall-core` fails."""


class FreefallRPCError(FreefallError):
    """Structured error returned by `freefall-core` over JSON-RPC."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")

    @property
    def is_yielded(self) -> bool:
        return self.code == "YIELDED"

    @property
    def is_stopped(self) -> bool:
        return self.code == "STOPPED"

    @property
    def is_permission_denied(self) -> bool:
        return self.code == "PERMISSION_DENIED"

    @property
    def is_target_error(self) -> bool:
        """The approved target changed or could not be re-observed (Phase III-B)."""
        return self.code in ("TARGET_CHANGED", "TARGET_UNVERIFIED")


@dataclass(frozen=True, slots=True)
class DisplayGeometry:
    """Canonical display metadata in top-left logical display points."""

    display_id: int
    origin_x: float
    origin_y: float
    width: float
    height: float
    scale_factor: float
    capture_width: int
    capture_height: int
    primary_display_height: float

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DisplayGeometry:
        return cls(
            display_id=int(data["displayID"]),
            origin_x=float(data["originX"]),
            origin_y=float(data["originY"]),
            width=float(data["width"]),
            height=float(data["height"]),
            scale_factor=float(data["scaleFactor"]),
            capture_width=int(data["captureWidth"]),
            capture_height=int(data["captureHeight"]),
            primary_display_height=float(data["primaryDisplayHeight"]),
        )


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    """Downscaled screen capture frame and perceptual hash."""

    frame_id: int
    timestamp: float
    dhash: str
    hamming_distance: int
    byte_count: int
    jpeg_base64: str | None
    geometry: DisplayGeometry
    excluded_bundle_ids: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapturedFrame:
        return cls(
            frame_id=int(data["frameId"]),
            timestamp=float(data["timestamp"]),
            dhash=str(data["dhash"]),
            hamming_distance=int(data["hammingDistance"]),
            byte_count=int(data["byteCount"]),
            jpeg_base64=data.get("jpegBase64"),
            geometry=DisplayGeometry.from_dict(data["geometry"]),
            excluded_bundle_ids=tuple(data.get("excludedBundleIDs") or ()),
        )

    def jpeg_bytes(self) -> bytes:
        if not self.jpeg_base64:
            return b""
        return base64.b64decode(self.jpeg_base64)


@dataclass(frozen=True, slots=True)
class AXRect:
    """Canonical bounding box in logical display points (top-left origin)."""

    x: float
    y: float
    width: float
    height: float

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AXRect:
        return cls(
            x=float(data["x"]),
            y=float(data["y"]),
            width=float(data["width"]),
            height=float(data["height"]),
        )


@dataclass(frozen=True, slots=True)
class AXElement:
    """A pruned interactive/meaningful macOS accessibility node."""

    id: int
    role: str
    subrole: str | None
    title: str | None
    description: str | None
    value: str | None
    frame: AXRect
    enabled: bool
    focused: bool
    actions: tuple[str, ...] = ()

    @property
    def display_label(self) -> str:
        return self.title or self.description or self.value or ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AXElement:
        return cls(
            id=int(data["id"]),
            role=str(data["role"]),
            subrole=data.get("subrole"),
            title=data.get("title"),
            description=data.get("description"),
            value=data.get("value"),
            frame=AXRect.from_dict(data["frame"]),
            enabled=bool(data.get("enabled", True)),
            focused=bool(data.get("focused", False)),
            actions=tuple(data.get("actions") or ()),
        )


@dataclass(frozen=True, slots=True)
class AXSnapshot:
    """Pruned accessibility tree of the frontmost macOS application."""

    app_name: str
    bundle_id: str | None
    pid: int
    window_title: str | None
    window_frame: AXRect | None
    elements: tuple[AXElement, ...]
    truncated: bool

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AXSnapshot:
        wf = data.get("windowFrame")
        return cls(
            app_name=str(data["appName"]),
            bundle_id=data.get("bundleId"),
            pid=int(data["pid"]),
            window_title=data.get("windowTitle"),
            window_frame=AXRect.from_dict(wf) if wf else None,
            elements=tuple(AXElement.from_dict(e) for e in (data.get("elements") or ())),
            truncated=bool(data.get("truncated", False)),
        )


@dataclass(frozen=True, slots=True)
class PermissionsStatus:
    """macOS TCC permission state reported by `freefall-core`."""

    screen_recording: bool
    accessibility: bool
    event_tap_active: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PermissionsStatus:
        return cls(
            screen_recording=bool(data.get("screenRecording", False)),
            accessibility=bool(data.get("accessibility", False)),
            event_tap_active=bool(data.get("eventTapActive", False)),
        )


@dataclass(frozen=True, slots=True)
class SafetyConfig:
    """Configurable thresholds for human takeover detection."""

    mouse_yield_threshold_px: float
    mouse_window_seconds: float
    double_escape_window_seconds: float

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SafetyConfig:
        return cls(
            mouse_yield_threshold_px=float(data["mouseYieldThresholdPx"]),
            mouse_window_seconds=float(data["mouseWindowSeconds"]),
            double_escape_window_seconds=float(data["doubleEscapeWindowSeconds"]),
        )


@dataclass(frozen=True, slots=True)
class SafetyStatus:
    """Live two-state safety status (`ready` / `yielded` / `stopped`)."""

    state: str
    event_tap_active: bool
    config: SafetyConfig

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SafetyStatus:
        return cls(
            state=str(data["state"]),
            event_tap_active=bool(data.get("eventTapActive", False)),
            config=SafetyConfig.from_dict(data["config"]),
        )


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Snapshot of `freefall-core` daemon health."""

    version: str
    pid: int
    socket_path: str
    safety_state: str
    event_tap_active: bool
    is_streaming: bool
    overlay_mode: str
    annotation_count: int
    permissions: PermissionsStatus

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HealthStatus:
        perms_raw = dict(data.get("permissions") or {})
        perms_raw.setdefault("eventTapActive", data.get("eventTapActive", False))
        return cls(
            version=str(data["version"]),
            pid=int(data["pid"]),
            socket_path=str(data["socketPath"]),
            safety_state=str(data["safetyState"]),
            event_tap_active=bool(data.get("eventTapActive", False)),
            is_streaming=bool(data.get("isStreaming", False)),
            overlay_mode=str(data.get("overlayMode", "idle")),
            annotation_count=int(data.get("annotationCount", 0)),
            permissions=PermissionsStatus.from_dict(perms_raw),
        )


@dataclass(frozen=True, slots=True)
class CoreEvent:
    """Async notification pushed by `freefall-core` (e.g., `safety.state_changed`, `capture.frame`)."""

    event: str
    data: dict[str, Any] = field(default_factory=dict)
