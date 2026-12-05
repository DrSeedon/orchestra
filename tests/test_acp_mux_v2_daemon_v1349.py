"""Offline UDS contract tests with real AcpProfile state and scripted vendor I/O."""

import asyncio
import json
import os
import signal
import socket
import stat
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import acp_mux, agy_acp_mux_daemon, antigravity_acp, native_requests
from app.routes import system

MODEL = "gemini-4-neon-medium"
OTHER_MODEL = "gemini-4-neon-low"
UPDATES = [
    {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thought"}},
    {"sessionUpdate": "tool_call", "toolCallId": "tool", "title": "fake"},
    {"sessionUpdate": "usage_update", "used": 4, "usage": {"input_tokens": 4}},
    {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "reply"}},
]


class Vendor:
    def __init__(self):
        self.starts = 0
        self.requests = []
        self.pending = {}
        self.cancelled = asyncio.Queue()
        self.replies = asyncio.Queue()

    async def start(self, owner):
        if owner.process is None:
            self.starts += 1
            owner.process = SimpleNamespace(returncode=None)
            owner.capabilities = {"sessionCapabilities": {"resume": {}, "close": {}}}

    async def request(self, owner, method, params, **kwargs):
        self.requests.append((method, params))
        sid = params.get("sessionId")
        if method in ("session/new", "session/resume"):
            return {
                "sessionId": sid or f"sid-{len(self.requests)}",
                "models": {"currentModelId": MODEL,
                           "availableModels": [{"modelId": MODEL}, {"modelId": OTHER_MODEL}]},
            }
        if method == "session/prompt":
            await kwargs["before_write"]()
            terminal = asyncio.get_running_loop().create_future()
            self.pending[sid] = terminal
            kwargs["on_written"]()
            for update in UPDATES:
                owner.listeners[sid](update)
            try:
                return await terminal
            finally:
                self.pending.pop(sid, None)
        return {}

    async def notify(self, owner, method, params):
        self.cancelled.put_nowait((method, params["sessionId"]))

    def finish(self, sid, reason="end_turn"):
        self.pending[sid].set_result({"stopReason": reason, "usage": {"output_tokens": 2}})


@contextmanager
def short_path(path):
    # The task checkout path may exceed Linux's sockaddr_un capacity.
    fd = os.open(path, os.O_DIRECTORY)
    try:
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


