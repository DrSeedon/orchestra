"""Offline shadow-only contracts against the production tables and renderer."""

import hashlib
import json
import socket
import sqlite3
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app import deps, overlay, prompting, task_verification
from app import self_watch_collectors as watch
from scripts import self_watch

NOW = 1798761600  # Friday, 1 January 2027 UTC
DAY = 86400
SCOPE = "/srv/sample"
SECRET = "private-marker-λ"
REV = "a" * 40


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


def record(message, t=NOW, **fields):
    return dict(MESSAGE=message, __REALTIME_TIMESTAMP=str(t * 1000000), __CURSOR=f"s={t}", **fields)


def failed(unit, i, t=NOW):
    return record(
        "Failed to start " + SECRET,
        t,
        UNIT=unit,
        JOB_ID=str(i),
        JOB_TYPE="start",
        JOB_RESULT="failed",
        _PID="1",
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = tmp_path / "private"
    db = tmp_path / "test.db"
    with sqlite3.connect(db) as cx:
        cx.executescript("BEGIN;\n" + (watch.ROOT / "app/schema.sql").read_text())
        task_verification.init_schema(cx)
        cx.execute(
            "INSERT INTO tm_projects(id,name,scope,created_at) VALUES('p','project',?,?)", (SCOPE, iso(NOW))
        )
        cx.execute(
            "INSERT INTO sessions(id,name,scope,cwd,model,created_at) VALUES('s','w',?,'/','x',?)",
            (SCOPE, iso(NOW)),
        )
    cx.close()
    root = tmp_path / "overlay"
    root.mkdir()
    (root / "overlay.yaml").write_text("overlay_schema_version: 1\n")
    (root / "projects.yaml").write_text(f"projects:\n- tag: demo\n  scope: {SCOPE}\n")
    monkeypatch.setenv(overlay.ENV_VAR, str(root))
    disk = tmp_path / "disk.json"
    disk.write_text("{}")
    canary = tmp_path / "restart-canary-events.jsonl"
    canary.touch()
    e = SimpleNamespace(
        state=state,
        db=db,
        root=root,
        disk=disk,
        canary=canary,
        calls=[],
        service=[],
        manager=[record("ok", UNIT="foreign.service", _PID="1")],
        kernel=[],
        timers=[],
        denied=False,
        swap=1,
        build=[],
    )
    monkeypatch.setattr(deps, "build_id", lambda: e.build.append(True) or "123456")
    monkeypatch.setattr(watch, "_activation", lambda path: (REV, "abc123", NOW))
    monkeypatch.setattr(watch, "_memory", lambda: (2.1, e.swap))
    monkeypatch.setattr(watch, "_boot", lambda: "boot")
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("outbound socket"))
    monkeypatch.setattr(watch.subprocess, "run", lambda *a, **k: pytest.fail("external program"))

    def command(args, deadline):
        e.calls.append(args)
        if args[0] == "systemctl":
            return json.dumps(e.timers)
        assert args[0] == "journalctl"
        if e.denied:
            raise OSError(SECRET)
        if "-u" in args:
            assert "orchestra.service" in args
            rows = e.service
        elif "-k" in args:
            rows = e.kernel if any("drop_caches" in x for x in args) else [record("kernel")]
        elif "_PID=1" in args:
            rows = [r for r in e.manager if r["_PID"] == "1"]
        elif "-p" in args:
            rows = []
        else:
            pytest.fail("unfiltered host journal")
        return "\n".join(map(json.dumps, rows))

    monkeypatch.setattr(watch, "_command", command)

    def invoke(probe="all", *args, at=NOW, force=True):
        opts = [
            "--state-dir",
            str(state),
            "--db",
            str(db),
            "--overlay-dir",
            str(root),
            "--canary-dir",
            str(tmp_path),
            "--disk-watch-path",
            str(disk),
            "--probe",
            probe,
            "--json",
            *args,
        ]
        if force:
            opts.append("--force")
        self_watch.main(opts, now=at)
        return json.loads((state / "state.json").read_text())

    e.run = invoke
    e.events = lambda: [json.loads(x) for x in (state / "shadow-events.jsonl").read_text().splitlines()]
    yield e
    overlay.reset_cache()


