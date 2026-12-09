"""PR-3C2 contract & integration tests: Claude CLI isolation on orchestra-runner + shared RunnerClient unification.

Runs 100% offline against a real `RunnerDaemon` in `tmp_path` and a fake Claude CLI
stdio NDJSON script (zero real Anthropic API calls). Covers:
1. `ORCHESTRA_RUNNER_RUNTIMES=claude` spawns Claude CLI inside `RunnerDaemon` in the
   expected `cgroup_leaf` (`agents/workers` vs `orchestrators`), exchanges stdio JSON
   frames + stderr cleanly, and kills the remote proc cleanly on `disconnect()` (0 orphans).
2. `ClaudeBackend.survives_restart(target="web") -> False` (`backend_survives == False`),
   keeping active Claude turns inside `DrainController`'s `SOFT_DRAIN` busy-set (no raw
   reattach) and cleanly cutting + terminating on shutdown while preserving session state.
3. `ORCHESTRA_RUNNER_RUNTIMES=""` and `"codex,grok"` preserve the legacy local Claude SDK
   transport 100% untouched (1-env-var instant rollback).
4. Shared-controller coexistence: `ORCHESTRA_RUNNER_BG_RUN=1` +
   `ORCHESTRA_RUNNER_RUNTIMES=codex,claude` against ONE live `RunnerDaemon` runs a
   `BgJobManager` `run` job simultaneously with active Claude + Codex `RemoteProcess`
   turn streams with **0 controller preemptions** (`controller_generation == 1`) and
   verifies `BgJobManager.shutdown()` does NOT break active shared `turn/frame` streams.
5. Private `BgJobManager(runner_client=...)` / `BgJobManager(socket_path=...)` support
   and zero leaked remote procs when `connect()` fails during initialization.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
import textwrap
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import bg_jobs, db as app_db
from app.backend_claude import (
    ClaudeBackend,
    RunnerClaudeTransport,
    _RunnerClaudeSDKClient,
)
from app.bg_jobs import BgJobManager
from app.events import MessageProvenance
from app.restart_drain import DrainController, DrainState, backend_survives
from app.runner.daemon import RunnerDaemon
from app.runner_client import (
    RemoteProcess,
    RunnerClient,
    close_shared_runner_client,
    get_shared_runner_client,
    runner_runtime_enabled,
)
from app.session_state import AgentStatus


_FAKE_CLAUDE_CLI = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json
    import os
    from pathlib import Path
    import sys
    import time

    if "-v" in sys.argv or "--version" in sys.argv:
        sys.stdout.write("2.1.197 (Claude Code)\\n")
        sys.stdout.flush()
        sys.exit(0)

    gate_dir_raw = os.environ.get("FAKE_CLAUDE_GATE_DIR", "")
    gate_dir = Path(gate_dir_raw) if gate_dir_raw else None
    mode = os.environ.get("FAKE_CLAUDE_MODE", "normal")
    session_id = os.environ.get("FAKE_CLAUDE_SESSION_ID", "claude-runner-sess-1")

    def emit(obj):
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
        sys.stdout.flush()

    def mark(name, text="ok"):
        if gate_dir is not None:
            (gate_dir / name).write_text(text, encoding="utf-8")

    def wait_gate(name, timeout=15.0):
        if gate_dir is None:
            return True
        deadline = time.monotonic() + timeout
        p = gate_dir / name
        while time.monotonic() < deadline:
            if p.exists():
                return True
            time.sleep(0.02)
        return False

    if mode == "fail_init":
        mark("spawned_pid", str(os.getpid()))
        # Stay alive without answering initialize so connect() times out / fails.
        time.sleep(60)
        sys.exit(0)

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        mtype = msg.get("type")
        if mtype == "control_request":
            req_id = msg.get("request_id", "")
            req = msg.get("request") or {}
            subtype = req.get("subtype", "")
            if subtype == "initialize":
                sys.stderr.write(f"fake-claude-stderr pid={os.getpid()}\\n")
                sys.stderr.flush()
                emit({
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": req_id,
                        "response": {
                            "commands": [],
                            "agents": [],
                            "models": [],
                            "output_style": "default",
                            "available_output_styles": ["default"],
                        },
                    },
                })
                mark("initialized_pid", str(os.getpid()))
            elif subtype == "interrupt":
                emit({
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": req_id,
                        "response": {},
                    },
                })
            else:
                emit({
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": req_id,
                        "response": {},
                    },
                })
        elif mtype == "user":
            content = ((msg.get("message") or {}).get("content")) or ""
            emit({
                "type": "system",
                "subtype": "init",
                "session_id": session_id,
            })
            emit({
                "type": "assistant",
                "message": {
                    "id": "msg_runner_1",
                    "model": "claude-sonnet-5-5",
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"echo:{content}"}],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 8,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
                "parent_tool_use_id": None,
                "session_id": session_id,
            })
            if mode == "hold":
                mark("claude_mid_turn", str(os.getpid()))
                wait_gate("release_claude")
            emit({
                "type": "result",
                "subtype": "success",
                "duration_ms": 15,
                "duration_api_ms": 10,
                "is_error": False,
                "num_turns": 1,
                "session_id": session_id,
                "total_cost_usd": 0.001,
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 8,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            })
    """
)


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def _wait_for_file(path: Path, timeout_s: float = 5.0) -> str:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if path.exists():
            return path.read_text(encoding="utf-8")
        await asyncio.sleep(0.02)
    pytest.fail(f"timed out waiting for marker file {path}")


