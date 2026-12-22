"""Integration checks for request-local SQLite usage rollups."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import db, usage_analytics
from tests.test_usage_analytics import _seed_session, _seed_turn


@pytest.fixture
def analytics_db(tmp_path, monkeypatch):
    path = tmp_path / "rollups.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    return path


@pytest.fixture
def statements(analytics_db, monkeypatch):
    statements = []

    def traced_connection():
        conn = db._conn(analytics_db)
        conn.execute("PRAGMA query_only = ON")
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(usage_analytics, "_conn", traced_connection)
    return statements


def test_snapshot_materializes_once_and_indexes_fallback(analytics_db, statements):
    assert usage_analytics.build_usage_analytics()["summary"]["agent_turns"] == 0
    observed = [s for s in statements if "MIN(l2.id)" in s]
    assert len(observed) == 1
    assert statements.index("BEGIN") < statements.index(observed[0]) < statements.index("COMMIT")
    with db._conn(analytics_db) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + observed[0])]
    assert plan.count("MATERIALIZE observed_turns") == 1, plan
    assert any("SEARCH l2" in line and "idx_logs_event_id" in line for line in plan), plan


def test_fallback_uses_first_global_id_and_keeps_each_empty_id(analytics_db):
    today = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    old = today - timedelta(days=40)
    with db._conn(analytics_db) as conn:
        _seed_session(conn, "s", "gpt-legacy", "")
        _seed_session(conn, "other", "other", "unknown")
        _seed_turn(conn, "other", old, event_id="outside")
        _seed_turn(conn, "s", today, cost=99, event_id="outside")
        conn.execute(
            "INSERT INTO logs(session_id, ts, type, content, event_id) "
            "VALUES ('other', ?, 'message', 'first', 'non-status')",
            (today.isoformat(),),
        )
        _seed_turn(conn, "s", today, cost=99, event_id="non-status")
        _seed_turn(conn, "s", today, cost=0.25, event_id="legacy")
        _seed_turn(conn, "other", today, cost=99, event_id="legacy")
        _seed_turn(conn, "s", today, cost=0.5)
        _seed_turn(conn, "s", today, cost=0.5)
        conn.executemany(
            "INSERT INTO logs(session_id, ts, type, content) VALUES ('s', ?, 'status', ?)",
            [(today.isoformat(), f"turn ended (1 turns, {status})")
             for status in ("free", "Codex Fast · free", "$1.2.3 turn")],
        )
        _seed_turn(conn, "s", today, cost=99, event_id="structured")
        conn.execute(
            """INSERT INTO turn_usage
               (event_id, ts, session_id, runtime, model, ok, stop_reason,
                cost_usd, input_tokens, output_tokens, cache_read_tokens, cache_create_tokens)
               VALUES ('structured', ?, 'missing', 'claude', 'other-model', 1,
                       'end_turn', NULL, 0, 0, 0, 0)""",
            (today.isoformat(),),
        )

    payload = usage_analytics.build_usage_analytics(days=1, now=today)
    assert payload["period"]["retained_from"] == old.isoformat()
    assert payload["period"]["observed_from"] == today.isoformat()
    assert payload["summary"]["agent_turns"] == 7
    assert payload["summary"]["priced_turns"] == 5
    assert payload["summary"]["observed_cost_usd"] == 1.25
    assert payload["reliability"]["turn_usage"]["recorded_rows"] == 1
    assert payload["daily"] == usage_analytics.daily_usage(days=1)
    assert payload["daily"][0]["providers"]["codex"]["comparable_turns"] == 5
    assert [a["id"] for a in payload["agents"]] == ["s", "missing"]
    assert [m["model"] for m in payload["models"]] == ["gpt-legacy", "other-model"]
    for rows in (payload["agents"], payload["models"]):
        assert [(r["turns"], r["priced_turns"], r["cost_usd"]) for r in rows] == [
            (6, 5, 1.25), (1, 0, None)
        ]


def test_daily_rollups_follow_caller_snapshot_and_rollback(analytics_db):
    now = datetime.now(timezone.utc)
    with db._conn(analytics_db) as writer, db._conn(analytics_db) as reader:
        _seed_session(writer, "s", "example", "claude")
        _seed_turn(writer, "s", now, cost=1)
        writer.commit()
        reader.execute("PRAGMA query_only = ON")
        reader.execute("BEGIN")
        first = usage_analytics.daily_usage(conn=reader)
        _seed_turn(writer, "s", now, cost=2)
        assert usage_analytics.daily_usage(conn=writer)[0]["cost_usd"] == 3
        assert writer.in_transaction
        assert usage_analytics.daily_usage(conn=reader) == first
        writer.rollback()
        assert usage_analytics.daily_usage(conn=writer) == first
        _seed_turn(writer, "s", now, cost=4)
        writer.commit()
        assert usage_analytics.build_usage_analytics()["summary"]["observed_cost_usd"] == 5
        assert reader.in_transaction
        assert usage_analytics.daily_usage(conn=reader) == first
        reader.rollback()
        assert usage_analytics.daily_usage(conn=reader)[0]["cost_usd"] == 5


def test_snapshot_recovers_after_measurement_error(analytics_db, statements):
    now = datetime.now(timezone.utc)
    with db._conn(analytics_db) as conn:
        conn.execute(
            """INSERT INTO turn_usage
               (event_id, ts, session_id, runtime, model, ok, stop_reason,
                cost_usd, input_tokens, output_tokens, cache_read_tokens, cache_create_tokens)
               VALUES ('retry', ?, 's', 'claude', 'example', 1, 'end_turn', 1, 0, 0, 0, 0)""",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO turn_usage_measurements(event_id, normalized_json) VALUES ('retry', '{')"
        )

    with pytest.raises(json.JSONDecodeError):
        usage_analytics.build_usage_analytics(now=now)
    assert "ROLLBACK" in statements
    with db._conn(analytics_db) as conn:
        conn.execute(
            "UPDATE turn_usage_measurements SET normalized_json = '{}' WHERE event_id = 'retry'"
        )
        conn.execute("UPDATE turn_usage SET cost_usd = 3 WHERE event_id = 'retry'")
    assert usage_analytics.build_usage_analytics(now=now)["summary"]["observed_cost_usd"] == 3
