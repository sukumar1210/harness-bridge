from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel

logger = logging.getLogger("harness-bridge.worker.service")

SERVICE_NAME = "harness-bridge-worker"


class ServiceStatus(BaseModel):
    """Status details for the managed native worker OS service."""

    installed: bool
    active: bool
    manager: str  # 'systemd', 'launchd', or 'unsupported'
    service_name: str
    unit_path: str | None = None
    details: str | None = None


def detect_service_manager() -> str:
    """Detect available OS user service manager: 'systemd', 'launchd', or 'unsupported'."""
    system = platform.system().lower()
    if system == "linux" and shutil.which("systemctl") is not None:
        return "systemd"
    elif system == "darwin" and shutil.which("launchctl") is not None:
        return "launchd"
    return "unsupported"


def _build_systemd_env() -> dict[str, str]:
    """Ensure DBUS_SESSION_BUS_ADDRESS and XDG_RUNTIME_DIR are populated for systemctl --user."""
    env = dict(os.environ)
    try:
        uid = os.getuid()
        bus_sock = f"/run/user/{uid}/bus"
        user_dir = f"/run/user/{uid}"
        if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(bus_sock):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
        if not env.get("XDG_RUNTIME_DIR") and os.path.exists(user_dir):
            env["XDG_RUNTIME_DIR"] = user_dir
    except AttributeError:
        pass
    return env


