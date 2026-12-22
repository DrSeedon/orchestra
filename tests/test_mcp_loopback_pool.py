"""Offline checks for the stdio server's HTTP transport lifetime."""

import asyncio
import time
from contextvars import copy_context
from types import SimpleNamespace

import httpx
import pytest

from app import mcp_stdio as m


def _lifespan():
    server = m.mcp._mcp_server
    return server.lifespan(server)


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(m, "ORCHESTRA_URL", "http://127.0.0.1:1234")
    monkeypatch.setenv(m.RESTART_RETRY_BUDGET_ENV, "2")
    monkeypatch.setattr(m, "_retry_backoff_delay_s", lambda *_: 0)
    state = SimpleNamespace(clients=[], pools=[], closed=[], fallback=0)
    real_client = httpx.AsyncClient

    class Pool(httpx.MockTransport):
        def __init__(self, *, trust_env, limits):
            assert trust_env is False
            assert 0 < limits.max_keepalive_connections <= limits.max_connections < float("inf")
            assert 0 < limits.keepalive_expiry < float("inf")
            state.pools.append(self)
            super().__init__(state.handle)

        async def aclose(self):
            state.closed.append(self)

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        if "transport" not in kwargs:
            state.fallback += 1
            kwargs["transport"] = httpx.MockTransport(state.handle)
        instance = real_client(**kwargs)
        state.clients.append(instance)
        return instance

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    yield state
    assert all(c.is_closed for c in state.clients)
    assert state.closed == state.pools


@pytest.mark.asyncio
async def test_keyed_retry_refreshes_headers_and_discards_cookies(offline, monkeypatch):
    times = iter((100, 101, 102))
    monkeypatch.setattr(m, "time", SimpleNamespace(time=lambda: next(times), monotonic=time.monotonic))
    monkeypatch.setattr(m, "_INTERNAL_TOKEN", "fixture")
    monkeypatch.setattr(m, "_MCP_PROOF", "fixture")
    monkeypatch.setattr(m, "SESSION_ID", "fixture")
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)
    monkeypatch.setattr(m, "_ACP_MCP_TOKEN", "fixture")
    auth = {"authorization", "x-orchestra-mcp-proof", "x-orchestra-session-id", m.ACP_MCP_TOKEN_HEADER.lower()}
    seen = []

    def handle(request):
        headers = request.headers
        assert "cookie" not in headers
        seen.append((headers["x-request-id"], headers.get("idempotency-key"),
                     headers[m.CLIENT_DEADLINE_HEADER], request.content))
        if len(seen) == 1:
            assert auth.issubset(headers.keys())
            for key in ("_INTERNAL_TOKEN", "_MCP_PROOF", "SESSION_ID", "_ACP_MCP_TOKEN"):
                monkeypatch.setattr(m, key, "")
            return httpx.Response(503, json={}, headers={"set-cookie": "probe=1; Path=/"})
        assert auth.isdisjoint(headers.keys())
        return httpx.Response(200, json={}, headers={"set-cookie": "probe=2; Path=/"})

    offline.handle = handle
    async with _lifespan():
        await m._api("POST", "/api/tm/tasks", json={"request_key": "one"}, timeout=7)
        await m._api("GET", "/next", timeout=8)
        assert len(offline.pools) == 1 and not offline.closed
        assert len(offline.clients) == 3 and all(c.is_closed for c in offline.clients)
    assert seen[0][0] == seen[1][0] != seen[2][0]
    assert [row[1] for row in seen] == ["one", "one", None]
    assert [row[2] for row in seen] == ["107.000", "108.000", "110.000"]
    assert seen[0][3] == seen[1][3]


@pytest.mark.asyncio
async def test_concurrent_requests_have_independent_options_and_cancellation(offline, monkeypatch):
    started = asyncio.Event()
    seen = {}
    monkeypatch.setattr(m, "_MCP_PROOF", "fixture")

    async def handle(request):
        headers = request.headers
        seen[request.url.path] = (
            headers["x-request-id"], headers[m.CLIENT_DEADLINE_HEADER],
            request.extensions["timeout"], headers.get("idempotency-key"),
        )
        if request.url.path == "/slow":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                assert "x-orchestra-mcp-proof" in headers
        assert "x-orchestra-mcp-proof" not in headers
        return httpx.Response(200, json={"ok": True})

    offline.handle = handle
    async with _lifespan():
        slow = asyncio.create_task(m._api(
            "PUT", "/slow", timeout=2, client_deadline=41, request_id="first", idempotency_key="key",
        ))
        await asyncio.wait_for(started.wait(), 2)
        monkeypatch.setattr(m, "_MCP_PROOF", "")
        assert await m._api("DELETE", "/fast", request_id="second", timeout=3, client_deadline=42)
        slow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow
        assert await m._api("GET", "/again")
        assert len(offline.pools) == 1 and not offline.closed
    assert seen["/slow"] == ("first", "41.000", httpx.Timeout(2).as_dict(), "key")
    assert seen["/fast"] == ("second", "42.000", httpx.Timeout(3).as_dict(), None)
    assert seen["/again"][0] not in {"first", "second"}


