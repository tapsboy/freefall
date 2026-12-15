"""Unit and live UDS integration tests for `freefall` Python client & CLI."""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner

from freefall import (
    AXSnapshot,
    CapturedFrame,
    FreefallClient,
    FreefallRPCError,
    find_core_binary,
)
from freefall.cli import app


def _temp_socket_path(prefix: str = "ff-py") -> Path:
    return Path(f"/tmp/{prefix}-{secrets.token_hex(4)}.sock")


def test_protocol_models_and_error_helpers() -> None:
    raw_jpg = b"\xff\xd8\xff\xe0test-jpeg"
    frame = CapturedFrame.from_dict(
        {
            "frameId": 7,
            "timestamp": 1700000000.5,
            "dhash": "0011223344556677",
            "hammingDistance": 14,
            "byteCount": len(raw_jpg),
            "jpegBase64": base64.b64encode(raw_jpg).decode("ascii"),
            "excludedBundleIDs": ["com.1password.1password"],
            "geometry": {
                "displayID": 1,
                "originX": 0,
                "originY": 0,
                "width": 1512,
                "height": 982,
                "scaleFactor": 2.0,
                "captureWidth": 1280,
                "captureHeight": 830,
                "primaryDisplayHeight": 982,
            },
        }
    )
    assert frame.frame_id == 7
    assert frame.jpeg_bytes() == raw_jpg
    assert frame.geometry.scale_factor == 2.0
    assert frame.excluded_bundle_ids == ("com.1password.1password",)

    ax = AXSnapshot.from_dict(
        {
            "appName": "Notes",
            "bundleId": "com.apple.Notes",
            "pid": 1234,
            "windowTitle": "Notes",
            "windowFrame": {"x": 10, "y": 20, "width": 800, "height": 600},
            "truncated": False,
            "elements": [
                {
                    "id": 1,
                    "role": "AXButton",
                    "title": "New Note",
                    "frame": {"x": 100, "y": 50, "width": 80, "height": 30},
                    "enabled": True,
                    "focused": False,
                    "actions": ["AXPress"],
                }
            ],
        }
    )
    assert len(ax.elements) == 1
    assert ax.elements[0].display_label == "New Note"
    assert ax.elements[0].frame.center_x == 140.0
    assert ax.elements[0].frame.center_y == 65.0

    assert FreefallRPCError("YIELDED", "paused").is_yielded
    assert FreefallRPCError("STOPPED", "halted").is_stopped
    assert FreefallRPCError("PERMISSION_DENIED", "no perm").is_permission_denied


def test_find_core_binary_discovers_built_swift_sidecar() -> None:
    binary = find_core_binary()
    assert binary is not None, "Expected core/.build/debug/freefall-core to exist"
    assert binary.is_file()
    assert os.access(binary, os.X_OK)


async def test_live_client_auto_launch_stale_socket_events_and_safety_gate() -> None:
    sock_path = _temp_socket_path("ff-live")

    # Simulate a stale socket file left over from a prior SIGKILL.
    stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_sock.bind(str(sock_path))
    stale_sock.close()
    assert sock_path.exists()

    async with FreefallClient(
        socket_path=sock_path,
        auto_start=True,
        enable_event_tap=False,
    ) as client:
        try:
            health = await client.health()
            assert health.version == "0.1.0"
            assert health.safety_state == "ready"
            assert health.overlay_mode == "idle"
            assert health.annotation_count == 0

            # Configure privacy bundle exclusion & safety threshold
            cap_cfg = await client.configure_capture(
                excluded_bundle_ids=["com.1password.1password"],
                max_dimension=1024,
            )
            assert cap_cfg["excludedBundleIDs"] == ["com.1password.1password"]
            assert cap_cfg["maxDimension"] == 1024

            safety_cfg = await client.configure_safety(mouse_yield_threshold_px=25.0)
            assert safety_cfg.mouse_yield_threshold_px == 25.0

            # Exercise overlay annotations + count verification
            cid = await client.annotate("circle", x=300, y=300, radius=40, text="Test", color="cyan")
            aid = await client.annotate("arrow", from_x=100, from_y=100, to_x=260, to_y=260, color="amber")
            assert cid and aid
            h2 = await client.health()
            assert h2.annotation_count == 2

            # Subscribe to async push events, then trigger hard stop
            received: list[tuple[str, dict]] = []

            async def _collect_one() -> None:
                async for evt in client.events():
                    received.append((evt.event, evt.data))
                    if evt.event == "safety.state_changed" and evt.data.get("state") == "stopped":
                        return

            watcher = asyncio.create_task(_collect_one())
            await asyncio.sleep(0.05)

            state = await client.stop(reason="pytest_stop")
            assert state == "stopped"
            await asyncio.wait_for(watcher, timeout=2.0)

            assert any(
                name == "safety.state_changed"
                and data.get("state") == "stopped"
                and data.get("reason") == "pytest_stop"
                and data.get("clearedAnnotations") is True
                for name, data in received
            )

            # Hard stop must clear annotations and block synthetic input
            await asyncio.sleep(0.05)
            h3 = await client.health()
            assert h3.annotation_count == 0

            with pytest.raises(FreefallRPCError) as exc_info:
                await client.move(50, 50)
            assert exc_info.value.is_stopped

            # Resume restores ready state
            res = await client.resume()
            assert res["state"] == "ready"
            await client.set_overlay_mode("idle")
        finally:
            await client.shutdown()

    # Wait briefly for graceful daemon exit & socket cleanup
    for _ in range(40):
        if not sock_path.exists():
            break
        await asyncio.sleep(0.05)
    assert not sock_path.exists()


def test_cli_end_to_end_commands() -> None:
    runner = CliRunner()
    sock_path = _temp_socket_path("ff-cli")

    res_ver = runner.invoke(app, ["version"])
    assert res_ver.exit_code == 0
    assert "freefall 0.1.0" in res_ver.output

    # Status before start should report Not running (exit code 1)
    res_status_before = runner.invoke(app, ["daemon", "status", "--socket", str(sock_path)])
    assert res_status_before.exit_code == 1

    try:
        # Start daemon via CLI
        res_start = runner.invoke(app, ["daemon", "start", "--no-event-tap", "--socket", str(sock_path)])
        assert res_start.exit_code == 0, res_start.output
        assert "freefall-core" in res_start.output

        # Doctor
        res_doc = runner.invoke(app, ["doctor", "--socket", str(sock_path)])
        assert res_doc.exit_code == 0, res_doc.output
        assert "freefall doctor" in res_doc.output

        # Safety status
        res_safe = runner.invoke(app, ["safety", "status", "--socket", str(sock_path)])
        assert res_safe.exit_code == 0, res_safe.output
        assert "ready" in res_safe.output

        # Annotate & clear
        res_ann = runner.invoke(
            app,
            ["annotate", "label", "200", "200", "CLI Test", "--ttl", "500", "--socket", str(sock_path)],
        )
        assert res_ann.exit_code == 0, res_ann.output
        res_clr = runner.invoke(app, ["annotate", "clear", "--reset-mode", "--socket", str(sock_path)])
        assert res_clr.exit_code == 0, res_clr.output
    finally:
        res_stop = runner.invoke(app, ["daemon", "stop", "--socket", str(sock_path)])
        assert res_stop.exit_code == 0, res_stop.output
