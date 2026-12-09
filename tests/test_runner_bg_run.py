"""End-to-end and contract tests for Zero-Downtime Step 3 PR-3B (bg_jobs run on orchestra-runner)."""
from __future__ import annotations

import ast
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import bg_jobs, db as app_db
from app.bg_jobs import BgJobManager, runner_bg_run_enabled
from app.events import MessageProvenance
from app.runner.daemon import RunnerDaemon
from app.runner.protocol import PROTOCOL_VERSION
from app.runner_client import (
    RunnerClient,
    RunnerRpcError,
    RunnerUnavailableError,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _short_sock(tmp_path: Path, name: str = "r.sock") -> Path:
    return tmp_path / name


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "runner_bg_pr3b.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    app_db.init_db()
    return db_path


@pytest.fixture
def target_env(isolated_db: Path):
    session = MagicMock()
    session.id = "s-pr3b-1"
    session.name = "worker-pr3b"
    session.scope = "/scope/pr3b"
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

    deliveries: list[dict] = []
    sm = MagicMock()
    sm.ensure_loaded_by_id = AsyncMock(return_value=session)

    async def deliver(session_id, message, *, provenance, origin_key=None, message_kind=None, **kwargs):
        assert isinstance(provenance, MessageProvenance)
        text = message.text if hasattr(message, "text") else str(message)
        deliveries.append({
            "session_id": session_id,
            "text": text,
            "provenance": provenance,
            "origin_key": origin_key,
            "message_kind": message_kind,
            "kwargs": kwargs,
        })
        await session.send(message)

    sm.send = AsyncMock(side_effect=deliver)
    return session, sm, deliveries


async def _wait_recorded(job_id: str, timeout_s: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        row = app_db.bg_get_job(job_id)
        if row:
            proc = json.loads(row["config"]).get("_process") or {}
            if proc.get("pid"):
                return proc
        await asyncio.sleep(0.02)
    pytest.fail(f"job {job_id} never recorded _process.pid")


async def _wait_settled(mgr: BgJobManager, job_id: str, timeout_s: float = 10.0) -> dict:
    task = mgr._tasks.get(job_id)
    if task is not None:
        await asyncio.wait_for(task, timeout=timeout_s)
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        row = app_db.bg_get_job(job_id)
        if row and row["status"] not in ("active", "triggering") and job_id not in mgr._tasks:
            return row
        await asyncio.sleep(0.02)
    pytest.fail(f"job {job_id} never reached terminal DB status (last={app_db.bg_get_job(job_id)})")


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ---------------------------------------------------------------------------
# 1. Static / Contract Checks (Zero threading.Lock, feature flag default)
# ---------------------------------------------------------------------------


def test_runner_client_has_no_threading_lock_and_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    src = (REPO_ROOT / "app" / "runner_client.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="app/runner_client.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "threading", "app/runner_client.py must not import threading"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "threading", "app/runner_client.py must not import from threading"
        elif isinstance(node, ast.Attribute):
            assert not (node.attr == "Lock" and isinstance(node.value, ast.Name) and node.value.id == "threading")

    monkeypatch.delenv("ORCHESTRA_RUNNER_BG_RUN", raising=False)
    assert runner_bg_run_enabled() is False
    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "0")
    assert runner_bg_run_enabled() is False
    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    assert runner_bg_run_enabled() is True


# ---------------------------------------------------------------------------
# 2. Mandatory Sign-off Test: Multi-Second bg_create(type="run") Survives
#    Full Web Restart via RunnerDaemon & Delivers Exact V-919 Output Once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signoff_runner_bg_run_survives_web_restart_with_rc0_and_exact_output(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path)
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setattr(bg_jobs, "_ADOPT_POLL_INTERVAL", 0.05)

    gate = tmp_path / "release.gate"
    started_flag = tmp_path / "started.flag"
    script = tmp_path / "survive_restart.py"
    script.write_text(
        "import os, sys, time\n"
        "started, gate = sys.argv[1], sys.argv[2]\n"
        "print('phase-1-before-restart', flush=True)\n"
        "open(started, 'w').write('ready')\n"
        "deadline = time.time() + 15\n"
        "while not os.path.exists(gate) and time.time() < deadline:\n"
        "    time.sleep(0.05)\n"
        "print('phase-2-after-restart', flush=True)\n",
        encoding="utf-8",
    )

    old_mgr = BgJobManager()
    old_mgr.set_session_manager(sm)
    new_mgr: BgJobManager | None = None
    try:
        created = await old_mgr.create(
            "run",
            {"command": f"{sys.executable} -u {script} {started_flag} {gate}"},
            "signoff multi-second run",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=60,
        )
        job_id = created["id"]
        proc_meta = await _wait_recorded(job_id)
        assert proc_meta["executor"] == "runner"
        assert proc_meta["runner_job_id"] == f"bg:{job_id}"
        assert proc_meta["runner_instance_id"] == daemon.instance_id
        assert proc_meta["pid"] > 1

        # Wait until script actually flushed phase-1 output.
        for _ in range(100):
            if started_flag.exists():
                break
            await asyncio.sleep(0.02)
        assert started_flag.exists()

        # Simulate orchestra-web restart: shut down old BgJobManager + close its RunnerClient
        # without touching the live RunnerDaemon.
        await old_mgr.shutdown()
        assert old_mgr._runner_client is None
        await asyncio.sleep(0.15)

        # Remote runner job MUST still be alive!
        assert _pid_alive(proc_meta["pid"])
        runner_jobs = daemon.bg.list_jobs()
        assert len(runner_jobs) == 1
        assert runner_jobs[0]["job_id"] == f"bg:{job_id}"
        assert runner_jobs[0]["state"] == "running"

        # Start brand-new BgJobManager against the same DB & live RunnerDaemon.
        new_mgr = BgJobManager()
        new_mgr.set_session_manager(sm)
        await new_mgr.recover_active_jobs()
        assert job_id in new_mgr._tasks

        # Let the surviving process finish after re-adoption.
        gate.write_text("go", encoding="utf-8")
        row = await _wait_settled(new_mgr, job_id)

        assert row["status"] == "triggered"
        assert not row.get("error")
        assert len(deliveries) == 1
        d = deliveries[0]
        assert "[Background job completed]" in d["text"]
        assert "Exit code: 0" in d["text"]
        assert "phase-1-before-restart" in d["text"]
        assert "phase-2-after-restart" in d["text"]
        assert "INTERRUPTED" not in d["text"]
        assert d["origin_key"] == f"bg:{job_id}:completed"
        assert d["message_kind"] == "background_task"
        # V-919 run files cleaned up after terminal delivery.
        assert not Path(proc_meta["out"]).exists()
        assert not Path(proc_meta["rc"]).exists()
    finally:
        gate.write_text("go", encoding="utf-8")
        if new_mgr is not None:
            await new_mgr.shutdown()
        await daemon.stop()


# ---------------------------------------------------------------------------
# 3. Detached Completion While Web Is Down (rc=0 and rc=7) + Missing _process Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 7])
async def test_runner_bg_run_finishes_while_web_is_down_and_delivers_on_recovery(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path, f"r-{exit_code}.sock")
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / f"state-{exit_code}", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setattr(bg_jobs, "_ADOPT_POLL_INTERVAL", 0.05)

    old_mgr = BgJobManager()
    old_mgr.set_session_manager(sm)
    new_mgr: BgJobManager | None = None
    try:
        cmd = (
            f"{sys.executable} -u -c "
            f"'import sys, time; print(\"detached-start\"); time.sleep(0.25); "
            f"print(\"detached-end\"); sys.exit({exit_code})'"
        )
        created = await old_mgr.create(
            "run", {"command": cmd}, "detached exit test",
            session.id, session.name, session.scope, "orchestra-cto", timeout_seconds=30,
        )
        job_id = created["id"]
        proc_meta = await _wait_recorded(job_id)

        # Web goes down while job is still running.
        await old_mgr.shutdown()

        # Wait until runner finishes job completely while web is offline.
        rc_path = Path(proc_meta["rc"])
        for _ in range(100):
            if rc_path.exists():
                break
            await asyncio.sleep(0.05)
        assert rc_path.read_text(encoding="ascii") == f"{exit_code}\n"

        # New web boots and recovers active jobs.
        new_mgr = BgJobManager()
        new_mgr.set_session_manager(sm)
        await new_mgr.recover_active_jobs()
        assert job_id in new_mgr._tasks
        row = await _wait_settled(new_mgr, job_id)

        assert len(deliveries) == 1
        text = deliveries[0]["text"]
        assert "detached-start" in text and "detached-end" in text
        if exit_code == 0:
            assert row["status"] == "triggered"
            assert "[Background job completed]" in text
            assert "Exit code: 0" in text
        else:
            assert row["status"] == "failed"
            assert "[Background job FAILED]" in text
            assert f"exit code {exit_code}" in text
    finally:
        if new_mgr is not None:
            await new_mgr.shutdown()
        await daemon.stop()


@pytest.mark.asyncio
async def test_recover_active_jobs_reattaches_via_bg_list_if_crash_before_record_process(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path)
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setattr(bg_jobs, "_ADOPT_POLL_INTERVAL", 0.05)

    job_id = "bg-pre-record-1"
    out_path, rc_path = bg_jobs._run_files(job_id)
    now = datetime.now(timezone.utc)
    app_db.bg_save_job({
        "id": job_id,
        "type": "run",
        "config": json.dumps({"command": "echo recovered-via-list"}),
        "message": "pre-record recovery",
        "target_session_id": session.id,
        "target_name": session.name,
        "target_scope": session.scope,
        "created_by_name": "orchestra-cto",
        "status": "active",
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "trigger_at": None,
        "created_at": now.isoformat(),
        "last_output": "",
    })

    # Spawn directly on runner (simulating web crash between bg/spawn and bg_record_process).
    direct = RunnerClient(socket_path=sock)
    new_mgr = BgJobManager()
    new_mgr.set_session_manager(sm)
    try:
        await direct.bg_spawn(
            job_id=f"bg:{job_id}",
            cmd=[sys.executable, "-c", "import time; time.sleep(0.15); print('recovered-via-bg-list')"],
            stdout_path=out_path,
            rc_path=rc_path,
            timeout_s=30.0,
        )
        await direct.close()

        await new_mgr.recover_active_jobs()
        assert job_id in new_mgr._tasks
        row = await _wait_settled(new_mgr, job_id)

        assert row["status"] == "triggered"
        assert len(deliveries) == 1
        assert "recovered-via-bg-list" in deliveries[0]["text"]
        assert "Exit code: 0" in deliveries[0]["text"]
    finally:
        await direct.close()
        await new_mgr.shutdown()
        await daemon.stop()


# ---------------------------------------------------------------------------
# 4. bg_cancel Kills Remote Runner Process Cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bg_cancel_kills_remote_runner_process_cleanly(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path)
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    try:
        created = await mgr.create(
            "run",
            {"command": f"{sys.executable} -c 'import time; time.sleep(60)'"},
            "cancellable runner job",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=120,
        )
        job_id = created["id"]
        proc_meta = await _wait_recorded(job_id)
        pid = proc_meta["pid"]
        assert _pid_alive(pid)

        res = await mgr.cancel(job_id)
        assert res == {"ok": True}

        # Wait briefly for process table to clear.
        for _ in range(50):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid), "bg_cancel left remote runner process alive"

        st = daemon.bg.status(job_id=f"bg:{job_id}")
        assert st["state"] == "killed"
        assert len(deliveries) == 1
        assert "[Background job INTERRUPTED]" in deliveries[0]["text"]
    finally:
        await mgr.shutdown()
        await daemon.stop()


# ---------------------------------------------------------------------------
# 5. ORCHESTRA_RUNNER_BG_RUN=0 (Default) Uses Legacy Path Without Runner Socket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_disabled_uses_legacy_local_path_without_touching_runner(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "0")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(tmp_path / "does-not-exist.sock"))

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    try:
        created = await mgr.create(
            "run",
            {"command": f"{sys.executable} -c 'print(\"legacy-local-ok\")'"},
            "legacy path test",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=30,
        )
        job_id = created["id"]
        row = await _wait_settled(mgr, job_id)

        assert mgr._runner_client is None, "legacy path must never instantiate RunnerClient"
        assert row["status"] == "triggered"
        proc_meta = json.loads(row["config"]).get("_process") or {}
        assert "executor" not in proc_meta
        assert len(deliveries) == 1
        assert "[Background job completed]" in deliveries[0]["text"]
        assert "legacy-local-ok" in deliveries[0]["text"]
    finally:
        await mgr.shutdown()


# ---------------------------------------------------------------------------
# 6. Runner Unavailable When ORCHESTRA_RUNNER_BG_RUN=1 -> Honest Structured Error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_unavailable_fails_honestly_without_silent_local_fallback(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    missing_sock = tmp_path / "missing-runner.sock"
    marker = tmp_path / "should_never_run.txt"

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(missing_sock))

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    try:
        created = await mgr.create(
            "run",
            {"command": f"{sys.executable} -c 'open({str(marker)!r}, \"w\").write(\"ran\")'"},
            "unavailable runner job",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=30,
        )
        job_id = created["id"]
        row = await _wait_settled(mgr, job_id)

        assert not marker.exists(), "must not silently fall back to local execution"
        assert row["status"] == "failed"
        assert "runner_unavailable" in (row.get("error") or "")
        assert len(deliveries) == 1
        assert "[Background job FAILED]" in deliveries[0]["text"]
        assert "runner_unavailable" in deliveries[0]["text"]
    finally:
        await mgr.shutdown()


