from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from rich.console import Console

from harness_bridge import __version__
from harness_bridge.core.exceptions import UpdateError
from harness_bridge.core.process import run_command_safe, terminate_pid_group

# Suppress httpx INFO logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

DEFAULT_REPO = "sukumar1210/harness-bridge"
CACHE_DIR = Path.home() / ".harness-bridge"
CACHE_FILE = CACHE_DIR / "update_cache.json"
CHECK_INTERVAL_SECONDS = 86400  # 24 hours

err_console = Console(stderr=True)


def parse_semver(v: str) -> tuple[int, ...]:
    """Parse a semantic version string into a numeric tuple for comparison."""
    clean = v.lstrip("v").strip()
    parts = []
    for p in clean.split("."):
        p_clean = p.split("-")[0].split("+")[0]
        try:
            parts.append(int(p_clean))
        except ValueError:
            break
    return tuple(parts) if parts else (0, 0, 0)


def _is_container_pid(pid: int) -> bool:
    """Return True if the given host PID belongs to a containerized cgroup."""
    cgroup_file = Path(f"/proc/{pid}/cgroup")
    try:
        content = cgroup_file.read_text(encoding="utf-8", errors="ignore")
        return any(tok in content for tok in ("/docker/", "docker-", "/containerd/", "/kubepods/"))
    except Exception:
        return False


