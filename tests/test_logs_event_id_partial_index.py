"""Event deduplication must seek by event ID, even inside a writer transaction."""

import ast
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import bg_watchdog, db, message_deliveries, outbox, report_holds, tg_file_deliveries
from app.events import MessageProvenance


@pytest.fixture
def statements(monkeypatch):
    db.init_db()
    with db._conn() as c:
        c.executemany(
            "INSERT INTO sessions(id,name,scope,cwd,model,created_at) VALUES (?,?, '/', '/', 'test', 'now')",
            [(sid, sid) for sid in ("worker", "upstream")],
        )
    trace = []
    connect = db._conn

    def traced(*args, **kwargs):
        c = connect(*args, **kwargs)
        c.set_trace_callback(trace.append)
        return c

    monkeypatch.setattr(db, "_conn", traced)
    return trace


@pytest.fixture(scope="module")
def skewed_db(tmp_path_factory):
    # SQLite can reject equality seeks after ANALYZE if an old snapshot
    # contains many copies of just one nonempty ID.
    path = tmp_path_factory.mktemp("skewed") / "logs.db"
    db.init_db(path)
    with db._conn(path) as c:
        c.execute("INSERT INTO sessions(id,name,scope,cwd,model,created_at) VALUES ('s','s','/','/','m','now')")
        c.execute(
            "WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<1000) "
            "INSERT INTO logs(session_id,ts,type,content,event_id) "
            "SELECT 's','2026-01-01','text','','same' FROM n"
        )
        c.execute("ANALYZE logs")
    return path


def _check_plans(statements, count):
    # Explain the complete statements SQLite actually executed, including INSERT ... SELECT.
    queries = [sql for sql in statements if re.search(r"\bFROM\s+logs\b", sql, re.I)
               and "event_id" in sql]
    assert len(queries) == count, queries
    with db._conn() as c:
        for sql in queries:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            print(sql, plan)
            assert not any("SCAN logs" in line for line in plan), plan
            assert any(
                "SEARCH logs" in line and "event_id=?" in line
                and ("idx_logs_event_id" in line or "idx_logs_runtime_event" in line)
                for line in plan
            ), plan


@pytest.mark.parametrize("principal", [
    "http:unkeyed", message_deliveries.BACKGROUND_FAILURE_PRINCIPAL, "background_job:job",
])
def test_failure_warning_in_writer_transaction(statements, principal):
    origin, detail = MessageProvenance("background_task", ("scheduler",), "cron", "job").to_storage()
    row = dict(source_principal=principal, delivery_id="delivery", updated_at="2026-01-01T00:00:00Z",
               origin=origin, origin_detail=detail, target_session_id="worker", target_scope="/",
               state="FAILED_BEFORE_SUBMIT", error_json="{}")
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        message_deliveries.record_delivery_failure(c, row)
        message_deliveries.record_delivery_failure(c, row)
        # A delivery ID is global, even if its target session changes.
        message_deliveries.record_delivery_failure(c, dict(row, target_session_id="upstream"))
        assert [r[0] for r in c.execute("SELECT session_id FROM logs")] == ["worker"]
    _check_plans(statements, 3)


def test_background_warning_requires_matching_scope(statements):
    with db._conn() as c:
        message_deliveries.record_delivery_failure(c, dict(
            source_principal=message_deliveries.BACKGROUND_FAILURE_PRINCIPAL,
            delivery_id="delivery", updated_at="2026-01-01", origin="platform",
            origin_detail="{}", target_session_id="worker", target_scope="/another",
            state="FAILED_BEFORE_SUBMIT",
        ))
        assert c.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_report_hold_worker_and_upstream_recovery(statements, monkeypatch):
    report = dict(report_key="key", worker=dict(id="worker", name="worker"),
                  parent=dict(id="parent", name="parent", parent_id="upstream"), reason="held")
    monkeypatch.setattr(report_holds, "held_reports", lambda: [report])
    db.add_log("upstream", datetime.now(timezone.utc), "status", "", event_id="report-hold-notice:key")
    await report_holds.recover(manager=object())
    with db._conn() as c:
        assert c.execute("SELECT notified_at FROM report_hold_notices").fetchone()[0]
    _check_plans(statements, 2)


@pytest.mark.asyncio
async def test_delivery_notice_replays(statements):
    with db._conn() as c:
        c.execute("INSERT INTO message_delivery_failure_notices VALUES ('m','worker','target','{}','now',NULL)")
        c.execute("INSERT INTO tg_file_delivery_failure_notices VALUES ('f','worker','file','{}','now',NULL)")
    for event in ("message-delivery-failed:m", "file-delivery-failed:f"):
        db.add_log("worker", datetime.now(timezone.utc), "status", "", event_id=event)
    await message_deliveries.notify_message_delivery_failure("m", manager=object())
    await tg_file_deliveries.notify_file_delivery_failure("f", manager=object())
    _check_plans(statements, 2)