def _run_cmd(cmd: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Execute a system command safely and capture output."""
    try:
        res = subprocess.run(
            cmd,
            env=env or _build_systemd_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=15.0,
        )
        return res.returncode, res.stdout, res.stderr
    except Exception as exc:
        return -1, "", str(exc)


# ------------------------------------------------------------------------------
# Systemd Implementation (Linux)
# ------------------------------------------------------------------------------


def _get_systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"


def _generate_systemd_unit(
    executable: str,
    server_url: str,
    token: str | None = None,
    harnesses: list[str] | None = None,
) -> str:
    args = [f"--server {server_url}"]
    if token:
        args.append(f"--token {token}")
    if harnesses:
        for h in harnesses:
            args.append(f"--harness {h}")

    args_str = " ".join(args)
    return f"""[Unit]
Description=Harness Bridge Native Worker Daemon
After=network-online.target
Documentation=https://github.com/sukumar1210/harness-bridge

[Service]
Type=simple
WorkingDirectory=%h
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart={executable} worker run {args_str}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def _systemd_install(
    executable: str,
    server_url: str,
    token: str | None = None,
    harnesses: list[str] | None = None,
    auto_start: bool = True,
) -> ServiceStatus:
    unit_path = _get_systemd_unit_path()
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_content = _generate_systemd_unit(
        executable=executable, server_url=server_url, token=token, harnesses=harnesses
    )
    unit_path.write_text(unit_content, encoding="utf-8")

    _run_cmd(["systemctl", "--user", "daemon-reload"])
    _run_cmd(["systemctl", "--user", "enable", SERVICE_NAME])

    if auto_start:
        _run_cmd(["systemctl", "--user", "restart", SERVICE_NAME])

    return _systemd_status()


def _systemd_uninstall() -> ServiceStatus:
    _run_cmd(["systemctl", "--user", "stop", SERVICE_NAME])
    _run_cmd(["systemctl", "--user", "disable", SERVICE_NAME])

    unit_path = _get_systemd_unit_path()
    if unit_path.exists():
        unit_path.unlink()

    _run_cmd(["systemctl", "--user", "daemon-reload"])
    return _systemd_status()


def _systemd_status() -> ServiceStatus:
    unit_path = _get_systemd_unit_path()
    installed = unit_path.exists()
    if not installed:
        return ServiceStatus(
            installed=False,
            active=False,
            manager="systemd",
            service_name=SERVICE_NAME,
            unit_path=str(unit_path),
            details="Service unit file not installed.",
        )

    code, stdout, _ = _run_cmd(["systemctl", "--user", "is-active", SERVICE_NAME])
    active = stdout.strip() == "active"

    _, status_out, _ = _run_cmd(["systemctl", "--user", "status", SERVICE_NAME])
    return ServiceStatus(
        installed=True,
        active=active,
        manager="systemd",
        service_name=SERVICE_NAME,
        unit_path=str(unit_path),
        details=status_out.strip(),
    )


def _systemd_start() -> ServiceStatus:
    _run_cmd(["systemctl", "--user", "start", SERVICE_NAME])
    return _systemd_status()


def _systemd_stop() -> ServiceStatus:
    _run_cmd(["systemctl", "--user", "stop", SERVICE_NAME])
    return _systemd_status()


def _systemd_restart() -> ServiceStatus:
    _run_cmd(["systemctl", "--user", "restart", SERVICE_NAME])
    return _systemd_status()


# ------------------------------------------------------------------------------
# Launchd Implementation (macOS)
# ------------------------------------------------------------------------------


def _get_launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"com.sukumar1210.{SERVICE_NAME}.plist"


def _generate_launchd_plist(
    executable: str,
    server_url: str,
    token: str | None = None,
    harnesses: list[str] | None = None,
) -> str:
    args_xml = [
        f"        <string>{executable}</string>",
        "        <string>worker</string>",
        "        <string>run</string>",
        "        <string>--server</string>",
        f"        <string>{server_url}</string>",
    ]
    if token:
        args_xml.extend(["        <string>--token</string>", f"        <string>{token}</string>"])
    if harnesses:
        for h in harnesses:
            args_xml.extend(["        <string>--harness</string>", f"        <string>{h}</string>"])

    args_block = "\n".join(args_xml)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.sukumar1210.{SERVICE_NAME}</string>
    <key>ProgramArguments</key>
    <array>
{args_block}
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/tmp/{SERVICE_NAME}.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/{SERVICE_NAME}.err</string>
</dict>
</plist>
"""


def _launchd_install(
    executable: str,
    server_url: str,
    token: str | None = None,
    harnesses: list[str] | None = None,
    auto_start: bool = True,
) -> ServiceStatus:
    plist_path = _get_launchd_plist_path()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_content = _generate_launchd_plist(
        executable=executable, server_url=server_url, token=token, harnesses=harnesses
    )
    plist_path.write_text(plist_content, encoding="utf-8")

    if auto_start:
        _run_cmd(["launchctl", "unload", str(plist_path)])
        _run_cmd(["launchctl", "load", "-w", str(plist_path)])

    return _launchd_status()


def _launchd_uninstall() -> ServiceStatus:
    plist_path = _get_launchd_plist_path()
    if plist_path.exists():
        _run_cmd(["launchctl", "unload", str(plist_path)])
        plist_path.unlink()
    return _launchd_status()


def _launchd_status() -> ServiceStatus:
    plist_path = _get_launchd_plist_path()
    installed = plist_path.exists()
    if not installed:
        return ServiceStatus(
            installed=False,
            active=False,
            manager="launchd",
            service_name=SERVICE_NAME,
            unit_path=str(plist_path),
            details="LaunchAgent plist not installed.",
        )

    code, stdout, _ = _run_cmd(["launchctl", "list"])
    active = f"com.sukumar1210.{SERVICE_NAME}" in stdout
    return ServiceStatus(
        installed=True,
        active=active,
        manager="launchd",
        service_name=SERVICE_NAME,
        unit_path=str(plist_path),
        details=f"LaunchAgent active: {active}",
    )


def _launchd_start() -> ServiceStatus:
    plist_path = _get_launchd_plist_path()
    if plist_path.exists():
        _run_cmd(["launchctl", "load", "-w", str(plist_path)])
    return _launchd_status()


def _launchd_stop() -> ServiceStatus:
    plist_path = _get_launchd_plist_path()
    if plist_path.exists():
        _run_cmd(["launchctl", "unload", str(plist_path)])
    return _launchd_status()


def _launchd_restart() -> ServiceStatus:
    _launchd_stop()
    return _launchd_start()


# ------------------------------------------------------------------------------
# Unified Public API
# ------------------------------------------------------------------------------


def resolve_executable() -> str:
    """Find absolute path to harness-bridge executable."""
    found = shutil.which("harness-bridge")
    if found:
        return str(Path(found).resolve())
    return sys.executable + " -m harness_bridge.cli.main"


def install_worker_service(
    server_url: str = "http://localhost:8000",
    token: str | None = None,
    harnesses: list[str] | None = None,
    executable: str | None = None,
    auto_start: bool = True,
) -> ServiceStatus:
    """Install native worker as a managed background OS user service."""
    exe = executable or resolve_executable()
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_install(
            executable=exe,
            server_url=server_url,
            token=token,
            harnesses=harnesses,
            auto_start=auto_start,
        )
    elif mgr == "launchd":
        return _launchd_install(
            executable=exe,
            server_url=server_url,
            token=token,
            harnesses=harnesses,
            auto_start=auto_start,
        )
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported user service manager (systemd or launchd) found on this platform.",
    )


def uninstall_worker_service() -> ServiceStatus:
    """Uninstall native worker OS user service."""
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_uninstall()
    elif mgr == "launchd":
        return _launchd_uninstall()
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported service manager.",
    )


def start_worker_service() -> ServiceStatus:
    """Start the native worker OS service."""
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_start()
    elif mgr == "launchd":
        return _launchd_start()
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported service manager.",
    )


def stop_worker_service() -> ServiceStatus:
    """Stop the native worker OS service."""
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_stop()
    elif mgr == "launchd":
        return _launchd_stop()
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported service manager.",
    )


def restart_worker_service() -> ServiceStatus:
    """Restart the native worker OS service."""
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_restart()
    elif mgr == "launchd":
        return _launchd_restart()
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported service manager.",
    )


def get_worker_service_status() -> ServiceStatus:
    """Get status of the native worker OS service."""
    mgr = detect_service_manager()
    if mgr == "systemd":
        return _systemd_status()
    elif mgr == "launchd":
        return _launchd_status()
    return ServiceStatus(
        installed=False,
        active=False,
        manager="unsupported",
        service_name=SERVICE_NAME,
        details="No supported user service manager detected.",
    )
