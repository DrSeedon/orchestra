"""Offline regression checks for disk attribution, restart alarms and proof queries."""

import argparse
import asyncio
import json
import sqlite3
import stat
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from app import db, restart_canary as rc
from scripts import disk_watch as disk, tool_errors_digest as digest


@pytest.fixture
def check_disk(tmp_path, monkeypatch):
    args = argparse.Namespace(
        path="/", state=tmp_path / "disk_watch.json", fallback_state="",
        thresholds=(85, 90, 95), top_dir=["/one"], top_seconds=240, top_limit=5,
    )

    def run(now, pct=97, dirs=None):
        monkeypatch.setattr(disk, "measure", lambda _: {
            "pct": pct, "total": 100 * disk.GIB, "avail": (100 - pct) * disk.GIB,
        })
        if dirs is not None:
            args.top_dir = dirs
        lines, state = disk.check(args, now=now)
        assert json.loads(args.state.read_text()) == state
        return "\n".join(lines), state

    return run


def test_slow_directory_gets_fair_share_and_rotates(check_disk, monkeypatch):
    clock = 0
    calls = []

    def du(cmd, *, timeout, **kwargs):
        nonlocal clock
        root = cmd[-1]
        calls.append((root, timeout))
        if root == "/one":
            clock += timeout
            raise subprocess.TimeoutExpired(cmd, timeout, output="100\t/one/partial")
        clock += 10
        return subprocess.CompletedProcess(cmd, 0, f"10\t{root}/child\n10\t{root}\n")

    monkeypatch.setattr(disk.time, "monotonic", lambda: clock)
    monkeypatch.setattr(disk.subprocess, "run", du)
    output, state = check_disk(0, dirs=["/one", "/two", "/three"])
    assert calls == [("/one", 80), ("/two", 80), ("/three", 150)]
    assert "/two/child" in output and "/three/child" in output and "partial" not in output
    assert state["last_attribution"]["timed_out_dirs"] == ["/one"]
    assert state["last_attribution"]["fresh"] is True
    assert state["dir_rotation"] == 1
    assert check_disk(30)[0] == ""
    _, state = check_disk(3600)
    assert calls[3:] == [("/two", 80), ("/three", 115), ("/one", 220)]
    assert state["dir_rotation"] == 2 and clock <= 480


def test_du_error_discards_partial_output_and_cache_cannot_extend_itself(check_disk, monkeypatch):
    def du(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "99999\t/one/partial\n")

    monkeypatch.setattr(disk.subprocess, "run", lambda cmd, **kw:
                        subprocess.CompletedProcess(cmd, 0, "10\t/one/first\n"))
    _, state = check_disk(0)
    saved = state["last_attribution"]
    assert datetime.fromisoformat(saved["at"]).timestamp() == 0
    monkeypatch.setattr(disk.subprocess, "run", du)
    for now in (3600, 86400):
        output, state = check_disk(now)
        attr = state["last_attribution"]
        assert attr["fresh"] is False and attr["timed_out_dirs"] == ["/one"]
        assert attr["cached_top"] == saved["cached_top"]
        assert "/one/first" in output and "кэш" in output.lower() and "partial" not in output
    output, state = check_disk(90000)
    assert not state["last_attribution"]["cached_top"]
    assert "/one/first" not in output and "partial" not in output
    assert state["consecutive_unattributed"] == 3


