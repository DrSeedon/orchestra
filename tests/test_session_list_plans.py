"""Read plans and response contracts for the session and delivery lists."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import db, message_deliveries as deliveries


_DELIVERY_INSERT = """INSERT INTO message_deliveries(
    delivery_id, schema_version, source_session_id, source_principal, source_name,
    source_scope, source_task_id, target_session_id, target_name, target_scope,
    target_task_id, target_generation, message, rendered_message, wake, payload_hash,
    state, created_at, updated_at
) VALUES (?, 1, ?, 'session', 'sender', '/example', '', ?, ?, '/example', '', '',
          'message', 'message', 0, 'fixture', ?, '2026-01-01', '2026-01-01')"""
_INDEXES = ("idx_message_deliveries_unknown_target", "idx_message_deliveries_pending_source")


def _seed_delivery(connection, number, source, target, state):
    delivery_id = str(UUID(int=number))
    connection.execute(_DELIVERY_INSERT, (delivery_id, source, target, target, state))
    return delivery_id


def _seed_session(connection, sid, scope, role="worker", status="idle"):
    connection.execute(
        """INSERT INTO sessions(id, name, cwd, scope, model, created_at, role, status)
           VALUES (?, ?, ?, ?, 'sonnet', '2026-01-01', ?, ?)""",
        (sid, sid, scope, scope, role, status),
    )


@pytest.fixture
def sql_trace(monkeypatch):
    statements = []
    original = db._conn

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(db, "_conn", connect)
    return statements


def test_delivery_indexes_migrate_populated_v3_and_keep_live_query_plans(sql_trace):
    with db._conn() as connection:
        connection.executescript(Path(db.__file__).with_name("schema.sql").read_text())
        connection.execute("PRAGMA user_version=3")
        connection.executemany(
            _DELIVERY_INSERT,
            ((str(UUID(int=i)), "sender", "target", "target", "SUBMITTED") for i in range(1, 2001)),
        )
        _seed_session(connection, "sender", "/example")
        _seed_session(connection, "other", "/example")
        _seed_delivery(connection, 2001, "sender", "target", "DELIVERY_UNKNOWN")
        _seed_delivery(connection, 2002, "sender", "target", "DELIVERY_UNKNOWN")
        pending_id = _seed_delivery(connection, 2003, "sender", "target", "WAITING_QUOTA")
        _seed_delivery(connection, 2004, "other", "unlisted", "QUEUED")
        before = connection.execute("SELECT * FROM message_deliveries ORDER BY accept_seq").fetchall()

    def index_roots():
        with db._conn() as connection:
            return dict(connection.execute(
                "SELECT name, rootpage FROM sqlite_master WHERE name IN (?, ?)", _INDEXES,
            ))

    assert not index_roots()
    db.init_db()
    roots = index_roots()
    assert set(roots) == set(_INDEXES)
    db.init_db()
    assert index_roots() == roots
    with db._conn() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute("SELECT * FROM message_deliveries ORDER BY accept_seq").fetchall() == before
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    sql_trace.clear()
    assert deliveries.targets_with_uncertain_delivery() == {"target"}
    assert deliveries.targets_with_uncertain_delivery(["target", "target", "unlisted"]) == {"target"}
    assert deliveries.targets_with_uncertain_delivery([]) == set()
    assert [row["delivery_id"] for row in deliveries.list_pending_deliveries("sender")] == [pending_id]
    assert deliveries.list_pending_deliveries("sender", target="unlisted") == []
    marker_queries = [sql for sql in sql_trace if sql.startswith("SELECT DISTINCT target_session_id")]
    pending_queries = [sql for sql in sql_trace if "UNION ALL" in sql]
    assert len(marker_queries) == len(pending_queries) == 2

    with db._conn() as connection:
        for query, index, access in [
            (marker_queries[0], _INDEXES[0], "SCAN"),
            (marker_queries[1], _INDEXES[0], "SEARCH"),
            *((query, _INDEXES[1], "SEARCH") for query in pending_queries),
        ]:
            plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + query)]
            assert any(line.startswith(access + " message_deliveries") and index in line for line in plan), plan


@pytest.mark.asyncio
async def test_delivery_index_tracks_cancel_and_recovery_without_changing_scopes(monkeypatch):
    from app.manager import SessionManager

    db.init_db()
    with db._conn() as connection:
        _seed_session(connection, "sender", "/example")
        _seed_session(connection, "target", "/example")
        _seed_session(connection, "other", "/other")
        unknown_id = _seed_delivery(connection, 1, "sender", "target", "DISPATCHING")
        queued_id = _seed_delivery(connection, 2, "sender", "target", "QUEUED")
        waiting_id = _seed_delivery(connection, 3, "sender", "target", "WAITING_QUOTA")
        other_id = _seed_delivery(connection, 4, "sender", "other", "DELIVERY_UNKNOWN")

    manager = SessionManager()
    assert deliveries.targets_with_uncertain_delivery() == {"other"}
    assert deliveries.mark_message_delivery_unknown(unknown_id, RuntimeError("interrupted"))[
        "delivery_state"
    ] == "DELIVERY_UNKNOWN"
    assert {row["id"] for row in manager.list_sessions() if row.get("delivery_uncertain")} == {
        "target", "other",
    }
    assert {row["id"] for row in manager.list_sessions("/example") if row.get("delivery_uncertain")} == {
        "target",
    }
    assert [row["delivery_id"] for row in deliveries.list_pending_deliveries("sender")] == [
        queued_id, waiting_id,
    ]

    wakes = []
    monkeypatch.setattr(deliveries, "ensure_target_runner", wakes.append)
    assert deliveries.cancel_message_delivery(queued_id, "other")[1] == 404
    assert deliveries.cancel_message_delivery(queued_id, "sender")[0]["delivery_state"] == "CANCELLED"
    assert deliveries.cancel_message_delivery(waiting_id, "sender")[0]["delivery_state"] == "CANCELLED"
    assert deliveries.cancel_message_delivery(unknown_id, "sender")[1] == 409
    assert deliveries.list_pending_deliveries("sender") == []
    assert wakes == ["target", "target"]

    assert await deliveries.recover_message_deliveries(target_session_id="target") == 1
    assert await deliveries.recover_message_deliveries(target_session_id="target") == 0
    assert deliveries.targets_with_uncertain_delivery() == {"other"}
    assert deliveries.get_message_delivery(unknown_id, "sender")["delivery_state"] == "DELIVERY_UNKNOWN_ORPHANED"
    assert deliveries.get_message_delivery(other_id, "sender")["delivery_state"] == "DELIVERY_UNKNOWN"
    assert not any(row.get("delivery_uncertain") for row in manager.list_sessions("/example"))
    assert wakes == ["target", "target"]


@pytest.mark.asyncio
async def test_log_sync_cold_metadata_skips_ranking_but_keeps_cursor_and_increment(sql_trace):
    from app.routes.sessions import logs_sync

    db.init_db()
    assert await logs_sync(tail=0) == {"max_log_id": 0, "live_sessions": [], "logs": []}
    with db._conn() as connection:
        _seed_session(connection, "one", "/example")
        _seed_session(connection, "two", "/other", status="archived")
        connection.executemany(
            "INSERT INTO logs(session_id, type, content, ts) VALUES (?, 'text', ?, '2026-01-01')",
            [("one", "first"), ("two", "second"), ("one", "third")],
        )

    sql_trace.clear()
    cold = await logs_sync(tail=0)
    assert cold["max_log_id"] == 3
    assert cold["logs"] == []
    assert {(row["id"], row["name"], row["scope"]) for row in cold["live_sessions"]} == {
        ("one", "one", "/example"), ("two", "two", "/other"),
    }
    log_reads = [query for query in sql_trace if "FROM logs" in query]
    assert log_reads == ["SELECT COALESCE(MAX(id), 0) FROM logs"]
    assert [row["id"] for row in (await logs_sync(after_id=1, tail=0))["logs"]] == [2, 3]
    assert [row["id"] for row in (await logs_sync(tail=1))["logs"]] == [2, 3]
    assert (await logs_sync(after_id=9, tail=0))["max_log_id"] == 3


@pytest.mark.asyncio
async def test_orchestrator_turn_lookup_uses_live_and_cold_ids(sql_trace, monkeypatch):
    from app.routes import system

    db.init_db()
    with db._conn() as connection:
        _seed_session(connection, "live", "/example", "orchestrator")
        _seed_session(connection, "cold", "/other", "sub-orchestrator")
        _seed_session(connection, "archived", "/archive", "orchestrator", "archived")
        _seed_session(connection, "worker", "/example")
        connection.executemany(
            "INSERT INTO logs(session_id, ts, type, content) VALUES (?, ?, 'status', 'turn ended')",
            [("live", "2026-01-02"), ("cold", "2026-01-03"), ("cold", "2026-01-01")],
        )

    live = SimpleNamespace(
        is_orchestrator=True, scope="/example", status=SimpleNamespace(value="waiting"),
        to_dict=lambda: {"id": "live", "scope": "/example", "last_turn_ts": "2026-01-04"},
    )
    monkeypatch.setattr(system.manager, "sessions", {"live": live})
    original = db.get_last_turn_map
    ids = []

    def track_turn_read(session_ids=None):
        ids.append(session_ids)
        return original(session_ids)

    monkeypatch.setattr(db, "get_last_turn_map", track_turn_read)
    result = await system.list_orchestrators()
    assert ids == [["live", "cold"]]
    assert {row["id"]: row["last_turn_ts"] for row in result} == {
        "live": "2026-01-04", "cold": "2026-01-03",
    }
    query, = [sql for sql in sql_trace if "SELECT MAX(ts) FROM logs" in sql]
    assert json.dumps(ids[0]) in query
    with db._conn() as connection:
        plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + query)]
    assert any("SEARCH logs USING INDEX idx_logs_last_turn (session_id=?)" in line for line in plan), plan


@pytest.mark.asyncio
async def test_keyed_send_resolves_archived_local_name_off_loop_without_scanning(monkeypatch):
    import threading

    from app.mcp_proof import issue_mcp_proof
    from app.routes import sessions

    db.init_db()
    with db._conn() as connection:
        _seed_session(connection, "sender", "/example", "orchestrator")
        _seed_session(connection, "recipient", "/example/", status="archived")
        _seed_session(connection, "other", "/other")
        connection.execute("UPDATE sessions SET name='recipient' WHERE id='other'")
        _seed_delivery(connection, 1, "sender", "other", "QUEUED")

    loop_thread = threading.get_ident()
    reads = []
    original = db._conn

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(lambda sql: reads.append((threading.get_ident(), sql)))
        return connection

    monkeypatch.setattr(db, "_conn", connect)
    request = SimpleNamespace(headers={
        "x-orchestra-session-id": "sender",
        "x-orchestra-mcp-proof": issue_mcp_proof("sender"),
    }, cookies={})
    response = await sessions.send_message("recipient", sessions.SendRequest(
        delivery_id=str(UUID(int=2)), message="hello", sender="sender", scope="/example",
    ), request=request)
    assert response.status_code == 404
    assert json.loads(response.body)["error"]["code"] == "TARGET_NOT_FOUND"
    assert reads and all(thread != loop_thread for thread, _ in reads)
    with original() as connection:
        plans = [
            row[3] for _, query in reads if "FROM sessions" in query
            for row in connection.execute("EXPLAIN QUERY PLAN " + query)
        ]
    assert sum("SEARCH sessions" in line and "name=?" in line for line in plans) == 1, plans
    assert not any("SCAN sessions" in line or "TEMP B-TREE" in line for line in plans), plans

    reads.clear()
    receipt = await sessions.get_message_delivery_status(str(UUID(int=1)), request=request)
    assert receipt["delivery_state"] == "QUEUED"
    assert reads and all(thread != loop_thread for thread, _ in reads)
