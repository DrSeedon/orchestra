import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import approvals, db, deps, mailbox, outbox, timers
from app.backend_codex import CodexBackend, CodexProtocolError, CodexSubmissionRejectedError
from app.events import AgentEvent, MessageProvenance
from app.manager import SessionManager
from app.routes.inbox import EventCreate, enqueue_event
from app.routes.sessions import _enqueue_for_busy_session
from app.session import AgentSession, AgentStatus, DeliveryDeferred


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "delivery.db")
    db.init_db()


async def heartbeat():
    clock = asyncio.get_running_loop().time
    previous = clock()
    for _ in range(12):
        await asyncio.sleep(0.02)
        assert clock() - previous < 0.5
        previous = clock()


@pytest.mark.asyncio
async def test_empty_dispatch_stays_read_only_then_contended_claims_are_unique(store, monkeypatch):
    original = db._conn
    attempts = []
    loop_thread = threading.get_ident()

    def traced_connection():
        connection = original()
        timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]

        def trace(sql):
            if sql == "BEGIN IMMEDIATE":
                attempts.append((threading.get_ident(), timeout))

        connection.set_trace_callback(trace)
        return connection

    monkeypatch.setattr(db, "_conn", traced_connection)
    monkeypatch.setattr(outbox, "_send", AsyncMock())
    with original() as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        writer.execute("BEGIN IMMEDIATE")
        empty = asyncio.gather(outbox.dispatch_outbox(), timers.tick_timers(), approvals.sweep_expired_approvals())
        await heartbeat()
        assert empty.done() and empty.result() == [0, 0, 0]
        assert not attempts
        writer.rollback()
        row = outbox.enqueue("sender", "/scope", "dashboard", "worker", "message")
        writer.execute("BEGIN IMMEDIATE")
        dispatch = asyncio.gather(outbox.dispatch_outbox(), outbox.dispatch_outbox())
        await heartbeat()
        assert not dispatch.done() and not outbox._send.called
        assert len(attempts) >= 2
        assert all(thread != loop_thread and timeout <= 100 for thread, timeout in attempts)
        writer.rollback()
        assert sorted(await asyncio.wait_for(dispatch, 3)) == [0, 1]
        assert writer.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert writer.execute("SELECT id FROM outbox_said_ledger").fetchone()[0] == row["id"]
    outbox._send.assert_awaited_once()
    assert outbox.list_messages()[0]["attempts"] == 1


def test_stale_finish_cannot_overwrite_a_recovered_lease(store):
    outbox.enqueue("sender", "/scope", "dashboard", "worker", "message")
    now = time.time() + 1
    stale = outbox._claim(now)
    recovered = outbox._claim(now + 61)
    assert recovered["id"] == stale["id"] and recovered["attempts"] == 2
    outbox._finish(stale, now + 62, ("failed", "late failure"))
    outbox._finish(stale, now + 62)
    assert outbox.list_messages()[0]["state"] == "dispatching"
    with db._conn() as connection:
        assert not connection.execute("SELECT 1 FROM outbox_said_ledger").fetchone()
    outbox._finish(recovered, now + 63)
    assert outbox.list_messages()[0]["state"] == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_contended_finish_never_repeats_transport(store, monkeypatch, fail):
    outbox.enqueue("sender", "/scope", "dashboard", "worker", "message")
    entered = asyncio.Event()
    with db._conn() as writer:
        async def send(row, manager):
            writer.execute("BEGIN IMMEDIATE")
            entered.set()
            if fail:
                raise RuntimeError("synthetic transport error")

        monkeypatch.setattr(outbox, "_send", AsyncMock(side_effect=send))
        task = asyncio.create_task(outbox.dispatch_outbox(now=time.time() + 1))
        await asyncio.wait_for(entered.wait(), 3)
        await heartbeat()
        assert not task.done()
        writer.rollback()
        assert await asyncio.wait_for(task, 3) == int(not fail)
    outbox._send.assert_awaited_once()
    assert outbox.list_messages()[0]["state"] == ("pending" if fail else "sent")


@pytest.mark.asyncio
async def test_inbox_route_waits_off_loop_and_keeps_idempotency(store, monkeypatch):
    monkeypatch.setattr("app.routes.inbox.actor", lambda request: None)
    monkeypatch.setattr(mailbox, "wake_recipient", AsyncMock())
    body = EventCreate(recipient="worker", scope="/scope", body="wake", idempotency_key="same")
    with db._conn() as writer:
        writer.execute("BEGIN IMMEDIATE")
        requests = asyncio.gather(enqueue_event(body, None), enqueue_event(body, None))
        await heartbeat()
        assert not requests.done() and not mailbox.wake_recipient.called
        writer.rollback()
    results = await asyncio.wait_for(requests, 3)
    assert results[0]["id"] == results[1]["id"]
    assert sorted(result["deduplicated"] for result in results) == [False, True]
    assert len(mailbox.pending("worker", "/scope")) == 1


