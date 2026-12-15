"""Command-line interface for `freefall` (Phase 1b: inspect, annotate, act, safety, daemon, doctor)."""

from __future__ import annotations

import asyncio
import io
import json
import select
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from freefall import __version__
from freefall.client import (
    FreefallClient,
    default_log_path,
    default_socket_path,
    find_core_binary,
)
from freefall.protocol import (
    CoreConnectionError,
    CoreNotFoundError,
    FreefallError,
    FreefallRPCError,
)

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="freefall",
    help="Local-first, open-weights real-time desktop agent for macOS (Apple Silicon).",
    no_args_is_help=True,
)
daemon_app = typer.Typer(help="Manage the native `freefall-core` Swift sidecar daemon.", no_args_is_help=True)
annotate_app = typer.Typer(help="Draw live annotations and HUD states on the transparent overlay.", no_args_is_help=True)
act_app = typer.Typer(help="Inject tagged synthetic mouse/keyboard/AX actions (enforces Yield/Stop).", no_args_is_help=True)
safety_app = typer.Typer(help="Inspect, test, and control the Yield / Double-Esc Stop safety gate.", no_args_is_help=True)

app.add_typer(daemon_app, name="daemon")
app.add_typer(annotate_app, name="annotate")
app.add_typer(act_app, name="act")
app.add_typer(safety_app, name="safety")

SocketOpt = Annotated[
    Path | None,
    typer.Option("--socket", envvar="FREEFALL_SOCKET", help="Unix Domain Socket path for freefall-core."),
]


def _run(coro: Any) -> Any:
    try:
        return asyncio.run(coro)
    except FreefallRPCError as exc:
        if exc.is_permission_denied:
            err_console.print(f"[bold red]Permission required:[/bold red] {exc.message}")
            err_console.print("Run [bold cyan]freefall doctor[/bold cyan] for setup instructions.")
        elif exc.is_yielded:
            err_console.print(f"[bold yellow]Action blocked (YIELDED):[/bold yellow] {exc.message}")
            err_console.print("Run [bold cyan]freefall safety resume[/bold cyan] (or pass [bold]--resume[/bold]) to re-arm.")
        elif exc.is_stopped:
            err_console.print(f"[bold red]Action blocked (STOPPED):[/bold red] {exc.message}")
            err_console.print("Run [bold cyan]freefall safety resume[/bold cyan] (or pass [bold]--resume[/bold]) to re-arm.")
        else:
            err_console.print(f"[bold red]RPC error [{exc.code}]:[/bold red] {exc.message}")
        raise typer.Exit(code=1) from exc
    except (CoreNotFoundError, CoreConnectionError, FreefallError) as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc


@app.command()
def version() -> None:
    """Show the freefall CLI version."""
    console.print(f"freefall {__version__}")


# ----------------------------------------------------------------------
# doctor
# ----------------------------------------------------------------------


@app.command()
def doctor(
    socket: SocketOpt = None,
    request_screen_recording: Annotated[
        bool,
        typer.Option("--request-screen-recording", help="Prompt macOS Screen Recording permission dialog."),
    ] = False,
) -> None:
    """Check `freefall-core` health, socket connectivity, and macOS TCC permissions."""

    async def _inner() -> None:
        binary = find_core_binary()
        sock = socket or default_socket_path()

        table = Table(title="freefall doctor", show_header=True, header_style="bold cyan")
        table.add_column("Check")
        table.add_column("Status")
        table.add_column("Details")

        if binary is None:
            table.add_row("freefall-core binary", "[red]Missing[/red]", "Run: swift build --package-path core")
            console.print(table)
            raise typer.Exit(code=1)

        table.add_row("freefall-core binary", "[green]Found[/green]", str(binary))

        async with FreefallClient(socket_path=sock, auto_start=True) as client:
            if request_screen_recording:
                await client.request_screen_recording()
            health = await client.health()

        table.add_row("Daemon", "[green]Running[/green]", f"v{health.version} (PID {health.pid})")
        table.add_row("Unix Socket", "[green]Connected[/green]", health.socket_path)
        table.add_row(
            "Screen Recording",
            "[green]Granted[/green]" if health.permissions.screen_recording else "[red]Missing[/red]",
            "Required for ScreenCaptureKit snapshots & streaming",
        )
        table.add_row(
            "Accessibility",
            "[green]Granted[/green]" if health.permissions.accessibility else "[red]Missing[/red]",
            "Required for AXUIElement inspection & CGEvent injection",
        )
        table.add_row(
            "Takeover Monitor (CGEventTap)",
            "[green]Active[/green]" if health.event_tap_active else "[yellow]Inactive[/yellow]",
            "Monitors physical mouse Yield & double-Esc Hard Stop",
        )
        table.add_row("Safety State", f"[bold]{health.safety_state}[/bold]", f"Overlay: {health.overlay_mode}")
        console.print(table)

        missing: list[str] = []
        if not health.permissions.screen_recording:
            missing.append(
                "• [bold]Screen Recording:[/bold] System Settings → Privacy & Security → "
                "Screen & System Audio Recording → enable your terminal app (or [cyan]freefall-core[/cyan]).\n"
                '  [dim]open "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"[/dim]'
            )
        if not health.permissions.accessibility:
            missing.append(
                "• [bold]Accessibility:[/bold] System Settings → Privacy & Security → "
                "Accessibility → enable your terminal app (or [cyan]freefall-core[/cyan]).\n"
                '  [dim]open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"[/dim]'
            )
        elif not health.event_tap_active:
            missing.append(
                "• [bold]Input Monitoring (CGEventTap):[/bold] Accessibility is granted, but the event tap could not start. "
                "Enable your terminal app (or [cyan]freefall-core[/cyan]) under Privacy & Security → Input Monitoring.\n"
                '  [dim]open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"[/dim]'
            )
        if missing:
            console.print(
                Panel(
                    "\n".join(missing)
                    + "\n\nAfter toggling permissions, restart the sidecar with: [bold]uv run freefall daemon stop && uv run freefall doctor[/bold]",
                    title="macOS Permissions Needed",
                    border_style="yellow",
                )
            )

    _run(_inner())


