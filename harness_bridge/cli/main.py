from __future__ import annotations

import asyncio
import platform
import sys
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from harness_bridge import __version__
from harness_bridge.core.types import TaskSpec, WorkspaceMode
from harness_bridge.core.updater import (
    check_for_updates,
    maybe_notify_update,
    perform_update,
    restart_running_servers,
)
from harness_bridge.drivers.registry import list_all_harness_info
from harness_bridge.server.mcp_server import run_server
from harness_bridge.session.manager import SessionManager

app = typer.Typer(
    name="harness-bridge",
    help="Multi-harness inter-agent communication bus and MCP server for AI coding agents.",
    add_completion=False,
)

console = Console()
err_console = Console(stderr=True)


@app.callback()
def main_callback(ctx: typer.Context) -> None:
    """Pre-run hook: check for updates passively for commands that produce rich interactive output."""
    if ctx.invoked_subcommand not in ("serve", "version", None):
        try:
            asyncio.run(maybe_notify_update())
        except Exception:
            pass


@app.command(name="serve")
def serve_command(
    transport: str = typer.Option(
        "stdio",
        "--transport",
        "-t",
        help="MCP transport protocol: 'stdio', 'sse', 'http', or 'unified' (default: stdio).",
    ),
    host: str = typer.Option(
        "0.0.0.0",
        "--host",
        "-h",
        help="Host address to bind for network transports (default: 0.0.0.0).",
    ),
    port: int = typer.Option(
        8000,
        "--port",
        "-p",
        help="Port to bind for network transports (default: 8000).",
    ),
    embedded_worker: bool = typer.Option(
        True,
        "--embedded-worker/--no-embedded-worker",
        help="Auto-spawn in-process embedded worker for locally installed harnesses (default: True).",
    ),
) -> None:
    """Start the Model Context Protocol (MCP) server."""
    try:
        if not embedded_worker:
            asyncio.run(
                run_server(transport=transport, host=host, port=port, enable_embedded_worker=False)
            )
        else:
            asyncio.run(run_server(transport=transport, host=host, port=port))
    except KeyboardInterrupt:
        err_console.print("[yellow]MCP server stopped by user.[/yellow]")
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(code=1) from e


worker_app = typer.Typer(
    help="Manage native execution workers for Harness Bridge.",
    invoke_without_command=True,
)
service_app = typer.Typer(help="Manage persistent OS background service for worker daemon.")
worker_app.add_typer(service_app, name="service")
app.add_typer(worker_app, name="worker")


def _run_worker_daemon(
    server: str,
    token: Optional[str] = None,
    harnesses: Optional[str] = None,
    worker_id: Optional[str] = None,
) -> None:
    from harness_bridge.worker.daemon import WorkerDaemon

    harness_list = [h.strip() for h in harnesses.split(",") if h.strip()] if harnesses else None
    daemon = WorkerDaemon(
        server_url=server,
        token=token,
        harnesses=harness_list,
        worker_id=worker_id,
    )
    console.print(
        Panel.fit(
            f"[bold green]Starting Harness Bridge Worker Daemon[/bold green]\n"
            f"[cyan]Server URL:[/cyan] {server}\n"
            f"[cyan]Worker ID:[/cyan] {daemon.worker_id}\n"
            f"[cyan]Advertised Harnesses:[/cyan] {', '.join(daemon.harnesses) or '[red]None installed[/red]'}\n"
            f"[dim]Press Ctrl+C to terminate.[/dim]",
            title="Harness Bridge Worker",
            border_style="green",
        )
    )
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        daemon.stop()
        err_console.print("[yellow]Worker daemon stopped by user.[/yellow]")


@worker_app.callback(invoke_without_command=True)
def worker_callback(
    ctx: typer.Context,
    server: str = typer.Option(
        "http://localhost:8000",
        "--server",
        "-s",
        help="Target Harness Bridge server URL (e.g. 'http://localhost:8000').",
    ),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        envvar="HARNESS_BRIDGE_TOKEN",
        help="Authentication bearer token (or set HARNESS_BRIDGE_TOKEN env var).",
    ),
    harnesses: Optional[str] = typer.Option(
        None,
        "--harness",
        "-H",
        help="Comma-separated harness types to advertise (default: auto-detect installed harnesses).",
    ),
    worker_id: Optional[str] = typer.Option(
        None,
        "--worker-id",
        help="Custom worker identity string (default: auto-generated from hostname and pid).",
    ),
) -> None:
    """Run a decoupled worker daemon connecting outward to a central Harness Bridge server."""
    if ctx.invoked_subcommand is None:
        _run_worker_daemon(server=server, token=token, harnesses=harnesses, worker_id=worker_id)


