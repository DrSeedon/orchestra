"""Regression tests for RunnerClient reconnect & automatic RemoteProcess re-attach.

Reproduces the P1 incident (`20261210T032345.206213Z-5fa7aed098324fc89bf2903ffa3f2519.md`):
when the shared `RunnerClient` UDS connection dropped and reconnected after a server
restart (`orchestra-runner connection dropped during proc/write; reconnecting once`),
`RunnerDaemon` detached all `turn/attach` subscriptions for the old controller generation,
and `RunnerClient` never re-attached active `RemoteProcess` streams — leaving Claude
(`cto-yama-v162`, `v76-opus-architect`) and other runner-hosted workers silently stuck in
`running/listening` indefinitely.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
from pathlib import Path
import sys

import pytest

from app.runner.daemon import RunnerDaemon
from app.runner_client import RemoteProcess, RunnerClient
from tests.test_acp_mux_v2_daemon_v1349 import short_path


def _interactive_echo_script() -> str:
    return (
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    if line == 'BOOT':\n"
        "        print(json.dumps({'event': 'ready'}), flush=True)\n"
        "        continue\n"
        "    if line == 'EXIT':\n"
        "        print(json.dumps({'event': 'bye'}), flush=True)\n"
        "        break\n"
        "    print(json.dumps({'event': 'echo', 'payload': line}), flush=True)\n"
    )


def _timed_emitter_script() -> str:
    return (
        "import json, sys, time\n"
        "for raw in sys.stdin:\n"
        "    cmd = raw.strip()\n"
        "    if cmd == 'BOOT':\n"
        "        print(json.dumps({'event': 'boot'}), flush=True)\n"
        "    elif cmd == 'DELAY_EMIT':\n"
        "        time.sleep(0.15)\n"
        "        print(json.dumps({'event': 'after_drop_1'}), flush=True)\n"
        "        time.sleep(0.05)\n"
        "        print(json.dumps({'event': 'after_drop_2'}), flush=True)\n"
        "    elif cmd == 'PING':\n"
        "        print(json.dumps({'event': 'pong'}), flush=True)\n"
        "    elif cmd == 'EXIT':\n"
        "        break\n"
    )


def _drop_server_connections(daemon: RunnerDaemon) -> int:
    """Forcibly sever all active server-side UDS connections (simulating transport drop)."""
    conns = list(daemon._connections)
    for conn in conns:
        conn.closed = True
        if conn.generation:
            daemon.procs.detach_controller(conn.generation)
        try:
            conn.writer.close()
        except Exception:
            pass
    return len(conns)


@pytest.fixture
def runner_socket_dir(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    with short_path(tmp_path) as directory:
        yield directory


async def _start_daemon(tmp_path: Path, socket_dir: Path) -> tuple[RunnerDaemon, Path]:
    sock = socket_dir / "runner.sock"
    state = tmp_path / "runner-state"
    daemon = RunnerDaemon(
        socket_path=sock, state_dir=state, cgroup_root=tmp_path / "no-cgroup", gc_interval_s=0.0,
    )
    await daemon.start()
    return daemon, sock


@pytest.mark.asyncio
async def test_rpc_reconnect_reattaches_both_writing_and_passive_remote_procs(tmp_path: Path, runner_socket_dir: Path):
    """Exact reproduction of cto-yama-v162 + v76-opus-architect at 16:44:47.

    Two Claude-style RemoteProcesses share one RunnerClient:
    - proc_passive (v76-opus-architect) makes NO RPCs during/after the disconnect.
    - proc_writer (cto-yama-v162) calls `proc/write` right after the disconnect,
      triggering RunnerClient's reconnect-once path.
    BOTH processes must automatically re-attach from their exact last fed seq,
    receive all buffered + live stdout frames with zero duplicates, and never hang.
    """
    daemon, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    client._reconnect_backoff_s = (0.02, 0.05, 0.1)
    proc_passive: RemoteProcess | None = None
    proc_writer: RemoteProcess | None = None
    try:
        await client.connect()
        gen_before = client.controller_generation
        assert gen_before is not None

        proc_passive = await RemoteProcess.spawn(
            client,
            proc_id="claude-passive-v76",
            cmd=[sys.executable, "-u", "-c", _timed_emitter_script()],
            cgroup_leaf="workers",
        )
        proc_writer = await RemoteProcess.spawn(
            client,
            proc_id="claude-writer-ctoyama",
            cmd=[sys.executable, "-u", "-c", _interactive_echo_script()],
            cgroup_leaf="workers",
        )

        # Frame 1 belongs to the bootstrap turn, which is active after spawn returns.
        await proc_passive.write(b"BOOT\n")
        await proc_writer.write(b"BOOT\n")
        boot_passive = json.loads((await asyncio.wait_for(proc_passive.stdout.readline(), timeout=5.0)).decode())
        boot_writer = json.loads((await asyncio.wait_for(proc_writer.stdout.readline(), timeout=5.0)).decode())
        assert boot_passive == {"event": "boot"}
        assert boot_writer == {"event": "ready"}

        # Trigger delayed output on proc_passive BEFORE the disconnect so its frames
        # are emitted into the runner spool while the controller is detached.
        await proc_passive.write(b"DELAY_EMIT\n")

        # Sever the shared UDS connection (detaches both turn subscriptions on daemon!).
        assert _drop_server_connections(daemon) >= 1
        await asyncio.sleep(0.05)

        # proc_writer sends a prompt (the exact `proc/write` reconnect path).
        await proc_writer.write(b"restart-notice\n")

        # 1. proc_writer MUST immediately receive its echoed reply (no silent hang!).
        writer_reply = json.loads(
            (await asyncio.wait_for(proc_writer.stdout.readline(), timeout=5.0)).decode()
        )
        assert writer_reply == {"event": "echo", "payload": "restart-notice"}

        # 2. proc_passive MUST ALSO receive BOTH frames buffered during the disconnect,
        #    plus live frames after reconnect, with zero duplicates.
        passive_1 = json.loads(
            (await asyncio.wait_for(proc_passive.stdout.readline(), timeout=5.0)).decode()
        )
        passive_2 = json.loads(
            (await asyncio.wait_for(proc_passive.stdout.readline(), timeout=5.0)).decode()
        )
        assert passive_1 == {"event": "after_drop_1"}
        assert passive_2 == {"event": "after_drop_2"}

        await proc_passive.write(b"PING\n")
        passive_pong = json.loads(
            (await asyncio.wait_for(proc_passive.stdout.readline(), timeout=5.0)).decode()
        )
        assert passive_pong == {"event": "pong"}

        # Controller generation advanced cleanly on reconnect.
        assert client.controller_generation is not None
        assert client.controller_generation > gen_before
    finally:
        if proc_passive is not None:
            await proc_passive.kill(grace_s=1.0)
        if proc_writer is not None:
            await proc_writer.kill(grace_s=1.0)
        await client.close()
        await daemon.stop(kill_children=True)


@pytest.mark.asyncio
async def test_passive_disconnect_without_rpc_auto_reconnects_and_reattaches(tmp_path: Path, runner_socket_dir: Path):
    """If the UDS drops during a quiet turn (no RPCs in flight), RunnerClient must
    automatically reconnect in the background and re-attach active RemoteProcesses."""
    daemon, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    client._reconnect_backoff_s = (0.02, 0.05, 0.1)
    remote: RemoteProcess | None = None
    try:
        await client.connect()
        remote = await RemoteProcess.spawn(
            client,
            proc_id="claude-quiet-turn",
            cmd=[sys.executable, "-u", "-c", _timed_emitter_script()],
            cgroup_leaf="workers",
        )
        await remote.write(b"BOOT\n")
        first = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        assert first == {"event": "boot"}

        # Ask child to emit after 150ms, then drop the socket with ZERO subsequent RPCs.
        await remote.write(b"DELAY_EMIT\n")
        assert _drop_server_connections(daemon) >= 1

        # No RPC is called — background reconnect must restore the subscription!
        ev1 = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        ev2 = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        assert ev1 == {"event": "after_drop_1"}
        assert ev2 == {"event": "after_drop_2"}
    finally:
        if remote is not None:
            await remote.kill(grace_s=1.0)
        await client.close()
        await daemon.stop(kill_children=True)


@pytest.mark.asyncio
async def test_runner_claude_transport_survives_shared_client_drop_and_handles_control_request(
    tmp_path: Path, runner_socket_dir: Path,
):
    """End-to-end RunnerClaudeTransport test: after a shared RunnerClient disconnect,
    Claude's `control_request` (can_use_tool) + `result` still flow cleanly."""
    from claude_agent_sdk import ClaudeAgentOptions
    from app.backend_claude import RunnerClaudeTransport

    fake_cli = tmp_path / "fake_claude_reconnect.py"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('type') == 'control_request' and msg['request']['subtype'] == 'initialize':\n"
        "        print(json.dumps({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': msg['request_id']}}), flush=True)\n"
        "    elif msg.get('type') == 'user':\n"
        "        print(json.dumps({'type': 'control_request', 'request_id': 'perm_1', 'request': {'subtype': 'can_use_tool', 'tool_name': 'Bash'}}), flush=True)\n"
        "    elif msg.get('type') == 'control_response' and msg.get('request_id') == 'perm_1' and msg.get('allow') is True:\n"
        "        print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'ok-after-reconnect'}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    daemon, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    client._reconnect_backoff_s = (0.02, 0.05, 0.1)
    transport = RunnerClaudeTransport(
        prompt="ignored",
        options=ClaudeAgentOptions(cli_path=str(fake_cli), cwd=str(tmp_path)),
        proc_key="cto-yama-repro",
        runner_client=client,
    )
    try:
        await transport.connect()
        async with aclosing(transport.read_messages()) as reader:
            # The SDK initializes after the runner has attached the bootstrap turn.
            await transport.write(json.dumps({
                "type": "control_request", "request_id": "req_init",
                "request": {"subtype": "initialize"},
            }) + "\n")
            init_msg = await asyncio.wait_for(anext(reader), timeout=5.0)
            assert init_msg == {
                "type": "control_response", "response": {"subtype": "success", "request_id": "req_init"},
            }

            # 2. Drop the runner UDS connection right after init (exact 16:44:47 window).
            assert _drop_server_connections(daemon) >= 1
            await asyncio.sleep(0.05)

            # 3. Write user prompt -> triggers RunnerClient reconnect + re-attach -> CLI emits control_request.
            await transport.write(json.dumps({"type": "user", "message": "resume after restart"}) + "\n")
            perm_req = await asyncio.wait_for(anext(reader), timeout=5.0)
            assert perm_req["type"] == "control_request"
            assert perm_req["request_id"] == "perm_1"
            assert perm_req["request"] == {"subtype": "can_use_tool", "tool_name": "Bash"}

            # 4. Send permission approval -> CLI emits result.
            await transport.write(json.dumps({"type": "control_response", "request_id": "perm_1", "allow": True}) + "\n")
            result_msg = await asyncio.wait_for(anext(reader), timeout=5.0)
            assert result_msg["type"] == "result"
            assert result_msg["result"] == "ok-after-reconnect"
            assert await asyncio.wait_for(transport.remote_proc.wait(), timeout=5.0) == 0
    finally:
        await transport.close()
        await client.close()
        await daemon.stop(kill_children=True)