@pytest.fixture
def session(store, tmp_path):
    target = AgentSession(id="recipient", name="recipient", scope="/scope", cwd=str(tmp_path),
                          backend_type="codex", model="gpt-6-luna")
    target.status = AgentStatus.IDLE
    target._persist = MagicMock()
    target._log = MagicMock()
    target._hibernate.schedule = MagicMock()
    target._turns.report_abnormal_end = MagicMock()
    target._wake_durable_message_deliveries = MagicMock()
    target._notify_scope_running = AsyncMock()
    target._attach_pending_facts = lambda message: (message, [])
    backend = CodexBackend(model=target.model, cwd=target.cwd)
    backend._thread_id = "thread"
    backend._proc = SimpleNamespace(returncode=None)
    backend._reload_stale_managed_config_before_turn = AsyncMock()
    backend._request = AsyncMock(return_value={"turn": {"id": "new"}})
    backend.disconnect = AsyncMock()
    target._backend = backend
    return target


AGENT = MessageProvenance("agent", ("peer",), "direct_message")


@pytest.mark.asyncio
async def test_cancel_during_claim_returns_committed_rows(store, monkeypatch):
    original = mailbox.claim
    row_id = mailbox.enqueue("target", "/scope", "peer", "body", provenance=AGENT)
    committed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def pause_after_commit(*args):
        rows = original(*args)
        loop.call_soon_threadsafe(committed.set)
        assert release.wait(3)
        return rows

    monkeypatch.setattr(mailbox, "claim", pause_after_commit)
    task = asyncio.create_task(mailbox.claim_async("target", "/scope"))
    await asyncio.wait_for(committed.wait(), 3)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [row["id"] for row in original("target", "/scope")] == [row_id]


@pytest.mark.asyncio
async def test_busy_enqueue_notices_turn_end_during_contention(session):
    session.status = AgentStatus.RUNNING
    session._turns._deliver_mailbox_when_free = AsyncMock()
    request = SimpleNamespace(scope=session.scope, sender="peer", message="later")
    with db._conn() as writer:
        writer.execute("BEGIN IMMEDIATE")
        enqueue = asyncio.create_task(_enqueue_for_busy_session(session, session.name, request, AGENT))
        await heartbeat()
        assert not enqueue.done()
        writer.rollback()
        session.status = AgentStatus.IDLE
    queued = await asyncio.wait_for(enqueue, 3)
    await asyncio.gather(*session._background_tasks)
    session._turns._deliver_mailbox_when_free.assert_awaited_once()
    assert mailbox.pending(session.name, session.scope)[0]["id"] == queued


@pytest.mark.asyncio
async def test_turn_cleanup_waits_for_inflight_steer_receipt(session):
    receipt = mailbox.enqueue(
        session.name, session.scope, "peer", "steered",
        provenance=MessageProvenance("agent", ("peer",), "codex_steer_backup_pending", "turn"),
    )
    with db._conn() as writer:
        writer.execute("BEGIN IMMEDIATE")
        promote = asyncio.create_task(session._turns.write_turn_mailbox(mailbox.mark_codex_steer_submitted, receipt))
        await heartbeat()
        assert not promote.done()
        event = AgentEvent("turn_end", metadata={"event_id": "turn", "ok": True})
        settle = asyncio.create_task(session._turns.settle_turn_mailbox(event))
        await asyncio.sleep(0)
        writer.rollback()
    await asyncio.wait_for(asyncio.gather(promote, settle), 3)
    assert not mailbox.pending(session.name, session.scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [None, "other"])
