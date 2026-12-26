"""Regression tests for P1 SQLite lock resilience in bg_jobs and db."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import bg_jobs, db as app_db
from app.bg_jobs import BgJobManager, _process_start_ticks, _run_db_with_lock_retry
from app.events import MessageProvenance


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "bg_lock_p1.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    app_db.init_db()
    return db_path


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr(bg_jobs, "_DB_LOCK_RETRY_BASE_DELAY", 0.005)
    monkeypatch.setattr(bg_jobs, "_DB_LOCK_RETRY_MAX_DELAY", 0.02)


@pytest.fixture
def mgr_and_target(isolated_db, monkeypatch):
    session = MagicMock()
    session.id = "s-lock-1"
    session.name = "worker-lock"
    session.scope = "/scope/lock"
    session.task_id = ""
    session.branch = ""
    session.needs_switch = False
    session.parent_name = ""
    session.last_task_sender = ""
    session.status = bg_jobs.AgentStatus.IDLE
    session.send = AsyncMock()

    app_db.save_session({
        "id": session.id,
        "name": session.name,
        "scope": session.scope,
        "cwd": session.scope,
        "model": "gpt-6.2-sol",
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0,
        "worktree_path": "",
        "branch": "",
        "is_orchestrator": False,
        "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    })

    sm = MagicMock()
    sm.ensure_loaded_by_id = AsyncMock(return_value=session)

    async def deliver(_session_id, message, *, provenance, **_kwargs):
        assert isinstance(provenance, MessageProvenance)
        await session.send(message)

    sm.send = AsyncMock(side_effect=deliver)

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    return mgr, session, sm


def _save_active_job(job_id: str, *, job_type: str = "run", config: dict | None = None,
                     message: str = "run test job", session_id: str = "s-lock-1") -> None:
    now = datetime.now(timezone.utc)
    app_db.bg_save_job({
        "id": job_id,
        "type": job_type,
        "config": json.dumps(config or {"command": "true"}),
        "message": message,
        "target_session_id": session_id,
        "target_name": "worker-lock",
        "target_scope": "/scope/lock",
        "created_by_name": "orchestra-cto",
        "status": "active",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "trigger_at": None,
        "created_at": now.isoformat(),
        "last_output": "",
    })


def _delivered_text(session: MagicMock) -> str:
    assert session.send.await_count >= 1
    msg = session.send.await_args_list[-1].args[0]
    return msg.text if hasattr(msg, "text") else str(msg)


def test_db_conn_sets_busy_timeout_30000(isolated_db):
    with app_db._conn() as conn:
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy_timeout == 30000


def test_db_conn_waits_through_transient_exclusive_lock(isolated_db):
    import threading
    import time

    locked = threading.Event()
    release = threading.Event()

    def hold_lock():
        holder = sqlite3.connect(str(isolated_db), isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            locked.set()
            release.wait(timeout=5)
            holder.execute("ROLLBACK")
        finally:
            holder.close()

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    assert locked.wait(timeout=5)
    try:
        timer = threading.Timer(0.15, release.set)
        timer.start()
        try:
            app_db.kv_set("lock_wait_probe", "ok")
        finally:
            timer.cancel()
            release.set()
    finally:
        t.join(timeout=5)

    assert app_db.kv_get("lock_wait_probe") == "ok"


def test_is_sqlite_lock_error_classification():
    assert app_db.is_sqlite_lock_error(sqlite3.OperationalError("database is locked"))
    assert app_db.is_sqlite_lock_error(sqlite3.OperationalError("database table is locked"))
    assert app_db.is_sqlite_lock_error(sqlite3.OperationalError("Database is BUSY"))
    assert not app_db.is_sqlite_lock_error(sqlite3.OperationalError("no such table: bg_jobs"))
    assert not app_db.is_sqlite_lock_error(RuntimeError("database is locked"))
    assert not app_db.is_sqlite_lock_error(ValueError("busy"))


@pytest.mark.asyncio
async def test_run_db_with_lock_retry_retries_transient_lock_and_fails_fast_on_other_errors():
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    result = await _run_db_with_lock_retry(flaky, attempts=5, base_delay=0.005, max_delay=0.01)
    assert result == "ok"
    assert calls == 3

    other_calls = 0

    def non_lock_error():
        nonlocal other_calls
        other_calls += 1
        raise sqlite3.OperationalError("no such column: bogus")

    with pytest.raises(sqlite3.OperationalError, match="no such column"):
        await _run_db_with_lock_retry(non_lock_error, attempts=5, base_delay=0.005, max_delay=0.01)
    assert other_calls == 1


@pytest.mark.asyncio
async def test_run_exec_survives_repeated_bg_update_output_locks(
    mgr_and_target, tmp_path, monkeypatch, caplog,
):
    mgr, session, _sm = mgr_and_target
    job_id = "bg-lock-run-1"
    _save_active_job(job_id, message="long build")

    monkeypatch.setattr(bg_jobs, "OUTPUT_PROGRESS_INTERVAL", 0.03)
    monkeypatch.setattr(bg_jobs, "_PIDFD_POLL_INTERVAL", 0.01)

    release_file = tmp_path / "release_run.flag"
    script_file = tmp_path / "run_child.py"
    script_file.write_text(
        "import os, sys, time\n"
        "flag = sys.argv[1]\n"
        "print('step1', flush=True)\n"
        "deadline = time.time() + 5\n"
        "while not os.path.exists(flag) and time.time() < deadline:\n"
        "    time.sleep(0.02)\n"
        "print('done', flush=True)\n"
    )
    lock_hits = 0

    def always_locked_output(_jid, _out):
        nonlocal lock_hits
        lock_hits += 1
        if lock_hits >= 3:
            release_file.write_text("go")
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bg_jobs, "bg_update_output", always_locked_output)
    caplog.set_level("WARNING", logger="app.bg_jobs")

    cmd = f"{sys.executable} {script_file} {release_file}"
    await mgr._run_exec(job_id, cmd, "long build", "worker-lock", "/scope/lock", 10)

    assert lock_hits >= 3, f"expected >= 3 locked bg_update_output ticks, got {lock_hits}"
    row = app_db.bg_get_job(job_id)
    assert row["status"] == "triggered"
    assert not row.get("error")
    text = _delivered_text(session)
    assert "[Background job completed]" in text
    assert "Exit code: 0" in text
    assert "done" in text
    assert any("skipping telemetry write bg_update_output" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_adopt_run_survives_repeated_bg_update_output_locks(
    mgr_and_target, tmp_path, monkeypatch, caplog,
):
    mgr, session, _sm = mgr_and_target
    job_id = "bg-lock-adopt-1"
    out_path = tmp_path / f"{job_id}.out"
    rc_path = tmp_path / f"{job_id}.rc"
    release_file = tmp_path / "release_adopt.flag"
    script_file = tmp_path / "adopt_child.py"
    script_file.write_text(
        "import os, sys, time\n"
        "flag = sys.argv[1]\n"
        "print('adopted-start', flush=True)\n"
        "deadline = time.time() + 5\n"
        "while not os.path.exists(flag) and time.time() < deadline:\n"
        "    time.sleep(0.02)\n"
        "print('adopted-ok', flush=True)\n"
    )

    with open(out_path, "wb") as out_fh:
        child = subprocess.Popen(
            [
                "/bin/sh",
                "-c",
                bg_jobs._RUN_WRAPPER,
                "orchestra-run",
                str(rc_path),
                sys.executable,
                str(script_file),
                str(release_file),
            ],
            stdout=out_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    try:
        process = {
            "pid": child.pid,
            "start": _process_start_ticks(child.pid),
            "out": str(out_path),
            "rc": str(rc_path),
        }
        _save_active_job(job_id, config={"command": "adopted", "_process": process}, message="adopted run")

        monkeypatch.setattr(bg_jobs, "OUTPUT_PROGRESS_INTERVAL", 0.03)
        monkeypatch.setattr(bg_jobs, "_ADOPT_POLL_INTERVAL", 0.01)

        lock_hits = 0

        def always_locked_output(_jid, _out):
            nonlocal lock_hits
            lock_hits += 1
            if lock_hits >= 3:
                release_file.write_text("go")
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(bg_jobs, "bg_update_output", always_locked_output)
        caplog.set_level("WARNING", logger="app.bg_jobs")

        await mgr._adopt_run(job_id, process, "adopted run", "worker-lock", "/scope/lock", 10)
    finally:
        release_file.write_text("go")
        child.wait(timeout=5)

    assert lock_hits >= 3, f"expected >= 3 locked bg_update_output ticks during adopt, got {lock_hits}"
    row = app_db.bg_get_job(job_id)
    assert row["status"] == "triggered"
    text = _delivered_text(session)
    assert "[Background job completed]" in text
    assert "Exit code: 0" in text
    assert "adopted-ok" in text


@pytest.mark.asyncio
async def test_progress_loop_and_finish_progress_survive_sqlite_locks(
    mgr_and_target, monkeypatch,
):
    from app import bg_progress

    mgr, session, _sm = mgr_and_target
    job_id = "bg-lock-progress-1"
    progress = {"mode": "output", "interval_seconds": 0.05}
    _save_active_job(job_id, config={"command": "progress", "progress": progress}, message="progress job")

    monkeypatch.setattr(bg_progress, "MIN_INTERVAL", 0.05)
    monkeypatch.setattr(bg_jobs, "_PIDFD_POLL_INTERVAL", 0.02)

    record_hits = 0

    def locked_record_progress(_jid, _rec):
        nonlocal record_hits
        record_hits += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bg_jobs, "bg_record_progress", locked_record_progress)

    cmd = (
        f"{sys.executable} -c "
        "'import time; print(\"PROGRESS 1/2\", flush=True); time.sleep(0.15); print(\"PROGRESS 2/2\", flush=True)'"
    )
    await mgr._run_exec(
        job_id, cmd, "progress job", "worker-lock", "/scope/lock", 10, progress=progress,
    )

    assert record_hits >= 1
    row = app_db.bg_get_job(job_id)
    assert row["status"] == "triggered"
    text = _delivered_text(session)
    assert "[Background job completed]" in text
    assert "Exit code: 0" in text


@pytest.mark.asyncio
async def test_bg_record_process_and_terminal_trigger_retry_transient_locks(
    mgr_and_target, fast_retry, monkeypatch,
):
    mgr, session, _sm = mgr_and_target
    job_id = "bg-lock-retry-lifecycle"
    _save_active_job(job_id, message="critical lifecycle")

    real_record_process = app_db.bg_record_process
    real_claim_trigger = app_db.bg_claim_trigger
    real_finish_trigger = app_db.bg_finish_trigger

    counts = {"record": 0, "claim": 0, "finish": 0}

    def flaky_record(jid, proc):
        counts["record"] += 1
        if counts["record"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_record_process(jid, proc)

    def flaky_claim(jid):
        counts["claim"] += 1
        if counts["claim"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_claim_trigger(jid)

    def flaky_finish(jid, output=""):
        counts["finish"] += 1
        if counts["finish"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_finish_trigger(jid, output)

    monkeypatch.setattr(bg_jobs, "bg_record_process", flaky_record)
    monkeypatch.setattr(bg_jobs, "bg_claim_trigger", flaky_claim)
    monkeypatch.setattr(bg_jobs, "bg_finish_trigger", flaky_finish)

    cmd = f"{sys.executable} -c 'print(\"lifecycle-ok\")'"
    await mgr._run_exec(job_id, cmd, "critical lifecycle", "worker-lock", "/scope/lock", 10)

    assert counts == {"record": 3, "claim": 3, "finish": 3}
    row = app_db.bg_get_job(job_id)
    assert row["status"] == "triggered"
    assert json.loads(row["config"]).get("_process", {}).get("pid")
    text = _delivered_text(session)
    assert "[Background job completed]" in text
    assert "Exit code: 0" in text
    assert "lifecycle-ok" in text


@pytest.mark.asyncio
async def test_fail_and_expire_notify_and_settle_retry_transient_locks(
    mgr_and_target, fast_retry, monkeypatch,
):
    mgr, session, _sm = mgr_and_target

    real_fail = app_db.bg_fail_job
    real_expire = app_db.bg_expire_job
    real_fail_active = app_db.bg_fail_job_if_active

    counts = {"fail": 0, "expire": 0, "fail_active": 0}

    def flaky_fail(jid, err):
        counts["fail"] += 1
        if counts["fail"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_fail(jid, err)

    def flaky_expire(jid):
        counts["expire"] += 1
        if counts["expire"] <= 2:
            raise sqlite3.OperationalError("database is busy")
        return real_expire(jid)

    def flaky_fail_active(jid, err):
        counts["fail_active"] += 1
        if counts["fail_active"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_fail_active(jid, err)

    monkeypatch.setattr(bg_jobs, "bg_fail_job", flaky_fail)
    monkeypatch.setattr(bg_jobs, "bg_expire_job", flaky_expire)
    monkeypatch.setattr(bg_jobs, "bg_fail_job_if_active", flaky_fail_active)

    _save_active_job("bg-fail-retry", message="fail test")
    await mgr._fail_notify("bg-fail-retry", "fail test", "worker-lock", "/scope/lock", "exit 1")
    assert counts["fail"] == 3
    assert app_db.bg_get_job("bg-fail-retry")["status"] == "failed"

    _save_active_job("bg-expire-retry", message="expire test")
    await mgr._expire_notify("bg-expire-retry", "expire test", "worker-lock", "/scope/lock", 30)
    assert counts["expire"] == 3
    assert app_db.bg_get_job("bg-expire-retry")["status"] == "expired"

    _save_active_job("bg-fail-settle-retry", job_type="file", config={"path": "/tmp/x", "pattern": "ok"})
    await mgr._fail_settle("bg-fail-settle-retry", "tail exited")
    assert counts["fail_active"] == 3
    assert app_db.bg_get_job("bg-fail-settle-retry")["status"] == "failed"

    counts["expire"] = 0
    _save_active_job("bg-expire-settle-retry", job_type="file", config={"path": "/tmp/x", "pattern": "ok"})
    await mgr._expire_settle("bg-expire-settle-retry")
    assert counts["expire"] == 3
    assert app_db.bg_get_job("bg-expire-settle-retry")["status"] == "expired"


@pytest.mark.asyncio
async def test_cron_command_delivers_match_even_when_bg_update_output_locked(
    mgr_and_target, fast_retry, monkeypatch,
):
    from app import message_deliveries

    mgr, session, _sm = mgr_and_target
    job_id = "bg-cron-lock-1"
    _save_active_job(
        job_id,
        job_type="cron_command",
        config={"cron_expr": "* * * * *", "command": "echo MATCH", "pattern": "MATCH"},
        message="cron matched",
    )

    real_should_fire = app_db.bg_cron_should_fire
    should_fire_calls = 0

    def flaky_should_fire(jid):
        nonlocal should_fire_calls
        should_fire_calls += 1
        if should_fire_calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_should_fire(jid)

    output_lock_hits = 0

    def locked_output(_jid, _out):
        nonlocal output_lock_hits
        output_lock_hits += 1
        raise sqlite3.OperationalError("database is locked")

    accepted = []

    async def fake_accept(**kwargs):
        accepted.append(kwargs)
        return {"ok": True}, 202

    proc = MagicMock()
    proc.pid = os.getpid()
    proc.returncode = 0

    monkeypatch.setattr(bg_jobs, "bg_cron_should_fire", flaky_should_fire)
    monkeypatch.setattr(bg_jobs, "bg_update_output", locked_output)
    monkeypatch.setattr(bg_jobs, "_spawn_bg_process", AsyncMock(return_value=proc))
    monkeypatch.setattr(bg_jobs, "_communicate_cron_command", AsyncMock(return_value=(b"MATCH 123\n", b"")))
    monkeypatch.setattr(bg_jobs, "_kill_proc", AsyncMock())
    monkeypatch.setattr(message_deliveries, "_row", lambda _did: None)
    monkeypatch.setattr(message_deliveries, "accept_message_delivery", fake_accept)

    await mgr._fire_cron_command(
        job_id, "echo MATCH", "MATCH", "cron matched", "worker-lock", "/scope/lock",
    )

    assert should_fire_calls >= 2
    assert output_lock_hits == 1
    assert len(accepted) == 1
    assert "[Cron command matched]" in accepted[0]["rendered_message"]


@pytest.mark.asyncio
async def test_load_job_target_retries_bg_get_job_and_finish_progress_skips_read_lock(
    mgr_and_target, fast_retry, tmp_path, monkeypatch,
):
    mgr, session, _sm = mgr_and_target
    job_id = "bg-lock-read-1"
    _save_active_job(job_id, message="read retry")

    # 1. _sample_progress_once (called by _finish_progress) skips on bg_get_job lock
    out_path = tmp_path / "out.log"
    out_path.write_text("PROGRESS 1/1\n")

    def locked_get_job(_jid):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bg_jobs, "bg_get_job", locked_get_job)
    await mgr._sample_progress_once(
        job_id, {"mode": "output", "interval_seconds": 1}, out_path, None, None, False,
    )

    # 2. _trigger / _load_job_target retries transient bg_get_job lock and delivers cleanly
    real_get_job = app_db.bg_get_job
    get_calls = 0

    def flaky_get_job(jid):
        nonlocal get_calls
        get_calls += 1
        if get_calls <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_get_job(jid)

    monkeypatch.setattr(bg_jobs, "bg_get_job", flaky_get_job)
    await mgr._trigger(job_id, "done\nExit code: 0", "worker-lock", "/scope/lock", "ok")

    assert get_calls == 3
    assert app_db.bg_get_job(job_id)["status"] == "triggered"
    assert "[Background job completed]" in _delivered_text(session)


@pytest.mark.asyncio
async def test_bg_create_idempotency_dedup_conflict_and_scope_isolation(
    isolated_db, tmp_path, monkeypatch,
):
    import threading
    from types import SimpleNamespace
    from starlette.requests import Request
    from app.routes import bg as bg_routes

    work_a = tmp_path / "scope-a"
    work_b = tmp_path / "scope-b"
    work_a.mkdir()
    work_b.mkdir()
    for sid, name, scope in (
        ("s-a", "worker-a", str(work_a)),
        ("s-b", "worker-b", str(work_b)),
    ):
        app_db.save_session({
            "id": sid, "name": name, "scope": scope, "cwd": scope,
            "model": "gpt-6.2-sol", "system_prompt": "", "status": "idle",
            "session_id": None, "cost_usd": 0, "worktree_path": scope,
            "branch": "", "is_orchestrator": False, "color": "",
            "created_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
        })

    by_key = {("worker-a", str(work_a)): SimpleNamespace(id="s-a"),
              ("worker-b", str(work_b)): SimpleNamespace(id="s-b")}
    monkeypatch.setattr(bg_routes.manager, "get_by_name", lambda n, s: by_key.get((n, s)))

    started = []
    monkeypatch.setattr(bg_jobs.bg_manager, "_start_task", lambda *args, **kw: started.append(args))

    # Track get_session calls & verify offloading off the event loop thread.
    main_tid = threading.get_ident()
    get_session_threads = []
    real_get_session = app_db.get_session

    def spy_get_session(sid):
        get_session_threads.append(threading.get_ident())
        return real_get_session(sid)

    monkeypatch.setattr(app_db, "get_session", spy_get_session)
    monkeypatch.setattr(bg_jobs, "get_session", spy_get_session)

    req_a = bg_routes.BgJobCreateRequest(
        type="run", config={"command": "echo ok"}, message="done",
        target_name="worker-a", target_scope=str(work_a), created_by="orch",
        request_key="idem-key-1",
    )
    http_req = Request({"type": "http", "headers": [(b"idempotency-key", b"idem-key-1")]})

    # Concurrent replays with the same key must create exactly one job and spawn once.
    r1, r2 = await asyncio.gather(
        bg_routes.bg_job_create(req_a, http_req),
        bg_routes.bg_job_create(req_a, http_req),
    )
    assert r1["id"] == r2["id"]
    assert len(started) == 1
    assert any(r.get("deduplicated") is True for r in (r1, r2))
    # Each HTTP call did at most one get_session lookup, and all ran off the main event-loop thread.
    assert len(get_session_threads) == 2
    assert all(tid != main_tid for tid in get_session_threads)

    # Mutating internal runtime keys (_process, _progress) must not break idempotency matching.
    app_db.bg_record_process(r1["id"], {"pid": 99999, "out": "/tmp/a.out", "rc": "/tmp/a.rc"})
    r3 = await bg_routes.bg_job_create(req_a, http_req)
    assert r3["id"] == r1["id"]
    assert r3["deduplicated"] is True
    assert len(started) == 1

    # Same key + different payload in same scope -> 409 IDEMPOTENCY_CONFLICT.
    req_conflict = bg_routes.BgJobCreateRequest(
        type="run", config={"command": "echo DIFFERENT"}, message="done",
        target_name="worker-a", target_scope=str(work_a), created_by="orch",
        request_key="idem-key-1",
    )
    conflict_resp = await bg_routes.bg_job_create(req_conflict, http_req)
    assert conflict_resp.status_code == 409
    assert json.loads(conflict_resp.body)["error"] == "IDEMPOTENCY_CONFLICT"
    assert len(started) == 1

    # Same key in a DIFFERENT scope -> isolated, creates a new job cleanly.
    req_b = bg_routes.BgJobCreateRequest(
        type="run", config={"command": "echo other-scope"}, message="done",
        target_name="worker-b", target_scope=str(work_b), created_by="orch",
        request_key="idem-key-1",
    )
    r_b = await bg_routes.bg_job_create(req_b, http_req)
    assert r_b["id"] != r1["id"]
    assert not r_b.get("deduplicated")
    assert len(started) == 2


@pytest.mark.asyncio
async def test_bg_list_and_cancel_offload_db_to_worker_thread(isolated_db, monkeypatch):
    import threading
    from app.routes import bg as bg_routes

    _save_active_job("bg-offload-1", job_type="timer", config={"delay_seconds": 60})
    main_tid = threading.get_ident()
    seen_threads: dict[str, int] = {}

    real_get_jobs = app_db.bg_get_jobs
    real_get_job = bg_jobs.bg_get_job
    real_cancel_job = bg_jobs.bg_cancel_job

    def spy_get_jobs(*a, **kw):
        seen_threads["bg_get_jobs"] = threading.get_ident()
        return real_get_jobs(*a, **kw)

    def spy_get_job(*a, **kw):
        seen_threads["bg_get_job"] = threading.get_ident()
        return real_get_job(*a, **kw)

    def spy_cancel_job(*a, **kw):
        seen_threads["bg_cancel_job"] = threading.get_ident()
        return real_cancel_job(*a, **kw)

    monkeypatch.setattr(app_db, "bg_get_jobs", spy_get_jobs)
    monkeypatch.setattr(bg_jobs, "bg_get_job", spy_get_job)
    monkeypatch.setattr(bg_jobs, "bg_cancel_job", spy_cancel_job)

    jobs = await bg_routes.bg_job_list(scope="/scope/lock")
    assert any(j["id"] == "bg-offload-1" for j in jobs)
    cancel_res = await bg_routes.bg_job_cancel("bg-offload-1")
    assert cancel_res == {"ok": True}
    assert set(seen_threads) == {"bg_get_jobs", "bg_get_job", "bg_cancel_job"}
    assert all(tid != main_tid for tid in seen_threads.values())