# ----------------------------------------------------------------------
# daemon
# ----------------------------------------------------------------------


@daemon_app.command("start")
def daemon_start(
    socket: SocketOpt = None,
    no_event_tap: Annotated[bool, typer.Option("--no-event-tap", help="Start without CGEventTap.")] = False,
) -> None:
    """Start `freefall-core` in the background if not already running."""

    async def _inner() -> None:
        async with FreefallClient(
            socket_path=socket,
            auto_start=True,
            enable_event_tap=not no_event_tap,
        ) as client:
            health = await client.health()
            console.print(
                f"[green]freefall-core v{health.version}[/green] running (PID {health.pid}) on [cyan]{health.socket_path}[/cyan]"
            )

    _run(_inner())


@daemon_app.command("status")
def daemon_status(socket: SocketOpt = None) -> None:
    """Check whether `freefall-core` is currently running (does not auto-start)."""

    async def _inner() -> None:
        sock = socket or default_socket_path()
        try:
            async with FreefallClient(socket_path=sock, auto_start=False) as client:
                health = await client.health()
                console.print(
                    f"[green]Running[/green] — v{health.version} (PID {health.pid}), "
                    f"safety={health.safety_state}, tap={'active' if health.event_tap_active else 'inactive'}, "
                    f"overlay={health.overlay_mode} ({health.annotation_count} annotations)"
                )
        except CoreConnectionError:
            console.print(f"[yellow]Not running[/yellow] (socket: {sock}, logs: {default_log_path()})")
            raise typer.Exit(code=1)

    _run(_inner())


@daemon_app.command("stop")
def daemon_stop(socket: SocketOpt = None) -> None:
    """Gracefully shut down a running `freefall-core` daemon."""

    async def _inner() -> None:
        sock = socket or default_socket_path()
        try:
            async with FreefallClient(socket_path=sock, auto_start=False) as client:
                await client.shutdown()
            console.print(f"[green]Stopped[/green] freefall-core ({sock})")
        except CoreConnectionError:
            console.print(f"[yellow]freefall-core is not running[/yellow] ({sock})")

    _run(_inner())


# ----------------------------------------------------------------------
# inspect
# ----------------------------------------------------------------------


