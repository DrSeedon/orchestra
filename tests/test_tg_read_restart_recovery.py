"""Offline restarts of the primary bridge over a real, isolated SQLite ledger."""
import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import acp_tg_delivery, db, tg_bridge as bridge, tg_read_poll as poll
from app import tg_read_registry as reads, tg_read_sync as sync
from app.tg_bridge import stop_bridge as real_stop
from tests.test_tg_read_registry import DEST, deliver, ledger, log, safe  # noqa: F401
from tests.test_tg_read_sync import _until, dispatcher, helper  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def primary(ledger, monkeypatch):
    from app.deps import manager

    monkeypatch.setattr(manager, "sessions", {})
    monkeypatch.setenv("ORCHESTRA_TG_READ_POLL_CMD", "synthetic-unused")
    monkeypatch.setattr(reads, "_startup_streams", set())
    monkeypatch.setattr(reads, "_started", set())


def restart(monkeypatch):
    monkeypatch.setattr(reads, "_EPOCH", uuid.uuid4().hex)
    monkeypatch.setattr(reads, "_uncertain_topics", set())
    reads.reconcile_startup()


def state(log_id):
    with db._conn() as c:
        return dict(c.execute("SELECT * FROM tg_read_deliveries WHERE source=?",
                              (f"log:{log_id}",)).fetchone())


def apply(latest, watermark):
    target = poll.Target("agent", "/scope", DEST, latest)
    poll._apply([target], {"9": dict(read_inbox_max_id=watermark, top_message=300)})
    with db._conn() as c:
        return poll._cursor(c, target)


async def pending(log_id, *mids, **kwargs):
    delivery = reads.Delivery(DEST, log_id, **kwargs)
    await delivery.begin()
    for mid in mids:
        await delivery.part(SimpleNamespace(message_id=mid), "text")
    return delivery


async def test_upgrade_advanced_stream_unfreezes_only_after_independent_proof(monkeypatch, dispatcher):
    # Construct the previous schema before opening it with the online migration.
    old = db.DB_PATH.with_name("old.db")
    schema = Path(db.__file__).with_name("schema.sql").read_text()
    with db._conn(old) as c:
        c.executescript("\n".join(line for line in schema.splitlines()
                                   if not line.strip().startswith(("owner_epoch ", "attempt_state "))))
        c.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
        c.execute("ATTACH DATABASE ? AS fixture", (str(db.DB_PATH),))
        c.execute("INSERT INTO sessions SELECT * FROM fixture.sessions")
        for i, kind in [(10, "text"), (20, "text"), (21, "status"), (30, "text"), (31, "status")]:
            c.execute("INSERT INTO logs(id,session_id,ts,type,content) VALUES(?,'s','',?,?)",
                      (i, kind, "turn ended" if kind == "status" else "answer"))
        c.execute("INSERT INTO tg_read_streams VALUES('s',-77,9,31)")
        c.execute("INSERT INTO tg_read_state VALUES(-77,9,100,0)")
        c.execute("INSERT INTO tg_read_inbox VALUES('s',-77,9,19,10,100,300)")
        c.execute("""INSERT INTO tg_read_deliveries(session_id,chat_id,topic_id,source,
                     log_id,ack_id,before_msg_id) VALUES('s',-77,9,'log:20',20,20,100)""")
    monkeypatch.setattr(db, "DB_PATH", old)
    db.init_db()
    db.init_db()
    await deliver(10, 100)
    await deliver(30, 110)
    await (await pending(31, 111, ack_id=30)).finish()
    assert safe(30) == 0 and apply(30, 110) == 10
    reads.reconcile_startup()
    reads.reconcile_startup()
    assert reads.read_state(-77, 9) == (100, 0)
    assert not dispatcher.calls()
    assert safe(20) == 0 and safe(30) == 111
    assert apply(20, 111) == 10
    assert apply(30, 111) == 30
    sync.submit("s", "agent", -77, 9, 30)
    await _until(lambda: reads.read_state(-77, 9)[0] == 111)
    assert [call["read_max_id"] for call in dispatcher.calls()] == [111]
    assert state(20)["attempt_state"] == "interrupted" and not state(20)["complete"]
    assert state(20)["generation"] == 1 and state(20)["last_msg_id"] == 0