@worker_app.command(name="run")
def worker_run_command(
    server: str = typer.Option(
        "http://localhost:8000",
        "--server",
        "-s",
        help="Target Harness Bridge server URL (e.g. 'http://localhost:8000').",
    ),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        envvar="HARNESS_BRIDGE_TOKEN",
        help="Authentication bearer token (or set HARNESS_BRIDGE_TOKEN env var).",
    ),
    harnesses: Optional[str] = typer.Option(
        None,
        "--harness",
        "-H",
        help="Comma-separated harness types to advertise (default: auto-detect installed harnesses).",
    ),
    worker_id: Optional[str] = typer.Option(
        None,
        "--worker-id",
        help="Custom worker identity string (default: auto-generated from hostname and pid).",
    ),
) -> None:
    """Run foreground worker daemon connecting outward to a central Harness Bridge server."""
    _run_worker_daemon(server=server, token=token, harnesses=harnesses, worker_id=worker_id)


def _print_service_status(status: Any, action: str = "Status") -> None:
    color = "green" if status.active else ("yellow" if status.installed else "red")
    active_str = (
        "[bold green]Active (running)[/bold green]"
        if status.active
        else "[bold yellow]Inactive (stopped)[/bold yellow]"
    )
    installed_str = "[green]Installed[/green]" if status.installed else "[red]Not installed[/red]"

    content = [
        f"[bold]Manager:[/bold] {status.manager}",
        f"[bold]Installed:[/bold] {installed_str}",
        f"[bold]State:[/bold] {active_str}",
    ]
    if status.unit_path:
        content.append(f"[bold]Path:[/bold] {status.unit_path}")
    if status.details:
        content.append(f"\n[dim]{status.details}[/dim]")

    console.print(
        Panel.fit(
            "\n".join(content),
            title=f"Worker OS Service ({action})",
            border_style=color,
        )
    )


@service_app.command(name="install")
def service_install_command(
    server: str = typer.Option(
        "http://localhost:8000",
        "--server",
        "-s",
        help="Target Harness Bridge server URL (e.g. 'http://localhost:8000').",
    ),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        envvar="HARNESS_BRIDGE_TOKEN",
        help="Authentication bearer token (or set HARNESS_BRIDGE_TOKEN env var).",
    ),
    harnesses: Optional[str] = typer.Option(
        None,
        "--harness",
        "-H",
        help="Comma-separated harness types to advertise (default: auto-detect installed harnesses).",
    ),
    no_start: bool = typer.Option(
        False,
        "--no-start",
        help="Install service unit without starting immediately.",
    ),
) -> None:
    """Install native worker daemon as a managed background OS user service (systemd/launchd)."""
    from harness_bridge.worker.service import install_worker_service

    harness_list = [h.strip() for h in harnesses.split(",") if h.strip()] if harnesses else None
    status = install_worker_service(
        server_url=server,
        token=token,
        harnesses=harness_list,
        auto_start=not no_start,
    )
    _print_service_status(status, action="Installed")


@service_app.command(name="uninstall")
def service_uninstall_command() -> None:
    """Uninstall native worker OS user service."""
    from harness_bridge.worker.service import uninstall_worker_service

    status = uninstall_worker_service()
    _print_service_status(status, action="Uninstalled")


@service_app.command(name="start")
def service_start_command() -> None:
    """Start the native worker OS background service."""
    from harness_bridge.worker.service import start_worker_service

    status = start_worker_service()
    _print_service_status(status, action="Started")


@service_app.command(name="stop")
def service_stop_command() -> None:
    """Stop the native worker OS background service."""
    from harness_bridge.worker.service import stop_worker_service

    status = stop_worker_service()
    _print_service_status(status, action="Stopped")


@service_app.command(name="restart")
def service_restart_command() -> None:
    """Restart the native worker OS background service."""
    from harness_bridge.worker.service import restart_worker_service

    status = restart_worker_service()
    _print_service_status(status, action="Restarted")


@service_app.command(name="status")
def service_status_command() -> None:
    """Display status of the native worker OS background service."""
    from harness_bridge.worker.service import get_worker_service_status

    status = get_worker_service_status()
    _print_service_status(status, action="Status")