@pytest.fixture
def fake_claude_cli(tmp_path: Path) -> Path:
    return _write_executable(tmp_path / "fake-claude", _FAKE_CLAUDE_CLI)


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "runner_claude_pr3c2.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    app_db.init_db()
    return db_path


@pytest.fixture
def bg_target_env(isolated_db: Path):
    session = MagicMock()
    session.id = "s-pr3c2-bg-1"
    session.name = "worker-pr3c2"
    session.scope = "/scope/pr3c2"
    session.task_id = ""
    session.branch = ""
    session.needs_switch = False
    session.parent_name = ""
    session.last_task_sender = ""
    session.status = AgentStatus.IDLE
    session.send = AsyncMock()

    app_db.save_session({
        "id": session.id,
        "name": session.name,
        "scope": session.scope,
        "cwd": session.scope,
        "model": "claude-sonnet-5-5",
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0,
        "worktree_path": "",
        "branch": "",
        "is_orchestrator": False,
        "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    })

    deliveries: list[dict] = []
    sm = MagicMock()
    sm.ensure_loaded_by_id = AsyncMock(return_value=session)

    async def deliver(session_id, message, *, provenance, origin_key=None, message_kind=None, **kwargs):
        assert isinstance(provenance, MessageProvenance)
        text = message.text if hasattr(message, "text") else str(message)
        deliveries.append({
            "session_id": session_id,
            "text": text,
            "origin_key": origin_key,
            "message_kind": message_kind,
        })
        await session.send(message)

    sm.send = AsyncMock(side_effect=deliver)
    return session, sm, deliveries


# ---------------------------------------------------------------------------
# Test 1: Runner-hosted Claude CLI isolation, stdio JSON frames, clean kill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_orchestrator", "expected_leaf"),
    [(False, "agents/workers"), (True, "orchestrators")],
)
async def test_claude_runner_spawns_exchanges_frames_and_kills_cleanly_on_disconnect(
    tmp_path: Path,
    fake_claude_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_orchestrator: bool,
    expected_leaf: str,
) -> None:
    sock = tmp_path / "runner.sock"
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "claude")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(fake_claude_cli))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "normal")
    monkeypatch.setenv("FAKE_CLAUDE_SESSION_ID", "claude-iso-sess-42")
    monkeypatch.setattr("app.backend_claude.shutil.which", lambda name: None)

    backend = ClaudeBackend(
        model="claude-sonnet-5-5",
        cwd=str(tmp_path),
        system_prompt="You are a test worker.",
        is_orchestrator=is_orchestrator,
    )
    try:
        await backend.connect()
        assert isinstance(backend._client, _RunnerClaudeSDKClient)
        transport = backend._client._transport
        assert isinstance(transport, RunnerClaudeTransport)
        assert transport.is_ready() is True
        assert transport.cgroup_leaf == expected_leaf
        proc_id = backend.runner_proc_id
        assert proc_id is not None

        # Verify proc/list on RunnerDaemon shows our Claude CLI in the expected cgroup_leaf.
        client = get_shared_runner_client()
        listed = await client.proc_list()
        entry = next((p for p in listed["procs"] if p["proc_id"] == proc_id), None)
        assert entry is not None
        assert entry["state"] == "running"
        assert entry["cgroup_leaf"] == expected_leaf
        remote_pid = int(entry["pid"])
        assert remote_pid > 1 and _pid_alive(remote_pid)

        # Exchange a full turn over stdio JSON frames.
        await backend.send("ping runner claude")
        events = []
        async for ev in backend.events():
            events.append(ev)
            if ev.type == "turn_end":
                break

        assert any(ev.type == "text" and "echo:ping runner claude" in ev.content for ev in events)
        turn_end = next(ev for ev in events if ev.type == "turn_end")
        assert turn_end.metadata["ok"] is True
        assert turn_end.metadata["session_id"] == "claude-iso-sess-42"
        assert backend.session_id == "claude-iso-sess-42"

        # Stderr from remote Claude CLI is captured into backend._stderr_tail.
        for _ in range(40):
            if f"pid={remote_pid}" in backend._stderr_tail:
                break
            await asyncio.sleep(0.02)
        assert f"pid={remote_pid}" in backend._stderr_tail

        # Disconnect MUST kill the remote Claude CLI cleanly (0 orphan procs).
        await backend.disconnect()
        assert backend.runner_proc_id is None

        listed_after = await client.proc_list()
        entry_after = next((p for p in listed_after["procs"] if p["proc_id"] == proc_id), None)
        assert entry_after is not None
        assert entry_after["state"] == "exited"
        for _ in range(50):
            if not _pid_alive(remote_pid):
                break
            await asyncio.sleep(0.02)
        assert not _pid_alive(remote_pid), "disconnect() left an orphaned Claude CLI process"
    finally:
        await backend.disconnect()
        await close_shared_runner_client()
        await daemon.stop()