async def test_known_parts_keep_group_order_and_cannot_confirm_answer(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    prior = log("text", "prior")
    await deliver(prior, 100)
    old = log("text", "interrupted")
    await pending(old, 103, 116)
    newer = log("text", "later")
    await deliver(newer, 110)
    await reads.checkpoint(DEST, newer)
    restart(monkeypatch)
    assert safe(old) == 100  # 116 would also cover the newer 110
    assert safe(newer) == 116
    assert apply(newer, 115) == prior
    assert apply(old, 116) == prior
    assert apply(newer, 116) == newer
    reads.save_state(-77, 9, marked_id=116)
    assert state(old)["covered"] == 1 and state(old)["complete"] == 0
    assert safe(newer) == 0


async def test_only_interrupted_text_and_terminal_do_not_prove_a_read(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    old = log("text", "interrupted")
    await pending(old)
    status = log("status", "turn ended")
    await (await pending(status, 104, ack_id=old)).finish()
    restart(monkeypatch)
    assert safe(old) == 104
    with db._conn() as c:
        assert not poll._registered(c, poll.Target("agent", "/scope", DEST, old), 0)
    assert apply(old, 104) == 0
    later = log("text", "later")
    await deliver(later, 110)
    assert apply(later, 110) == later


async def test_interrupted_terminal_and_bound_input_preserve_receipt_floor(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    prompt = log("user_message", "input", provenance=bridge.MessageProvenance("user", ("user",)))
    await pending(prompt)
    answer = log("text", "response")
    await deliver(answer, 110)
    end = log("status", "turn ended")
    anchor = await pending(end, ack_id=answer)
    await anchor.part(SimpleNamespace(message_id=111), "anchor")
    restart(monkeypatch)
    assert safe(prompt) == 0 and safe(answer) == 111
    assert apply(answer, 110) == 0
    assert apply(answer, 111) == answer


async def test_startup_tail_before_begin_only_once_and_not_inside_holes(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    missed = log("text", "shutdown before begin")
    end = log("status", "turn ended")
    restart(monkeypatch)
    await reads.checkpoint(DEST, end, recover=True)
    assert state(missed)["attempt_state"] == "interrupted"
    assert safe(missed) == 0 and apply(missed, 200) == 0
    later = log("text", "later")
    await deliver(later, 201)
    assert safe(later) == 201 and apply(later, 201) == later
    await reads.checkpoint(DEST, later)
    hole = log("text", "unexplained")
    reads.reconcile_startup()
    await reads.checkpoint(DEST, hole, recover=True)
    after = log("text", "after hole")
    await deliver(after, 203)
    restart(monkeypatch)
    assert state(hole)["attempt_state"] == "gap"
    assert safe(after) == 201 and apply(after, 203) == later


async def test_startup_does_not_infer_a_skip_before_registered_text(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    gap = log("text", "unregistered before known delivery")
    later = log("text", "later")
    await deliver(later, 110)
    restart(monkeypatch)
    await reads.checkpoint(DEST, later, recover=True)
    assert state(gap)["attempt_state"] == "gap"
    assert safe(later) == 0 and apply(later, 110) == 0


async def test_bounded_startup_tail_does_not_swallow_overflow(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    monkeypatch.setattr(reads, "_MAX_WINDOW", 2)
    for _ in range(3):
        last = log("text", "missed")
    restart(monkeypatch)
    await reads.checkpoint(DEST, last, recover=True)
    later = log("text", "later")
    await deliver(later, 111)
    restart(monkeypatch)
    assert safe(later) == 0
    assert apply(later, 111) == apply(later, 111) == 0
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM tg_read_deliveries WHERE source LIKE 'gap:%'").fetchone()[0] == 1


async def test_current_multipart_deferred_replay_and_stale_generation(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    answer = log("text", "open")
    stale = await pending(answer, 101)
    restart(monkeypatch)
    current = await pending(answer, 102)
    future = asyncio.get_running_loop().create_future()
    await current.part(future, "document")
    await current.finish()
    later = log("text", "later")
    await deliver(later, 107)
    await stale.part(SimpleNamespace(message_id=109), "text")
    await stale.finish()
    reads.reconcile_startup()
    await reads.checkpoint(DEST, later, recover=True)
    await reads.checkpoint(DEST, later, recover=True)
    assert state(answer)["attempt_state"] == "open" and state(answer)["generation"] == 2
    assert safe(later) == 0 and apply(later, 107) == 0
    future.set_result(SimpleNamespace(message_id=108))
    await asyncio.gather(*reads._tasks)
    assert safe(answer) == 0 and safe(later) == 109
    assert apply(later, 108) == 0 and apply(later, 109) == later


@pytest.mark.parametrize("bad", [None, SimpleNamespace(message_id=True),
                                 SimpleNamespace(message_id=106, message_thread_id=8)])
async def test_explicit_failure_survives_restart(monkeypatch, bad):
    await reads.checkpoint(DEST, 0, recover=True)
    answer = log("text", "failed multipart")
    delivery = await pending(answer, 101)
    await delivery.part(bad, "document")
    await delivery.finish()
    later = log("text", "later")
    await deliver(later, 107)
    await reads.checkpoint(DEST, later)
    restart(monkeypatch)
    assert state(answer)["attempt_state"] == "failed"
    assert safe(later) == 0 and apply(later, 110) == 0
    await deliver(answer, 111)
    assert safe(later) == 111 and apply(later, 111) == later


async def test_registration_error_is_not_a_skipped_tail(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    missed = log("text", "failed registration")
    with monkeypatch.context() as patch:
        patch.setattr(reads, "_start_log", lambda *args: 1 / 0)
        await pending(missed)
    restart(monkeypatch)
    await reads.checkpoint(DEST, missed, recover=True)
    later = log("text", "later")
    await deliver(later, 110)
    assert safe(later) == 0 and apply(later, 110) == 0


@pytest.mark.parametrize("case", ["general", "mirror", "ambiguous", "acp", "foreign", "bad-range"])
async def test_only_valid_primary_stream_attempts_are_retired(monkeypatch, case):
    await reads.checkpoint(DEST, 0, recover=True)
    answer = log("text", "attempt")
    await pending(answer)
    if case == "general":
        bridge.config["topics"]["agent"] = 1
    elif case == "mirror":
        bridge.config["mirrors"] = {"copy": dict(chat_id=-77, topic_id=9)}
    elif case == "ambiguous":
        bridge.config["topics"]["other"] = 9
    elif case == "acp":
        acp_tg_delivery.start(*DEST)
    elif case == "foreign":
        with db._conn() as c:
            c.execute("UPDATE tg_read_deliveries SET session_id='other'")
    else:
        with db._conn() as c:
            c.execute("UPDATE tg_read_deliveries SET last_msg_id=105")
    restart(monkeypatch)
    later = log("text", "later")
    await deliver(later, 110)
    assert state(answer)["attempt_state"] == "open"
    assert safe(later) == 0 and apply(later, 110) == 0


async def test_unbound_fence_still_stops_both_directions(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    await pending(log("text", "open"))
    direct = reads.direct("agent", -77, 9)
    await direct.begin()
    await direct.part(SimpleNamespace(message_id=105), "direct")
    await direct.finish()
    later = log("text", "later")
    await deliver(later, 110)
    restart(monkeypatch)
    assert safe(later) == 0 and apply(later, 110) == 0


async def test_shutdown_drains_ready_observer_and_bounds_stalled_one(monkeypatch):
    monkeypatch.setattr(bridge, "bot", AsyncMock())
    await reads.checkpoint(DEST, 0, recover=True)
    futures = []
    for _ in range(2):
        delivery = await pending(log("text", "queued"))
        future = asyncio.get_running_loop().create_future()
        await delivery.part(future, "text")
        await delivery.finish()
        futures.append(future)
    futures[0].set_result(SimpleNamespace(message_id=101))
    await asyncio.wait_for(real_stop(), 2)
    assert not reads._tasks and not futures[1].cancelled()
    futures[1].set_result(None)
    assert state(1)["complete"] == 1 and state(1)["last_msg_id"] == 101
    assert safe() == 0 and state(delivery.log_id)["attempt_state"] == "open"
    restart(monkeypatch)
    later = log("text", "later")
    await deliver(later, 105)
    assert apply(later, 105) == later and safe(later) == 105


@pytest.mark.parametrize("stalled", [False, True])
async def test_real_stream_shutdown_stops_after_current_send(monkeypatch, stalled):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def transport(*args, **kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(message_id=100)

    bot = AsyncMock()
    bot.send_message.side_effect = transport
    monkeypatch.setattr(bridge, "bot", bot)
    monkeypatch.setattr(bridge, "_schedule_topic_status", lambda *args: None)
    first, second = log("text", "first"), log("text", "second")
    batches = iter(([], db.get_logs("s")))
    monkeypatch.setattr(db, "get_logs", lambda *args, **kwargs: next(batches))
    task = bridge._ensure_stream("agent", 9)
    await asyncio.wait_for(entered.wait(), 2)
    shutdown = asyncio.create_task(real_stop())
    if not stalled:
        asyncio.get_running_loop().call_soon(release.set)
    await asyncio.wait_for(shutdown, 2)
    assert task.done() and bot.send_message.await_count == 1
    assert not bridge._active_read_streams and not bridge._draining_streams
    assert state(first)["attempt_state"] == ("open" if stalled else "sealed")
    restart(monkeypatch)
    await reads.checkpoint(DEST, second, recover=True)
    assert state(second)["attempt_state"] == "interrupted"
    assert apply(second, 100) == (0 if stalled else first)
    later = log("text", "later")
    await deliver(later, 110)
    assert safe(later) == 110 and apply(later, 110) == later


async def test_current_owner_excluded_even_before_first_reconciliation():
    await reads.checkpoint(DEST, 0, recover=True)
    first = log("text", "in flight")
    active = await pending(first, 101)
    later = log("text", "later")
    await deliver(later, 105)
    await reads.startup()
    await reads.checkpoint(DEST, later, recover=True)
    assert safe(later) == 0 and apply(later, 105) == 0
    await active.part(SimpleNamespace(message_id=108), "document")
    await active.finish()
    assert safe(later) == 108 and apply(later, 108) == later


async def test_late_replay_rechecks_skipped_row_without_reversing_published_cursor(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    skipped = log("text", "skipped")
    restart(monkeypatch)
    await reads.checkpoint(DEST, skipped, recover=True)
    confirmed = log("text", "independent")
    await deliver(confirmed, 105)
    assert apply(confirmed, 105) == confirmed
    reads.save_state(-77, 9, marked_id=105)
    retry = await pending(skipped, 110)
    newest = log("text", "newest")
    await deliver(newest, 108)
    assert apply(newest, 109) == confirmed and safe(newest) == 0
    await retry.finish()
    assert apply(newest, 109) == confirmed
    assert safe(confirmed) == 0 and safe(newest) == 110
    assert apply(newest, 110) == newest


async def test_cancelled_transport_retains_known_splits(monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    first = log("text", "split")

    async def cancel_after_split(*args, on_split, **kwargs):
        on_split(SimpleNamespace(message_id=108))
        raise asyncio.CancelledError

    monkeypatch.setattr(bridge, "_tg_send_safe", cancel_after_split)
    with pytest.raises(asyncio.CancelledError):
        await bridge._primary_send(reads.Delivery(DEST, first), "text", cancel_after_split)
    await reads.drain_observers()
    restart(monkeypatch)
    assert state(first)["attempt_state"] == "interrupted" and safe(first) == 108
    later = log("text", "later")
    await deliver(later, 105)
    assert apply(later, 107) == 0 and apply(later, 108) == later