@app.command()
def inspect(
    socket: SocketOpt = None,
    save: Annotated[Path | None, typer.Option("--save", "-o", help="Save captured downscaled JPEG to path.")] = None,
    no_image: Annotated[bool, typer.Option("--no-image", help="Skip screen capture (AX tree only).")] = False,
    no_ax: Annotated[bool, typer.Option("--no-ax", help="Skip AXUIElement tree inspection.")] = False,
    at: Annotated[tuple[float, float] | None, typer.Option("--at", help="Inspect AX element at logical (x, y).")] = None,
    max_elements: Annotated[int, typer.Option("--max-elements", help="Max pruned AX elements to display.")] = 40,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Bundle ID(s) to exclude from ScreenCaptureKit capture."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON output.")] = False,
) -> None:
    """Capture a HUD-excluded screen snapshot and inspect the frontmost app's AX tree."""

    async def _inner() -> None:
        output: dict[str, Any] = {}
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if exclude:
                await client.configure_capture(excluded_bundle_ids=list(exclude))

            if at is not None:
                elem = await client.ax_element_at(at[0], at[1])
                if as_json:
                    console.print_json(json.dumps(asdict(elem) if elem else None))
                    return
                if elem is None:
                    console.print(f"[yellow]No AX element found at ({at[0]:.1f}, {at[1]:.1f})[/yellow]")
                    return
                console.print(
                    Panel(
                        f"[bold]Role:[/bold] {elem.role}"
                        + (f" ({elem.subrole})" if elem.subrole else "")
                        + f"\n[bold]Label:[/bold] {elem.display_label or '(none)'}"
                        + f"\n[bold]Frame:[/bold] x={elem.frame.x:.0f}, y={elem.frame.y:.0f}, "
                        + f"w={elem.frame.width:.0f}, h={elem.frame.height:.0f}"
                        + f"\n[bold]Enabled:[/bold] {elem.enabled}  [bold]Focused:[/bold] {elem.focused}"
                        + f"\n[bold]Actions:[/bold] {', '.join(elem.actions) or '(none)'}",
                        title=f"Element at ({at[0]:.0f}, {at[1]:.0f})",
                        border_style="cyan",
                    )
                )
                return

            frame = None
            if not no_image:
                frame = await client.snapshot(include_image=(save is not None))
                if save is not None:
                    save.parent.mkdir(parents=True, exist_ok=True)
                    save.write_bytes(frame.jpeg_bytes())
                frame_dict = asdict(frame)
                frame_dict.pop("jpeg_base64", None)
                output["frame"] = frame_dict

            ax_snap = None
            if not no_ax:
                ax_snap = await client.ax_snapshot(max_elements=max_elements)
                output["ax"] = asdict(ax_snap)

        if as_json:
            console.print_json(json.dumps(output))
            return

        if frame is not None:
            g = frame.geometry
            saved_note = f"  •  saved to [green]{save}[/green]" if save else ""
            console.print(
                Panel(
                    f"[bold]Frame #{frame.frame_id}[/bold]  •  dHash=[cyan]{frame.dhash}[/cyan] "
                    f"(Δ={frame.hamming_distance})  •  {frame.byte_count / 1024:.1f} KB{saved_note}\n"
                    f"[bold]Display #{g.display_id}:[/bold] {g.width:.0f}×{g.height:.0f} pt "
                    f"(scale {g.scale_factor:.1f}×, origin {g.origin_x:.0f},{g.origin_y:.0f}) → "
                    f"capture {g.capture_width}×{g.capture_height} px",
                    title="ScreenCaptureKit Snapshot",
                    border_style="cyan",
                )
            )

        if ax_snap is not None:
            title = f"{ax_snap.app_name}"
            if ax_snap.bundle_id:
                title += f" ({ax_snap.bundle_id})"
            if ax_snap.window_title:
                title += f" — {ax_snap.window_title}"
            table = Table(title=title, show_header=True, header_style="bold magenta")
            table.add_column("ID", justify="right", style="cyan", no_wrap=True)
            table.add_column("Role", style="green")
            table.add_column("Label / Value", max_width=48)
            table.add_column("Center (x, y)", justify="right", no_wrap=True)
            table.add_column("Size", justify="right", no_wrap=True)
            table.add_column("Flags", no_wrap=True)

            for el in ax_snap.elements:
                flags: list[str] = []
                if el.focused:
                    flags.append("focused")
                if not el.enabled:
                    flags.append("disabled")
                if "AXPress" in el.actions:
                    flags.append("press")
                table.add_row(
                    str(el.id),
                    el.role.removeprefix("AX"),
                    el.display_label or "[dim]—[/dim]",
                    f"{el.frame.center_x:.0f}, {el.frame.center_y:.0f}",
                    f"{el.frame.width:.0f}×{el.frame.height:.0f}",
                    ", ".join(flags),
                )
            console.print(table)
            if ax_snap.truncated:
                console.print(f"[dim]Truncated at {len(ax_snap.elements)} elements (use --max-elements to increase).[/dim]")

    _run(_inner())


# ----------------------------------------------------------------------
# annotate
# ----------------------------------------------------------------------


@annotate_app.command("circle")
def annotate_circle(
    x: float,
    y: float,
    radius: Annotated[float, typer.Option("--radius", "-r")] = 36.0,
    text: Annotated[str | None, typer.Option("--text", "-t", help="Optional callout badge text.")] = None,
    color: Annotated[str, typer.Option("--color", "-c")] = "cyan",
    ttl: Annotated[int | None, typer.Option("--ttl", help="Auto-clear after N milliseconds.")] = None,
    annotation_id: Annotated[str | None, typer.Option("--id")] = None,
    socket: SocketOpt = None,
) -> None:
    """Draw a glowing circle on the transparent HUD overlay."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            aid = await client.annotate(
                "circle",
                annotation_id=annotation_id,
                x=x,
                y=y,
                radius=radius,
                text=text,
                color=color,
                ttl_ms=ttl,
            )
            console.print(f"[green]Drew circle[/green] id=[cyan]{aid}[/cyan] at ({x:.0f}, {y:.0f})")

    _run(_inner())


@annotate_app.command("highlight")
def annotate_highlight(
    x: float,
    y: float,
    width: float,
    height: float,
    text: Annotated[str | None, typer.Option("--text", "-t")] = None,
    color: Annotated[str, typer.Option("--color", "-c")] = "amber",
    ttl: Annotated[int | None, typer.Option("--ttl")] = None,
    annotation_id: Annotated[str | None, typer.Option("--id")] = None,
    socket: SocketOpt = None,
) -> None:
    """Draw a highlighted bounding box on the transparent HUD overlay."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            aid = await client.annotate(
                "highlight",
                annotation_id=annotation_id,
                x=x,
                y=y,
                width=width,
                height=height,
                text=text,
                color=color,
                ttl_ms=ttl,
            )
            console.print(f"[green]Drew highlight[/green] id=[cyan]{aid}[/cyan]")

    _run(_inner())