# ---------------------------------------------------------------------------
# Test 2: survives_restart(target="web") == False -> stays in SOFT_DRAIN busy-set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_runner_survives_restart_false_and_blocks_soft_drain(
    tmp_path: Path,
    fake_claude_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = tmp_path / "runner.sock"
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    gate_dir = tmp_path / "gates"
    gate_dir.mkdir()
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "claude")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(fake_claude_cli))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "hold")
    monkeypatch.setenv("FAKE_CLAUDE_GATE_DIR", str(gate_dir))
    monkeypatch.setattr("app.backend_claude.shutil.which", lambda name: None)

    backend = ClaudeBackend(model="claude-sonnet-5-5", cwd=str(tmp_path), is_orchestrator=False)
    try:
        assert backend.survives_restart(target="web") is False
        assert backend.survives_restart(target="all") is False

        await backend.connect()
        assert backend.survives_restart(target="web") is False

        # Start an active Claude turn held mid-flight.
        await backend.send("long turn during drain")
        collected = []

        async def _consume_turn():
            async for ev in backend.events():
                collected.append(ev)
                if ev.type == "turn_end":
                    break

        consumer = asyncio.create_task(_consume_turn())
        pid_text = await _wait_for_file(gate_dir / "claude_mid_turn")
        remote_pid = int(pid_text.strip())
        assert _pid_alive(remote_pid)

        # Wire a mock AgentSession into DrainController and verify Claude stays in busy-set!
        session = MagicMock()
        session.id = "sess-claude-drain"
        session.name = "claude-worker"
        session.status = AgentStatus.RUNNING
        session.backend_type = "claude"
        session.is_orchestrator = False
        session.is_busy = True
        session._compacting = False
        session._lifecycle_lock = None
        session._turn_start = 0.0
        session._backend = backend

        assert backend_survives(session, target="web") is False

        manager = MagicMock()
        manager.sessions = {session.id: session}
        drain = DrainController(manager)
        blocking = drain.blocking_busy_entries()
        assert len(blocking) == 1
        assert blocking[0]["session_id"] == session.id
        assert blocking[0]["session"] == "claude-worker"
        assert blocking[0]["survives_target"] is False
        assert drain.surviving_entries() == []
        assert drain.busy_names() == ["claude-worker"]

        # detach_surviving_sessions MUST NOT detach Claude (zero raw-frame reattach).
        detached_names = await drain.detach_surviving_sessions()
        assert detached_names == []
        assert drain.state is DrainState.OPEN

        # Release the held turn and finish cleanly.
        (gate_dir / "release_claude").write_text("go", encoding="utf-8")
        await asyncio.wait_for(consumer, timeout=5.0)
        assert any(ev.type == "turn_end" and ev.metadata["ok"] for ev in collected)

        # Clean disconnect kills the remote process with 0 orphans.
        await backend.disconnect()
        assert not _pid_alive(remote_pid)
    finally:
        (gate_dir / "release_claude").write_text("go", encoding="utf-8")
        await backend.disconnect()
        await close_shared_runner_client()
        await daemon.stop()