@pytest_asyncio.fixture
async def vendor(monkeypatch, tmp_path):
    fake = Vendor()
    home = tmp_path / "profile"
    home.mkdir(mode=0o700)
    owner_class = antigravity_acp.AcpProfile
    monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
    monkeypatch.setattr(acp_mux, "_native_boundary", lambda: None)
    monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
    monkeypatch.setattr(acp_mux, "_quota_snapshot", lambda: {"data": {}, "cooldown": None})
    monkeypatch.setattr(acp_mux, "record_provider_activity", lambda _: None)
    monkeypatch.setattr(acp_mux, "profile_epoch", lambda _: "epoch")
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _: "epoch")
    monkeypatch.setattr(acp_mux, "bind_session", bind_test_sessions())
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr(owner_class, "_check_settings", lambda self: None)
    monkeypatch.setattr(owner_class, "start", lambda self: fake.start(self))
    monkeypatch.setattr(owner_class, "request", lambda self, *a, **k: fake.request(self, *a, **k))
    monkeypatch.setattr(owner_class, "notify", lambda self, *a: fake.notify(self, *a))

    async def write(owner, frame):
        fake.replies.put_nowait(frame)

    async def close(owner, reason):
        owner.failure = reason
        owner.process = None
        tasks = list(owner.mux_idle_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    monkeypatch.setattr(owner_class, "_write", write)
    monkeypatch.setattr(owner_class, "close", close)
    with short_path(tmp_path) as socket_home:
        try:
            yield fake, socket_home / home.name
        finally:
            await antigravity_acp.shutdown_profiles()


def bind_test_sessions():
    bindings = {}

    def bind(owner, sid, app_id, *, resume=False, require_unbound=False):
        if (resume and bindings.get(sid) != app_id) or (require_unbound and sid in bindings):
            raise antigravity_acp.AcpSessionError("wrong durable owner")
        bindings[sid] = app_id

    return bind


class Client:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.number = 0

    async def write(self, frame):
        self.writer.write((json.dumps(frame) + "\n").encode())
        await self.writer.drain()

    async def send(self, method, **params):
        self.number += 1
        await self.write({"id": self.number, "method": method, "params": params})
        return self.number

    async def read(self):
        return json.loads(await asyncio.wait_for(self.reader.readline(), 3))

    async def call(self, method, **params):
        rpc_id = await self.send(method, **params)
        message = await self.read()
        assert message["id"] == rpc_id
        return message

    async def hello(self, **params):
        response = await self.call("mux/hello", versions=[2], **params)
        assert response["result"] == {
            "version": 2, "instanceId": acp_mux._INSTANCE_ID, "features": list(acp_mux.V2_FEATURES),
        }

    async def prepare(self, home, app_id="orch", **params):
        reply = await self.call("session/prepare", appSessionId=app_id, cwd=str(home),
                                model=MODEL, **params)
        return reply["result"]

    async def prompt(self, sid, step="step", **params):
        return await self.send(
            "session/prompt", sessionId=sid, logicalTurnId="logical", stepId=step,
            blocks=[{"type": "text", "text": "hello"}], origin="interactive", **params,
        )

    async def submitted(self, sid, step="step"):
        assert await self.read() == {"method": "session/submitted", "params": {
            "sessionId": sid, "logicalTurnId": "logical", "stepId": step,
        }}
        for update in UPDATES:
            assert await self.read() == {"method": "session/update", "params": {
                "sessionId": sid, "logicalTurnId": "logical", "stepId": step, "update": update,
            }}


@asynccontextmanager
async def listener(home, peer_role):
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: peer_role)
    await mux.start()
    try:
        yield mux
    finally:
        await mux.close()


@asynccontextmanager
async def connect(mux):
    reader, writer = await asyncio.open_unix_connection(mux.path)
    try:
        yield Client(reader, writer)
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_untrusted_peer_never_reads_json(vendor):
    _, home = vendor
    reader = SimpleNamespace(readline=AsyncMock())
    writer = SimpleNamespace(close=lambda: None, wait_closed=AsyncMock())
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: None)
    await acp_mux.Connection(home, writer, mux=mux).serve(reader)
    reader.readline.assert_not_awaited()


@pytest.mark.asyncio
async def test_kesha_v1_wire_and_refusals(vendor):
    fake, home = vendor
    async with listener(home, "kesha") as mux, connect(mux) as client:
        for method in ("mux/hello", "mcp/checkGrant", "profile/status", "profile/quotaSnapshot",
                       "session/prepare", "session/setModel"):
            reply = await client.call(method, versions=[2])
            assert reply["error"] == "ACP request refused; check provider and session state"
        reply = await client.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
        assert reply["result"] == {"sessionId": None, "audio": False}
        assert fake.starts == 0
        generation = acp_mux.mux_turn_generation()
        rpc = await client.send("session/prompt", sessionId=None, origin="telegram",
                                model=MODEL, turnId="b" * 32,
                                blocks=[{"type": "text", "text": "hello"}])
        attached = await client.read()
        sid = attached["params"]["sessionId"]
        assert attached == {"method": "session/attached", "params": {"sessionId": sid}}
        assert await client.read() == {"method": "session/submitted", "params": {"sessionId": sid}}
        for update in UPDATES[1:]:
            assert await client.read() == {"method": "session/update", "params": {
                "sessionId": sid, "update": update,
            }}
        assert len(acp_mux.active_mux_turns()) == 1
        assert acp_mux.mux_turn_generation() == generation + 1
        fake.finish(sid)
        result = await client.read()
        assert result["id"] == rpc
        assert set(result["result"]) == {"stopReason", "accounting"}
        assert result["result"]["accounting"]["duration_basis"] == "turn"
        assert not acp_mux.active_mux_turns()


