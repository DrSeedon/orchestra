import datetime as dt
import json
import sqlite3
import uuid

import httpx
import pytest

from scripts import hub_idle_watch as idle, tool_errors_digest as digest


NOW = idle.utc("2026-12-03T19:00:00Z")


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "orch.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE sessions(id, name, model, backend_type, scope, parent_name,
                                  status, finished_at, created_at);
            CREATE TABLE logs(session_id, ts);
            CREATE TABLE tool_errors(ts, runtime, tool_name, error_text, scope, session_name, tool_use_id);
        """)
    return ["--db", str(path), "--state", str(tmp_path / "state.json"), "--apply"]


@pytest.fixture
def sent(monkeypatch):
    calls = []
    def post(url, *, json, headers, timeout):
        assert headers == {"Authorization": "Bearer test-only"}
        assert json["wake"] is True and uuid.UUID(json["delivery_id"]).version == 5
        calls.append((url, json))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))
    monkeypatch.setenv("INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(idle.httpx, "post", post)
    return calls


def stamp(hours):
    return (NOW - dt.timedelta(hours=hours)).isoformat()


def test_idle(config, sent, monkeypatch):
    with sqlite3.connect(config[1]) as db:
        def worker(name, hours, parent="boss", status="idle", model="hubsol", backend="codex"):
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
                       (name, name, model, backend, "scope", parent, status, stamp(hours), stamp(50)))
        worker("early", 6 - 1/3600)
        worker("edge", 6)
        worker("close", 11.9, model="other", backend="hub")
        worker("running", 50, status="running")
        worker("archived", 50, status="archived")
        worker("local", 50, model="luna")
        worker("orphan", 20, parent="")
        worker("active", 80)
        db.executemany("INSERT INTO logs VALUES ('active',?)", [(stamp(12),), (stamp(0),)])
        db.execute("UPDATE sessions SET finished_at=NULL WHERE name='orphan'")

    def run(hours, *extra):
        monkeypatch.setattr(idle.dt, "datetime", type("Clock", (REAL_DATETIME,), {
            "now": lambda tz: NOW + dt.timedelta(hours=hours)}))
        assert idle.main(config + list(extra)) == 0
    run(0, "--dry-run")
    assert not sent
    run(0)
    assert len(sent) == 2
    messages = {url.split("/")[-2]: payload["message"] for url, payload in sent}
    assert "orphan (hubsol), 50.0" in messages[idle.OWNER]
    assert "edge (hubsol)" in messages["boss"] and "close (other)" in messages["boss"]
    for name in ("early", "running", "archived", "local", "active"):
        assert name not in messages["boss"]
    run(0)
    assert len(sent) == 2
    run(0.1)
    assert len(sent) == 3
    assert "close (other), 12.0 ч, hard" in sent[-1][1]["message"]
    assert "edge" not in sent[-1][1]["message"]
    run(6)
    assert any("orphan" in payload["message"] for _, payload in sent[3:])


REAL_DATETIME = dt.datetime
TIMEOUT = ("mcp__orchestra__kill_worker", "HTTP transport error: ReadTimeout private-value")


def insert(config, count, signature=TIMEOUT, hours=1, runtime="antigravity", n_sessions=3, prefix="id"):
    with sqlite3.connect(config[1]) as db:
        db.executemany("INSERT INTO tool_errors VALUES (?,?,?,?,?,?,?)", [
            (stamp(hours), runtime, *signature, str(i % n_sessions), "private-session", f"{prefix}-{i}")
            for i in range(count)])


def run_digest(config, shift=0, *extra):
    return digest.main(config + ["--json", "--now-utc", (NOW + dt.timedelta(hours=shift)).isoformat(), *extra])


def test_boundary_dedup_and_sanitization(config, sent, capsys):
    insert(config, 2, hours=144, prefix="prior")
    insert(config, 6, hours=72)
    insert(config, 6, hours=72)  # repeated wire IDs
    insert(config, 12, hours=0, prefix="future")
    assert run_digest(config, 0, "--dry-run") == 0
    entry, = json.loads(capsys.readouterr().out)
    assert (entry["current"], entry["prior"], entry["sessions"]) == (6, 2, 3)
    assert not sent
    assert run_digest(config) == 0
    assert len(sent) == 1
    assert sent[0][0].endswith("/Orchestra-orchestrator/send")
    assert "private" not in str(sent) + capsys.readouterr().out
    assert run_digest(config) == 0
    assert capsys.readouterr().out.strip() == "NO_QUALIFYING_CLUSTERS"


@pytest.mark.parametrize("current,prior,sessions", [(5,0,3), (6,2,2), (6,3,3), (9,5,4)])
def test_below_threshold(config, sent, capsys, current, prior, sessions):
    insert(config, current, n_sessions=sessions)
    insert(config, prior, hours=73, prefix="p")
    assert run_digest(config) == 0
    assert capsys.readouterr().out.strip() == "NO_QUALIFYING_CLUSTERS"
    assert not sent


@pytest.mark.parametrize("tool,error", [
    ("Bash","ReadTimeout"), ("bash","exit 1"), ("run_command","exit 1"),
    ("mcp__connector__fetch","ReadTimeout"), ("mcp__orchestra__spawn_worker","quota: ReadTimeout"),
    ("mcp__orchestra__merge_worker","test gate ReadTimeout"),
    ("mcp__orchestra__merge_worker","dirty"), ("send_message","ReadTimeout"),
    ("mcp__orchestra__merge_worker","publish guard ReadTimeout"),
])
def test_exclusions(tool, error):
    assert digest.classify("antigravity", tool, error) is None


def test_top_five(config, sent, capsys):
    families = [
        ("run_command", "Command failed. Antigravity returned no diagnostic output."),
        TIMEOUT, ("mcp_orchestra_x_worker_wip", "ReadTimeout"),
        ("mcp_orchestra_x_orchestra_tool_call", "owned_dirs Input should be a valid string"),
        ("mcp__orchestra__send_message", "delivery_id must be a UUID"),
        ("mcp_orchestra_x_orchestra_tool_call", "rule_id Field required (input key id)"),
    ]
    for i, family in enumerate(families):
        insert(config, 6+i, family, prefix=str(i))
    assert run_digest(config) == 0
    assert [r["current"] for r in json.loads(capsys.readouterr().out)] == [11,10,9,8,7]
    assert len(sent) == 1


def test_growth_and_requalification(config, sent):
    insert(config, 6)
    assert run_digest(config) == 0
    insert(config, 5, prefix="next")
    assert run_digest(config, 1) == 0
    assert len(sent) == 1
    insert(config, 1, prefix="extra")
    assert run_digest(config, 2) == 0
    assert len(sent) == 2
    assert run_digest(config, 145) == 0
    insert(config, 6, hours=-146, prefix="fresh")
    assert run_digest(config, 147) == 0
    assert len(sent) == 3


def test_digest_replays_identical_body(config, monkeypatch):
    insert(config, 6)
    bodies = []
    def ambiguous(args, parent, payload):
        bodies.append(payload)
        if len(bodies) == 1:
            raise TimeoutError
    monkeypatch.setattr(idle, "send", ambiguous)
    assert run_digest(config) == 2
    assert run_digest(config, 1) == 0
    assert len(bodies) == 2 and bodies[0] == bodies[1]


def test_idle_partial_failure_and_exact_retry(config, monkeypatch, capsys):
    with sqlite3.connect(config[1]) as db:
        for parent in ("a", "b"):
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)", (
                parent, "worker-" + parent, "hubsol", "hub", "scope", parent,
                "idle", stamp(7), stamp(9)))
    calls = []
    def flaky(args, parent, payload):
        calls.append((parent, payload))
        if len(calls) == 1:
            raise httpx.ReadTimeout("private-error")
    monkeypatch.setattr(idle, "send", flaky)
    for seconds, expected in [(0,2), (60,0)]:
        monkeypatch.setattr(idle.dt, "datetime", type("Clock", (REAL_DATETIME,), {
            "now": lambda tz: NOW + dt.timedelta(seconds=seconds)}))
        assert idle.main(config) == expected
    assert [parent for parent, _ in calls] == ["a", "b", "a"]
    assert calls[0] == calls[2]
    assert "private-error" not in capsys.readouterr().out


def test_readonly_and_missing_db(config):
    with idle.database(idle.Path(config[1])) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM logs")
    idle.Path(config[1]).unlink()
    assert idle.main(config) == 2
    assert not idle.Path(config[1]).exists()


def test_idle_excludes_orchestrators_sub_orchestrators_and_persistent_hub_sessions(
    tmp_path, monkeypatch, capsys,
):
    path = tmp_path / "orch-full.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE sessions(
                id, name, model, backend_type, scope, parent_name,
                status, finished_at, created_at, is_orchestrator, role, description
            );
            CREATE TABLE logs(session_id, ts);
        """)
        rows = [
            ("o1", "katya-work-orchestrator", "hub-gemini-4-neon", "antigravity", "/p/k", "", "idle", stamp(8), stamp(50), 1, "orchestrator", "lifecycle=persistent | orch"),
            ("o2", "orchestra-cto", "hub-gemini-4-neon", "antigravity", "/p/o", "Orchestra-orchestrator", "idle", stamp(9), stamp(50), 1, "sub-orchestrator", "lifecycle=persistent | cto"),
            ("o3", "producer-yama", "hub-gemini-4-neon", "antigravity", "/p/m", "studio-alpha-orchestrator", "idle", stamp(7), stamp(50), 0, "sub-orchestrator", ""),
            ("p1", "seedon-sales-sol", "hub-gemini-4-neon", "antigravity", "/p/s", "seedon-orchestrator", "idle", stamp(14), stamp(50), 0, "worker", "lifecycle=persistent | sales"),
            ("w1", "hubopus-hub-gap-audit", "hub-claude-opus-5-5", "claude", "/p/o", "Orchestra-orchestrator", "idle", stamp(8.5), stamp(50), 0, "worker", "lifecycle=one-shot audit"),
            ("w2", "legacy-hub-worker", "hub-gpt-6.2-sol", "codex", "/p/o", "Orchestra-orchestrator", "idle", stamp(13), stamp(50), 0, "worker", ""),
        ]
        db.executemany("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    monkeypatch.setattr(idle.dt, "datetime", type("Clock", (REAL_DATETIME,), {"now": lambda tz: NOW}))
    rc = idle.main(["--db", str(path), "--state", str(tmp_path / "state.json"), "--dry-run"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    reported = {w["name"] for g in payload["groups"] for w in g["workers"]}
    assert reported == {"hubopus-hub-gap-audit", "legacy-hub-worker"}