@app.command(name="adapter")
def adapter_command(
    server: str = typer.Option(
        "http://localhost:8000",
        "--server",
        "-s",
        help="Target central Harness Bridge broker URL (e.g. 'http://localhost:8000').",
    ),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        envvar="HARNESS_BRIDGE_TOKEN",
        help="Authentication bearer token (or set HARNESS_BRIDGE_TOKEN env var).",
    ),
) -> None:
    """Run local MCP adapter exposing remote broker tools over stdio to local AI agents."""
    from harness_bridge.adapter.proxy import MCPBrokerProxy

    proxy = MCPBrokerProxy(server_url=server, token=token)
    try:
        asyncio.run(proxy.run_stdio_async())
    except KeyboardInterrupt:
        err_console.print("[yellow]MCP adapter stopped by user.[/yellow]")


@app.command(name="list")
def list_command() -> None:
    """List supported AI agent harnesses and their detection status on system PATH."""
    harnesses = list_all_harness_info()

    table = Table(title="Supported Agent Harnesses", header_style="bold cyan")
    table.add_column("Harness", style="bold")
    table.add_column("CLI Binary")
    table.add_column("Status")
    table.add_column("Resolved Path")

    for h in harnesses:
        status = "[green]✓ Installed[/green]" if h.installed else "[red]✗ Not Found[/red]"
        table.add_row(
            h.name,
            h.binary,
            status,
            h.path or "[dim]N/A[/dim]",
        )

    console.print(table)


@app.command(name="version")
def version_command() -> None:
    """Display Harness Bridge version, Python runtime, and host OS information."""
    console.print(
        f"[bold cyan]Harness Bridge[/bold cyan] v{__version__}\n"
        f"Python: {platform.python_version()} ({sys.executable})\n"
        f"Platform: {platform.system()} {platform.release()} ({platform.machine()})"
    )


@app.command(name="update")
def update_command(
    check: bool = typer.Option(
        False, "--check", "-c", help="Check for available updates without installing."
    ),
    repo: str = typer.Option(
        "sukumar1210/harness-bridge", "--repo", "-r", help="Target GitHub repository."
    ),
) -> None:
    """Check for new releases on GitHub and self-update the local installation."""
    if check:
        has_update, current, latest, _ = asyncio.run(check_for_updates(repo, force=True))
        if has_update:
            console.print(
                f"[bold yellow]Update available:[/bold yellow] v{current} -> [bold green]v{latest}[/bold green]"
            )
            console.print("Run [bold cyan]harness-bridge update[/bold cyan] to install.")
        else:
            console.print(f"[green]harness-bridge is up to date (v{current}).[/green]")
    else:
        success = asyncio.run(perform_update(repo))
        if not success:
            raise typer.Exit(code=1)


@app.command(name="reload")
def reload_command() -> None:
    """Restart running background MCP servers so clients immediately pick up updated code."""
    count = restart_running_servers()
    if count > 0:
        console.print(
            f"[bold green]Successfully reloaded {count} running harness-bridge serve instance(s).[/bold green]\n"
            "[dim]Connected MCP clients (Claude Code, Antigravity) will automatically reconnect on their next turn.[/dim]"
        )
    else:
        console.print("[green]No stale background harness-bridge serve instances found.[/green]")


@app.command(name="restart", hidden=True)
def restart_command() -> None:
    """Alias for reload."""
    reload_command()


@app.command(name="run")
def run_task_command(
    prompt: str = typer.Argument(
        ...,
        help="Prompt or task instructions to dispatch (e.g. dev work, code review, or exploration).",
    ),
    target: str = typer.Option(
        ..., "--target", "-t", help="Target harness name (e.g. 'claude', 'agy')."
    ),
    workspace: str = typer.Option(
        "inherit",
        "--workspace",
        "-w",
        help="Workspace mode ('inherit' for same repo, 'worktree' for isolated branch sandbox; remember to clean up when done).",
    ),
    session_id: Optional[str] = typer.Option(
        None, "--session-id", "-s", help="Existing session ID to resume."
    ),
    timeout: int = typer.Option(300, "--timeout", help="Execution timeout in seconds."),
    repo_root: Optional[Path] = typer.Option(
        None, "--repo-root", help="Path to repository root (defaults to CWD)."
    ),
) -> None:
    """Dispatch a task turn to a target AI harness."""
    mode: WorkspaceMode = "worktree" if workspace == "worktree" else "inherit"
    spec = TaskSpec(
        harness=target,
        prompt=prompt,
        session_id=session_id,
        workspace_mode=mode,
        timeout_seconds=timeout,
        repo_root=str(repo_root.resolve()) if repo_root else str(Path.cwd().resolve()),
        is_resume=session_id is not None,
    )

    manager = SessionManager()
    with console.status(f"[bold cyan]Dispatching turn to {target}...[/bold cyan]"):
        result = asyncio.run(manager.execute_task(spec))

    status_color = "green" if result.status == "completed" else "red"
    console.print(
        Panel(
            f"[bold]Session ID:[/bold] {result.session_id}\n"
            f"[bold]Status:[/bold] [{status_color}]{result.status}[/{status_color}]\n"
            f"[bold]Duration:[/bold] {result.duration_seconds}s\n"
            f"[bold]Exit Code:[/bold] {result.exit_code}\n\n"
            f"[bold]Output:[/bold]\n{result.output}",
            title=f"Task Result ({result.harness})",
            border_style=status_color,
        )
    )

    if result.diff:
        console.print(
            Panel(
                result.diff,
                title="Generated Git Diff (from isolated worktree)",
                border_style="yellow",
            )
        )


