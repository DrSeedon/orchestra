"""A submitted wake can fail after consuming a signal or performing tool calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import background_turns, bg_jobs, db, message_deliveries as deliveries
from app.events import AgentEvent, MessageProvenance
from app.session import AgentSession, AgentStatus
from tests.test_cron_drain_delivery_v1074 import cron, dispatch, fire, receipt


@pytest.fixture
def worker(cron, monkeypatch):
    target = cron.session
    parent = AgentSession(id="parent-id", name="parent", cwd=target.scope, scope=target.scope,
                          role="orchestrator")
    db.save_session(parent._to_db_dict())
    s = AgentSession(id=target.id, name=target.name, cwd=target.scope, scope=target.scope,
                     task_id=target.task_id, branch=target.branch, backend_type="codex",
                     model="gpt-6-luna", parent_id=parent.id, parent_name=parent.name)
    db.save_session(s._to_db_dict())
    monkeypatch.setattr(bg_jobs, "bg_manager", cron.bg)
    s._persist = Mock()
    s._log = Mock()
    s._hibernate.schedule = Mock()
    s._turns.fire_auto_report = Mock()
    s._spawn_bg = lambda coro: coro.close()
    s._submit_db_write = Mock()
    submit = target.send.side_effect

    async def start(message, *, delivery, provenance):
        s._start_turn_state(input_provenance=provenance)
        s._active_delivery_context = delivery
        await submit(message, delivery=delivery, provenance=provenance)

    target.send.side_effect = start
    return s


def finish(s, **overrides):
    s._handle_event(AgentEvent("text", "partial private response"))
    s._handle_event(AgentEvent("turn_end", metadata={
        "ok": False, "stop_reason": "process_exit_-2", "model_error": "server_error",
        "event_id": "fixture-turn", "errors": ["server_error"], **overrides,
    }))


def notices():
    with db._conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM message_deliveries WHERE origin='platform'")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cron_command", "cron"])
async def test_submitted_wake_fails_after_partial_output(cron, worker, kind):
    raw = "MATCH private signal\n" + "x" * 4100
    cron.communicate.return_value = (raw.encode(), b"")
    source = await fire(cron, kind)
    await dispatch(cron)
    original = receipt(source)
    assert original["state"] == "SUBMITTED"
    finish(worker)
    assert worker.status == (AgentStatus.WAITING if kind == "cron_command" else AgentStatus.IDLE)
    assert worker._server_error_retries == 0
    worker._turns.fire_auto_report.assert_not_called()
    notice, = notices()
    assert notice["target_session_id"] == worker.parent_id
    assert notice["state"] == "QUEUED"
    assert source in notice["message"] and kind in notice["message"]
    assert "server_error" in notice["message"]
    assert "fixture-cron" in notice["message"] and worker.id in notice["message"]
    assert "private signal" not in str(notice) and "partial private response" not in str(notice)
    assert background_turns.read_failed_cron_source(worker.parent_id, source) == original["message"]
    assert background_turns.read_failed_cron_source("other", source) is None
    assert receipt(source) == original
    assert len(cron.started) == 1
    assert cron.spawn.await_count == int(kind == "cron_command")
    db.bg_update_output("fixture-cron", "later result")
    assert background_turns.read_failed_cron_source(worker.parent_id, source) == original["message"]


@pytest.mark.asyncio
async def test_real_worker_send_and_single_shot_terminal(cron, worker):
    from tests.test_session import _quota_decision

    with db._conn() as conn:
        conn.execute("UPDATE bg_jobs SET type='run' WHERE id='fixture-cron'")
    worker._admission_service = AsyncMock(return_value=_quota_decision(model=worker.model))
    worker._prompt_injected = True
    worker._notify_scope_running = AsyncMock()
    worker._apply_pending_identity_restart = AsyncMock()
    worker._apply_manifest_effort = AsyncMock()

    async def events():
        yield AgentEvent("text", "partial private response")
        yield AgentEvent("turn_end", metadata={
            "event_id": "once", "ok": False, "model_error": "server_error",
            "stop_reason": "process_exit_-2", "errors": ["server_error"],
        })

    backend = SimpleNamespace(send=AsyncMock(), active_turn_id="once", events=events)
    worker._backend = backend
    worker._ensure_backend = AsyncMock(return_value=backend)
    cron.manager.sessions[worker.id] = worker
    cron.manager.ensure_loaded_by_id.return_value = worker
    await cron.bg._trigger("fixture-cron", "done", worker.name, worker.scope, "private output")
    await worker._listen_task
    assert db.bg_get_job("fixture-cron")["status"] == "triggered"
    assert worker.status == AgentStatus.IDLE
    assert worker._server_error_retries == 0
    backend.send.assert_awaited_once()
    worker._turns.fire_auto_report.assert_not_called()
    notice, = notices()
    assert "bgjob:v1:fixture-cron:completed" in notice["message"]
    assert "private output" not in str(notice)


@pytest.mark.asyncio
async def test_mailbox_receipt_and_distinct_occurrences(cron, worker):
    from datetime import timedelta
    from app import mailbox

    first = await fire(cron)
    second = await fire(cron, slot=cron.slot + timedelta(minutes=1))
    for source in (first, second):
        deliveries.prepare_message_delivery(source)
        assert deliveries.hold_message_delivery_for_turn_end(source)

    async def submit_batch(text, *, provenance, batch_inputs, **options):
        assert provenance.subtype == "mailbox"
        worker._start_turn_state(input_provenance=provenance, batch_inputs=batch_inputs)
        return ("turn", "fixture-turn", False)

    worker.send = submit_batch
    await worker._turns._deliver_mailbox(None)
    assert mailbox.pending(worker.name, worker.scope) == []
    finish(worker)
    finish(worker)
    assert len(notices()) == 2
    for source in (first, second):
        assert receipt(source)["state"] == "SUBMITTED"
        assert sum(source in n["message"] for n in notices()) == 1
    assert cron.spawn.await_count == 2


@pytest.mark.asyncio
async def test_durable_notice_survives_drain_then_quota_and_duplicate_terminal(cron, worker):
    from app.quota_gate import QuotaGateError
    from tests.test_quota_wait_queue import _decision

    source = await fire(cron)
    await dispatch(cron)
    cron.manager.begin_drain()
    finish(worker)
    notice, = notices()
    key = notice["delivery_id"]
    parent = SimpleNamespace(**db.get_session(worker.parent_id))
    parent.send = AsyncMock(side_effect=QuotaGateError(_decision(20)))
    cron.manager.sessions[parent.id] = parent
    await deliveries.run_target_message_deliveries(parent.id, cron.manager)
    assert receipt(key)["state"] == "QUEUED"
    parent.send.assert_not_awaited()
    cron.manager.end_drain()
    await deliveries.recover_message_deliveries()
    await deliveries.run_target_message_deliveries(parent.id, cron.manager)
    assert receipt(key)["state"] == "WAITING_QUOTA"
    assert receipt(key)["user_log_id"] is None
    ctx = cron.session.send.await_args.kwargs["delivery"]
    background_turns.escalate(worker, ctx.provenance, source, "different-boot")
    assert len(notices()) == 1
    assert receipt(key)["state"] == "WAITING_QUOTA"
    assert receipt(source)["state"] == "SUBMITTED"
    assert len(cron.started) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["other_scope", "archived", "self", "missing", "no_parent"])
async def test_no_fallback_to_unrelated_session(cron, worker, change):
    source = await fire(cron)
    await dispatch(cron)
    worker.last_task_sender = "unrelated"
    with db._conn() as conn:
        if change == "other_scope":
            conn.execute("UPDATE sessions SET scope='other' WHERE id=?", (worker.parent_id,))
        elif change == "archived":
            db.archive_session(worker.parent_id)
        else:
            worker.parent_id = {"self": worker.id, "missing": "absent", "no_parent": ""}[change]
            if change == "no_parent":
                worker.parent_name = ""
            db.save_session(worker._to_db_dict())
    finish(worker)
    assert not notices() and not worker._server_error_retries
    assert any(c.args[0] == "warning" and source in c.args[1] for c in worker._log.call_args_list)
    assert background_turns.read_failed_cron_source("parent-id", source) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["interrupted", "cancelled", "manual", "success"])
async def test_stop_or_success_never_escalates(cron, worker, reason):
    await fire(cron)
    await dispatch(cron)
    worker._manually_interrupted = reason == "manual"
    finish(worker, ok=reason == "success", stop_reason=reason)
    assert not notices() and not worker._server_error_retries


@pytest.mark.asyncio
async def test_next_generation_and_sender_roles_keep_ordinary_retry(worker):
    job = MessageProvenance("background_task", ("job",), "completed", "job")
    worker._start_turn_state(input_provenance=job)
    finish(worker, ok=True, stop_reason="end_turn")
    for origin in ("agent", "user", "platform"):
        prov = MessageProvenance(origin, ("job",), "cron_command", "job")
        worker._start_turn_state(input_provenance=prov, owner_initiated=origin == "user")
        worker._turn_logs.append("[Cron command matched]")
        finish(worker)
    assert worker._server_error_retries == 3
    assert not notices()


@pytest.mark.asyncio
async def test_parent_receipt_submitted_once_and_cannot_recurse(cron, worker):
    source = await fire(cron)
    await dispatch(cron)
    finish(worker)
    notice, = notices()
    parent = SimpleNamespace(**db.get_session(worker.parent_id))

    async def accept(text, *, delivery, provenance):
        assert provenance.origin == "platform"
        assert provenance.senders == ("Orchestra",)
        assert source in text
        await delivery.before_submit()
        await delivery.mark_submitted("parent-turn")

    parent.send = AsyncMock(side_effect=accept)
    cron.manager.sessions[parent.id] = parent
    await deliveries.recover_message_deliveries()
    await deliveries.run_target_message_deliveries(parent.id, cron.manager)
    await deliveries.recover_message_deliveries()
    await deliveries.run_target_message_deliveries(parent.id, cron.manager)
    parent.send.assert_awaited_once()
    assert receipt(notice["delivery_id"])["state"] == "SUBMITTED"
    worker._start_turn_state(input_provenance=parent.send.await_args.kwargs["provenance"])
    finish(worker)
    assert len(notices()) == 1 and not worker._server_error_retries
    worker._turns.fire_auto_report.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["task_id", "scope"])
async def test_generation_change_rejects_recovery_and_stale_parent_history(cron, worker, change):
    source = await fire(cron)
    await dispatch(cron)
    finish(worker)
    notice, = notices()
    with db._conn() as conn:
        conn.execute(f"UPDATE sessions SET {change}='next' WHERE id=?", (worker.parent_id,))
    parent = SimpleNamespace(**db.get_session(worker.parent_id))
    parent.send = AsyncMock()
    cron.manager.sessions[parent.id] = parent
    await deliveries.run_target_message_deliveries(parent.id, cron.manager)
    parent.send.assert_not_awaited()
    failed = receipt(notice["delivery_id"])
    assert failed["state"] == "FAILED_BEFORE_SUBMIT" and failed["user_log_id"] is None
    assert background_turns.read_failed_cron_source(parent.id, source) is None
    assert receipt(source)["state"] == "SUBMITTED"
    assert len(notices()) == 1


@pytest.mark.asyncio
async def test_transient_local_write_retried_without_replay(cron, worker, monkeypatch):
    import sqlite3

    source = await fire(cron)
    await dispatch(cron)
    accept = deliveries.accept_message_delivery_now
    attempts = []

    def fail_once(**kwargs):
        attempts.append(kwargs["delivery_id"])
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        return accept(**kwargs)

    monkeypatch.setattr(deliveries, "accept_message_delivery_now", fail_once)
    finish(worker, model_error="reader_failure", stop_reason="reader_failure")
    notice, = notices()
    assert attempts == [notice["delivery_id"]] * 2
    assert receipt(source)["state"] == "SUBMITTED"
    assert len(cron.started) == cron.spawn.await_count == 1


@pytest.mark.asyncio
async def test_rate_limit_on_job_and_malformed_sender_do_not_change_other_retries(worker):
    worker._start_turn_state(input_provenance=MessageProvenance(
        "background_task", ("fixture-cron",), "completed", "fixture-cron",
    ))
    worker._handle_event(AgentEvent("error", metadata={"model_error": "rate_limit"}))
    assert worker._rate_limit_retries == 0
    finish(worker, model_error="rate_limit")
    assert len(notices()) == 1
    worker._start_turn_state(input_provenance=MessageProvenance(
        "background_task", ("different",), "cron_command", "fixture-cron",
    ))
    finish(worker)
    assert worker._server_error_retries == 1 and len(notices()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cron", "completed"])
@pytest.mark.parametrize("error", ["server_error", "rate_limit"])
async def test_root_job_keeps_native_continuation(cron, worker, kind, error):
    worker.role = "orchestrator"
    worker.parent_id = worker.parent_name = ""
    db.save_session(worker._to_db_dict())
    assert worker.is_root_orchestrator
    if kind == "cron":
        source = await fire(cron, kind)
        await dispatch(cron)
        original = receipt(source)
    else:
        db.bg_cancel_job("fixture-cron")
        event = cron.bg._terminal_message("one-shot", kind, "fixture result")
        worker._start_turn_state(input_provenance=event.provenance)

    retries = []

    def capture(coro):
        if coro.cr_code in {worker._retry_after_server_error.__code__, worker._rate_limit_retry.__code__}:
            retries.append(coro)
        else:
            coro.close()

    worker._spawn_bg = capture
    worker.SERVER_ERROR_RETRY_DELAY = worker.RATE_LIMIT_DELAY = 0
    worker._disconnect_backend = AsyncMock()
    worker.send = AsyncMock()
    if error == "rate_limit":
        worker._handle_event(AgentEvent("error", metadata={"model_error": error}))
    finish(worker, model_error=error, errors=[error])
    for retry in retries:
        await retry
    assert worker.status == AgentStatus.IDLE and not notices()
    assert len(retries) == 1
    worker.send.assert_awaited_once()
    prov = worker.send.await_args.kwargs["provenance"]
    assert prov.origin == "system" and prov.subtype == f"{error}_retry"
    assert "fixture result" not in worker.send.await_args.args[0]
    if kind == "cron":
        assert receipt(source) == original and len(cron.started) == 1
    cron.spawn.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["held", "steered"])
async def test_parent_notice_mailbox_recovery_cannot_retry_or_escalate(cron, worker, route):
    from app import mailbox

    await fire(cron)
    await dispatch(cron)
    finish(worker)
    notice, = notices()
    key = notice["delivery_id"]
    deliveries.prepare_message_delivery(key)
    if route == "held":
        assert deliveries.hold_message_delivery_for_turn_end(key)
    else:
        deliveries.mark_message_delivery_dispatching(key)
        deliveries.mark_message_delivery_steered(key, "busy-turn")
        assert deliveries.requeue_failed_turn(worker.parent_id, "busy-turn") == 1

    parent = AgentSession(id=worker.parent_id, name=worker.parent_name, cwd=worker.scope,
                          scope=worker.scope, role="orchestrator", backend_type="codex")
    parent._log = Mock()
    parent._persist = Mock()
    parent._hibernate.schedule = Mock()
    parent._turns.fire_auto_report = Mock()
    parent._spawn_bg = worker._spawn_bg
    parent._submit_db_write = Mock()
    copy, = mailbox.pending(parent.name, parent.scope)
    assert copy["provenance"].subtype == "direct_message_recovery"
    assert background_turns.mailbox_input(worker, copy["provenance"]) == copy["provenance"]

    async def submit(text, *, provenance, batch_inputs=(), **options):
        assert provenance.origin == "platform"
        parent._start_turn_state(input_provenance=provenance, batch_inputs=batch_inputs)
        return ("turn", "notice-turn", False)

    parent.send = submit
    await parent._turns._deliver_mailbox(None)
    assert receipt(key)["state"] == "SUBMITTED"
    parent._handle_event(AgentEvent("error", metadata={"model_error": "rate_limit"}))
    assert parent._rate_limit_retries == 0
    finish(parent)
    assert len(notices()) == 1 and parent._server_error_retries == 0
    parent._turns.fire_auto_report.assert_not_called()
