import asyncio
import os
import py_compile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app import db, main as app_main, restart_preflight
from app.restart_drain import DrainController, DrainState
from app.routes import system


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / "__init__.py").touch()
    monkeypatch.setattr(restart_preflight, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(restart_preflight, "_inflight_check", None)
    return app


@pytest.fixture
def fast_restart_readiness(checkout):
    """Run the real subprocess boundary without loading the MCP catalogs in scheduler tests."""
    (checkout / "gemini_schema.py").write_text('print("ORCHESTRA_MCP_SCHEMA_OK_V1")\n')


@pytest.fixture
def restart_api(monkeypatch):
    worker = SimpleNamespace(id="caller", name="requester", status="running", is_busy=True)
    manager = SimpleNamespace(sessions={worker.id: worker}, send=AsyncMock())
    drain = manager.drain = DrainController(manager)
    manager.begin_drain = Mock(side_effect=drain.begin_committing)
    manager.end_drain = Mock(side_effect=drain.reset_to_open)
    prepare = AsyncMock(return_value={"ok": True, "prepared": True})
    signal = AsyncMock()
    save = Mock(side_effect=lambda wake: wake)
    clear = Mock()
    for name, value in {
        "manager": manager,
        "_deferred_owner_restart": None,
        "_force_wake_dispatching": False,
        "_pending_restart_wake_id": None,
        "_restart_tasks": set(),
        "_restart_wake_actor": lambda request: {"id": worker.id, "name": worker.name, "scope": "/repo"},
        "_restart_service_after_response": prepare,
        "_signal_restart_and_disarm_on_failure": signal,
        "_reopen_admission_if_still_alive": AsyncMock(),
        "_drain_sessions": lambda: [worker],
    }.items():
        monkeypatch.setattr(system, name, value)
    monkeypatch.setattr(db, "save_restart_orchestra_wake", save)
    monkeypatch.setattr(db, "clear_restart_orchestra_wake", clear)
    monkeypatch.setattr(app_main, "drain_mutating_requests", AsyncMock())
    monkeypatch.setattr(app_main, "_mutating_admission_open", True)
    monkeypatch.setattr(app_main, "note_restart_failure", Mock())
    app = FastAPI()
    app.include_router(system.router)
    return SimpleNamespace(
        app=app, drain=drain, manager=manager, worker=worker,
        prepare=prepare, signal=signal, save=save, clear=clear,
    )


def _client(api):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test")


@pytest.mark.asyncio
async def test_real_mcp_catalog_allows_forced_wake_and_preparation(restart_api, monkeypatch):
    monkeypatch.setattr(system, "RESTART_WAKE_DELAY_S", 0)
    async with _client(restart_api) as client:
        response = await client.post("/api/system/restart-orchestra", json={"mode": "force"})
    assert response.is_success and response.json()["wake_scheduled"]
    restart_api.save.assert_called_once()
    await asyncio.gather(*system._restart_tasks)
    restart_api.prepare.assert_awaited_once_with(signal=False)
    restart_api.signal.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["force", "graceful", "drain_then_force"])