@pytest.mark.asyncio
async def test_unrecoverable_runner_shutdown_terminates_remote_proc_streams_with_eof(tmp_path: Path, runner_socket_dir: Path):
    """If orchestra-runner genuinely dies and stays unreachable, RemoteProcess must
    emit EOF + returncode=-1 instead of hanging forever in running/listening."""
    daemon, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=2.0, connect_timeout_s=0.2)
    client._reconnect_backoff_s = (0.01, 0.02)
    remote: RemoteProcess | None = None
    try:
        await client.connect()
        remote = await RemoteProcess.spawn(
            client,
            proc_id="claude-orphan-guard",
            cmd=[sys.executable, "-u", "-c", _interactive_echo_script()],
            cgroup_leaf="workers",
        )
        await remote.write(b"BOOT\n")
        boot = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        assert boot == {"event": "ready"}

        # Stop the runner daemon completely so reconnect attempts cannot succeed.
        await daemon.stop(kill_children=True)

        # RemoteProcess stdout MUST reach EOF promptly and returncode MUST become -1.
        eof = await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)
        assert eof == b""
        rc = await asyncio.wait_for(remote.wait(), timeout=2.0)
        assert rc == -1
    finally:
        await client.close()
        if daemon._server is not None:
            await daemon.stop(kill_children=True)


