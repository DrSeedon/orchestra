"""Offline completion delivery at the Codex turn boundary."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, Mock
from uuid import uuid5

import pytest

from app import bg_jobs, bg_watchdog, db, message_deliveries
from app.manager import SessionManager
from app.restart_drain import NS_DRAIN, DrainingRefused
from app.session import AgentSession
from app.session_state import DeliveryDeferred

pytestmark = pytest.mark.asyncio
SETTLING = "Codex turn is settling; queue this message"
OUTPUT = "x" * 3200 + "\n128 passed\nALL_OK"


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.db")
    db.init_db()
    session = AgentSession(
        id="sid", name="target", scope=str(tmp_path), cwd=str(tmp_path),
        model="gpt-6.2-sol", backend_type="codex", role="orchestrator", branch="",
    )
    db.save_session(session._to_db_dict())
    now = datetime.now(timezone.utc)
    db.bg_save_job(dict(
        id="job", type="run", config="{}", message="checks", status="active",
        target_session_id=session.id, target_name=session.name, target_scope=session.scope,
        created_by_name=session.name, trigger_at=None, created_at=now.isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(), last_output="",
    ))
    manager = SessionManager()
    manager.sessions[session.id] = session
    manager.send = AsyncMock(wraps=manager.send)
    jobs = bg_jobs.BgJobManager()
    jobs.set_session_manager(manager)
    jobs._report_undelivered_job = AsyncMock()
    monkeypatch.setattr(bg_watchdog, "report_job", AsyncMock())
    monkeypatch.setattr(bg_jobs, "_SETTLING_RETRY_DELAYS", (0, 0), raising=False)
    return jobs, manager, session


async def complete(jobs, manager, session):
    await jobs._trigger("job", "checks", session.name, session.scope, OUTPUT)


async def test_settling_retries_only_the_send_with_one_chat_entry(target, monkeypatch):
    jobs, manager, session = target
    begin = Mock(wraps=bg_watchdog.begin_dispatch)
    monkeypatch.setattr(bg_watchdog, "begin_dispatch", begin)
    accepted = []

    async def send(text):
        row = db.bg_get_job("job")
        assert row["status"] == "triggering" and json.loads(row["config"])["_wake_started"]
        assert row["last_output"] == OUTPUT[-3000:]
        if manager.send.await_count < 3:
            raise DeliveryDeferred(SETTLING)
        accepted.append(text)

    backend = SimpleNamespace(send=send)
    session._backend = backend
    session._ensure_backend = AsyncMock(return_value=backend)
    session._apply_pending_identity_restart = AsyncMock()
    session._apply_manifest_effort = AsyncMock()
    session._notify_scope_running = AsyncMock()
    session._persist = Mock()
    session._turn_event_loop = asyncio.Event().wait
    try:
        await asyncio.gather(complete(*target), complete(*target))
        await asyncio.gather(*tuple(session._log_futures))
        assert db.bg_get_job("job")["status"] == "triggered"
        assert db.bg_get_job("job")["last_output"] == OUTPUT[-3000:]
        begin.assert_called_once_with("job", OUTPUT)
        assert manager.send.await_count == 3
        message = manager.send.await_args.args[1]
        assert accepted == [message.text]
        assert message.text.endswith(OUTPUT[-3000:])
        assert message.event_id == "bgjob:v1:job:completed"
        for attempt in manager.send.await_args_list:
            assert attempt.args == (session.id, message)
            assert attempt.kwargs["origin_key"] == "bg:job:completed"
            assert attempt.kwargs["provenance"] is message.provenance
            assert attempt.kwargs["message_kind"] == "background_task"
        with db._conn() as conn:
            rows = conn.execute("SELECT event_id FROM logs WHERE type='user_message'").fetchall()
        assert [row[0] for row in rows] == [message.event_id]
        jobs._report_undelivered_job.assert_not_awaited()
        bg_watchdog.report_job.assert_not_awaited()
    finally:
        if session._listen_task:
            session._listen_task.cancel()
            await asyncio.gather(session._listen_task, return_exceptions=True)


async def test_drain_on_retry_parks_one_prelogged_receipt(target):
    jobs, manager, session = target
    session.send = AsyncMock(side_effect=[DeliveryDeferred(SETTLING), DrainingRefused()])
    await complete(*target)
    await jobs.restore_from_db()
    assert db.bg_get_job("job")["status"] == "triggered"
    key = str(uuid5(NS_DRAIN, "bg:job:completed"))
    row = message_deliveries._row(key)
    assert row["state"] == "QUEUED" and message_deliveries._is_chat_logged(row)
    assert row["rendered_message"].endswith(OUTPUT[-3000:])
    assert manager.send.await_count == 2
    jobs._report_undelivered_job.assert_not_awaited()


@pytest.mark.parametrize("kind", ["runtime", "other", "cause", "context", "subclass", "exhausted", "lost_ack"])
async def test_only_direct_settling_is_retryable(target, kind):
    jobs, manager, _ = target

    class Wrapped(DeliveryDeferred):
        pass

    error = DeliveryDeferred(SETTLING)
    if kind == "runtime":
        error = RuntimeError(SETTLING)
    elif kind == "other":
        error = DeliveryDeferred("context compaction in progress")
    elif kind == "cause":
        error.__cause__ = TimeoutError()
    elif kind == "context":
        error.__context__ = TimeoutError()
    elif kind == "subclass":
        error = Wrapped(SETTLING)
    manager.send.side_effect = [error, TimeoutError("lost ack")] if kind == "lost_ack" else error
    await complete(*target)
    row = db.bg_get_job("job")
    assert row["status"] == "failed" and row["last_output"] == OUTPUT[-3000:]
    assert manager.send.await_count == {"exhausted": 3, "lost_ack": 2}.get(kind, 1)
    if kind == "lost_ack":
        assert "lost ack" in row["error"]
    jobs._report_undelivered_job.assert_awaited_once()
    bg_watchdog.report_job.assert_awaited_once()


@pytest.mark.parametrize("change", ["removed", "archived", "reassigned"])
async def test_retry_revalidates_target(target, change):
    jobs, manager, session = target

    async def defer(*args, **kwargs):
        if change == "removed":
            manager.ensure_loaded_by_id = AsyncMock(return_value=None)
        elif change == "archived":
            with db._conn() as conn:
                conn.execute("UPDATE sessions SET status='archived' WHERE id=?", (session.id,))
        else:
            session.task_id = "another-task"
        raise DeliveryDeferred(SETTLING)

    manager.send.side_effect = defer
    await complete(*target)
    manager.send.assert_awaited_once()
    row = db.bg_get_job("job")
    assert row["status"] == "failed" and SETTLING not in row["error"]
    jobs._report_undelivered_job.assert_awaited_once()
    bg_watchdog.report_job.assert_awaited_once()


async def test_cancel_during_backoff_leaves_dispatch_for_restart(target, monkeypatch):
    jobs, manager, _ = target
    monkeypatch.setattr(bg_jobs, "_SETTLING_RETRY_DELAYS", (30,), raising=False)
    deferred = asyncio.Event()

    async def defer(*args, **kwargs):
        deferred.set()
        raise DeliveryDeferred(SETTLING)

    manager.send.side_effect = defer
    task = asyncio.create_task(complete(*target))
    await asyncio.wait_for(deferred.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.bg_get_job("job")["status"] == "triggering"
    jobs._report_undelivered_job.assert_not_awaited()
    bg_watchdog.report_job.assert_not_awaited()
    await jobs.restore_from_db()
    row = db.bg_get_job("job")
    assert row["status"] == "failed" and "uncertain" in row["error"]
    assert row["last_output"] == OUTPUT[-3000:]
    manager.send.assert_awaited_once()


async def test_reassignment_while_retry_waits_for_manager_lock(target):
    jobs, manager, session = target
    # Hold the real delivery lock across the retry's initial target lookup.
    manager.send.side_effect = [DeliveryDeferred(SETTLING), DEFAULT]
    session.send = AsyncMock()
    manager._auto_switch_before_delivery = AsyncMock()
    lock = manager.get_session_lock(session.id)
    waiting = asyncio.Event()

    def get_lock(sid):
        assert sid == session.id
        waiting.set()
        return lock

    manager.get_session_lock = get_lock
    async with lock:
        task = asyncio.create_task(complete(*target))
        task.add_done_callback(lambda _: waiting.set())
        await asyncio.wait_for(waiting.wait(), 2)
        session.task_id = "reassigned"
    await task
    assert manager.send.await_count == 2
    manager._auto_switch_before_delivery.assert_not_awaited()
    session.send.assert_not_awaited()
    assert "TargetTaskChangedError" in db.bg_get_job("job")["error"]
    jobs._report_undelivered_job.assert_awaited_once()


@pytest.mark.parametrize("drain", [False, True])
async def test_reassigned_during_switch_cannot_submit_or_park(target, drain):
    jobs, manager, session = target
    manager.send.side_effect = [DeliveryDeferred(SETTLING), DEFAULT]
    session.send = AsyncMock()

    async def switch(current):
        current.branch = "new-branch"
        if drain:
            raise DrainingRefused()

    manager._auto_switch_before_delivery = switch
    await complete(*target)
    session.send.assert_not_awaited()
    assert message_deliveries._row(str(uuid5(NS_DRAIN, "bg:job:completed"))) is None
    assert "TargetTaskChangedError" in db.bg_get_job("job")["error"]
    jobs._report_undelivered_job.assert_awaited_once()