@pytest.mark.asyncio
async def test_v2_status_prepare_prompt_model_close_and_grant(vendor):
    fake, home = vendor
    async with listener(home, "orchestra") as mux, connect(mux) as client, connect(mux) as checker:
        assert (await client.call("profile/status"))["error"]["submission"] == "none"
        await client.hello()
        await checker.hello()
        status = (await client.call("profile/status"))["result"]
        assert status == {"ready": False, "capabilities": {}, "models": [], "failure": "",
                          "generation": None, "epoch": None, "active_turns": 0, "active_mux_turns": 0}
        assert (await client.call("profile/quotaSnapshot"))["result"]["cooldown"] is None
        assert fake.starts == 0
        prepared = await client.prepare(home, mcpServers=[{
            "name": "orchestra", "command": "/usr/bin/python3", "args": ["-m", "app.mcp_stdio"],
        }])
        sid, token = prepared["sessionId"], prepared["mcpGrantToken"]
        assert prepared["status"] == "created"
        assert prepared["effort"] == "medium"
        assert fake.starts == 1
        server = fake.requests[0][1]["mcpServers"][0]
        assert server["name"] == prepared["mcpServerName"]
        assert server["command"] == str(acp_mux.CLEAN_EXEC)
        assert token in {item["value"] for item in server["env"]}

        async def grant(value=token):
            return (await checker.call("mcp/checkGrant", appSessionId="orch", token=value))["result"]["active"]

        assert await grant() is False
        assert (await checker.call("session/close", sessionId=sid))["error"]["submission"] == "none"
        assert (await client.call("session/setModel", sessionId=sid, model=OTHER_MODEL))["result"]["effort"] == "low"
        generation = acp_mux.mux_turn_generation()
        turn = await client.prompt(sid)
        await client.submitted(sid)
        assert acp_mux.mux_turn_generation() == generation + 1
        assert len(acp_mux.active_mux_turns()) == 1
        assert await grant() is True
        assert await grant("wrong") is False
        status = (await checker.call("profile/status"))["result"]
        assert status["ready"] and status["active_turns"] == status["active_mux_turns"] == 1
        assert "error" in await client.call("session/setModel", sessionId=sid, model=MODEL)
        fake.finish(sid)
        result = await client.read()
        assert result["id"] == turn
        assert set(result["result"]) == {"stopReason", "usage", "accounting", "timing"}
        assert await grant() is False
        assert (await client.call("session/close", sessionId=sid))["result"] == {}
        assert not acp_mux.active_mux_turns()


@pytest.mark.asyncio
async def test_v2_permission_steer_and_eof_revokes_before_native_terminal(vendor, monkeypatch):
    fake, home = vendor
    option = {"optionId": "once", "kind": "allow_once", "name": "Allow once"}
    monkeypatch.setattr(native_requests, "validate_payload",
                        lambda payload: {"kind": "permission", "options": payload["options"]})
    async with listener(home, "orchestra") as mux, connect(mux) as client, connect(mux) as checker:
        await client.hello(readyToWrite=True)
        await checker.hello()
        prepared = await client.prepare(home)
        sid, token = prepared["sessionId"], prepared["mcpGrantToken"]
        owner = acp_mux.cached_profile(home)
        first = await client.prompt(sid)
        ready = await client.read()
        assert ready["method"] == "prompt/readyToWrite"
        assert sid not in fake.pending
        await client.write({"id": ready["id"], "result": {"ready": True}})
        await client.submitted(sid)

        async def permission(native_id):
            task = asyncio.create_task(owner._permission(native_id, {"sessionId": sid, "options": [option]}))
            frame = await client.read()
            assert frame["method"] == "session/request_permission"
            assert frame["params"]["requestId"] == frame["id"]
            assert frame["params"]["epoch"] == "epoch"
            return task, frame

        task, request = await permission(9)
        await client.write({"id": request["id"], "result": {"optionId": "once", "epoch": "epoch"}})
        await task
        assert (await fake.replies.get())["result"]["outcome"]["optionId"] == "once"

        task, _ = await permission(10)
        assert (await client.call("session/cancel", sessionId=sid, stepId="old"))["result"] == {"submitted": False}
        assert (await client.call("session/cancel", sessionId=sid, stepId="step"))["result"] == {"submitted": True}
        await task
        assert (await fake.replies.get())["result"]["outcome"] == {"outcome": "cancelled"}
        assert await asyncio.wait_for(fake.cancelled.get(), 1) == ("session/cancel", sid)
        fake.finish(sid, "cancelled")
        assert (await client.read())["id"] == first

        await client.prompt(sid, step="step-2", steered=True)
        ready = await client.read()
        await client.write({"id": ready["id"], "result": {"ready": True}})
        await client.submitted(sid, step="step-2")
        task, _ = await permission(11)
        client.writer.close()
        await client.writer.wait_closed()
        await task
        assert (await fake.replies.get())["result"]["outcome"] == {"outcome": "cancelled"}
        assert await asyncio.wait_for(fake.cancelled.get(), 1) == ("session/cancel", sid)
        assert sid in fake.pending
        assert (await checker.call("mcp/checkGrant", appSessionId="orch", token=token))["result"] == {"active": False}
        assert acp_mux.active_mux_turns()
        fake.finish(sid)