@app.command(name="test")
def test_command() -> None:
    """Run local self-diagnostics verifying driver discovery and git worktree isolation."""
    console.print("[bold cyan]Running Harness Bridge self-diagnostics...[/bold cyan]")

    harnesses = list_all_harness_info()
    found = [h.name for h in harnesses if h.installed]
    if found:
        console.print(f"[green]✓ Detected installed harnesses:[/green] {', '.join(found)}")
    else:
        console.print(
            "[yellow]! No supported harnesses currently installed on system PATH.[/yellow]"
        )

    # Check git repository
    is_git = (Path.cwd() / ".git").exists()
    if is_git:
        console.print("[green]✓ Current directory is a valid git repository.[/green]")
    else:
        console.print("[yellow]! Current directory is not a git repository.[/yellow]")

    console.print("[bold green]Diagnostics complete.[/bold green]")


@app.command(name="setup")
def setup_command(
    executable: Optional[str] = typer.Option(
        None, "--executable", "-e", help="Custom executable command or path for harness-bridge."
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Force re-registration even if already configured."
    ),
    docker: bool = typer.Option(
        False,
        "--docker",
        "-d",
        help="Register Harness Bridge using the central Docker broker SSE endpoint rather than local stdio.",
    ),
    server: Optional[str] = typer.Option(
        None,
        "--server",
        "-s",
        help="Target central Harness Bridge broker URL (e.g. 'http://localhost:8000').",
    ),
    port: int = typer.Option(
        8000,
        "--port",
        "-p",
        help="Broker port when using --docker without --server (default: 8000).",
    ),
    adapter: bool = typer.Option(
        False,
        "--adapter",
        help="Register local stdio MCP adapter ('harness-bridge adapter --server <url>') instead of direct SSE.",
    ),
    docker_image: str = typer.Option(
        "harness-bridge:latest",
        "--image",
        help="Docker image tag to register when using --docker (default: harness-bridge:latest).",
    ),
) -> None:
    """One-shot setup: auto-detect all installed agent harnesses and register Harness Bridge as an MCP server."""
    from harness_bridge.core.setup import setup_all_harnesses

    if adapter:
        target = server or f"http://localhost:{port}"
        mode_label = f"local MCP adapter ({target})"
    elif docker or server:
        target = server or f"http://localhost:{port}"
        mode_label = f"central broker SSE ({target}/sse)"
    else:
        mode_label = "local host executable (stdio)"
    console.print(
        f"[bold cyan]Running one-shot setup for installed AI agent harnesses using {mode_label}...[/bold cyan]"
    )
    results = asyncio.run(
        setup_all_harnesses(
            executable=executable,
            force=force,
            use_docker=docker,
            docker_image=docker_image,
            port=port,
            server_url=server,
            use_adapter=adapter,
        )
    )

    table = Table(title="Harness MCP Setup Status", header_style="bold cyan")
    table.add_column("Harness", style="bold")
    table.add_column("Binary")
    table.add_column("Status")
    table.add_column("Details")

    for res in results:
        if res.status == "configured":
            status_str = "[bold green]✓ Configured[/bold green]"
        elif res.status == "already_configured":
            status_str = "[green]✓ Already Registered[/green]"
        elif res.status == "not_installed":
            status_str = "[dim yellow]⚠ Not Installed[/dim yellow]"
        else:
            status_str = "[bold red]✗ Failed[/bold red]"

        table.add_row(res.harness, res.binary, status_str, res.message)

    console.print(table)


if __name__ == "__main__":
    app()
