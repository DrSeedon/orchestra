"""Offline v2 client and process-isolation regressions over a live Unix socket."""

import ast
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import acp_mux, antigravity_acp, native_requests
from app.acp_mux_client import AcpMuxClient, MuxTurnEnd
from tests.test_acp_mux_v2_daemon_v1349 import (
    MODEL, OTHER_MODEL, UPDATES, connect, listener, short_path, vendor,
)

BLOCKS = [{"type": "text", "text": "hello"}]


@asynccontextmanager
async def mux_client(home):
    client = AcpMuxClient(home)
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def collect(client, sid, step, **kwargs):
    async with asyncio.timeout(5):
        return [event async for event in client.prompt_turn(
            session_id=sid, logical_turn_id="logical", step_id=step, blocks=BLOCKS,
            model=OTHER_MODEL, **kwargs,
        )]


@pytest.mark.asyncio
async def test_real_v2_turn_callbacks_grant_and_steer(vendor, monkeypatch):
    fake, home = vendor
    option = {"optionId": "once", "kind": "allow_once", "name": "Allow once"}
    monkeypatch.setattr(native_requests, "validate_payload",
                        lambda payload: {"kind": "permission", "options": payload["options"]})
    async with listener(home, "orchestra") as mux, mux_client(home) as client, mux_client(home) as checker:
        assert client.instance_id == checker.instance_id == acp_mux._INSTANCE_ID
        assert not (await client.profile_status())["ready"]
        assert (await client.quota_snapshot())["cooldown"] is None
        lease = await client.prepare_session(app_session_id="orch", cwd=home, model=MODEL)
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        assert (await client.set_model(sid, OTHER_MODEL))["selectedModel"] == OTHER_MODEL
        assert not await checker.check_mcp_grant("orch", token)

        submitted = asyncio.Event()
        ready = []

        async def before_write():
            assert sid not in fake.pending
            ready.append(True)

        async def permission(params):
            assert params["epoch"] == lease["epoch"]
            assert params["options"] == [option]
            # RPCs can complete while the reader is servicing a callback.
            assert await client.check_mcp_grant("orch", token)
            return "once"

        task = asyncio.create_task(collect(
            client, sid, "first", before_write=before_write, on_submitted=submitted.set,
            on_permission=permission,
        ))
        await asyncio.wait_for(submitted.wait(), 3)
        assert ready == [True]
        assert await checker.check_mcp_grant("orch", token)
        assert not await checker.check_mcp_grant("orch", "wrong")
        owner = acp_mux.cached_profile(home)
        await asyncio.wait_for(owner._permission(19, {"sessionId": sid, "options": [option]}), 3)
        assert (await fake.replies.get())["result"]["outcome"]["optionId"] == "once"
        assert await client.cancel_turn(sid, "wrong-step") == {"submitted": False}
        assert await client.cancel_turn(sid, "first") == {"submitted": True}
        assert await asyncio.wait_for(fake.cancelled.get(), 3) == ("session/cancel", sid)
        fake.finish(sid, "cancelled")
        events = await task
        assert events[:-1] == UPDATES
        assert isinstance(events[-1], MuxTurnEnd)
        assert events[-1].result["stopReason"] == "cancelled"
        assert not await checker.check_mcp_grant("orch", token)

        submitted.clear()
        task = asyncio.create_task(collect(client, sid, "steer", steered=True, on_submitted=submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)
        fake.finish(sid)
        assert (await task)[-1].result["stopReason"] == "end_turn"
        assert not await checker.check_mcp_grant("orch", token)
        await client.close_session(sid)
        assert not client.connected
        assert acp_mux.cached_profile(home) is owner
        assert mux.path.is_socket()


CHILD_ORCHESTRA = """
import asyncio
import json
import sys
from pathlib import Path
from app.acp_mux_client import AcpMuxClient

async def main():
    home = Path(sys.argv[1])
    client = AcpMuxClient(home)
    await client.connect()
    lease = await client.prepare_session(app_session_id="child", cwd=home, model=sys.argv[2])
    async for _ in client.prompt_turn(
        session_id=lease["sessionId"], logical_turn_id="killed", step_id="first",
        model=sys.argv[2], blocks=[{"type": "text", "text": "child"}],
        on_submitted=lambda: print(json.dumps(lease), flush=True),
    ):
        pass

asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_kesha_survives_orchestra_sigkill(vendor):
    fake, home = vendor
    roles = iter(("kesha", "orchestra", "orchestra", "orchestra"))
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: next(roles))
    await mux.start()
    inode = mux.path.stat().st_ino
    process = None
    try:
        async with connect(mux) as kesha:
            await kesha.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
            turn = await kesha.send("session/prompt", sessionId=None, origin="telegram",
                                    model=MODEL, turnId="b" * 32, blocks=BLOCKS)
            attached = await kesha.read()
            sid = attached["params"]["sessionId"]
            assert attached["method"] == "session/attached"
            assert await kesha.read() == {"method": "session/submitted", "params": {"sessionId": sid}}
            for update in UPDATES[1:]:
                assert await kesha.read() == {"method": "session/update",
                                              "params": {"sessionId": sid, "update": update}}
            owner = acp_mux.cached_profile(home)
            vendor_process = owner.process
            vendor_generation = owner.transport_generation

            # /proc/self/fd in the fixture is relative to the parent process.
            child_home = Path(str(home).replace("/proc/self/", f"/proc/{os.getpid()}/", 1))
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", CHILD_ORCHESTRA, str(child_home), MODEL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            line = await asyncio.wait_for(process.stdout.readline(), 5)
            if not line:
                _, stderr = await asyncio.wait_for(process.communicate(), 3)
                pytest.fail(stderr.decode())
            lease = json.loads(line)
            killed_sid, token = lease["sessionId"], lease["mcpGrantToken"]
            async with mux_client(home) as checker:
                assert await checker.check_mcp_grant("child", token)
                process.kill()
                assert await asyncio.wait_for(process.wait(), 3) == -signal.SIGKILL
                assert await asyncio.wait_for(fake.cancelled.get(), 3) == ("session/cancel", killed_sid)
                assert killed_sid in fake.pending  # Revocation precedes native terminal.
                assert not await checker.check_mcp_grant("child", token)
                assert sid in fake.pending
                for text in ("post-kill 1", "post-kill 2", "post-kill 3"):
                    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
                    owner.listeners[sid](update)
                    assert await kesha.read() == {"method": "session/update",
                                                 "params": {"sessionId": sid, "update": update}}

                fake.finish(killed_sid, "cancelled")
                fake.finish(sid)
                final = await kesha.read()
                assert final["id"] == turn and final["result"]["stopReason"] == "end_turn"

            async with mux_client(home) as fresh:
                assert fresh.instance_id == checker.instance_id
                next_lease = await fresh.prepare_session(app_session_id="fresh", cwd=home, model=MODEL)
                next_sid = next_lease["sessionId"]
                submitted = asyncio.Event()
                task = asyncio.create_task(collect(fresh, next_sid, "after-kill", on_submitted=submitted.set))
                await asyncio.wait_for(submitted.wait(), 3)
                fake.finish(next_sid)
                assert (await task)[-1].result["stopReason"] == "end_turn"
                assert mux.path.stat().st_ino == inode
                assert fake.starts == 1 and owner.process is vendor_process
                assert owner.transport_generation == vendor_generation
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        await mux.close()


DAEMON_ENTRYPOINT = """
import importlib.abc
import runpy
import sys
import time

forbidden = {"fastapi", "starlette", "uvicorn"}
class BlockHTTP(importlib.abc.MetaPathFinder):
    attempts = []
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in forbidden:
            self.attempts.append(name)
            raise AssertionError(f"HTTP dependency imported by ACP daemon: {name}")

guard = BlockHTTP()
sys.meta_path.insert(0, guard)
from app import acp_mux, db, provider_safety
from app.backend_antigravity import standalone_quota_cache as quota_cache
db.latest_usage_snapshot = lambda names, *, since: (time.time() - 10, {
    "antigravity_gemini": {"windows": [{"id": "gemini-weekly", "utilization": 95}]},
    "antigravity_3p": {"windows": [{"id": "3p-5h", "utilization": 30}]},
})

import os
from pathlib import Path
home = Path(os.environ["AGY_ACP_MUX_HOMES"])
fd = os.open(home, os.O_DIRECTORY)
acp_mux.SOCKET_NAME = f"/proc/self/fd/{fd}/.acp-mux.sock"
acp_mux._native_boundary = lambda: None
acp_mux._trusted_peer = lambda *_: "orchestra"
provider_safety.get_antigravity_cooldown = lambda: None
try:
    runpy.run_module("app.agy_acp_mux_daemon", run_name="__main__")
finally:
    assert not guard.attempts, guard.attempts
    assert not (forbidden & set(sys.modules))
    assert quota_cache["data"]["gemini-weekly"]["remaining_fraction"] == 1 - 0.95
    assert quota_cache["five_hour"]["3p-5h"]["remaining_fraction"] == 0.7
"""


@pytest.mark.asyncio
async def test_daemon_entrypoint_hydrates_without_http_imports(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    address = f"\0orchestra-v1350-{os.getpid()}-{time.monotonic_ns()}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
        notify.bind(address)
        notify.setblocking(False)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", DAEMON_ENTRYPOINT,
            env={**os.environ, "AGY_ACP_MUX_HOMES": str(home), "AGY_ACP_MUX_DRAIN_TIMEOUT_S": "2",
                 "NOTIFY_SOCKET": "@" + address[1:]},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            readiness = asyncio.create_task(asyncio.get_running_loop().sock_recv(notify, 128))
            done, _ = await asyncio.wait((readiness, exited := asyncio.create_task(process.wait())),
                                         timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if exited in done:
                _, stderr = await process.communicate()
                pytest.fail(stderr.decode())
            assert readiness in done and readiness.result() == b"READY=1"
            assert (home / acp_mux.SOCKET_NAME).is_socket()
            with short_path(tmp_path) as socket_home:
                async with mux_client(socket_home / home.name) as client:
                    assert not (await client.profile_status())["ready"]
                    quota = await client.quota_snapshot()
                    assert quota["data"]["gemini-weekly"]["remaining_fraction"] == 1 - 0.95
                    assert quota["five_hour"]["3p-5h"]["remaining_fraction"] == 0.7
            process.terminate()
            _, stderr = await asyncio.wait_for(process.communicate(), 5)
            assert process.returncode == 0, stderr.decode()
            assert not (home / acp_mux.SOCKET_NAME).exists()
        finally:
            readiness.cancel()
            if process.returncode is None:
                process.kill()
            await asyncio.gather(readiness, exited, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("flag,embedded", [(None, True), ("0", True), ("1", False)])
async def test_main_lifecycle_owns_embedded_acp_only_in_legacy_mode(monkeypatch, tmp_path, flag, embedded):
    # Execute the lifecycle's ACP slice with probes instead of starting HTTP,
    # migrations, bridge or background workers.
    from app import backend_antigravity

    if flag is None:
        monkeypatch.delenv("ORCHESTRA_EXTERNAL_ACP_MUX", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", flag)
    module = ast.parse((Path(acp_mux.__file__).with_name("main.py")).read_text())
    functions = {node.name: node for node in module.body if isinstance(node, ast.AsyncFunctionDef)}
    lifespan = functions["lifespan"]
    startup = next(node for node in ast.walk(lifespan) if isinstance(node, ast.If)
                   and any(isinstance(child, ast.Name) and child.id == "_start_embedded_acp_mux"
                           for child in ast.walk(node)) and isinstance(node.test, ast.Compare))
    teardown = next(node for node in ast.walk(lifespan) if isinstance(node, ast.If)
                    and any(isinstance(child, ast.Attribute) and child.attr == "close"
                            and isinstance(child.value, ast.Name) and child.value.id == "mux"
                            for child in ast.walk(node)))
    run = ast.parse("async def run():\n    mux = None\n")
    run.body[0].body.extend([startup, teardown])
    runtime = functions["_shutdown_runtime"]
    shutdown = next(node for node in runtime.body if isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Await) and isinstance(node.value.value, ast.Call)
                    and isinstance(node.value.value.func, ast.Name)
                    and node.value.value.func.id == "_shutdown_acp_sessions")
    run.body[0].body.append(shutdown)

    listener = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    shutdown_profiles = AsyncMock()
    manager = SimpleNamespace(shutdown_all=AsyncMock())
    monkeypatch.setattr(acp_mux, "AcpMux", lambda home: listener)
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda: tmp_path)
    monkeypatch.setattr(antigravity_acp, "shutdown_profiles", shutdown_profiles)
    code = ast.Module(body=[functions["_start_embedded_acp_mux"], functions["_shutdown_acp_sessions"],
                            *run.body], type_ignores=[])
    scope = {"manager": manager, "_sys": SimpleNamespace(modules={}), "logger": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(code), "app/main.py", "exec"), scope)
    await scope["run"]()
    assert manager.shutdown_all.await_count == 1
    assert listener.start.await_count == listener.close.await_count == shutdown_profiles.await_count == int(embedded)


@pytest.mark.asyncio
async def test_backend_external_turn_steer_and_next_turn(vendor, monkeypatch):
    from app import backend_antigravity, db
    import tests.test_acp_mux_v2_daemon_v1349 as fixtures

    db.init_db()

    fake, home = vendor
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda *_: home)
    monkeypatch.setattr(antigravity_acp, "ensure_interactive_input", lambda *a, **k: None)
    # This test exercises the backend turn controller. The separate v2 test
    # covers native tool and permission frames without the UI reducer.
    monkeypatch.setattr(fixtures, "UPDATES", [UPDATES[0], UPDATES[-1]])
    context = SimpleNamespace(model=f"antigravity/{MODEL}", cwd=home, system_prompt="role",
                              mcp_servers={}, context_limit=100, resume_session_id=None, profile="")
    async with listener(home, "orchestra"):
        backend = backend_antigravity.AntigravityBackend(context)
        backend.app_session_id = "backend"
        before_submit = AsyncMock()
        async with asyncio.timeout(5):
            try:
                await backend.send("first", before_submit=before_submit)
                await backend.wait_for_submission()
                sid = backend.session_id
                assert backend._owner is None and fake.starts == 1
                await backend.send("steer", before_submit=before_submit)
                assert await fake.cancelled.get() == ("session/cancel", sid)
                fake.finish(sid, "cancelled")
                await backend.wait_for_submission()
                fake.finish(sid)
                events = [event async for event in backend.events()]
                assert events[-1].metadata["ok"]
                assert events[-1].metadata["assistant_text"] == "replyreply"

                await backend.send("next", before_submit=before_submit)
                await backend.wait_for_submission()
                assert backend.session_id == sid
                fake.finish(sid)
                events = [event async for event in backend.events()]
                assert events[-1].metadata["ok"]
                assert before_submit.await_count == 3
                assert [method for method, _ in fake.requests].count("session/new") == 1
                assert [method for method, _ in fake.requests].count("session/prompt") == 3
            finally:
                await backend.disconnect()
        assert not backend.is_alive


@pytest.mark.asyncio
async def test_http_mcp_guard_queries_external_and_fails_closed(vendor, monkeypatch):
    from app import backend_antigravity, db
    from app.routes import system

    fake, home = vendor
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile: home)
    monkeypatch.setattr(db, "get_session", lambda sid: {"profile": "personal"})
    monkeypatch.setattr(system, "manager", SimpleNamespace(sessions={}), raising=False)
    async with listener(home, "orchestra"), mux_client(home) as client:
        lease = await client.prepare_session(app_session_id="orch", cwd=home, model=MODEL)
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        submitted = asyncio.Event()
        task = asyncio.create_task(collect(client, sid, "guard", on_submitted=submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)
        assert not await system.acp_mcp_turn_active("other", token)
        assert await system.acp_mcp_turn_active("orch", token)
        assert system._running_agent_names(system.manager) == []
        with monkeypatch.context() as legacy:
            legacy.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
            assert system._running_agent_names(system.manager) == acp_mux.active_mux_turns()
        fake.finish(sid)
        await task
        assert not await system.acp_mcp_turn_active("orch", token)
    assert not await system.acp_mcp_turn_active("orch", token)


@pytest.mark.asyncio
async def test_external_mode_disables_fd_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", " yes ")
    native_boundary = AsyncMock(side_effect=AssertionError("fallback reached the native boundary"))
    monkeypatch.setattr(acp_mux, "_native_boundary", native_boundary)
    owned, peer = socket.socketpair()
    with owned, peer:
        peer.setblocking(False)
        await acp_mux._fallback(owned.detach())
        assert await asyncio.wait_for(asyncio.get_running_loop().sock_recv(peer, 1), 1) == b""
    with pytest.raises(antigravity_acp.AcpSessionError, match="fallback is disabled"):
        await acp_mux.Connection(tmp_path, None, fallback=True).attach()
    native_boundary.assert_not_called()


@pytest.mark.asyncio
async def test_proof_verified_resumed_mcp_turn_and_orchestra_env_injection(vendor, monkeypatch):
    from app import backend_antigravity, db
    from app.mcp_proof import ACP_MCP_TOKEN_ENV, PROOF_ENV, issue_mcp_proof
    from app.routes import system

    fake, home = vendor
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-secret")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile: home)
    monkeypatch.setattr(db, "get_session", lambda sid: {"profile": "personal"})

    servers, mcp_name = acp_mux._orchestra_mcp_servers(
        [{
            "name": "orchestra",
            "command": sys.executable,
            "args": ["-m", "app.mcp_stdio"],
            "env": {
                "ORCHESTRA_SCOPE": "/tmp",
                "WORKER_NAME": "seedon-orchestrator",
                "ORCHESTRA_SESSION_ID": "orch",
                "ORCHESTRA_ROLE": "orchestrator",
                "ORCHESTRA_URL": "http://127.0.0.1:8888",
            },
        }],
        "orch",
        "grant-tok",
    )
    assert mcp_name.startswith("orchestra_")
    env_map = {item["name"]: item["value"] for item in servers[0]["env"]}
    assert env_map["INTERNAL_TOKEN"] == "test-internal-secret"
    assert env_map[PROOF_ENV] == issue_mcp_proof("orch")
    assert env_map[ACP_MCP_TOKEN_ENV] == "grant-tok"
    assert env_map["ORCHESTRA_ROLE"] == "orchestrator"
    assert env_map["ORCHESTRA_URL"] == "http://127.0.0.1:8888"

    async with listener(home, "orchestra"), mux_client(home) as client:
        lease = await client.prepare_session(app_session_id="orch", cwd=home, model=MODEL)
        sid, token = lease["sessionId"], lease["mcpGrantToken"]
        # Before turn starts: proof_verified still refused
        assert not await system.acp_mcp_turn_active("orch", "", proof_verified=True)
        submitted = asyncio.Event()
        task = asyncio.create_task(collect(client, sid, "resumed-mcp", on_submitted=submitted.set))
        await asyncio.wait_for(submitted.wait(), 3)
        # During active turn: empty or stale token accepted ONLY when proof_verified=True
        assert not await system.acp_mcp_turn_active("orch", "")
        assert not await system.acp_mcp_turn_active("orch", "stale-tok")
        assert await system.acp_mcp_turn_active("orch", "", proof_verified=True)
        assert await system.acp_mcp_turn_active("orch", "stale-tok", proof_verified=True)
        assert not await system.acp_mcp_turn_active("other", "", proof_verified=True)
        fake.finish(sid)
        await task
        # After turn ends: proof_verified refused again
        assert not await system.acp_mcp_turn_active("orch", "", proof_verified=True)
        assert not await system.acp_mcp_turn_active("orch", token, proof_verified=True)


@pytest.mark.asyncio
async def test_standalone_quota_snapshot_refresh_respects_ttl(vendor, monkeypatch):
    from app import backend_antigravity

    _, home = vendor
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    # Default caller still blocked by single-writer guard
    assert await backend_antigravity.probe_antigravity_quota() is None

    calls = 0

    async def fake_probe(*, allow_external=False):
        nonlocal calls
        assert allow_external is True
        calls += 1
        return (
            {"gemini-weekly": {"remaining_fraction": 1.0, "reset_time": "2026-12-13T00:00:00Z"}},
            {"gemini-5h": {"remaining_fraction": 1.0, "reset_time": "2026-12-06T10:00:00Z"}},
        )

    published = []

    def fake_publish(weekly, short, observed, *, generation=None):
        published.append((weekly, short, observed))
        backend_antigravity.standalone_quota_cache.update(
            data=weekly, five_hour=short, ts=observed, failed_at=0.0, generation=generation,
        )

    monkeypatch.setattr(backend_antigravity, "probe_antigravity_quota", fake_probe)
    monkeypatch.setattr(backend_antigravity, "publish_standalone_quota", fake_publish)
    monkeypatch.setattr(acp_mux, "_quota_snapshot", lambda *, standalone=False: dict(backend_antigravity.standalone_quota_cache))
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "ts", 0.0)
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "attempted_at", 0.0)
    monkeypatch.setitem(backend_antigravity.standalone_quota_cache, "failed_at", 0.0)

    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "orchestra", standalone=True)
    await mux.start()
    try:
        async with mux_client(home) as client:
            snap1 = await client.quota_snapshot(refresh=True)
            assert calls == 1
            assert snap1["data"]["gemini-weekly"]["remaining_fraction"] == 1.0
            # Second call within TTL must NOT re-probe (zero spam)
            snap2 = await client.quota_snapshot(refresh=True)
            assert calls == 1
            assert snap2["ts"] == snap1["ts"]
    finally:
        await mux.close()