def test_overlay_matrix_omission_cache_exclusion(env, monkeypatch):
    for directory, name, contents in [
        ("global", "a", "я" * 6000),
        ("global", "b", "b" * 16000),
        ("global", "c", "c" * 14000),
        ("projects/demo", "d", SECRET),
    ]:
        path = env.root / directory / "rules.d" / (name + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    state = env.run("overlay")
    matrix = state["overlay"]["matrix"]
    assert {row["role"] for row in matrix} == {"worker", "orchestrator", "sub-orchestrator", "full-cycle"}
    assert all(row["rendered"] <= overlay.MAX_OVERLAY_PROMPT_CHARS for row in matrix)
    assert any(row["excluded"] and row["rendered"] == 0 for row in matrix)
    row = next(r for r in matrix if len(r["snippets"]) == 4)
    a, _, c, d = row["snippets"]
    assert a["intended"] == a["retained"] == 6000
    assert 0 < c["retained"] < c["intended"]
    assert d["retained"] == 0 and d["intended"] == len(SECRET)
    assert state["overlay"]["largest"] and len(env.events()) == 1
    monkeypatch.setattr(prompting, "build_overlay_prompt_block", lambda *a, **k: pytest.fail("cache"))
    env.run("overlay", at=NOW + 3600, force=False)
    assert len(env.events()) == 1


def test_over_budget_and_leaking_worker(env, monkeypatch):
    monkeypatch.setattr(prompting, "build_overlay_prompt_block", lambda *a, **k: "!" * 32769)
    data = env.run("overlay")["overlay"]
    assert data["over_budget"] and data["isolation_failures"]
    assert env.events()[0]["code"] == "OVERLAY_LOSS"


def test_host_filtered_sources_daily_timer_and_silence(env):
    noise = [record("noise", _PID="23") for _ in range(12000)]
    starts = [failed("broken.service", i) for i in range(5)]
    env.manager += noise + starts + starts
    env.manager += [failed("daily.service", 9, NOW - DAY), failed("daily.service", 10)]
    env.timers = [{"unit": "daily.timer", "activates": "daily.service", "last": NOW * 1000000}]
    env.kernel = [record("sh (421): drop_caches: 3")]
    env.disk.write_text(json.dumps({"last_attribution": {}, "consecutive_unattributed": 2}))
    state = env.run("host")
    assert {x["code"] for x in env.events()} == {"DROP_CACHES", "FAILED_STARTS", "TIMER_FAILURE"}
    assert any(x["code"] == "DISK_ATTRIBUTION" for x in state["advisories"].values())
    assert any("-p" in cmd and "err..emerg" in cmd for cmd in env.calls)
    event = next(x for x in env.events() if x["code"] == "TIMER_FAILURE")
    state = env.run("host", "--await-approval", event["id"], SECRET)
    assert state["open"][event["id"]]["status"] == "AWAITING_APPROVAL"
    env.manager = env.manager[-2:]
    env.kernel = []
    env.run("host", at=NOW + DAY)
    assert len(env.events()) == 3
    env.run("host", at=NOW + 7 * DAY + 1)
    assert len(env.events()) == 4


def test_distinct_starts_timer_success_and_scope(env):
    env.manager += [failed("bad.service", 1)] * 8
    env.timers = [{"unit": "bad.timer", "activates": "bad.service", "last": NOW * 1000000}]
    env.manager += [dict(failed("bad.service", 2), JOB_RESULT="done", MESSAGE="Started")]
    assert env.run("host")["host"]["disk"] == "UNKNOWN"
    assert not env.events()
    env.denied = True
    assert env.run("host")["host"]["journal"] == "UNKNOWN (insufficient_journal_scope)"
    assert SECRET not in (env.state / "state.json").read_text()


def test_swap_pressure_needs_three_deltas(env, monkeypatch):
    reads = []
    monkeypatch.setattr(watch, "_swap_top", lambda: reads.append(1) or [])
    for i in range(4):
        env.swap += 1
        env.run("host", at=NOW + i * 900)
    assert reads == [1]
    assert [r["code"] for r in env.events()] == ["MEMORY_PRESSURE"]


def enroll(env, source="journal", proof="independent", name="fix"):
    return env.run("activation", "--enroll-fix", name, REV, SCOPE, SECRET, source, proof)


def test_service_only_regression_survives_later_quiet_ticks(env):
    enroll(env)
    env.service = [record("CRITICAL exception " + SECRET, NOW + 10)]
    data = env.run("activation", at=NOW + 900)
    assert env.events()[0]["code"] == "REGRESSION"
    assert env.build and data["activation"]["build"] == "123456"
    env.service = []
    data = env.run("activation", at=NOW + 7 * DAY)
    fix = next(iter(data["fixes"].values()))
    assert fix["verdict"] == "REGRESSION"
    assert len(data["activation"]["checkpoints"]) == 3
    assert len(env.events()) == 1


@pytest.mark.parametrize(
    "source,proof,expected",
    [
        ("journal", "independent", "UNKNOWN"),
        ("logs", "author_tested", "OBSERVED_CLEAR_AUTHOR_TESTED"),
        ("logs", "independent", "OBSERVED_CLEAR"),
    ],
)
def test_actual_source_coverage(env, source, proof, expected):
    enroll(env, source, proof)
    env.denied = True
    data = env.run("activation", at=NOW + 7 * DAY)
    assert next(iter(data["fixes"].values()))["verdict"] == expected


def test_sql_plan_paging_and_second_page_regression(env):
    enroll(env, "logs")
    with sqlite3.connect(env.db) as cx:
        plan = cx.execute("EXPLAIN QUERY PLAN " + watch.LOG_SQL, (0, 100)).fetchall()
        assert any("SEARCH logs USING INTEGER PRIMARY KEY" in p[3] for p in plan)
        cx.executemany(
            "INSERT INTO logs(session_id,ts,type,content) VALUES ('s',?,'status',?)",
            [(iso(NOW + 1), "ordinary")] * 2000 + [(iso(NOW + 2), SECRET)],
        )
    assert env.run("activation", at=NOW + 900)["activation"]["logs_cursor"] == 2001
    assert env.events()[0]["code"] == "REGRESSION"


def test_canary_events_and_legacy_unknown(env):
    env.canary.write_text(json.dumps({"generation": "abc123", "reason": SECRET, "at": iso(NOW)}) + "\n")
    env.run("activation")
    env.run("activation")
    assert [x["code"] for x in env.events()] == ["CANARY_FAILURE"]
    env.canary.rename(env.canary.with_name("restart-canary-failure.json"))
    assert "UNKNOWN" in env.run("activation")["activation"]["canary"]


def merge(cx, i, receipt=None, *, proof="independent", t=NOW, bad=False):
    key, head, task, run, tree = f"r{i}", f"h{i}", f"T-{i}", f"run{i}", f"tree{i}"
    admission = result = {}
    if receipt is not None:
        source = "author_tested" if proof == "author_tested" else "pinned"
        kind = "invariant" if proof == "invariant" else "red_green"
        result = {
            "acceptance": {
                "receipt_id": f"r{receipt}",
                "independent": proof == "independent",
                "reason": kind,
                "provenance": source,
                "status": "passed",
            }
        }
        admission = {
            "oracle": {
                "task_id": task,
                "task_run_id": run,
                "gate": dict(**result["acceptance"], tree_id=tree, evidence=kind),
            }
        }
        admission["oracle"]["gate"]["status"] = "completed"
        cx.execute(
            """INSERT INTO review_receipts(receipt_id,runtime,reviewer_model,model_source,
            session_id,worker_name,scope,task_id,task_source,artifact_path,mode,job_id,usage_event_id,
            requested_at,completed_at,status,subject_kind,verification_kind,verdict_value,worker_head,
            task_run_id,candidate_digest) VALUES(?,'oracle','','unknown','s','w',?,?,'canonical','',
            'gate_verify','','',?,?,'completed','implementation','gate_verify',?,?,?,?)""",
            (
                key,
                SCOPE,
                task,
                iso(t),
                iso(t),
                "inconclusive" if bad else "passed",
                head,
                run,
                hashlib.sha256(tree.encode()).hexdigest(),
            ),
        )
        oracle = {
            "status": "inconclusive" if bad else "passed",
            "candidate_status": "passed",
            "evidence": kind,
            "provenance": source,
            "exit_code": 0,
            "base_status": "passed" if kind == "invariant" else "failed",
            "base_exit_code": int(kind != "invariant"),
        }
        cx.execute("INSERT INTO task_verifications VALUES(?,?,?)", (key, tree, json.dumps(oracle)))
    cx.execute(
        """INSERT INTO merge_operations(operation_id,session_id,scope,worker_name,request_json,
        request_hash,dedupe_fingerprint,accepted_worker_branch,accepted_worker_head,accepted_task_id,
        accepted_admission_json,state,result_json,result_hash,created_at,updated_at,finished_at)
        VALUES(?,'s',?,'w','{}','','','b',?,?,?,'SUCCEEDED',?,'',?,?,?)""",
        (str(i), SCOPE, head, task, json.dumps(admission), json.dumps(result), iso(t), iso(t), iso(t)),
    )


def test_swapped_valid_proofs_and_disjoint_levels(env):
    with sqlite3.connect(env.db) as cx:
        merge(cx, 1, 2)
        merge(cx, 2, 1)
        for i, label in enumerate(["independent", "author_tested", "invariant"], 3):
            merge(cx, i, i, proof=label)
    score = next(iter(env.run("proof")["proof"]["projects"].values()))
    assert [score[k] for k in ("independent", "author_tested", "invariant", "unverified")] == [1, 1, 1, 2]
    assert [x["code"] for x in env.events()] == ["PROOF_CONTRADICTION"] * 2


@pytest.mark.parametrize(
    "column",
    [
        "scope",
        "session_id",
        "worker_name",
        "worker_head",
        "task_run_id",
        "mode",
        "verification_kind",
        "candidate_digest",
    ],
)
def test_each_receipt_binding_required(env, column):
    with sqlite3.connect(env.db) as cx:
        merge(cx, 1, 1)
        cx.execute(f"UPDATE review_receipts SET {column}='wrong'")
    env.run("proof")
    assert env.events()[0]["code"] == "PROOF_CONTRADICTION"


def test_collapse_cap_and_weekly_cooldown_reopen(env):
    monday = NOW + 3 * DAY
    with sqlite3.connect(env.db) as cx:
        for i in range(10):
            merge(cx, i, i, t=monday, bad=i < 5)
    state = env.run("proof", at=monday)
    assert any(r["code"] == "ORACLE_COLLAPSE" for r in state["open"].values())
    assert len([r for r in env.events() if r["kind"] == "urgent"]) == 3
    assert state["overflow"]["count"] >= 3
    assert len([r for r in env.events() if r["kind"] == "weekly"]) == 1
    for week, bad, count in [(1, 5, 1), (2, 6, 2), (3, 6, 2), (6, 6, 3)]:
        t = monday + week * 7 * DAY + week
        with sqlite3.connect(env.db) as cx:
            for i in range(10):
                n = week * 10 + i
                merge(cx, n, n, t=t, bad=i < bad)
        env.run("proof", at=t)
        assert len([r for r in env.events() if r["kind"] == "weekly"]) == count
    for row in env.events():
        if row["kind"] == "weekly":
            assert len(row["items"]) <= 5 and len(json.dumps(row)) <= 2500


def test_privacy_permissions_read_only_and_quiet(env, monkeypatch):
    original = sqlite3.connect
    statements = []

    def connect(database, **kwargs):
        assert database.endswith("?mode=ro") and kwargs["uri"]
        cx = original(database, **kwargs)
        cx.set_trace_callback(statements.append)
        return cx

    monkeypatch.setattr(sqlite3, "connect", connect)
    env.run()
    env.run(at=NOW + 10, force=False)
    assert not env.events()
    assert env.state.stat().st_mode & 0o777 == 0o700
    for path in env.state.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
    assert statements and all(
        s.strip().split()[0].upper() in {"PRAGMA", "BEGIN", "SELECT", "ROLLBACK"} for s in statements
    )
    assert any("query_only" in sql for sql in statements)
    enroll(env)
    env.service = [record(SECRET + " ERROR " + SCOPE, NOW + 3)]
    env.run("activation", at=NOW + 900)
    raw = (env.state / "shadow-events.jsonl").read_text()
    assert raw and SCOPE not in raw and "private-marker" not in raw


def test_internal_timeout_and_recovery(env, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(watch, "_memory", lambda: time.sleep(0.5))
        state = env.run("host", "--deadline", "0.05")
        assert state["runs"]["host"]["consecutive_failures"] == 1
        assert state["runs"]["host"]["status"] == "TIMEOUT"
    assert env.run("host")["runs"]["host"]["consecutive_failures"] == 0


def test_completed_merge_can_reset_worker_to_target(env):
    with sqlite3.connect(env.db) as cx:
        merge(cx, 1, 1)
        cx.execute("""UPDATE merge_operations SET terminal_worker_head='merged',
                   result_json=json_set(result_json,'$.git',json_object(
                   'target_after','merged','worker_head','h1','worker_head_pinned','h1'))""")
    state = env.run("proof")
    assert next(iter(state["proof"]["projects"].values()))["independent"] == 1
    assert not env.events()


@pytest.mark.parametrize(
    ("column", "field", "value"),
    [
        ("finalization_json", "expected_tree", "different"),
        ("result", "exit_code", 1),
        ("result", "base_exit_code", 2),
        ("result", "evidence", "invariant"),
        ("result", "provenance", "author_tested"),
    ],
)
def test_unqualified_evidence_contradicts_independent_claim(env, column, field, value):
    with sqlite3.connect(env.db) as cx:
        merge(cx, 1, 1)
        table = "task_verifications" if column == "result" else "merge_operations"
        cx.execute(f"UPDATE {table} SET {column}=json_set({column},?,?)", ("$." + field, value))
    env.run("proof")
    assert env.events()[0]["code"] == "PROOF_CONTRADICTION"


def test_overlay_includes_catalog_only_scope_and_size_limit(env):
    (env.root / "projects.yaml").write_text("projects: []\ninclude_scopes: [/srv/extra]\n")
    directory = env.root / "global/rules.d"
    directory.mkdir(parents=True)
    (directory / "limit.md").write_text("а" * 9000)
    state = env.run("overlay")
    row = next(r for r in state["overlay"]["matrix"] if r["scope"] == watch.ref("/srv/extra"))
    assert row["omitted"] == 9000 - overlay.MAX_OVERLAY_SNIPPET_BYTES // 2


def test_journal_grep_no_match_vs_permission_denied(monkeypatch):
    def run(*a, **k):
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(watch.subprocess, "run", run)
    assert watch._command(["journalctl", "-k", "--grep=drop_caches"], time.monotonic() + 2) == ""
    with pytest.raises(OSError):
        watch._command(["journalctl", "-k"], time.monotonic() + 2)


def test_two_scheduled_failures_across_ticks_and_resolution(env):
    env.timers = [{"unit": "slow.timer", "activates": "slow.service", "last": NOW * 1000000}]
    env.manager += [failed("slow.service", 1), failed("slow.service", 2, NOW + 1)]
    env.run("host")
    assert not env.events()
    env.timers[0]["last"] = (NOW + DAY) * 1000000
    env.manager = [failed("slow.service", 3, NOW + DAY)]
    env.run("host", at=NOW + DAY)
    (event,) = env.events()
    assert event["code"] == "TIMER_FAILURE"
    env.run("host", "--await-approval", event["id"], "proof", at=NOW + DAY)
    env.timers[0]["last"] = (NOW + 2 * DAY) * 1000000
    env.manager = [dict(failed("slow.service", 4, NOW + 2 * DAY), JOB_RESULT="done")]
    state = env.run("host", at=NOW + 2 * DAY)
    assert event["id"] in state["closed"] and not state["open"]
    assert not env.run("host", at=NOW + 48 * DAY)["closed"]


def test_host_severity_override_and_rolling_cap(env):
    env.manager += [failed("third.service", i) for i in range(5)]
    env.run("host")
    incident = env.events()[0]["id"]
    env.run("host", "--await-approval", incident, "proof")
    for i in range(5, 10):
        env.manager.append(failed("third.service", i, NOW + i))
        env.run("host", at=NOW + i)
    assert len(env.events()) == 3
    assert env.events()[1]["severity"] == 6


def test_failed_journal_coverage_sticks_until_end(env):
    env.service = [record("ok")]
    enroll(env)
    env.denied = True
    env.run("activation", at=NOW + 900)
    env.denied = False
    state = env.run("activation", at=NOW + 7 * DAY)
    assert next(iter(state["fixes"].values()))["verdict"] == "UNKNOWN"


def test_digest_limits_and_status_no_tick(env):
    state = env.run("host")
    tick = watch.Tick(None, state, NOW + 3 * DAY, 0)
    for i in range(12):
        tick.advise("UNVERIFIED", i, SECRET)
    tick.digest()
    tick.digest()
    (packet,) = tick.packets
    assert len(packet["items"]) == 5 and len(json.dumps(packet)) <= 2500
    assert "private-marker" not in json.dumps(packet)
    before = (env.state / "state.json").read_bytes()
    env.run("all", "--status")
    assert (env.state / "state.json").read_bytes() == before


def test_three_dismissals_suppress_noisy_advisor(env):
    monday = NOW + 3 * DAY
    env.disk.write_text(json.dumps({"last_attribution": {}, "consecutive_unattributed": 2}))
    for week in range(3):
        at = monday + week * 7 * DAY
        env.run("host", at=at)
        row = next(item for item in env.events()[-1]["items"] if item["code"] == "DISK_ATTRIBUTION")
        env.run("host", "--review-advice", row["id"], "dismissed", SECRET, at=at + 1)
    env.run("host", at=monday + 21 * DAY)
    assert [r["code"] for r in env.events()[-1]["items"]] == ["DISMISSED"]


def test_late_completion_and_weekly_cadence(env):
    monday = NOW + 3 * DAY
    with sqlite3.connect(env.db) as cx:
        merge(cx, 1, t=NOW)
        cx.execute("UPDATE merge_operations SET state='RUNNING',finished_at=NULL")
        merge(cx, 2, t=NOW)
    assert "proof" not in env.run("proof", force=False)["runs"]
    state = env.run("proof", at=monday, force=False)
    assert next(iter(state["proof"]["projects"].values()))["unverified"] == 1
    with sqlite3.connect(env.db) as cx:
        cx.execute(
            "UPDATE merge_operations SET state='SUCCEEDED',finished_at=? WHERE operation_id='1'",
            (iso(monday + 60),),
        )
    assert env.run("proof", at=monday + 120, force=False)["runs"]["proof"]["count"] == 1
    state = env.run("proof", at=monday + 7 * DAY, force=False)
    assert next(iter(state["proof"]["projects"].values()))["unverified"] == 1
    assert state["runs"]["proof"]["count"] == 2
