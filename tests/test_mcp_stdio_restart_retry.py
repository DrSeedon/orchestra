"""PR-1C: mcp_stdio 3-class safe retry, X-Orchestra-Client-Deadline 504 fence,
KillMode startup self-check, and Chaos 3 real-TCP restart integration test.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import subprocess
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

import app.main as app_main
import app.mcp_stdio as m


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _mock_http(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        m.httpx,
        "AsyncClient",
        lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    )


def _fast_retry_env(monkeypatch, budget_s: float = 10.0) -> list[float]:
    """Use fast zero-delay sleeps while recording exact backoff delays requested."""
    sleeps: list[float] = []
    monkeypatch.setenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", str(budget_s))

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(m.asyncio, "sleep", fake_sleep)
    return sleeps


# ── 1. Budget config, clamping, and backoff + jitter ──────────────────────────


def test_retry_budget_env_default_and_clamping(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert m._restart_retry_budget_seconds() == 60.0

    for raw, expected in [
        ("-5", 0.0),
        ("0", 0.0),
        ("15.5", 15.5),
        ("60", 60.0),
        ("120", 120.0),
        ("999", 120.0),
        ("nan", 60.0),
        ("inf", 60.0),
        ("-inf", 60.0),
        ("not-a-number", 60.0),
        ("", 60.0),
    ]:
        monkeypatch.setenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", raw)
        assert m._restart_retry_budget_seconds() == expected, raw


def test_backoff_exponential_progression_and_4s_cap():
    for _ in range(30):
        d0 = m._retry_backoff_delay_s(0, 60.0)
        d1 = m._retry_backoff_delay_s(1, 60.0)
        d2 = m._retry_backoff_delay_s(2, 60.0)
        d3 = m._retry_backoff_delay_s(3, 60.0)
        d6 = m._retry_backoff_delay_s(6, 60.0)
        assert 0.25 <= d0 <= 0.5
        assert 0.5 <= d1 <= 1.0
        assert 1.0 <= d2 <= 2.0
        assert 2.0 <= d3 <= 4.0
        assert 2.0 <= d6 <= 4.0
        assert m._retry_backoff_delay_s(5, 0.3) <= 0.3


@pytest.mark.asyncio
async def test_zero_budget_disables_retry(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", "0")
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down", request=request)

    _mock_http(monkeypatch, handler)
    with pytest.raises(m.ApiToolError) as caught:
        await m._api("GET", "/api/sessions")
    assert calls == 1
    assert caught.value.code == "connect_error"


# ── 2. Class 1: Pure GET & Proven Pre-Send & Authenticated 503 restart_pending ─


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/antigravity/mcp-turn",
        "/api/mcp/guard-turn",
        "/api/sessions",
        "/api/sessions/w1/wip",
    ],
)
async def test_class1_get_retries_across_connect_and_restart_pending(monkeypatch, path):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    attempts: list[dict[str, str]] = []

    def handler(request: httpx.Request):
        idx = len(attempts)
        attempts.append(dict(request.headers))
        if idx == 0:
            raise httpx.ConnectError("connection refused", request=request)
        if idx == 1:
            raise httpx.ConnectTimeout("connect timed out", request=request)
        if idx == 2:
            raise httpx.PoolTimeout("pool timed out", request=request)
        if idx == 3:
            return httpx.Response(
                503,
                json={
                    "error": {
                        "code": "restart_pending",
                        "message": "restarting",
                        "retryable": True,
                        "outcome_unknown": False,
                    }
                },
            )
        if idx == 4:
            raise httpx.ReadError("reset during restart", request=request)
        return httpx.Response(200, json={"ok": True, "path": path})

    _mock_http(monkeypatch, handler)
    result = await m._api("GET", path, timeout=5)
    assert result == {"ok": True, "path": path}
    assert len(attempts) == 6
    assert len(sleeps) == 5
    # Same X-Request-ID preserved across all retries; valid deadline attached on every attempt.
    req_ids = {h["x-request-id"] for h in attempts}
    assert len(req_ids) == 1
    for h in attempts:
        deadline = float(h["x-orchestra-client-deadline"])
        assert deadline > time.time() - 5.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_failure",
    [
        "connect_error",
        "connect_timeout",
        "pool_timeout",
        "nested_restart_pending",
        "top_level_restart_pending",
    ],
)
async def test_class1_post_retries_safely_on_proven_presend_or_restart_pending(
    monkeypatch, first_failure
):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if calls == 1:
            if first_failure == "connect_error":
                raise httpx.ConnectError("refused", request=request)
            if first_failure == "connect_timeout":
                raise httpx.ConnectTimeout("timeout", request=request)
            if first_failure == "pool_timeout":
                raise httpx.PoolTimeout("pool", request=request)
            if first_failure == "nested_restart_pending":
                return httpx.Response(
                    503,
                    json={
                        "error": {
                            "code": "restart_pending",
                            "outcome_unknown": False,
                            "retryable": True,
                        }
                    },
                )
            return httpx.Response(
                503,
                json={
                    "code": "restart_pending",
                    "outcome_unknown": False,
                    "retryable": True,
                },
            )
        return httpx.Response(200, json={"id": "job-1", "ok": True})

    _mock_http(monkeypatch, handler)
    # Even an unkeyed POST (bg_create) may retry a PROVEN pre-send or pre-handler 503.
    result = await m._api("POST", "/api/bg/jobs", json={"type": "run", "config": {"command": "echo hi"}})
    assert result == {"id": "job-1", "ok": True}
    assert calls == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 422, 429])
@pytest.mark.parametrize(
    ("method", "path", "body", "idem"),
    [
        ("GET", "/api/sessions", None, ""),
        ("POST", "/api/sessions/worker/send", {"delivery_id": "11111111-1111-4111-8111-111111111111", "message": "hi"}, ""),
        ("POST", "/api/tm/tasks", {"title": "t"}, "rk-1"),
        ("POST", "/api/bg/jobs", {"type": "run"}, ""),
    ],
)
async def test_policy_and_auth_4xx_never_retry(monkeypatch, status_code, method, path, body, idem):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    calls = 0

    def handler(_request: httpx.Request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            status_code,
            json={"error": {"code": f"err_{status_code}", "message": "refused"}},
        )

    _mock_http(monkeypatch, handler)
    kwargs = {}
    if body is not None:
        kwargs["json"] = body
    if idem:
        kwargs["idempotency_key"] = idem
    with pytest.raises(m.ApiToolError) as caught:
        await m._api(method, path, **kwargs)
    assert calls == 1
    assert sleeps == []
    assert caught.value.status == status_code


# ── 3. Class 2: Keyed Mutations Replay Identical Key & Payload ───────────────


@pytest.mark.asyncio
async def test_class2_send_message_keyed_retries_identical_delivery_id_across_read_error_and_503(
    monkeypatch,
):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    did = str(uuid.uuid4())
    seen_bodies: list[dict] = []
    seen_req_ids: list[str] = []

    def handler(request: httpx.Request):
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        seen_req_ids.append(request.headers["X-Request-ID"])
        idx = len(seen_bodies) - 1
        if idx == 0:
            raise httpx.ReadError("server killed mid-response", request=request)
        if idx == 1:
            raise httpx.RemoteProtocolError("peer closed without response", request=request)
        if idx == 2:
            return httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "booting"}})
        if idx == 3:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            202,
            json={"ok": True, "delivery_id": did, "delivery_state": "QUEUED", "acceptance": "durable"},
        )

    _mock_http(monkeypatch, handler)
    payload = {"message": "hello", "sender": "orch", "scope": "/scope", "delivery_id": did}
    result = await m._api("POST", "/api/sessions/worker/send", json=payload)
    assert result["delivery_id"] == did
    assert len(seen_bodies) == 5
    assert len(sleeps) == 4
    assert all(b == payload for b in seen_bodies)
    assert len(set(seen_req_ids)) == 1


@pytest.mark.asyncio
async def test_class2_task_create_keyed_retries_identical_request_key(monkeypatch):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    rk = "task-key-abc-123"
    seen_keys: list[str] = []
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request):
        seen_keys.append(request.headers.get("Idempotency-Key", ""))
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        if len(seen_keys) == 1:
            raise httpx.ReadError("reset", request=request)
        if len(seen_keys) == 2:
            return httpx.Response(504, json={"error": {"code": "gateway_timeout", "message": "upstream"}})
        return httpx.Response(200, json={"id": "V-999", "title": "hello"})

    _mock_http(monkeypatch, handler)
    body = {"title": "hello", "scope": "/scope"}
    result = await m._api("POST", "/api/tm/tasks", json=body, request_id=rk, idempotency_key=rk)
    assert result == {"id": "V-999", "title": "hello"}
    assert seen_keys == [rk, rk, rk]
    assert seen_bodies == [body, body, body]
    assert len(sleeps) == 2


@pytest.mark.asyncio
async def test_class2_spawn_and_merge_keyed_retry_rules(monkeypatch):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    did = str(uuid.uuid4())
    op_id = str(uuid.uuid4())
    head = "a" * 40
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if calls % 2 == 1:
            raise httpx.ReadError("mid-flight reset", request=request)
        return httpx.Response(200, json={"ok": True})

    _mock_http(monkeypatch, handler)

    # spawn_worker creation with initial_delivery_id -> Class 2 retries.
    res1 = await m._api("POST", "/api/sessions", json={"name": "w", "initial_delivery_id": did})
    assert res1 == {"ok": True}
    assert calls == 2

    # spawn_worker initial-deliveries with delivery_id -> Class 2 retries.
    res2 = await m._api("POST", "/api/sessions/w/initial-deliveries", json={"delivery_id": did, "task": "go"})
    assert res2 == {"ok": True}
    assert calls == 4

    # merge_worker with BOTH operation_id AND expected_head -> Class 2 retries.
    res3 = await m._api(
        "POST",
        "/api/merge-operations",
        json={"operation_id": op_id, "expected_head": head, "name": "w"},
    )
    assert res3 == {"ok": True}
    assert calls == 6
    assert len(sleeps) == 3

    # merge_worker WITHOUT expected_head -> NOT Class 2 -> NEVER retries post-send ReadError!
    calls_no_head = 0

    def handler_no_head(request: httpx.Request):
        nonlocal calls_no_head
        calls_no_head += 1
        raise httpx.ReadError("mid-flight reset", request=request)

    _mock_http(monkeypatch, handler_no_head)
    with pytest.raises(m.ApiToolError) as caught:
        await m._api("POST", "/api/merge-operations", json={"operation_id": op_id, "name": "w"})
    assert calls_no_head == 1
    assert caught.value.outcome_unknown is True


@pytest.mark.asyncio
async def test_class2_keyed_post_does_not_blindly_retry_read_timeout(monkeypatch):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("still processing", request=request)

    _mock_http(monkeypatch, handler)
    with pytest.raises(m.ApiToolError) as caught:
        await m._api(
            "POST",
            "/api/sessions/worker/send",
            json={"delivery_id": str(uuid.uuid4()), "message": "hi"},
        )
    assert calls == 1
    assert sleeps == []
    assert caught.value.outcome_unknown is True


# ── 4. Class 3: Unkeyed & Multi-Effect Mutations NEVER Auto-Retry Post-Send ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/bg/jobs", {"type": "run", "config": {"command": "echo 1"}}),
        ("DELETE", "/api/sessions/worker-1", None),
        ("POST", "/api/sessions/worker-1/stop", {"scope": "/scope"}),
        ("POST", "/api/system/restart-orchestra", {"reason": "deploy"}),
        ("POST", "/api/tg/send_file", {"path": "/scope/a.png", "event_id": "evt-1"}),
        ("POST", "/api/artifacts/publish", {"path": "/scope/a.html"}),
        ("POST", "/api/sessions/worker-1/send", {"message": "unkeyed-no-delivery-id"}),
        ("PUT", "/api/tm/tasks/V-1", {"title": "edited"}),
    ],
)
@pytest.mark.parametrize(
    "failure_kind",
    [
        "read_error",
        "read_timeout",
        "remote_protocol_error",
        "http_502",
        "http_503_generic",
        "http_503_restart_pending_unknown_true",
        "http_504_generic",
    ],
)
async def test_class3_unkeyed_and_multi_effect_mutations_never_retry_after_send(
    monkeypatch, method, path, body, failure_kind
):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    calls = 0

    def handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if failure_kind == "read_error":
            raise httpx.ReadError("reset after write", request=request)
        if failure_kind == "read_timeout":
            raise httpx.ReadTimeout("timed out waiting", request=request)
        if failure_kind == "remote_protocol_error":
            raise httpx.RemoteProtocolError("truncated", request=request)
        if failure_kind == "http_502":
            return httpx.Response(502, text="bad gateway")
        if failure_kind == "http_503_generic":
            return httpx.Response(503, json={"error": {"code": "overloaded", "message": "busy"}})
        if failure_kind == "http_503_restart_pending_unknown_true":
            return httpx.Response(
                503,
                json={"error": {"code": "restart_pending", "outcome_unknown": True}},
            )
        return httpx.Response(504, json={"error": {"code": "gateway_timeout", "message": "timeout"}})

    _mock_http(monkeypatch, handler)
    kwargs = {"json": body} if body is not None else {}
    with pytest.raises(m.ApiToolError) as caught:
        await m._api(method, path, **kwargs)
    assert calls == 1, f"{method} {path} ({failure_kind}) retried {calls} times!"
    assert sleeps == []
    assert caught.value.outcome_unknown is True
    assert caught.value.retryable is False


# ── 5. X-Orchestra-Client-Deadline 504 Fence in RequestCensusMiddleware ──────


@pytest.mark.asyncio
async def test_request_census_middleware_expired_deadline_fence_returns_504_without_running_handler():
    handler_calls = 0
    probe = FastAPI()
    probe.add_middleware(app_main.RequestCensusMiddleware)

    @probe.post("/api/bg/jobs")
    async def create_job():
        nonlocal handler_calls
        handler_calls += 1
        return {"ok": True}

    @probe.get("/api/ping")
    async def ping():
        nonlocal handler_calls
        handler_calls += 1
        return {"ok": True}

    transport = httpx.ASGITransport(app=probe)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1) Expired deadline -> 504 client_deadline_expired, handler NEVER called!
        expired = str(time.time() - 5.0)
        resp = await client.post(
            "/api/bg/jobs",
            json={"type": "run"},
            headers={"X-Orchestra-Client-Deadline": expired},
        )
        assert resp.status_code == 504
        assert resp.json() == {
            "error": {
                "code": "client_deadline_expired",
                "message": "Request expired while queued before handler execution",
                "retryable": False,
                "outcome_unknown": False,
            }
        }
        assert handler_calls == 0
        assert app_main.inflight_mutating_count() == 0

        # 2) Future deadline -> succeeds normally.
        future = str(time.time() + 30.0)
        ok_resp = await client.post(
            "/api/bg/jobs",
            json={"type": "run"},
            headers={"X-Orchestra-Client-Deadline": future},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"ok": True}
        assert handler_calls == 1

        # 3) Malformed / non-finite / missing headers -> ignored safely.
        for bad_header in [None, "", "not-a-float", "nan", "inf", "-inf"]:
            headers = {} if bad_header is None else {"X-Orchestra-Client-Deadline": bad_header}
            r = await client.get("/api/ping", headers=headers)
            assert r.status_code == 200, f"failed for header={bad_header!r}"
        assert handler_calls == 7


@pytest.mark.asyncio
async def test_api_does_not_retry_504_client_deadline_expired(monkeypatch):
    sleeps = _fast_retry_env(monkeypatch, budget_s=60.0)
    calls = 0

    def handler(_request: httpx.Request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            504,
            json={
                "error": {
                    "code": "client_deadline_expired",
                    "message": "Request expired while queued before handler execution",
                    "retryable": False,
                    "outcome_unknown": False,
                }
            },
        )

    _mock_http(monkeypatch, handler)
    with pytest.raises(m.ApiToolError) as caught:
        await m._api("GET", "/api/sessions")
    assert calls == 1
    assert sleeps == []
    assert caught.value.status == 504
    assert caught.value.code == "client_deadline_expired"
    assert caught.value.outcome_unknown is False
    assert caught.value.retryable is False


# ── 6. Chaos 3: Real Local TCP ASGI Server Restart Mid-Flight ────────────────


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _start_uvicorn(asgi_app, port: int) -> tuple[uvicorn.Server, asyncio.Task]:
    config = uvicorn.Config(
        asgi_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 5.0
    while not server.started:
        if task.done():
            raise RuntimeError(f"uvicorn failed to start: {task.exception()}")
        if time.monotonic() > deadline:
            raise TimeoutError("uvicorn startup timed out")
        await asyncio.sleep(0.02)
    return server, task


async def _stop_uvicorn(server: uvicorn.Server, task: asyncio.Task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=3.0)
    except asyncio.TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_chaos3_real_tcp_server_restart_mid_flight(monkeypatch):
    """Chaos 3: real TCP uvicorn server stops & restarts on same port mid-flight
    while mcp_stdio._api() runs concurrent GET + keyed POST + unkeyed POST + expired fence.
    """
    port = _free_local_port()
    monkeypatch.setattr(m, "ORCHESTRA_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", "15")
    # Keep backoff brisk (0.05s..0.2s) for deterministic fast Chaos 3 runtime in CI.
    monkeypatch.setattr(m, "_RETRY_BASE_DELAY_S", 0.05)
    monkeypatch.setattr(m, "_RETRY_MAX_DELAY_S", 0.2)

    state = {
        "generation": 1,
        "get_hits": 0,
        "keyed_send_hits": 0,
        "keyed_send_deliveries": {},  # delivery_id -> payload (durable across restart)
        "keyed_task_hits": 0,
        "keyed_tasks": {},  # request_key -> payload (durable across restart)
        "unkeyed_bg_hits": 0,
        "expired_handler_hits": 0,
    }
    first_wave_arrived = asyncio.Event()
    kill_triggered = asyncio.Event()

    def build_app(gen: int) -> FastAPI:
        sub = FastAPI()
        sub.add_middleware(app_main.RequestCensusMiddleware)

        @sub.get("/api/sessions")
        async def list_sessions():
            state["get_hits"] += 1
            if gen == 1:
                return JSONResponse(
                    {
                        "error": {
                            "code": "restart_pending",
                            "message": "restarting",
                            "retryable": True,
                            "outcome_unknown": False,
                        }
                    },
                    status_code=503,
                )
            return {"ok": True, "generation": gen, "sessions": ["orch"]}

        @sub.get("/api/antigravity/mcp-turn")
        async def mcp_turn():
            state["get_hits"] += 1
            return {"ok": True, "generation": gen}

        @sub.post("/api/sessions/{name}/send")
        async def send_msg(name: str, request: Request):
            body = await request.json()
            state["keyed_send_hits"] += 1
            did = body["delivery_id"]
            if gen == 1:
                # Commit durably BEFORE socket drop to prove retry dedupes to 0 duplicates!
                state["keyed_send_deliveries"].setdefault(did, body)
                if state["unkeyed_bg_hits"] >= 1:
                    first_wave_arrived.set()
                await kill_triggered.wait()

                async def truncated_body():
                    yield b"{"
                    raise RuntimeError("simulated mid-response TCP drop")

                return StreamingResponse(
                    truncated_body(),
                    status_code=200,
                    headers={"Content-Length": "128"},
                    media_type="application/json",
                )
            state["keyed_send_deliveries"].setdefault(did, body)
            return {
                "ok": True,
                "delivery_id": did,
                "delivery_state": "QUEUED",
                "acceptance": "durable",
                "generation": gen,
            }

        @sub.post("/api/tm/tasks")
        async def create_task(request: Request):
            rk = request.headers.get("Idempotency-Key", "")
            body = await request.json()
            state["keyed_task_hits"] += 1
            if gen == 1:
                return JSONResponse(
                    {
                        "error": {
                            "code": "restart_pending",
                            "message": "restarting",
                            "retryable": True,
                            "outcome_unknown": False,
                        }
                    },
                    status_code=503,
                )
            state["keyed_tasks"].setdefault(rk, body)
            return {"id": "V-1415", "request_key": rk, "generation": gen}

        @sub.post("/api/bg/jobs")
        async def create_bg(request: Request):
            await request.json()
            state["unkeyed_bg_hits"] += 1
            if gen == 1:
                if state["keyed_send_hits"] >= 1:
                    first_wave_arrived.set()
                await kill_triggered.wait()

                async def truncated_bg():
                    yield b"{"
                    raise RuntimeError("simulated mid-response TCP drop on unkeyed POST")

                # Aborts TCP connection mid-response -> client gets real ReadError/RemoteProtocolError;
                # Class 3 MUST NOT auto-retry!
                return StreamingResponse(
                    truncated_bg(),
                    status_code=200,
                    headers={"Content-Length": "128"},
                    media_type="application/json",
                )
            return {"id": "bg-1", "generation": gen}

        @sub.post("/api/expired-probe")
        async def expired_probe():
            state["expired_handler_hits"] += 1
            return {"ok": True}

        return sub

    server1, task1 = await _start_uvicorn(build_app(1), port)
    server2 = None
    task2 = None
    try:
        did = str(uuid.uuid4())
        rk = "chaos3-task-key"

        async def orchestrate_restart():
            await asyncio.wait_for(first_wave_arrived.wait(), timeout=3.0)
            # Trigger mid-flight failure on in-flight handlers, then shut down server 1 completely
            # so subsequent retries hit real TCP ECONNREFUSED (ConnectError) during downtime!
            kill_triggered.set()
            await asyncio.sleep(0.05)
            await _stop_uvicorn(server1, task1)
            # Genuine TCP port-down window (~0.25s) while clients retry across ConnectError.
            await asyncio.sleep(0.25)
            nonlocal server2, task2
            state["generation"] = 2
            server2, task2 = await _start_uvicorn(build_app(2), port)

        restart_task = asyncio.create_task(orchestrate_restart())

        get1_task = asyncio.create_task(m._api("GET", "/api/sessions"))
        get2_task = asyncio.create_task(m._api("GET", "/api/antigravity/mcp-turn"))
        keyed_send_task = asyncio.create_task(
            m._api(
                "POST",
                "/api/sessions/worker/send",
                json={"delivery_id": did, "message": "chaos-msg", "scope": "/scope"},
            )
        )
        keyed_task_task = asyncio.create_task(
            m._api("POST", "/api/tm/tasks", json={"title": "chaos-task"}, request_id=rk, idempotency_key=rk)
        )
        unkeyed_bg_task = asyncio.create_task(
            m._api("POST", "/api/bg/jobs", json={"type": "run", "config": {"command": "echo hi"}})
        )

        # Wait for all concurrent callers + server restart.
        await restart_task
        get1_res = await get1_task
        get2_res = await get2_task
        keyed_send_res = await keyed_send_task
        keyed_task_res = await keyed_task_task

        with pytest.raises(m.ApiToolError) as unkeyed_exc:
            await unkeyed_bg_task

        # 1) 100% GET recovery within budget!
        assert get1_res["ok"] is True
        assert get1_res["generation"] == 2
        assert get2_res["ok"] is True

        # 2) Keyed POSTs recovered with 0 duplicate deliveries!
        assert keyed_send_res["ok"] is True
        assert keyed_send_res["delivery_id"] == did
        assert keyed_send_res["generation"] == 2
        assert list(state["keyed_send_deliveries"].keys()) == [did]
        assert keyed_task_res["id"] == "V-1415"
        assert list(state["keyed_tasks"].keys()) == [rk]

        # 3) Unkeyed Class 3 POST NEVER retried after send (hit server EXACTLY ONCE)!
        assert state["unkeyed_bg_hits"] == 1
        assert unkeyed_exc.value.outcome_unknown is True
        assert unkeyed_exc.value.retryable is False

        # 4) Expired X-Orchestra-Client-Deadline over real TCP returns 504 before handler runs!
        with pytest.raises(m.ApiToolError) as expired_exc:
            await m._api("POST", "/api/expired-probe", json={"x": 1}, client_deadline=time.time() - 10.0)
        assert expired_exc.value.status == 504
        assert expired_exc.value.code == "client_deadline_expired"
        assert expired_exc.value.outcome_unknown is False
        assert state["expired_handler_hits"] == 0
    finally:
        if server2 is not None and task2 is not None:
            await _stop_uvicorn(server2, task2)
        if not task1.done():
            await _stop_uvicorn(server1, task1)


# ── 7. KillMode Startup Self-Check ───────────────────────────────────────────


def test_killmode_startup_self_check_warns_only_on_control_group_without_runner(
    monkeypatch, caplog
):
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="control-group\n", stderr="")

    monkeypatch.setattr(app_main.subprocess, "run", fake_run)

    with caplog.at_level(logging.WARNING, logger="orchestra"):
        res = app_main._check_killmode_bg_run_compatibility(
            env={"INVOCATION_ID": "abc123", "ORCHESTRA_RUNNER_BG_RUN": "0"}
        )
    assert res == "control-group"
    assert len(calls) == 1
    assert any(
        "KillMode=control-group" in rec.message and "ORCHESTRA_RUNNER_BG_RUN=1" in rec.message
        for rec in caplog.records
    )


def test_killmode_startup_self_check_silent_when_process_or_runner_enabled_or_no_systemd(
    monkeypatch, caplog
):
    calls: list[list[str]] = []

    def fake_run_process(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="process\n", stderr="")

    monkeypatch.setattr(app_main.subprocess, "run", fake_run_process)

    # KillMode=process -> silent.
    with caplog.at_level(logging.WARNING, logger="orchestra"):
        assert app_main._check_killmode_bg_run_compatibility(env={"INVOCATION_ID": "inv-1"}) == "process"
    assert caplog.records == []
    assert len(calls) == 1

    # ORCHESTRA_RUNNER_BG_RUN=1 -> silent, skips systemctl entirely.
    with caplog.at_level(logging.WARNING, logger="orchestra"):
        assert (
            app_main._check_killmode_bg_run_compatibility(
                env={"INVOCATION_ID": "inv-1", "ORCHESTRA_RUNNER_BG_RUN": "1"}
            )
            is None
        )
    assert caplog.records == []
    assert len(calls) == 1

    # Missing INVOCATION_ID (not under systemd / tests) -> silent, skips systemctl.
    with caplog.at_level(logging.WARNING, logger="orchestra"):
        assert app_main._check_killmode_bg_run_compatibility(env={}) is None
    assert caplog.records == []
    assert len(calls) == 1

    # Missing systemctl binary or timeout -> never crashes, no warning.
    def fake_missing(*_args, **_kwargs):
        raise FileNotFoundError("systemctl not found")

    monkeypatch.setattr(app_main.subprocess, "run", fake_missing)
    with caplog.at_level(logging.WARNING, logger="orchestra"):
        assert app_main._check_killmode_bg_run_compatibility(env={"INVOCATION_ID": "inv-2"}) is None
    assert caplog.records == []


# ── 8. Compact Tool Schema Budget Preserved ──────────────────────────────────


@pytest.mark.asyncio
async def test_compact_schema_budget_preserved_for_orchestra_orchestrator(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    tools = await m.mcp.list_tools()
    serialized = json.dumps(
        [t.model_dump(by_alias=True, exclude_none=True) for t in tools],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(serialized) <= 18_432, f"Compact schema exceeded 18432 B: {len(serialized)} B"
