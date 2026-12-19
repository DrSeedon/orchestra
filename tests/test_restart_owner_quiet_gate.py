"""Owner-active quiet restart gate (owner decision 2026-12-10 19:46)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app import db, mcp_stdio as m, owner_activity, temp_rules
from app.events import MessageProvenance
from app.mcp_proof import issue_mcp_proof
from app.restart_drain import DrainController
from app.routes import (
    owner_activity as owner_activity_routes,
    sessions as sessions_routes,
    system as system_routes,
)
from tests.test_restart_mcp_preflight import checkout, fast_restart_readiness

pytestmark = pytest.mark.usefixtures("no_real_exit_guard")


@pytest.fixture
def advance_owner_clock(monkeypatch):
    now = 2_000_000.0
    monkeypatch.setattr(owner_activity, "_now", lambda: now)

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    return advance


def _seed_orchestra_root_orch(sid: str = "root-orch-quiet") -> dict:
    db.init_db()
    scope = str(Path(temp_rules.ORCHESTRA_SCOPE))
    row = {
        "id": sid,
        "name": "Orchestra-orchestrator",
        "scope": scope,
        "cwd": scope,
        "model": "antigravity/gemini-4-carbon-medium",
        "backend_type": "antigravity",
        "system_prompt": "",
        "status": "running",
        "session_id": "acp-root",
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": None,
        "is_orchestrator": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "role": "orchestrator",
        "pipeline": "default",
        "color": "",
        "parent_id": "",
        "parent_name": "",
        "mcp_servers_custom": "",
    }
    db.save_session(row)
    return row


def _root_headers(sid: str = "root-orch-quiet") -> dict[str, str]:
    return {
        "x-orchestra-session-id": sid,
        "x-orchestra-mcp-proof": issue_mcp_proof(sid),
    }


def _mini_app(monkeypatch) -> FastAPI:
    fake_mgr = SimpleNamespace(
        sessions={},
        stats=lambda _scope=None: {"active": 1, "total_sessions": 2, "total_cost_usd": 0.1},
        get_by_name=lambda _name, _scope="": None,
        send=AsyncMock(return_value=None),
    )
    fake_mgr.drain = DrainController(fake_mgr)
    monkeypatch.setattr(system_routes, "manager", fake_mgr)
    app = FastAPI()
    app.include_router(system_routes.router)
    app.include_router(owner_activity_routes.router)
    app.include_router(sessions_routes.router)
    return app


def test_owner_activity_tracker_initial_and_monotonic(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_RESTART_OWNER_QUIET_S", raising=False)
    state0 = owner_activity.get_owner_activity_state(now=1000.0)
    assert state0["active"] is False
    assert state0["last_activity_ts"] is None
    assert state0["owner_idle_s"] is None
    assert state0["quiet_required_s"] == 600.0
    assert state0["remaining_quiet_s"] == 0.0

    rec = owner_activity.note_owner_activity("dashboard_typing", now=1000.0)
    assert rec == {"ok": True, "last_activity_ts": 1000.0, "source": "dashboard_typing"}

    # Older timestamp never moves last_owner_activity_ts backwards.
    rec_old = owner_activity.note_owner_activity("dashboard_nav", now=950.0)
    assert rec_old["last_activity_ts"] == 1000.0
    assert rec_old["source"] == "dashboard_typing"

    active_state = owner_activity.get_owner_activity_state(now=1030.0)
    assert active_state["active"] is True
    assert active_state["owner_idle_s"] == 30.0
    assert active_state["quiet_required_s"] == 600.0
    assert active_state["remaining_quiet_s"] == 570.0
    assert active_state["last_activity_source"] == "dashboard_typing"

    quiet_state = owner_activity.get_owner_activity_state(now=1600.0)
    assert quiet_state["active"] is False
    assert quiet_state["owner_idle_s"] == 600.0
    assert quiet_state["remaining_quiet_s"] == 0.0


@pytest.mark.asyncio
async def test_active_owner_defers_restart_without_pending_countdown_banner(monkeypatch):
    _seed_orchestra_root_orch()
    monkeypatch.delenv("ORCHESTRA_RESTART_OWNER_QUIET_S", raising=False)

    now = 2_000_000.0
    monkeypatch.setattr(owner_activity, "_now", lambda: now)
    owner_activity.note_owner_activity("dashboard_typing", now=now - 30.0)

    schedule_mock = AsyncMock(return_value={"ok": True, "scheduled": True, "wake_id": "w1"})
    monkeypatch.setattr(system_routes, "_schedule_wake_restart", schedule_mock)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Even force=True / mode='force' does NOT bypass the owner-active quiet gate.
        resp = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "deploy fix", "mode": "force", "force": True},
            headers=_root_headers(),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "deferred_owner_active"
        assert data["scheduled"] is True
        assert data["deferred"] is True
        assert data["owner_idle_s"] == 30.0
        assert data["quiet_required_s"] == 600.0
        assert data["remaining_quiet_s"] == 570.0
        assert data["last_activity_source"] == "dashboard_typing"
        assert data["reason"] == "deploy fix"
        schedule_mock.assert_not_awaited()

        # /api/restart/pending and /api/stats MUST keep pending=False & state='open'
        # so the dashboard never displays a scary "~0s" countdown banner.
        pending = (await client.get("/api/restart/pending")).json()
        assert pending["pending"] is False
        assert pending["state"] == "open"
        assert pending["deferred_owner_active"] is True
        assert pending["deferred_reason"] == "deploy fix"

        stats = (await client.get("/api/stats")).json()
        assert stats["restart_pending"]["pending"] is False
        assert stats["restart_pending"]["state"] == "open"
        assert stats["restart_pending"]["deferred_owner_active"] is True


@pytest.mark.asyncio
async def test_deferred_waiter_extends_on_new_activity_and_fires_after_continuous_quiet(
    monkeypatch, advance_owner_clock, fast_restart_readiness,
):
    _seed_orchestra_root_orch()
    monkeypatch.setenv("ORCHESTRA_RESTART_OWNER_QUIET_S", "0.15")

    fired = asyncio.Event()
    fired_reasons: list[str] = []

    async def fake_schedule(wake_request: dict, *, readiness: bytes) -> dict:
        fired_reasons.append(str(wake_request.get("reason") or ""))
        fired.set()
        return {"ok": True, "scheduled": True, "wake_scheduled": True, "wake_id": "deferred-fired"}

    monkeypatch.setattr(system_routes, "_schedule_wake_restart", fake_schedule)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        owner_activity.note_owner_activity("dashboard_send")
        resp = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "batch rollout"},
            headers=_root_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "deferred_owner_active"
        assert not fired.is_set()

        # Let the watcher start waiting on the original quiet deadline.
        await asyncio.sleep(0)
        polled = asyncio.Event()
        get_owner_state = system_routes.get_owner_activity_state

        def observe_owner_state() -> dict:
            state = get_owner_state()
            polled.set()
            return state

        monkeypatch.setattr(system_routes, "get_owner_activity_state", observe_owner_state)

        # Type again and let the watcher check after the original quiet deadline.
        advance_owner_clock(0.07)
        assert not fired.is_set()
        owner_activity.note_owner_activity("dashboard_typing")
        advance_owner_clock(0.09)
        await asyncio.wait_for(polled.wait(), timeout=1.5)
        assert not fired.is_set()

        # Type again and let the watcher check after the previous quiet deadline.
        polled.clear()
        advance_owner_clock(0.04)
        assert not fired.is_set(), "restart must not fire while owner keeps typing"
        owner_activity.note_owner_activity("dashboard_typing")
        advance_owner_clock(0.04)
        await asyncio.wait_for(polled.wait(), timeout=1.5)
        assert not fired.is_set()

        # Now stop typing for a full quiet window.
        advance_owner_clock(0.12)
        await asyncio.wait_for(fired.wait(), timeout=1.5)
        assert fired_reasons == ["batch rollout"]
        assert system_routes._deferred_owner_restart is None


@pytest.mark.asyncio
async def test_idempotent_second_restart_call_reuses_single_deferred_watcher(monkeypatch):
    _seed_orchestra_root_orch()
    monkeypatch.setenv("ORCHESTRA_RESTART_OWNER_QUIET_S", "600")
    owner_activity.note_owner_activity("dashboard_typing")

    schedule_mock = AsyncMock(return_value={"ok": True, "scheduled": True})
    monkeypatch.setattr(system_routes, "_schedule_wake_restart", schedule_mock)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "first commit"},
            headers=_root_headers(),
        )
        assert r1.status_code == 200
        d1 = r1.json()
        first_task = system_routes._deferred_owner_restart.task
        tasks_after_first = [
            t for t in system_routes._restart_tasks if t.get_name().startswith("deferred-owner-restart-")
        ]
        assert len(tasks_after_first) == 1

        r2 = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "first + second commit"},
            headers=_root_headers(),
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["status"] == "deferred_owner_active"
        assert d2["deferred_id"] == d1["deferred_id"]
        assert d2["reason"] == "first + second commit"
        assert system_routes._deferred_owner_restart.task is first_task
        tasks_after_second = [
            t for t in system_routes._restart_tasks if t.get_name().startswith("deferred-owner-restart-")
        ]
        assert len(tasks_after_second) == 1
        schedule_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_via_restart_orchestra_and_cancel_endpoint_stops_deferred_restart(
    monkeypatch, advance_owner_clock,
):
    _seed_orchestra_root_orch()
    monkeypatch.setenv("ORCHESTRA_RESTART_OWNER_QUIET_S", "0.15")

    schedule_mock = AsyncMock(return_value={"ok": True, "scheduled": True})
    monkeypatch.setattr(system_routes, "_schedule_wake_restart", schedule_mock)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1) Cancel via restart_orchestra(cancel=True)
        owner_activity.note_owner_activity("dashboard_typing")
        r_defer = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "will cancel via mcp"},
            headers=_root_headers(),
        )
        assert r_defer.json()["status"] == "deferred_owner_active"
        first_task = system_routes._deferred_owner_restart.task
        await asyncio.sleep(0)

        r_cancel = await client.post(
            "/api/system/restart-orchestra",
            json={"cancel": True},
            headers=_root_headers(),
        )
        assert r_cancel.status_code == 200
        cancel_data = r_cancel.json()
        assert cancel_data["ok"] is True
        assert cancel_data["cancelled"] is True
        assert cancel_data["status"] == "cancelled"
        assert cancel_data["was_deferred_owner_active"] is True
        assert system_routes._deferred_owner_restart is None
        assert first_task.cancelling()

        advance_owner_clock(0.25)
        await first_task
        schedule_mock.assert_not_awaited()

        # 2) Cancel via POST /api/restart/cancel
        owner_activity.note_owner_activity("dashboard_nav")
        r_defer2 = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "will cancel via endpoint"},
            headers=_root_headers(),
        )
        assert r_defer2.json()["status"] == "deferred_owner_active"
        second_task = system_routes._deferred_owner_restart.task
        await asyncio.sleep(0)

        r_cancel2 = await client.post("/api/restart/cancel")
        assert r_cancel2.status_code == 200
        c2 = r_cancel2.json()
        assert c2["ok"] is True
        assert c2["cancelled"] is True
        assert c2["status"] == "cancelled"
        assert c2["was_deferred_owner_active"] is True
        assert system_routes._deferred_owner_restart is None
        assert second_task.cancelling()

        advance_owner_clock(0.25)
        await second_task
        schedule_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_while_owner_active_bypasses_gate_and_cancels_deferred_watcher(
    monkeypatch, advance_owner_clock,
):
    _seed_orchestra_root_orch()
    monkeypatch.setenv("ORCHESTRA_RESTART_OWNER_QUIET_S", "0.4")

    schedule_calls: list[dict] = []

    async def fake_schedule(wake_request: dict, *, readiness: bytes) -> dict:
        schedule_calls.append(dict(wake_request))
        return {"ok": True, "scheduled": True, "wake_scheduled": True, "wake_id": "forced-now"}

    monkeypatch.setattr(system_routes, "_schedule_wake_restart", fake_schedule)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # First schedule a deferred restart while owner is freshly active.
        owner_activity.note_owner_activity("dashboard_typing")
        r_defer = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "deferred first"},
            headers=_root_headers(),
        )
        assert r_defer.json()["status"] == "deferred_owner_active"
        deferred_task = system_routes._deferred_owner_restart.task
        assert deferred_task is not None
        await asyncio.sleep(0)

        # Explicit owner "restart now" override bypasses gate immediately and cancels watcher.
        r_now = await client.post(
            "/api/system/restart-orchestra",
            json={"reason": "owner requested now", "force_while_owner_active": True},
            headers=_root_headers(),
        )
        assert r_now.status_code == 200
        d_now = r_now.json()
        assert d_now["ok"] is True
        assert d_now["status"] == "scheduled"
        assert d_now["scheduled"] is True
        assert system_routes._deferred_owner_restart is None
        assert len(schedule_calls) == 1
        assert schedule_calls[0]["reason"] == "owner requested now"

        # Wait past quiet window — cancelled deferred watcher must NOT fire a second time.
        assert deferred_task.cancelling()
        advance_owner_clock(0.5)
        await deferred_task
        assert len(schedule_calls) == 1
        assert deferred_task.done()


@pytest.mark.asyncio
async def test_legacy_api_restart_agent_path_honors_gate_and_owner_override(monkeypatch):
    _seed_orchestra_root_orch()
    monkeypatch.setenv("ORCHESTRA_RESTART_OWNER_QUIET_S", "600")
    owner_activity.note_owner_activity("telegram_message")

    schedule_mock = AsyncMock(return_value={"ok": True, "scheduled": True, "wake_id": "legacy-w"})
    monkeypatch.setattr(system_routes, "_schedule_wake_restart", schedule_mock)

    app = _mini_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_deferred = await client.post(
            "/api/restart",
            json={"reason": "legacy agent restart", "force": True},
            headers=_root_headers(),
        )
        assert r_deferred.status_code == 200
        assert r_deferred.json()["status"] == "deferred_owner_active"
        schedule_mock.assert_not_awaited()

        r_override = await client.post(
            "/api/restart",
            json={"reason": "legacy override", "owner_override": True},
            headers=_root_headers(),
        )
        assert r_override.status_code == 200
        assert r_override.json()["status"] == "scheduled"
        schedule_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_background_polls_do_not_update_activity_while_genuine_actions_do(monkeypatch):
    _seed_orchestra_root_orch()
    app = _mini_app(monkeypatch)

    # Stub sessions_routes.manager so /api/sessions/{name}/send succeeds for operator.
    target_session = SimpleNamespace(
        id="root-orch-quiet",
        name="Orchestra-orchestrator",
        scope=str(Path(temp_rules.ORCHESTRA_SCOPE)),
        status="idle",
        model="antigravity/gemini-4-carbon-medium",
        is_orchestrator=True,
        role="orchestrator",
        parent_id="",
        parent_name="",
    )
    fake_sessions_mgr = SimpleNamespace(
        sessions={target_session.id: target_session},
        get=lambda sid: target_session if sid == target_session.id else None,
        get_by_name=lambda name, scope="": target_session if name == target_session.name else None,
        ensure_loaded=AsyncMock(return_value=target_session),
        send=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(sessions_routes, "manager", fake_sessions_mgr)
    monkeypatch.setattr("app.auth.is_auth_enabled", lambda: True)
    monkeypatch.setattr("app.auth.validate_session", lambda tok: tok == "valid-owner-cookie")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Background polls MUST NEVER touch owner activity.
        for path in ("/api/orchestrators", "/api/stats", "/api/restart/pending"):
            resp = await client.get(path)
            assert resp.status_code == 200
        assert owner_activity.last_owner_activity_ts is None
        assert owner_activity.get_owner_activity_state()["active"] is False

        # Passive presence events (ping/blur/visibility) MUST NOT mark owner active.
        for ev_type in ("ping", "blur", "visibility"):
            r_passive = await client.post(
                "/api/owner-activity/events",
                json={
                    "event_id": f"passive-{ev_type}-1234",
                    "tab_token": "tab-token-123456",
                    "event_type": ev_type,
                    "scope": "/home/exampleuser/orchestra",
                },
            )
            assert r_passive.status_code == 200
        assert owner_activity.last_owner_activity_ts is None

        # Explicit lightweight ping endpoint DOES record owner activity.
        r_ping = await client.post("/api/owner/activity", json={"source": "dashboard_typing"})
        assert r_ping.status_code == 200
        ping_body = r_ping.json()
        assert ping_body["ok"] is True
        assert ping_body["source"] == "dashboard_typing"
        assert isinstance(ping_body["last_activity_ts"], float)
        assert owner_activity.get_owner_activity_state()["active"] is True

        # Active presence events ('input' and 'scope') DO record owner activity.
        owner_activity.reset_owner_activity_state()
        r_scope = await client.post(
            "/api/owner-activity/events",
            json={
                "event_id": "active-scope-1234",
                "tab_token": "tab-token-123456",
                "event_type": "scope",
                "scope": "/home/exampleuser/orchestra",
            },
        )
        assert r_scope.status_code == 200
        assert owner_activity.last_owner_activity_source == "dashboard_nav"

        # Operator POST /api/sessions/{name}/send DOES record dashboard_send.
        owner_activity.reset_owner_activity_state()
        client.cookies.set("session", "valid-owner-cookie")
        r_send = await client.post(
            "/api/sessions/Orchestra-orchestrator/send",
            json={"message": "hello", "scope": target_session.scope, "channel": "dashboard"},
        )
        assert r_send.status_code == 200, r_send.text
        assert owner_activity.last_owner_activity_source == "dashboard_send"
        assert owner_activity.get_owner_activity_state()["active"] is True

    # db.add_log with origin='user' maps subtypes properly.
    for subtype, expected_source in (
        ("dashboard", "dashboard_send"),
        ("dashboard_voice", "dashboard_voice"),
        ("telegram", "telegram_message"),
        ("telegram_fallback", "telegram_message"),
    ):
        owner_activity.reset_owner_activity_state()
        db.add_log(
            "root-orch-quiet",
            datetime.now(timezone.utc),
            "user_message",
            f"msg-{subtype}",
            provenance=MessageProvenance("user", ("user",), subtype),
        )
        assert owner_activity.last_owner_activity_source == expected_source
        assert owner_activity.get_owner_activity_state()["active"] is True

    # Non-user logs (agent/system) do NOT mark owner active.
    owner_activity.reset_owner_activity_state()
    db.add_log(
        "root-orch-quiet",
        datetime.now(timezone.utc),
        "user_message",
        "agent report",
        provenance=MessageProvenance("agent", ("worker-1",), "direct_message"),
    )
    assert owner_activity.last_owner_activity_ts is None


@pytest.mark.asyncio
async def test_mcp_restart_orchestra_forwards_force_while_owner_active_and_cancel(monkeypatch):
    api = AsyncMock(return_value={"ok": True, "status": "scheduled"})
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")

    # 1) force_while_owner_active=True forwarded in JSON body.
    res = await m.mcp.call_tool(
        "restart_orchestra",
        {"reason": "owner asked now", "force_while_owner_active": True},
    )
    assert not res.isError
    api.assert_awaited_once_with(
        "POST",
        "/api/system/restart-orchestra",
        json={
            "reason": "owner asked now",
            "force": False,
            "cancel": False,
            "force_while_owner_active": True,
        },
        timeout=90,
    )

    # 2) cancel=True forwarded cleanly (and force_while_owner_active omitted when False).
    api.reset_mock()
    res_cancel = await m.mcp.call_tool(
        "restart_orchestra",
        {"cancel": True},
    )
    assert not res_cancel.isError
    api.assert_awaited_once_with(
        "POST",
        "/api/system/restart-orchestra",
        json={"reason": "", "force": False, "cancel": True},
        timeout=90,
    )
