"""Background wait reconciliation against an isolated, persisted job queue."""

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import bg_watchdog, db, mailbox
from app.bg_jobs import BgJobManager
from app.events import MessageProvenance
from app.session_state import AgentStatus

pytestmark = pytest.mark.asyncio


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.delenv("ORCHESTRA_RUNNER_BG_RUN", raising=False)
    db.init_db()
    s = SimpleNamespace(
        id="sid", name="worker", scope="/project", parent_name="", last_task_sender="",
        status=AgentStatus.WAITING, _hibernate=SimpleNamespace(schedule=Mock()),
        _persist=Mock(), _turn_gen=1,
    )
    db.save_session({
        "id": s.id, "name": s.name, "scope": s.scope, "cwd": s.scope, "model": "test",
        "system_prompt": "", "status": s.status.value, "session_id": None, "cost_usd": 0,
        "worktree_path": "", "branch": "", "is_orchestrator": False, "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
    })
    manager = SimpleNamespace(sessions={s.id: s}, ensure_loaded_by_id=AsyncMock(return_value=s),
                              send=AsyncMock())
    jobs = BgJobManager()
    jobs.set_session_manager(manager)
    return jobs, s, manager


def _save(jid="job", kind="run", *, process=None, overdue=False):
    now = datetime.now(timezone.utc)
    config = {"command": "must not execute"}
    if process:
        config["_process"] = process
    db.bg_save_job({
        "id": jid, "type": kind, "config": json.dumps(config), "message": "private request",
        "target_session_id": "sid", "target_name": "worker", "target_scope": "/project",
        "created_by_name": "worker", "status": "active",
        "expires_at": (now + timedelta(hours=-1 if overdue else 2)).isoformat(),
        "trigger_at": None, "created_at": (now - timedelta(hours=2)).isoformat(),
        "last_output": "private output",
    })


def _errors():
    with db._conn() as c:
        return [r[0] for r in c.execute("SELECT content FROM logs WHERE session_id='sid' AND type='error' ORDER BY id")]


async def _check(jobs):
    await jobs.watchdog.check()
    await jobs.watchdog.check()


@pytest.mark.parametrize("loaded", [True, False])
async def test_orphan_wait_returns_to_idle_once_without_loading_or_waking(env, caplog, loaded):
    jobs, s, manager = env
    _save("reminder", "cron")
    if not loaded:
        manager.sessions.clear()
    await jobs.watchdog.check()
    assert db.get_session(s.id)["status"] == "waiting"
    await _check(jobs)
    assert db.get_session(s.id)["status"] == "idle"
    if loaded:
        assert s.status == AgentStatus.IDLE
        s._hibernate.schedule.assert_called_once()
    assert len(_errors()) == 1 and _errors()[0] in caplog.text
    manager.send.assert_not_awaited()
    manager.ensure_loaded_by_id.assert_not_awaited()


@pytest.mark.parametrize("state", [
    "cron_command", "file", "timer", "merge", "triggering", "watcher", "runner", "process",
    "queued", "quota", "mailbox", "compact", "running", "resume", "attachment",
])
async def test_quiet_and_queued_work_is_untouched(env, state):
    jobs, s, manager = env
    if state in ("cron_command", "file", "timer", "merge"):
        _save(kind=state)
    elif state in ("watcher", "runner", "process", "triggering"):
        _save()
        if state == "watcher":
            jobs._tasks["job"] = asyncio.current_task()
        elif state == "runner":
            jobs._runner_jobs["job"] = "bg:job"
        elif state == "process":
            jobs._procs["job"] = SimpleNamespace(returncode=None)
        else:
            db.bg_claim_trigger("job")
    elif state == "queued":
        s._pending_messages = ["result"]
    elif state == "compact":
        s._compacting = True
    elif state == "running":
        s.status = AgentStatus.RUNNING
    elif state == "resume":
        s._restart_cut_pending = True
    elif state == "mailbox":
        mailbox.enqueue(s.name, s.scope, "job", "result",
                        provenance=MessageProvenance("background_task", ("job",), "completed", "job"))
    elif state == "quota":
        with db._conn() as c:
            c.execute("""INSERT INTO message_deliveries VALUES
                (NULL,'id',1,NULL,'','','','','sid','','','','','','',NULL,0,'platform','{}',
                 'hash','WAITING_QUOTA',NULL,NULL,NULL,'','')""")
    else:
        with db._conn() as c:
            c.execute("INSERT INTO runtime_attachments VALUES ('sid','test','turn','running','{}','','')")
    await _check(jobs)
    assert db.get_session(s.id)["status"] == "waiting"
    assert not _errors()
    manager.send.assert_not_awaited()


