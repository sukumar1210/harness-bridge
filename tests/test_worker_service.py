from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from harness_bridge.cli.main import app
from harness_bridge.worker.service import (
    SERVICE_NAME,
    ServiceStatus,
    _generate_launchd_plist,
    _generate_systemd_unit,
    detect_service_manager,
    get_worker_service_status,
    install_worker_service,
    restart_worker_service,
    start_worker_service,
    stop_worker_service,
    uninstall_worker_service,
)


def test_detect_service_manager():
    """Verify service manager detection on Linux and macOS."""
    with patch("platform.system", return_value="Linux"):
        with patch("shutil.which", return_value="/bin/systemctl"):
            assert detect_service_manager() == "systemd"

    with patch("platform.system", return_value="Darwin"):
        with patch("shutil.which", return_value="/bin/launchctl"):
            assert detect_service_manager() == "launchd"

    with patch("platform.system", return_value="Windows"):
        assert detect_service_manager() == "unsupported"


def test_generate_systemd_unit():
    """Verify systemd unit file content formatting."""
    content = _generate_systemd_unit(
        executable="/usr/local/bin/harness-bridge",
        server_url="http://bridge.local:8000",
        token="test-token-123",
        harnesses=["agy", "claude"],
    )
    assert "[Unit]" in content
    assert (
        "ExecStart=/usr/local/bin/harness-bridge worker run --server http://bridge.local:8000 --token test-token-123 --harness agy --harness claude"
        in content
    )
    assert "Restart=always" in content
    assert "WantedBy=default.target" in content


def test_generate_launchd_plist():
    """Verify launchd plist XML content formatting."""
    plist = _generate_launchd_plist(
        executable="/usr/local/bin/harness-bridge",
        server_url="http://bridge.local:8000",
        token="test-token-123",
        harnesses=["agy"],
    )
    assert '<plist version="1.0">' in plist
    assert f"<string>com.sukumar1210.{SERVICE_NAME}</string>" in plist
    assert "<string>--server</string>" in plist
    assert "<string>http://bridge.local:8000</string>" in plist
    assert "<string>--token</string>" in plist
    assert "<string>test-token-123</string>" in plist


def test_systemd_service_lifecycle(tmp_path: Path):
    """Verify systemd service install, start, status, and uninstall with mocked subprocess."""
    unit_file = tmp_path / f"{SERVICE_NAME}.service"

    with patch("harness_bridge.worker.service.detect_service_manager", return_value="systemd"):
        with patch("harness_bridge.worker.service._get_systemd_unit_path", return_value=unit_file):
            with patch("harness_bridge.worker.service._run_cmd", return_value=(0, "active\n", "")):
                # 1. Install
                status = install_worker_service(
                    server_url="http://localhost:8000",
                    executable="/bin/harness-bridge",
                    auto_start=True,
                )
                assert status.installed is True
                assert status.active is True
                assert unit_file.exists()

                # 2. Status
                curr_status = get_worker_service_status()
                assert curr_status.installed is True
                assert curr_status.active is True

                # 3. Start, Stop, Restart
                assert start_worker_service().installed is True
                assert stop_worker_service().installed is True
                assert restart_worker_service().installed is True

                # 4. Uninstall
                uninst = uninstall_worker_service()
                assert uninst.installed is False
                assert not unit_file.exists()


def test_cli_worker_service_commands():
    """Verify CLI worker service subcommands."""
    runner = CliRunner()

    # 1. worker service --help
    res_help = runner.invoke(app, ["worker", "service", "--help"])
    assert res_help.exit_code == 0
    assert "install" in res_help.stdout
    assert "uninstall" in res_help.stdout
    assert "start" in res_help.stdout
    assert "stop" in res_help.stdout
    assert "restart" in res_help.stdout
    assert "status" in res_help.stdout

    # 2. worker run --help
    res_run = runner.invoke(app, ["worker", "run", "--help"])
    assert res_run.exit_code == 0
    assert "--server" in res_run.stdout

    # 3. adapter --help
    res_adapter = runner.invoke(app, ["adapter", "--help"])
    assert res_adapter.exit_code == 0
    assert "--server" in res_adapter.stdout

    # 4. worker service status (mocked)
    mock_status = ServiceStatus(
        installed=True,
        active=True,
        manager="systemd",
        service_name=SERVICE_NAME,
        unit_path="/mock/path.service",
        details="Active: active (running)",
    )
    with patch("harness_bridge.worker.service.get_worker_service_status", return_value=mock_status):
        res_stat = runner.invoke(app, ["worker", "service", "status"])
        assert res_stat.exit_code == 0
        assert "Active (running)" in res_stat.stdout
