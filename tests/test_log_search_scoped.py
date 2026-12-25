"""Offline storage-work and contract checks for searches without an agent."""
from contextlib import contextmanager

import pytest

from tests.test_log_search_v1078 import database, insert, instrument_payloads, log


SCOPE = "/synthetic/own"
SINCE = "2026-10-24"
OLD = "2010-01-01"
N = 16_384


def measured(db, monkeypatch, **kwargs):
    """Count VM instructions across the entire search, including read-ahead."""
    connect = db._conn
    steps = 0

    def progress():
        nonlocal steps
        steps += 10
        return 0

    @contextmanager
    def observed():
        with connect() as c:
            c.set_progress_handler(progress, 10)
            yield c

    with monkeypatch.context() as patch:
        patch.setattr(db, "_conn", observed)
        result = db.search_logs("audit-marker", **kwargs)
    return result, steps


@pytest.mark.parametrize("analyze", [False, True])
@pytest.mark.parametrize("scope,since,history", [
    (SCOPE, None, "foreign"),
    (SCOPE, SINCE, "foreign"),
    (SCOPE, SINCE, "old"),
    (SCOPE, SINCE, "both"),
    (None, SINCE, "old"),
])
def test_sparse_search_skips_irrelevant_history(database, monkeypatch, analyze, scope, since, history):
    with database._conn() as c:
        insert(c, (log(i, sid="own" if i % 2 else "worker") for i in range(1, 9)))
    # Leave room for more hits so the scanner must prove exhaustion.
    small, before = measured(database, monkeypatch, scope=scope, date_from=since)
    with database._conn() as c:
        if history in ("old", "both"):
            insert(c, (log(i, ts=OLD) for i in range(9, N + 9)))
        if history in ("foreign", "both"):
            insert(c, (log(i, sid="foreign") for i in range(N + 9, 2 * N + 9)))
        if analyze:
            c.execute("ANALYZE")
    large, after = measured(database, monkeypatch, scope=scope, date_from=since)
    assert large == small
    assert large["scanned"] == 8
    assert [row["id"] for row in large["results"]] == list(range(8, 0, -1))
    print(history, scope, since, analyze, before, after)
    assert after < before + 3_000
    assert after < 5_000


@pytest.mark.parametrize("scope,since", [(SCOPE, None), (SCOPE, SINCE), (None, SINCE)])
def test_dense_early_match_is_lazy(database, monkeypatch, scope, since):
    with database._conn() as c:
        insert(c, (log(i, sid="own" if i % 2 else "worker",
                       ts=f"2026-10-{24 + i % 5}") for i in range(1, N + 1)))
        c.execute("ANALYZE")
    reads = []
    instrument_payloads(database, monkeypatch, lambda text: reads.append(text) or text)
    result, steps = measured(database, monkeypatch, scope=scope, date_from=since, limit=1)
    assert [row["id"] for row in result["results"]] == [N]
    assert reads == ["audit-marker"] and result["scanned"] == 1
    print("dense", scope, since, steps)
    assert steps < 2_000


def test_nonmonotone_days_kinds_and_coverage(database, monkeypatch):
    monkeypatch.setattr(database, "LOG_SEARCH_SCAN_LIMIT", 3)
    with database._conn() as c:
        insert(c, [
            log(1), log(2, ts="9999-12-31", sid="worker"),
            log(3, ts="2026-10-23T23:30:00-02:00", origin="agent", kind="user_message"),
            log(4, ts="2026-10-24T00:30:00+02:00"),
            log(5, ts="invalid"), log(6, kind="tool_result"), log(7, sid="foreign"),
        ])
        insert(c, (log(i, ts=OLD) for i in range(8, 520)))
        insert(c, [log(520, sid="worker")])
    result = database.search_logs("audit|missing", scope=SCOPE, date_from=SINCE, limit=3)
    assert [row["id"] for row in result["results"]] == [520, 3, 2]
    assert result["results"][1]["type"] == "agent message"
    assert result["scanned"] == 3 and result["oldest_scanned"] == "9999-12-31"
    assert result["scan_truncated"] and result["result_limit_reached"]
    tools = database.search_logs("audit", scope=SCOPE, date_from=SINCE, kinds="tool_result")
    assert [row["id"] for row in tools["results"]] == [6]
    assert tools["scanned"] == 1 and not tools["scan_truncated"]
    assert database.search_logs("audit", scope="/missing", date_from=SINCE)["scanned"] == 0


def test_many_sessions_prefix_handoff_and_all_projects(database, monkeypatch):
    with database._conn() as c:
        c.executemany(
            "INSERT INTO sessions(id,name,scope,cwd,model,created_at) VALUES(?,?,?,?,?,?)",
            [(str(i), str(i), SCOPE, SCOPE, "test", SINCE) for i in range(512)],
        )
        insert(c, (log(i, sid=str(i % 512), ts=SINCE if i <= 5 else OLD)
                   for i in range(1, N + 1)))
        insert(c, [log(N + 1), log(N + 2, sid="foreign"), log(N + 3, kind="tool"),
                   log(N + 4, sid="worker")])
        c.execute("ANALYZE")
    first, steps = measured(database, monkeypatch, scope=SCOPE, limit=1)
    assert first["results"][0]["id"] == N + 4
    assert steps < 2_000
    scoped = database.search_logs("audit", scope=SCOPE, date_from=SINCE)
    assert [r["id"] for r in scoped["results"]] == [N + 4, N + 1, 5, 4, 3, 2, 1]
    broad, steps = measured(database, monkeypatch, scope=None, date_from=SINCE)
    assert [r["id"] for r in broad["results"]] == [N + 4, N + 2, N + 1, 5, 4, 3, 2, 1]
    assert steps < 5_000


def test_date_seek_keeps_snapshot_and_propagates_read_errors(database, monkeypatch):
    import sqlite3

    with database._conn() as c:
        insert(c, [log(1), log(2, sid="worker")])
        insert(c, (log(i, ts=OLD) for i in range(3, 520)))
        insert(c, [log(520)])
    connect = database._conn
    reads = []

    def observe(text):
        if not reads:
            with connect() as writer:
                writer.execute("UPDATE sessions SET scope='/moved' WHERE id='worker'")
                writer.execute("UPDATE stored_logs SET ts=?,content='changed' WHERE id=1", (OLD,))
        reads.append(text)
        return text

    instrument_payloads(database, monkeypatch, observe)
    result = database.search_logs("audit", scope=SCOPE, date_from=SINCE)
    assert [r["id"] for r in result["results"]] == [520, 2, 1]
    assert reads == ["audit-marker"] * 3

    def fail(_):
        raise ValueError("synthetic read failure")

    with monkeypatch.context() as patch:
        def failing_connection():
            c = connect()
            c.create_function("observe_content", 1, fail)
            return c

        patch.setattr(database, "_conn", failing_connection)
        with pytest.raises(sqlite3.OperationalError):
            database.search_logs("audit", scope=SCOPE, date_from=SINCE)
    result = database.search_logs("audit", scope=SCOPE, date_from=SINCE)
    assert [r["id"] for r in result["results"]] == [520]
