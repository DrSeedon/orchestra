"""Offline primary-topic ledger invariants."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import db, tg_bridge as bridge, tg_read_registry as reads
from tests.test_message_delivery_receipts_380 import _session_record

DEST = ("s", -77, 9)


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", "synthetic-disabled-helper")
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_TOPICS", raising=False)
    monkeypatch.setattr(bridge, "config", {"group_id": -77, "topics": {"agent": 9}})
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "synthetic.db")
    db.init_db()
    db.save_session(_session_record(session_id="s", name="agent", scope="/scope", role="orchestrator"))
    return DEST


def log(kind, content, **fields):
    return db.add_log("s", datetime.now(timezone.utc), kind, content, **fields)


def safe(ack=1000):
    return reads.safe_read_max_id(*DEST, ack)


async def deliver(log_id, *ids, dest=DEST):
    delivery = reads.Delivery(dest, log_id)
    await delivery.begin()
    for mid in ids:
        await delivery.part(SimpleNamespace(message_id=mid), "text")
    await delivery.finish()
    return delivery


@pytest.mark.parametrize("topics,allowed", [
    ("  ", True), ("9, 10", True), ("2,12", False), ("9,", False),
    ("9, 1", False), ("x,9", False), ("9,9.0", False), ("9,+10", False),
    ("9,9999999999", False), ("9,0", False),
])
def test_allowlist_is_strict(ledger, monkeypatch, topics, allowed):
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_TOPICS", topics)
    assert reads.eligible_topic(-77, 9) is allowed
    assert bool(reads.primary_topic("agent")) is allowed


def test_binding_and_disabled_path(ledger, monkeypatch):
    for chat, topic in [(0, 9), (33, 9), (-77, 1), (-77, True), (-77, 0), (-77, "9"), (None, 9)]:
        assert not reads.eligible_topic(chat, topic)
    assert reads.primary_topic("agent") == (-77, 9)
    assert reads.primary_topic("child") is None
    bridge.config["topics"]["another"] = 9
    assert reads.primary_topic("agent") is None
    bridge.config["topics"]["another"] = 10
    bridge.config["mirrors"] = {"another": {"chat_id": -77, "topic_id": 9}}
    assert reads.primary_topic("agent") is None
    bridge.config["mirrors"]["another"]["chat_id"] = -88
    assert reads.primary_topic("agent") == (-77, 9)
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", " ")
    assert not reads.eligible_topic(-77, 9)
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_CMD")
    assert reads.primary_topic("agent") is None
    monkeypatch.setattr(db, "_conn", lambda: pytest.fail("disabled registry touched DB"))
    assert safe() == 0


@pytest.mark.asyncio
async def test_schema_upgrade_and_parallel_monotonic_state(ledger):
    with db._conn() as c:
        version = c.execute("PRAGMA user_version").fetchone()[0]
        for table in ("parts", "deliveries", "progress", "streams", "state"):
            c.execute("DROP TABLE tg_read_" + table)
    db.init_db()
    assert reads.read_state(-77, 9) == (0, 0.0)
    assert reads.global_retry_not_before() == 0
    await asyncio.gather(
        db.run_write(reads.save_state, -77, 9, marked_id=90, retry_not_before=5.5),
        db.run_write(reads.save_state, -77, 9, marked_id=45, retry_not_before=20.5),
    )
    reads.save_state(-77, 9, marked_id=1)
    reads.save_state(-77, 10, retry_not_before=32.5)
    db.init_db()
    assert reads.read_state(-77, 9) == (90, 20.5)
    assert reads.read_state(-77, 10) == (0, 32.5)
    assert reads.global_retry_not_before() == 32.5
    with db._conn() as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == version
        assert db.get_session("s")["name"] == "agent"


@pytest.mark.asyncio
async def test_no_interpolated_ids_no_partial_groups_and_sparse_logs(ledger):
    await deliver(3, 695)
    await deliver(41, 700, 704)
    await deliver(42, 703)
    assert safe(2) == 0
    assert safe(41) == 695
    assert safe(42) == 704
    reads.save_state(-77, 9, marked_id=695)
    assert safe(41) == 0
    await deliver(51, 710, 718)
    await deliver(62, 713, 720)
    await deliver(71, 712)
    assert safe(62) == 704
    assert safe(71) == 720


@pytest.mark.asyncio
async def test_unknown_failed_replay_and_other_session_fence(ledger):
    await deliver(1, 100)
    attempt = reads.Delivery(ledger, 30)
    await attempt.begin()
    await deliver(40, 104)
    assert safe() == 100
    await attempt.part(SimpleNamespace(message_id=102), "text")
    await attempt.part(None, "text")
    await attempt.finish()
    assert safe() == 100
    await deliver(30, 106, 107)
    assert safe(30) == 100
    assert safe() == 107
    await deliver(42, 109, dest=("foreign", -77, 9))
    await deliver(43, 110)
    assert safe() == 107
    assert reads.safe_read_max_id("s", -77, 7, 99) == 0
    assert reads.safe_read_max_id("s", -88, 9, 99) == 0


@pytest.mark.asyncio
async def test_old_future_cannot_seal_replay_and_bad_receipts_fail_closed(ledger):
    future = asyncio.get_running_loop().create_future()
    original = reads.Delivery(ledger, 4)
    await original.begin()
    await original.part(future, "text")
    await original.finish()
    retry = reads.Delivery(ledger, 4)
    await retry.begin()
    await retry.part(SimpleNamespace(message_id=100), "text")
    future.set_result(SimpleNamespace(message_id=99))
    await asyncio.gather(*reads._tasks)
    assert safe() == 0
    await retry.finish()
    assert safe() == 100
    invalid = reads.Delivery(ledger, 5)
    await invalid.begin()
    await invalid.part(SimpleNamespace(message_id=105, message_thread_id=8), "text")
    await invalid.part(SimpleNamespace(message_id=True), "text")
    await invalid.finish()
    await deliver(6, 106)
    assert safe() == 100


@pytest.mark.asyncio
async def test_restart_accounts_for_unregistered_text_only(ledger):
    history = log("text", "before first attachment")
    await reads.checkpoint(ledger, history, recover=True)
    noise = log("thinking", "ignored")
    await reads.checkpoint(ledger, noise, recover=True)
    prior = log("text", "delivered")
    await deliver(prior, 110)
    missing = log("text", "bridge offline")
    await reads.checkpoint(ledger, missing, recover=True)
    await deliver(log("text", "later"), 112)
    assert safe() == 110
    await deliver(missing, 113)
    assert safe() == 113


@pytest.mark.asyncio
async def test_window_overflow_is_conservative(ledger, monkeypatch):
    monkeypatch.setattr(reads, "_MAX_WINDOW", 2)
    for i in range(1, 4):
        await deliver(i, 100 + i)
    assert safe() == 102
    reads.save_state(-77, 9, marked_id=102)
    assert safe() == 103


@pytest.mark.asyncio
async def test_window_does_not_cut_multipart_or_skip_earlier_log(ledger, monkeypatch):
    monkeypatch.setattr(reads, "_MAX_WINDOW", 2)
    await deliver(1, 100)
    await deliver(2, 102, 106)
    await deliver(3, 104)
    assert safe() == 100
    reads.save_state(-77, 9, marked_id=100)
    assert safe() == 106
    reads.save_state(-77, 9, marked_id=106)
    await deliver(4, 112)
    await deliver(5, 110)
    await deliver(6, 111)
    assert safe() == 0
    monkeypatch.setattr(reads, "_MAX_WINDOW", 3)
    assert safe() == 112


@pytest.mark.asyncio
async def test_dropped_anchor_does_not_lose_notification_or_block_later(ledger):
    await deliver(1, 101)
    terminal = reads.Delivery(ledger, 3, 1)
    await terminal.begin()
    await terminal.part(None, "anchor")
    await terminal.part(SimpleNamespace(message_id=103), "notify")
    await terminal.finish()
    assert safe(1) == 103
    cosmetic = reads.Delivery(ledger, 4)
    await cosmetic.begin()
    await cosmetic.part(None, "anchor")
    await cosmetic.finish()
    await deliver(5, 105)
    assert safe() == 105


def test_long_backlog_advances_in_whole_pages_even_before_unbound_file(ledger):
    count = reads._MAX_WINDOW + 9
    with db._conn() as c:
        for i in range(1, count + 1):
            token = reads._begin(c, ledger, f"log:{i}", i, i)
            reads._part(c, token[0], 10 + i, "text")
            reads._seal(c, token)
        foreign = reads._begin(c, ("other", -77, 9), "file:unbound", 0, 0)
        reads._part(c, foreign[0], 10 + count + 1, "file")
        reads._seal(c, foreign)
    first = safe(count)
    assert first == 10 + reads._MAX_WINDOW
    reads.save_state(-77, 9, marked_id=first)
    assert safe(count) == 10 + count
    reads.save_state(-77, 9, marked_id=10 + count)
    assert safe(count) == 0