# ---------------------------------------------------------------------------
# Test 3: 1-env-var rollback when ORCHESTRA_RUNNER_RUNTIMES is "" or excludes claude
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("runtimes_env", ["", "codex,grok"])
async def test_claude_runner_disabled_uses_legacy_local_transport_unchanged(
    tmp_path: Path,
    fake_claude_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtimes_env: str,
) -> None:
    if runtimes_env:
        monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", runtimes_env)
    else:
        monkeypatch.delenv("ORCHESTRA_RUNNER_RUNTIMES", raising=False)
    # Point runner socket at a nonexistent path: legacy path must NEVER touch it!
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(tmp_path / "must-not-touch.sock"))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(fake_claude_cli))
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "normal")
    monkeypatch.setenv("FAKE_CLAUDE_SESSION_ID", "claude-legacy-sess-7")
    monkeypatch.setattr("app.backend_claude.shutil.which", lambda name: None)

    assert runner_runtime_enabled("claude") is False

    # Worker legacy path still wraps via agent_cli_exec.py and returns plain ClaudeSDKClient.
    worker_backend = ClaudeBackend(model="claude-sonnet-5-5", cwd=str(tmp_path), is_orchestrator=False)
    worker_client = worker_backend._make_client()
    assert not isinstance(worker_client, _RunnerClaudeSDKClient)
    assert str(worker_client.options.cli_path).endswith("agent_cli_exec.py")
    assert worker_client.options.env["ORCHESTRA_AGENT_CLI"] == str(fake_claude_cli)
    worker_backend._remove_append_prompt()

    # Orchestrator legacy path connects directly to the local fake Claude CLI with 0 runner calls.
    orch_backend = ClaudeBackend(model="claude-sonnet-5-5", cwd=str(tmp_path), is_orchestrator=True)
    try:
        assert orch_backend.survives_restart(target="web") is False
        await orch_backend.connect()
        assert not isinstance(orch_backend._client, _RunnerClaudeSDKClient)
        assert not isinstance(orch_backend._client._transport, RunnerClaudeTransport)
        assert orch_backend.runner_proc_id is None

        await orch_backend.send("hello legacy")
        events = []
        async for ev in orch_backend.events():
            events.append(ev)
            if ev.type == "turn_end":
                break
        assert any(ev.type == "text" and "echo:hello legacy" in ev.content for ev in events)
        assert orch_backend.session_id == "claude-legacy-sess-7"
    finally:
        await orch_backend.disconnect()


