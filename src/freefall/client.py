"""Async Unix Domain Socket JSON-RPC client and daemon launcher for `freefall-core`."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from freefall.protocol import (
    AXElement,
    AXSnapshot,
    CapturedFrame,
    CoreConnectionError,
    CoreEvent,
    CoreNotFoundError,
    FreefallRPCError,
    HealthStatus,
    PermissionsStatus,
    SafetyConfig,
    SafetyStatus,
)

# 16 MiB line limit so base64-encoded downscaled JPEG frames never hit asyncio's 64 KiB default cap.
_STREAM_READER_LIMIT = 16 * 1024 * 1024


def default_socket_path() -> Path:
    """Returns `$FREEFALL_SOCKET` or `~/Library/Caches/freefall/core.sock`."""
    env_path = os.environ.get("FREEFALL_SOCKET")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / "Library" / "Caches" / "freefall" / "core.sock"


def default_log_path() -> Path:
    """Returns default stderr log file for detached `freefall-core` launches."""
    return Path.home() / "Library" / "Caches" / "freefall" / "core.log"


def find_core_binary() -> Path | None:
    """Locates the compiled `freefall-core` Swift executable."""
    env_bin = os.environ.get("FREEFALL_CORE_BIN")
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p

    # Check repo-relative SwiftPM build outputs first (walking up from this file and CWD).
    search_roots = [Path.cwd()]
    this_file = Path(__file__).resolve()
    for parent in this_file.parents:
        if parent not in search_roots:
            search_roots.append(parent)
            if (parent / "core" / "Package.swift").is_file():
                break

    relative_candidates = (
        Path("core/.build/debug/freefall-core"),
        Path("core/.build/release/freefall-core"),
        Path("core/.build/out/Products/Debug/freefall-core"),
        Path("core/.build/out/Products/Release/freefall-core"),
    )
    for root in search_roots:
        for rel in relative_candidates:
            candidate = root / rel
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate

    on_path = shutil.which("freefall-core")
    return Path(on_path) if on_path else None


def launch_core_daemon(
    socket_path: Path | None = None,
    *,
    binary_path: Path | None = None,
    detached: bool = True,
    enable_event_tap: bool = True,
    log_path: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Launches `freefall-core` pointing at `socket_path`."""
    binary = binary_path or find_core_binary()
    if binary is None:
        raise CoreNotFoundError(
            "Could not find compiled `freefall-core` binary. "
            "Build it first with: swift build --package-path core"
        )

    sock = socket_path or default_socket_path()
    sock.parent.mkdir(parents=True, exist_ok=True)

    cmd = [str(binary), "--socket", str(sock)]
    if not enable_event_tap:
        cmd.append("--no-event-tap")

    if detached:
        log = log_path or default_log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log, "ab")
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            log_file.close()
        return proc

    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