@pytest.mark.parametrize("done", [True, False])
async def test_missing_run_watcher_is_reported_once_and_never_reexecutes(env, caplog, done):
    jobs, s, manager = env
    _save()
    jobs._start_task = Mock(side_effect=AssertionError("unexpected spawn"))
    if done:
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        jobs._tasks["job"] = task
    await _check(jobs)
    await _check(jobs)
    assert db.bg_get_job("job")["status"] == "failed"
    manager.send.assert_awaited_once()
    assert manager.send.await_args.kwargs["provenance"].subtype == "interrupted"
    assert len(_errors()) == 1 and _errors()[0] in caplog.text
    assert "watcher" in _errors()[0] and "private" not in _errors()[0]


async def test_dead_observer_with_exit_record_adopts_result_once(env, tmp_path):
    jobs, s, manager = env
    rc, out = tmp_path / "exit", tmp_path / "stdout"
    rc.write_text("0")
    out.write_text("done")
    _save(process={"rc": str(rc), "out": str(out)})
    jobs._run_exec = AsyncMock(side_effect=AssertionError("unexpected restart"))
    await _check(jobs)
    await jobs._tasks["job"]
    assert db.bg_get_job("job")["status"] == "triggered"
    manager.send.assert_awaited_once()
    jobs._run_exec.assert_not_awaited()
    assert not _errors()


@pytest.mark.parametrize("outcome", ["failed", "timed_out", "interrupted"])
@pytest.mark.parametrize("exc", [RuntimeError, asyncio.CancelledError])
async def test_undelivered_terminal_wake_is_visible_but_never_replayed(env, caplog, outcome, exc):
    jobs, s, manager = env
    _save()
    manager.send.side_effect = exc("private output")
    jobs._report_undelivered_job = AsyncMock()
    args = ("job", "private request", s.name, s.scope)
    async def notify():
        if outcome == "failed":
            await jobs._fail_notify(*args, "private failure")
        elif outcome == "timed_out":
            await jobs._expire_notify(*args, 900)
        else:
            await jobs._interrupt_run_notify(*args)
    if exc is asyncio.CancelledError:
        with pytest.raises(exc):
            await notify()
    else:
        await notify()
        jobs._report_undelivered_job.assert_awaited_once()
    assert len(_errors()) == 1
    await notify()
    await _check(jobs)
    await jobs.restore_from_db()
    manager.send.assert_awaited_once()
    assert db.get_session(s.id)["status"] == "idle"
    assert len(_errors()) == 1 and _errors()[0] in caplog.text
    assert outcome.replace("_", " ") in _errors()[0]
    assert "private" not in _errors()[0] and "private" not in caplog.text


@pytest.mark.parametrize("kind", ["file", "run"])
async def test_intentional_cancel_is_quiet_even_with_late_terminal_callbacks(env, kind):
    jobs, s, manager = env
    _save(kind=kind)
    await jobs.cancel("job")
    await jobs._expire_notify("job", "", s.name, s.scope, 42)
    await jobs._fail_notify("job", "", s.name, s.scope, "late")
    await _check(jobs)
    assert manager.send.await_count == int(kind == "run")
    assert s.status == AgentStatus.IDLE and not _errors()
    assert db.bg_get_job("job")["status"] == "cancelled"


async def test_restart_expiry_never_steals_trigger_or_sends_two_terminal_wakes(env):
    jobs, s, manager = env
    _save("claimed", overdue=True)
    _save("expired", overdue=True)
    assert db.bg_claim_trigger("claimed")
    with db._conn() as c:
        c.execute("UPDATE bg_jobs SET triggered_at='2001-01-01' WHERE id='claimed'")
    await jobs._fail_notify("claimed", "", s.name, s.scope, "late")
    await jobs.restore_from_db()
    await jobs.restore_from_db()
    assert [(a.kwargs["provenance"].ref, a.kwargs["provenance"].subtype)
            for a in manager.send.await_args_list] == [("expired", "timed_out"), ("claimed", "completed")]


