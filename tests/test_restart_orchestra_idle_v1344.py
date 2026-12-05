"""V-1344: the autonomous restart path never cuts an in-flight turn."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from app import db, main as app_main, manager as manager_module, mcp_stdio
from app.routes import system
from tests.test_restart_wake_v1321 import (
    _patch_fast_stagger_sleep,
    _save_agy_session,
)


ROOT = "Orchestra-orchestrator"
OTHER = "seedon-orchestrator"
REQUEST = {"session_id": "root", "session_name": ROOT, "scope": "/orchestra", "reason": "apply"}


class PollClock:
    """Advance the waiter's monotonic clock only after it reaches a poll boundary."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = asyncio.Queue()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_running_loop(self):
        return SimpleNamespace(time=lambda: self.now)

    async def sleep(self, delay):
        if delay != system.RESTART_IDLE_POLL_S:
            await asyncio.sleep(delay)
            return
        tick = asyncio.Event()
        self.sleeps.put_nowait(tick)
        await tick.wait()

    async def next_poll(self):
        return await asyncio.wait_for(self.sleeps.get(), timeout=1)

    def advance(self, tick):
        self.now += system.RESTART_IDLE_POLL_S
        tick.set()


@pytest_asyncio.fixture
async def fleet(monkeypatch):
    root = SimpleNamespace(id="root", name=ROOT, status="running", is_busy=False)
    other = SimpleNamespace(id="other", name=OTHER, status="running", is_busy=False)
    mgr = SimpleNamespace(sessions={s.id: s for s in (other, root)}, draining=False)
    mgr.begin_drain = Mock(side_effect=lambda: setattr(mgr, "draining", True))
    mgr.end_drain = Mock(side_effect=lambda: setattr(mgr, "draining", False))
    clock = PollClock()
    monkeypatch.setattr(system, "asyncio", clock)
    monkeypatch.setattr(system, "manager", mgr)
    monkeypatch.setattr(system, "_pending_idle_restart", None)
    monkeypatch.setattr(system, "_pending_restart_wake_id", None)
    monkeypatch.setattr(system, "_restart_tasks", set())
    monkeypatch.setattr(system, "_restart_attempt", 0)
    monkeypatch.setattr(system, "_last_restart_abort", None)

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
        yield SimpleNamespace(root=root, other=other, mgr=mgr, clock=clock, save=save,
                              signal=signal, outcome=outcome)
    finally:
        tasks = list(system._restart_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def arm(reason="apply", **flags):
    return await system._request_wake_restart({**REQUEST, "reason": reason}, **flags)


async def all_idle(fleet, tick):
    fleet.root.status = fleet.other.status = "idle"
    for _ in range(2):
        fleet.clock.advance(tick)
        tick = await fleet.clock.next_poll()
    return tick  # still one sample short of the quiet deadline


@pytest.mark.asyncio
async def test_default_waits_for_both_orchestrators_and_saves_zero_cut_wake(fleet):
    result = await arm()
    task = system._pending_idle_restart.task
    assert result["status"] == "waiting_for_idle"
    assert result["busy_agents"] == [ROOT, OTHER]
    assert result["wait_for_idle"] is True
    assert result["reason"] == "apply" and result["armed_at"]
    tick = await fleet.clock.next_poll()
    fleet.other.status = "idle"
    assert "your turn finishes" in (await arm())["message"]
    fleet.clock.advance(tick)
    tick = await fleet.clock.next_poll()
    assert not fleet.mgr.draining
    fleet.save.assert_not_called()
    fleet.signal.assert_not_awaited()

    tick = await all_idle(fleet, tick)
    fleet.save.assert_not_called()
    fleet.clock.advance(tick)
    await asyncio.wait_for(task, timeout=1)
    fleet.save.assert_called_once()
    marker = fleet.save.call_args.args[0]
    assert marker["cut_names"] == marker["cut_ids"] == []
    assert marker["session_id"] == "root" and marker["reason"] == "apply"
    assert fleet.outcome.call_args.args[0]["cut_turns"] == 0
    fleet.signal.assert_awaited_once()
    fleet.mgr.begin_drain.assert_called_once()
    assert system._pending_idle_restart is None


@pytest.mark.asyncio
@pytest.mark.parametrize("short_turn", [False, True])
async def test_activity_during_debounce_resets_quiet_window(fleet, short_turn):
    await arm()
    task = system._pending_idle_restart.task
    tick = await all_idle(fleet, await fleet.clock.next_poll())
    if short_turn:
        fleet.other._turn_gen = 1  # already finished before the next poll
    else:
        fleet.other.status = "running"
    fleet.clock.advance(tick)
    tick = await fleet.clock.next_poll()
    fleet.save.assert_not_called()
    if not short_turn:
        tick = await all_idle(fleet, tick)
    else:
        fleet.clock.advance(tick)
        tick = await fleet.clock.next_poll()
    fleet.save.assert_not_called()
    fleet.clock.advance(tick)
    await asyncio.wait_for(task, timeout=1)
    fleet.save.assert_called_once()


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
    first = await arm()
    task = system._pending_idle_restart.task
    second = await arm("latest")
    assert second["armed_at"] == first["armed_at"]
    assert second["reason"] == "latest"
    assert system._pending_idle_restart.task is task
    assert system._restart_tasks == {task}

    tick = await all_idle(fleet, await fleet.clock.next_poll())
    fleet.clock.advance(tick)
    await asyncio.wait_for(task, timeout=1)
    fleet.save.assert_called_once()
    assert fleet.save.call_args.args[0]["reason"] == "latest"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_poll", [False, True])
async def test_cancel_prevents_restart(fleet, first_poll):
    await arm()
    task = system._pending_idle_restart.task
    if first_poll:
        await fleet.clock.next_poll()
    assert await arm(cancel=True, force=True) == {"ok": True, "cancelled": True, "status": "cancelled"}
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await arm(cancel=True) == {"ok": True, "cancelled": False, "status": "none"}
    assert system._pending_idle_restart is None
    fleet.save.assert_not_called()
    fleet.mgr.begin_drain.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_cancellation_clears_pending_state(fleet):
    await arm()
    task = system._pending_idle_restart.task
    await fleet.clock.next_poll()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert system._pending_idle_restart is None
    assert not system._restart_tasks
    fleet.save.assert_not_called()


@pytest.mark.asyncio
async def test_force_cancels_waiter_and_immediately_schedules_restart(fleet):
    await arm()
    task = system._pending_idle_restart.task
    await fleet.clock.next_poll()
    # Canonical force/cut path reports is_busy; simulate running turns.
    fleet.other.is_busy = fleet.root.is_busy = True
    response_flushed = asyncio.Event()

    async def wait_for_response_delay(_):
        await response_flushed.wait()

    fleet.clock.sleep = wait_for_response_delay
    result = await arm("emergency", force=True)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert system._pending_idle_restart is None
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
async def test_post_preflight_activity_reopens_gates_and_retries(fleet):
    async def enter_running_during_drain():
        fleet.other.status = "running"

    app_main.drain_mutating_requests.side_effect = enter_running_during_drain
    await arm()
    task = system._pending_idle_restart.task
    tick = await all_idle(fleet, await fleet.clock.next_poll())
    fleet.clock.advance(tick)
    tick = await fleet.clock.next_poll()
    assert not fleet.mgr.draining and not system._pending_idle_restart.committing
    fleet.mgr.end_drain.assert_called_once()
    app_main.open_mutating_admission.assert_called_once()
    fleet.save.assert_not_called()
    fleet.signal.assert_not_awaited()
    system._arm_supervisor_exit_guard.assert_not_called()

    app_main.drain_mutating_requests.side_effect = None
    tick = await all_idle(fleet, tick)
    fleet.clock.advance(tick)
    await asyncio.wait_for(task, timeout=1)
    fleet.signal.assert_awaited_once()


@pytest.mark.asyncio
async def test_wake_write_failure_rolls_back_without_signalling(fleet):
    fleet.save.side_effect = RuntimeError("wake marker unavailable")
    await arm()
    task = system._pending_idle_restart.task
    tick = await all_idle(fleet, await fleet.clock.next_poll())
    fleet.clock.advance(tick)
    await asyncio.wait_for(task, timeout=1)
    system._arm_supervisor_exit_guard.assert_called_once()
    system.restart_guard.abort_guard.assert_awaited_once()
    fleet.mgr.end_drain.assert_called_once()
    app_main.open_mutating_admission.assert_called_once()
    fleet.signal.assert_not_awaited()
    db.clear_restart_orchestra_wake.assert_called_once_with(
        expected_wake_id=fleet.save.call_args.args[0]["wake_id"],
    )
    assert system._pending_idle_restart is system._pending_restart_wake_id is None


@pytest.mark.asyncio
async def test_public_route_and_legacy_mcp_alias_are_safe_and_authorized(fleet, monkeypatch):
    monkeypatch.setattr(
        system, "_restart_wake_actor",
        lambda request: {"id": "root", "name": ROOT, "scope": "/orchestra"}
        if request.headers.get("x-test-as-root") else None,
    )
    app = FastAPI()
    app.include_router(system.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        path = "/api/system/restart-orchestra"
        assert (await client.post(path, json={"force": True})).status_code == 403
        assert system._pending_idle_restart is None
        headers = {"x-test-as-root": "yes"}
        assert (await client.post(path, headers=headers, json={"force": "true"})).status_code == 422
        result = await client.post(path, headers=headers, json={"reason": "first"})
        assert result.json()["status"] == "waiting_for_idle"
        legacy = await client.post("/api/restart", headers=headers, json={"wake_caller": True})
        assert legacy.json()["armed_at"] == result.json()["armed_at"]
        result = await client.post(path, headers=headers, json={"cancel": True})
        assert result.json() == {"ok": True, "cancelled": True, "status": "cancelled"}
        fleet.save.assert_not_called()


@pytest.mark.asyncio
async def test_mcp_defaults_and_forwards_force_and_cancel(monkeypatch):
    api = AsyncMock(return_value={"ok": True, "status": "waiting_for_idle"})
    monkeypatch.setattr(mcp_stdio, "_api", api)
    for flags in ({}, {"force": True}, {"cancel": True}):
        assert await mcp_stdio.restart_orchestra("deploy", **flags) == api.return_value
        api.assert_awaited_with(
            "POST", "/api/system/restart-orchestra", timeout=90,
            json={"reason": "deploy", "force": False, "cancel": False, **flags},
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