class FreefallClient:
    """Async newline-delimited JSON-RPC client for `freefall-core` over UDS."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        auto_start: bool = True,
        startup_timeout: float = 5.0,
        enable_event_tap: bool = True,
        binary_path: Path | None = None,
    ) -> None:
        self.socket_path = Path(socket_path).expanduser() if socket_path else default_socket_path()
        self.auto_start = auto_start
        self.startup_timeout = startup_timeout
        self.enable_event_tap = enable_event_tap
        self.binary_path = binary_path

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._event_queues: set[asyncio.Queue[CoreEvent | None]] = set()
        self._event_callbacks: list[Callable[[CoreEvent], Any]] = []

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def __aenter__(self) -> FreefallClient:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def connect(self) -> None:
        """Connects to `freefall-core`, auto-launching it if configured and not yet running."""
        if self.connected:
            return

        try:
            await self._open_socket()
            return
        except (FileNotFoundError, ConnectionRefusedError) as initial_err:
            if not self.auto_start:
                raise CoreConnectionError(
                    f"Could not connect to freefall-core at {self.socket_path}: {initial_err}"
                ) from initial_err

        # Auto-launch freefall-core and wait for a real socket connect + health check
        # (never rely solely on `os.path.exists(sock_path)` in case a stale socket exists).
        proc = launch_core_daemon(
            self.socket_path,
            binary_path=self.binary_path,
            detached=True,
            enable_event_tap=self.enable_event_tap,
        )

        deadline = time.monotonic() + self.startup_timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise CoreConnectionError(
                    f"freefall-core exited immediately with code {proc.returncode}. "
                    f"Check logs at {default_log_path()}"
                )
            try:
                await self._open_socket()
                await self.health()
                return
            except (FileNotFoundError, ConnectionRefusedError, OSError, CoreConnectionError) as err:
                last_err = err
                await self.close()
                await asyncio.sleep(0.05)

        raise CoreConnectionError(
            f"Timed out waiting for freefall-core on {self.socket_path}: {last_err}"
        )

    async def _open_socket(self) -> None:
        reader, writer = await asyncio.open_unix_connection(
            str(self.socket_path),
            limit=_STREAM_READER_LIMIT,
        )
        self._reader = reader
        self._writer = writer
        self._read_task = asyncio.create_task(self._read_loop(), name="freefall-uds-reader")

    async def close(self) -> None:
        """Closes the UDS connection and wakes any pending requests/event listeners."""
        read_task = self._read_task
        self._read_task = None
        if read_task is not None and not read_task.done():
            read_task.cancel()
            try:
                await read_task
            except asyncio.CancelledError:
                pass

        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

        self._fail_pending(CoreConnectionError("Connection closed."))
        for q in list(self._event_queues):
            q.put_nowait(None)

    def on_event(self, callback: Callable[[CoreEvent], Any]) -> None:
        """Registers a callback invoked whenever `freefall-core` pushes an async event."""
        self._event_callbacks.append(callback)

    async def events(self) -> AsyncIterator[CoreEvent]:
        """Async iterator yielding pushed `CoreEvent` notifications until disconnect."""
        queue: asyncio.Queue[CoreEvent | None] = asyncio.Queue()
        self._event_queues.add(queue)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            self._event_queues.discard(queue)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> Any:
        """Sends a JSON-RPC request and awaits its matched response."""
        if not self.connected or self._writer is None:
            raise CoreConnectionError("Client is not connected to freefall-core.")

        self._next_id += 1
        req_id = str(self._next_id)
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future

        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            async with self._write_lock:
                if self._writer is None:
                    raise CoreConnectionError("Connection closed before write.")
                self._writer.write(encoded)
                await self._writer.drain()

            return await asyncio.wait_for(future, timeout=timeout)
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                raw_line = await self._reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if "id" in msg:
                    req_id = str(msg["id"])
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        if msg.get("ok"):
                            fut.set_result(msg.get("result"))
                        else:
                            err = msg.get("error") or {}
                            fut.set_exception(
                                FreefallRPCError(
                                    code=str(err.get("code", "INTERNAL_ERROR")),
                                    message=str(err.get("message", "Unknown RPC error")),
                                )
                            )
                elif "event" in msg:
                    evt = CoreEvent(
                        event=str(msg["event"]),
                        data=msg.get("data") if isinstance(msg.get("data"), dict) else {},
                    )
                    for q in list(self._event_queues):
                        q.put_nowait(evt)
                    for cb in list(self._event_callbacks):
                        res = cb(evt)
                        if asyncio.iscoroutine(res):
                            asyncio.create_task(res)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(CoreConnectionError(f"UDS reader failed: {exc}"))
        finally:
            self._fail_pending(CoreConnectionError("Disconnected from freefall-core."))
            for q in list(self._event_queues):
                q.put_nowait(None)

    def _fail_pending(self, error: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(error)

    # ------------------------------------------------------------------
    # High-Level Typed RPC Helpers
    # ------------------------------------------------------------------

    async def health(self) -> HealthStatus:
        return HealthStatus.from_dict(await self.call("health"))

    async def permissions_status(self) -> PermissionsStatus:
        return PermissionsStatus.from_dict(await self.call("permissions.status"))

    async def request_screen_recording(self) -> bool:
        res = await self.call("permissions.request_screen_recording")
        return bool(res.get("screenRecording", False))

    async def displays(self) -> list[dict[str, Any]]:
        return list(await self.call("capture.displays"))

    async def configure_capture(
        self,
        *,
        display_id: int | None = None,
        max_dimension: int | None = None,
        jpeg_quality: float | None = None,
        fps: float | None = None,
        dhash_threshold: int | None = None,
        excluded_bundle_ids: list[str] | None = None,
        shows_cursor: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if display_id is not None:
            params["displayID"] = display_id
        if max_dimension is not None:
            params["maxDimension"] = max_dimension
        if jpeg_quality is not None:
            params["jpegQuality"] = jpeg_quality
        if fps is not None:
            params["fps"] = fps
        if dhash_threshold is not None:
            params["dhashThreshold"] = dhash_threshold
        if excluded_bundle_ids is not None:
            params["excludedBundleIDs"] = excluded_bundle_ids
        if shows_cursor is not None:
            params["showsCursor"] = shows_cursor
        return dict(await self.call("capture.configure", params))

    async def snapshot(self, *, include_image: bool = True) -> CapturedFrame:
        res = await self.call("capture.snapshot", {"includeImage": include_image})
        return CapturedFrame.from_dict(res)

    async def start_stream(self, *, subscribe: bool = True) -> dict[str, Any]:
        return dict(await self.call("capture.start_stream", {"subscribe": subscribe}))

    async def stop_stream(self) -> None:
        await self.call("capture.stop_stream")

    async def subscribe_events(self) -> None:
        await self.call("events.subscribe")

    async def unsubscribe_events(self) -> None:
        await self.call("events.unsubscribe")

    async def ax_snapshot(
        self,
        *,
        max_depth: int = 14,
        max_elements: int = 250,
        enable_electron_a11y: bool = True,
    ) -> AXSnapshot:
        res = await self.call(
            "ax.snapshot",
            {
                "maxDepth": max_depth,
                "maxElements": max_elements,
                "enableElectronA11y": enable_electron_a11y,
            },
        )
        return AXSnapshot.from_dict(res)

    async def ax_element_at(self, x: float, y: float) -> AXElement | None:
        res = await self.call("ax.element_at", {"x": x, "y": y})
        return AXElement.from_dict(res) if res is not None else None

    async def ax_press(self, element_id: int, *, expect: dict[str, Any] | None = None) -> None:
        await self.call("ax.press", _with_expect({"id": element_id}, expect))

    async def ax_target(self, **query: Any) -> dict[str, Any]:
        """Observe the frontmost app, focused window and control, and the action's target(s).

        Accepts `x`/`y`, `id`, `toX`/`toY`, `pointer`, `keyboard` and `bind`. With `bind=True`,
        freefall-core keeps the native identity of the target and returns a short-lived `token`.
        Unlike `ax_snapshot`, this never replaces the element-id cache used by `ax_press`.
        """
        params = {k: v for k, v in query.items() if v is not None}
        return dict(await self.call("ax.target", params))

    async def app_activate(self, pid: int) -> dict[str, Any]:
        return dict(await self.call("app.activate", {"pid": pid}))

    async def open_app(self, name: str) -> dict[str, Any]:
        return dict(await self.call("app.open", {"name": name}))

    async def move(self, x: float, y: float) -> None:
        await self.call("input.move", {"x": x, "y": y})

    async def click(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        clicks: int = 1,
        modifiers: list[str] | None = None,
        show_reticle: bool = True,
        expect: dict[str, Any] | None = None,
    ) -> None:
        params: dict[str, Any] = {
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "showReticle": show_reticle,
        }
        if modifiers:
            params["modifiers"] = modifiers
        await self.call("input.click", _with_expect(params, expect))

    async def drag(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        *,
        duration_ms: int = 250,
        button: str = "left",
        expect: dict[str, Any] | None = None,
    ) -> None:
        await self.call(
            "input.drag",
            _with_expect(
                {
                    "fromX": from_x,
                    "fromY": from_y,
                    "toX": to_x,
                    "toY": to_y,
                    "durationMs": duration_ms,
                    "button": button,
                },
                expect,
            ),
        )

    async def scroll(
        self,
        *,
        delta_x: int = 0,
        delta_y: int = 0,
        x: float | None = None,
        y: float | None = None,
        expect: dict[str, Any] | None = None,
    ) -> None:
        params: dict[str, Any] = {"deltaX": delta_x, "deltaY": delta_y}
        if x is not None:
            params["x"] = x
        if y is not None:
            params["y"] = y
        await self.call("input.scroll", _with_expect(params, expect))

    async def type_text(self, text: str, *, delay_ms: int = 8, expect: dict[str, Any] | None = None) -> None:
        await self.call("input.type", _with_expect({"text": text, "delayMs": delay_ms}, expect))

    async def press_key(
        self, key: str, *, modifiers: list[str] | None = None, expect: dict[str, Any] | None = None
    ) -> None:
        params: dict[str, Any] = {"key": key}
        if modifiers:
            params["modifiers"] = modifiers
        await self.call("input.key", _with_expect(params, expect))

    async def set_overlay_mode(self, mode: str, *, message: str | None = None) -> None:
        params: dict[str, Any] = {"mode": mode}
        if message is not None:
            params["message"] = message
        await self.call("overlay.mode", params)

    async def annotate(
        self,
        kind: str,
        *,
        annotation_id: str | None = None,
        x: float | None = None,
        y: float | None = None,
        width: float | None = None,
        height: float | None = None,
        radius: float | None = None,
        from_x: float | None = None,
        from_y: float | None = None,
        to_x: float | None = None,
        to_y: float | None = None,
        text: str | None = None,
        color: str | None = None,
        ttl_ms: int | None = None,
    ) -> str:
        params: dict[str, Any] = {"type": kind}
        optional_fields = {
            "id": annotation_id,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "radius": radius,
            "fromX": from_x,
            "fromY": from_y,
            "toX": to_x,
            "toY": to_y,
            "text": text,
            "color": color,
            "ttlMs": ttl_ms,
        }
        for key, value in optional_fields.items():
            if value is not None:
                params[key] = value
        res = await self.call("overlay.annotate", params)
        return str(res["id"])

    async def clear_annotations(self, annotation_id: str | None = None) -> None:
        params = {"id": annotation_id} if annotation_id is not None else {}
        await self.call("overlay.clear", params)

    async def safety_status(self) -> SafetyStatus:
        return SafetyStatus.from_dict(await self.call("safety.status"))

    async def configure_safety(
        self,
        *,
        mouse_yield_threshold_px: float | None = None,
        mouse_window_seconds: float | None = None,
        double_escape_window_seconds: float | None = None,
    ) -> SafetyConfig:
        params: dict[str, Any] = {}
        if mouse_yield_threshold_px is not None:
            params["mouseYieldThresholdPx"] = mouse_yield_threshold_px
        if mouse_window_seconds is not None:
            params["mouseWindowSeconds"] = mouse_window_seconds
        if double_escape_window_seconds is not None:
            params["doubleEscapeWindowSeconds"] = double_escape_window_seconds
        return SafetyConfig.from_dict(await self.call("safety.configure", params))

    async def resume(self) -> dict[str, Any]:
        return dict(await self.call("safety.resume"))

    async def stop(self, *, reason: str = "client_stop") -> str:
        res = await self.call("safety.stop", {"reason": reason})
        return str(res["state"])

    async def shutdown(self) -> None:
        await self.call("shutdown")


def _with_expect(params: dict[str, Any], expect: dict[str, Any] | None) -> dict[str, Any]:
    """Attach a Phase III-B target expectation; `freefall-core` verifies it before injecting input."""
    if expect is not None:
        params["expect"] = expect
    return params
