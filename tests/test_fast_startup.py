"""V-1359: fast startup KV-gated migrations, slow-phase logging, background delivery recovery, and deferred restart wake."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import pytest

from app import db, main as app_main
from app.manager import SessionManager


def _patch_minimal_lifespan(monkeypatch, tmp_path):
    """Patch external dependencies of app_main.lifespan so it runs purely on isolated tmp_path."""
    async def noop(*_args, **_kwargs):
        return None

    async def idle(*_args, **_kwargs):
        await asyncio.Event().wait()

    db_path = tmp_path / "fast-startup.sqlite"
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(app_main, "init_db", lambda: db.init_db())
    monkeypatch.setattr(app_main, "schedule_restart_inbox_drain", lambda: None)
    monkeypatch.setattr(app_main, "schedule_message_failure_notice_recovery", lambda: None)
    monkeypatch.setattr(app_main, "schedule_file_failure_notice_recovery", lambda: None)
    monkeypatch.setattr(app_main, "_restart_inbox_drain", None)
    monkeypatch.setattr(app_main, "_delivery_recovery_task", None)
    monkeypatch.setattr(app_main, "_start_bridge_background", idle)

    from app import (
        artifacts,
        bg_jobs,
        bootstrap,
        checklists,
        dreaming,
        fan_barrier,
        message_deliveries,
        models,
        outbox,
        quota_gate,
        quota_queue,
        runaway_guard,
        startup_migration,
        task_runtime,
        timers,
        tm,
        turn_signals,
        merge_operations,
    )
    from app.routes import system, tg

    monkeypatch.setattr(startup_migration, "migrate_v576", lambda *_: {})
    monkeypatch.setattr(task_runtime, "task_repository_path", lambda: tmp_path / "tasks")
    monkeypatch.setattr(system, "hydrate_antigravity_quota", lambda: None)
    monkeypatch.setattr(quota_gate, "initialize_gate_override", lambda: None)
    monkeypatch.setattr(checklists, "ensure_schema", lambda: None)
    monkeypatch.setattr(checklists, "drop_open_clocks", lambda: None)
    monkeypatch.setattr(db, "ensure_turn_usage_timing_schema", lambda: 0)
    monkeypatch.setattr(tm, "sync_catalog", lambda *_: {})
    monkeypatch.setattr(artifacts, "cleanup_expired", lambda: None)
    monkeypatch.setattr(models, "refresh_models", noop)
    monkeypatch.setattr(models, "is_proxy_connected", lambda: True)
    monkeypatch.setattr(tg, "resume_dashboard_voice_transcriptions", noop)
    monkeypatch.setattr(fan_barrier, "recover_deadlines", lambda: None)
    monkeypatch.setattr(bootstrap, "ensure_bootstrap", noop)
    monkeypatch.setattr(app_main.manager, "start_background_tasks", lambda: None)
    monkeypatch.setattr(turn_signals, "start_sweeper", lambda *_: None)
    monkeypatch.setattr(message_deliveries, "start_sweeper", lambda *_: None)
    monkeypatch.setattr(bg_jobs.bg_manager, "set_session_manager", lambda *_: None)
    monkeypatch.setattr(bg_jobs.bg_manager, "restore_from_db", noop)
    monkeypatch.setattr(db, "list_antigravity_quota_wakes", lambda: [])
    from app import limit_wake
    monkeypatch.setattr(limit_wake, "request_marks_refresh", lambda **_: None)
    monkeypatch.setattr(system, "_usage_snapshot_loop", idle)
    monkeypatch.setattr(quota_queue, "quota_release_loop", idle)
    monkeypatch.setattr(runaway_guard, "ensure_task", lambda *_: None)
    monkeypatch.setattr(merge_operations, "restore_merge_operations", noop)
    monkeypatch.setattr(timers, "start_scheduler", lambda *_: asyncio.create_task(idle()))
    monkeypatch.setattr(outbox, "start_outbox_dispatcher", lambda *_: asyncio.create_task(idle()))
    monkeypatch.setattr(dreaming, "start_dreaming_loop", lambda *_: asyncio.create_task(idle()))
    monkeypatch.setattr(app_main._fdstore, "notify_ready", lambda: False)
    monkeypatch.setattr(app_main, "_shutdown_acp_sessions", noop)
    monkeypatch.setattr(bg_jobs.bg_manager, "shutdown", noop)
    monkeypatch.setattr(merge_operations, "shutdown_merge_operations", noop)
    from app import limits_card, tg_bridge, tg_file_deliveries
    monkeypatch.setattr(tg_file_deliveries, "shutdown_file_delivery_service", noop)
    monkeypatch.setattr(tg_bridge, "stop_bridge", noop)
    monkeypatch.setattr(limits_card, "shutdown_renderer", noop)

    @contextmanager
    def task_mode(_runtime):
        yield object()

    monkeypatch.setattr(task_runtime, "task_runtime_mode", task_mode)
    monkeypatch.setattr(task_runtime, "production_runtime", lambda: object())


def test_run_once_startup_migration_executes_once_and_persists_kv_marker():
    db.init_db()
    calls = []

    def backfill():
        calls.append("ran")
        return {"inserted": 42}

    first = app_main._run_once_startup_migration(
        "startup_migration:test_key",
        backfill,
        default={"inserted": 0, "skipped": True},
    )
    assert first == {"inserted": 42}
    assert calls == ["ran"]
    assert db.kv_get("startup_migration:test_key") == "v1"

    second = app_main._run_once_startup_migration(
        "startup_migration:test_key",
        backfill,
        default={"inserted": 0, "skipped": True},
    )
    assert second == {"inserted": 0, "skipped": True}
    assert calls == ["ran"]


def test_run_once_startup_migration_does_not_mark_done_on_error():
    db.init_db()
    attempts = []

    def flaky():
        attempts.append("try")
        if len(attempts) == 1:
            raise RuntimeError("boom")
        return "ok"

    with pytest.raises(RuntimeError, match="boom"):
        app_main._run_once_startup_migration("startup_migration:flaky", flaky)
    assert db.kv_get("startup_migration:flaky") == ""

    assert app_main._run_once_startup_migration("startup_migration:flaky", flaky) == "ok"
    assert attempts == ["try", "try"]
    assert db.kv_get("startup_migration:flaky") == "v1"


def test_timed_startup_phase_logs_only_when_elapsed_reaches_threshold(monkeypatch, caplog):
    clock = iter([10.0, 10.2, 20.0, 20.65])
    monkeypatch.setattr(app_main.time, "monotonic", lambda: next(clock))

    with caplog.at_level(logging.INFO, logger="orchestra"):
        with app_main._timed_startup_phase("fast_step"):
            pass
        with app_main._timed_startup_phase("slow_step"):
            pass

    phase_records = [r.getMessage() for r in caplog.records if "startup_phase" in r.getMessage()]
    assert len(phase_records) == 1
    assert "phase=slow_step" in phase_records[0]
    assert "elapsed=0.650s" in phase_records[0]


@pytest.mark.asyncio
async def test_lifespan_kv_gates_one_shot_migrations_across_restarts(tmp_path, monkeypatch):
    _patch_minimal_lifespan(monkeypatch, tmp_path)

    counts = {
        "owner_activity": 0,
        "quota_history": 0,
        "v745": 0,
        "v621": 0,
        "layouts": 0,
    }

    def fake_owner():
        counts["owner_activity"] += 1
        return {"inserted": 1, "scanned": 1}

    def fake_quota():
        counts["quota_history"] += 1
        return 1

    def fake_v745():
        counts["v745"] += 1
        return "corrected"

    def fake_v621(*_args):
        counts["v621"] += 1
        return {"state": "already"}

    def fake_layouts():
        counts["layouts"] += 1
        return {}

    from app import catalog_migration_v621, orchestra_layout, quota_gate

    monkeypatch.setattr(db, "ensure_owner_activity_schema", fake_owner)
    monkeypatch.setattr(quota_gate, "initialize_quota_policy_history", fake_quota)
    monkeypatch.setattr(db, "correct_v745_quota_policy_history_effective_from", fake_v745)
    monkeypatch.setattr(catalog_migration_v621, "migrate_v621", fake_v621)
    monkeypatch.setattr(orchestra_layout, "migrate_registered_project_layouts", fake_layouts)
    monkeypatch.setattr(app_main.manager, "auto_resume_all", AsyncMock())
    monkeypatch.setattr(app_main, "recover_initial_deliveries", AsyncMock())
    monkeypatch.setattr(app_main, "recover_message_deliveries", AsyncMock())

    async with app_main.lifespan(FastAPI()):
        pass
    assert counts == {
        "owner_activity": 1,
        "quota_history": 1,
        "v745": 1,
        "v621": 1,
        "layouts": 1,
    }

    async with app_main.lifespan(FastAPI()):
        pass
    assert counts == {
        "owner_activity": 1,
        "quota_history": 1,
        "v745": 1,
        "v621": 1,
        "layouts": 1,
    }


@pytest.mark.asyncio
async def test_lifespan_runs_delivery_recovery_in_background_without_blocking_startup(tmp_path, monkeypatch):
    _patch_minimal_lifespan(monkeypatch, tmp_path)
    from app import catalog_migration_v621, orchestra_layout, quota_gate

    monkeypatch.setattr(db, "ensure_owner_activity_schema", lambda: {"inserted": 0, "scanned": 0})
    monkeypatch.setattr(quota_gate, "initialize_quota_policy_history", lambda: 0)
    monkeypatch.setattr(db, "correct_v745_quota_policy_history_effective_from", lambda: "table_absent")
    monkeypatch.setattr(catalog_migration_v621, "migrate_v621", lambda *_: {"state": "already"})
    monkeypatch.setattr(orchestra_layout, "migrate_registered_project_layouts", lambda: {})
    monkeypatch.setattr(app_main.manager, "auto_resume_all", AsyncMock())

    initial_started = asyncio.Event()
    release_initial = asyncio.Event()
    initial_cancelled = False
    message_called = asyncio.Event()

    async def blocking_initial():
        nonlocal initial_cancelled
        initial_started.set()
        try:
            await release_initial.wait()
        except asyncio.CancelledError:
            initial_cancelled = True
            raise

    async def tracked_message():
        message_called.set()
        return 0

    monkeypatch.setattr(app_main, "recover_initial_deliveries", blocking_initial)
    monkeypatch.setattr(app_main, "recover_message_deliveries", tracked_message)

    # First run: HTTP yield happens immediately while delivery recovery is still blocked;
    # once unblocked, both recovery steps finish cleanly in the background.
    async with app_main.lifespan(FastAPI()):
        await asyncio.wait_for(initial_started.wait(), timeout=2)
        assert not message_called.is_set()
        release_initial.set()
        await asyncio.wait_for(message_called.wait(), timeout=2)

    # Second run: shutting down while recovery is blocked cancels the tracked task cleanly.
    initial_started.clear()
    release_initial.clear()
    initial_cancelled = False
    message_called.clear()

    async with app_main.lifespan(FastAPI()):
        await asyncio.wait_for(initial_started.wait(), timeout=2)

    assert initial_cancelled is True
    assert not message_called.is_set()
    assert app_main._delivery_recovery_task is None


@pytest.mark.asyncio
async def test_lifespan_defers_restart_wake_until_http_readiness_and_cancels_on_shutdown(tmp_path, monkeypatch):
    _patch_minimal_lifespan(monkeypatch, tmp_path)
    from app import catalog_migration_v621, merge_operations, orchestra_layout, quota_gate

    monkeypatch.setattr(db, "ensure_owner_activity_schema", lambda: {"inserted": 0, "scanned": 0})
    monkeypatch.setattr(quota_gate, "initialize_quota_policy_history", lambda: 0)
    monkeypatch.setattr(db, "correct_v745_quota_policy_history_effective_from", lambda: "table_absent")
    monkeypatch.setattr(catalog_migration_v621, "migrate_v621", lambda *_: {"state": "already"})
    monkeypatch.setattr(orchestra_layout, "migrate_registered_project_layouts", lambda: {})
    monkeypatch.setattr(app_main, "recover_initial_deliveries", AsyncMock())
    monkeypatch.setattr(app_main, "recover_message_deliveries", AsyncMock())

    wake_started = asyncio.Event()
    wake_cancelled = False
    pre_yield_wake_tasks: list[int] = []

    async def fake_auto_resume():
        fake_session = SimpleNamespace(id="root-orch-id", name="Orchestra-orchestrator")
        fake_row = {"id": "root-orch-id", "name": "Orchestra-orchestrator"}
        wake_payload = {"wake_id": "wake-v1359", "reason": "fast startup"}
        if app_main.manager._defer_restart_wake:
            app_main.manager._deferred_restart_wakes.append(
                ((fake_session, fake_row, wake_payload), {"was_cut": False, "cut_rows": []})
            )
        else:
            app_main.manager._spawn_restart_wake(
                fake_session, fake_row, wake_payload, was_cut=False, cut_rows=[],
            )

    async def slow_wake(*_args, **_kwargs):
        nonlocal wake_cancelled
        wake_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            wake_cancelled = True
            raise

    async def check_pre_yield():
        pre_yield_wake_tasks.append(len(app_main.manager._restart_wake_tasks))

    monkeypatch.setattr(app_main.manager, "auto_resume_all", fake_auto_resume)
    monkeypatch.setattr(app_main.manager, "_inject_restart_orchestra_wake", slow_wake)
    monkeypatch.setattr(merge_operations, "restore_merge_operations", check_pre_yield)

    try:
        async with app_main.lifespan(FastAPI()):
            assert pre_yield_wake_tasks == [0], "wake task must not be scheduled before HTTP readiness"
            assert len(app_main.manager._restart_wake_tasks) == 1
            await asyncio.wait_for(wake_started.wait(), timeout=2)

        assert wake_cancelled is True
        assert len(app_main.manager._restart_wake_tasks) == 0
        assert app_main.manager._defer_restart_wake is False
    finally:
        await app_main.manager.cancel_restart_wake_tasks()


@pytest.mark.asyncio
async def test_manager_auto_resume_without_lifespan_preserves_immediate_wake_spawn(monkeypatch):
    mgr = SessionManager()
    assert mgr._defer_restart_wake is False
    spawned = []
    monkeypatch.setattr(mgr, "_inject_restart_orchestra_wake", AsyncMock())
    monkeypatch.setattr(
        "app.manager.spawn_supervised",
        lambda coro, label: spawned.append((coro, label)),
    )
    session = SimpleNamespace(id="s1", name="Orchestra-orchestrator")
    mgr._spawn_restart_wake(session, {"id": "s1"}, {"wake_id": "w1"}, was_cut=False, cut_rows=[])
    assert len(spawned) == 1
    await spawned[0][0]


@pytest.mark.asyncio
async def test_merge_recovery_precedes_optional_background_ticks(tmp_path, monkeypatch):
    _patch_minimal_lifespan(monkeypatch, tmp_path)
    from app import catalog_migration_v621, merge_operations, orchestra_layout, quota_gate

    monkeypatch.setattr(db, "ensure_owner_activity_schema", lambda: {"inserted": 0, "scanned": 0})
    monkeypatch.setattr(quota_gate, "initialize_quota_policy_history", lambda: 0)
    monkeypatch.setattr(db, "correct_v745_quota_policy_history_effective_from", lambda: "table_absent")
    monkeypatch.setattr(catalog_migration_v621, "migrate_v621", lambda *_: {"state": "already"})
    monkeypatch.setattr(orchestra_layout, "migrate_registered_project_layouts", lambda: {})
    monkeypatch.setattr(app_main.manager, "auto_resume_all", AsyncMock())
    order = []

    async def restore():
        await asyncio.sleep(0)
        assert not order
        order.append("merge")

    async def bridge(_manager):
        order.append("bridge")

    monkeypatch.setattr(merge_operations, "restore_merge_operations", restore)
    monkeypatch.setattr(app_main.manager, "start_background_tasks", lambda: order.append("manager"))
    monkeypatch.setattr(app_main, "_start_bridge_background", bridge)
    monkeypatch.setattr(app_main, "recover_initial_deliveries", AsyncMock())
    monkeypatch.setattr(app_main, "recover_message_deliveries", AsyncMock())
    async with app_main.lifespan(FastAPI()):
        await asyncio.sleep(0)
        assert order == ["merge", "manager", "bridge"]