@pytest.mark.asyncio
async def test_runner_restart_new_instance_id_terminates_stale_reloaded_turn_cleanly(tmp_path: Path, runner_socket_dir: Path):
    """If orchestra-runner restarts (new instance_id) and reloads an active spool whose
    live process is gone, re-attach must emit EOF + returncode=-1 instead of hanging."""
    daemon1, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    client._reconnect_backoff_s = (0.02, 0.05, 0.1, 0.2)
    daemon2: RunnerDaemon | None = None
    try:
        await client.connect()
        remote = await RemoteProcess.spawn(
            client,
            proc_id="claude-before-runner-restart",
            cmd=[sys.executable, "-u", "-c", _interactive_echo_script()],
            cgroup_leaf="workers",
        )
        await remote.write(b"BOOT\n")
        boot = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        assert boot == {"event": "ready"}

        # Stop daemon1 cleanly (sends SIGKILL=-9 and writes terminal frame to spool)
        # and bring up daemon2 on the SAME socket + state_dir (new instance_id).
        await daemon1.stop(kill_children=True)
        daemon2, _ = await _start_daemon(tmp_path, runner_socket_dir)

        # Background reconnect hits daemon2 (different instance_id) -> replays terminal frame
        # and terminates local stream with the real exit code (-9) without hanging.
        eof = await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)
        assert eof == b""
        rc = await asyncio.wait_for(remote.wait(), timeout=2.0)
        assert rc == -9
    finally:
        await client.close()
        if daemon1._server is not None:
            await daemon1.stop(kill_children=True)
        if daemon2 is not None:
            await daemon2.stop(kill_children=True)


