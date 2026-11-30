from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_bridge.core.types import SessionInfo, TaskResult, TaskSpec
from harness_bridge.drivers.antigravity import AntigravityDriver
from harness_bridge.relay.bus import RelayBus
from harness_bridge.relay.embedded import EmbeddedWorker
from harness_bridge.relay.store import RelayStore
from harness_bridge.server.mcp_server import (
    _session_manager,
    bridge_dispatch_task,
    bridge_get_session,
)
from harness_bridge.session.manager import SessionManager

FAKE_AGY_SCRIPT = """\
import json
import os
import sys
import uuid
from pathlib import Path

state_dir = Path(os.environ["FAKE_AGY_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
convs_file = state_dir / "conversations.json"
invocations_file = state_dir / "invocations.jsonl"

args = sys.argv[1:]
with invocations_file.open("a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")

prompt = ""
conv_id = None
i = 0
while i < len(args):
    if args[i] in ("-p", "--prompt") and i + 1 < len(args):
        prompt = args[i + 1]
        i += 2
    elif args[i] in ("--conversation", "-r", "--resume") and i + 1 < len(args):
        conv_id = args[i + 1]
        i += 2
    else:
        i += 1

convs = {}
if convs_file.exists():
    convs = json.loads(convs_file.read_text(encoding="utf-8"))

if conv_id is not None:
    if conv_id not in convs:
        sys.stdout.write(f'error: conversation "{conv_id}" not found\\n')
        sys.stdout.write(json.dumps({"status": "ERROR", "finished_reason": "error", "num_turns": 0}) + "\\n")
        sys.exit(1)
    convs[conv_id].append(prompt)
    convs_file.write_text(json.dumps(convs), encoding="utf-8")
    sys.stdout.write(json.dumps({
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"RESUMED:{conv_id}:{len(convs[conv_id])}:{prompt}",
        "num_turns": len(convs[conv_id]),
    }) + "\\n")
    sys.exit(0)

new_id = f"agy-native-{uuid.uuid4().hex[:8]}"
convs[new_id] = [prompt]
convs_file.write_text(json.dumps(convs), encoding="utf-8")
sys.stdout.write(json.dumps({
    "conversation_id": new_id,
    "status": "SUCCESS",
    "response": f"NEW:{prompt}",
    "num_turns": 1,
}) + "\\n")
sys.exit(0)
"""


def _install_fake_agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(f"#!{sys.executable}\n{FAKE_AGY_SCRIPT}", encoding="utf-8")
    fake_agy.chmod(0o755)

    state_dir = tmp_path / "agy_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FAKE_AGY_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return state_dir


