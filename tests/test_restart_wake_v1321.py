"""V-1321: auto-wake cut Antigravity sessions after restart & Orchestra-orchestrator restart_orchestra tool."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import httpx
import pytest

from app import db, manager as manager_module, mcp_stdio as m, temp_rules
from app.antigravity_acp import ensure_interactive_input
from app.events import MessageProvenance
from app.mcp_proof import issue_mcp_proof
from app.native_requests import bind_session, profile_epoch
from app.routes import system as system_routes
from tests.test_antigravity_acp import stand
from tests.test_restart_mcp_preflight import checkout, fast_restart_readiness

pytestmark = pytest.mark.usefixtures("no_real_exit_guard")


@pytest.fixture(autouse=True)
def _offline_acp_env(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.delenv("ORCHESTRA_EXTERNAL_ACP_MUX", raising=False)


def _bind_native_session(home: Path, native_id: str, app_id: str) -> None:
    owner = SimpleNamespace(home=home, epoch=profile_epoch(home))
    bind_session(owner, native_id, app_id)


def _patch_fast_stagger_sleep(monkeypatch) -> None:
    orig_sleep = asyncio.sleep

    async def _fast_sleep(delay=0, *args, **kwargs):
        return await orig_sleep(0 if delay >= 1.0 else delay, *args, **kwargs)

    monkeypatch.setattr(manager_module.asyncio, "sleep", _fast_sleep)


def _save_agy_session(
    scope: Path,
    *,
    sid: str,
    name: str,
    status: str = "idle",
    native_id: str | None = None,
    is_orchestrator: bool = False,
    parent_id: str = "",
    parent_name: str = "",
) -> dict:
    row = {
        "id": sid,
        "name": name,
        "scope": str(scope),
        "cwd": str(scope),
        "model": "antigravity/gemini-4-carbon-medium",
        "backend_type": "antigravity",
        "system_prompt": "",
        "status": status,
        "session_id": native_id,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": None,
        "is_orchestrator": is_orchestrator,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "role": "orchestrator" if is_orchestrator else "worker",
        "pipeline": "default",
        "color": "" if is_orchestrator else "#818cf8",
        "parent_id": parent_id,
        "parent_name": parent_name,
        "mcp_servers_custom": "",
    }
    db.save_session(row)
    return row


@pytest.mark.asyncio
async def test_antigravity_cut_sessions_admitted_while_idle_and_automated_stay_blocked(tmp_path):
    db.init_db()
    orch = _save_agy_session(
        tmp_path, sid="agy-orch", name="agy-orch", status="interrupted",
        native_id="acp-orch", is_orchestrator=True,
    )
    worker = _save_agy_session(
        tmp_path, sid="agy-worker", name="agy-worker", status="running",
        native_id="acp-worker", parent_id="agy-orch", parent_name="agy-orch",
    )
    idle = _save_agy_session(
        tmp_path, sid="agy-idle", name="agy-idle", status="idle",
        native_id="acp-idle", parent_id="agy-orch", parent_name="agy-orch",
    )
    with db._conn() as c:
        c.execute("INSERT INTO restart_cut_turns(session_id) VALUES ('agy-orch'), ('agy-worker')")

    restart_prov = MessageProvenance("system", ("system",), "restart")
    ensure_interactive_input(orch["model"], restart_prov, target_session=orch)
    ensure_interactive_input(worker["model"], restart_prov, target_session=worker)

    # Idle Antigravity session not in restart_cut_turns must stay rejected.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(idle["model"], restart_prov, target_session=idle)

    # Compact / allow_child_agent=False and laundered origins remain rejected.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(orch["model"], restart_prov, target_session=orch, allow_child_agent=False)
    for forged_origin in ("user", "agent", "background_task", "platform"):
        with pytest.raises(ValueError, match="antigravity_interactive_only"):
            ensure_interactive_input(
                orch["model"],
                MessageProvenance(forged_origin, ("system",), "restart"),
                target_session=orch,
            )

    # Automated retries and dreaming remain blocked even for cut sessions.
    for blocked in ("rate_limit_retry", "server_error_retry", "limit_wake", "dreaming", "scheduler"):
        with pytest.raises(ValueError, match="antigravity_interactive_only"):
            ensure_interactive_input(
                orch["model"],
                MessageProvenance("platform", ("Orchestra",), blocked),
                target_session=orch,
            )


@pytest.mark.asyncio
async def test_auto_resume_all_wakes_only_cut_antigravity_orchestrator_and_worker(
    stand, tmp_path, monkeypatch,
):
    from app import bg_jobs

    db.init_db()
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", MagicMock())
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    _patch_fast_stagger_sleep(monkeypatch)
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})

    _save_agy_session(
        tmp_path, sid="agy-orch", name="agy-orch", status="interrupted",
        native_id="acp-orch", is_orchestrator=True,
    )
    _bind_native_session(stand.home, "acp-orch", "agy-orch")
    # First turn cut before native session_id was persisted (V-919) + worker.
    _save_agy_session(
        tmp_path, sid="agy-worker", name="agy-worker", status="running",
        native_id=None, parent_id="agy-orch", parent_name="agy-orch",
    )
    db.add_log(
        "agy-worker", datetime.now(timezone.utc), "user_message", "V-1321 cut worker task",
        provenance=MessageProvenance("agent", ("agy-orch",), "initial_delivery"),
    )
    _save_agy_session(
        tmp_path, sid="agy-idle", name="agy-idle", status="idle",
        native_id="acp-idle", parent_id="agy-orch", parent_name="agy-orch",
    )

    mgr = manager_module.SessionManager()
    spawned = []
    monkeypatch.setattr(
        manager_module, "spawn_supervised",
        lambda coro, label: spawned.append((coro, label)),
    )
    try:
        await mgr.auto_resume_all()
        assert len(spawned) == 2
        for coro, _label in spawned:
            await coro
        for sid in ("agy-orch", "agy-worker"):
            s = mgr.sessions[sid]
            if s._listen_task is not None:
                await asyncio.wait_for(s._listen_task, timeout=4)
            await s._drain_persist()
            assert s._last_turn_ok is True, db.get_logs(sid)
        # Wait for any auto-report turn on agy-orch to settle cleanly before teardown.
        orch_session = mgr.sessions["agy-orch"]
        if getattr(mgr.sessions["agy-worker"], "_auto_report_task", None) is not None:
            await asyncio.wait_for(mgr.sessions["agy-worker"]._auto_report_task, timeout=4)
        # A report held during the restart turn gets its own listener only after
        # the durable mailbox drain submits it. Settle that turn before simulating startup.
        drains = [task for task in orch_session._background_tasks
                  if task.get_coro().__qualname__ == "TurnManager._deliver_mailbox"]
        if drains:
            await asyncio.wait_for(asyncio.gather(*drains), timeout=4)
        if orch_session._listen_task is not None:
            await asyncio.wait_for(orch_session._listen_task, timeout=4)
        await orch_session._drain_persist()

        prompts = [r for r in stand.trace() if r["method"] == "prompt_start"]
        prompt_texts = [p["text"] for p in prompts]
        assert any("restarted while your turn was running" in t for t in prompt_texts)
        assert any("V-1321 cut worker task" in t for t in prompt_texts)
        assert all(p["session"] != "acp-idle" for p in prompts)

        # Idle session never woke up.
        assert mgr.sessions["agy-idle"].total_turns == 0

        # Obligations cleared: second startup schedules zero wakes.
        with db._conn() as c:
            assert c.execute("SELECT COUNT(*) FROM restart_cut_turns").fetchone()[0] == 0
        spawned.clear()
        mgr2 = manager_module.SessionManager()
        await mgr2.auto_resume_all()
        assert spawned == []
    finally:
        for s in list(mgr.sessions.values()):
            await s.abort_unpublished()


@pytest.mark.asyncio
async def test_restart_orchestra_mcp_scoping_and_invocation(monkeypatch):
    api = AsyncMock(return_value={
        "ok": True, "scheduled": True, "status": "scheduled", "cut_names": ["worker-1"],
    })
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)

    # Hidden & blocked for workers, non-spawning roles, technical lead and non-root orchestrators.
    cases = [
        ("worker", "Orchestra-orchestrator", m.ORCHESTRA_SCOPE, ""),
        ("specialist", "Orchestra-orchestrator", m.ORCHESTRA_SCOPE, ""),
        ("implementer", "Orchestra-orchestrator", m.ORCHESTRA_SCOPE, ""),
        ("full-cycle", "full-worker", m.ORCHESTRA_SCOPE, ""),
        ("sub-orchestrator", "orchestra-cto", m.ORCHESTRA_SCOPE, "Orchestra-orchestrator"),
        ("orchestrator", "Orchestra-orchestrator", m.ORCHESTRA_SCOPE, "parent"),
        ("orchestrator", "seedon-orchestrator", "/home/exampleuser/projects/seedon", ""),
        ("orchestrator", "other-orch", m.ORCHESTRA_SCOPE, ""),
        ("orchestrator", "Orchestra-orchestrator", "/home/exampleuser/projects/seedon", ""),
    ]
    for role, name, scope, parent_name in cases:
        monkeypatch.setattr(m, "ROLE", role)
        monkeypatch.setattr(m, "WORKER_NAME", name)
        monkeypatch.setattr(m, "SCOPE", scope)
        monkeypatch.setattr(m, "PARENT_NAME", parent_name)
        for compact in ("1", "0"):
            monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", compact)
            tools = {tool.name: tool for tool in await m.mcp.list_tools()}
            assert "restart_orchestra" not in tools
            if "orchestra_tool_call" in tools:
                assert "restart_orchestra" not in tools["orchestra_tool_call"].description
        for caller in ("restart_orchestra", "orchestra_tool_describe", "orchestra_tool_call"):
            args = {"reason": "x"} if caller == "restart_orchestra" else {"tool": "restart_orchestra"}
            res = await m.mcp.call_tool(caller, args)
            assert res.isError and res.structuredContent["error"]["code"] == "tool_not_allowed"
    api.assert_not_awaited()

    # Exposed as a deferred tool and callable via orchestra_tool_call for Orchestra-orchestrator in Orchestra scope.
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    compact_tools = {t.name: t for t in await m.mcp.list_tools()}
    assert "restart_orchestra" not in compact_tools
    assert "restart_orchestra" in compact_tools["orchestra_tool_call"].description

    desc = await m.mcp.call_tool("orchestra_tool_describe", {"tool": "restart_orchestra"})
    assert not desc.isError
    assert desc.structuredContent["result"]["name"] == "restart_orchestra"

    res = await m.mcp.call_tool(
        "orchestra_tool_call",
        {"tool": "restart_orchestra", "arguments": {"reason": "apply V-1321", "force": True}},
    )
    assert not res.isError
    assert res.structuredContent == {"result": api.return_value, "error": None}
    api.assert_awaited_once_with(
        "POST", "/api/system/restart-orchestra",
        json={"force": True, "cancel": False, "reason": "apply V-1321"},
        timeout=90,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role,parent_name,parent_id", [
    ("sub-orchestrator", "", ""),
    ("orchestrator", "parent", ""),
    ("orchestrator", "", "parent-id"),
])
async def test_restart_http_rejects_non_root_even_with_ceo_name(monkeypatch, role, parent_name, parent_id):
    db.init_db()
    row = _save_agy_session(
        Path(temp_rules.ORCHESTRA_SCOPE), sid="lookalike", name="Orchestra-orchestrator",
        is_orchestrator=True, parent_name=parent_name, parent_id=parent_id,
    )
    db.save_session({**row, "role": role})
    restart = AsyncMock()
    monkeypatch.setattr(system_routes, "_request_wake_restart", restart)
    app = FastAPI()
    app.include_router(system_routes.router)
    headers = {"x-orchestra-session-id": row["id"], "x-orchestra-mcp-proof": issue_mcp_proof(row["id"])}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/api/system/restart-orchestra", "/api/restart"):
            response = await client.post(path, headers=headers)
            assert response.status_code == 403
    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_route_authorizes_orchestra_orchestrator_and_persists_wake(tmp_path, monkeypatch):
    db.init_db()
    orch_scope = Path(temp_rules.ORCHESTRA_SCOPE)
    _save_agy_session(
        orch_scope, sid="root-orch-id", name="Orchestra-orchestrator",
        status="running", is_orchestrator=True,
    )
    _save_agy_session(
        orch_scope, sid="orch-worker-id", name="worker-1",
        status="idle", is_orchestrator=False, parent_id="root-orch-id",
        parent_name="Orchestra-orchestrator",
    )
    _save_agy_session(
        tmp_path, sid="seedon-orch-id", name="seedon-orchestrator",
        status="idle", is_orchestrator=True,
    )

    from app import main as app_main
    monkeypatch.setattr(system_routes, "_drain_sessions", lambda: [])
    monkeypatch.setattr(app_main, "drain_mutating_requests", AsyncMock())
    monkeypatch.setattr(app_main, "inflight_mutating_count", lambda: 0)
    monkeypatch.setattr(system_routes, "_drain_restart_durable_state", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(system_routes, "_record_restart_outcome_bounded", AsyncMock(return_value=None))
    monkeypatch.setattr(system_routes, "_arm_supervisor_exit_guard", MagicMock())
    monkeypatch.setattr(system_routes, "_signal_restart_and_disarm_on_failure", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(system_routes, "_reopen_admission_if_still_alive", AsyncMock())

    monkeypatch.setattr(system_routes, "RESTART_WAKE_DELAY_S", 60.0)
    app = FastAPI()
    app.include_router(system_routes.router)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Worker & foreign orchestrator are rejected with 403 and persist no wake marker.
            for bad_sid in ("orch-worker-id", "seedon-orch-id"):
                resp = await client.post(
                    "/api/system/restart-orchestra",
                    json={"force": True, "reason": "unauthorized"},
                    headers={
                        "x-orchestra-session-id": bad_sid,
                        "x-orchestra-mcp-proof": issue_mcp_proof(bad_sid),
                    },
                )
                assert resp.status_code == 403
                assert db.get_restart_orchestra_wake() is None

            # Orchestra-orchestrator succeeds and persists the wake marker before exit.
            resp = await client.post(
                "/api/system/restart-orchestra",
                json={"force": True, "reason": "rollout fix"},
                headers={
                    "x-orchestra-session-id": "root-orch-id",
                    "x-orchestra-mcp-proof": issue_mcp_proof("root-orch-id"),
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True and data["scheduled"] is True and data["wake_scheduled"] is True
            wake = db.get_restart_orchestra_wake()
            assert wake is not None
            assert wake["session_id"] == "root-orch-id"
            assert wake["reason"] == "rollout fix"
            assert wake["wake_id"] == data["wake_id"]

            # Abort clears the pending wake marker cleanly.
            await system_routes._abort_restart("synthetic abort")
            assert db.get_restart_orchestra_wake() is None

            # Plain dashboard/internal POST /api/restart still works without wake marker.
            plain = await client.post("/api/restart")
            assert plain.status_code == 200
            assert db.get_restart_orchestra_wake() is None
    finally:
        for task in list(system_routes._restart_tasks):
            task.cancel()
        await system_routes._abort_restart("test cleanup")


@pytest.mark.asyncio
@pytest.mark.parametrize(("orch_status", "cut_names"), [
    ("idle", []), ("idle", ["worker-alpha"]), ("interrupted", ["worker-alpha"]),
])
async def test_restart_orchestra_wakes_antigravity_orchestrator_once_and_clears_marker(
    stand, tmp_path, monkeypatch, orch_status, cut_names,
):
    from app import bg_jobs

    db.init_db()
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", MagicMock())
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    _patch_fast_stagger_sleep(monkeypatch)
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})

    orch = _save_agy_session(
        tmp_path, sid="root-orch-id", name="Orchestra-orchestrator",
        status=orch_status, native_id="acp-root", is_orchestrator=True,
    )
    _bind_native_session(stand.home, "acp-root", "root-orch-id")
    wake = db.save_restart_orchestra_wake({
        "wake_id": "wake-1321",
        "session_id": "root-orch-id",
        "session_name": "Orchestra-orchestrator",
        "scope": str(tmp_path),
        "reason": "verify V-1321 rollout",
        "cut_names": cut_names,
    })

    # Verify ensure_interactive_input rejects mismatched wake_id or foreign target.
    valid_prov = MessageProvenance("platform", ("Orchestra",), "restart_wake", "wake-1321")
    ensure_interactive_input(orch["model"], valid_prov, target_session=orch)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            orch["model"],
            MessageProvenance("platform", ("Orchestra",), "restart_wake", "wrong-id"),
            target_session=orch,
        )
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            orch["model"], valid_prov, target_session={**orch, "id": "other-session"},
        )

    mgr = manager_module.SessionManager()
    spawned = []
    monkeypatch.setattr(
        manager_module, "spawn_supervised",
        lambda coro, label: spawned.append((coro, label)),
    )
    try:
        await mgr.auto_resume_all()
        assert len(spawned) == 1, "must wake Orchestra-orchestrator exactly once"
        await spawned[0][0]
        s = mgr.sessions["root-orch-id"]
        if s._listen_task is not None:
            await asyncio.wait_for(s._listen_task, timeout=4)
        await s._drain_persist()
        assert s._last_turn_ok is True

        prompts = [r for r in stand.trace() if r["method"] == "prompt_start"]
        assert len(prompts) == 1
        delivered = prompts[0]["text"]
        assert "Orchestra restart completed" in delivered
        assert f"MainPID={os.getpid()}" in delivered
        assert ("worker-alpha" in delivered) is bool(cut_names)
        assert "verify V-1321 rollout" in delivered

        # Marker and cut-turn rows cleared -> subsequent startup does not loop.
        assert db.get_restart_orchestra_wake() is None
        with db._conn() as c:
            assert c.execute("SELECT COUNT(*) FROM restart_cut_turns").fetchone()[0] == 0
        spawned.clear()
        mgr2 = manager_module.SessionManager()
        await mgr2.auto_resume_all()
        assert spawned == []
    finally:
        for s in list(mgr.sessions.values()):
            await s.abort_unpublished()


@pytest.mark.asyncio
async def test_restart_orchestra_wake_survives_startup_cancellation(tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", MagicMock())
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    _patch_fast_stagger_sleep(monkeypatch)
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})

    _save_agy_session(
        tmp_path, sid="root-orch-id", name="Orchestra-orchestrator",
        status="idle", native_id="acp-root", is_orchestrator=True,
    )
    db.save_restart_orchestra_wake({
        "wake_id": "wake-cancel",
        "session_id": "root-orch-id",
        "session_name": "Orchestra-orchestrator",
        "scope": str(tmp_path),
        "reason": "survive cancel",
        "cut_names": [],
    })

    mgr = manager_module.SessionManager()
    mgr.send = AsyncMock(side_effect=asyncio.CancelledError())
    spawned = []
    monkeypatch.setattr(
        manager_module, "spawn_supervised",
        lambda coro, label: spawned.append(coro),
    )
    try:
        await mgr.auto_resume_all()
        assert len(spawned) == 1
        with pytest.raises(asyncio.CancelledError):
            await spawned[0]
        assert db.get_restart_orchestra_wake()["wake_id"] == "wake-cancel"
    finally:
        for s in list(mgr.sessions.values()):
            await s.abort_unpublished()


@pytest.mark.asyncio
async def test_forced_restart_orchestra_returns_promptly_without_waiting_on_callers_turn(
    tmp_path, monkeypatch, fast_restart_readiness,
):
    """V-1324: even an explicitly forced restart must reply before drain/flush."""
    import time

    db.init_db()
    orch_scope = Path(temp_rules.ORCHESTRA_SCOPE)
    _save_agy_session(orch_scope, sid="root-orch-id", name="Orchestra-orchestrator",
                      status="running", is_orchestrator=True)
    gate = asyncio.Event()
    started = []

    async def slow_restart(*args, **kwargs):
        started.append(True)
        await gate.wait()  # models a drain that never finishes while the caller's turn is open
        return {"ok": True}

    monkeypatch.setattr(system_routes, "restart_server", slow_restart)
    monkeypatch.setattr(system_routes, "RESTART_WAKE_DELAY_S", 0.05)
    app = FastAPI()
    app.include_router(system_routes.router)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            t0 = time.monotonic()
            resp = await client.post(
                "/api/system/restart-orchestra",
                json={"force": True, "reason": "prompt"},
                headers={"x-orchestra-session-id": "root-orch-id",
                         "x-orchestra-mcp-proof": issue_mcp_proof("root-orch-id")},
            )
            assert time.monotonic() - t0 < 1.0
            data = resp.json()
            assert resp.status_code == 200 and data["scheduled"] is True and data["wake_scheduled"] is True
            wake = db.get_restart_orchestra_wake()
            assert wake and wake["wake_id"] == data["wake_id"] and wake["reason"] == "prompt"
            await asyncio.sleep(0.2)
            assert started  # restart proceeds detached after the response
    finally:
        gate.set()
        for task in list(system_routes._restart_tasks):
            task.cancel()
        await system_routes._abort_restart("test cleanup")


@pytest.mark.asyncio
async def test_detached_restart_failure_clears_wake_marker(tmp_path, monkeypatch):
    db.init_db()
    orch_scope = Path(temp_rules.ORCHESTRA_SCOPE)
    _save_agy_session(orch_scope, sid="root-orch-id", name="Orchestra-orchestrator",
                      status="running", is_orchestrator=True)
    monkeypatch.setattr(system_routes, "restart_server", AsyncMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(system_routes, "RESTART_WAKE_DELAY_S", 0.01)
    data = await system_routes._schedule_wake_restart(
        {"session_id": "root-orch-id", "session_name": "Orchestra-orchestrator",
         "scope": str(orch_scope), "reason": "x"})
    assert db.get_restart_orchestra_wake()["wake_id"] == data["wake_id"]
    await asyncio.sleep(0.2)
    assert db.get_restart_orchestra_wake() is None
