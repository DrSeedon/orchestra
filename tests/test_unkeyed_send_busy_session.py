"""HTTP admission must not wait for a live provider's submission boundary."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import db, deps, mailbox, message_deliveries as deliveries
from app.manager import SessionManager
from app.routes import sessions
from app.session import AgentSession, AgentStatus
from tests.test_antigravity_acp_steer import (
    start_tool_turn, tool_steer_backend as tool_steer_backend, update_tool,
)

pytestmark = pytest.mark.asyncio
URL = "/api/sessions/target/send"
AUTH = {"Authorization": "Bearer synthetic-test"}
HANDOFF = {**AUTH, "X-Orchestra-Kesha-Handoff": "1"}
WORKER = {**AUTH, "X-Orchestra-Kesha-Worker": "1"}


@pytest_asyncio.fixture
async def live(tmp_path, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic-test")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "send.db")
    db.init_db()
    manager = SessionManager()
    monkeypatch.setattr(sessions, "manager", manager)
    monkeypatch.setattr(deps, "manager", manager)
    session = AgentSession(
        id=str(uuid4()), name="target", scope=str(tmp_path), cwd=str(tmp_path),
        model="hub-gemini-4-neon", backend_type="antigravity",
        role="orchestrator", is_orchestrator=True,
    )
    # Exercise the native transport regardless of the host routing configuration.
    session.backend_type = "antigravity"
    session.status = AgentStatus.RUNNING
    manager.sessions[session.id] = session
    db.save_session(session._to_db_dict())
    session._backend = SimpleNamespace(
        cwd=str(tmp_path), active_turn_id="live", send=AsyncMock(), wait_for_submission=AsyncMock(),
    )
    session._ensure_backend = AsyncMock(side_effect=lambda: session._backend)
    api = FastAPI()
    api.include_router(sessions.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api), base_url="http://localhost",
    ) as client:
        yield session, client, {"scope": session.scope, "message": "change direction"}
    await settle_runner(session)
    await session._await_log_futures()


async def settle_runner(session):
    runner = deliveries._target_runner_tasks.get(session.id)
    if runner:
        _, pending = await asyncio.wait([runner], timeout=2)
        assert not pending


def receipts(session):
    with db._conn() as conn:
        return conn.execute(
            "SELECT * FROM message_deliveries WHERE target_session_id=? ORDER BY accept_seq",
            (session.id,),
        ).fetchall()


@pytest.mark.parametrize("runtime", ["antigravity", "codex", "claude"])
async def test_unkeyed_steer_and_followup_return_before_submission(live, runtime):
    session, client, payload = live
    session.backend_type = runtime
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def boundary():
        entered.set()
        await release.wait()

    async def submit(message, *, before_submit=None):
        if runtime != "antigravity":
            await boundary()
        if before_submit:
            await before_submit()
        sent.append(getattr(message, "text", message))

    session._backend.send.side_effect = submit
    session._backend.wait_for_submission.side_effect = boundary
    requests = [asyncio.create_task(client.post(URL, json=payload, headers=AUTH))]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert sessions.manager.get_session_lock(session.id).locked()
        requests.append(asyncio.create_task(client.post(URL, json={**payload, "message": "followup"})))
        done, pending = await asyncio.wait(requests, timeout=.8)
        assert not pending, "HTTP waited on the provider or the manager lock"
        for request in done:
            assert request.result().status_code == 200
            assert request.result().json() == {"ok": True, "parent_name": ""}
        assert len(receipts(session)) == 2
        assert session._backend.send.await_count == 1
    finally:
        release.set()
        await asyncio.gather(*requests)
    await settle_runner(session)
    assert len(sent) == 2 and payload["message"] in sent[0] and "followup" in sent[1]
    assert [(r["origin"], r["state"]) for r in receipts(session)] == [("unknown", "SUBMITTED")] * 2


@pytest.mark.parametrize("keyed", [False, True])
async def test_open_tool_live_steer_once(live, tool_steer_backend, monkeypatch, keyed):
    session, client, payload = live
    if keyed:
        payload["delivery_id"] = str(uuid4())
    owner, backend = tool_steer_backend
    session._backend = backend
    owner.epoch = str(owner.epoch)
    monkeypatch.setattr("app.native_requests.profile_epoch", lambda home: owner.epoch)
    from app.native_requests import bind_session
    backend.app_session_id = session.id
    bind_session(owner, backend.session_id, session.id)
    async with asyncio.timeout(5):
        await start_tool_turn(owner, backend)
        try:
            response = await asyncio.wait_for(client.post(URL, json=payload, headers=HANDOFF), .8)
            assert response.status_code == (202 if keyed else 200)
            await backend._steer_event.wait()
            if keyed:
                repeat = await asyncio.wait_for(client.post(URL, json=payload, headers=HANDOFF), .8)
                assert repeat.status_code == 202
                assert repeat.json()["acceptance"] == "ALREADY_ACCEPTED"
            assert owner.cancels == 0 and len(owner.prompts) == 1
            update_tool(backend, "t1", "completed")
            await owner.step_started.setdefault(1, asyncio.Event()).wait()
            assert owner.cancels == 1 and len(owner.prompts) == 2
            assert json.dumps(owner.prompts[1]).count(payload["message"]) == 1
            owner.step_futures[1].set_result({"stopReason": "end_turn"})
            await backend._task
        finally:
            if not backend._task.done():
                await backend.interrupt()


@pytest.mark.parametrize("worker", [False, True])
async def test_keyed_trusted_handoff_retry_and_scoped_status(live, worker):
    session, client, payload = live
    headers = WORKER if worker else HANDOFF
    if worker:
        session.is_orchestrator = False
        session.role = "worker"
        db.save_session(session._to_db_dict())
        assert (await client.post(URL, json={**payload, "delivery_id": str(uuid4())},
                                  headers=HANDOFF)).status_code == 403
    key = str(uuid4())
    payload["delivery_id"] = key

    async def submit(message, *, before_submit):
        await before_submit()

    session._backend.send.side_effect = submit
    first = await client.post(URL, json=payload, headers=headers)
    assert first.status_code == 202, first.text
    assert first.json()["delivery_id"] == key and first.json()["acceptance"] == "ACCEPTED"
    await settle_runner(session)
    if worker:
        assert db.kv_get(f"kesha_notify:{session.id}") == "1"
        db.kv_delete(f"kesha_notify:{session.id}")
    repeat = await client.post(URL, json=payload, headers=headers)
    assert repeat.status_code == 202 and repeat.json()["acceptance"] == "ALREADY_ACCEPTED"
    assert not db.kv_get(f"kesha_notify:{session.id}")
    assert (await client.post(URL, json={**payload, "message": "other"}, headers=headers)).status_code == 409
    session._backend.send.assert_awaited_once()
    row, = receipts(session)
    assert row["origin"] == "user" and row["source_session_id"] is None
    detail = json.loads(row["origin_detail"])
    assert detail["senders"] == ["kesha"]
    assert detail["subtype"] == ("kesha_worker" if worker else "kesha_handoff")
    assert row["rendered_message"].count("reply_kesha.py") == 1
    url = first.json()["status_url"]
    status = await client.get(url, headers=headers)
    assert status.status_code == 200 and status.json()["delivery_state"] == "SUBMITTED"
    for other in (AUTH, HANDOFF if worker else WORKER):
        assert (await client.get(url, headers=other)).status_code == 403
        assert (await client.post(URL, json=payload, headers=other)).status_code == 403


@pytest.mark.parametrize("headers", [
    AUTH, {**AUTH, "X-Orchestra-Bridge": "1"}, {**HANDOFF, "Authorization": "Bearer invalid"},
    {**HANDOFF, "X-Forwarded-For": "127.0.0.1"}, {**WORKER, "X-Real-IP": "127.0.0.1"},
    {**HANDOFF, "X-Orchestra-Session-Id": "spoof"},
    {**WORKER, "X-Orchestra-MCP-Proof": "spoof"},
])
async def test_keyed_denies_untrusted_callers(live, headers):
    session, client, payload = live
    payload.update(delivery_id=str(uuid4()), channel="kesha")
    response = await client.post(URL, json=payload, headers=headers)
    assert response.status_code == 403 and response.json()["error"]["code"] == "KEYED_AUTH_REQUIRED"
    assert not receipts(session)


async def test_handoff_requires_loopback_and_cannot_claim_a_sender(live):
    session, client, payload = live
    payload["delivery_id"] = str(uuid4())
    assert (await client.post(URL, json={**payload, "sender": "spoof"}, headers=HANDOFF)).status_code == 403
    api = FastAPI()
    api.include_router(sessions.router)
    transport = httpx.ASGITransport(app=api, client=("192.0.2.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as remote:
        assert (await remote.post(URL, json=payload, headers=HANDOFF)).status_code == 403
        assert (await remote.get(f"/api/message-deliveries/{payload['delivery_id']}", headers=WORKER)).status_code == 403
    assert not receipts(session)


async def test_validation_and_explicit_queue(live):
    session, client, payload = live
    assert (await client.post(URL, json={})).status_code == 422
    assert (await client.post("/api/sessions/absent/send", json=payload)).status_code == 404
    assert (await client.post(URL, json={**payload, "sender": "spoof"})).status_code == 403
    assert (await client.post(URL, json={**payload, "delivery_id": "bad"}, headers=HANDOFF)).status_code == 400
    session._handoff_recovery_required = True
    assert (await client.post(URL, json=payload)).status_code == 400
    session._handoff_recovery_required = False
    response = await client.post(URL, json={**payload, "after_turn": True, "channel": "dashboard"})
    assert response.status_code == 200 and response.json()["queued"] is True
    assert response.json()["queue_id"] and response.json()["message"] == payload["message"]
    assert mailbox.pending(session.name, session.scope)
    session._backend.send.assert_not_awaited()
    assert not receipts(session)


@pytest.mark.parametrize("dispatched", [False, True])
async def test_steer_failure_is_visible_durable_and_not_blindly_replayed(live, dispatched):
    session, client, payload = live

    async def fail(message, *, before_submit=None):
        if dispatched and before_submit:
            await before_submit()
        raise RuntimeError("synthetic transport failure")

    session._backend.send.side_effect = fail
    assert (await client.post(URL, json=payload)).status_code == 200
    await settle_runner(session)
    row, = receipts(session)
    assert row["state"] == ("DELIVERY_UNKNOWN" if dispatched else "FAILED_BEFORE_SUBMIT")
    assert payload["message"] in row["rendered_message"]
    assert "synthetic transport failure" in row["error_json"]
    assert any(log["type"] == "warning" and row["delivery_id"] in log["content"]
               for log in db.get_logs(session.id))
    await deliveries.run_target_message_deliveries(session.id)
    session._backend.send.assert_awaited_once()