@pytest.mark.asyncio
async def test_daemon_ready_and_sigterm_drain(vendor, monkeypatch):
    fake, home = vendor
    loop = asyncio.get_running_loop()
    notified = asyncio.Queue()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda signum, callback: handlers.update({signum: callback}))
    monkeypatch.setattr(loop, "remove_signal_handler", handlers.pop)
    monkeypatch.setattr(agy_acp_mux_daemon, "_profile_homes", lambda: (home,))
    monkeypatch.setattr(agy_acp_mux_daemon, "_notify", notified.put_nowait)
    monkeypatch.setattr(acp_mux, "_trusted_peer", lambda *_: "orchestra")
    monkeypatch.setattr(system, "hydrate_antigravity_quota", lambda: None)
    def dotenv_load(*args, **kwargs):
        monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
        monkeypatch.setenv("AGY_ALLOW_WHEN_DISABLED", "1")

    monkeypatch.setattr("dotenv.load_dotenv", dotenv_load)
    monkeypatch.setenv("AGY_ACP_MUX_DRAIN_TIMEOUT_S", "5")
    daemon = asyncio.create_task(agy_acp_mux_daemon.run_daemon())
    try:
        assert await asyncio.wait_for(notified.get(), 2) == "READY=1"
        path = home / acp_mux.SOCKET_NAME
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert os.environ["ALLOW_DATACENTER_OAUTH_EGRESS"] == os.environ["AGY_ALLOW_WHEN_DISABLED"] == "0"
        assert fake.starts == 0
        async with connect(SimpleNamespace(path=path)) as client:
            await client.hello()
            sid = (await client.prepare(home))["sessionId"]
            turn = await client.prompt(sid)
            await client.submitted(sid)
            handlers[signal.SIGTERM]()
            assert await asyncio.wait_for(notified.get(), 2) == "STOPPING=1"
            assert path.exists() and not daemon.done()
            async with connect(SimpleNamespace(path=path)) as other:
                await other.hello()
                assert "error" in await other.call("session/prepare", cwd=str(home), model=MODEL,
                                                   appSessionId="other")
            fake.finish(sid)
            assert (await client.read())["id"] == turn
        await asyncio.wait_for(daemon, 3)
        assert not path.exists()
    finally:
        if not daemon.done():
            daemon.cancel()
        await asyncio.gather(daemon, return_exceptions=True)


def test_systemd_notify_datagram(tmp_path, monkeypatch):
    with short_path(tmp_path) as directory, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
        path = str(directory / "notify.sock")
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        receiver.bind(path)
        receiver.settimeout(1)
        agy_acp_mux_daemon._notify("READY=1")
        assert receiver.recv(64) == b"READY=1"


