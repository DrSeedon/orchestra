"""SQLite contention, durable delivery and live session boundaries."""
import asyncio
import json
import threading
import time
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app import db, live_broker, message_deliveries as deliveries, session, session_turns
from app import tg_file_deliveries as files
from app.events import AgentEvent, MessageProvenance
from app.restart_drain import _session_generation
from app.routes import sessions as routes
from app.session import AgentStatus
from tests.test_unkeyed_send_busy_session import URL, live as live, receipts, settle_runner

pytestmark = pytest.mark.asyncio
OWNER = MessageProvenance("user", ("user",), "dashboard")


@asynccontextmanager
async def contention():
    """A real writer that releases independently even on a stalled loop."""
    ready = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def hold():
        with db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            loop.call_soon_threadsafe(ready.set)
            release.wait(1.2)

    gaps = []
    running = True

    async def tick():
        while running:
            start = loop.time()
            await asyncio.sleep(.05)
            gaps.append(loop.time() - start)

    writer = loop.run_in_executor(None, hold)
    await asyncio.wait_for(ready.wait(), 2)
    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    try:
        yield
    finally:
        running = False
        release.set()
        await writer
        await ticker
    assert max(gaps) < .5, gaps


@pytest.mark.parametrize("operation", ["log", "persist"])
async def test_short_attempts_free_database_workers(live, monkeypatch, operation):
    s, _, _ = live
    connect = db._conn
    timeouts = []

    def observe(*args, **kwargs):
        c = connect(*args, **kwargs)
        if threading.current_thread().name.startswith("db"):
            timeouts.append(c.execute("PRAGMA busy_timeout").fetchone()[0])
        return c

    monkeypatch.setattr(db, "_conn", observe)
    async with contention():
        if operation == "log":
            s._log("text", "one")
            await s._await_log_futures()
        else:
            s._persist()
            await s._drain_persist()
    assert timeouts and max(timeouts) <= 250 and len(timeouts) > 1, timeouts
    if operation == "log":
        assert [r["content"] for r in db.get_logs(s.id)] == ["one"]
    else:
        assert not s._persist_dirty


@pytest.mark.parametrize("timeout", [True, False])
async def test_interruption_reports_once_even_on_late_failure(live, monkeypatch, timeout):
    s, _, _ = live
    monkeypatch.setattr(session, "_LOG_FUTURES_DRAIN_BUDGET_S", .01)
    s._turns.report_abnormal_end = Mock()
    tail = s._acp_log_tail = asyncio.get_running_loop().create_future()
    finish = Mock()
    s._after_journal(finish)
    if timeout:
        await s._flush_turn_logs()
        assert not tail.done()
    tail.set_exception(RuntimeError("lost write"))
    await s._flush_turn_logs()
    await s._drain_persist()
    assert s.status == AgentStatus.INTERRUPTED
    finish.assert_not_called()
    s._turns.report_abnormal_end.assert_called_once()


async def stream(s, after_id=0):
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    response = await routes.stream_session_logs(s.name, s.scope, request, after_id=after_id)
    return response.body_iterator


async def frame(events):
    return json.loads((await asyncio.wait_for(anext(events), 3)).removeprefix("data: "))


async def test_sse_poll_off_loop_and_overflow_rechecks_cursor(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(live_broker, "_MAXSIZE", 1)
    broker = live_broker.LiveBroker()
    monkeypatch.setattr(live_broker, "broker", broker)
    original = routes.get_logs_forward

    def slow(*args, **kwargs):
        # WAL readers normally coexist with writers. Force a contended poll.
        with db._conn() as c:
            c.execute("BEGIN IMMEDIATE")
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, "get_logs_forward", slow)
    async with aclosing(await stream(s, 1)) as events:
        assert (await frame(events))["type"] == "__session"
        q, = broker._subs[s.id]
        for n in range(2):
            db.add_log(s.id, datetime.now(timezone.utc), "text", str(n))
            broker.publish(s.id, {"type": "stream", "content": str(n)})
        assert (await frame(events))["content"] == "1"
        async with contention():
            assert (await frame(events))["content"] == "1"
        assert q.dirty_generation > 0
        monkeypatch.setattr(routes, "SSE_HEARTBEAT_SECONDS", .01)
        assert (await frame(events))["type"] == "__heartbeat"