def find_running_serve_pids() -> list[int]:
    """Find all running host harness-bridge serve process IDs excluding the current process."""
    current_pid = os.getpid()
    serve_pids: list[int] = []

    # On POSIX systems with /proc
    proc_dir = Path("/proc")
    if proc_dir.exists():
        for pid_entry in proc_dir.iterdir():
            if not pid_entry.is_dir() or not pid_entry.name.isdigit():
                continue
            pid = int(pid_entry.name)
            if pid == current_pid:
                continue
            cmdline_file = pid_entry / "cmdline"
            try:
                cmdline = (
                    cmdline_file.read_bytes()
                    .replace(b"\x00", b" ")
                    .decode("utf-8", errors="replace")
                )
                if "harness-bridge" in cmdline and "serve" in cmdline:
                    if not _is_container_pid(pid):
                        serve_pids.append(pid)
            except (PermissionError, FileNotFoundError, ProcessLookupError):
                continue
        return serve_pids

    # Fallback for systems without /proc (e.g. macOS)
    if sys.platform != "win32":
        try:
            res = subprocess.run(
                ["pgrep", "-f", "harness-bridge.*serve"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    try:
                        p = int(line.strip())
                        if p != current_pid:
                            serve_pids.append(p)
                    except ValueError:
                        pass
        except Exception:
            pass

    return serve_pids


def restart_running_servers() -> int:
    """Gracefully terminate running background serve instances without killing parent agent process groups."""
    import signal

    pids = find_running_serve_pids()
    restarted = 0
    for pid in pids:
        try:
            if sys.platform == "win32":
                terminate_pid_group(pid, timeout=1.5)
            else:
                # Signal ONLY the serve PID itself; stdio MCP children share their parent
                # CLI/IDE process group (PGID), so killpg would terminate agy/claude itself.
                os.kill(pid, signal.SIGTERM)
            restarted += 1
        except Exception:
            pass
    return restarted


async def check_for_updates(
    repo: str = DEFAULT_REPO,
    force: bool = False,
) -> tuple[bool, str, str, str | None]:
    """Check GitHub Releases for an available update.

    Returns:
        (has_update, current_version, latest_version, wheel_url)
    """
    now = time.time()
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    if not force and CACHE_FILE.exists():
        try:
            cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            last_check = cache.get("last_check", 0)
            if now - last_check < CHECK_INTERVAL_SECONDS:
                latest = cache.get("latest_version", __version__)
                wheel = cache.get("wheel_url")
                has_update = parse_semver(latest) > parse_semver(__version__)
                return has_update, __version__, latest, wheel
        except Exception:
            pass

    url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": f"harness-bridge/{__version__}",
    }

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 404:
                cache_data = {
                    "last_check": now,
                    "latest_version": __version__,
                    "wheel_url": None,
                }
                CACHE_FILE.write_text(json.dumps(cache_data, indent=2), encoding="utf-8")
                return False, __version__, __version__, None
            resp.raise_for_status()
            data = resp.json()

        latest_tag = data.get("tag_name", "").lstrip("v").strip()
        if not latest_tag:
            return False, __version__, __version__, None

        wheel_url = None
        for asset in data.get("assets", []):
            if asset.get("name", "").endswith(".whl"):
                wheel_url = asset.get("browser_download_url")
                break

        cache_data = {
            "last_check": now,
            "latest_version": latest_tag,
            "wheel_url": wheel_url,
        }
        CACHE_FILE.write_text(json.dumps(cache_data, indent=2), encoding="utf-8")

        has_update = parse_semver(latest_tag) > parse_semver(__version__)
        return has_update, __version__, latest_tag, wheel_url

    except Exception as e:
        if force:
            raise UpdateError(f"Failed to check GitHub releases: {e}") from e
        return False, __version__, __version__, None


async def maybe_notify_update(repo: str = DEFAULT_REPO) -> None:
    """Passively notify the user on stderr if an update is available without blocking stdout."""
    try:
        has_update, current, latest, _ = await check_for_updates(repo, force=False)
        if has_update:
            err_console.print(
                f"[yellow][harness-bridge][/yellow] Update available: v{current} -> v{latest}. "
                "Run 'harness-bridge update' to upgrade."
            )
    except Exception:
        pass


async def perform_update(repo: str = DEFAULT_REPO) -> bool:
    """Download the latest release wheel from GitHub and upgrade the local installation."""
    err_console.print(f"[bold cyan]Checking for updates on {repo}...[/bold cyan]")
    has_update, current, latest, wheel_url = await check_for_updates(repo, force=True)

    if not has_update:
        err_console.print(f"[green]harness-bridge is already up to date (v{current}).[/green]")
        # Check if there are running background instances to refresh
        reloaded = restart_running_servers()
        if reloaded > 0:
            err_console.print(
                f"[dim]Reloaded {reloaded} active harness-bridge serve process(es). Connected MCP clients will automatically reconnect.[/dim]"
            )
        return True

    err_console.print(
        f"[bold yellow]New version available: v{latest} (current: v{current})[/bold yellow]"
    )

    py_exe = Path(sys.executable)
    # Check if we are inside a virtual environment
    venv_pip = py_exe.parent / ("pip.exe" if sys.platform == "win32" else "pip")

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)

        if wheel_url:
            err_console.print(f"Downloading release wheel: {wheel_url}...")
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                resp = await client.get(wheel_url)
                resp.raise_for_status()
                wheel_file = tmp_path / wheel_url.split("/")[-1]
                wheel_file.write_bytes(resp.content)
            target_install = str(wheel_file)
        else:
            # Fallback to git release tarball
            target_install = f"git+https://github.com/{repo}.git@v{latest}"

        err_console.print("Installing updated package...")
        if venv_pip.exists():
            cmd = [str(venv_pip), "install", "--upgrade", target_install]
        else:
            cmd = [str(py_exe), "-m", "pip", "install", "--upgrade", target_install]

        code, stdout, stderr = await run_command_safe(cmd, timeout=120.0)
        if code != 0:
            raise UpdateError(f"Update installation failed (exit {code}):\n{stderr or stdout}")

    # Seamlessly reload running servers so clients pick up updated code
    reloaded = restart_running_servers()
    if reloaded > 0:
        err_console.print(
            f"[dim]Reloaded {reloaded} active harness-bridge serve process(es). Connected MCP clients will automatically reconnect.[/dim]"
        )

    err_console.print(
        f"[bold green]Successfully upgraded harness-bridge to v{latest}![/bold green]"
    )
    return True