def test_peer_roles_require_uid_exact_group_and_live_main_pid(monkeypatch, tmp_path):
    import struct

    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    credentials = [123, os.getuid(), 456]
    groups = ["0::/system.slice/orchestra.service"]
    alive = [True]
    main_pid = [b"123\n"]
    fd = os.open(tmp_path, os.O_DIRECTORY)
    monkeypatch.setattr(acp_mux.os, "pidfd_open", lambda pid: os.dup(fd))
    monkeypatch.setattr(acp_mux.select, "poll", lambda: SimpleNamespace(
        register=lambda *_: None, poll=lambda _: [] if alive[0] else [(fd, 1)],
    ))
    monkeypatch.setattr(Path, "read_text", lambda _: "\n".join(groups))
    monkeypatch.setattr(acp_mux.subprocess, "check_output", lambda *_, **kw: main_pid[0])
    writer = SimpleNamespace(get_extra_info=lambda _: SimpleNamespace(
        getsockopt=lambda *_: struct.pack("3i", *credentials),
    ))
    try:
        assert acp_mux._trusted_peer(writer, tmp_path) == "orchestra"
        groups[0] = "0::/system.slice/orchestra.service/orchestra-api"
        assert acp_mux._trusted_peer(writer, tmp_path) == "orchestra"
        main_pid[0] = b"124\n"
        assert acp_mux._trusted_peer(writer, tmp_path) is None
        groups[0] = "1:name=systemd:/system.slice/orchestra.service"
        main_pid[0] = b"123\n"
        assert acp_mux._trusted_peer(writer, tmp_path) is None
        groups[0] = "0::/system.slice/orchestra.service/child"
        assert acp_mux._trusted_peer(writer, tmp_path) is None
        groups[0] = "0::/system.slice/kesha-bot-vps.service"
        assert acp_mux._trusted_peer(writer, tmp_path) == "kesha"
        alive[0] = False
        assert acp_mux._trusted_peer(writer, tmp_path) is None
        alive[0] = True
        credentials[1] += 1
        assert acp_mux._trusted_peer(writer, tmp_path) is None
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_resume_rejects_foreign_or_unsettled_sid(vendor):
    fake, home = vendor
    async with listener(home, "orchestra") as mux:
        async with connect(mux) as client:
            await client.hello()
            prepared = await client.prepare(home)
            sid = prepared["sessionId"]
        async with connect(mux) as client:
            await client.hello()
            req = {"cwd": str(home), "model": MODEL, "resumeSessionId": sid}
            assert "error" in await client.call("session/prepare", appSessionId="foreign", **req)
            attached = await client.prepare(home, resumeSessionId=sid)
            assert attached["status"] == "attached"
            assert attached["mcpGrantToken"] != prepared["mcpGrantToken"]
        step = ("orch", "logical", "previous-step", prepared["generation"])
        acp_mux._record_step(home, "epoch", sid, step)
        with pytest.raises(antigravity_acp.AcpSessionError, match="already submitted"):
            acp_mux._record_step(home, "epoch", sid, step)
        async with connect(mux) as client:
            await client.hello()
            assert "error" in await client.call("session/prepare", appSessionId="orch", **req)
        assert [method for method, _ in fake.requests] == ["session/new"]