async def test_watchdog_is_single_stoppable_task_and_checks_off_loop(env, monkeypatch):
    jobs, s, manager = env
    loop_thread = threading.get_ident()
    original = db._conn
    def off_loop(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        return original(*args, **kwargs)
    monkeypatch.setattr(db, "_conn", off_loop)
    await _check(jobs)
    assert s.status == AgentStatus.IDLE
    jobs.watchdog.start()
    task = jobs.watchdog.task
    jobs.watchdog.start()
    assert jobs.watchdog.task is task
    await jobs.shutdown()
    assert task.cancelled()


@pytest.mark.parametrize("outcome", ["failed", "expired"])
async def test_boot_idle_reset_does_not_hide_unreported_terminal_run(env, outcome, caplog):
    from app.manager import SessionManager

    jobs, s, _ = env
    _save()
    if outcome == "failed":
        db.bg_fail_job("job", "private failure")
    else:
        db.bg_expire_job("job")
    manager = SessionManager()
    manager.reconcile_live_colors = Mock()
    manager.send = AsyncMock()
    await manager.auto_resume_all()
    assert db.get_session(s.id)["status"] == "idle"
    jobs.set_session_manager(manager)
    await jobs.restore_from_db()
    await jobs.restore_from_db()
    manager.send.assert_not_awaited()
    assert len(_errors()) == 1 and _errors()[0] in caplog.text
    assert ("failed" if outcome == "failed" else "timed out") in _errors()[0]
    assert "private" not in _errors()[0]


@pytest.mark.parametrize("evidence", ["legacy_log", "dispatch", "mailbox"])
async def test_ambiguous_dispatch_not_replayed_and_queued_wake_has_one_owner(env, evidence, caplog):
    jobs, s, manager = env
    _save()
    if evidence == "dispatch":
        manager.send.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await jobs._trigger("job", "", s.name, s.scope, "private final result")
        assert db.bg_get_job("job")["last_output"] == "private final result"
    else:
        assert db.bg_claim_trigger("job")
        wake = jobs._terminal_message("job", "completed", "private result")
        if evidence == "legacy_log":
            db.add_log(s.id, datetime.now(timezone.utc), "user_message", wake.text,
                       wake.event_id, provenance=wake.provenance)
        else:
            mailbox.enqueue(s.name, s.scope, "job", wake.text, provenance=wake.provenance)
    manager.send.reset_mock()
    await jobs.restore_from_db()
    await jobs.restore_from_db()
    await _check(jobs)
    manager.send.assert_not_awaited()
    if evidence == "mailbox":
        assert db.bg_get_job("job")["status"] == "triggered"
        assert not _errors()
    else:
        assert db.bg_get_job("job")["status"] == "failed"
        assert len(_errors()) == 1 and _errors()[0] in caplog.text
        assert "uncertain" in _errors()[0] and "private" not in _errors()[0]


async def test_new_job_between_observation_and_repair_keeps_wait(env, monkeypatch):
    jobs, s, manager = env
    await jobs.watchdog.check()
    original = bg_watchdog._release
    def race(wait):
        _save("late", "file")
        return original(wait)
    monkeypatch.setattr(bg_watchdog, "_release", race)
    await jobs.watchdog.check()
    assert s.status == AgentStatus.WAITING and db.get_session(s.id)["status"] == "waiting"
    assert not _errors()


async def test_existing_runner_is_observed_without_spawn_or_alert(env, tmp_path):
    jobs, s, manager = env
    _save(process={"executor": "runner", "runner_job_id": "bg:job",
                   "out": str(tmp_path / "out"), "rc": str(tmp_path / "rc")})
    entered = asyncio.Event()
    release = asyncio.Event()

    async def status(jid):
        entered.set()
        await release.wait()
        return {"state": "exited", "exit_code": 0}

    runner = SimpleNamespace(bg_status=AsyncMock(side_effect=status), bg_spawn=AsyncMock())
    jobs._runner_client = runner
    await _check(jobs)
    await asyncio.wait_for(entered.wait(), 1)
    task = jobs._tasks["job"]
    await _check(jobs)
    runner.bg_spawn.assert_not_awaited()
    runner.bg_status.assert_awaited_once_with("bg:job")
    manager.send.assert_not_awaited()
    assert not _errors()
    release.set()
    await task
    manager.send.assert_awaited_once()


def _age_claim(seconds):
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with db._conn() as c:
        c.execute("UPDATE bg_jobs SET triggered_at=? WHERE id='job'", (stamp,))


@pytest.mark.parametrize("owner", ["task", "runner", "process", "missing_claim"])
async def test_overdue_run_warns_once_and_leaves_late_delivery_to_owner(env, caplog, owner):
    jobs, s, manager = env
    _save(overdue=owner != "missing_claim")
    if owner == "missing_claim":
        assert db.bg_claim_trigger("job")
        _age_claim(180)  # The execution deadline is still hours away.
    elif owner == "runner":
        jobs._runner_jobs["job"] = "bg:job"
    elif owner == "process":
        jobs._procs["job"] = SimpleNamespace(returncode=None)
    else:
        jobs._tasks["job"] = asyncio.current_task()
    jobs._start_task = Mock()
    before = db.bg_get_job("job")
    await jobs.watchdog.check()
    assert not _errors()
    await _check(jobs)
    await _check(jobs)
    assert db.bg_get_job("job") == before
    assert len(_errors()) == 1 and caplog.text.count(_errors()[0]) == 1
    assert ("delivery" if owner == "missing_claim" else "deadline") in _errors()[0]
    assert "private" not in caplog.text
    assert s.status == AgentStatus.WAITING
    jobs._start_task.assert_not_called()
    manager.send.assert_not_awaited()
    if owner == "missing_claim":
        await jobs.restore_from_db()
    else:
        await jobs._trigger("job", "late completion", s.name, s.scope, "result")
    manager.send.assert_awaited_once()
    assert manager.send.await_args.kwargs["provenance"].subtype == "completed"
    assert db.bg_get_job("job")["status"] == "triggered"


@pytest.mark.parametrize("case", ["grace", "recent_claim", "owned_claim", "pending", "queued", "non_run"])
async def test_grace_period_owned_delivery_and_queued_wake_stay_quiet(env, case):
    jobs, s, manager = env
    _save(kind="file" if case == "non_run" else "run", overdue=True)
    if case == "grace":
        jobs._tasks["job"] = asyncio.current_task()
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat()
        with db._conn() as c:
            c.execute("UPDATE bg_jobs SET expires_at=? WHERE id='job'", (stamp,))
    elif case != "non_run":
        assert db.bg_claim_trigger("job")
        _age_claim(90 if case == "recent_claim" else 600)
        if case == "owned_claim":
            jobs._tasks["job"] = asyncio.current_task()
            bg_watchdog.begin_dispatch("job", "pending")
        elif case == "pending":
            s._pending_messages = ["pending"]
        elif case == "queued":
            mailbox.enqueue(s.name, s.scope, "job", "queued",
                            provenance=MessageProvenance("background_task", ("job",), "completed", "job"))
    before = db.bg_get_job("job")
    await _check(jobs)
    await _check(jobs)
    assert not _errors()
    if case == "queued":
        assert db.bg_get_job("job")["status"] == "triggered"
    else:
        assert db.bg_get_job("job") == before
    manager.send.assert_not_awaited()


async def test_overdue_notice_never_hides_later_failed_wake(env):
    jobs, s, manager = env
    _save(overdue=True)
    jobs._tasks["job"] = asyncio.current_task()
    await _check(jobs)
    assert len(_errors()) == 1
    manager.send.side_effect = RuntimeError("private")
    jobs._report_undelivered_job = AsyncMock()
    await jobs._expire_notify("job", "", s.name, s.scope, 900)
    jobs._tasks.clear()
    await _check(jobs)
    assert len(_errors()) == 2 and "timed out" in _errors()[1]
    manager.send.assert_awaited_once()


async def test_completion_between_deadline_snapshot_and_notice_wins(env, monkeypatch):
    jobs, s, manager = env
    _save(overdue=True)
    jobs._tasks["job"] = asyncio.current_task()
    original = bg_watchdog._overdue_notice

    def complete(run):
        assert db.bg_claim_trigger("job")
        db.bg_finish_trigger("job", "ok")
        return original(run)

    monkeypatch.setattr(bg_watchdog, "_overdue_notice", complete)
    await _check(jobs)
    assert db.bg_get_job("job")["status"] == "triggered"
    assert not _errors()


async def test_hibernation_survives_wait_release_without_wake(env):
    jobs, s, manager = env
    s._hibernated = True
    s._pending_messages = ["wake"]
    await _check(jobs)
    assert s.status == AgentStatus.WAITING and not _errors()
    s._pending_messages.clear()
    await _check(jobs)
    assert s._hibernated and s.status == AgentStatus.IDLE
    assert db.get_session(s.id)["status"] == "idle"
    assert len(_errors()) == 1
    s._hibernate.schedule.assert_not_called()
    manager.send.assert_not_awaited()
    manager.ensure_loaded_by_id.assert_not_awaited()


async def test_claim_with_missing_timestamp_falls_back_to_command_deadline(env, caplog):
    jobs, s, manager = env
    _save(overdue=True)
    assert db.bg_claim_trigger("job")
    with db._conn() as c:
        c.execute("UPDATE bg_jobs SET triggered_at=NULL WHERE id='job'")
    await _check(jobs)
    jobs.watchdog = bg_watchdog.BackgroundWatchdog(jobs)
    await _check(jobs)
    assert len(_errors()) == 1 and caplog.text.count(_errors()[0]) == 1
    assert db.bg_get_job("job")["status"] == "triggering"
    manager.send.assert_not_awaited()


async def test_replaced_session_needs_fresh_confirmation(env):
    jobs, s, manager = env
    await jobs.watchdog.check()
    replacement = SimpleNamespace(**vars(s))
    manager.sessions[s.id] = replacement
    await jobs.watchdog.check()
    assert replacement.status == AgentStatus.WAITING
    assert db.get_session(s.id)["status"] == "waiting"
    assert not _errors()


@pytest.mark.parametrize("how", ["cancel", "session", "replace"])
async def test_cancellation_after_recovery_read_prevents_runner_adoption(
        env, tmp_path, monkeypatch, how):
    from app import bg_jobs

    jobs, s, manager = env
    _save(process={"executor": "runner", "runner_job_id": "bg:job",
                   "out": str(tmp_path / "out"), "rc": str(tmp_path / "rc")})
    with db._conn() as c:
        c.execute("UPDATE bg_jobs SET config=json_set(config,'$.replace_key','key')")
    runner = SimpleNamespace(bg_kill=AsyncMock(), bg_status=AsyncMock(return_value={"state": "exited"}),
                             bg_spawn=AsyncMock())
    jobs._runner_client = runner
    jobs._report_undelivered_job = AsyncMock()
    jobs._start_task = Mock(wraps=jobs._start_task)

    # Pause just this reader after SQLite has released its connection. Cancellation
    # must commit and clean up without waiting for the watchdog to resume.
    read = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = bg_jobs.bg_get_job

    def read_then_pause(jid):
        row = original(jid)
        if jid == "job" and not read.is_set():
            loop.call_soon_threadsafe(read.set)
            assert release.wait(3)
        return row

    monkeypatch.setattr(bg_jobs, "bg_get_job", read_then_pause)
    task = asyncio.create_task(jobs._recover_missing_run("job"))
    replacement_id = None
    try:
        await asyncio.wait_for(read.wait(), 1)
        if how == "cancel":
            assert (await asyncio.wait_for(jobs.cancel("job"), 1))["ok"]
        elif how == "session":
            await asyncio.wait_for(jobs.cancel_by_session(s.id), 1)
        else:
            result = await jobs.create("timer", {"delay_seconds": 3600}, "next",
                                       s.id, s.name, s.scope, s.name, replace_key="key")
            assert result["status"] == "active"
            replacement_id = result["id"]
        assert db.bg_get_job("job")["status"] == "cancelled"
    finally:
        release.set()
        await asyncio.wait_for(task, 1)
        await asyncio.sleep(0)
        if replacement_id:
            await jobs.cancel(replacement_id)
    assert all(call.args[0] != "job" for call in jobs._start_task.call_args_list)
    runner.bg_status.assert_not_awaited()
    runner.bg_spawn.assert_not_awaited()
    assert manager.send.await_count == int(how == "cancel")
