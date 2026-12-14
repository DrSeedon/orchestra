"""V-1511. Real SQLite, scoped MCP and HTTP, no live transports."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, mcp_stdio, message_deliveries, pipeline, timers
from app.events import MessageProvenance
from app.routes import sessions, timers as timer_routes
from app.session import AgentSession
from app.session_state import AgentStatus

ADDRESS = {"recipient": "example", "scope": "/scope"}
ALARM = {**ADDRESS, "body": "check", "delay_seconds": 60}
TOOLS = {"set_timer", "list_timers", "cancel_timer"}


@pytest.fixture
def store():
    db.init_db()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    app = FastAPI()
    app.include_router(timer_routes.router)
    with TestClient(app) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
async def test_compact_timer_catalog_by_role(monkeypatch, role):
    m = mcp_stdio
    monkeypatch.setattr(m, "ROLE", role)
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    catalog = {tool.name: tool for tool in await m.mcp.list_tools()}
    deferred = catalog["orchestra_tool_call"].description.split("Deferred: ")[1].rstrip(".").split(", ")
    if role in {"orchestrator", "sub-orchestrator"}:
        assert TOOLS <= catalog.keys()
        assert TOOLS.isdisjoint(deferred)
        schema = catalog["set_timer"].inputSchema
        assert "idempotency_key" in schema["required"]
        assert schema["properties"]["cancel_on_owner_reply"]["default"] is False
    else:
        assert TOOLS.isdisjoint(catalog)
        assert TOOLS <= set(deferred)
        described = await m.mcp.call_tool("orchestra_tool_describe", {"tool": "set_timer"})
        assert "idempotency_key" in described.structuredContent["result"]["inputSchema"]["required"]
    if role == "worker":
        assert set(catalog) == {
            "send_message", "search_logs", "bg_create", "bg_list", "bg_cancel",
            "worker_wip", "get_log_context", "list_agents", "get_worker_logs",
            "send_file", "send_files", "task_create", "task_update", "task_get",
            "skill_get", "orchestra_tool_describe", "orchestra_tool_call",
        }


@pytest.mark.asyncio
async def test_mcp_requires_key_and_forwards_opt_in(monkeypatch):
    api = AsyncMock(return_value={"id": "ok"})
    monkeypatch.setattr(mcp_stdio, "_api", api)
    for args in ({}, {"idempotency_key": "  "}):
        result = await mcp_stdio.mcp.call_tool("set_timer", {"body": "hi", "delay_seconds": 1, **args})
        assert result.isError
    api.assert_not_awaited()
    await mcp_stdio.set_timer("hi", " retry ", delay_seconds=1, cancel_on_owner_reply=True)
    data = api.await_args.kwargs["json"]
    assert data["idempotency_key"] == "retry"
    assert data["cancel_on_owner_reply"] is True


@pytest.mark.parametrize("extra", [{}, {"idempotency_key": " \t"}, {"idempotency_key": None}])
def test_key_is_mandatory(client, extra):
    response = client.post("/api/timers", json={**ALARM, **extra})
    assert 400 <= response.status_code < 500 and "idempotency_key" in response.text
    with pytest.raises(ValueError, match="idempotency_key"):
        timers.set_timer(**ALARM, **extra)
    assert timers.list_timers() == []


def test_cap_is_per_address_after_deduplication(client):
    def post(key, **overrides):
        return client.post("/api/timers", json={**ALARM, "idempotency_key": key, **overrides})

    first = post(" key ", cancel_on_owner_reply=True).json()
    assert first["cancel_on_owner_reply"] == 1 and first["idempotency_key"] == "key"
    for i in range(7):
        assert post(str(i)).status_code == 200
    assert post("key").json() == first
    ninth = post("extra")
    assert ninth.status_code in {400, 409} and "8" in ninth.text and "follow_up" in ninth.text
    assert post("key", scope="/other").status_code == post("key", recipient="other").status_code == 200
    assert timers.cancel_timer(first["id"])
    assert post("extra").status_code == 200
    assert post("key").json()["state"] == "cancelled"


def test_competing_creates_cannot_overrun_cap(store):
    def create(key):
        try:
            return timers.set_timer(**ALARM, idempotency_key=key)["id"]
        except timers.TimerPolicyError as exc:
            assert "8" in str(exc)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(create, ["shared"] * 4))) == 1
        results = list(pool.map(create, map(str, range(10))))
    assert results.count(None) == 3
    assert len(timers.list_timers()) == 8


@pytest.mark.parametrize("name,model,status,allowed", [
    ("example", "gpt-6-luna", "idle", False),
    ("example-cron", "hub-gpt-6-luna", "idle", False),
    ("example-cron", "gpt-6-luna", "archived", False),
    ("example-cron", "gpt-6-luna", "idle", True),
])
def test_schedules_require_local_luna_cron_session(client, name, model, status, allowed):
    with db._conn() as c:
        c.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,created_at)
                     VALUES ('cron',?,'/scope','/scope',?,?,CURRENT_TIMESTAMP)""", (name, model, status))
    body = {**ADDRESS, "recipient": name, "kind": "schedule", "interval_seconds": 60,
            "body": "refresh", "idempotency_key": "refresh"}
    response = client.post("/api/timers", json=body)
    if allowed:
        assert response.status_code == 200
        assert client.post("/api/timers", json=body).json() == response.json()
    else:
        assert response.status_code in {400, 403} and "gpt-6-luna" in response.text
    assert client.post("/api/timers", json={**body, "scope": "/other"}).status_code in {400, 403}


