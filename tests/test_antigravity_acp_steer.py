"""Offline contract tests for Wave 7: Antigravity mid-turn steer, mailbox quarantine, provenance, and ACP MCP normalization."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest

from app import acp_tools, backend_antigravity as agy, db, mailbox, runtime_registry
from app.events import InjectedMessage, MessageProvenance
from app.antigravity_acp import AcpProfile, AcpSessionError, ensure_interactive_input
from app.session_state import DeliveryDeferred
from app.session_turns import TurnManager

USER = MessageProvenance("user", ("owner",))
RETRY = MessageProvenance("platform", ("Orchestra",), subtype="rate_limit_retry")


class _FakeSteerOwner:
    def __init__(self):
        self.home = Path("/tmp/synthetic-home")
        self.epoch = 1
        self.capabilities = {"sessionCapabilities": {"resume": {}}}
        self.sessions = {"sid-1"}
        self.listeners = {}
        self.permission_handlers = {}
        self.uncertain_sessions = set()
        self.recovery_cleanup_needed = False
        self.cost_totals = {"sid-1": 0.0}
        self.usage_totals = {"sid-1": {}}
        self.model_states = {
            "sid-1": {
                "current": "gemini-4-neon-high",
                "available": {"gemini-4-neon-high"},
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
        self._write_lock = asyncio.Lock()
        self._session_locks = {}
        self.process = SimpleNamespace(returncode=None)
        self.prompts = []
        self.cancels = 0
        self.step_futures = {}
        self.step_started = {}
        self.usage_step = 0

    def published_models(self, _state=None):
        return {"gemini-4-neon-high"}

    def session_lock(self, sid):
        return self._session_locks.setdefault(sid, asyncio.Lock())

    @asynccontextmanager
    async def turn_slot(self, _backend):
        yield

    async def start(self):
        return None

    async def close(self, reason):
        self.failure = reason

    async def notify(self, method, params):
        if method == "session/cancel":
            self.cancels += 1
            idx = len(self.prompts) - 1
            fut = self.step_futures.get(idx)
            if fut and not fut.done():
                fut.set_result({"stopReason": "cancelled", "usage": {"input_tokens": 100, "output_tokens": 20}})

    async def cancel_prompt_at_tool_boundary(self, sid, ready):
        if not ready():
            return False
        await self.notify("session/cancel", {"sessionId": sid})
        return True

    async def request(self, method, params, *, before_write=None, on_written=None, steered=False):
        if method == "session/prompt":
            idx = len(self.prompts)
            self.prompts.append(params)
            if before_write is not None:
                await before_write()
            if on_written is not None:
                on_written()
            fut = asyncio.get_running_loop().create_future()
            self.step_futures[idx] = fut
            ev = self.step_started.setdefault(idx, asyncio.Event())
            ev.set()
            return await fut
        return {}


def _make_backend(owner):
    ctx = SimpleNamespace(
        model="antigravity/gemini-4-neon-high",
        cwd="/tmp",
        system_prompt="role",
        mcp_servers={},
        context_limit=1000,
        resume_session_id="sid-1",
        profile="",
        effort=None,
    )
    b = agy.AntigravityBackend(ctx)
    b.home = owner.home
    b._owner = owner
    return b


def test_antigravity_capabilities_keep_generic_automation_disabled():
    rt = runtime_registry.get_runtime("antigravity")
    assert rt.capabilities.mid_turn_inject is True
    assert agy.AntigravityBackend.foreground_capabilities["mid_turn_injection"] is True
    assert agy.AntigravityBackend.foreground_capabilities["automated_prompts"] is False
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input("antigravity/gemini-4-neon-high", RETRY)
    ensure_interactive_input("gpt-6.2-sol", RETRY)


@pytest.mark.asyncio
async def test_mid_turn_steer_waits_open_tool_cancels_and_runs_same_session(monkeypatch):
    from app import provider_safety
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock := (lambda *_: _noop_async()))
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(agy, "canonical_profile", lambda _p="": Path("/tmp/synthetic-home"))
    from app import native_requests
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)
    owner = _FakeSteerOwner()
    # Start with known counters so the cancelled step counts toward the turn.
    # Missing counters would establish the baseline at its first snapshot (100/20).
    owner.usage_totals["sid-1"] = {"input_tokens": 0, "output_tokens": 0}
    backend = _make_backend(owner)

    await backend.send(InjectedMessage("first step", USER, "ev1"))
    await backend.wait_for_submission()
    await owner.step_started.setdefault(0, asyncio.Event()).wait()

    # Open tool call active -> steer waits briefly, completes when tool closes, then cancels & re-prompts.
    backend._update({
        "sessionUpdate": "tool_call",
        "toolCallId": "t1",
        "name": "read_file",
        "status": "in_progress",
        "rawInput": {"Path": "a.py"},
    })

    before_called = False

    async def steer_before():
        nonlocal before_called
        before_called = True

    await backend.send(InjectedMessage("steer redirection", USER, "ev2"), before_submit=steer_before)
    waiter = asyncio.create_task(backend.wait_for_submission())
    await asyncio.sleep(0.03)
    assert owner.cancels == 0, "must grant open tool grace before session/cancel"

    # Complete open tool -> wakes immediately and triggers cancel -> prompt #2.
    backend._update({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "t1",
        "status": "completed",
        "rawOutput": "ok",
    })
    await asyncio.wait_for(owner.step_started.setdefault(1, asyncio.Event()).wait(), timeout=2.0)
    await asyncio.wait_for(waiter, timeout=2.0)
    assert before_called is True
    assert owner.cancels == 1
    assert len(owner.prompts) == 2
    assert owner.prompts[1]["sessionId"] == "sid-1"
    assert owner.prompts[1]["prompt"][-1]["text"] == "steer redirection"

    # Finish step 2 -> exactly ONE turn_end with summed token deltas!
    owner.step_futures[1].set_result({"stopReason": "end_turn", "usage": {"input_tokens": 250, "output_tokens": 70}})
    events = [e async for e in backend.events()]
    await backend._task
    ends = [e for e in events if e.type == "turn_end"]
    assert len(ends) == 1
    assert ends[0].metadata["ok"] is True
    assert ends[0].metadata["input_tokens"] == 250
    assert ends[0].metadata["output_tokens"] == 70


@pytest.mark.asyncio
async def test_mid_turn_steer_end_turn_race_executes_steer_before_exit(monkeypatch):
    from app import provider_safety
    monkeypatch.setattr(provider_safety, "verify_provider_egress", lambda *_: _noop_async())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(agy, "canonical_profile", lambda _p="": Path("/tmp/synthetic-home"))
    from app import native_requests
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)
    owner = _FakeSteerOwner()
    backend = _make_backend(owner)

    await backend.send(InjectedMessage("initial", USER, "ev1"))
    await backend.wait_for_submission()
    await owner.step_started.setdefault(0, asyncio.Event()).wait()

    # Queue steer right as step 0 resolves end_turn synchronously (race).
    await backend.send(InjectedMessage("late steer", USER, "ev2"))
    owner.step_futures[0].set_result({"stopReason": "end_turn", "usage": {"input_tokens": 50, "output_tokens": 10}})
    await asyncio.wait_for(backend.wait_for_submission(), timeout=2.0)
    await asyncio.wait_for(owner.step_started.setdefault(1, asyncio.Event()).wait(), timeout=2.0)
    assert owner.cancels == 0
    assert len(owner.prompts) == 2
    assert owner.prompts[1]["prompt"][-1]["text"] == "late steer"

    owner.step_futures[1].set_result({"stopReason": "end_turn", "usage": {"input_tokens": 90, "output_tokens": 25}})
    events = [e async for e in backend.events()]
    await backend._task
    assert sum(e.type == "turn_end" for e in events) == 1


@pytest.mark.asyncio
async def test_mid_turn_steer_rejects_automatic_retry(monkeypatch):
    from app import provider_safety
    monkeypatch.setattr(provider_safety, "verify_provider_egress", lambda *_: _noop_async())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(agy, "canonical_profile", lambda _p="": Path("/tmp/synthetic-home"))
    from app import native_requests
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)
    owner = _FakeSteerOwner()
    backend = _make_backend(owner)

    await backend.send(InjectedMessage("initial", USER, "ev1"))
    await backend.wait_for_submission()
    await owner.step_started.setdefault(0, asyncio.Event()).wait()

    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        await backend.send(InjectedMessage("retry poke", RETRY, "ev-retry"))

    owner.step_futures[0].set_result({"stopReason": "end_turn"})
    [e async for e in backend.events()]
    await backend._task


@pytest.mark.asyncio
async def test_mailbox_quarantine_breaks_infinite_antigravity_retry_loop(tmp_path, monkeypatch):
    db.init_db()
    bad_id = mailbox.enqueue(
        recipient="agy-orch",
        scope=str(tmp_path),
        sender="dashboard",
        body="untrusted dashboard prompt",
        provenance=MessageProvenance("unknown", ("dashboard",), subtype="dashboard"),
    )
    good_id = mailbox.enqueue(
        recipient="agy-orch",
        scope=str(tmp_path),
        sender="owner",
        body="real user reply",
        provenance=MessageProvenance("user", ("owner",), subtype="dashboard_user"),
    )
    assert len(mailbox.pending("agy-orch", str(tmp_path))) == 2

    delivered = []
    fake_session = SimpleNamespace(
        name="agy-orch",
        scope=str(tmp_path),
        model="antigravity/gemini-4-neon-high",
        is_orchestrator=True,
        _delivering_mailbox=False,
        _delivery_depth=lambda: 0,
        _log=lambda *_a, **_kw: None,
    )

    async def fake_send(text, *, owner_initiated=True, provenance=None, **_kw):
        delivered.append((text, provenance.origin if provenance else None))

    fake_session.send = fake_send
    fake_session.notify_mailbox_delivered = lambda *_a, **_kw: None
    fake_session._is_busy_flag = False
    tm = TurnManager(fake_session)
    queued = mailbox.claim("agy-orch", str(tmp_path))
    await tm._deliver_mailbox(queued)

    # The disallowed dashboard row must be quarantined (never re-pending forever),
    # while the interactive user row was delivered cleanly.
    assert mailbox.pending("agy-orch", str(tmp_path)) == []
    with db._conn() as c:
        bad_row = c.execute("SELECT delivered_at, claimed_at FROM mailbox WHERE id = ?", (bad_id,)).fetchone()
        good_row = c.execute("SELECT delivered_at, claimed_at FROM mailbox WHERE id = ?", (good_id,)).fetchone()
    assert bad_row[0] is not None and bad_row[1] is None
    assert good_row[0] is not None
    assert any("real user reply" in text for text, _ in delivered)


def test_acp_tools_orchestra_wire_normalization():
    assert acp_tools.canonical_name({"name": "mcp_orchestra_0eaef74b_list_agents"}) == "mcp__orchestra__list_agents"
    assert acp_tools.canonical_name({"name": "mcp_orchestra_bg_list"}) == "mcp__orchestra__bg_list"
    assert acp_tools.canonical_name({"name": "mcp_orchestra_run_command"}) == "mcp_orchestra_run_command"
    assert acp_tools.canonical_name({"name": "mcp_unknown_custom"}) == "mcp_unknown_custom"


def test_antigravity_admits_bug_report_undelivered_and_cross_project_peer():
    from app.db import init_db, save_session
    from app.events import MessageProvenance

    init_db()

    def _orch_row(sid, name, scope):
        return {
            "id": sid, "name": name, "scope": scope, "cwd": scope,
            "model": "antigravity/gemini-4-neon-medium", "system_prompt": "",
            "status": "idle", "session_id": "", "cost_usd": 0.0,
            "worktree_path": None, "branch": None, "is_orchestrator": 1,
            "role": "orchestrator", "color": "#fff",
            "created_at": "2026-12-01T00:00:00+00:00", "finished_at": None,
        }

    orch_a = _orch_row("orch-a", "Orchestra-orchestrator", "/proj/orchestra")
    orch_b = _orch_row("orch-b", "seedon-orchestrator", "/proj/seedon")
    save_session(orch_a)
    save_session(orch_b)

    ensure_interactive_input(
        orch_a["model"],
        MessageProvenance("platform", ("Orchestra",), "bug_report", "rec-1"),
        target_session=orch_a,
    )
    ensure_interactive_input(
        orch_a["model"],
        MessageProvenance("platform", ("Orchestra",), "undelivered", "dedupe-1"),
        target_session=orch_a,
    )
    ensure_interactive_input(
        orch_a["model"],
        MessageProvenance("agent", ("seedon-orchestrator",), "http_send"),
        target_session=orch_a,
    )
    for scheduled in ("timer", "cron", "cron_command", "cron_command_timeout"):
        provenance = MessageProvenance("platform", ("Orchestra",), scheduled)
        ensure_interactive_input(orch_a["model"], provenance, target_session=orch_a)
        with pytest.raises(ValueError, match="antigravity_interactive_only"):
            ensure_interactive_input(
                orch_a["model"], provenance, target_session=orch_a, allow_child_agent=False,
            )
    for bad in ("dreaming", "limit_wake", "rate_limit_retry", "server_error_retry", "scheduler"):
        with pytest.raises(ValueError, match="antigravity_interactive_only"):
            ensure_interactive_input(
                orch_a["model"],
                MessageProvenance("platform", ("Orchestra",), bad),
                target_session=orch_a,
            )


def test_antigravity_mcp_server_name_is_stable_across_token_rotation():
    import hashlib
    from app.backend_antigravity import AntigravityBackend

    b1 = object.__new__(AntigravityBackend)
    b1.app_session_id = "sess-1"
    b2 = object.__new__(AntigravityBackend)
    b2.app_session_id = "sess-2"

    assert b1._orchestra_mcp_name("tok-before-restart") == b1._orchestra_mcp_name("tok-after-restart")
    assert b1._orchestra_mcp_name("tok-before-restart") == f"orchestra_{hashlib.sha256(b'sess-1').hexdigest()[:12]}"
    assert b1._orchestra_mcp_name("tok-1") != b2._orchestra_mcp_name("tok-1")


async def _noop_async():
    return None

@pytest.mark.asyncio
async def test_default_profile_admits_parallel_turns_without_a_capacity_limit(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", raising=False)
    profile = AcpProfile(tmp_path)
    assert profile.turn_semaphore is None

    async with AsyncExitStack() as stack:
        for index in range(8):
            backend = SimpleNamespace(app_session_id=f"app-{index}", session_id=f"acp-{index}")
            authorize = await stack.enter_async_context(profile.turn_slot(backend))
            profile.orchestra_mcp_registrations[backend.session_id] = (backend.app_session_id, "synthetic")
            authorize()

        assert profile.active_turn_count == 8
        assert len(profile.active_orchestra_mcp_sessions) == 8
        with pytest.raises(AcpSessionError, match="already has an active turn"):
            async with profile.turn_slot(backend):
                pytest.fail("one application session cannot own two simultaneous turns")

    assert profile.active_turn_count == 0
    assert not profile.active_orchestra_mcp_sessions

@pytest.mark.asyncio
async def test_real_timer_scheduler_wakes_acp_only_for_a_durable_one_shot():
    from app import timers
    from app.session_state import AgentStatus

    db.init_db()
    session = SimpleNamespace(
        id="timer-worker", name="worker", scope="/scope",
        model="antigravity/gemini-4-neon-medium", status=AgentStatus.IDLE,
        _turns=SimpleNamespace(_deliver_mailbox=AsyncMock()),
    )
    manager = SimpleNamespace(
        get_by_name=lambda *_: session, ensure_loaded_by_id=AsyncMock(return_value=session),
    )
    # Preserve the ACP recovery contract for schedules created before V-1511.
    with db._conn() as c:
        c.execute("""INSERT INTO timers (id,recipient,scope,body,kind,interval_seconds,
                     next_due_at,created_at,updated_at)
                     VALUES ('legacy',?,?,'routine','schedule',60,1,0,0)""", (session.name, session.scope))
    recurring = timers.list_timers()[0]
    assert await timers.tick_timers(manager, now=2) == 1
    manager.ensure_loaded_by_id.assert_not_awaited()
    timer = timers.set_timer(session.name, session.scope, "one shot", due_at=3, idempotency_key="one-shot")
    assert await timers.tick_timers(manager, now=4) == 1
    manager.ensure_loaded_by_id.assert_awaited_once_with(session.id)
    queued = session._turns._deliver_mailbox.await_args.args[0]
    accepted, refused = [
        next(item["provenance"] for item in queued if item["provenance"].ref == entry["id"])
        for entry in (timer, recurring)
    ]
    ensure_interactive_input(session.model, accepted, target_session=session)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(session.model, refused, target_session=session)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(session.model, accepted, target_session={"name": "other", "scope": session.scope})


@pytest.mark.parametrize(("subtype", "job_type"), [
    ("cron", "cron"), ("cron_command", "cron_command"), ("cron_command_timeout", "cron_command"),
])
def test_scheduled_job_provenance_requires_active_job_bound_to_owner(monkeypatch, subtype, job_type):
    target = {"id": "worker", "scope": "/scope"}
    job = {
        "type": job_type, "status": "active", "target_session_id": target["id"],
        "target_scope": target["scope"], "config": json.dumps({"_creator_session_id": target["id"]}),
    }
    monkeypatch.setattr(db, "bg_get_job", lambda ref: job if ref == "bg-test" else None)
    model = "antigravity/gemini-4-neon-medium"
    provenance = MessageProvenance("background_task", ("bg-test",), subtype, "bg-test")
    ensure_interactive_input(model, provenance, target_session=target)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(model, provenance, target_session={**target, "scope": "/other"})
    job["status"] = "cancelled"
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(model, provenance, target_session=target)

@pytest.mark.asyncio
async def test_job_creation_keeps_acp_timer_and_cron_bound_to_trusted_creator(monkeypatch):
    from app.bg_jobs import BgJobManager
    from tests.test_message_delivery_receipts_380 import _session_record

    db.init_db()
    session = _session_record(session_id="timer-owner", name="worker", scope="/scope")
    session["model"] = "antigravity/gemini-4-neon-medium"
    db.save_session(session)
    manager = BgJobManager()
    monkeypatch.setattr(manager, "_start_task", lambda *args: None)

    async def create(kind, config, creator):
        return await manager.create(
            kind, config, "wake", session["id"], session["name"], session["scope"],
            session["name"], creator_session_id=creator,
        )

    timer = await create("timer", {"delay_seconds": 60}, session["id"])
    assert "id" in timer
    assert db.bg_claim_trigger(timer["id"])
    provenance = MessageProvenance("background_task", (timer["id"],), "completed", timer["id"])
    ensure_interactive_input(session["model"], provenance, target_session=session)
    run_job = await create("run", {"command": "true"}, session["id"])
    assert "id" in run_job
    db.bg_expire_job(run_job["id"])
    timeout_prov = MessageProvenance("background_task", (run_job["id"],), "timed_out", run_job["id"])
    ensure_interactive_input(session["model"], timeout_prov, target_session=session)

    cron = await create("cron", {"cron_expr": "0 9 * * 1"}, session["id"])
    assert "id" in cron
    assert "error" in await create("cron", {"cron_expr": "0 9 * * 1"}, "foreign")
    assert "error" in await create(
        "timer", {"delay_seconds": 60, "action": "wake_subscription_limited"}, session["id"],
    )


def test_steer_cancel_settle_timeout_defaults_to_20s_and_is_env_configurable(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", raising=False)
    assert agy._steer_cancel_settle_s() == 20.0
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", "0.5")
    assert agy._steer_cancel_settle_s() == 0.5
    for invalid in ("junk", "inf", "nan", "0", "-1"):
        monkeypatch.setenv("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", invalid)
        assert agy._steer_cancel_settle_s() == 20.0


from tests.test_antigravity_acp import stand  # noqa: E402,F401


@pytest.mark.asyncio
async def test_quarantined_session_recovers_on_verified_child_report(stand, monkeypatch):
    """V-1324: verified child/peer input recovers a quarantined session cleanly."""
    from app import antigravity_acp
    from tests.test_antigravity_acp import end, owner_message, wait_prompt

    backend = stand.backend()
    await backend.connect()
    owner = backend._owner
    owner.prompt_idle_timeout, owner.prompt_cancel_timeout = .3, .04
    await backend.send(owner_message("IGNORE_CANCEL"))
    await wait_prompt(stand)
    assert not end([e async for e in backend.events()]).metadata["ok"]
    assert backend.session_id in owner.uncertain_sessions
    owner.prompt_idle_timeout = 4

    # Input that already passed ensure_interactive_input (child worker DONE report).
    monkeypatch.setattr(antigravity_acp, "ensure_interactive_input", lambda *a, **k: None)
    child = InjectedMessage("DONE", MessageProvenance("agent", ("followups-3-luna",)), "child-evt")
    await backend.send(child)
    await wait_prompt(stand, 2)
    assert backend._task is not None and not backend._task.done()  # prompt started, no recovery error
    await backend.interrupt()


@pytest.fixture
def tool_steer_backend(monkeypatch):
    from app import native_requests, provider_safety

    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)
    owner = _FakeSteerOwner()
    return owner, _make_backend(owner)


def update_tool(backend, tool_id, status, *, start=False):
    backend._update({
        "sessionUpdate": "tool_call" if start else "tool_call_update",
        "toolCallId": tool_id, "name": "run_command", "status": status,
    })


async def start_tool_turn(owner, backend):
    await backend.send(InjectedMessage("initial", USER, "first"))
    await backend.wait_for_submission()
    await owner.step_started.setdefault(0, asyncio.Event()).wait()
    update_tool(backend, "t1", "in_progress", start=True)


@pytest.mark.asyncio
async def test_background_commands_keep_steers_queued_until_both_finish(tool_steer_backend, tmp_path):
    from app.session import AgentSession, AgentStatus

    db.init_db()
    owner, backend = tool_steer_backend
    session = AgentSession(id="queue", name="queue", scope=str(tmp_path), cwd=str(tmp_path),
                           backend_type="antigravity", model="antigravity/gemini-4-neon-high")
    session.status = AgentStatus.RUNNING
    session._ensure_backend = AsyncMock(return_value=backend)
    session._log = MagicMock()
    async with asyncio.timeout(4):
        await start_tool_turn(owner, backend)
        for tid in ("t1", "t2"):
            backend._update({
                "sessionUpdate": "tool_call_update" if tid == "t1" else "tool_call",
                "toolCallId": tid, "name": "run_command", "status": "in_progress",
                "rawInput": {"CommandLine": "export VAR=private\nexec /tmp/bin/python3.12 job.py --key private",
                             "WaitMsBeforeAsync": 1, "toolSummary": "private"},
                "title": "private",
            })
        backend._update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "progress"}})
        await session.send("first", provenance=USER)
        session._log.assert_any_call("status", "message accepted and queued — waiting for run_command (python3.12) ×2")
        update_tool(backend, "t2", "completed")
        await session.send("second", provenance=USER)
        session._log.assert_any_call("status", "message accepted and queued — waiting for run_command (python3.12)")
        assert len(mailbox.pending(session.name, session.scope)) == 2
        assert owner.cancels == 0 and len(owner.prompts) == 1
        update_tool(backend, "t1", "failed")
        assert backend.active_tool_turn_id and not backend.active_tool_summary
        await session.send("third", provenance=USER)
        session._log.assert_any_call("status", "message accepted and queued")
        await backend.wait_for_submission()
        assert owner.cancels == 1 and len(owner.prompts) == 2
        assert owner.prompts[1]["prompt"][-1]["text"] == "first\n\nsecond\n\nthird"
        assert not mailbox.pending(session.name, session.scope)
        owner.step_futures[1].set_result({"stopReason": "end_turn"})
        await backend._task


def test_queued_tool_labels_omit_untrusted_values():
    assert agy._queued_tool_label({"name": "read_file", "title": "private"}) == "read_file"
    assert agy._queued_tool_label({"name": "bad\nname", "title": "private"}) == "tool"
    for command in ("curl -H private", "private", "private " * 800, None):
        label = agy._queued_tool_label({"name": "run_command", "rawInput": {"CommandLine": command}})
        assert label == ("run_command (curl)" if command == "curl -H private" else "run_command")


@pytest.mark.asyncio
async def test_long_tool_and_late_parallel_frames_delay_steer(tool_steer_backend, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_TOOL_BATCH_SETTLE_MS", "150")
    owner, backend = tool_steer_backend
    async with asyncio.timeout(7):
        await start_tool_turn(owner, backend)
        await backend.send(InjectedMessage("next", USER, "steer"))
        await asyncio.sleep(3.1)
        assert owner.cancels == 0
        update_tool(backend, "t1", "completed")
        backend._update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "next"}})
        await asyncio.sleep(.075)
        update_tool(backend, "t2", "pending", start=True)
        update_tool(backend, "t2", "completed")
        # t2 opens and closes before the original settle window expires.
        await asyncio.sleep(.10)
        assert owner.cancels == 0
        update_tool(backend, "t3", "in_progress", start=True)
        await asyncio.sleep(.16)
        assert owner.cancels == 0
        update_tool(backend, "t3", "cancelled")
        await backend.wait_for_submission()
        assert owner.cancels == 1
        assert backend._tools.states == {}
        owner.step_futures[1].set_result({"stopReason": "end_turn"})
        await backend._task


@pytest.mark.asyncio
async def test_drain_cap_waits_for_natural_terminal_without_cancel(tool_steer_backend, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_ACP_STEER_TOOL_DRAIN_TIMEOUT_S", ".03")
    owner, backend = tool_steer_backend
    async with asyncio.timeout(2):
        await start_tool_turn(owner, backend)
        await backend.send(InjectedMessage("next", USER, "steer"))
        await asyncio.sleep(.08)
        assert owner.cancels == 0
        # Terminal can arrive without a last tool update. The next step is clean.
        owner.step_futures[0].set_result({"stopReason": "end_turn"})
        await backend.wait_for_submission()
        assert backend._tools.states == {} and owner.cancels == 0
        owner.step_futures[1].set_result({"stopReason": "end_turn"})
        await backend._task


@pytest.mark.asyncio
async def test_explicit_interrupt_immediately_cancels_open_tool(tool_steer_backend):
    owner, backend = tool_steer_backend
    await start_tool_turn(owner, backend)
    await backend.send(InjectedMessage("next", USER, "steer"))
    assert await asyncio.wait_for(backend.interrupt(), .5)
    assert owner.cancels == 1 and len(owner.prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_before_submit", [False, True])
async def test_open_tool_user_ack_and_mailbox_recovery(tool_steer_backend, tmp_path, fail_before_submit):
    from app.session import AgentSession, AgentStatus

    db.init_db()
    owner, backend = tool_steer_backend
    session = AgentSession(id="test-acp", name="test-acp", scope=str(tmp_path), cwd=str(tmp_path),
                           backend_type="antigravity", model="antigravity/gemini-4-neon-high")
    session.status = AgentStatus.RUNNING
    session._ensure_backend = AsyncMock(return_value=backend)
    session._log = MagicMock()
    async with asyncio.timeout(3):
        await start_tool_turn(owner, backend)
        await asyncio.wait_for(session.send("owner follow-up", provenance=USER), .5)
        queued, = mailbox.pending(session.name, session.scope)
        assert queued["body"] == "owner follow-up"
        assert queued["provenance"].subtype == "acp_steer_backup_pending"
        assert queued["provenance"].ref == backend.active_tool_turn_id
        assert any("message accepted" in args[1] for args, _ in session._log.call_args_list)
        assert not mailbox.cancel(queued["id"], session.name, session.scope)
        assert owner.cancels == 0 and len(owner.prompts) == 1

        if not fail_before_submit:
            update_tool(backend, "t1", "completed")
            backend._update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}})
            owner.step_futures[0].set_result({"stopReason": "end_turn"})
            await backend.wait_for_submission()
            assert mailbox.pending(session.name, session.scope) == []
            assert owner.cancels == 0 and len(owner.prompts) == 2
            owner.step_futures[1].set_result({"stopReason": "end_turn"})
            await backend._task
        else:
            owner.step_futures[0].set_exception(AcpSessionError("synthetic failure before steer write"))
            await backend._task
            assert (session.name, session.scope) in mailbox.stale_turn_end_hold_recipients(0)
            session.send = AsyncMock(return_value=("turn", "recovery", False))
            await session._turns._deliver_mailbox(mailbox.claim(session.name, session.scope))
            args, kwargs = session.send.call_args
            assert "owner follow-up" in args[0] and kwargs["require_submit"] and kwargs["chat_text"] == ""
            assert mailbox.pending(session.name, session.scope) == []


@pytest.mark.asyncio
async def test_receipt_waits_for_actual_steer_submission(tool_steer_backend, tmp_path):
    from app.session import AgentSession, AgentStatus

    db.init_db()
    owner, backend = tool_steer_backend
    session = AgentSession(id="receipt-target", name="receipt-target", scope=str(tmp_path), cwd=str(tmp_path),
                           backend_type="antigravity", model="antigravity/gemini-4-neon-high")
    session.status = AgentStatus.RUNNING
    session._ensure_backend = AsyncMock(return_value=backend)
    session._log = MagicMock()
    order = []
    delivery = SimpleNamespace(allow_running=True, dispatched=False,
                               mark_running_steer=MagicMock(), mark_unknown=AsyncMock())

    async def before_submit():
        order.append("dispatching")
        delivery.dispatched = True

    async def mark_submitted(**_):
        order.append("submitted")

    delivery.before_submit = before_submit
    delivery.mark_submitted = mark_submitted
    async with asyncio.timeout(3):
        await start_tool_turn(owner, backend)
        sending = asyncio.create_task(session.send("delivery message", provenance=USER, delivery=delivery))
        await backend._steer_event.wait()
        assert order == [] and not sending.done()
        assert mailbox.pending(session.name, session.scope) == []
        update_tool(backend, "t1", "completed")
        owner.step_futures[0].set_result({"stopReason": "end_turn"})
        await sending
        assert order == ["dispatching", "submitted"] and owner.cancels == 0
        delivery.mark_running_steer.assert_called_once()
        delivery.mark_unknown.assert_not_awaited()
        owner.step_futures[1].set_result({"stopReason": "end_turn"})
        await backend._task


@pytest.mark.parametrize("is_orchestrator", [False, True])
def test_antigravity_defers_background_and_platform_input(is_orchestrator):
    turns = TurnManager(SimpleNamespace(backend_type="antigravity", is_orchestrator=is_orchestrator))
    for provenance in (
        MessageProvenance("background_task", ("job",), "completed"),
        MessageProvenance("platform", ("Orchestra",), "bug_report"),
        MessageProvenance("platform", ("Orchestra",), "message_delivery_failed"),
        MessageProvenance("platform", ("Orchestra",), "timer"),
    ):
        assert turns.turn_end_hold(provenance) == ("hold", "")
    assert turns.turn_end_hold(USER) == (None, "")
    assert turns.turn_end_hold(MessageProvenance("agent", ("parent",)), message_kind="blocked") == (None, "")


def test_duplicate_mcp_names_normalize_to_current_tools():
    server = "orchestra_123456789abc_1234abcd"
    for name in ("send_message", "capsule_run", "skill_get", "orchestra_tool_call", "read_log_result_page"):
        expected = f"mcp__orchestra__{name}"
        assert acp_tools.canonical_orchestra_tool_name(f"mcp_{server}_{name}") == expected
        assert acp_tools.canonical_name({"rawInput": {"ServerName": server, "ToolName": name}}) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_before_submit", [False, True])
async def test_user_steer_flushes_held_agent_deliveries_and_mailbox_with_zero_duplicates(
    tool_steer_backend, tmp_path, fail_before_submit
):
    """Owner user-steer into a running Antigravity orchestrator flushes held agent messages
    from both message_deliveries (`hold_message_delivery_for_turn_end`) and plain mailbox,
    preserves order, leaves background_task cron holds for turn end, produces 0 duplicates
    on success, and releases claims cleanly on crash-before-write.
    """
    from app import message_deliveries as deliveries
    from app.session import AgentSession, AgentStatus

    db.init_db()
    owner, backend = tool_steer_backend
    scope = str(tmp_path)
    session = AgentSession(
        id="orch-acp-steer",
        name="Orchestra-orchestrator",
        scope=scope,
        cwd=scope,
        role="orchestrator",
        backend_type="antigravity",
        model="antigravity/gemini-4-neon-high",
    )
    session.status = AgentStatus.RUNNING
    session._ensure_backend = AsyncMock(return_value=backend)
    session._log = MagicMock()
    orch_row = session._to_db_dict()
    db.save_session(orch_row)
    # Register real peer orchestrator + child sub-orchestrator so ensure_interactive_input admits them.
    db.save_session({
        **orch_row,
        "id": "src-mc",
        "name": "studio-alpha-orchestrator",
        "scope": str(tmp_path / "studio-alpha"),
        "cwd": str(tmp_path / "studio-alpha"),
        "is_orchestrator": True,
        "parent_id": None,
        "parent_name": None,
    })
    db.save_session({
        **orch_row,
        "id": "src-cto",
        "name": "orchestra-cto",
        "is_orchestrator": False,
        "parent_id": session.id,
        "parent_name": session.name,
    })

    deliv_id = "11111111-1111-4111-8111-111111111111"
    agent1_prov = MessageProvenance(origin="agent", senders=("studio-alpha-orchestrator",), subtype="direct_message", ref=deliv_id)
    agent2_prov = MessageProvenance(origin="agent", senders=("orchestra-cto",), subtype="direct_message")
    cron_prov = MessageProvenance(origin="background_task", senders=("cron",), subtype="codex_turn_end_hold", orig_subtype="cron_command")

    class _Mgr:
        async def send_message_delivery(self, session_id, message, *, delivery, target_generation, provenance):
            await session.send(message, delivery=delivery, provenance=provenance)

    async with asyncio.timeout(3):
        await start_tool_turn(owner, backend)

        # 1. Real durable agent message_delivery arrives during the active tool turn -> held.
        await deliveries.accept_message_delivery(
            delivery_id=deliv_id,
            source_name="studio-alpha-orchestrator",
            source_scope=str(tmp_path / "studio-alpha"),
            target_session_id=session.id,
            target_name=session.name,
            target_scope=session.scope,
            target_generation="gen-1",
            message="report from studio-alpha",
            rendered_message="[from:studio-alpha-orchestrator] report from studio-alpha",
            provenance=agent1_prov,
        )
        await deliveries.run_target_message_deliveries(session.id, manager=_Mgr())

        # 2. Second plain agent message arrives -> held; cron hold also present in mailbox.
        await session.send(
            "[from:orchestra-cto] report from cto",
            provenance=agent2_prov,
        )
        mailbox.enqueue(
            recipient=session.name,
            scope=session.scope,
            sender="cron",
            body="cron tick output",
            provenance=cron_prov,
        )

        assert deliveries._row(deliv_id)["state"] == "WAITING_NEXT_TURN"
        assert mailbox.count_steerable_turn_end_holds(session.name, session.scope) == 2

        # 3. Owner user-steer arrives -> flushes held agent messages into the SAME steer batch!
        await asyncio.wait_for(session.send("owner urgent steer", provenance=USER), 0.5)
        assert owner.cancels == 0 and len(owner.prompts) == 1

        if not fail_before_submit:
            update_tool(backend, "t1", "completed")
            backend._update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "step1"}})
            owner.step_futures[0].set_result({"stopReason": "end_turn"})
            await backend.wait_for_submission()

            assert len(owner.prompts) == 2
            steered_text = owner.prompts[1]["prompt"][-1]["text"]
            # Both held agent messages + user steer delivered together in order; cron NOT steered.
            idx_mc = steered_text.index("report from studio-alpha")
            idx_cto = steered_text.index("report from cto")
            idx_owner = steered_text.index("owner urgent steer")
            assert idx_mc < idx_cto < idx_owner, steered_text
            assert "cron tick output" not in steered_text

            # Receipt atomically transitioned WAITING_NEXT_TURN -> SUBMITTED; 0 duplicate agent rows left.
            assert deliveries._row(deliv_id)["state"] == "SUBMITTED"
            remaining = mailbox.pending(session.name, session.scope)
            assert [r["body"] for r in remaining] == ["cron tick output"]
            assert mailbox.count_steerable_turn_end_holds(session.name, session.scope) == 0

            owner.step_futures[1].set_result({"stopReason": "end_turn"})
            await backend._task
        else:
            # Failure before ACP writes the steer batch must release claims -> zero message loss.
            owner.step_futures[0].set_exception(AcpSessionError("synthetic crash before steer write"))
            await backend._task
            assert deliveries._row(deliv_id)["state"] == "WAITING_NEXT_TURN"
            assert mailbox.count_steerable_turn_end_holds(session.name, session.scope) == 2
            claimed_again = mailbox.claim_turn_end_holds(session.name, session.scope)
            bodies = [r["body"] for r in claimed_again]
            assert "report from studio-alpha" in bodies
            assert "report from cto" in bodies


def test_sub_orchestrator_accepts_verified_initial_delivery_from_parent_and_keeps_child_and_forged_guards():
    from tests.test_message_delivery_receipts_380 import _session_record

    db.init_db()
    scope = "/tmp/isolated-project"
    model = "antigravity/gemini-4-neon-medium"

    root_orch = _session_record(session_id="root-orch-1", name="proj-orchestrator", scope=scope)
    root_orch.update({"model": model, "role": "orchestrator", "is_orchestrator": True})
    db.save_session(root_orch)

    sub_orch = _session_record(session_id="sub-orch-1", name="proj-cto", scope=scope)
    sub_orch.update({
        "model": model,
        "role": "sub-orchestrator",
        "is_orchestrator": True,
        "parent_id": root_orch["id"],
        "parent_name": root_orch["name"],
    })
    db.save_session(sub_orch)

    child_worker = _session_record(session_id="child-w-1", name="proj-worker", scope=scope)
    child_worker.update({
        "model": model,
        "role": "worker",
        "is_orchestrator": False,
        "parent_id": sub_orch["id"],
        "parent_name": sub_orch["name"],
    })
    db.save_session(child_worker)

    with db._conn() as conn:
        conn.execute(
            "INSERT INTO initial_deliveries("
            "delivery_id, schema_version, session_id, worker_name, scope, sender, message, "
            "origin, origin_detail, payload_hash, state, error_json, created_at, updated_at"
            ") VALUES (?, 1, ?, ?, ?, ?, ?, 'agent', 'initial_delivery', 'hash', 'QUEUED', NULL, ?, ?)",
            (
                "deliv-sub-init-1",
                sub_orch["id"],
                sub_orch["name"],
                scope,
                root_orch["name"],
                "kickoff",
                "2026-12-11T00:00:00Z",
                "2026-12-11T00:00:00Z",
            ),
        )
        conn.commit()

    # 1. Verified initial_delivery from direct parent orchestrator -> ALLOWED.
    ensure_interactive_input(
        model,
        MessageProvenance("agent", (root_orch["name"],), "initial_delivery", "deliv-sub-init-1"),
        target_session=sub_orch,
    )

    # 2. Sub-orchestrator still accepts direct_message from its own child worker -> ALLOWED.
    ensure_interactive_input(
        model,
        MessageProvenance("agent", (child_worker["name"],), "direct_message"),
        target_session=sub_orch,
    )

    # 3. Forged initial_delivery without matching initial_deliveries receipt -> REJECTED.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            model,
            MessageProvenance("agent", (root_orch["name"],), "initial_delivery", "missing-receipt"),
            target_session=sub_orch,
        )

    # 4. Root orchestrator (no parent) receiving initial_delivery -> REJECTED.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(
            model,
            MessageProvenance("agent", (sub_orch["name"],), "initial_delivery", "deliv-sub-init-1"),
            target_session=root_orch,
        )