def _read_invocations(state_dir: Path) -> list[list[str]]:
    inv_file = state_dir / "invocations.jsonl"
    if not inv_file.exists():
        return []
    return [json.loads(line) for line in inv_file.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.asyncio
async def test_unknown_conversation_errors_in_fake_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Sanity check that fake agy reproduces agy 1.5.20 error on unknown --conversation."""
    _install_fake_agy(tmp_path, monkeypatch)
    driver = AntigravityDriver()

    bad_task = TaskSpec(
        harness="agy",
        prompt="Reply OK",
        session_id="00000000-0000-4000-8000-000000000001",
        is_resume=True,
    )
    res = await driver.run_turn(bad_task, cwd=tmp_path, env=dict(os.environ))
    assert res.status == "failed"
    assert res.exit_code == 1
    assert 'error: conversation "00000000-0000-4000-8000-000000000001" not found' in res.output


@pytest.mark.asyncio
async def test_bridge_dispatch_new_agy_session_omits_conversation_and_resumes_stored_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """New session runs without --conversation, stores agy_conversation_id, and resumes with it."""
    state_dir = _install_fake_agy(tmp_path, monkeypatch)
    storage_dir = tmp_path / "sessions"

    orig_storage = _session_manager.storage_dir
    orig_sessions = dict(_session_manager.sessions)
    _session_manager.storage_dir = storage_dir
    _session_manager.sessions.clear()

    try:
        with patch(
            "harness_bridge.server.mcp_server._relay_bus.has_active_workers", return_value=False
        ):
            with patch(
                "harness_bridge.server.mcp_server._relay_bus.store.get_latest_task_for_session",
                return_value=None,
            ):
                res1 = await bridge_dispatch_task(
                    harness="agy",
                    prompt="Remember codeword COBALT",
                    repo_root=str(tmp_path),
                )
                assert res1["status"] == "completed", res1
                assert res1["exit_code"] == 0
                assert res1["output"] == "NEW:Remember codeword COBALT"
                native_id = res1["harness_session_id"]
                assert native_id and native_id.startswith("agy-native-")
                assert res1["driver_metadata"]["agy_conversation_id"] == native_id

                invocations = _read_invocations(state_dir)
                assert len(invocations) == 1
                assert "--conversation" not in invocations[0]

                # Follow-up turn using bridge session_id
                res2 = await bridge_dispatch_task(
                    harness="agy",
                    prompt="Repeat codeword",
                    session_id=res1["session_id"],
                    repo_root=str(tmp_path),
                )
                assert res2["status"] == "completed", res2
                assert res2["output"] == f"RESUMED:{native_id}:2:Repeat codeword"

                invocations = _read_invocations(state_dir)
                assert len(invocations) == 2
                assert "--conversation" in invocations[1]
                conv_idx = invocations[1].index("--conversation")
                assert invocations[1][conv_idx + 1] == native_id
    finally:
        _session_manager.storage_dir = orig_storage
        _session_manager.sessions = orig_sessions


@pytest.mark.asyncio
async def test_bridge_dispatch_detach_new_agy_session_omits_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Detached new agy session must not pass --conversation on Turn 1 or double-count turns."""
    state_dir = _install_fake_agy(tmp_path, monkeypatch)
    storage_dir = tmp_path / "sessions"

    orig_storage = _session_manager.storage_dir
    orig_sessions = dict(_session_manager.sessions)
    _session_manager.storage_dir = storage_dir
    _session_manager.sessions.clear()

    try:
        with patch(
            "harness_bridge.server.mcp_server._relay_bus.has_active_workers", return_value=False
        ):
            with patch(
                "harness_bridge.server.mcp_server._relay_bus.store.get_latest_task_for_session",
                return_value=None,
            ):
                disp = await bridge_dispatch_task(
                    harness="agy",
                    prompt="Async prompt",
                    repo_root=str(tmp_path),
                    detach=True,
                )
                assert disp["status"] == "running"
                sid = disp["session_id"]

                details: dict = {}
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    details = await bridge_get_session(sid)
                    if details.get("status") != "running":
                        break

                assert details["status"] == "completed", details
                assert details["output"] == "NEW:Async prompt"
                assert details["turn_count"] == 1
                native_id = details["harness_session_id"]
                assert native_id and native_id.startswith("agy-native-")

                invocations = _read_invocations(state_dir)
                assert len(invocations) == 1
                assert "--conversation" not in invocations[0]
    finally:
        _session_manager.storage_dir = orig_storage
        _session_manager.sessions = orig_sessions


@pytest.mark.asyncio
async def test_relay_bus_embedded_worker_new_agy_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify relay bus + EmbeddedWorker run new sessions without --conversation and resume with stored ID."""
    state_dir = _install_fake_agy(tmp_path, monkeypatch)
    store = RelayStore(db_path=tmp_path / "relay.db")
    bus = RelayBus(store=store)
    mgr = SessionManager(storage_dir=tmp_path / "sessions")

    await bus.start()
    worker = EmbeddedWorker(
        relay_bus=bus,
        session_manager=mgr,
        worker_id="embedded-agy-test",
        harnesses=["agy"],
    )
    await worker.start()
    await asyncio.sleep(0.05)

    try:
        # Turn 1: New session (is_resume=False even though session_id is pre-assigned)
        spec1 = TaskSpec(
            harness="agy",
            prompt="Relay new session",
            session_id="relay-bridge-uuid-1",
            is_resume=False,
            repo_root=str(tmp_path),
            timeout_seconds=10,
        )
        t1 = await bus.submit_task(spec1)
        r1 = await bus.wait_for_task_completion(t1.task_id, timeout=10.0)
        assert r1.status == "completed", r1
        assert r1.output == "NEW:Relay new session"
        native_id = r1.harness_session_id
        assert native_id and native_id.startswith("agy-native-")

        # Turn 2: Follow-up on same bridge session
        spec2 = TaskSpec(
            harness="agy",
            prompt="Relay follow-up",
            session_id="relay-bridge-uuid-1",
            is_resume=True,
            repo_root=str(tmp_path),
            timeout_seconds=10,
        )
        t2 = await bus.submit_task(spec2)
        r2 = await bus.wait_for_task_completion(t2.task_id, timeout=10.0)
        assert r2.status == "completed", r2
        assert r2.output == f"RESUMED:{native_id}:2:Relay follow-up"

        invocations = _read_invocations(state_dir)
        assert len(invocations) == 2
        assert "--conversation" not in invocations[0]
        assert "--conversation" in invocations[1]
        assert invocations[1][invocations[1].index("--conversation") + 1] == native_id
    finally:
        await worker.stop()
        await bus.stop()


@pytest.mark.asyncio
async def test_retry_after_failed_first_turn_does_not_pass_unknown_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If Turn 1 failed before producing a conversation_id, retrying the bridge session does not pass --conversation."""
    state_dir = _install_fake_agy(tmp_path, monkeypatch)
    mgr = SessionManager(storage_dir=tmp_path / "sessions")

    # Seed a failed Turn 1 session with no harness_session_id (as if Turn 1 timed out/crashed before agy created a conv)
    mgr.sessions["failed-turn1-sess"] = SessionInfo(
        session_id="failed-turn1-sess",
        harness="agy",
        workspace_mode="inherit",
        turn_count=1,
        harness_session_id=None,
        status="failed",
        last_turn_result=TaskResult(
            session_id="failed-turn1-sess",
            harness="agy",
            status="failed",
            output="Timed out",
            exit_code=1,
        ),
    )

    spec = TaskSpec(
        harness="agy",
        prompt="Retry prompt",
        session_id="failed-turn1-sess",
        is_resume=True,
        repo_root=str(tmp_path),
    )
    res = await mgr.execute_task(spec)
    assert res.status == "completed", res
    assert res.output == "NEW:Retry prompt"

    invocations = _read_invocations(state_dir)
    assert len(invocations) == 1
    assert "--conversation" not in invocations[0]
