"""Exercise the advisory turn lookup through real MCP dispatch, entirely offline."""

import asyncio

import httpx
import pytest

from app import mcp_stdio as m


GUARD = ("GET", "/api/mcp/guard-turn")
ACP = ("GET", "/api/antigravity/mcp-turn")
TOOL = ("POST", "/api/timers/example/cancel")
pytestmark = pytest.mark.asyncio


@pytest.fixture
def dispatch(monkeypatch):
    monkeypatch.setattr(m, "ORCHESTRA_URL", "http://example.invalid")
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", True)
    monkeypatch.setattr(m, "SESSION_ID", "test-session")
    monkeypatch.setattr(m, "_MCP_PROOF", "test-proof")
    monkeypatch.setattr(m, "_INTERNAL_TOKEN", "test-token")
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", False)
    monkeypatch.setattr(m, "_ACP_MCP_TOKEN", "test-registration")
    monkeypatch.setenv(m.RESTART_RETRY_BUDGET_ENV, "60")
    server = m.OrchestraMCP("test")
    server.tool()(m.cancel_timer)
    requests = []

    async def dispatch_tool(respond):
        async def handle(request):
            requests.append((request.method, request.url.path))
            return await respond(request)

        transport = httpx.MockTransport(handle)
        monkeypatch.setattr(m, "_transport_options", lambda path: {"transport": transport})
        return await server.call_tool("cancel_timer", {"timer_id": "example"})

    dispatch_tool.requests = requests
    return dispatch_tool


@pytest.mark.parametrize("failure", ["connect", "read", "restart", "non_json"])
async def test_failed_lookup_has_no_retry_or_backoff(dispatch, monkeypatch, failure):
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(m.asyncio, "sleep", record_sleep)

    async def respond(request):
        if len(dispatch.requests) == 1:
            if failure == "connect":
                raise httpx.ConnectError("offline", request=request)
            if failure == "read":
                raise httpx.ReadTimeout("slow", request=request)
            if failure == "restart":
                return httpx.Response(503, json={"error": {"code": "restart_pending"}})
            return httpx.Response(502, text="unavailable")
        return httpx.Response(200, json={"ok": True})

    result = await dispatch(respond)
    assert dispatch.requests == [GUARD, TOOL]
    assert sleeps == []
    assert result.structuredContent == {"result": {"ok": True}, "error": None}


async def test_total_lookup_deadline_does_not_limit_tool(dispatch):
    guard_cancelled = asyncio.Event()

    async def respond(request):
        if request.method == "GET":
            assert request.extensions["timeout"] == httpx.Timeout(0.5).as_dict()
            try:
                await asyncio.sleep(0.65)  # MockTransport ignores per-phase timeouts.
            except asyncio.CancelledError:
                guard_cancelled.set()
                raise
            return httpx.Response(200, json={"turn": "late"})
        assert request.extensions["timeout"]["read"] == 30
        await asyncio.sleep(0.55)
        return httpx.Response(200, json={"ok": True})

    async with asyncio.timeout(2):
        result = await dispatch(respond)
    assert guard_cancelled.is_set()
    assert dispatch.requests == [GUARD, TOOL]
    assert result.structuredContent == {"result": {"ok": True}, "error": None}


async def test_tool_read_timeout_is_reported_without_replaying_post(dispatch):
    async def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"turn": "a"})
        raise httpx.ReadTimeout("tool timed out", request=request)

    result = await dispatch(respond)
    assert dispatch.requests == [GUARD, TOOL]
    assert result.isError
    error = result.structuredContent["error"]
    assert error["code"] == "transport_timeout" and error["outcome_unknown"]


async def test_cancelling_lookup_cancels_dispatch(dispatch):
    started = asyncio.Event()

    async def respond(request):
        started.set()
        await asyncio.Event().wait()

    async with asyncio.timeout(2):
        task = asyncio.create_task(dispatch(respond))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert dispatch.requests == [GUARD]


async def test_failed_lookup_still_requires_authenticated_acp_admission(dispatch, monkeypatch):
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", True)

    async def respond(request):
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["X-Orchestra-Session-Id"] == "test-session"
        assert request.headers["X-Orchestra-Mcp-Proof"] == "test-proof"
        assert request.headers[m.ACP_MCP_TOKEN_HEADER] == "test-registration"
        if request.url.path == GUARD[1]:
            return httpx.Response(403, json={})
        return httpx.Response(200, json={"ok": False})

    result = await dispatch(respond)
    assert dispatch.requests == [GUARD, ACP]
    assert result.isError and result.structuredContent["error"]["code"] == "acp_mcp_turn_refused"


async def test_warning_binds_per_call_and_resets_after_lookup_failure_and_turn_change(dispatch):
    turns = iter(["a", None, "a", "a", "b", "b"])

    async def respond(request):
        if request.method == "GET":
            turn = next(turns)
            if turn is None:
                return httpx.Response(403, json={})
            return httpx.Response(200, json={"turn": turn, "warn_streak": 2})
        return httpx.Response(200, json={"ok": True})

    results = [await dispatch(respond) for _ in range(6)]
    assert dispatch.requests == [GUARD, TOOL] * 6
    assert all(r.structuredContent == results[0].structuredContent for r in results)
    assert [i for i, r in enumerate(results) if m.mcp_guard_hint("") in r.content[-1].text] == [3, 5]