@pytest.mark.parametrize("route", ["/api/system/restart-orchestra", "/api/restart"])
async def test_bad_checkout_reaches_requester_before_wake_or_drain(checkout, restart_api, route, mode):
    (checkout / "gemini_schema.py").write_text(
        'import sys\nprint("Gemini MCP schema: sample.inputSchema.enum: invalid", file=sys.stderr)\n'
        'raise SystemExit(1)\n'
    )
    async with _client(restart_api) as client:
        response = await client.post(route, json={"mode": mode})
    assert response.status_code == 409
    assert "sample.inputSchema.enum" in response.json()["detail"]
    assert restart_api.drain.state is DrainState.OPEN
    assert app_main.mutating_admission_open()
    restart_api.manager.begin_drain.assert_not_called()
    restart_api.save.assert_not_called()
    restart_api.prepare.assert_not_awaited()
    restart_api.signal.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_mtime_source_beats_valid_pyc_and_parent_pythonpath(checkout, monkeypatch):
    validator = checkout / "gemini_schema.py"
    validator.write_text('from app import tool\nassert tool.value == "ok"\nprint("ORCHESTRA_MCP_SCHEMA_OK_V1")\n')
    tool = checkout / "tool.py"
    tool.write_text('value = "ok"\n')
    stamp = tool.stat()
    py_compile.compile(str(tool), doraise=True)
    monkeypatch.setenv("PYTHONPATH", str(checkout.parent / "foreign"))
    monkeypatch.setenv("INTERNAL_TOKEN", "test-parent-token")
    validator.write_text('import os\nassert "INTERNAL_TOKEN" not in os.environ\n' + validator.read_text())
    good = await restart_preflight.check_restart_readiness()

    tool.write_text('value = "no"\n')
    os.utime(tool, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(restart_preflight.RestartReadinessError, match="exited with status 1") as rejection:
        await restart_preflight.check_restart_readiness(good)
    assert 'assert tool.value' not in str(rejection.value)

    validator.write_text("pass\n")
    with pytest.raises(restart_preflight.RestartReadinessError, match="did not confirm successful validation"):
        await restart_preflight.check_restart_readiness()


@pytest.mark.asyncio
async def test_timeout_and_missing_validator_fail_closed(checkout, monkeypatch):
    with pytest.raises(restart_preflight.RestartReadinessError, match="Validator module missing"):
        await restart_preflight.check_restart_readiness()
    (checkout / "gemini_schema.py").write_text("import time\ntime.sleep(10)\n")
    monkeypatch.setattr(restart_preflight, "_TIMEOUT_S", 0.1)
    with pytest.raises(restart_preflight.RestartReadinessError, match="timed out after 0.1s"):
        await asyncio.wait_for(restart_preflight.check_restart_readiness(), timeout=1)


@pytest.mark.asyncio
async def test_checkout_change_during_preparation_disarms_guard_before_reopening(checkout, restart_api, monkeypatch):
    validator = checkout / "gemini_schema.py"
    validator.write_text('print("ORCHESTRA_MCP_SCHEMA_OK_V1")\n')
    aborted = AsyncMock()
    monkeypatch.setattr(system.restart_guard, "abort_guard", aborted)

    async def prepare(*, signal):
        assert not signal
        assert not app_main.mutating_admission_open()
        validator.write_text("raise SystemExit(1)\n")
        return {"ok": True, "prepared": True}

    restart_api.prepare.side_effect = prepare
    async with _client(restart_api) as client:
        response = await client.post("/api/restart")
    assert response.status_code == 409
    aborted.assert_awaited_once_with(response.json()["detail"])
    assert restart_api.drain.state is DrainState.OPEN
    assert app_main.mutating_admission_open()
    assert system._pending_restart_wake_id is None
    restart_api.signal.assert_not_awaited()


@pytest.mark.asyncio
async def test_deferred_rejection_notifies_requester_after_quiet(checkout, restart_api, monkeypatch):
    (checkout / "gemini_schema.py").write_text("raise SystemExit(1)\n")
    active = True

    def owner_state():
        return dict(active=active, remaining_quiet_s=0.02, owner_idle_s=0, quiet_required_s=0.02,
                    last_activity_source="dashboard_typing")

    monkeypatch.setattr(system, "get_owner_activity_state", owner_state)
    async with _client(restart_api) as client:
        response = await client.post("/api/system/restart-orchestra")
    assert response.json()["status"] == "deferred_owner_active"
    assert not app_main.note_restart_failure.called
    restart_api.manager.send.assert_not_awaited()
    active = False
    await asyncio.gather(*system._restart_tasks)
    await asyncio.gather(*system._restart_tasks)
    assert system._deferred_owner_restart is None
    assert "Restart preflight failed" in restart_api.manager.send.call_args.args[1]
    assert restart_api.drain.state is DrainState.OPEN
    restart_api.save.assert_not_called()
    restart_api.prepare.assert_not_awaited()
    restart_api.signal.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["force", "graceful", "drain_then_force"])
async def test_delayed_restart_rejects_checkout_edit_and_cleans_up(checkout, restart_api, monkeypatch, mode):
    validator = checkout / "gemini_schema.py"
    validator.write_text('print("ORCHESTRA_MCP_SCHEMA_OK_V1")\n')
    resume = asyncio.Event()
    sleep = asyncio.sleep

    async def hold_wake_delay(delay):
        if delay == system.RESTART_WAKE_DELAY_S:
            await resume.wait()
        else:
            await sleep(delay)

    monkeypatch.setattr(system.asyncio, "sleep", hold_wake_delay)
    async with _client(restart_api) as client:
        if mode == "force":
            # Forced escalation owns the previous soft drain and must release it on failure.
            assert (await client.post("/api/system/restart-orchestra", json={"mode": "graceful"})).is_success
        response = await client.post("/api/system/restart-orchestra", json={"mode": mode})
        assert response.is_success and response.json()["ok"]

    task, = [task for task in system._restart_tasks if not task.done()]
    validator.write_text("raise SystemExit(1)\n")
    restart_api.worker.status = "idle"
    restart_api.worker.is_busy = False
    restart_api.drain.notify_settled()
    resume.set()
    await asyncio.wait_for(task, timeout=1)
    await asyncio.gather(*system._restart_tasks)
    assert restart_api.drain.state is DrainState.OPEN
    assert app_main.mutating_admission_open()
    assert system._pending_restart_wake_id is None
    restart_api.prepare.assert_not_awaited()
    restart_api.signal.assert_not_awaited()
    assert "Restart preflight failed" in restart_api.manager.send.call_args.args[1]
    if mode == "force":
        restart_api.clear.assert_called_once_with(expected_wake_id=response.json()["wake_id"])
    else:
        restart_api.save.assert_not_called()
        assert restart_api.drain.status_payload()["last_outcome"]["result"] == "commit_failed"