# ---------------------------------------------------------------------------
# 7. V-1406 SQLite Lock Resilience With Runner-Backed Run Job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_bg_run_preserves_v1406_sqlite_lock_resilience(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path)
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setattr(bg_jobs, "OUTPUT_PROGRESS_INTERVAL", 0.03)
    monkeypatch.setattr(bg_jobs, "_RUNNER_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(bg_jobs, "_DB_LOCK_RETRY_BASE_DELAY", 0.005)
    monkeypatch.setattr(bg_jobs, "_DB_LOCK_RETRY_MAX_DELAY", 0.02)

    release_file = tmp_path / "release_lock.flag"
    script_file = tmp_path / "runner_lock_child.py"
    script_file.write_text(
        "import os, sys, time\n"
        "flag = sys.argv[1]\n"
        "print('runner-lock-start', flush=True)\n"
        "deadline = time.time() + 5\n"
        "while not os.path.exists(flag) and time.time() < deadline:\n"
        "    time.sleep(0.02)\n"
        "print('runner-lock-done', flush=True)\n",
        encoding="utf-8",
    )

    real_record = app_db.bg_record_process
    real_claim = app_db.bg_claim_trigger
    real_finish = app_db.bg_finish_trigger
    counts = {"output": 0, "record": 0, "claim": 0, "finish": 0}

    def locked_output(_jid, _out):
        counts["output"] += 1
        if counts["output"] >= 3:
            release_file.write_text("go", encoding="utf-8")
        raise sqlite3.OperationalError("database is locked")

    def flaky_record(jid, proc):
        counts["record"] += 1
        if counts["record"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_record(jid, proc)

    def flaky_claim(jid):
        counts["claim"] += 1
        if counts["claim"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_claim(jid)

    def flaky_finish(jid, out=""):
        counts["finish"] += 1
        if counts["finish"] <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_finish(jid, out)

    monkeypatch.setattr(bg_jobs, "bg_update_output", locked_output)
    monkeypatch.setattr(bg_jobs, "bg_record_process", flaky_record)
    monkeypatch.setattr(bg_jobs, "bg_claim_trigger", flaky_claim)
    monkeypatch.setattr(bg_jobs, "bg_finish_trigger", flaky_finish)
    caplog.set_level("WARNING", logger="app.bg_jobs")

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    try:
        created = await mgr.create(
            "run",
            {"command": f"{sys.executable} -u {script_file} {release_file}"},
            "runner lock resilience",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=15,
        )
        job_id = created["id"]
        row = await _wait_settled(mgr, job_id)

        assert counts["output"] >= 3
        assert counts["record"] == 3
        assert counts["claim"] == 3
        assert counts["finish"] == 3
        assert row["status"] == "triggered"
        assert len(deliveries) == 1
        assert "[Background job completed]" in deliveries[0]["text"]
        assert "Exit code: 0" in deliveries[0]["text"]
        assert "runner-lock-done" in deliveries[0]["text"]
        assert any("skipping telemetry write bg_update_output" in r.message for r in caplog.records)
    finally:
        release_file.write_text("go", encoding="utf-8")
        await mgr.shutdown()
        await daemon.stop()


# ---------------------------------------------------------------------------
# 8. Timeout Enforcement & RunnerClient Reconnect / Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_bg_run_timeout_kills_remote_job_and_notifies(
    target_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sm, deliveries = target_env
    sock = _short_sock(tmp_path)
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "runner-state", gc_interval_s=0)
    await daemon.start()

    monkeypatch.setenv("ORCHESTRA_RUNNER_BG_RUN", "1")
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))

    mgr = BgJobManager()
    mgr.set_session_manager(sm)
    try:
        created = await mgr.create(
            "run",
            {"command": f"{sys.executable} -u -c 'import time; print(\"hung\", flush=True); time.sleep(30)'"},
            "timeout job",
            session.id,
            session.name,
            session.scope,
            "orchestra-cto",
            timeout_seconds=1,
        )
        job_id = created["id"]
        proc_meta = await _wait_recorded(job_id)
        row = await _wait_settled(mgr, job_id, timeout_s=10.0)

        assert row["status"] == "expired"
        assert len(deliveries) == 1
        assert "[Background job TIMED OUT]" in deliveries[0]["text"]
        assert "hung" in deliveries[0]["text"]
        for _ in range(50):
            if not _pid_alive(proc_meta["pid"]):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(proc_meta["pid"])
    finally:
        await mgr.shutdown()
        await daemon.stop()


