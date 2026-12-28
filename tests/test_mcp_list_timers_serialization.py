"""List tools must agree across MCP's structured and text representations."""
import json
import time
from contextlib import closing
from typing import get_args, get_origin, get_type_hints

import httpx
import pytest
from fastapi import FastAPI
from jsonschema import validate
from mcp.types import TextContent

from app import approvals, db, mailbox, mcp_stdio as m, outbox, timers
from app.mcp_proof import issue_mcp_proof
from app.routes import approvals as approval_routes, outbox as outbox_routes, timers as timer_routes
from app.session import AgentSession
from app.tool_output_compactor import ToolResultStore


@pytest.fixture
def api(monkeypatch):
    # conftest redirects db.DB_PATH to a fresh per-test SQLite file.
    db.init_db()
    session = AgentSession(id="test-session", name="example", scope="/example", cwd="/example")
    db.save_session(session._to_db_dict())
    monkeypatch.setattr(m, "SESSION_ID", session.id)
    monkeypatch.setattr(m, "WORKER_NAME", session.name)
    monkeypatch.setattr(m, "SCOPE", session.scope)
    monkeypatch.setattr(m, "_MCP_PROOF", issue_mcp_proof(session.id))
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)
    monkeypatch.setattr(m, "_ACP_MCP_GUARD", False)
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")

    app = FastAPI()
    for router in (timer_routes.router, approval_routes.router, outbox_routes.router):
        app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(m, "ORCHESTRA_URL", "http://test")
    monkeypatch.setattr(m, "_transport_options", lambda path: {"transport": transport})
    with closing(ToolResultStore()) as store:
        monkeypatch.setattr(m, "TOOL_RESULTS", store)
        yield


async def call(name, **args):
    response = await m.mcp.call_tool(name, args)
    assert response.isError is False, response.content
    assert response.structuredContent["error"] is None
    result = response.structuredContent["result"]
    assert len(response.content) == 1
    assert json.loads(response.content[0].text) == result
    assert len(response.content[0].text) <= m.MCP_OUTPUT_MAX_CHARS
    return result


async def check_timers(expected):
    rows = await call("list_timers")
    assert isinstance(rows, list)
    assert len(rows) == len(expected)
    assert {row["id"]: row["state"] for row in rows} == expected


@pytest.mark.asyncio
async def test_timer_lifecycle(api):
    expected = {}
    await check_timers(expected)
    due = time.time() + 3600
    for i in range(3):
        row = await call("set_timer", body="check", idempotency_key=str(i),
                         kind="follow_up", due_at=due + i)
        assert row["state"] == "active" and row["next_due_at"] == due + i
        assert row["id"] not in expected
        expected[row["id"]] = "active"
        await check_timers(expected)

    first, second, _ = expected
    assert await call("cancel_timer", timer_id=first) == {"cancelled": True}
    expected[first] = "cancelled"
    await check_timers(expected)
    assert await timers.tick_timers(now=due + 1) == 1
    assert await timers.tick_timers(now=due + 1) == 0
    expected[second] = "completed"
    await check_timers(expected)
    assert [event["provenance"].ref for event in mailbox.pending(m.WORKER_NAME, m.SCOPE)] == [second]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list_approvals", "outbox_list"])
@pytest.mark.parametrize("count", [0, 1, 2])
async def test_short_lists(api, name, count):
    expected = []
    for i in range(count):
        if name == "list_approvals":
            row = await call("request_approval", action="review", summary=str(i))
        else:
            row = outbox.enqueue(m.WORKER_NAME, m.SCOPE, "dashboard", "example", str(i))
        expected.append(row)
    rows = await call(name)
    assert isinstance(rows, list) and len(rows) == count
    assert {row["id"]: row for row in rows} == {row["id"]: row for row in expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list_timers", "list_approvals", "outbox_list"])
async def test_list_schema_and_oversized_receipt(api, name):
    tool = next(t for t in await m.mcp.list_tools() if t.name == name)
    assert tool.outputSchema is not None
    assert await call(name) == []
    validate({"result": [], "error": None}, tool.outputSchema)

    body = 'é"\\' * (m.MCP_OUTPUT_MAX_CHARS // 3 + 1)
    if name == "list_timers":
        row = timers.set_timer(m.WORKER_NAME, m.SCOPE, body, delay_seconds=60, idempotency_key="large")
    elif name == "list_approvals":
        row = approvals.request_approval(m.WORKER_NAME, m.SCOPE, "review", body)
    else:
        row = outbox.enqueue(m.WORKER_NAME, m.SCOPE, "dashboard", "example", body)
    receipt = await call(name)
    validate({"result": receipt, "error": None}, tool.outputSchema)
    assert receipt["complete"] is False and receipt["next_cursor"] == 0
    assert receipt["total_chars"] > m.MCP_OUTPUT_MAX_CHARS
    page = m.TOOL_RESULTS.read(receipt["result_id"], owner=f"{m.SCOPE}:{m.SESSION_ID}",
                               limit=receipt["total_chars"])
    assert json.loads(page["text"]) == [row]


@pytest.mark.parametrize(("texts", "expected"), [
    ([], []),
    (['{"id": 1}', "plain text"], [{"id": 1}, "plain text"]),
    (['{"id": 1}'], {"id": 1}),
])
def test_unstructured_text_fallback(texts, expected):
    assert m._result_from_content([TextContent(type="text", text=t) for t in texts]) == expected


def test_registered_list_returns_have_an_item_type():
    bare = []
    for tool in m.mcp._tool_manager.list_tools():
        annotation = get_type_hints(tool.fn).get("return")
        if annotation is list or (get_origin(annotation) is list and not get_args(annotation)):
            bare.append(tool.name)
    assert not bare