def test_only_diagnostic_alerts_change_counter(check_disk, monkeypatch):
    def du(cmd, timeout, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(disk.subprocess, "run", du)
    for now, pct, expected in [
        (0, 89, 0), (1, 89, 1), (2, 97, 2), (60, 97, 2), (3602, 97, 3),
        (3603, 91, 3), (3604, 80, 3),
    ]:
        _, state = check_disk(now, pct)
        assert state["consecutive_unattributed"] == expected
    monkeypatch.setattr(disk.subprocess, "run", lambda cmd, **kw:
                        subprocess.CompletedProcess(cmd, 0, "20\t/one/recovered\n"))
    _, state = check_disk(3605)
    assert state["consecutive_unattributed"] == 0 and state["last_attribution"]["fresh"]


def test_legacy_state_does_not_repeat_or_count_disabled_diagnostics(tmp_path, check_disk):
    legacy = dict(level="crit", last_raw="crit", last_alert_at=100, saved_at=100,
                  history=[[100, 5000]])
    (tmp_path / "disk_watch.json").write_text(json.dumps(legacy))
    output, state = check_disk(150)
    assert not output and state["history"][0] == [100, 5000]
    assert state["dir_rotation"] == state["consecutive_unattributed"] == 0
    output, state = check_disk(3700, dirs=[])
    assert output and state["consecutive_unattributed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [None, "a" * 40])
async def test_same_reason_survives_rapid_restarts(tmp_path, monkeypatch, revision):
    if revision:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text(revision + "\n")
    path = tmp_path / "restart-canary-events.jsonl"
    monkeypatch.setattr(rc, "__file__", str(tmp_path / "app" / "restart_canary.py"))
    for generation in ("first", "second"):
        instance = rc.RestartCanary(tmp_path / "test.db", generation)
        await instance.alarm("health_failed")
        await instance.alarm("health_failed")
    legacy = json.loads((tmp_path / "restart-canary-health_failed.json").read_text())
    assert legacy["generation"] == "second" and legacy["action"] and legacy["runbook"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    first, second = [json.loads(line) for line in path.read_text().splitlines()]
    assert [first["generation"], second["generation"]] == ["first", "second"]
    assert second["at"] == legacy["at"] and second["reason"] == legacy["reason"]
    assert second["git_rev"] == revision and second["details"]["action"] == legacy["action"]
    assert rc.read_events(path, generation="first") == [first]
    assert rc.read_events(path, after_at=first["at"]) == [second]
    assert rc.read_events(path, after_at=second["at"]) == []


@pytest.mark.asyncio
async def test_concurrent_canary_rotation_and_damaged_tail(tmp_path, monkeypatch):
    path = tmp_path / "restart-canary-events.jsonl"
    path.write_text('{"unfinished":')
    monkeypatch.setattr(rc, "EVENT_LIMIT", 4)
    alarms = [rc.RestartCanary(tmp_path / "test.db", str(i)) for i in range(8)]
    await asyncio.gather(*(alarm.alarm("startup_failed") for alarm in alarms))
    rows = rc.read_events(path)
    assert len(rows) == len({row["generation"] for row in rows}) == 4
    assert len(path.read_bytes().splitlines()) == 4
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


QUERIES = [
    ("idx_merge_operations_finished",
     "SELECT * FROM merge_operations WHERE state = 'SUCCEEDED' AND finished_at >= ?"),
    ("idx_review_receipts_completed", "SELECT * FROM review_receipts WHERE completed_at >= ?"),
]


def assert_index_search(conn, index, query):
    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + query, ("2026-01-01",))]
    assert any("SEARCH " in line and f"USING INDEX {index} " in line for line in plan), plan
    assert all("SCAN " not in line for line in plan), plan


@pytest.mark.parametrize("index,query", QUERIES)
def test_in_memory_proof_plans(index, query):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(Path(db.__file__).with_name("schema.sql").read_text())
        assert_index_search(conn, index, query)


def test_existing_db_adds_proof_indexes_idempotently(tmp_path):
    path = tmp_path / "existing.db"
    db.init_db(path)
    with db._conn(path) as conn:
        for index, _ in QUERIES:
            conn.execute(f"DROP INDEX IF EXISTS {index}")
        conn.execute("INSERT INTO kv(key, value) VALUES ('sentinel','value')")
    for _ in range(2):
        db.init_db(path)
        with db._conn(path) as conn:
            assert conn.execute("SELECT value FROM kv WHERE key='sentinel'").fetchone()[0] == "value"
            for index, query in QUERIES:
                assert_index_search(conn, index, query)


@pytest.fixture
def digest_args(tmp_path):
    database, state = tmp_path / "test.db", tmp_path / "state.json"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE tool_errors(ts,runtime,tool_name,error_text,session_name,scope,tool_use_id)")
        conn.executemany("INSERT INTO tool_errors VALUES (?,?,?,?,?,?,?)", [
            ("2026-01-01T10:00:00Z", "codex", "mcp__orchestra__read", "ReadTimeout",
             str(i), "test", str(i)) for i in range(6)
        ])
    args = ["--db", str(database), "--state", str(state), "--now-utc", "2026-01-01T11:00:00Z"]
    return args, state


@pytest.mark.parametrize("replay", [False, True])
def test_digest_apply_and_pending_replay_do_not_also_trigger_cron(monkeypatch, capsys, replay, digest_args):
    args, state = digest_args
    sent = []

    def send(args, target, payload):
        if replay and not sent:
            sent.append(payload)
            raise TimeoutError
        if replay:
            assert sent == [payload]
        else:
            sent.append(payload)

    monkeypatch.setattr(digest.watch, "send", send)
    args.append("--apply")
    assert digest.main([*args, "--dry-run"]) == 0
    pattern = "Ошибки Orchestra"
    assert pattern in capsys.readouterr().out and not state.exists() and not sent
    if replay:
        assert digest.main(args) == 2
        assert "pending" in json.loads(state.read_text())
    assert digest.main(args) == 0
    assert "pending" not in json.loads(state.read_text())
    assert len(sent) == 1 and pattern in sent[0]["message"]
    assert pattern not in capsys.readouterr().out
    assert digest.main(args) == 0 and len(sent) == 1
    assert "NO_QUALIFYING_CLUSTERS" in capsys.readouterr().out


def test_digest_cron_tracks_printed_clusters_without_direct_send(monkeypatch, capsys, digest_args):
    args, state = digest_args
    monkeypatch.setattr(digest.watch, "send", lambda *args: pytest.fail("direct send under cron"))
    for flags in ([], ["--cron", "--dry-run"]):
        assert digest.main([*args, *flags]) == 0
        assert "Ошибки Orchestra" in capsys.readouterr().out and not state.exists()
    assert digest.main([*args, "--cron"]) == 0
    assert "Ошибки Orchestra" in capsys.readouterr().out and state.exists()
    args[-1] = "2026-01-01T12:00:00Z"
    assert digest.main([*args, "--cron"]) == 0
    assert capsys.readouterr().out.strip() == "NO_QUALIFYING_CLUSTERS"
    pending = '{"pending":{"payload":{}}}'
    state.write_text(pending)
    assert digest.main([*args, "--cron"]) == 2
    assert state.read_text() == pending