@pytest.mark.asyncio
async def test_runner_client_hello_idempotent_spawn_and_auto_reconnect(tmp_path: Path) -> None:
    sock = _short_sock(tmp_path)
    state_dir = tmp_path / "runner-state"
    daemon1 = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
    await daemon1.start()

    client = RunnerClient(socket_path=sock, controller_id="test-web", controller_epoch=42, timeout_s=5.0)
    daemon2: RunnerDaemon | None = None
    try:
        hello1 = await client.hello()
        assert hello1["protocol_version"] == PROTOCOL_VERSION
        assert hello1["instance_id"] == daemon1.instance_id
        assert hello1["controller_generation"] == 1
        assert "bg" in client.capabilities

        # Idempotent bg/spawn with same reservation key + conflict on changed cmd.
        out_p, rc_p = tmp_path / "c.out", tmp_path / "c.rc"
        cmd = [sys.executable, "-c", "print('idem-ok')"]
        s1 = await client.bg_spawn(job_id="bg:client-idem", cmd=cmd, stdout_path=out_p, rc_path=rc_p)
        s2 = await client.bg_spawn(job_id="bg:client-idem", cmd=cmd, stdout_path=out_p, rc_path=rc_p)
        assert s1["idempotent"] is False and s2["idempotent"] is True
        assert s1["pid"] == s2["pid"]

        with pytest.raises(RunnerRpcError) as conflict_exc:
            await client.bg_spawn(
                job_id="bg:client-idem",
                cmd=[sys.executable, "-c", "print('different')"],
                stdout_path=out_p,
                rc_path=rc_p,
            )
        assert conflict_exc.value.is_conflict

        # Simulate daemon restart -> old socket drops -> client auto-reconnects cleanly!
        await daemon1.stop()
        daemon2 = RunnerDaemon(socket_path=sock, state_dir=state_dir, gc_interval_s=0)
        await daemon2.start()

        listed = await client.bg_list()
        assert listed["instance_id"] == daemon2.instance_id
        assert client.instance_id == daemon2.instance_id
        assert listed["jobs"] == []

        # Unavailable socket raises RunnerUnavailableError cleanly.
        bad = RunnerClient(socket_path=tmp_path / "no-such.sock", timeout_s=1.0, connect_timeout_s=1.0)
        with pytest.raises(RunnerUnavailableError):
            await bad.bg_list()
        await bad.close()
    finally:
        await client.close()
        if daemon2 is not None:
            await daemon2.stop()
        else:
            await daemon1.stop()