async def test_cancelled_busy_send_still_wakes_on_loop(live, monkeypatch):
    s, client, payload = live
    loop = asyncio.get_running_loop()
    wakes = []
    committed = asyncio.Event()

    def wake(sid):
        wakes.append((sid, asyncio.get_running_loop(), receipts(s)[0]["state"]))

    monkeypatch.setattr(deliveries, "ensure_target_runner", wake)
    monkeypatch.setattr("app.report_holds.ensure_runner", committed.set)
    async with contention():
        send = asyncio.create_task(client.post(URL, json={**payload, "channel": "dashboard"}))
        await asyncio.sleep(.25)
        send.cancel()
        await asyncio.gather(send, return_exceptions=True)
        await asyncio.wait_for(committed.wait(), 4)
    assert send.cancelled()
    assert wakes == [(s.id, loop, "QUEUED")]


@pytest.mark.parametrize("file", [False, True])
async def test_notice_dedup_update_off_loop(live, file):
    s, _, _ = live
    key = str(uuid4())
    table = "tg_file_delivery_failure_notices" if file else "message_delivery_failure_notices"
    notify = files.notify_file_delivery_failure if file else deliveries.notify_message_delivery_failure
    prefix = "file" if file else "message"
    db.add_log(s.id, datetime.now(timezone.utc), "warning", "seen", f"{prefix}-delivery-failed:{key}")
    with db._conn() as c:
        (files if file else deliveries)._ensure_failure_notice_schema(c)
        c.execute(f"INSERT INTO {table} VALUES (?,?,?,'{{}}',?,NULL)", (key, s.id, "target", deliveries._now()))
    async with contention():
        await notify(key)
    with db._conn() as c:
        assert c.execute(f"SELECT delivered_at FROM {table}").fetchone()[0]


async def test_checkpoint_coalescing_fencing_and_pool(live, monkeypatch):
    s, _, _ = live
    writes = []
    original = db.runtime_attachment_upsert

    def observe(*args, **kwargs):
        writes.append(threading.current_thread().name)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "runtime_attachment_upsert", observe)

    def put(ref, phase, seq=0, action="upsert"):
        return s._on_runtime_attachment_change(action, runtime_kind="acp_mux", turn_ref=ref,
                                               phase=phase, payload={"last_seen_seq": seq})

    async with contention():
        future = put("first", "submitting")
        if future is not None:
            await future
    await asyncio.gather(*(put("first", "active", n) for n in range(1, 100)))
    await put("first", "active", 7)
    assert db.runtime_attachment_get(s.id)["payload"]["last_seen_seq"] == 99
    assert len(writes) < 20 and all(name.startswith("db") for name in writes)
    await put("second", "submitting")
    await put("first", "active", 100)
    await put("first", "", action="clear")
    assert db.runtime_attachment_get(s.id)["turn_ref"] == "second"
    await put("second", "", action="clear")
    await put("second", "active", 101)
    assert db.runtime_attachment_get(s.id) is None


@pytest.mark.parametrize("open_tool", [False, True])
async def test_wait_from_queue_time_reconnect_and_settle(live, monkeypatch, open_tool):
    s, client, payload = live
    assert session_turns.TOOL_WAIT_WARNING_SECONDS == 60
    monkeypatch.setattr(session_turns, "TOOL_WAIT_WARNING_SECONDS", .12)
    if open_tool:
        s._handle_event(AgentEvent("tool_use", "private", {
            "tool_use_id": "id", "tool_name": "shell --private", "raw_input": {"argv": ["private"]},
        }))
    entered, release = asyncio.Event(), asyncio.Event()

    async def submit(message, *, before_submit):
        await before_submit()
        entered.set()
        await release.wait()

    s._backend.send.side_effect = submit
    s._backend.interrupt = AsyncMock()
    started = time.time()
    try:
        assert (await client.post(URL, json={**payload, "channel": "dashboard"})).status_code == 200
        await asyncio.wait_for(entered.wait(), 2)
        async with aclosing(await stream(s, 2**31)) as events:
            handshake = await frame(events)
            wait = handshake["pending_tool_wait"]
            assert started <= wait["waiting_since"] <= handshake["server_time"]
            assert wait["tool_count"] == int(open_tool)
            assert "private" not in json.dumps(wait)
            assert wait == s.to_dict()["pending_tool_wait"]
            await asyncio.sleep(.3)
            await s._await_log_futures()
            warning, = [r for r in db.get_logs(s.id) if r["type"] == "warning"]
            assert "private" not in warning["content"]
            s._backend.interrupt.assert_not_called()
            release.set()
            await settle_runner(s)
            assert (await frame(events))["pending_tool_wait"] is None
    finally:
        release.set()