def test_additive_migration_preserves_existing_timers(store):
    row = timers.set_timer(**ALARM, idempotency_key="old")
    with db._conn() as c:
        c.execute("ALTER TABLE timers DROP COLUMN cancel_on_owner_reply")
        c.execute("UPDATE timers SET idempotency_key=NULL")
    db.init_db()
    db.init_db()
    assert timers.list_timers() == [{**row, "idempotency_key": None, "cancel_on_owner_reply": 0}]
    with db._conn() as c:
        info = next(r for r in c.execute("PRAGMA table_info(timers)") if r["name"] == "cancel_on_owner_reply")
        assert (info["type"], info["notnull"], info["dflt_value"]) == ("INTEGER", 1, "0")


@pytest.fixture
def session(store, monkeypatch):
    s = AgentSession(id="one", name="example", cwd="/scope", scope="/scope",
                     model="gpt-6-luna", backend_type="codex", is_orchestrator=True)
    s._compacting = True  # Real send acceptance, without starting a provider.
    monkeypatch.setattr(s, "_log", lambda *a, **k: None)
    timers.set_timer(**ALARM, idempotency_key="default")
    timers.set_timer(**ALARM, idempotency_key="waiting", cancel_on_owner_reply=True)
    timers.set_timer(**{**ALARM, "scope": "/other"}, idempotency_key="foreign", cancel_on_owner_reply=True)
    return s


def assert_only_waiting_cancelled():
    rows = {r["idempotency_key"]: r for r in timers.list_timers()}
    assert rows["default"]["state"] == rows["foreign"]["state"] == "active"
    assert rows["waiting"]["state"] == "cancelled"
    assert rows["waiting"]["cancelled_reason"] == "cancelled_by_owner_reply"


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_dashboard_owner_send(session, monkeypatch, queued):
    app = FastAPI()
    app.include_router(sessions.router)
    session.status = AgentStatus.RUNNING
    async def send(sid, text, **kwargs):
        assert sid == session.id
        return await session.send(text, **kwargs)
    manager = SimpleNamespace(ensure_loaded=AsyncMock(return_value=session), send=send,
                              sessions={session.id: session})
    monkeypatch.setattr(sessions, "manager", manager)
    monkeypatch.setattr("app.auth.validate_session", lambda cookie: cookie == "owner")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 cookies={"session": "owner"}) as client:
        result = await client.post("/api/sessions/example/send", json={
            "message": "answered", "scope": session.scope, "channel": "dashboard", "after_turn": queued,
        })
    assert result.status_code == 200, result.text
    assert result.json().get("queued", False) == queued
    assert_only_waiting_cancelled()


@pytest.mark.asyncio
async def test_telegram_owner_reply_off_loop_and_no_replay(session, monkeypatch):
    original = timers.cancel_for_owner_reply
    def check_worker_thread(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return original(*args, **kwargs)
    monkeypatch.setattr(timers, "cancel_for_owner_reply", check_worker_thread)
    for origin, subtype in (("agent", "direct_message"), ("agent", "telegram"), ("user", "bridge"),
                            ("platform", "timer"), ("user", "mailbox"), ("unknown", "dashboard")):
        await session.send("not a reply", provenance=MessageProvenance(origin, ("user",), subtype))
    assert all(r["state"] == "active" for r in timers.list_timers())
    from app import tg_bridge

    reply = MessageProvenance("user", ("user",), "telegram")

    async def send(sid, text, *, provenance):
        assert sid == session.id and provenance == reply
        await session.send(text, provenance=provenance)

    monkeypatch.setattr(tg_bridge, "_manager", SimpleNamespace(send=send))
    monkeypatch.setattr("app.main.mutating_admission_open", lambda: True)
    await tg_bridge._flush_batch(session.id, [(None, "owner", None)])
    assert_only_waiting_cancelled()
    timers.set_timer(**ALARM, idempotency_key="later", cancel_on_owner_reply=True)
    await session.send("owner", provenance=reply, chat_text="")
    assert timers.list_timers()[-1]["state"] == "active"


@pytest.mark.asyncio
async def test_duplicate_durable_owner_receipt_cannot_cancel_later_alarm(session):
    payload = dict(delivery_id=str(uuid4()), source_principal="owner", source_scope=session.scope,
                   target_session_id=session.id, target_name=session.name, target_scope=session.scope,
                   target_generation="one", message="answer", rendered_message="answer", wake=False,
                   provenance=MessageProvenance("user", ("user",), "direct_message"))
    await message_deliveries.accept_message_delivery(**payload)
    assert_only_waiting_cancelled()
    timers.set_timer(**ALARM, idempotency_key="later", cancel_on_owner_reply=True)
    await message_deliveries.accept_message_delivery(**payload)
    assert timers.list_timers()[-1]["state"] == "active"


def test_self_timer_contract_delivery():
    for role in ("orchestrator", "sub-orchestrator"):
        prompt = pipeline.build_system_prompt("default", role)
        assert prompt.count("Self-Timer Contract") == 1
        assert all(term in prompt for term in ("set_timer", "idempotency_key", "cancel_on_owner_reply",
                                                "WAITING_QUOTA", "bg_jobs", "merge_worker", "NO-OP"))
    assert "Self-Timer Contract" not in pipeline.build_system_prompt("default", "worker")
    for path in ("modules/orchestration.md", "providers/antigravity.md", "skills/vps-deploy.md"):
        text = pipeline.prompt_path("default", path).read_text()
        assert "set_timer" in text and 'bg_create(type="timer"' not in text