@annotate_app.command("arrow")
def annotate_arrow(
    from_x: float,
    from_y: float,
    to_x: float,
    to_y: float,
    text: Annotated[str | None, typer.Option("--text", "-t")] = None,
    color: Annotated[str, typer.Option("--color", "-c")] = "cyan",
    ttl: Annotated[int | None, typer.Option("--ttl")] = None,
    annotation_id: Annotated[str | None, typer.Option("--id")] = None,
    socket: SocketOpt = None,
) -> None:
    """Draw a directional arrow on the transparent HUD overlay."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            aid = await client.annotate(
                "arrow",
                annotation_id=annotation_id,
                from_x=from_x,
                from_y=from_y,
                to_x=to_x,
                to_y=to_y,
                text=text,
                color=color,
                ttl_ms=ttl,
            )
            console.print(f"[green]Drew arrow[/green] id=[cyan]{aid}[/cyan]")

    _run(_inner())


@annotate_app.command("label")
def annotate_label(
    x: float,
    y: float,
    text: str,
    color: Annotated[str, typer.Option("--color", "-c")] = "cyan",
    ttl: Annotated[int | None, typer.Option("--ttl")] = None,
    annotation_id: Annotated[str | None, typer.Option("--id")] = None,
    socket: SocketOpt = None,
) -> None:
    """Place a floating text badge on the transparent HUD overlay."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            aid = await client.annotate(
                "label",
                annotation_id=annotation_id,
                x=x,
                y=y,
                text=text,
                color=color,
                ttl_ms=ttl,
            )
            console.print(f"[green]Drew label[/green] id=[cyan]{aid}[/cyan]")

    _run(_inner())


@annotate_app.command("reticle")
def annotate_reticle(
    x: float,
    y: float,
    color: Annotated[str, typer.Option("--color", "-c")] = "cyan",
    ttl: Annotated[int, typer.Option("--ttl")] = 800,
    socket: SocketOpt = None,
) -> None:
    """Flash a target reticle at logical coordinates `(x, y)`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            aid = await client.annotate("reticle", x=x, y=y, color=color, ttl_ms=ttl)
            console.print(f"[green]Flashed reticle[/green] id=[cyan]{aid}[/cyan] at ({x:.0f}, {y:.0f})")

    _run(_inner())


@annotate_app.command("mode")
def annotate_mode(
    mode: Annotated[str, typer.Argument(help="HUD mode: idle, active, coaching, yielded, or stopped.")],
    message: Annotated[str | None, typer.Option("--message", "-m", help="Custom status pill text.")] = None,
    socket: SocketOpt = None,
) -> None:
    """Set the HUD edge-glow border and top status pill mode."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            await client.set_overlay_mode(mode, message=message)
            console.print(f"[green]Overlay mode set to[/green] [bold cyan]{mode}[/bold cyan]")

    _run(_inner())


@annotate_app.command("clear")
def annotate_clear(
    annotation_id: Annotated[str | None, typer.Option("--id", help="Clear only a specific annotation ID.")] = None,
    reset_mode: Annotated[bool, typer.Option("--reset-mode", help="Also return HUD border to idle.")] = False,
    socket: SocketOpt = None,
) -> None:
    """Clear all on-screen annotations (or one by ID)."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            await client.clear_annotations(annotation_id)
            if reset_mode:
                await client.set_overlay_mode("idle")
            console.print("[green]Cleared annotations.[/green]")

    _run(_inner())


# ----------------------------------------------------------------------
# act
# ----------------------------------------------------------------------


@act_app.command("move")
def act_move(
    x: float,
    y: float,
    resume: Annotated[bool, typer.Option("--resume", help="Re-arm safety gate before acting.")] = False,
    socket: SocketOpt = None,
) -> None:
    """Move the cursor to canonical logical coordinates `(x, y)`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.move(x, y)
            console.print(f"[green]Moved[/green] cursor to ({x:.0f}, {y:.0f})")

    _run(_inner())