async def test_wait_ignores_after_turn_and_clears_on_finish(live, monkeypatch):
    s, client, payload = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    data = {**payload, "channel": "dashboard"}
    assert (await client.post(URL, json={**data, "after_turn": True})).json()["queued"]
    assert s.to_dict()["pending_tool_wait"] is None
    assert (await client.post(URL, json=data)).status_code == 200
    assert s.to_dict()["pending_tool_wait"]
    s._turns.publish_turn_finished()
    assert s.to_dict()["pending_tool_wait"] is None


def owner_delivery(s, text, generation=None):
    return dict(
        delivery_id=str(uuid4()), source_scope=s.scope, target_session_id=s.id, target_name=s.name,
        target_scope=s.scope, target_generation=generation or _session_generation(s),
        message=text, rendered_message=text, provenance=OWNER,
    )


def accept(s, text, generation=None):
    kwargs = owner_delivery(s, text, generation)
    deliveries.accept_message_delivery_now(**kwargs)
    return kwargs["delivery_id"]


async def test_accept_allows_immediate_custom_manager_dispatch(live):
    s, _, _ = live
    custom = SimpleNamespace(
        sessions={s.id: s},
        send_message_delivery=AsyncMock(wraps=routes.manager.send_message_delivery),
    )

    async def submit(message, *, before_submit):
        await before_submit()

    s._backend.send.side_effect = submit
    await deliveries.accept_message_delivery(**owner_delivery(s, "steer"))
    assert await deliveries.run_target_message_deliveries(s.id, manager=custom)
    await settle_runner(s)
    custom.send_message_delivery.assert_awaited_once()
    s._backend.send.assert_awaited_once()
    assert [row["state"] for row in receipts(s)] == ["SUBMITTED"]


async def test_accept_cancelled_at_commit_wakes_once(live, monkeypatch):
    s, _, _ = live
    run_db = db.run_session_db
    wake = Mock(wraps=deliveries._wake_committed)

    async def cancel_on_commit(operation, **kwargs):
        result = await run_db(operation, **kwargs)
        # The commit task finishes before the shielded caller handles cancellation.
        caller.cancel()
        return result

    monkeypatch.setattr(db, "run_session_db", cancel_on_commit)
    monkeypatch.setattr(deliveries, "_wake_committed", wake)
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda: None)
    caller = asyncio.create_task(deliveries.accept_message_delivery(**owner_delivery(s, "steer")))
    with pytest.raises(asyncio.CancelledError):
        await caller
    wake.assert_called_once()
    assert [row["state"] for row in receipts(s)] == ["QUEUED"]


async def test_target_delivery_lock_is_local_to_each_loop(monkeypatch):
    sid = str(uuid4())
    monkeypatch.setattr(deliveries, "_next_target_delivery", lambda target: None)

    async def contend():
        # Use the same lock lookup as restart_cli. Contention binds it to this loop.
        lock = deliveries._target_delivery_locks.setdefault(sid, asyncio.Lock())
        async with lock:
            runner = asyncio.create_task(deliveries.run_target_message_deliveries(sid))
            await asyncio.sleep(0)
            blocked = not runner.done()
        assert await runner
        assert blocked
        return lock

    first = await asyncio.to_thread(asyncio.run, contend())
    assert await contend() is not first