async def test_exact_refusal_only_clears_the_rejected_turn(session, replacement):
    backend = session._backend
    backend._active_turn_id = "stale"

    async def refused(method, params):
        assert params["expectedTurnId"] == "stale"
        if replacement:
            backend._active_turn_id = replacement
        raise CodexProtocolError(method, {"code": -32600, "message": "no active turn to steer"})

    backend._request.side_effect = refused
    with pytest.raises(CodexSubmissionRejectedError):
        await backend.send("refused")
    assert backend.active_turn_id == replacement
    backend._request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_idle_codex_retires_stale_transport_and_next_input_starts_turn(session, interrupt):
    stale = session._backend
    stale._active_turn_id = "stale"
    if interrupt:
        await session.interrupt()
    else:
        session.status = AgentStatus.RUNNING
        stale._notifications.put_nowait({"method": "_detached"})
        await session._turn_event_loop()
        session._turns.report_abnormal_end.assert_called_once_with("event stream ended without turn end")
    assert session.status == AgentStatus.IDLE and session._backend is None
    stale.disconnect.assert_awaited_once()
    fresh = CodexBackend(model=session.model, cwd=session.cwd)
    fresh._thread_id = "thread"
    fresh._proc = SimpleNamespace(returncode=None)
    fresh._reload_stale_managed_config_before_turn = AsyncMock()
    fresh._request = AsyncMock(return_value={"turn": {"id": "new"}})
    session._backend = fresh
    session._ensure_backend = AsyncMock(return_value=fresh)
    session._turn_event_loop = AsyncMock()
    assert await session.send("next", provenance=AGENT) == ("turn", "new", False)
    assert [call.args[0] for call in fresh._request.await_args_list] == ["turn/start"]
    await session._listen_task


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_end", ["exited", "transport_error"])
async def test_codex_abnormal_stream_end_clears_native_turn(session, stream_end):
    backend = session._backend
    backend._active_turn_id = "stale"
    del backend.disconnect  # Use the real disconnect/finalizer instead of the fixture mock.
    backend._proc.terminate = MagicMock()
    backend._proc.wait = AsyncMock(return_value=1)
    if stream_end == "exited":
        backend._proc.returncode = 1  # events() sees a dead child before iteration
    else:
        backend._notifications.get = AsyncMock(side_effect=ConnectionResetError("lost stream"))
    session.status = AgentStatus.RUNNING

    await session._turn_event_loop()

    assert backend._proc is None
    assert backend.active_turn_id is None
    assert session.status == AgentStatus.IDLE and session._backend is None
    session._turns.report_abnormal_end.assert_called_once_with("event stream ended without turn end")


@pytest.mark.asyncio
async def test_cancelled_codex_listener_never_disposes_the_backend(session):
    backend = session._backend
    backend._active_turn_id = "live"
    backend._notifications.get = AsyncMock(side_effect=asyncio.CancelledError)
    session.status = AgentStatus.RUNNING

    await session._turn_event_loop()

    backend.disconnect.assert_not_called()
    assert session._backend is backend and backend.active_turn_id == "live"
    session._turns.report_abnormal_end.assert_not_called()


@pytest.mark.asyncio
async def test_superseded_codex_listener_keeps_new_turn_on_same_backend(session):
    backend = session._backend
    backend._active_turn_id = "old"
    session.status = AgentStatus.RUNNING

    async def next_notification():
        session._turns.bump_turn_gen()
        backend._active_turn_id = "new"
        raise ConnectionResetError("old stream ended")

    backend._notifications.get = next_notification
    await session._turn_event_loop()

    backend.disconnect.assert_not_called()
    assert session.status == AgentStatus.RUNNING and session._backend is backend
    assert backend.active_turn_id == "new"
    session._turns.report_abnormal_end.assert_not_called()


@pytest.mark.asyncio
async def test_escalation_keeps_claim_through_real_manager_and_session(session, monkeypatch):
    manager = SessionManager()
    manager.sessions[session.id] = session
    manager._auto_switch_before_delivery = AsyncMock()
    monkeypatch.setattr(deps, "manager", manager)
    session._ensure_backend = AsyncMock(return_value=session._backend)
    session._turn_event_loop = AsyncMock()
    original = session.send
    attempts = []

    async def send(message, **options):
        attempts.append(message)
        assert options["require_submit"] and not mailbox.claim(session.name, session.scope)
        if len(attempts) == 1:
            raise RuntimeError("failed before submission")
        return await original(message, **options)

    session.send = send
    ids = [mailbox.enqueue(session.name, session.scope, "peer", body, provenance=AGENT)
           for body in ("one", "two")]
    await session._turns._deliver_mailbox(mailbox.claim(session.name, session.scope))
    assert len(attempts) == 2 and attempts[1].event_id == f"mailbox:{ids[0]}:{ids[-1]}"
    assert str(attempts[1]) == attempts[0]
    assert not mailbox.pending(session.name, session.scope)
    session._backend._request.assert_awaited_once()
    await session._listen_task


@pytest.mark.asyncio
async def test_settling_codex_defers_then_drains_once(session, monkeypatch):
    backend = session._backend
    backend._events_active = True
    with pytest.raises(DeliveryDeferred, match="Codex turn is settling"):
        await backend.send("not accepted")
    monkeypatch.setattr(deps.manager, "send", AsyncMock())
    session._ensure_backend = AsyncMock(return_value=backend)
    session._turn_event_loop = AsyncMock()
    mailbox.enqueue(session.name, session.scope, "peer", "wait", provenance=AGENT)
    await session._turns._deliver_mailbox(mailbox.claim(session.name, session.scope))
    assert mailbox.pending(session.name, session.scope)[0]["claimed_at"] is None
    assert not session._pending_messages and not backend._request.called
    assert not deps.manager.send.called
    waiter, = session._background_tasks
    backend._events_active = False
    await asyncio.wait_for(waiter, 3)
    await session._listen_task
    backend._request.assert_awaited_once()
    assert backend._request.await_args.args[0] == "turn/start"
    assert not mailbox.pending(session.name, session.scope)