# ---------------------------------------------------------------------------
# Test 4: Shared-controller coexistence (bg_run + Codex + Claude on ONE RunnerDaemon)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_controller_coexistence_bg_run_codex_claude_zero_preemptions(
    bg_target_env,
    tmp_path: Path,
    fake_claude_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = bg_target_env
    sock = tmp_path / "shared-runner.sock"
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    gate_dir = tmp_path / "coexist-gates"
    gate_dir.mkdir()
    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex,claude")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(fake_claude_cli))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "hold")
    monkeypatch.setenv("FAKE_CLAUDE_GATE_DIR", str(gate_dir))
    monkeypatch.setattr("app.backend_claude.shutil.which", lambda name: None)

    # Also build a fake Codex-like streaming child process that emits frames while bg_run executes.
    codex_script = _write_executable(
        tmp_path / "fake-codex-stream.py",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import os, sys, time
            from pathlib import Path
            gate = Path(sys.argv[1])
            # Wait for stdin frame (matching Codex JSON-RPC turn/start) before streaming.
            line = sys.stdin.readline()
            if not line:
                sys.exit(0)
            print('{"event":"codex-before-bg"}', flush=True)
            (gate / "codex_ready").write_text(str(os.getpid()), encoding="utf-8")
            deadline = time.monotonic() + 15
            while not (gate / "release_codex").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            print('{"event":"codex-after-bg"}', flush=True)
            """
        ),
    )

    claude_backend = ClaudeBackend(model="claude-sonnet-5-5", cwd=str(tmp_path), is_orchestrator=False)
    bg_mgr = BgJobManager()
    bg_mgr.set_session_manager(sm)
    codex_remote: RemoteProcess | None = None
    try:
        # 1. Start active Claude turn inside RunnerDaemon.
        await claude_backend.connect()
        await claude_backend.send("coexist turn")
        claude_events = []

        async def _read_claude():
            async for ev in claude_backend.events():
                claude_events.append(ev)
                if ev.type == "turn_end":
                    break

        claude_task = asyncio.create_task(_read_claude())
        await _wait_for_file(gate_dir / "claude_mid_turn")

        # 2. Start active Codex RemoteProcess streaming turn on the SAME shared RunnerClient.
        shared_client = get_shared_runner_client()
        codex_remote = await RemoteProcess.spawn(
            shared_client,
            proc_id="codex-coexist-1",
            cmd=[sys.executable, "-u", str(codex_script), str(gate_dir)],
            cwd=str(tmp_path),
            cgroup_leaf="agents/workers",
        )
        await codex_remote.write('{"method":"turn/start"}\n')
        await _wait_for_file(gate_dir / "codex_ready")
        first_codex_line = await asyncio.wait_for(codex_remote.stdout.readline(), timeout=5.0)
        assert json.loads(first_codex_line)["event"] == "codex-before-bg"
        assert daemon.controller_generation == 1

        # 3. Simultaneously run a BgJobManager bg_create(type="run") job!
        created = await bg_mgr.create(
            "run",
            {"command": f"{sys.executable} -u -c 'import time; time.sleep(0.1); print(\"bg-coexist-ok\")'"},
            "coexistence bg run",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=30,
        )
        job_id = created["id"]
        task = bg_mgr._tasks.get(job_id)
        assert task is not None
        await asyncio.wait_for(task, timeout=10.0)

        # BgJobManager MUST have reused the exact same shared RunnerClient -> ZERO preemptions!
        assert bg_mgr._get_runner_client() is shared_client
        assert daemon.controller_generation == 1, (
            f"expected 0 controller preemptions (generation=1), got {daemon.controller_generation}"
        )
        assert len(deliveries) == 1
        assert "bg-coexist-ok" in deliveries[0]["text"]
        assert "Exit code: 0" in deliveries[0]["text"]

        # 4. Shutting down BgJobManager MUST detach from the shared client WITHOUT closing
        #    it or disrupting active Claude/Codex turn/frame streams!
        await bg_mgr.shutdown()
        assert bg_mgr._runner_client is None
        assert shared_client.ready is True
        assert daemon.controller_generation == 1

        # 5. Release both Codex and Claude turns and confirm both finish cleanly over the intact stream!
        (gate_dir / "release_codex").write_text("go", encoding="utf-8")
        second_codex_line = await asyncio.wait_for(codex_remote.stdout.readline(), timeout=5.0)
        assert json.loads(second_codex_line)["event"] == "codex-after-bg"

        (gate_dir / "release_claude").write_text("go", encoding="utf-8")
        await asyncio.wait_for(claude_task, timeout=5.0)
        assert any(ev.type == "text" and "echo:coexist turn" in ev.content for ev in claude_events)
        assert any(ev.type == "turn_end" and ev.metadata["ok"] for ev in claude_events)
        assert daemon.controller_generation == 1
    finally:
        (gate_dir / "release_codex").write_text("go", encoding="utf-8")
        (gate_dir / "release_claude").write_text("go", encoding="utf-8")
        if codex_remote is not None:
            await codex_remote.kill()
        await claude_backend.disconnect()
        await bg_mgr.shutdown()
        await close_shared_runner_client()
        await daemon.stop()


# ---------------------------------------------------------------------------
# Test 5: Private BgJobManager client lifecycle & failed-connect cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bg_manager_private_client_and_socket_override_still_close_on_shutdown(
    tmp_path: Path,
) -> None:
    sock = tmp_path / "private-runner.sock"
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()
    try:
        # Custom socket_path creates a private client owned by BgJobManager and closed on shutdown.
        mgr_sock = BgJobManager(socket_path=sock)
        priv_client = mgr_sock._get_runner_client()
        assert priv_client is not get_shared_runner_client(sock)
        await priv_client.connect()
        assert priv_client.connected is True
        await mgr_sock.shutdown()
        assert mgr_sock._runner_client is None
        assert priv_client.connected is False

        # Injected runner_client is also respected and closed cleanly on shutdown.
        injected = RunnerClient(socket_path=sock)
        mgr_inj = BgJobManager(runner_client=injected)
        assert mgr_inj._get_runner_client() is injected
        await injected.connect()
        assert injected.connected is True
        await mgr_inj.shutdown()
        assert mgr_inj._runner_client is None
        assert injected.connected is False
    finally:
        await close_shared_runner_client()
        await daemon.stop()


@pytest.mark.asyncio
async def test_claude_runner_connect_timeout_cleans_up_remote_proc(
    tmp_path: Path,
    fake_claude_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = tmp_path / "timeout-runner.sock"
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    gate_dir = tmp_path / "fail-gates"
    gate_dir.mkdir()
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "claude")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(fake_claude_cli))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "fail_init")
    monkeypatch.setenv("FAKE_CLAUDE_GATE_DIR", str(gate_dir))
    monkeypatch.setattr("app.backend_claude.shutil.which", lambda name: None)
    monkeypatch.setattr("app.backend_claude._CLAUDE_STARTUP_TIMEOUT", 0.4)
    monkeypatch.setattr("app.backend_claude._CLAUDE_CONTENDED_STARTUP_TIMEOUT", 0.4)

    backend = ClaudeBackend(model="claude-sonnet-5-5", cwd=str(tmp_path), is_orchestrator=False)
    try:
        with pytest.raises((asyncio.TimeoutError, Exception)):
            await backend.connect()

        pid_text = await _wait_for_file(gate_dir / "spawned_pid", timeout_s=2.0)
        spawned_pid = int(pid_text.strip())
        for _ in range(50):
            if not _pid_alive(spawned_pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(spawned_pid), "failed connect() leaked remote Claude CLI process"

        listed = await get_shared_runner_client().proc_list()
        assert all(p["state"] == "exited" for p in listed["procs"])
    finally:
        await backend.disconnect()
        await close_shared_runner_client()
        await daemon.stop()