async def test_owner_batch_is_ordered_and_stops_at_generation_boundary(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    ids = [accept(s, str(i)) for i in range(2)]
    accept(s, "different generation", "stale")
    accept(s, "after")
    generation = (s._turn_gen, s._turn_start_cancel_gen)
    claimed = await deliveries.claim_owner_batch(s, generation)
    assert [row["delivery_id"] for row in claimed] == ids
    assert [r["state"] for r in receipts(s)] == ["PREPARING"] * 2 + ["QUEUED"] * 2
    assert [r["content"] for r in db.get_logs(s.id)] == ["0", "1"]
    s._turn_start_cancel_gen += 1
    assert not await deliveries.claim_owner_batch(s, generation)


async def test_cancelled_dispatch_claim_cannot_resurrect(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    # Complete the synchronous setup receipt's separate report recovery
    # before acquiring the writer (it can itself request a writer lock).
    from app import report_holds
    key = accept(s, "stop")
    await report_holds._recovery_task
    deliveries.prepare_message_delivery(key)
    context = deliveries.MessageDeliveryContext(key, history_user_message="stop", provenance=OWNER)
    async with contention():
        task = asyncio.create_task(context.before_submit())
        await asyncio.sleep(.15)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not context.dispatched
    await context.cancelled_claim
    assert deliveries._row(key)["state"] == "FAILED_BEFORE_SUBMIT"


@pytest.mark.parametrize("fail", [False, True])
async def test_live_batch_acknowledges_each_receipt_once(live, monkeypatch, fail):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    keys = [accept(s, text) for text in ("one", "two")]

    async def submit(message, *, before_submit):
        assert str(message) == "one\n\ntwo"
        await before_submit()
        assert [r["state"] for r in receipts(s)] == ["DISPATCHING"] * 2
        if fail:
            raise OSError("no acknowledgement")

    s._backend.send.side_effect = submit
    if fail:
        with pytest.raises(OSError):
            await deliveries.run_target_message_deliveries(s.id)
    else:
        assert await deliveries.run_target_message_deliveries(s.id)
    s._backend.send.assert_awaited_once()
    rows = receipts(s)
    assert [r["delivery_id"] for r in rows] == keys
    assert [r["state"] for r in rows] == ["DELIVERY_UNKNOWN" if fail else "SUBMITTED"] * 2
    assert len({r["user_log_id"] for r in rows}) == 2
    assert not s._turns.pending_tool_wait


async def test_quota_head_blocks_batch(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    first = accept(s, "first")
    accept(s, "next")
    with db._conn() as c:
        c.execute("UPDATE message_deliveries SET state='WAITING_QUOTA' WHERE delivery_id=?", (first,))
    assert not await deliveries.claim_owner_batch(s, (s._turn_gen, s._turn_start_cancel_gen))
    assert [r["state"] for r in receipts(s)] == ["WAITING_QUOTA", "QUEUED"]


async def test_cancel_tail_retains_prior_owner_wait(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    first = accept(s, "one")
    original = s._turns.pending_tool_wait
    second = accept(s, "two")
    assert deliveries.cancel_message_delivery(second, None)[1] == 200
    assert original and s._turns.pending_tool_wait == original
    assert deliveries.cancel_message_delivery(first, None)[1] == 200
    assert s._turns.pending_tool_wait is None


async def test_checkpoint_error_propagates_and_following_clear_still_runs(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(db, "runtime_attachment_upsert", Mock(side_effect=OSError("disk unavailable")))
    first = db.queue_runtime_attachment(s.id, "upsert", "acp_mux", "turn", "submitting", {})
    second = db.queue_runtime_attachment(s.id, "clear", "acp_mux", "turn", "", {})
    with pytest.raises(OSError, match="disk unavailable"):
        await first
    await second
    assert db.runtime_attachment_get(s.id) is None


async def test_batch_does_not_span_stop_or_dispatch_after_stop(live, monkeypatch):
    s, _, _ = live
    monkeypatch.setattr(deliveries, "ensure_target_runner", lambda sid: None)
    old = accept(s, "before")
    s._last_owner_stop_at = deliveries._now()
    s._turn_start_cancel_gen += 1
    first = accept(s, "after")
    accept(s, "more")
    generation = (s._turn_gen, s._turn_start_cancel_gen)
    assert not await deliveries.claim_owner_batch(s, generation)
    assert deliveries.cancel_message_delivery(old, None)[1] == 200
    deliveries.prepare_message_delivery(first)
    context = deliveries.MessageDeliveryContext(first, history_user_message="after", provenance=OWNER)
    assert await context.coalesce_owner_inputs(s, "after") == "after\n\nmore"
    s._turn_start_cancel_gen += 1
    with pytest.raises(RuntimeError, match="stopped"):
        await context.before_submit()
    assert not context.dispatched
    assert [r["state"] for r in receipts(s)][1:] == ["PREPARING"] * 2


async def test_late_journal_failure_cannot_interrupt_a_new_turn(live):
    s, _, _ = live
    s._turns.report_abnormal_end = Mock()
    tail = s._acp_log_tail = asyncio.get_running_loop().create_future()
    finish = Mock()
    s._after_journal(finish)
    s._turns.bump_turn_gen()
    tail.set_exception(OSError("old turn"))
    tail.exception()
    await asyncio.sleep(0)
    assert s.status == AgentStatus.RUNNING and not s._turn_finished_event.is_set()
    s._turns.report_abnormal_end.assert_not_called()
    finish.assert_not_called()


async def test_direct_steer_timer_survives_tool_changes_until_ack(live, monkeypatch):
    s, _, _ = live
    s._backend.active_tool_turn_id = "live"
    settled = []
    s._backend.on_submission_settled = settled.append
    monkeypatch.setattr(session_turns, "TOOL_WAIT_WARNING_SECONDS", .05)
    await s.send("continue", provenance=OWNER)
    since = s._turns.pending_tool_wait["waiting_since"]
    s._handle_event(AgentEvent("tool_use", "private", {"tool_name": "read", "tool_use_id": "id"}))
    assert s._turns.pending_tool_wait["tool_name"] == "read"
    await asyncio.sleep(.1)
    s._handle_event(AgentEvent("tool_result", "done", {"tool_use_id": "id"}))
    assert s._turns.pending_tool_wait == {"waiting_since": since, "tool_count": 0, "tool_name": None}
    await asyncio.sleep(.1)
    await settled.pop()(True)
    await s._await_log_futures()
    assert len([r for r in db.get_logs(s.id) if r["type"] == "warning"]) == 1
    assert s._turns.pending_tool_wait is None


async def test_deferred_terminal_survives_listener_cancellation_during_mailbox(live, monkeypatch):
    s, _, _ = live
    s.backend_type = "codex"
    s._submit_db_write = Mock()
    s._spawn_bg = lambda coro: coro.close()
    monkeypatch.setattr("app.bg_jobs.bg_manager", SimpleNamespace(has_active_jobs=lambda sid: sid == s.id))
    entered = asyncio.Event()
    release = asyncio.Event()
    settle = s._turns.settle_turn_mailbox

    async def delayed_settlement(event):
        entered.set()
        await release.wait()
        await settle(event)

    async def events():
        yield AgentEvent("turn_end", metadata={
            "event_id": "deferred", "stop_reason": "interrupted", "ok": False,
            "deferred_control": {"turn_control": "interrupt"}, "input_tokens": 60, "output_tokens": 5,
        })

    s._backend.events = events
    s._turns.settle_turn_mailbox = delayed_settlement
    listener = asyncio.create_task(s._turn_event_loop())
    await asyncio.wait_for(entered.wait(), 2)
    listener.cancel()
    release.set()
    await asyncio.wait_for(listener, 2)
    await s._drain_persist()
    assert s.status == AgentStatus.WAITING
    usage = [c for c in s._submit_db_write.call_args_list if c.args[0] is db.turn_usage_add]
    assert [c.kwargs["event_id"] for c in usage] == ["deferred"]
