"""V-1327: Antigravity quota-exhaustion parsing, durable post-reset limit_wake, and ACP admission."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import (
    antigravity_acp,
    backend_antigravity,
    bg_jobs,
    db,
    limit_wake,
    manager as manager_module,
    models,
    provider_safety,
)
from app.antigravity_acp import ensure_interactive_input
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.native_requests import bind_session, profile_epoch
from app.routes import system as system_routes
from app.session import AgentSession
from tests.test_antigravity_acp import stand

pytestmark = pytest.mark.usefixtures("no_real_exit_guard")


def _bind_native_session(home: Path, native_id: str, app_id: str) -> None:
    owner = SimpleNamespace(home=home, epoch=profile_epoch(home))
    bind_session(owner, native_id, app_id)


def _save_agy_session(
    scope: Path,
    *,
    sid: str,
    name: str,
    model: str = "antigravity/gemini-4-neon-medium",
    status: str = "idle",
    native_id: str | None = None,
    is_orchestrator: bool = False,
    parent_id: str = "",
    parent_name: str = "",
    task_id: str = "",
) -> dict:
    row = {
        "id": sid,
        "name": name,
        "scope": str(scope),
        "cwd": str(scope),
        "model": model,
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
        "task_id": task_id,
        "mcp_servers_custom": "",
    }
    db.save_session(row)
    return row


def _log_quota_interrupted_turn(
    sid: str,
    *,
    reset_ts: float,
    task_prompt: str = "Finish implementing feature X",
    raw_error: str = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h4m5s.",
    trigger_origin: str = "user",
    trigger_sender: str = "owner",
) -> int:
    t0 = datetime.now(timezone.utc) - timedelta(seconds=3)
    db.add_log(
        sid,
        t0,
        "user_message",
        task_prompt,
        provenance=MessageProvenance(trigger_origin, (trigger_sender,)),
    )
    db.add_log(
        sid,
        t0 + timedelta(seconds=1),
        "provider_limit",
        json.dumps({
            "status": "rejected",
            "provider": "antigravity",
            "rate_limit_type": "subscription",
            "resets_at": reset_ts,
            "raw_error": raw_error,
        }),
    )
    db.add_log(
        sid,
        t0 + timedelta(seconds=2),
        "error",
        provider_safety.antigravity_cooldown_message(reset_ts),
    )
    db.add_log(
        sid,
        t0 + timedelta(seconds=3),
        "status",
        "turn ended (antigravity_cooldown, 0 turns, стоимость хода недоступна: ACP не подтвердил дельту )",
    )
    with db._conn() as c:
        row = c.execute(
            "SELECT id FROM logs WHERE session_id=? AND type='status' AND content LIKE 'turn ended%' ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
    assert row is not None
    return int(row["id"])


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "v1327.db")
    db.init_db()
    monkeypatch.setattr(models, "is_provider_disabled", lambda _: False)
    provider_safety.clear_antigravity_cooldown()
    monkeypatch.setattr(limit_wake, "_last_auto_schedule", None)
    monkeypatch.setitem(system_routes._antigravity_usage_cache, "data", None)
    monkeypatch.setitem(system_routes._antigravity_usage_cache, "five_hour", None)
    monkeypatch.setitem(system_routes._antigravity_usage_cache, "ts", 0.0)
    yield tmp_path
    provider_safety.clear_antigravity_cooldown()


# ── (a) Parsing Individual quota reached, durations, ISO timestamps, cache fallback ──


@pytest.mark.parametrize(
    ("text", "expected_seconds"),
    [
        (
            "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h4m5s.",
            2 * 3600 + 4 * 60 + 5,
        ),
        ("Individual quota reached. Resets in 45m", 45 * 60),
        ("Quota reached. Resets in 1d3h2m1s.", 86400 + 3 * 3600 + 2 * 60 + 1),
        ("QUOTA LIMIT REACHED; RESETS IN 1D2H", 86400 + 2 * 3600),
        ("Individual quota reached — resets in 45M10S!", 45 * 60 + 10),
        ("Individual quota reached. Resets in 30s", 30),
        ("Individual quota reached. Resets in 2 hours 4 minutes 5 seconds", 2 * 3600 + 4 * 60 + 5),
    ],
)
def test_parse_antigravity_quota_durations(isolated_env, text, expected_seconds):
    base = 1_764_700_000.0
    matched, until_ts, reset_s = provider_safety.parse_antigravity_quota_cooldown(text, now=base)
    assert matched is True
    assert reset_s == expected_seconds
    assert until_ts == base + expected_seconds + provider_safety.ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS


def test_parse_antigravity_quota_iso_and_bucket_cache_fallback(isolated_env, monkeypatch):
    base = 1_764_700_000.0
    iso_target = datetime.fromtimestamp(base + 5400, timezone.utc).isoformat().replace("+00:00", "Z")
    matched, until_ts, reset_s = provider_safety.parse_antigravity_quota_cooldown(
        f"Individual quota reached. Resets at {iso_target}",
        now=base,
    )
    assert matched is True
    assert reset_s == 5400
    assert until_ts == base + 5400 + provider_safety.ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS

    # No explicit "Resets in ..." -> fall back to matching Antigravity bucket cache resets_at.
    gem_5h_reset = datetime.fromtimestamp(base + 3900, timezone.utc).isoformat()
    gem_7d_reset = datetime.fromtimestamp(base + 200_000, timezone.utc).isoformat()
    tp_5h_reset = datetime.fromtimestamp(base + 1200, timezone.utc).isoformat()
    tp_7d_reset = datetime.fromtimestamp(base + 300_000, timezone.utc).isoformat()
    monkeypatch.setitem(
        system_routes._antigravity_usage_cache,
        "five_hour",
        {
            "gemini-5h": {"remaining_fraction": 0.0, "reset_time": gem_5h_reset},
            "3p-5h": {"remaining_fraction": 0.2, "reset_time": tp_5h_reset},
        },
    )
    monkeypatch.setitem(
        system_routes._antigravity_usage_cache,
        "data",
        {
            "gemini-weekly": {"remaining_fraction": 0.4, "reset_time": gem_7d_reset},
            "3p-weekly": {"remaining_fraction": 0.0, "reset_time": tp_7d_reset},
        },
    )

    m_gem, u_gem, r_gem = provider_safety.parse_antigravity_quota_cooldown(
        "⚠ Individual quota reached. Please upgrade your subscription.",
        now=base,
        model="antigravity/gemini-4-neon-medium",
    )
    assert m_gem is True
    assert r_gem == 3900
    assert u_gem == base + 3900 + provider_safety.ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS

    # For 3P bucket, weekly is exhausted (remaining_fraction == 0.0) so exhausted weekly reset wins.
    m_3p, u_3p, r_3p = provider_safety.parse_antigravity_quota_cooldown(
        "Individual quota reached.",
        now=base,
        model="antigravity/claude-sonnet-5-5-medium",
    )
    assert m_3p is True
    assert r_3p == 300_000
    assert u_3p == base + 300_000 + provider_safety.ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS

    # Banner helper matches bare banners and rejects prose discussing quota.
    assert provider_safety.is_antigravity_quota_banner(
        "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h4m5s."
    )
    assert not provider_safety.is_antigravity_quota_banner(
        "The previous worker stopped with Individual quota reached. Resets in 2h4m5s."
    )


# ── (c) ensure_interactive_input admission & spoof/retry blocking ──


def test_ensure_interactive_input_verified_limit_wake_only(isolated_env):
    orch = _save_agy_session(
        isolated_env, sid="agy-orch", name="agy-orch", status="idle",
        native_id="acp-orch", is_orchestrator=True,
    )
    other = _save_agy_session(
        isolated_env, sid="agy-other", name="agy-other", status="idle",
        native_id="acp-other",
    )
    archived = _save_agy_session(
        isolated_env, sid="agy-archived", name="agy-archived", status="archived",
        native_id="acp-arch",
    )

    # Unrecorded limit_wake is rejected.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            orch["model"],
            MessageProvenance("system", ("system",), "limit_wake", "tok-valid"),
            target_session=orch,
        )

    # Recorded pending row without claimed token is still rejected.
    db.record_antigravity_quota_wake("agy-orch", "antigravity_gemini", limit_turn_id=42)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            orch["model"],
            MessageProvenance("system", ("system",), "limit_wake", "tok-valid"),
            target_session=orch,
        )

    # Claimed one-shot token admits ONLY the exact session with system/system provenance.
    db.claim_antigravity_quota_wake(
        "agy-orch", "tok-valid", provider="antigravity_gemini", limit_turn_id=42,
    )
    db.claim_antigravity_quota_wake(
        "agy-archived", "tok-arch", provider="antigravity_gemini", limit_turn_id=99,
    )

    valid_prov = MessageProvenance("system", ("system",), "limit_wake", "tok-valid")
    ensure_interactive_input(orch["model"], valid_prov, target_session=orch)

    # Wrong token, empty token, foreign session, archived session, allow_child_agent=False -> REJECTED.
    for bad_prov, target, allow_child in [
        (MessageProvenance("system", ("system",), "limit_wake", "wrong-tok"), orch, True),
        (MessageProvenance("system", ("system",), "limit_wake", ""), orch, True),
        (valid_prov, other, True),
        (MessageProvenance("system", ("system",), "limit_wake", "tok-arch"), archived, True),
        (valid_prov, orch, False),
        (MessageProvenance("platform", ("Orchestra",), "limit_wake", "tok-valid"), orch, True),
        (MessageProvenance("user", ("owner",), "limit_wake", "tok-valid"), orch, True),
        (MessageProvenance("agent", ("agy-other",), "limit_wake", "tok-valid"), orch, True),
        (MessageProvenance("system", ("spoof",), "limit_wake", "tok-valid"), orch, True),
    ]:
        with pytest.raises(ValueError, match="antigravity_interactive_only"):
            ensure_interactive_input(
                target["model"], bad_prov, target_session=target, allow_child_agent=allow_child,
            )

    # Blind retries and dreaming stay blocked even while a verified limit_wake is active!
    for blocked in ("rate_limit_retry", "server_error_retry", "dreaming", "scheduler"):
        for origin, senders in (("system", ("system",)), ("platform", ("Orchestra",))):
            with pytest.raises(ValueError, match="antigravity_interactive_only"):
                ensure_interactive_input(
                    orch["model"],
                    MessageProvenance(origin, senders, blocked, "tok-valid"),
                    target_session=orch,
                )

    # Once cleared, replaying the exact same token is rejected.
    db.clear_antigravity_quota_wake("agy-orch", expected_token="tok-valid")
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(orch["model"], valid_prov, target_session=orch)


# ── (b) Scheduling & firing limit_wake for BOTH orchestrator & worker, idle NOT woken ──


@pytest.mark.asyncio
async def test_schedule_and_fire_limit_wake_for_antigravity_orch_and_worker_not_idle(
    stand, isolated_env, monkeypatch,
):
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})
    mgr = manager_module.SessionManager()
    bg = bg_jobs.BgJobManager()
    bg.set_session_manager(mgr)
    monkeypatch.setattr(bg_jobs, "bg_manager", bg)

    # Guard: Antigravity wake scheduling/delivery must never call Google quota probe.
    probe_mock = AsyncMock(side_effect=AssertionError("must not call Google quota probe"))
    monkeypatch.setattr(backend_antigravity, "probe_antigravity_quota", probe_mock)

    _save_agy_session(
        isolated_env, sid="agy-orch", name="agy-orch",
        model="antigravity/gemini-4-carbon-medium",
        status="idle", native_id="acp-orch", is_orchestrator=True,
    )
    _bind_native_session(stand.home, "acp-orch", "agy-orch")
    _save_agy_session(
        isolated_env, sid="agy-worker", name="agy-worker",
        model="antigravity/gemini-4-carbon-medium",
        status="idle", native_id="acp-worker",
        parent_id="agy-orch", parent_name="agy-orch", task_id="V-1327",
    )
    _bind_native_session(stand.home, "acp-worker", "agy-worker")
    _save_agy_session(
        isolated_env, sid="agy-idle", name="agy-idle",
        model="antigravity/gemini-4-carbon-medium",
        status="idle", native_id="acp-idle",
        parent_id="agy-orch", parent_name="agy-orch",
    )
    _bind_native_session(stand.home, "acp-idle", "agy-idle")

    try:
        # Simulate cooldown tripped for 2h4m5s.
        now_ts = datetime.now(timezone.utc).timestamp()
        cd = provider_safety.trip_antigravity_cooldown(
            "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h4m5s.",
            now=now_ts,
        )

        # Session 1 (orchestrator) stops first -> triggers schedule_wake_auto().
        _log_quota_interrupted_turn("agy-orch", reset_ts=cd["until"])
        await limit_wake.schedule_wake_auto()

        # Session 2 (worker) stops 1 second later INSIDE Claude's 60s debounce window!
        # Must STILL be merged into the single deduplicated wake job.
        _log_quota_interrupted_turn(
            "agy-worker",
            reset_ts=cd["until"],
            trigger_origin="agent",
            trigger_sender="agy-orch",
        )
        await limit_wake.schedule_wake_auto()

        # Idle session only had a normal completed turn.
        db.add_log("agy-idle", datetime.now(timezone.utc), "status", "turn ended (end_turn, 1 turns)")

        jobs = limit_wake._active_wake_jobs()
        assert len(jobs) == 1
        job = jobs[0]
        assert job["config"]["provider"] == "antigravity_gemini"
        assert {a["id"] for a in job["config"]["agents"]} == {"agy-orch", "agy-worker"}
        # Scheduled right after cooldown (+ buffer), not before cooldown expires.
        trigger_dt = datetime.fromisoformat(job["trigger_at"])
        assert trigger_dt.timestamp() >= cd["until"] + limit_wake.ANTIGRAVITY_WAKE_BUFFER_SECONDS - 2

        # Duplicate schedule_wake_auto() call does not create duplicate jobs.
        await limit_wake.schedule_wake_auto()
        assert len(limit_wake._active_wake_jobs()) == 1
        assert {w["session_id"] for w in db.list_antigravity_quota_wakes()} == {"agy-orch", "agy-worker"}

        # Cancel background timer task so we control exact firing time.
        for task in list(bg._tasks.values()):
            task.cancel()
        bg._tasks.clear()

        # Firing while cooldown is STILL active must NOT wake anyone and must rearm.
        await limit_wake.run_wake_job(job["id"], dict(job["config"]), mgr, stagger_seconds=0)
        assert [r for r in stand.trace() if r["method"] == "prompt_start"] == []
        probe_mock.assert_not_awaited()
        rearmed_jobs = limit_wake._active_wake_jobs()
        assert len(rearmed_jobs) == 1
        rearmed = rearmed_jobs[0]
        for task in list(bg._tasks.values()):
            task.cancel()
        bg._tasks.clear()

        # Now quota reset completed -> cooldown expires -> run_wake_job wakes BOTH orch & worker!
        provider_safety.clear_antigravity_cooldown()
        await limit_wake.run_wake_job(rearmed["id"], dict(rearmed["config"]), mgr, stagger_seconds=0)

        for sid in ("agy-orch", "agy-worker"):
            s = mgr.sessions[sid]
            if s._listen_task is not None:
                await asyncio.wait_for(s._listen_task, timeout=4)
            await s._drain_persist()
            assert s._last_turn_ok is True, db.get_logs(sid)
        # Let any worker auto-report settle cleanly.
        if getattr(mgr.sessions["agy-worker"], "_auto_report_task", None) is not None:
            await asyncio.wait_for(mgr.sessions["agy-worker"]._auto_report_task, timeout=4)
        if mgr.sessions["agy-orch"]._listen_task is not None:
            await asyncio.wait_for(mgr.sessions["agy-orch"]._listen_task, timeout=4)

        prompts = [r for r in stand.trace() if r["method"] == "prompt_start"]
        woken_sessions = {p["session"] for p in prompts}
        assert "acp-orch" in woken_sessions
        assert "acp-worker" in woken_sessions
        assert "acp-idle" not in woken_sessions
        assert "agy-idle" not in mgr.sessions

        # Verify each quota-interrupted session got exactly ONE limit_wake delivery with the expected text.
        for sid in ("agy-orch", "agy-worker"):
            with db._conn() as c:
                wake_rows = c.execute(
                    "SELECT content FROM logs WHERE session_id=? AND type='user_message' "
                    "AND origin='system' AND json_extract(origin_detail, '$.subtype')='limit_wake'",
                    (sid,),
                ).fetchall()
            assert len(wake_rows) == 1, f"expected exactly 1 limit_wake for {sid}, got {len(wake_rows)}"
            text = wake_rows[0]["content"]
            assert "Antigravity quota reset completed" in text
            assert "Individual quota reached" in text
            assert "Continue your interrupted task from where you left off" in text

        # Durable wakes are cleared after delivery and never loop.
        assert db.list_antigravity_quota_wakes() == []
        assert limit_wake._load_limit_stopped_agents() == []
        assert await limit_wake.sync_antigravity_limit_wakes() == 0
    finally:
        for task in list(bg._tasks.values()):
            task.cancel()
        for s in list(mgr.sessions.values()):
            await s.abort_unpublished()


# ── (d) Restart persistence, manual resume cancellation, and banner/error capture ──


@pytest.mark.asyncio
async def test_persisted_antigravity_wake_survives_restart_and_clears_on_manual_resume(
    isolated_env, monkeypatch,
):
    sent_calls = []

    class _FakeSession:
        def __init__(self, sid, name, scope):
            self.id = sid
            self.name = name
            self.scope = scope
            self.status = "idle"
            self._manually_interrupted = False

    class _FakeManager:
        def __init__(self):
            self.sessions = {
                "agy-restart": _FakeSession("agy-restart", "agy-restart", str(isolated_env)),
                "agy-manual": _FakeSession("agy-manual", "agy-manual", str(isolated_env)),
            }

        async def ensure_loaded(self, name, scope):
            return next((s for s in self.sessions.values() if s.name == name and s.scope == scope), None)

        async def send(self, session_id, message, *, provenance=None):
            # Verify ACP gate admits this wake right here!
            target = db.get_session(session_id)
            ensure_interactive_input(target["model"], provenance, target_session=target)
            sent_calls.append((session_id, message, provenance))
            db.add_log(session_id, datetime.now(timezone.utc), "user_message", message, provenance=provenance)
            db.add_log(session_id, datetime.now(timezone.utc), "status", "turn ended (end_turn, 1 turns)")

    mgr = _FakeManager()
    bg1 = bg_jobs.BgJobManager()
    bg1.set_session_manager(mgr)
    monkeypatch.setattr(bg_jobs, "bg_manager", bg1)

    _save_agy_session(isolated_env, sid="agy-restart", name="agy-restart", status="idle", is_orchestrator=True)
    _save_agy_session(isolated_env, sid="agy-manual", name="agy-manual", status="idle")

    # Schedule wakes with a short reset time in the future.
    reset_ts = datetime.now(timezone.utc).timestamp() + 120
    _log_quota_interrupted_turn("agy-restart", reset_ts=reset_ts)
    _log_quota_interrupted_turn("agy-manual", reset_ts=reset_ts)
    await limit_wake.sync_antigravity_limit_wakes()
    assert len(limit_wake._active_wake_jobs()) == 1
    assert {w["session_id"] for w in db.list_antigravity_quota_wakes()} == {"agy-restart", "agy-manual"}

    # Simulate Orchestra process restart: drop bg1 tasks and create a fresh bg2 manager.
    for task in list(bg1._tasks.values()):
        task.cancel()
    bg1._tasks.clear()

    bg2 = bg_jobs.BgJobManager()
    bg2.set_session_manager(mgr)
    monkeypatch.setattr(bg_jobs, "bg_manager", bg2)
    await bg2.restore_from_db()

    # The persisted wake timer was restored across restart!
    restored_jobs = limit_wake._active_wake_jobs()
    assert len(restored_jobs) == 1
    assert restored_jobs[0]["id"] in bg2._tasks

    # User manually resumes `agy-manual` before the wake fires.
    db.add_log(
        "agy-manual",
        datetime.now(timezone.utc) + timedelta(seconds=5),
        "user_message",
        "Manual user resume before quota timer",
        provenance=MessageProvenance("user", ("owner",)),
    )
    db.clear_antigravity_quota_wake("agy-manual")

    # Fire the restored job now (as if reset elapsed).
    for task in list(bg2._tasks.values()):
        task.cancel()
    bg2._tasks.clear()

    await limit_wake.run_wake_job(restored_jobs[0]["id"], dict(restored_jobs[0]["config"]), mgr, stagger_seconds=0)

    # ONLY `agy-restart` woke up; manually resumed `agy-manual` was skipped!
    assert [sid for sid, _, _ in sent_calls] == ["agy-restart"]
    assert db.list_antigravity_quota_wakes() == []

    # Re-running the same job ID or syncing again delivers ZERO additional wakes.
    await limit_wake.run_wake_job(restored_jobs[0]["id"], dict(restored_jobs[0]["config"]), mgr, stagger_seconds=0)
    assert len(sent_calls) == 1
    assert await limit_wake.sync_antigravity_limit_wakes() == 0


def test_session_error_event_logs_provider_limit_for_antigravity_cooldown(isolated_env):
    _save_agy_session(
        isolated_env, sid="s-agy-ev", name="agy-ev",
        model="antigravity/gemini-4-neon-medium", status="running", is_orchestrator=True,
    )
    s = AgentSession(
        id="s-agy-ev",
        name="agy-ev",
        scope=str(isolated_env),
        cwd=str(isolated_env),
        model="antigravity/gemini-4-neon-medium",
        backend_type="antigravity",
        role="orchestrator",
    )
    logged = []
    s._log = lambda kind, content, **kw: logged.append((kind, content))

    until_ts = datetime.now(timezone.utc).timestamp() + 7535
    s._handle_event(
        AgentEvent(
            "error",
            provider_safety.antigravity_cooldown_message(until_ts),
            metadata={
                "antigravity_quota_cooldown": True,
                "cooldown_until": until_ts,
                "raw_error": "⚠ Individual quota reached. Resets in 2h4m5s.",
            },
        )
    )
    assert s._session_limit_hit is True
    pl_rows = [json.loads(content) for kind, content in logged if kind == "provider_limit"]
    assert len(pl_rows) == 1
    assert pl_rows[0]["status"] == "rejected"
    assert pl_rows[0]["provider"] == "antigravity"
    assert pl_rows[0]["resets_at"] == pytest.approx(until_ts)
    assert "Individual quota reached" in pl_rows[0]["raw_error"]


@pytest.mark.asyncio
async def test_backend_antigravity_banner_reply_trips_cooldown_and_emits_quota_event(
    isolated_env, monkeypatch,
):
    from contextlib import asynccontextmanager
    from app import native_requests

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(provider_safety, "verify_provider_egress", _noop)
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda _p="": isolated_env)
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)

    class _BannerOwner:
        def __init__(self, home):
            self.home = home
            self.epoch = 1
            self.capabilities = {"sessionCapabilities": {"resume": {}}}
            self.sessions = {"sid-banner"}
            self.listeners = {}
            self.permission_handlers = {}
            self.uncertain_sessions = set()
            self.recovery_cleanup_needed = False
            self.cost_totals = {"sid-banner": 0.0}
            self.usage_totals = {"sid-banner": {}}
            self.model_states = {
                "sid-banner": {
                    "current": "gemini-4-neon-medium",
                    "available": {"gemini-4-neon-medium"},
                    "config_id": None,
                    "thought_config_id": None,
                    "current_thought": None,
                    "thought_available": set(),
                    "legacy_available": set(),
                }
            }
            self.failure = None
            self._permanent_failure = False
            self._setup_lock = asyncio.Lock()
            self._session_locks = {}

        def published_models(self, _state=None):
            return {"gemini-4-neon-medium"}

        def session_lock(self, sid):
            return self._session_locks.setdefault(sid, asyncio.Lock())

        @asynccontextmanager
        async def turn_slot(self, _backend):
            yield lambda: None

        async def start(self):
            return None

        async def request(self, method, params, *, before_write=None, on_written=None, steered=False):
            if method == "session/prompt":
                if before_write:
                    await before_write()
                if on_written:
                    on_written()
                cb = self.listeners.get(params["sessionId"])
                if cb:
                    cb({
                        "sessionUpdate": "agent_message_chunk",
                        "content": {
                            "type": "text",
                            "text": "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h4m5s.",
                        },
                    })
                return {"stopReason": "end_turn"}
            return {}

    owner = _BannerOwner(isolated_env)
    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-medium",
        cwd=str(isolated_env),
        system_prompt="",
        mcp_servers={},
        context_limit=1000,
        resume_session_id="sid-banner",
        profile="",
        effort=None,
    )
    backend = backend_antigravity.AntigravityBackend(ctx)
    backend.home = isolated_env
    backend._owner = owner

    await backend.send(InjectedMessage("continue work", MessageProvenance("user", ("owner",)), "ev-b"))
    await backend.wait_for_submission()
    events = [e async for e in backend.events()]
    await backend._task

    err_events = [e for e in events if e.type == "error" and e.metadata.get("antigravity_quota_cooldown")]
    end_events = [e for e in events if e.type == "turn_end"]
    assert len(err_events) == 1
    assert err_events[0].metadata["reset_seconds"] == 2 * 3600 + 4 * 60 + 5
    assert len(end_events) == 1
    assert end_events[0].metadata["ok"] is False
    assert end_events[0].metadata["stop_reason"] == "antigravity_cooldown"
    assert provider_safety.get_antigravity_cooldown() is not None


@pytest.mark.asyncio
async def test_schedule_wake_after_reset_handles_antigravity_gemini_and_3p_buckets(
    isolated_env, monkeypatch,
):
    bg = bg_jobs.BgJobManager()
    monkeypatch.setattr(bg_jobs, "bg_manager", bg)
    _save_agy_session(
        isolated_env, sid="agy-gem", name="agy-gem",
        model="antigravity/gemini-4-neon-medium", status="idle", is_orchestrator=True,
    )
    _save_agy_session(
        isolated_env, sid="agy-3p", name="agy-3p",
        model="antigravity/claude-sonnet-5-5-medium", status="idle",
    )
    now_ts = datetime.now(timezone.utc).timestamp()
    _log_quota_interrupted_turn("agy-gem", reset_ts=now_ts + 900)
    _log_quota_interrupted_turn("agy-3p", reset_ts=now_ts + 1800)
    try:
        decision = await limit_wake.schedule_wake_after_reset()
        assert decision["unavailable"] == []
        by_provider = {item["provider"]: item for item in decision["scheduled"]}
        assert set(by_provider) == {"antigravity_gemini", "antigravity_3p"}
        assert by_provider["antigravity_gemini"]["agents"] == ["agy-gem"]
        assert by_provider["antigravity_3p"]["agents"] == ["agy-3p"]
        assert len(limit_wake._active_wake_jobs()) == 2
        assert {w["session_id"] for w in db.list_antigravity_quota_wakes()} == {"agy-gem", "agy-3p"}
    finally:
        for task in list(bg._tasks.values()):
            task.cancel()