@act_app.command("click")
def act_click(
    x: float,
    y: float,
    button: Annotated[str, typer.Option("--button", "-b", help="left, right, or center")] = "left",
    clicks: Annotated[int, typer.Option("--clicks", "-n", help="1=single, 2=double, 3=triple")] = 1,
    mod: Annotated[list[str] | None, typer.Option("--mod", help="Modifier key(s): cmd, shift, alt, ctrl")] = None,
    no_reticle: Annotated[bool, typer.Option("--no-reticle", help="Disable target reticle flash.")] = False,
    resume: Annotated[bool, typer.Option("--resume", help="Re-arm safety gate before acting.")] = False,
    socket: SocketOpt = None,
) -> None:
    """Click at canonical logical coordinates `(x, y)`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.click(x, y, button=button, clicks=clicks, modifiers=mod, show_reticle=not no_reticle)
            console.print(f"[green]Clicked[/green] {button}×{clicks} at ({x:.0f}, {y:.0f})")

    _run(_inner())


@act_app.command("drag")
def act_drag(
    from_x: float,
    from_y: float,
    to_x: float,
    to_y: float,
    duration: Annotated[int, typer.Option("--duration", help="Drag duration in ms.")] = 250,
    button: Annotated[str, typer.Option("--button", "-b")] = "left",
    resume: Annotated[bool, typer.Option("--resume")] = False,
    socket: SocketOpt = None,
) -> None:
    """Drag from `(from_x, from_y)` to `(to_x, to_y)`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.drag(from_x, from_y, to_x, to_y, duration_ms=duration, button=button)
            console.print(f"[green]Dragged[/green] ({from_x:.0f},{from_y:.0f}) → ({to_x:.0f},{to_y:.0f})")

    _run(_inner())


@act_app.command("scroll")
def act_scroll(
    dy: Annotated[int, typer.Option("--dy", help="Vertical scroll delta in pixels (negative=down).")] = -200,
    dx: Annotated[int, typer.Option("--dx", help="Horizontal scroll delta in pixels.")] = 0,
    x: Annotated[float | None, typer.Option("--x", help="Optional cursor X before scrolling.")] = None,
    y: Annotated[float | None, typer.Option("--y", help="Optional cursor Y before scrolling.")] = None,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    socket: SocketOpt = None,
) -> None:
    """Scroll by `(dx, dy)` pixels."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.scroll(delta_x=dx, delta_y=dy, x=x, y=y)
            console.print(f"[green]Scrolled[/green] dx={dx}, dy={dy}")

    _run(_inner())


@act_app.command("type")
def act_type(
    text: str,
    delay: Annotated[int, typer.Option("--delay", help="Per-character delay in ms.")] = 8,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    socket: SocketOpt = None,
) -> None:
    """Type Unicode text via tagged synthetic `CGEvent`s."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.type_text(text, delay_ms=delay)
            console.print(f"[green]Typed[/green] {len(text)} character(s)")

    _run(_inner())


@act_app.command("key")
def act_key(
    key: str,
    mod: Annotated[list[str] | None, typer.Option("--mod", help="Modifier key(s): cmd, shift, alt, ctrl")] = None,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    socket: SocketOpt = None,
) -> None:
    """Press a named key with optional modifiers (e.g., `freefall act key space --mod cmd`)."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.press_key(key, modifiers=mod)
            combo = "+".join([*(mod or ()), key])
            console.print(f"[green]Pressed[/green] [bold]{combo}[/bold]")

    _run(_inner())


@act_app.command("press")
def act_press(
    element_id: int,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    socket: SocketOpt = None,
) -> None:
    """Invoke native `AXPress` on an element ID from the most recent `freefall inspect`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if resume:
                await client.resume()
            await client.ax_press(element_id)
            console.print(f"[green]AXPress succeeded[/green] on element #{element_id}")

    _run(_inner())


# ----------------------------------------------------------------------
# safety
# ----------------------------------------------------------------------


@safety_app.command("status")
def safety_status_cmd(socket: SocketOpt = None) -> None:
    """Show the current two-state safety gate (`ready` / `yielded` / `stopped`) and thresholds."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            status = await client.safety_status()
        cfg = status.config
        console.print(
            Panel(
                f"[bold]State:[/bold] [cyan]{status.state}[/cyan]\n"
                f"[bold]Event Tap:[/bold] {'[green]Active[/green]' if status.event_tap_active else '[yellow]Inactive[/yellow]'}\n"
                f"[bold]Mouse Yield Threshold:[/bold] {cfg.mouse_yield_threshold_px:.0f} px / "
                f"{cfg.mouse_window_seconds * 1000:.0f} ms\n"
                f"[bold]Double-Esc Window:[/bold] {cfg.double_escape_window_seconds * 1000:.0f} ms",
                title="Safety Gate",
                border_style="cyan",
            )
        )

    _run(_inner())


@safety_app.command("resume")
def safety_resume_cmd(socket: SocketOpt = None) -> None:
    """Re-arm the safety gate back to `ready`."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            res = await client.resume()
            console.print(f"[green]Resumed[/green] — state={res['state']}, tapActive={res['eventTapActive']}")

    _run(_inner())