def test_outbox_deduplication_is_session_scoped_and_ignores_blank_ids(statements):
    for sid, event in [("worker", ""), ("worker", ""), ("upstream", "e"), ("worker", "e"), ("worker", "e")]:
        outbox._dashboard_log(sid, event, "body")
    with db._conn() as c:
        assert [r[0] for r in c.execute("SELECT session_id FROM logs ORDER BY id")] == [
            "worker", "worker", "upstream", "worker",
        ]
    _check_plans(statements, 3)


def test_runtime_log_and_receipt_replay(statements):
    now = datetime.now(timezone.utc)
    log_id = db.add_log("worker", now, "text", "body", event_id="rt:event")
    assert db.add_log("worker", now, "text", "body", event_id="rt:event") == log_id
    for status in ("committed", "duplicate"):
        result = db.commit_runtime_event_receipt(
            "turn", 1, "rt:event", "hash", dict(session_id="worker", type="text", content="body"),
        )
        assert (result["status"], result["log_id"]) == (status, log_id)
    _check_plans(statements, 3)


def test_watchdog_runtime_notice(statements):
    with db._conn() as c:
        bg_watchdog._notice(c, "worker", "job", "warning")
        bg_watchdog._resolve_claim(c, "job", "worker", False)
    _check_plans(statements, 2)


def test_unselective_event_statistics_still_bound_missing_id_probes(statements, skewed_db):
    with db._conn() as c:
        message_deliveries.record_delivery_failure(c, dict(
            source_principal="http:unkeyed", delivery_id="delivery", updated_at="2026-01-01",
            target_session_id="worker", state="FAILED_BEFORE_SUBMIT", error_json="{}",
        ))
        bg_watchdog._resolve_claim(c, "job", "worker", False)
    outbox._dashboard_log("worker", "missing", "body")
    queries = [sql for sql in statements if "FROM logs" in sql]
    assert len(queries) == 3
    with db._conn(skewed_db) as c:
        for sql in queries:
            plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
            print(sql, plan)
            assert any("SEARCH logs" in line and "idx_logs_event_id" in line for line in plan), plan
            assert not any("SCAN logs" in line for line in plan), plan


def test_activity_backfill_seeks_by_orchestrator_session(statements):
    with db._conn() as c:
        c.execute("UPDATE sessions SET is_orchestrator=1 WHERE id='upstream'")
        c.execute(
            "INSERT INTO logs(session_id,ts,type,origin,content) "
            "SELECT id,'2026-01-01T00:00:00Z','user_message','user','hello' FROM sessions"
        )
    assert db.ensure_owner_activity_schema() == {"scanned": 1, "inserted": 1}
    [query] = [sql for sql in statements if "is_orchestrator" in sql and "logs" in sql]
    with db._conn() as c:
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + query)]
    print(query, plan)
    assert any("SEARCH" in line and "idx_logs_session" in line for line in plan), plan


def test_single_day_agent_lookup_keeps_an_index_after_analyze(statements):
    with db._conn() as c:
        # If all logs share a day, SQLite can discard the day index. The
        # unique (name, scope) pair still identifies one session.
        c.executemany(
            "INSERT INTO logs(session_id,ts,type,content) VALUES (?, '2026-01-01', 'text', '')",
            [("worker",)] + [("upstream",)] * 1000,
        )
        c.execute("ANALYZE")
        rows = db._log_search_candidates(c, "/", "worker", "2026-01-01", "2026-01-01", ["text"])
        assert [row[0] for row in rows] == [1]
        [query] = [sql for sql in statements if "FROM logs AS l" in sql]
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + query)]
    print(query, plan)
    assert any("SEARCH l USING INDEX idx_logs_" in line for line in plan), plan


def _literal_sql(node):
    # Keep both sides of interpolation and concatenation in the same statement.
    if isinstance(node, ast.JoinedStr):
        return "".join(_literal_sql(part) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _literal_sql(node.left) + _literal_sql(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return "?"


def test_app_log_event_lookups_include_partial_index_predicate():
    app = Path(db.__file__).parent
    missing = []
    for path in sorted(app.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        lower = source.lower()
        if "event_id" not in lower or "logs" not in lower:
            continue
        pending = [ast.parse(source)]
        while pending:
            node = pending.pop()
            sql = _literal_sql(node)
            if sql == "?":
                pending.extend(ast.iter_child_nodes(node))
                continue
            sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql.lower(), flags=re.S)
            for clause in re.split(r"\bselect\b|;", sql):
                if not re.search(r"\b(?:from|join)\s+logs\b", clause):
                    continue
                # Analytics explicitly includes anonymous rows via event_id = ''.
                for match in re.finditer(r"\b((?:\w+\.)?event_id)\s*==?(?!\s*'')", clause):
                    column = re.escape(match[1])
                    if not re.search(rf"\b{column}\s*(?:<>|!=)\s*''", clause):
                        missing.append(f"{path.relative_to(app)}:{node.lineno} {match[0]}")
    assert not missing, "\n".join(missing)