@pytest.mark.asyncio
async def test_mixed_peers_share_active_turn_counters(vendor):
    fake, home = vendor
    roles = iter(("kesha", "orchestra"))
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: next(roles))
    await mux.start()
    try:
        async with connect(mux) as kesha:
            assert "result" in await kesha.call("session/open", token="a" * 64, origin="telegram", cwd=str(home))
            async with connect(mux) as orchestra:
                await orchestra.hello()
                sid = (await orchestra.prepare(home))["sessionId"]
                generation = acp_mux.mux_turn_generation()
                legacy_turn = await kesha.send("session/prompt", sessionId=None, origin="telegram",
                                               model=MODEL, turnId="c" * 32,
                                               blocks=[{"type": "text", "text": "hello"}])
                legacy_sid = (await kesha.read())["params"]["sessionId"]
                assert (await kesha.read())["method"] == "session/submitted"
                for _ in UPDATES[1:]:
                    await kesha.read()
                new_turn = await orchestra.prompt(sid)
                await orchestra.submitted(sid)
                assert len(acp_mux.active_mux_turns()) == 2
                assert acp_mux.mux_turn_generation() == generation + 2
                fake.finish(legacy_sid)
                assert (await kesha.read())["id"] == legacy_turn
                assert len(acp_mux.active_mux_turns()) == 1
                fake.finish(sid)
                assert (await orchestra.read())["id"] == new_turn
                assert not acp_mux.active_mux_turns()
    finally:
        await mux.close()


@pytest.mark.asyncio
async def test_quota_status_and_hard_stop(monkeypatch):
    from app import provider_safety

    cooldown = {"message": "fake cooldown", "until": 123.0}
    cache = {"data": {"gemini-weekly": {"remaining_fraction": 0.05}},
             "five_hour": {}, "generation": "epoch"}
    monkeypatch.setattr(system, "_antigravity_usage_cache", cache)
    monkeypatch.setattr(provider_safety, "get_antigravity_cooldown", lambda: cooldown)
    assert acp_mux._quota_snapshot() == {**cache, "cooldown": cooldown}
    with pytest.raises(antigravity_acp.AcpSessionError, match="fake cooldown"):
        await acp_mux._check_quota(MODEL)
    monkeypatch.setattr(provider_safety, "get_antigravity_cooldown", lambda: None)
    with pytest.raises(acp_mux.AcpMuxQuotaStop) as stop:
        await acp_mux._check_quota(MODEL)
    assert stop.value.window == "gemini-weekly"


@pytest.mark.asyncio
async def test_daemon_never_notifies_ready_on_bind_failure(vendor, monkeypatch):
    _, home = vendor
    path = home / acp_mux.SOCKET_NAME
    path.write_text("foreign file")
    notify = []
    monkeypatch.setattr(agy_acp_mux_daemon, "_environment", lambda: None)
    monkeypatch.setattr(agy_acp_mux_daemon, "_profile_homes", lambda: (home,))
    monkeypatch.setattr(agy_acp_mux_daemon, "_notify", notify.append)
    monkeypatch.setattr(system, "hydrate_antigravity_quota", lambda: None)
    with pytest.raises(antigravity_acp.AcpError, match="Unexpected ACP mux socket path"):
        await agy_acp_mux_daemon.run_daemon()
    assert notify == []
    assert path.read_text() == "foreign file"


def test_orchestra_mcp_servers_allows_safe_custom_env_and_blocks_loader_overrides():
    servers, mcp_name = acp_mux._orchestra_mcp_servers(
        [
            {"name": "orchestra", "command": "/usr/bin/python3", "args": ["-m", "app.mcp_stdio"],
             "env": {"ORCHESTRA_SCOPE": "/tmp", "ORCHESTRA_SESSION_ID": "sid1"}},
            {"name": "websearch", "command": "node", "args": ["/tmp/websearch.js"],
             "env": {"OPENROUTER_API_KEY": "dummy-key"}},
        ],
        "sid1",
        "granttok",
    )
    assert mcp_name and mcp_name.startswith("orchestra_")
    ws = [s for s in servers if s["name"] == "websearch"][0]
    ws_env = {e["name"]: e["value"] for e in ws["env"]}
    assert ws_env["OPENROUTER_API_KEY"] == "dummy-key"
    for bad_key in ("LD_PRELOAD", "HTTP_PROXY", "PATH", "HOME", "ORCHESTRA_ACP_MCP_TOKEN"):
        with pytest.raises(acp_mux.AcpSessionError):
            acp_mux._orchestra_mcp_servers(
                [{"name": "websearch", "command": "node", "args": ["/tmp/websearch.js"],
                  "env": {bad_key: "x"}}],
                "sid1",
                "granttok",
            )
