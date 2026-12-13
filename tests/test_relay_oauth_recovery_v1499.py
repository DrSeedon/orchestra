"""Offline Hub relay recovery over real ACP stdio and (optionally) a v2 mux socket."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock, Mock

import pytest

from app import acp_mux, antigravity_acp as acp, backend_antigravity as agy
from app.acp_mux_policy import hub_relay_policy
from tests.test_acp_mux_v2_daemon_v1349 import short_path
from tests.test_antigravity_acp import end, owner_message, turn
from tests.test_antigravity_isolated_accounts import ACCOUNT, ACCOUNT_MEDIUM, PERSONAL, _context, acct
from tests.test_hub_gemini_mux import _init_isolated_db, _loopback_proxy, _make_hub_backend

PRODUCTION = (
    '⚠ agent executor error: generating and executing: request failed: '
    'Post "http://127.0.0.1:18180/p/antigravity/v1internal:streamGenerateContent?alt=sse": '
    'Post "https://oauth2.googleapis.com/token": Forbidden'
)


@pytest.mark.parametrize("text", [
    PRODUCTION, "oauthTransport: token refresh after HTTP 401 failed",
    "TOKEN REFRESH AFTER HTTP 401 FAILED", "oauthTransport: token refresh failed",
    "https://oauth2.googleapis.com/token: proxy refused", "oauth2.googleapis.com/token 403",
])
def test_detects_relay_refresh(text):
    assert acp.is_relay_oauth_poisoned_error(text)


@pytest.mark.parametrize("text", [
    "quota_stop", "HTTP 429", "RESOURCE_EXHAUSTED", "403 Forbidden", "HTTP 401",
    "Post https://example.com/token: Forbidden", "oauth2.googleapis.com/tokeninfo: Forbidden",
    "not-oauth2.googleapis.com/token: Forbidden", "oauth2.googleapis.com/token: timeout",
    *[PRODUCTION + " " + reason for reason in (
        "quota_stop", "429", "RESOURCE_EXHAUSTED", "rate limited", "account has been disabled",
        "user_banned", "violation of terms of service",
    )],
])
def test_rejects_unrelated_or_higher_priority_errors(text):
    assert not acp.is_relay_oauth_poisoned_error(text)


# The first child can wait for N distinct requests before replying. This exercises
# the actual shared reader, process group cleanup, generation change and resume.
_VENDOR = r'''
import json, os, sys
from pathlib import Path
trace = Path("trace")
generation = 1 + (trace.read_text().count("initialize") if trace.exists() else 0)
mode, count, error = json.loads(Path("scenario").read_text())
pending = []

def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

def chunk(sid, text):
    send(method="session/update", params={"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}})

def fail(rid, sid):
    if mode == "split":
        for text in (error[:1], error[1:48], error[48:-6], error[-6:]):
            chunk(sid, text)
        send(id=rid, result={"stopReason": "end_turn"})
    elif mode == "update_rpc":
        send(method="session/update", params={"sessionId": sid, "update": {
            "sessionUpdate": "error", "message": error}})
        send(id=rid, error={"code": -32603, "message": "internal error"})
    elif mode == "notification":
        send(method="session/error", params={"sessionId": sid, "message": error})
        send(id=rid, result={"stopReason": "error"})
    elif mode == "result":
        send(id=rid, result={"stopReason": "error", "error": {"message": error}, "usage": {"input_tokens": 429}})
    else:
        if mode == "partial":
            chunk(sid, "already delivered")
        if mode == "tool":
            send(method="session/update", params={"sessionId": sid, "update": {
                "sessionUpdate": "tool_call", "toolCallId": "edit-1", "status": "completed", "title": "edit"}})
        send(id=rid, error={"code": -32603, "message": error, "data": "SYNTHETIC_PRIVATE"})

for line in sys.stdin:
    frame = json.loads(line)
    method, rid, params = frame["method"], frame.get("id"), frame["params"]
    sid = params.get("sessionId")
    with trace.open("a") as f:
        print(json.dumps([method, os.getpid(), sid]), file=f)
    if method == "initialize":
        caps = {} if mode == "no_resume" else {"resume": {}}
        send(id=rid, result={"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": caps}})
    elif method in ("session/new", "session/resume"):
        model = "gemini-4-neon-high"
        send(id=rid, result={"sessionId": sid or f"sid-{generation}-{rid}", "models": {
            "currentModelId": model, "availableModels": [{"modelId": model}]}})
    elif method == "session/prompt":
        text = params["prompt"][-1]["text"]
        if text != "warm" and (generation == 1 or mode == "persistent"):
            pending.append((rid, sid))
            if len(pending) == count:
                for args in pending:
                    fail(*args)
                pending.clear()
        else:
            chunk(sid, "answer " + text)
            send(id=rid, result={"stopReason": "end_turn"})
    else:
        send(id=rid, result={})
'''


@asynccontextmanager
async def relay(tmp_path, monkeypatch, *, mux=False, mode="rpc", count=1, error=PRODUCTION):
    _init_isolated_db(tmp_path, monkeypatch)
    home = tmp_path / "antigravity-home"
    home.mkdir(mode=0o700)
    (home / "scenario").write_text(json.dumps([mode, count, error]))
    binary = tmp_path / "bin" / "agy-wrapper"
    binary.parent.mkdir()
    binary.write_text("#!/usr/bin/python3\n" + _VENDOR)
    binary.chmod(0o700)
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_ACP_MUX", str(int(mux)))
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "0")
    instances = []
    async with _loopback_proxy() as port:
        monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", str(port))
        with short_path(tmp_path) as root:
            socket_home = root / home.name
            server = None
            if mux:
                server = acp_mux.AcpMux(socket_home, peer_auth=lambda *_: "orchestra",
                                        standalone=True, policy=hub_relay_policy([home]))
                await server.start()

            def backend():
                instance = _make_hub_backend(tmp_path, app_sid=f"orch-{len(instances)}",
                                             home_override=socket_home if mux else home)
                instances.append(instance)
                return instance

            def trace():
                return [json.loads(row) for row in (home / "trace").read_text().splitlines()]

            try:
                async with asyncio.timeout(12):
                    yield backend, trace
            finally:
                for instance in instances:
                    await instance.disconnect()
                if server:
                    await server.close()
                await acp.shutdown_profiles()


def assert_clean(events, answer):
    assert end(events).metadata["ok"], [(e.type, e.content) for e in events]
    assert [e.content for e in events if e.type == "text"] == [answer]
    assert [e.content for e in events if e.type == "stream"] == [answer]
    assert not any(e.type == "error" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
@pytest.mark.parametrize("mode", ["rpc", "split", "notification", "update_rpc", "result", "no_resume"])
async def test_one_clean_replay_with_single_delivery_ack(tmp_path, monkeypatch, mux, mode):
    async with relay(tmp_path, monkeypatch, mux=mux, mode=mode) as (backend, trace):
        instance = backend()
        before, submitted = AsyncMock(), Mock()
        await instance.send(owner_message("one"), before_submit=before, on_submitted=submitted)
        events = [event async for event in instance.events()]
        await instance._task
        assert_clean(events, "answer one")
        before.assert_awaited_once()
        submitted.assert_called_once()
        methods = Counter(row[0] for row in trace())
        assert methods["initialize"] == methods["session/prompt"] == 2
        assert methods["session/new"] == (2 if mode == "no_resume" else 1)
        assert methods["session/resume"] == (0 if mode == "no_resume" else 1)
        assert len({pid for _, pid, _ in trace()}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
async def test_three_failures_one_restart_and_idle_sibling_resumes(tmp_path, monkeypatch, mux):
    async with relay(tmp_path, monkeypatch, mux=mux, count=3) as (backend, trace):
        idle = backend()
        assert_clean(await turn(idle, "warm"), "answer warm")
        sid = idle.session_id
        owner = acp.cached_profile(idle.home)
        old = owner.transport_generation
        peers = [backend() for _ in range(3)]
        results = await asyncio.gather(*(turn(peer, str(i)) for i, peer in enumerate(peers)))
        for i, events in enumerate(results):
            assert_clean(events, f"answer {i}")
        assert old != owner.transport_generation
        await owner.recycle_relay_oauth(old)  # late report cannot retire the new child
        assert_clean(await turn(idle, "after"), "answer after")
        assert idle.session_id == sid
        methods = Counter(row[0] for row in trace())
        assert methods["initialize"] == 2
        assert methods["session/resume"] == 4
        assert methods["session/prompt"] == 8
        assert not owner.active_orchestra_mcp_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
async def test_persistent_failure_one_retry_and_profile_cooldown(tmp_path, monkeypatch, mux):
    async with relay(tmp_path, monkeypatch, mux=mux, mode="persistent") as (backend, trace):
        instance = backend()
        events = await turn(instance, "outage")
        assert not end(events).metadata["ok"]
        errors = [e.content for e in events if e.type == "error"]
        assert len(errors) == 1 and "OAuth token refresh failed" in errors[0]
        assert "SYNTHETIC_PRIVATE" not in str(events)
        assert not end(await turn(backend(), "outage")).metadata["ok"]
        methods = Counter(row[0] for row in trace())
        assert methods["initialize"] == methods["session/prompt"] == 2
        owner = acp.cached_profile(instance.home)
        assert owner._relay_blocked_until > owner.loop.time()
        owner._relay_blocked_until = owner.loop.time() - 1
        assert_clean(await turn(instance, "warm"), "answer warm")


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
@pytest.mark.parametrize("mode", ["partial", "tool"])
async def test_after_output_recycle_without_replaying(tmp_path, monkeypatch, mux, mode):
    async with relay(tmp_path, monkeypatch, mux=mux, mode=mode) as (backend, trace):
        instance = backend()
        events = await turn(instance, "partial")
        assert not end(events).metadata["ok"]
        if mode == "partial":
            assert [e.content for e in events if e.type == "text"] == ["already delivered"]
        else:
            assert any(e.type == "tool_use" for e in events)
        assert Counter(row[0] for row in trace())["session/prompt"] == 1
        assert_clean(await turn(instance, "next"), "answer next")


@pytest.mark.asyncio
@pytest.mark.parametrize("mux", [False, True])
@pytest.mark.parametrize("reason", ["429 RESOURCE_EXHAUSTED", "user_banned", "quota_stop"])
async def test_rpc_quota_and_ban_take_precedence(tmp_path, monkeypatch, reason, mux):
    async with relay(tmp_path, monkeypatch, mux=mux, error=PRODUCTION + " " + reason) as (backend, trace):
        instance = backend()
        events = await turn(instance, "one")
        assert not end(events).metadata["ok"]
        if reason.startswith("429"):
            if mux:
                assert any("quota_stop" in e.content for e in events if e.type == "error")
            else:
                assert end(events).metadata["stop_reason"] == "antigravity_cooldown"
        assert not acp.cached_profile(instance.home).failure
        assert Counter(row[0] for row in trace())["session/prompt"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [PERSONAL, ACCOUNT_MEDIUM])
async def test_non_relay_never_recycles_for_same_error(acct, tmp_path, monkeypatch, model):
    acct.write({ACCOUNT: acct.cfg()})
    instance = agy.AntigravityBackend(_context(model, tmp_path))
    await instance.connect()
    owner = instance._owner
    assert instance._relay_spec is owner.relay_spec is None
    assert owner.account_id == (ACCOUNT if model == ACCOUNT_MEDIUM else None)
    recycle = AsyncMock(side_effect=AssertionError("non-relay recycle"))
    monkeypatch.setattr(owner, "recycle_relay_oauth", recycle)
    monkeypatch.setattr(owner, "start", AsyncMock())
    monkeypatch.setattr(instance, "_verify_turn_egress", AsyncMock())
    monkeypatch.setattr(instance, "_record_personal_activity", lambda _: None)
    prompts = []

    async def request(method, params, **kwargs):
        if method == "session/new":
            return {"sessionId": "sid", "models": {
                "currentModelId": instance.model, "availableModels": [{"modelId": instance.model}],
            }}
        assert method == "session/prompt"
        prompts.append(params)
        raise acp.AcpSessionError(PRODUCTION)

    monkeypatch.setattr(owner, "request", request)
    try:
        assert not end(await turn(instance, "one")).metadata["ok"]
        assert len(prompts) == 1
        recycle.assert_not_awaited()
    finally:
        await acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_raw_prompt_exception_is_recovered(tmp_path, monkeypatch):
    async with relay(tmp_path, monkeypatch) as (backend, trace):
        instance = backend()
        await instance.connect()
        owner = instance._owner
        original = owner.request
        attempts = []

        async def request(method, params, **kwargs):
            if method == "session/prompt":
                attempts.append(owner.transport_generation)
                if len(attempts) == 1:
                    raise RuntimeError(PRODUCTION)
            return await original(method, params, **kwargs)

        monkeypatch.setattr(owner, "request", request)
        assert_clean(await turn(instance, "warm"), "answer warm")
        assert len(set(attempts)) == 2
        assert Counter(row[0] for row in trace())["initialize"] == 2
