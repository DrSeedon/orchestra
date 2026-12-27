"""Periodic maintenance must not monopolize the HTTP event loop."""
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import db, mailbox, message_deliveries, tg_bridge, turn_signals
from app.events import MessageProvenance


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "followup.sqlite")
    db.init_db()
    with db._conn() as c:
        c.executemany(
            """INSERT INTO sessions(id,name,scope,cwd,model,status,role,created_at)
               VALUES(?,?,'/test','/test','test',?,?, '2026-01-01')""",
            [("parent", "parent", "idle", "orchestrator"),
             ("child", "child", "archived", "sub-orchestrator")],
        )
    return db.DB_PATH


@pytest.fixture
def traced(store, monkeypatch):
    connections, statements = [], []
    original = db._conn

    def trace(*args, **kwargs):
        connections.append(threading.get_ident())
        c = original(*args, **kwargs)
        c.set_trace_callback(lambda sql: statements.append((threading.get_ident(), sql)))
        return c

    monkeypatch.setattr(db, "_conn", trace)
    return connections, statements


def test_wal_reopens_do_not_request_mode_change(store, monkeypatch):
    executed = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        c = connect(*args, **kwargs)
        c.set_trace_callback(lambda sql: executed.append(sql.upper().replace(" ", "")))
        return c

    monkeypatch.setattr(sqlite3, "connect", trace)
    with db._conn() as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert "PRAGMAJOURNAL_MODE=WAL" not in executed
    with db._conn(store.with_name("fresh.db")) as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.asyncio
async def test_topic_sync_reads_only_metadata_off_loop(traced, monkeypatch):
    connections, statements = traced
    monkeypatch.setattr(tg_bridge, "_manager", SimpleNamespace(sessions={}))
    monkeypatch.setattr(tg_bridge, "bot", object())
    monkeypatch.setattr(tg_bridge, "config", {"group_id": 1, "topics": {"child": 1, "parent": 2}})
    monkeypatch.setattr(tg_bridge, "_sync_primary_streams", AsyncMock())
    remove = AsyncMock(return_value={})
    monkeypatch.setattr(tg_bridge, "remove_topics_for_orchs", remove)
    await tg_bridge.ensure_topics()
    remove.assert_awaited_once_with(["child"])
    assert [s["name"] for s in tg_bridge._sync_primary_streams.await_args.args[0]] == ["parent"]
    assert connections and threading.get_ident() not in connections
    assert all("sessions.*" not in sql for _, sql in statements)


@pytest.mark.asyncio
async def test_wait_status_reads_off_loop_and_uses_pending_index(traced, monkeypatch):
    connections, statements = traced
    monkeypatch.setattr(tg_bridge, "bot", object())
    monkeypatch.setattr(tg_bridge, "_manager", SimpleNamespace(sessions={}))
    await tg_bridge._sync_all_topic_statuses()
    assert connections and threading.get_ident() not in connections
    sql = next(sql for _, sql in statements if "FROM message_deliveries" in sql)
    with db._conn() as c:
        plan = list(c.execute("EXPLAIN QUERY PLAN " + sql))
    assert any("idx_message_deliveries_pending_source" in row[3] for row in plan)


@pytest.mark.asyncio
async def test_recovery_skips_archived_addresses_without_losing_pending_events(traced):
    connections, _ = traced
    mailbox.enqueue("child", "/test", "timer", "wake",
                    provenance=MessageProvenance("background_task", ("timer",), "timer", "1"))
    manager = SimpleNamespace(sessions={}, get_by_name=Mock(return_value=None))
    connections.clear()
    await mailbox.recover_event_wakes(manager)
    assert len(connections) == 1 and threading.get_ident() not in connections
    manager.get_by_name.assert_not_called()
    assert mailbox.pending("child", "/test")
    with db._conn() as c:
        c.execute("UPDATE sessions SET status='idle' WHERE id='child'")
    await mailbox.recover_event_wakes(manager)
    manager.get_by_name.assert_called_once_with("child", "/test")


@pytest.mark.asyncio
async def test_parent_history_probe_keeps_deduplication_off_loop(traced):
    _, statements = traced
    signal = turn_signals.record(key="turn", worker_session_id="child", worker_name="child",
                                 scope="/test", turn_ok=True, stop_reason="", summary="")
    with db._conn() as c:
        c.execute("UPDATE sessions SET parent_id='parent' WHERE id='child'")
        c.execute("""INSERT INTO logs(session_id,ts,type,content,origin_detail)
                     VALUES('parent','2026-01-02','user_message','',?)""",
                  ('{"ref":"turn_signal[%s]"}' % signal,))
    manager = SimpleNamespace(ensure_loaded_by_id=AsyncMock(return_value=SimpleNamespace(id="parent")),
                              send=AsyncMock())
    assert await turn_signals.deliver_due(manager, [signal]) == 0
    manager.send.assert_not_awaited()
    probes = [tid for tid, sql in statements if "FROM logs" in sql and "origin_detail LIKE" in sql]
    assert probes and threading.get_ident() not in probes


@pytest.mark.asyncio
async def test_idle_delivery_sweep_including_notice_writes_is_off_loop(traced):
    connections, statements = traced
    result = await message_deliveries.sweep_stuck_deliveries(SimpleNamespace(sessions={}, get_by_name=Mock()))
    assert not any(result.values())
    assert any("UPDATE message_delivery_failure_notices" in sql for _, sql in statements)
    assert connections and threading.get_ident() not in connections


@pytest.mark.asyncio
async def test_first_auto_report_claims_before_yield_without_a_history_scan(traced):
    from app.manager import SessionManager

    _, statements = traced
    with db._conn() as c:
        c.execute("UPDATE sessions SET status='idle', parent_id='parent' WHERE id='child'")
    child = SimpleNamespace(id="child", name="child", scope="/test", _turn_gen=1)
    manager = SimpleNamespace(sessions={"child": child}, _context_warning=lambda name: "",
                              ensure_loaded_by_id=AsyncMock(return_value=SimpleNamespace(id="parent", name="parent")))
    observed = []

    async def send(parent_id, message, *, provenance):
        # The row must already be durable and a concurrent sweep must leave it alone.
        with db._conn() as c:
            row = c.execute("SELECT id, state FROM turn_signals").fetchone()
        observed.append((parent_id, provenance.ref, row["state"], await turn_signals.deliver_due(manager)))

    manager.send = AsyncMock(side_effect=send)
    callback = SessionManager._make_idle_callback(manager, "/test")
    await callback("child", "/test", ["done"])
    await callback("child", "/test", ["done"])
    assert observed == [("parent", "turn_signal[1]", "pending", 0)]
    assert not any("FROM logs" in sql and "origin_detail LIKE" in sql for _, sql in statements)