@pytest.mark.asyncio
async def test_runner_crash_restart_without_terminal_frame_terminates_stale_active_turn(tmp_path: Path, runner_socket_dir: Path):
    """If orchestra-runner crashes without writing a terminal frame and restarts with a new
    instance_id (reloading the spool as state='active'), re-attach must emit EOF + returncode=-1."""
    daemon1, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    client._reconnect_backoff_s = (0.02, 0.05, 0.1, 0.2)
    daemon2: RunnerDaemon | None = None
    try:
        await client.connect()
        remote = await RemoteProcess.spawn(
            client,
            proc_id="claude-before-runner-crash",
            cmd=[sys.executable, "-u", "-c", _interactive_echo_script()],
            cgroup_leaf="workers",
        )
        await remote.write(b"BOOT\n")
        boot = json.loads((await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)).decode())
        assert boot == {"event": "ready"}

        # Stop daemon1 WITHOUT killing children so no terminal frame is written to spool.
        await daemon1.stop(kill_children=False)
        daemon2, _ = await _start_daemon(tmp_path, runner_socket_dir)

        # Reconnect detects instance_id change on a non-terminal reloaded spool -> EOF + rc=-1.
        eof = await asyncio.wait_for(remote.stdout.readline(), timeout=5.0)
        assert eof == b""
        rc = await asyncio.wait_for(remote.wait(), timeout=2.0)
        assert rc == -1
    finally:
        await client.close()
        if daemon1._server is not None:
            await daemon1.stop(kill_children=True)
        else:
            # The stopped daemon still owns the child that simulated the crash.
            await daemon1.procs.shutdown(kill_children=True)
        if daemon2 is not None:
            await daemon2.stop(kill_children=True)


@pytest.mark.asyncio
async def test_close_transport_expected_writer_does_not_clobber_newer_connection(tmp_path: Path, runner_socket_dir: Path):
    """A stale timed-out RPC on writer_1 must never tear down a freshly opened writer_2."""
    daemon, sock = await _start_daemon(tmp_path, runner_socket_dir)
    client = RunnerClient(socket_path=sock, timeout_s=5.0)
    try:
        await client.connect()
        writer_1 = client._writer
        assert writer_1 is not None

        # Force reconnect to writer_2.
        await client._open_and_hello(timeout_s=5.0)
        writer_2 = client._writer
        assert writer_2 is not None
        assert writer_2 is not writer_1

        # Stale close for writer_1 must be a complete no-op.
        await client._close_transport(expected_writer=writer_1, trigger_reconnect=False)
        assert client._writer is writer_2
        assert client.ready is True
    finally:
        await client.close()
        await daemon.stop(kill_children=True)
