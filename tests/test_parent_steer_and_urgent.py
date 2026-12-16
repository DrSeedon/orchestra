"""Top-down and urgent steers through the running session and durable send path."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from app import db, fan_barrier, mailbox, message_deliveries as deliveries
from app.events import MessageProvenance
from app.mcp_proof import issue_mcp_proof
from app.native_requests import bind_session
from app.session_turns import _is_superior_orchestrator_sender
from tests.test_antigravity_acp_steer import (
    start_tool_turn, tool_steer_backend as tool_steer_backend, update_tool,
)
from tests.test_codex_orchestrator_turn_end_hold import (
    _Manager, _session, _steered, tmp_db as tmp_db,
)
from tests.test_message_delivery_receipts_380 import _session_record


def _agent(*names):
    return MessageProvenance("agent", names, "http_send")


def _running_child(runtime):
    session = _session(runtime)
    session.role = "sub-orchestrator"
    session.parent_id, session.parent_name = "id-parent", "parent"
    db.save_session(session._to_db_dict())
    for name, parent in (("root", ""), ("ancestor", "root"), ("parent", "ancestor"),
                         ("peer", "parent"), ("worker", session.name)):
        role = "sub-orchestrator" if parent else "orchestrator"
        row = _session_record(
            session_id=f"id-{name}", name=name, scope=session.scope,
            role="worker" if name == "worker" else role,
        )
        db.save_session({**row, "parent_name": parent})

    async def submit(payload, *, before_submit=None):
        if before_submit:
            await before_submit()

    session._backend.send.side_effect = submit
    return session


@pytest_asyncio.fixture(params=["antigravity", "codex"])
async def child(tmp_db, request):
    return _running_child(request.param)


@pytest.mark.asyncio
async def test_parent_steer_reaches_acp_at_tool_boundary(tmp_db, tool_steer_backend, monkeypatch):
    session = _running_child("antigravity")
    owner, backend = tool_steer_backend
    # Persisted ACP bindings use text epochs.
    owner.epoch = str(owner.epoch)
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: owner.epoch)
    backend.app_session_id = session.id
    bind_session(owner, backend.session_id, session.id)
    session._backend = backend
    session._ensure_backend = AsyncMock(return_value=backend)
    async with asyncio.timeout(5):
        await start_tool_turn(owner, backend)
        await session.send("waiting report", provenance=_agent("worker"))
        sending = asyncio.create_task(session.send("STOP", provenance=_agent("parent")))
        await backend._steer_event.wait()
        assert owner.cancels == 0
        update_tool(backend, "t1", "completed")
        await sending
        assert owner.cancels == 1
        assert len(owner.prompts) == 2
        prompt = owner.prompts[1]["prompt"][-1]["text"]
        assert prompt.index("waiting report") < prompt.index("STOP")
        owner.step_futures[1].set_result({"stopReason": "end_turn"})
        await backend._task
        assert mailbox.count_turn_end_holds(session.name, session.scope) == 0


@pytest.mark.asyncio
async def test_parent_steers_and_flushes_only_eligible_reports(child):
    hold = child._turns.turn_end_hold
    parent = _agent("parent")
    assert hold(parent) == (None, "")
    await child.send("first directive", provenance=parent)
    assert "first directive" in _steered(child)[0]

    for sender in ("worker", "peer"):
        assert hold(_agent(sender)) == ("hold", "")
    cron = MessageProvenance("background_task", ("parent",), "cron")
    assert hold(cron, message_kind="urgent") == ("hold", "")
    mailbox.enqueue(child.name, child.scope, "job", "cron result", provenance=MessageProvenance(
        "background_task", ("job",), "codex_turn_end_hold", orig_subtype="cron",
    ))
    assert hold(parent) == (None, "")
    await child.send("worker report", provenance=_agent("worker"))
    assert hold(parent) == ("flush", "parent steer")
    await child.send("second directive", provenance=parent)
    first, report, second = _steered(child)
    assert "worker report" in report and "second directive" in second
    assert "cron result" not in first + report + second
    assert mailbox.count_steerable_turn_end_holds(child.name, child.scope) == 0
    assert mailbox.count_turn_end_holds(child.name, child.scope) == 1


@pytest.mark.asyncio
async def test_ancestry_is_scoped_and_requires_a_child(child):
    hold = child._turns.turn_end_hold
    for sender in ("Orchestra-orchestrator", "ancestor", "root"):
        assert hold(_agent(sender)) == (None, "")
    assert hold(_agent("worker", "ancestor")) == (None, "")
    child.parent_name = ""
    assert hold(_agent("parent")) == (None, "")  # ID-only link
    db.save_session(_session_record(
        session_id="other", name="other", scope="/other", role="orchestrator",
    ))
    assert hold(_agent("other")) == ("hold", "")
    child.parent_id = ""
    assert hold(_agent("Orchestra-orchestrator")) == ("hold", "")
    assert hold(_agent("worker")) == ("hold", "")


@pytest.mark.asyncio
async def test_unavailable_metadata_preserves_direct_steer(child, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(db, "_conn", unavailable)
    assert not _is_superior_orchestrator_sender(child, _agent("peer"))
    assert child._turns.turn_end_hold(_agent("parent")) == (None, "")
    assert child._turns.turn_end_hold(_agent("worker"), message_kind="urgent") == (None, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("options,kind", [
    ({"kind": "urgent"}, "urgent"),
    ({"kind": "interrupt"}, "interrupt"),
    ({"interrupt": True}, "urgent"),
])
async def test_urgent_mcp_to_keyed_route_and_running_session(child, monkeypatch, options, kind):
    from app import mcp_stdio as m
    from app.routes import sessions as routes

    monkeypatch.setattr(m, "WORKER_NAME", "worker")
    monkeypatch.setattr(m, "SCOPE", child.scope)
    monkeypatch.setattr(routes.manager, "get_by_name", lambda name, scope: child)
    monkeypatch.setattr(routes, "_preflight_or_quota_wait", AsyncMock(return_value=None))
    request = SimpleNamespace(headers={
        "x-orchestra-session-id": "id-worker",
        "x-orchestra-mcp-proof": issue_mcp_proof("id-worker"),
    }, cookies={})
    delivery_id = str(uuid4())

    async def post(payload):
        response = await routes.send_message(child.name, routes.SendRequest(**payload), request)
        assert response.status_code < 300, response.body
        return json.loads(response.body)

    async def api(method, path, **kwargs):
        assert (method, path) == ("POST", f"/api/sessions/{child.name}/send")
        payload = kwargs["json"]
        assert payload["message_kind"] == kind
        if options.get("interrupt"):
            # A direct HTTP caller and MCP retry must share the same receipt.
            await post({**payload, "message_kind": "", "interrupt": True})
        return await post(payload)

    monkeypatch.setattr(m, "_api", api)
    worker = _agent("worker")
    assert child._turns.turn_end_hold(worker, message_kind=kind) == (None, "")
    await child.send("waiting report", provenance=worker)
    assert child._turns.turn_end_hold(worker, message_kind=kind) == ("flush", f"urgent steer ({kind})")
    fan_barrier.open_fan("fan", child.name, child.scope, ["worker"], 60)
    assert fan_barrier.should_buffer("worker")
    assert not fan_barrier.should_buffer("worker", kind)
    assert not fan_barrier.is_blocker_kind(kind)
    await m.send_message(child.name, "steer now", delivery_id=delivery_id, **options)
    assert deliveries._row(delivery_id)["message_kind"] == kind
    await deliveries.run_target_message_deliveries(child.id, manager=_Manager(child))
    assert deliveries._row(delivery_id)["state"] == "SUBMITTED"
    report, directive = _steered(child)
    assert "waiting report" in report and "steer now" in directive
    assert fan_barrier.should_buffer("worker")


@pytest.mark.asyncio
async def test_compact_root_catalog_with_interrupt(monkeypatch):
    from app import mcp_stdio as m
    from tests.test_mcp_wave37 import _wire_size

    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    tools = await m.mcp.list_tools()
    send = next(tool for tool in tools if tool.name == "send_message")
    assert send.inputSchema["properties"]["interrupt"]["default"] is False
    assert _wire_size(tools) < 16_000