@pytest.mark.asyncio
async def test_no_mutation_replay_or_following_redirects(offline):
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == "/mutate":
            raise httpx.RemoteProtocolError("disconnected", request=request)
        return httpx.Response(307, json={"redirect": True}, headers={"location": "/unexpected"})

    offline.handle = handle
    async with _lifespan():
        with pytest.raises(m.ApiToolError) as caught:
            await m._api("POST", "/mutate", json={})
        assert caught.value.outcome_unknown and not caught.value.retryable
        assert await m._api("GET", "/redirect") == {"redirect": True}
    assert paths == ["/mutate", "/redirect"]


@pytest.mark.asyncio
async def test_each_tool_call_rechecks_both_guards(offline, monkeypatch):
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", True)
    monkeypatch.setattr(m, "SESSION_ID", "fixture")
    monkeypatch.setattr(m, "_MCP_PROOF", "fixture")
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if paths[-1] == "/api/outbox":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"ok": len(paths) < 4})

    offline.handle = handle
    async with _lifespan():
        assert not (await m.mcp.call_tool("outbox_list", {})).isError
        denied = await m.mcp.call_tool("outbox_list", {})
        assert denied.isError and denied.structuredContent["error"]["code"] == "acp_mcp_turn_refused"
    guards = ["/api/mcp/guard-turn", "/api/antigravity/mcp-turn"]
    assert paths == guards + ["/api/outbox"] + guards
    assert len(offline.pools) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("base", [
    "http://localhost", "http://127.0.0.1.invalid", "http://192.0.2.1",
    "http://user@127.0.0.1", "https://127.0.0.1", "http://127.0.0.1/prefix",
])
async def test_other_urls_keep_per_attempt_transport(offline, monkeypatch, base):
    monkeypatch.setattr(m, "ORCHESTRA_URL", base)
    offline.handle = lambda request: httpx.Response(200, json={})
    async with _lifespan():
        await m._api("GET", "/read")
        await m._api("GET", "/read")
    assert offline.fallback == 2 and not offline.pools


@pytest.mark.asyncio
async def test_scope_and_shutdown_even_on_error(offline, monkeypatch):
    offline.handle = lambda request: httpx.Response(200, json={})
    with pytest.raises(RuntimeError, match="shutdown"):
        async with _lifespan():
            await m._api("GET", "/read")
            context = copy_context()
            await m._api("GET", "http://192.0.2.1/read")
            await m._api("GET", "//192.0.2.1/read")
            with monkeypatch.context() as patch:
                patch.setattr(m, "ORCHESTRA_URL", "http://127.0.0.1:4321")
                await m._api("GET", "/read")
            with monkeypatch.context() as patch:
                patch.setattr(m, "os", SimpleNamespace(getpid=lambda: -1, environ=m.os.environ))
                await m._api("GET", "/read")
            assert offline.fallback == 4 and len(offline.pools) == 1
            raise RuntimeError("shutdown")
    assert offline.closed == offline.pools
    await asyncio.create_task(m._api("GET", "/read"), context=context)
    assert offline.fallback == 5
    monkeypatch.setattr(m, "ORCHESTRA_URL", "http://[::1]:1234/")
    async with _lifespan():
        await m._api("GET", "/read")
    assert len(offline.pools) == 2


def test_copied_context_does_not_share_across_event_loops(offline):
    offline.handle = lambda request: httpx.Response(200, json={})
    context = copy_context()
    with asyncio.Runner() as first, asyncio.Runner() as second:
        scope = _lifespan()
        first.run(scope.__aenter__(), context=context)
        try:
            first.run(m._api("GET", "/read"), context=context)
            second.run(m._api("GET", "/read"), context=context.copy())
            assert offline.fallback == 1 and len(offline.pools) == 1
        finally:
            first.run(scope.__aexit__(None, None, None), context=context)