@safety_app.command("stop")
def safety_stop_cmd(
    reason: Annotated[str, typer.Option("--reason")] = "cli_stop",
    socket: SocketOpt = None,
) -> None:
    """Trigger an immediate hard stop and clear annotations."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            state = await client.stop(reason=reason)
            console.print(f"[red]Hard stopped[/red] — state={state}")

    _run(_inner())


@safety_app.command("watch")
def safety_watch_cmd(
    mode: Annotated[str, typer.Option("--mode", help="Initial HUD mode while watching (active or coaching).")] = "active",
    socket: SocketOpt = None,
) -> None:
    """Interactive verification of Yield (move mouse/click) & Hard Stop (double-Esc)."""

    async def _inner() -> None:
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            res = await client.resume()
            await client.set_overlay_mode(mode)
            if not res.get("eventTapActive"):
                console.print(
                    "[yellow]Warning: CGEventTap is inactive (Accessibility permission missing). "
                    "Physical mouse/Esc events will not trigger until granted.[/yellow]"
                )
            console.print(
                Panel(
                    "• Move your mouse (>20 px) or click → triggers [bold yellow]YIELDED[/bold yellow]\n"
                    "• Press [bold]Esc[/bold] twice quickly → triggers [bold red]STOPPED[/bold red] & clears annotations\n"
                    "• Press [bold]Ctrl+C[/bold] in this terminal to exit",
                    title="Watching Human Takeover Events",
                    border_style="cyan",
                )
            )
            try:
                async for evt in client.events():
                    if evt.event == "safety.state_changed":
                        st = evt.data.get("state", "?")
                        reason = evt.data.get("reason", "")
                        cleared = evt.data.get("clearedAnnotations", False)
                        style = "red" if st == "stopped" else ("yellow" if st == "yielded" else "green")
                        console.print(
                            f"[{style}][bold]{st.upper()}[/bold][/{style}] "
                            f"reason=[cyan]{reason}[/cyan] clearedAnnotations={cleared}"
                        )
                        if st == "stopped":
                            console.print("[dim]Hard stop received — exiting watch.[/dim]")
                            break
            finally:
                try:
                    await client.set_overlay_mode("idle")
                except FreefallError:
                    pass

    try:
        _run(_inner())
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped watching.[/dim]")


# ----------------------------------------------------------------------
# coach & run (Phase 2: Open-Weights Vision Agent)
# ----------------------------------------------------------------------


async def _wait_for_enter_or_stop(prompt_text: str, stop_event: asyncio.Event | None = None) -> str | None:
    """Polls stdin non-blockingly with `select`, returning `None` immediately if `stop_event` fires."""
    if prompt_text:
        sys.stdout.write(prompt_text)
        sys.stdout.flush()

    while True:
        if stop_event is not None and stop_event.is_set():
            return None

        try:
            readable, _, _ = select.select([sys.stdin], [], [], 0.0)
        except (OSError, ValueError, io.UnsupportedOperation, AttributeError):
            if stop_event is not None:
                await stop_event.wait()
                return None
            return ""

        if readable:
            line = sys.stdin.readline()
            return "" if line == "" else line.rstrip("\r\n")

        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.05)
                return None
            except asyncio.TimeoutError:
                continue
        else:
            await asyncio.sleep(0.05)


def _print_agent_step(step: int, turn: Any, executed: tuple[str, ...]) -> None:
    stats = f"{turn.latency_ms:.0f} ms"
    if turn.tokens_per_sec:
        stats += f" · {turn.tokens_per_sec:.1f} tok/s"
    console.print(f"\n[bold cyan]Step {step}[/bold cyan] [dim]({stats})[/dim]")
    console.print(f"  {turn.explanation}")
    if getattr(turn, "parse_error", False) and getattr(turn, "raw_text", ""):
        preview = " ".join(str(turn.raw_text).split())
        if len(preview) > 160:
            preview = preview[:157] + "..."
        console.print(f"  [dim]raw: {preview}[/dim]")
    if executed:
        console.print(f"  [green]→[/green] {', '.join(executed)}")


def _print_agent_result(res: Any) -> None:
    style = "green" if res.status == "completed" else ("yellow" if res.status in ("declined", "max_steps") else "red")
    console.print(
        Panel(
            f"[bold]Status:[/bold] [{style}]{res.status}[/{style}]\n"
            f"[bold]Steps:[/bold] {res.steps}\n"
            f"[bold]Summary:[/bold] {res.summary}",
            title=f"freefall {res.mode}",
            border_style=style,
        )
    )


@app.command()
def coach(
    goal: Annotated[str, typer.Argument(help="Question or task to guide visually without touching your cursor.")],
    profile: Annotated[
        str,
        typer.Option("--profile", "-p", help="Model preset: fast (2B), balanced (4B), smart (35B-A3B), or gui (UI-TARS)."),
    ] = "fast",
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Explicit Hugging Face MLX model repo ID (overrides --profile)."),
    ] = None,
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help="Keep watching screen changes and advance guidance step-by-step."),
    ] = False,
    no_wait: Annotated[
        bool,
        typer.Option("--no-wait", help="Auto-clear annotations after 15s instead of waiting for Enter."),
    ] = False,
    max_steps: Annotated[int, typer.Option("--max-steps", help="Maximum guidance turns in --follow mode.")] = 10,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Bundle ID(s) to exclude from ScreenCaptureKit capture."),
    ] = None,
    max_dim: Annotated[int, typer.Option("--max-dim", help="Max downscaled screenshot dimension in pixels.")] = 1440,
    trace_dir: Annotated[
        Path | None,
        typer.Option("--trace-dir", help="Optional directory to save per-step screenshots and JSON traces."),
    ] = None,
    socket: SocketOpt = None,
) -> None:
    """Coach Mode: watch your screen and draw live annotations without clicking or typing."""
    from freefall.agent import AgentConfig, FreefallAgent
    from freefall.brain import MLXVLMBrain, resolve_model_id

    try:
        model_id = resolve_model_id(model=model, profile=profile)
    except ValueError as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    async def _inner() -> None:
        console.print(f"[bold yellow]Coach Mode[/bold yellow] · model=[cyan]{model_id}[/cyan]")
        brain = MLXVLMBrain(model_id)
        cfg = AgentConfig(
            max_steps=max_steps,
            max_dimension=max_dim,
            follow=follow,
            excluded_bundle_ids=tuple(exclude or ()),
            trace_dir=trace_dir,
        )

        async def _wait_dismiss(_turn: Any, stop_event: asyncio.Event) -> None:
            console.print("[dim]Annotations active on screen — press Enter (or Esc×2) to clear.[/dim]")
            await _wait_for_enter_or_stop("", stop_event)

        try:
            async with FreefallClient(socket_path=socket, auto_start=True) as client:
                agent = FreefallAgent(
                    client,
                    brain,
                    cfg,
                    on_step=_print_agent_step,
                    on_coach_wait=None if (follow or no_wait) else _wait_dismiss,
                    on_status=lambda msg: console.print(f"[dim]{msg}[/dim]"),
                )
                result = await agent.coach(goal)
                _print_agent_result(result)
        finally:
            await brain.close()

    try:
        _run(_inner())
    except KeyboardInterrupt:
        console.print("\n[dim]Coach stopped.[/dim]")


@app.command()
def run(
    goal: Annotated[str, typer.Argument(help="Desktop task for freefall to execute autonomously.")],
    profile: Annotated[
        str,
        typer.Option("--profile", "-p", help="Model preset: fast (2B), balanced (4B), smart (35B-A3B), or gui (UI-TARS)."),
    ] = "fast",
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Explicit Hugging Face MLX model repo ID (overrides --profile)."),
    ] = None,
    max_steps: Annotated[int, typer.Option("--max-steps", help="Maximum perceive/act iterations.")] = 15,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive confirmation prompts for destructive guardrails."),
    ] = False,
    no_fast_path: Annotated[
        bool,
        typer.Option("--no-fast-path", help="Disable deterministic zero-VLM fast-path for trivial commands."),
    ] = False,
    exclude: Annotated[
        list[str] | None,
        typer.Option("--exclude", help="Bundle ID(s) to exclude from ScreenCaptureKit capture."),
    ] = None,
    max_dim: Annotated[int, typer.Option("--max-dim", help="Max downscaled screenshot dimension in pixels.")] = 1440,
    trace_dir: Annotated[
        Path | None,
        typer.Option("--trace-dir", help="Optional directory to save per-step screenshots and JSON traces."),
    ] = None,
    socket: SocketOpt = None,
) -> None:
    """Autonomous Mode: perceive -> plan/batch -> guardrail -> act -> verify."""
    from freefall.agent import AgentConfig, FreefallAgent
    from freefall.brain import MLXVLMBrain, resolve_model_id

    try:
        model_id = resolve_model_id(model=model, profile=profile)
    except ValueError as exc:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    async def _inner() -> None:
        console.print(f"[bold cyan]Autonomous Run[/bold cyan] · model=[cyan]{model_id}[/cyan] · Esc×2 to stop")
        brain = MLXVLMBrain(model_id)
        cfg = AgentConfig(
            max_steps=max_steps,
            max_dimension=max_dim,
            auto_approve=yes,
            enable_fast_path=not no_fast_path,
            excluded_bundle_ids=tuple(exclude or ()),
            trace_dir=trace_dir,
            # Answering in this terminal moves focus away from the target app.
            restore_target_after_confirm=True,
        )

        async def _confirm(action: Any, decision: Any) -> bool:
            reasons_txt = "\n".join(f"• {r}" for r in decision.reasons)
            console.print(
                Panel(
                    f"[bold]Proposed action:[/bold] [cyan]{action.summary()}[/cyan]\n"
                    + (f"[bold]Target label:[/bold] {decision.target_label}\n" if decision.target_label else "")
                    + f"\n{reasons_txt}",
                    title="Destructive Action Guardrail",
                    border_style="yellow",
                )
            )
            return await asyncio.to_thread(typer.confirm, "Allow this action?", default=False)

        agent_holder: list[FreefallAgent] = []

        async def _on_yield(reason: str) -> bool:
            console.print(
                f"\n[bold yellow]Yielded to you[/bold yellow] ({reason}). "
                "Press [bold]Enter[/bold] to resume, or type [bold]q[/bold] (or Esc×2) to stop."
            )
            stop_ev = agent_holder[0]._stop_event if agent_holder else None
            reply = await _wait_for_enter_or_stop("", stop_ev)
            if reply is None:
                return False
            return reply.strip().lower() not in ("q", "quit", "stop", "n", "no")

        try:
            async with FreefallClient(socket_path=socket, auto_start=True) as client:
                agent = FreefallAgent(
                    client,
                    brain,
                    cfg,
                    on_confirm=_confirm,
                    on_yield=_on_yield,
                    on_step=_print_agent_step,
                    on_status=lambda msg: console.print(f"[dim]{msg}[/dim]"),
                )
                agent_holder.append(agent)
                result = await agent.run(goal)
                _print_agent_result(result)
        finally:
            await brain.close()

    try:
        _run(_inner())
    except KeyboardInterrupt:
        console.print("\n[dim]Run interrupted.[/dim]")


@app.command()
def voice(
    models: Path = Path.home() / ".cache/freefall/voice",
    request_mic: bool = typer.Option(False, "--request-mic"),
    check_approval: bool = typer.Option(
        False, "--check-approval", help="Test both Shift keys without listening or executing a task."
    ),
    check_mic: bool = typer.Option(False, "--check-mic"),
    control: bool = typer.Option(False, "--control", help="Allow HUD-approved Computer commands."),
    echo_cancel: bool = typer.Option(False, "--echo-cancel", help="Enable native voice processing."),
    metrics: bool = typer.Option(False, "--metrics", help="Print local latency percentiles."),
    show_transcript: bool = typer.Option(
        False, "--show-transcript", help="Print recognized speech, route and replies in terminal scrollback."
    ),
    profile: str = typer.Option("fast", "--profile", help="Vision model profile."),
    exclude: list[str] | None = typer.Option(None, "--exclude"),
    socket: SocketOpt = None,
) -> None:
    """Ask follow-up questions or opt into physically confirmed desktop control."""
    from freefall.agent import AgentConfig, FreefallAgent
    from freefall.brain import MLXVLMBrain, resolve_model_id
    from freefall.voice import VoiceOptions, run_voice

    async def _inner():
        async with FreefallClient(socket_path=socket, auto_start=True) as client:
            if check_approval:
                print("Wait for the test HUD. Hold left Shift, add right Shift, then release both within 12 seconds.")
                try:
                    result = await client.call("voice.check_approval", timeout=14)
                except FreefallRPCError as exc:
                    if exc.code != "UNKNOWN_METHOD":
                        raise
                    raise FreefallError(
                        "Restart the daemon with uv run freefall daemon stop and uv run freefall doctor."
                    ) from exc
                except TimeoutError as exc:
                    raise FreefallError("Approval check timed out waiting for the daemon.") from exc
                if result != "approved":
                    raise FreefallError(str(result))
                print("Both Shift keys detected and released. No task ran.")
                return
            if check_mic:
                console.print("Microphone", await client.call("voice.permission"))
                return
            try:
                brain = MLXVLMBrain(resolve_model_id(profile=profile), max_tokens=384)
            except ValueError as exc:
                raise FreefallError(str(exc)) from exc
            try:
                config = AgentConfig(excluded_bundle_ids=tuple(exclude or ()))
                options = VoiceOptions(
                    control=control, echo_cancel=echo_cancel, metrics=metrics, show_transcript=show_transcript
                )
                await run_voice(FreefallAgent(client, brain, config), models, request_mic, options)
            finally:
                await brain.close()

    try:
        _run(_inner())
    except KeyboardInterrupt:
        console.print("Voice stopped.")


if __name__ == "__main__":
    app()
