"""V-1344 + PR-1B + 2026-12-09 owner decision: immediate restart by default (`mode="force"`),
with explicit opt-in `mode="graceful"` soft-drain preserving zero-cut waiting."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from app import db, main as app_main, manager as manager_module, mcp_stdio
from app.restart_drain import DrainController, DrainState, get_drain_controller
from app.routes import system
from tests.test_restart_mcp_preflight import checkout, fast_restart_readiness
from tests.test_restart_wake_v1321 import (
    _patch_fast_stagger_sleep,
    _save_agy_session,
)


ROOT = "Orchestra-orchestrator"
OTHER = "seedon-orchestrator"
REQUEST = {"session_id": "root", "session_name": ROOT, "scope": "/orchestra", "reason": "apply"}


@pytest_asyncio.fixture
async def fleet(monkeypatch, fast_restart_readiness):
    root = SimpleNamespace(id="root", name=ROOT, status="running", is_busy=False)
    other = SimpleNamespace(id="other", name=OTHER, status="running", is_busy=False)
    mgr = SimpleNamespace(sessions={s.id: s for s in (other, root)}, draining=False)
    drain = DrainController(mgr)
    mgr.drain = drain

    def _begin_drain():
        mgr.draining = True
        drain.begin_committing()

    def _end_drain():
        mgr.draining = False
        drain.reset_to_open()

    mgr.begin_drain = Mock(side_effect=_begin_drain)
    mgr.end_drain = Mock(side_effect=_end_drain)
    monkeypatch.setattr(system, "manager", mgr)
    monkeypatch.setattr(system, "_pending_restart_wake_id", None)
    monkeypatch.setattr(system, "_restart_tasks", set())
    monkeypatch.setattr(system, "_restart_attempt", 0)
    monkeypatch.setattr(system, "_last_restart_abort", None)
    monkeypatch.setattr(system, "_force_wake_dispatching", False)

    save = Mock(side_effect=lambda payload: payload)
    monkeypatch.setattr(db, "save_restart_orchestra_wake", save)
    signal = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(system, "_signal_restart_and_disarm_on_failure", signal)
    monkeypatch.setattr(system, "_arm_supervisor_exit_guard", Mock())
    monkeypatch.setattr(system, "restart_guard", SimpleNamespace(abort_guard=AsyncMock()))
    monkeypatch.setattr(app_main, "note_restart_failure", Mock())
    monkeypatch.setattr(db, "clear_restart_orchestra_wake", Mock())
    outcome = AsyncMock(return_value=None)
    monkeypatch.setattr(system, "_record_restart_outcome_bounded", outcome)
    monkeypatch.setattr(system, "_drain_restart_durable_state", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(system, "_reopen_admission_if_still_alive", AsyncMock())
    monkeypatch.setattr(app_main, "drain_mutating_requests", AsyncMock())
    monkeypatch.setattr(app_main, "clear_restart_failure", Mock())
    monkeypatch.setattr(app_main, "close_mutating_admission", Mock())
    monkeypatch.setattr(app_main, "open_mutating_admission", Mock())
    monkeypatch.setattr(app_main, "inflight_mutating_count", lambda: 0)
    try:
        yield SimpleNamespace(
            root=root,
            other=other,
            mgr=mgr,
            drain=drain,
            save=save,
            signal=signal,
            outcome=outcome,
        )
    finally:
        drain.reset_to_open()
        tasks = list(system._restart_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def arm(reason="apply", **flags):
    return await system._request_wake_restart({**REQUEST, "reason": reason}, **flags)


@pytest.mark.asyncio
async def test_default_restart_is_immediate_without_waiting_for_busy_agents(fleet, monkeypatch):
    """Owner decision 2026-12-09: default restart_orchestra restarts immediately (mode='force')
    without entering SOFT_DRAIN or waiting for other busy sessions.
    """
    fleet.root.is_busy = fleet.other.is_busy = True
    monkeypatch.setattr(system, "RESTART_WAKE_DELAY_S", 0.01)
    result = await arm("deploy now")
    assert result["ok"] is True
    assert result["status"] == "scheduled"
    assert result["mode"] == "force"
    assert result["wake_scheduled"] is True
    assert set(result["cut_names"]) == {ROOT, OTHER}
    assert fleet.drain.state is DrainState.OPEN
    assert fleet.drain.waiter_task is None
    fleet.save.assert_called_once()
    assert fleet.save.call_args.args[0]["reason"] == "deploy now"
    (detached,) = system._restart_tasks
    await asyncio.wait_for(detached, timeout=1.0)
    fleet.signal.assert_awaited_once()


@pytest.mark.asyncio
async def test_opt_in_graceful_waits_for_both_orchestrators_and_saves_zero_cut_wake(fleet):
    result = await arm(mode="graceful")
    task = fleet.drain.waiter_task
    assert task is not None
    assert result["status"] == "waiting_for_idle"
    assert result["state"] == DrainState.SOFT_DRAIN.value
    assert result["busy_agents"] == [ROOT, OTHER]
    assert result["wait_for_idle"] is True
    assert result["reason"] == "apply" and result["armed_at"]

    fleet.other.status = "idle"
    fleet.drain.notify_settled()
    await asyncio.sleep(0.02)
    assert "your turn finishes" in (await arm(mode="graceful"))["message"]
    assert fleet.drain.state is DrainState.SOFT_DRAIN
    fleet.save.assert_not_called()
    fleet.signal.assert_not_awaited()

    fleet.root.status = "idle"
    fleet.drain.notify_settled()
    await asyncio.wait_for(task, timeout=0.5)
    fleet.save.assert_called_once()
    marker = fleet.save.call_args.args[0]
    assert marker["cut_names"] == marker["cut_ids"] == []
    assert marker["session_id"] == "root" and marker["reason"] == "apply"
    assert fleet.outcome.call_args.args[0]["cut_turns"] == 0
    fleet.signal.assert_awaited_once()
    fleet.mgr.begin_drain.assert_called_once()
    assert fleet.drain.waiter_task is None


@pytest.mark.asyncio
async def test_event_driven_soft_drain_commits_immediately_on_notify_settled(fleet):
    result = await arm(mode="graceful")
    task = fleet.drain.waiter_task
    assert result["state"] == DrainState.SOFT_DRAIN.value
    assert not hasattr(system, "_wait_for_idle_restart")
    assert not hasattr(system, "RESTART_IDLE_POLL_S")
    assert not hasattr(system, "RESTART_IDLE_QUIET_S")

    fleet.root.status = fleet.other.status = "idle"
    started = asyncio.get_running_loop().time()
    fleet.drain.notify_settled()
    await asyncio.wait_for(task, timeout=0.5)
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 0.2
    fleet.save.assert_called_once()
    fleet.signal.assert_awaited_once()


@pytest.mark.asyncio
async def test_in_flight_work_is_busy_even_with_idle_status(fleet):
    fleet.root.status = fleet.other.status = "idle"
    fleet.root.is_busy = True  # e.g. compaction
    fleet.other._lifecycle_lock = asyncio.Lock()
    async with fleet.other._lifecycle_lock:  # e.g. dispatch awaiting preparation
        assert system._running_agent_names(fleet.mgr) == [ROOT, OTHER]
        assert system._running_agent_names(fleet.mgr, exclude_caller=True) == [OTHER]
    fleet.other._turn_gen = 1
    fleet.other._turn_finished_event = asyncio.Event()  # native turn continuing
    assert system._running_agent_names(fleet.mgr) == [ROOT, OTHER]
    fleet.other._turn_finished_event.set()
    fleet.root.is_busy = False
    assert system._running_agent_names(fleet.mgr) == []


@pytest.mark.asyncio
async def test_rearm_keeps_waiter_and_saves_updated_reason(fleet):
    first = await arm(mode="graceful")
    task = fleet.drain.waiter_task
    second = await arm("latest", mode="graceful")
    assert second["armed_at"] == first["armed_at"]
    assert second["drain_id"] == first["drain_id"]
    assert second["reason"] == "latest"
    assert fleet.drain.waiter_task is task
    assert system._restart_tasks == {task}

    fleet.root.status = fleet.other.status = "idle"
    fleet.drain.notify_settled()
    await asyncio.wait_for(task, timeout=0.5)
    fleet.save.assert_called_once()
    assert fleet.save.call_args.args[0]["reason"] == "latest"


@pytest.mark.asyncio
@pytest.mark.parametrize("yield_once", [False, True])
async def test_cancel_prevents_restart(fleet, yield_once):
    await arm(mode="graceful")
    task = fleet.drain.waiter_task
    if yield_once:
        await asyncio.sleep(0)
    cancelled = await arm(cancel=True, force=True)
    assert cancelled["ok"] is True
    assert cancelled["cancelled"] is True
    assert cancelled["status"] == "cancelled"
    assert cancelled["state"] == DrainState.OPEN.value
    with pytest.raises(asyncio.CancelledError):
        await task
    repeat = await arm(cancel=True)
    assert repeat == {"ok": True, "cancelled": False, "status": "none", "state": "open"}
    assert fleet.drain.state is DrainState.OPEN
    fleet.save.assert_not_called()
    fleet.mgr.begin_drain.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_cancellation_clears_pending_state(fleet):
    await arm(mode="graceful")
    task = fleet.drain.waiter_task
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fleet.drain.state is DrainState.OPEN
    assert not system._restart_tasks
    fleet.save.assert_not_called()


@pytest.mark.asyncio
async def test_force_cancels_waiter_and_immediately_schedules_restart(fleet, monkeypatch):
    await arm(mode="graceful")
    task = fleet.drain.waiter_task
    await asyncio.sleep(0)
    # Canonical force/cut path reports is_busy; simulate running turns.
    fleet.other.is_busy = fleet.root.is_busy = True
    response_flushed = asyncio.Event()
    monkeypatch.setattr(system, "RESTART_WAKE_DELAY_S", 0.01)

    orig_sleep = asyncio.sleep

    async def wait_for_response_delay(delay):
        if delay == system.RESTART_WAKE_DELAY_S:
            await response_flushed.wait()
        else:
            await orig_sleep(delay)

    monkeypatch.setattr(system.asyncio, "sleep", wait_for_response_delay)
    result = await arm("emergency", force=True)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fleet.drain.waiter_task is None
    assert result["status"] == "scheduled" and result["wake_scheduled"]
    assert set(result["cut_names"]) == {ROOT, OTHER}
    fleet.save.assert_called_once()
    assert fleet.save.call_args.args[0]["reason"] == "emergency"
    fleet.signal.assert_not_awaited()
    (detached,) = system._restart_tasks
    response_flushed.set()
    await asyncio.wait_for(detached, timeout=1)
    fleet.signal.assert_awaited_once()


@pytest.mark.asyncio
async def test_wake_write_failure_rolls_back_without_signalling(fleet):
    fleet.save.side_effect = RuntimeError("wake marker unavailable")
    await arm(mode="graceful")
    task = fleet.drain.waiter_task
    fleet.root.status = fleet.other.status = "idle"
    fleet.drain.notify_settled()
    await asyncio.wait_for(task, timeout=0.5)
    system._arm_supervisor_exit_guard.assert_called_once()
    system.restart_guard.abort_guard.assert_awaited_once()
    fleet.mgr.end_drain.assert_called_once()
    app_main.open_mutating_admission.assert_called_once()
    fleet.signal.assert_not_awaited()
    db.clear_restart_orchestra_wake.assert_called_once_with(
        expected_wake_id=fleet.save.call_args.args[0]["wake_id"],
    )
    assert fleet.drain.state is DrainState.OPEN
    assert system._pending_restart_wake_id is None


@pytest.mark.asyncio
async def test_public_route_and_legacy_mcp_alias_are_safe_and_authorized(fleet, monkeypatch):
    monkeypatch.setattr(
        system, "_restart_wake_actor",
        lambda request: {"id": "root", "name": ROOT, "scope": "/orchestra"}
        if request.headers.get("x-test-as-root") else None,
    )
    monkeypatch.setattr(system, "RESTART_WAKE_DELAY_S", 60.0)
    app = FastAPI()
    app.include_router(system.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path = "/api/system/restart-orchestra"
        assert (await client.post(path, json={"force": True})).status_code == 403
        assert fleet.drain.state is DrainState.OPEN
        headers = {"x-test-as-root": "yes"}
        assert (await client.post(path, headers=headers, json={"force": "true"})).status_code == 422
        # Opt-in graceful drain still works via both routes and can be cancelled cleanly.
        result = await client.post(path, headers=headers, json={"reason": "first", "mode": "graceful"})
        assert result.json()["status"] == "waiting_for_idle"
        assert result.json()["state"] == "soft_drain"
        legacy = await client.post(
            "/api/restart",
            headers=headers,
            json={"wake_caller": True, "mode": "graceful"},
        )
        assert legacy.json()["armed_at"] == result.json()["armed_at"]
        result = await client.post(path, headers=headers, json={"cancel": True})
        body = result.json()
        assert body["ok"] is True and body["cancelled"] is True and body["status"] == "cancelled"
        assert body["state"] == "open"
        fleet.save.assert_not_called()

        # Default POST /api/system/restart-orchestra without `mode` is immediate (`force`)!
        immediate = await client.post(path, headers=headers, json={"reason": "instant-default"})
        assert immediate.status_code == 200
        imm_body = immediate.json()
        assert imm_body["status"] == "scheduled"
        assert imm_body["mode"] == "force"
        assert imm_body["wake_scheduled"] is True
        assert fleet.drain.state is DrainState.OPEN
        fleet.save.assert_called_once()


@pytest.mark.asyncio
async def test_mcp_defaults_and_forwards_force_and_cancel(monkeypatch):
    import inspect

    assert inspect.signature(mcp_stdio.restart_orchestra).parameters["mode"].default == "force"
    api = AsyncMock(return_value={"ok": True, "status": "scheduled", "mode": "force"})
    monkeypatch.setattr(mcp_stdio, "_api", api)
    for flags, expected_extra in (
        ({}, {}),
        ({"force": True}, {"force": True}),
        ({"cancel": True}, {"cancel": True}),
        ({"mode": "graceful"}, {"mode": "graceful"}),
        ({"mode": "drain_then_force", "drain_timeout_s": 30}, {"mode": "drain_then_force", "drain_timeout_s": 30}),
        ({"target": "runner"}, {"target": "runner"}),
    ):
        assert await mcp_stdio.restart_orchestra("deploy", **flags) == api.return_value
        api.assert_awaited_with(
            "POST", "/api/system/restart-orchestra", timeout=90,
            json={"reason": "deploy", "force": False, "cancel": False, **expected_extra},
        )


@pytest.mark.asyncio
async def test_startup_wakes_orchestrator_even_without_cut_turns(tmp_path, monkeypatch):
    from app import bg_jobs

    db.init_db()
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", Mock())
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})
    _patch_fast_stagger_sleep(monkeypatch)
    _save_agy_session(tmp_path, sid="root", name=ROOT, is_orchestrator=True)
    db.save_restart_orchestra_wake({
        **REQUEST, "scope": str(tmp_path), "wake_id": "idle-restart",
        "cut_names": [], "cut_ids": [],
    })
    mgr = manager_module.SessionManager()
    sent = AsyncMock()
    monkeypatch.setattr(mgr, "send", sent)
    spawned = []
    monkeypatch.setattr(manager_module, "spawn_supervised", lambda coro, label: spawned.append(coro))
    try:
        await mgr.auto_resume_all()
        wake, = spawned
        await wake
        sent.assert_awaited_once()
        assert "Orchestra restart completed" in str(sent.call_args)
        assert db.get_restart_orchestra_wake() is None
    finally:
        for coro in spawned:
            coro.close()
        for session in list(mgr.sessions.values()):
            await session.abort_unpublished()


@pytest.mark.asyncio
async def test_idle_restart_waits_for_active_external_acp_mux_turn(monkeypatch):
    from types import SimpleNamespace
    from app import acp_mux

    class _FakeConn:
        def __init__(self, prompt, origin, session_id):
            self.prompt = prompt
            self.origin = origin
            self.session_id = session_id

    mgr = SimpleNamespace(sessions={}, draining=False)
    done_event = asyncio.Event()
    mux_task = asyncio.create_task(done_event.wait())
    fake_conn = _FakeConn(prompt=mux_task, origin="telegram", session_id="kesha-sid-1")
    acp_mux._active_mux_connections.add(fake_conn)
    try:
        busy = system._running_agent_names(mgr)
        assert len(busy) == 1 and busy[0].startswith("acp-mux:telegram:")
        done_event.set()
        await mux_task
        assert system._running_agent_names(mgr) == []
    finally:
        acp_mux._active_mux_connections.discard(fake_conn)
        if not mux_task.done():
            mux_task.cancel()
