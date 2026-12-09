"""Tests for backend post-restart Antigravity hardening:
1. Deterministic stagger (`AUTO_RESUME_AGY_STAGGER_S`) for cold Antigravity restarts
   in `SessionManager.auto_resume_all()`.
2. Strictly 1-shot pre-submission retry in `AntigravityBackend` ONLY on
   `ACP setup request timed out` (zero retries on quota/429/RPC/post-submission).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import backend_antigravity as agy, db, manager as manager_module
from app.antigravity_acp import AcpQuotaCooldownError, AcpRPCRejected, AcpSessionError
from app.events import InjectedMessage, MessageProvenance


@pytest.mark.asyncio
async def test_auto_resume_all_staggers_antigravity_cold_starts_deterministically(tmp_path, monkeypatch):
    from app import bg_jobs

    db.init_db()
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", Mock())
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    monkeypatch.setattr(manager_module, "_make_mcp_config", lambda *a, **kw: {})
    monkeypatch.setattr(manager_module, "AUTO_RESUME_AGY_STAGGER_S", 2.5)

    for idx, (sid, name, backend_type, model) in enumerate([
        ("agy-1", "orch-agy-1", "antigravity", "hub-gemini-4-neon"),
        ("agy-2", "orch-agy-2", "antigravity", "hub-gemini-4-neon"),
        ("agy-3", "orch-agy-3", "antigravity", "antigravity/gemini-4-neon-medium"),
        ("codex-1", "worker-codex-1", "codex", "gpt-6-luna"),
    ]):
        db.save_session({
            "id": sid,
            "name": name,
            "scope": str(tmp_path),
            "cwd": str(tmp_path),
            "model": model,
            "backend_type": backend_type,
            "system_prompt": "",
            "status": "running",
            "session_id": f"native-{idx}",
            "cost_usd": 0.0,
            "role": "orchestrator" if backend_type == "antigravity" else "worker",
            "is_orchestrator": backend_type == "antigravity",
            "parent_id": None if backend_type == "antigravity" else "agy-1",
            "parent_name": None if backend_type == "antigravity" else "orch-agy-1",
            "worktree_path": "",
            "branch": "",
            "color": "",
            "created_at": f"2026-12-09T15:00:0{idx}+00:00",
            "finished_at": None,
        })

    mgr = manager_module.SessionManager()
    recorded_calls: list[tuple[str, float | None]] = []

    async def fake_inject(session, row, *, stagger_s=None):
        recorded_calls.append((session.name, stagger_s))

    monkeypatch.setattr(mgr, "_inject_restart_notice", fake_inject)
    spawned = []
    monkeypatch.setattr(manager_module, "spawn_supervised", lambda coro, label: spawned.append(coro))
    try:
        await mgr.auto_resume_all()
        for coro in spawned:
            await coro
    finally:
        for session in list(mgr.sessions.values()):
            await session.abort_unpublished()

    agy_staggers = [s for name, s in recorded_calls if name.startswith("orch-agy-")]
    codex_staggers = [s for name, s in recorded_calls if name.startswith("worker-codex-")]
    assert agy_staggers == [2.5, 5.0, 7.5], recorded_calls
    assert codex_staggers == [None], recorded_calls


class _FakeSetupOwner:
    def __init__(self, resume_effects: list):
        self.home = Path("/tmp/synthetic-setup-retry")
        self.epoch = 1
        self.capabilities = {"sessionCapabilities": {"resume": True}}
        self.sessions: set[str] = set()
        self.uncertain_sessions: set[str] = set()
        self.recovery_cleanup_needed = False
        self.mux_config_hashes: dict[str, str] = {}
        self.cost_totals: dict[str, float] = {}
        self.usage_totals: dict[str, dict] = {}
        self.orchestra_mcp_registrations: dict = {}
        self.listeners: dict = {}
        self.permission_handlers: dict = {}
        self._setup_lock = asyncio.Lock()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self.prompt_max_timeout = 30
        self.active_turn_count = 0
        self.failure = None
        self.start_calls = 0
        self.close_calls = 0
        self.resume_calls = 0
        self.prompt_calls = 0
        self._resume_effects = list(resume_effects)

    def session_lock(self, sid: str) -> asyncio.Lock:
        return self._session_locks.setdefault(sid, asyncio.Lock())

    def remember_model_state(self, _sid, _res):
        return None

    @asynccontextmanager
    async def turn_slot(self, _backend):
        self.active_turn_count += 1
        try:
            yield lambda: None
        finally:
            self.active_turn_count -= 1

    async def start(self):
        self.start_calls += 1

    async def close(self, _reason):
        self.close_calls += 1

    async def request(self, method, params, *, before_write=None, on_written=None, steered=False):
        if method == "session/resume":
            self.resume_calls += 1
            effect = self._resume_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect
        if method == "session/prompt":
            self.prompt_calls += 1
            if before_write is not None:
                await before_write()
            if on_written is not None:
                on_written()
            return {"stopReason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 5}}
        return {}


async def _noop_async(*_a, **_kw):
    return None


def _make_setup_backend(monkeypatch, owner: _FakeSetupOwner):
    from app import native_requests, provider_safety

    monkeypatch.setattr(provider_safety, "verify_provider_egress", _noop_async)
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(agy, "canonical_profile", lambda _p="": owner.home)
    monkeypatch.setattr(agy, "_SETUP_TIMEOUT_RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: owner.epoch)
    monkeypatch.setattr(native_requests, "bind_session", lambda *a, **kw: None)

    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-high",
        cwd="/tmp",
        system_prompt="",
        mcp_servers={},
        context_limit=1000,
        resume_session_id="sid-cold-1",
        profile="",
        effort=None,
    )
    backend = agy.AntigravityBackend(ctx)
    backend.home = owner.home
    backend._owner = owner
    monkeypatch.setattr(backend, "_select_model", _noop_async)
    return backend


@pytest.mark.asyncio
async def test_antigravity_setup_timeout_retries_once_pre_submission_and_succeeds(monkeypatch):
    owner = _FakeSetupOwner([
        AcpSessionError("ACP setup request timed out"),
        {"sessionId": "sid-cold-1"},
    ])
    backend = _make_setup_backend(monkeypatch, owner)
    user_prov = MessageProvenance(origin="user", senders=("user",), subtype="dashboard")
    before_calls = 0

    async def before_submit():
        nonlocal before_calls
        before_calls += 1

    await backend.send(InjectedMessage("continue", user_prov, "ev-1"), before_submit=before_submit)
    events = [e async for e in backend.events()]
    await backend._task

    assert owner.resume_calls == 2
    assert owner.close_calls == 1  # idle wedged transport reset once before retry
    assert owner.prompt_calls == 1
    assert before_calls == 1
    ends = [e for e in events if e.type == "turn_end"]
    assert len(ends) == 1 and ends[0].metadata["ok"] is True


@pytest.mark.asyncio
async def test_antigravity_setup_timeout_never_retries_more_than_once(monkeypatch):
    owner = _FakeSetupOwner([
        AcpSessionError("ACP setup request timed out"),
        AcpSessionError("ACP setup request timed out"),
        {"sessionId": "sid-cold-1"},  # must NEVER be reached
    ])
    backend = _make_setup_backend(monkeypatch, owner)
    user_prov = MessageProvenance(origin="user", senders=("user",), subtype="dashboard")
    before_calls = 0

    async def before_submit():
        nonlocal before_calls
        before_calls += 1

    await backend.send(InjectedMessage("continue", user_prov, "ev-2"), before_submit=before_submit)
    events = [e async for e in backend.events()]
    await backend._task

    assert owner.resume_calls == 2  # initial + strictly 1 retry
    assert owner.prompt_calls == 0
    assert before_calls == 0
    ends = [e for e in events if e.type == "turn_end"]
    assert len(ends) == 1 and ends[0].metadata["ok"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        AcpQuotaCooldownError(-32000, message="429 RESOURCE_EXHAUSTED: quota exceeded"),
        AcpRPCRejected(-32001),
        AcpSessionError("ACP request timed out before prompt submission"),
    ],
)
async def test_antigravity_never_retries_quota_429_or_rpc_rejected(monkeypatch, exc):
    owner = _FakeSetupOwner([exc, {"sessionId": "sid-cold-1"}])
    backend = _make_setup_backend(monkeypatch, owner)
    user_prov = MessageProvenance(origin="user", senders=("user",), subtype="dashboard")

    await backend.send(InjectedMessage("continue", user_prov, "ev-3"))
    events = [e async for e in backend.events()]
    await backend._task

    assert owner.resume_calls == 1  # ZERO retries!
    assert owner.close_calls == 0
    assert owner.prompt_calls == 0
    ends = [e for e in events if e.type == "turn_end"]
    assert len(ends) == 1 and ends[0].metadata["ok"] is False


def test_get_last_assistant_log_map_tracks_only_text_replies(tmp_path):
    from datetime import datetime, timezone

    db.init_db()
    now = datetime.now(timezone.utc)
    db.save_session({
        "id": "orch-text-1",
        "name": "orch-text-1",
        "scope": str(tmp_path),
        "cwd": str(tmp_path),
        "model": "hub-gemini-4-neon",
        "backend_type": "antigravity",
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0.0,
        "role": "orchestrator",
        "is_orchestrator": True,
        "parent_id": None,
        "parent_name": None,
        "worktree_path": "",
        "branch": "",
        "color": "",
        "created_at": now.isoformat(),
        "finished_at": None,
    })
    assert db.get_last_assistant_log_map(["orch-text-1"]) == {}
    db.add_log("orch-text-1", now, "status", "turn ended (interrupt, 0 turns)")
    assert db.get_last_assistant_log_map(["orch-text-1"]) == {}
    db.add_log("orch-text-1", now, "text", "First reply")
    first = db.get_last_assistant_log_map(["orch-text-1"])["orch-text-1"]
    db.add_log("orch-text-1", now, "status", "turn ended (end_turn, 1 turns)")
    assert db.get_last_assistant_log_map(["orch-text-1"])["orch-text-1"] == first
    db.add_log("orch-text-1", now, "text", "Second reply")
    second = db.get_last_assistant_log_map(["orch-text-1"])["orch-text-1"]
    assert second > first
