"""Offline lifecycle regressions for bounded turn segments (V-1289)."""

import asyncio
import importlib.util
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from app import db, runaway_guard
from app.events import AgentEvent, MessageProvenance
from app.session import AgentSession, AgentStatus


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    db.init_db()
    s = AgentSession(
        id="turn-cap", name="turn-cap", scope=str(tmp_path), cwd=str(tmp_path),
        model="gpt-6-luna", backend_type="codex", role="orchestrator",
        created_at=datetime.now(timezone.utc),
    )
    s._persist = MagicMock()
    s._log = MagicMock()
    s._start_checklist_reminder = MagicMock()
    s._wake_durable_message_deliveries = MagicMock()
    s._hibernate.schedule = MagicMock()
    s._turns.fire_auto_report = MagicMock()
    s._turns.report_abnormal_end = MagicMock(wraps=s._turns.report_abnormal_end)
    s.scheduled = []

    def discard(coroutine):
        s.scheduled.append(coroutine.cr_code.co_name)
        coroutine.close()

    s._spawn_bg = discard
    monkeypatch.setattr("app.mailbox.claim", lambda *_: [])
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    s._start_turn_state()
    return s


def backend():
    return SimpleNamespace(interrupt=AsyncMock(return_value=True), disconnect=AsyncMock())


def test_orchestrator_default_and_environment_override(monkeypatch):
    def load():
        spec = importlib.util.spec_from_file_location("isolated_guard", runaway_guard.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    monkeypatch.delenv("ORCHESTRA_MAX_ORCHESTRATOR_TOOLS_PER_TURN", raising=False)
    default = load()
    assert default.MAX_ORCHESTRATOR_TOOLS_PER_TURN == 250
    assert default.turn_limit_reason(249, 0, orchestrator=True) == ""
    assert default.turn_limit_reason(250, 0, orchestrator=True) == "tool_limit"
    monkeypatch.setenv("ORCHESTRA_MAX_ORCHESTRATOR_TOOLS_PER_TURN", "17")
    overridden = load()
    assert overridden.turn_limit_reason(16, 0, orchestrator=True) == ""
    assert overridden.turn_limit_reason(17, 0, orchestrator=True) == "tool_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,tools,elapsed,detail", [
    ("tool_limit", 250, 12, "250 tools"),
    ("wall_limit", 3, 3600, "3600s"),
])
async def test_checkpoint_continues_without_terminal_side_effects(session, reason, tools, elapsed, detail):
    old = session._backend = backend()
    gen = session._turn_gen
    session.session_id = "retained-native-session"
    await session._checkpoint_runaway_turn(old, reason, tools, elapsed, turn_gen=gen)

    old.interrupt.assert_awaited_once()
    old.disconnect.assert_awaited_once()
    assert session._backend is None
    assert session.session_id == "retained-native-session"
    assert session.status == AgentStatus.IDLE
    assert session._turn_start == 0
    assert session._auto_continue_count == 1
    assert not session._manually_interrupted
    assert not session._turn_finished_event.is_set()
    assert session.scheduled == ["_auto_continue"]
    session._log.assert_called_once_with(
        "status", f"{reason} ({detail}), auto-continuing (1/5)",
    )
    session._turns.fire_auto_report.assert_not_called()
    session._turns.report_abnormal_end.assert_not_called()
    session._hibernate.schedule.assert_not_called()

    # The listener's done callback must not release terminal fan-out waiters either.
    listener = session._listen_task = MagicMock()
    listener.exception.return_value = None
    session._on_task_done(listener)
    assert not session._turn_finished_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["tool_limit", "wall_limit"])
async def test_one_budget_is_consumed_across_segments_then_exhausted(session, reason):
    for index in range(session.AUTO_CONTINUE_MAX + 1):
        if index:
            session._start_turn_state(auto_continuation=True)
        old = session._backend = backend()
        await session._checkpoint_runaway_turn(old, reason, 250, 3600, turn_gen=session._turn_gen)
        assert session._auto_continue_count == min(index + 1, session.AUTO_CONTINUE_MAX)
        assert session._turn_finished_event.is_set() == (index == session.AUTO_CONTINUE_MAX)

    assert session.scheduled.count("_auto_continue") == session.AUTO_CONTINUE_MAX
    assert session.status == AgentStatus.IDLE
    assert not session._manually_interrupted
    errors = [call.args[1] for call in session._log.call_args_list if call.args[0] == "error"]
    assert errors == [f"{reason}: auto-continue cap reached (5)"]
    session._turns.report_abnormal_end.assert_called_once_with(errors[0])
    assert not session._last_turn_ok


@pytest.mark.asyncio
async def test_native_and_runaway_limits_share_the_budget(session):
    session._auto_continue_count = 4
    session._handle_event(AgentEvent("turn_end", metadata={
        "ok": True, "stop_reason": "max_turns", "num_turns": 5,
    }))
    assert session._auto_continue_count == 5
    session._start_turn_state(auto_continuation=True)
    old = session._backend = backend()
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 10, turn_gen=session._turn_gen)
    assert session.scheduled.count("_auto_continue") == 1
    assert session._turn_finished_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["generation", "backend", "idle", "manual"])
async def test_stale_or_manually_stopped_checkpoint_cannot_interrupt(session, change):
    old = session._backend = backend()
    gen = session._turn_gen
    if change == "generation":
        session._start_turn_state()
    elif change == "backend":
        session._backend = backend()
    elif change == "idle":
        session.status = AgentStatus.IDLE
    else:
        session._manually_interrupted = True
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 1, turn_gen=gen)
    old.interrupt.assert_not_awaited()
    old.disconnect.assert_not_awaited()
    assert session.scheduled == []


@pytest.mark.asyncio
async def test_checkpoint_rechecks_generation_after_provider_await(session):
    old = session._backend = backend()
    newer = backend()

    async def supersede():
        session._start_turn_state()
        session._backend = newer
        return True

    old.interrupt.side_effect = supersede
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 1, turn_gen=session._turn_gen)
    assert session.status == AgentStatus.RUNNING
    assert session._backend is newer
    old.disconnect.assert_not_awaited()
    newer.interrupt.assert_not_awaited()
    assert session.scheduled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [False, RuntimeError("interrupt channel failed"), asyncio.TimeoutError()])
async def test_failed_interrupt_still_retires_old_stream_and_continues(session, outcome):
    old = session._backend = backend()
    if outcome is False:
        old.interrupt.return_value = False
    else:
        old.interrupt.side_effect = outcome
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 1, turn_gen=session._turn_gen)
    old.disconnect.assert_awaited_once()
    assert session._backend is None
    assert session.scheduled == ["_auto_continue"]
    assert not session._manually_interrupted
    assert not any(call.args[0] == "error" for call in session._log.call_args_list)


@pytest.mark.asyncio
async def test_failed_disconnect_does_not_start_an_overlapping_turn(session):
    old = session._backend = backend()
    old.disconnect.side_effect = RuntimeError("disconnect failed")
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 1, turn_gen=session._turn_gen)
    assert session.scheduled == []
    assert session._turn_finished_event.is_set()
    session._log.assert_any_call("error", "tool_limit: provider disconnect failed (RuntimeError)")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["tool", "elapsed", "silence"])
async def test_event_loop_enforces_boundary_without_reporting_completion(session, monkeypatch, boundary):
    closed = []

    async def events():
        try:
            if boundary == "silence":
                await asyncio.Event().wait()
            for _ in range(10):
                yield AgentEvent("tool_use", "read")
            pytest.fail("the old provider stream must not reach its late terminal")
        finally:
            closed.append(True)

    monkeypatch.setattr(runaway_guard, "MAX_ORCHESTRATOR_TOOLS_PER_TURN", 2)
    if boundary != "tool":
        monkeypatch.setattr(runaway_guard, "MAX_TURN_WALL_SECONDS", 0.01)
    if boundary == "elapsed":
        session._turn_start -= 2
    old = session._backend = backend()
    old.events = events
    await session._turn_event_loop()
    assert session._auto_continue_count == 1
    assert session.status == AgentStatus.IDLE
    assert not session._turn_finished_event.is_set()
    assert not session._manually_interrupted
    assert session.scheduled == ["_auto_continue"]
    assert closed == ([] if boundary == "elapsed" else [True])
    session._turns.fire_auto_report.assert_not_called()
    session._turns.report_abnormal_end.assert_not_called()
    session._hibernate.schedule.assert_not_called()
    assert not any(call.args[0] in {"warning", "error"} for call in session._log.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_turns", "error_max_turns"])
async def test_native_limit_listener_does_not_report_or_publish_terminal(session, reason):
    async def events():
        yield AgentEvent("turn_end", metadata={"ok": True, "stop_reason": reason})

    session._backend = SimpleNamespace(events=events, active_turn_id=None)
    await session._turn_event_loop()
    assert session._auto_continue_count == 1
    assert session.status == AgentStatus.IDLE
    assert not session._turn_finished_event.is_set()
    session._turns.fire_auto_report.assert_not_called()
    session._turns.report_abnormal_end.assert_not_called()
    session._hibernate.schedule.assert_not_called()


@pytest.mark.asyncio
async def test_continuation_with_no_terminal_is_still_reported_as_a_failure(session):
    session._auto_continue_count = 1
    session._last_stop_reason = "max_turns"
    session._start_turn_state(auto_continuation=True)

    async def events():
        return
        yield

    session._backend = SimpleNamespace(events=events, active_turn_id=None)
    await session._turn_event_loop()
    assert session.status == AgentStatus.IDLE
    assert session._turn_finished_event.is_set()
    session._turns.report_abnormal_end.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["manual_stop", "new_turn"])
async def test_pending_auto_continue_yields_to_stop_or_new_turn(session, monkeypatch, action):
    old = session._backend = backend()
    await session._checkpoint_runaway_turn(old, "tool_limit", 250, 1, turn_gen=session._turn_gen)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(_delay):
        entered.set()
        await release.wait()

    monkeypatch.setattr("app.session.asyncio.sleep", pause)
    session.send = AsyncMock()
    pending = asyncio.create_task(session._auto_continue(session._turn_gen))
    try:
        await entered.wait()
        if action == "manual_stop":
            await session.interrupt()
            assert session._manually_interrupted
            assert session._turn_finished_event.is_set()
        else:
            session._start_turn_state()
            assert session._auto_continue_count == 0
        release.set()
        await pending
        session.send.assert_not_awaited()
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_manual_interrupt_wins_before_waiting_checkpoint_acquires_lock(session):
    old = session._backend = backend()

    async def acknowledge():
        session.status = AgentStatus.IDLE
        session._turns.publish_turn_finished()
        return True

    old.interrupt.side_effect = acknowledge
    await session._lifecycle_lock.acquire()
    stop = asyncio.create_task(session.interrupt())
    checkpoint = asyncio.create_task(session._checkpoint_runaway_turn(
        old, "tool_limit", 250, 1, turn_gen=session._turn_gen,
    ))
    session._lifecycle_lock.release()
    await asyncio.gather(stop, checkpoint)
    old.interrupt.assert_awaited_once()
    old.disconnect.assert_not_awaited()
    assert session._manually_interrupted
    assert session.scheduled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation", [False, True])
async def test_real_send_resets_only_normal_turn_budget(session, monkeypatch, continuation):
    session.status = AgentStatus.IDLE
    session._auto_continue_count = 3
    observed = []
    old = backend()

    async def send(_message):
        observed.append(session._auto_continue_count)

    async def events():
        yield AgentEvent("turn_end", metadata={"ok": True, "stop_reason": "end_turn"})

    async def ensure(**_kwargs):
        session._backend = old
        return old

    old.send = send
    old.events = events
    session._ensure_backend = ensure
    session._apply_pending_identity_restart = AsyncMock()
    session._apply_manifest_effort = AsyncMock()
    session._attach_pending_facts = lambda message: (message, ())
    session._ack_pending_facts = MagicMock()
    session._notify_scope_running = AsyncMock()
    monkeypatch.setattr(session._turns, "_compact_codex_before_limit", MagicMock())
    provenance = MessageProvenance(
        origin="system" if continuation else "user", senders=("system" if continuation else "user",),
        subtype="turn_limit_continue" if continuation else "",
    )
    await session.send(
        "continue" if continuation else "new task", provenance=provenance,
        retry_generation=(session._turn_gen, session._turn_start_cancel_gen) if continuation else None,
    )
    await session._listen_task
    assert observed == [3 if continuation else 0]
    assert session._auto_continue_count == 0
    assert session._turn_finished_event.is_set()
    assert session.status == AgentStatus.IDLE
    session._turns.fire_auto_report.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["tool_limit", "wall_limit"])
async def test_scheduled_auto_continue_reaches_a_real_next_turn(session, monkeypatch, reason):
    old = session._backend = backend()
    new = backend()
    new.send = AsyncMock()
    continuation_tasks = []

    async def events():
        yield AgentEvent("turn_end", metadata={"ok": True, "stop_reason": "end_turn"})

    async def ensure(**_kwargs):
        assert old.disconnect.await_count == 1
        session._backend = new
        return new

    def spawn(coroutine):
        if coroutine.cr_code.co_name == "_auto_continue":
            continuation_tasks.append(asyncio.create_task(coroutine))
        else:
            coroutine.close()

    session._spawn_bg = spawn
    new.events = events
    session._ensure_backend = ensure
    session._apply_pending_identity_restart = AsyncMock()
    session._apply_manifest_effort = AsyncMock()
    session._attach_pending_facts = lambda message: (message, ())
    session._ack_pending_facts = MagicMock()
    session._notify_scope_running = AsyncMock()
    monkeypatch.setattr(session._turns, "_compact_codex_before_limit", MagicMock())
    monkeypatch.setattr("app.session.asyncio.sleep", AsyncMock())
    gen = session._turn_gen
    await session._checkpoint_runaway_turn(old, reason, 250, 3600, turn_gen=gen)
    assert not session._turn_finished_event.is_set()
    await asyncio.gather(*continuation_tasks)
    await session._listen_task
    assert session._turn_gen == gen + 1
    new.send.assert_awaited_once_with("[system] Turn limit reached. Continue where you left off.")
    assert session._auto_continue_count == 0
    assert session._turn_finished_event.is_set()
    session._turns.fire_auto_report.assert_called_once()
    session._turns.report_abnormal_end.assert_not_called()



CLAUDE_LIMIT = "Reached maximum number of turns (200)"


def claude_result(**fields):
    from claude_agent_sdk import ResultMessage

    return ResultMessage(**{
        "subtype": "result", "duration_ms": 1000, "duration_api_ms": 800,
        "is_error": True, "num_turns": 201, "session_id": "synthetic",
        "stop_reason": "tool_use", **fields,
    })


@pytest.fixture
def claude(session):
    from app.backend_claude import ClaudeBackend

    session.backend_type = "claude"
    session.model = "claude-sonnet-5-5[1m]"
    session._backend = ClaudeBackend(model=session.model, cwd=session.cwd)
    session._submit_db_write = MagicMock()
    return session._backend


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,reason", [
    (dict(subtype="error_max_turns", terminal_reason="max_turns",
          errors=[CLAUDE_LIMIT]), "error_max_turns"),
    (dict(subtype="error_max_turns"), "error_max_turns"),
    (dict(terminal_reason="max_turns"), "error_max_turns"),
    (dict(errors=[CLAUDE_LIMIT]), "error_max_turns"),
    (dict(stop_reason="max_turns"), "max_turns"),
    (dict(stop_reason=None, terminal_reason="max_turns", is_error=False), "max_turns"),
])
async def test_claude_limit_signals_preserve_outcome(session, claude, fields, reason):
    msg = claude_result(**fields)
    event = claude._convert(msg)[-1]
    assert event.metadata["stop_reason"] == reason
    assert event.metadata["ok"] is (not msg.is_error)
    assert event.metadata["is_error"] is msg.is_error
    assert event.metadata["errors"] == (msg.errors or [])
    session._handle_event(event)
    assert session.scheduled.count("_auto_continue") == 1
    assert not session._turn_finished_event.is_set()
    assert not any(c.args[0] == "error" for c in session._log.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {}, dict(is_error=False, num_turns=400), dict(result=CLAUDE_LIMIT),
    dict(is_error=False, errors=[CLAUDE_LIMIT]), dict(errors=["error_max_turns"]),
    dict(errors=[CLAUDE_LIMIT], stop_reason="cancelled"),
    dict(errors=[CLAUDE_LIMIT], stop_reason="stop"),
    dict(errors=[f'quoted: "{CLAUDE_LIMIT}"']), dict(errors=[CLAUDE_LIMIT + " in a file"]),
    dict(errors=["permission denied"]), dict(errors=["cancelled"]),
    dict(subtype="error_max_turns", errors=[CLAUDE_LIMIT, "real failure"]),
    dict(terminal_reason="max_turns", errors=["network error"]),
    dict(terminal_reason="max_turns", api_error_status=500),
    dict(subtype="error_max_turns", permission_denials=[{"tool_name": "Write"}]),
    dict(subtype="error_max_turns", terminal_reason="aborted_tools"),
    dict(errors=[CLAUDE_LIMIT], terminal_reason="aborted_streaming"),
    dict(errors=[CLAUDE_LIMIT], stop_reason="interrupted"),
    dict(errors=[CLAUDE_LIMIT], stop_reason="killed"),
    dict(errors=[CLAUDE_LIMIT], stop_reason="stop_sequence"),
    dict(subtype="error_max_budget_usd", errors=[CLAUDE_LIMIT]),
    dict(stop_reason="max_turns", errors=["cancelled"]),
    dict(stop_reason="max_turns", is_error=False, terminal_reason="aborted_tools"),
])
async def test_claude_non_limit_is_terminal(session, claude, fields):
    msg = claude_result(**fields)
    event = claude._convert(msg)[-1]
    assert event.metadata["stop_reason"] == msg.stop_reason
    session._handle_event(event)
    assert session._turn_finished_event.is_set()
    assert session.status == AgentStatus.IDLE
    assert "_auto_continue" not in session.scheduled
    assert session._auto_continue_count == 0


@pytest.mark.asyncio
async def test_failed_native_limit_without_claude_confirmation_is_terminal(session):
    session._handle_event(AgentEvent("turn_end", metadata={
        "ok": False, "stop_reason": "error_max_turns", "errors": ["tool failed"],
    }))
    assert "_auto_continue" not in session.scheduled
    assert session._turn_finished_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["manual", "subscription", "model_error"])
async def test_claude_limit_yields_to_other_stops(session, claude, block):
    session._manually_interrupted = block == "manual"
    session._session_limit_hit = block == "subscription"
    if block == "model_error":
        claude._pending_model_error = "invalid_request"
    event = claude._convert(claude_result(subtype="error_max_turns", errors=[CLAUDE_LIMIT]))[-1]
    session._handle_event(event)
    assert session._turn_finished_event.is_set()
    assert "_auto_continue" not in session.scheduled
    assert ("schedule_wake_auto" in session.scheduled) == (block == "subscription")


@pytest.fixture
def pending(session, claude, monkeypatch):
    """Run delayed submissions explicitly between results on the same SDK stream."""
    continuations = []

    def spawn(coroutine):
        if coroutine.cr_code.co_name == "_auto_continue":
            continuations.append(coroutine)
        else:
            coroutine.close()

    session._spawn_bg = spawn
    session._ensure_backend = AsyncMock(return_value=claude)
    session._attach_pending_facts = lambda message: (message, ())
    session._ack_pending_facts = MagicMock()
    claude.send = AsyncMock()
    claude.reconnect = AsyncMock(side_effect=AssertionError("unexpected reconnect"))
    monkeypatch.setattr("app.session.asyncio.sleep", AsyncMock())
    yield continuations
    for coroutine in continuations:
        coroutine.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cap", "success", "stop"])
async def test_claude_persistent_limit_lifecycle(session, claude, pending, end):
    sends = []

    async def send(message):
        sends.append(session._auto_continue_count)

    async def receive():
        for index in range(6):
            if index == 1 and end == "success":
                yield claude_result(is_error=False, subtype="success", stop_reason="end_turn")
                return
            msg = claude_result(subtype="error_max_turns", terminal_reason="max_turns",
                                errors=[CLAUDE_LIMIT], uuid=f"segment-{index}")
            yield msg
            yield msg  # replay of the same SDK result
            if index == 5:
                return
            assert len(pending) == 1
            assert not session._turn_finished_event.is_set()
            session._turns.fire_auto_report.assert_not_called()
            if end == "stop":
                await asyncio.wait_for(session.interrupt(), timeout=0.5)
            await pending.pop()
            if end == "stop":
                return

    claude._client = SimpleNamespace(receive_messages=receive, interrupt=AsyncMock())
    claude.send.side_effect = send
    await asyncio.wait_for(session._persistent_event_loop(), timeout=2)
    claude.reconnect.assert_not_awaited()
    assert not pending
    assert session._turn_finished_event.is_set()
    assert session.status == AgentStatus.IDLE
    assert sends == {"cap": [1, 2, 3, 4, 5], "success": [1], "stop": []}[end]
    assert session._last_turn_ok is (end == "success")
    if end == "cap":
        assert session._last_stop_reason == "error_max_turns"
        assert session._auto_continue_count == 5
        rows = [c.kwargs for c in session._submit_db_write.call_args_list if "ok" in c.kwargs]
        assert [(r["ok"], r["stop_reason"]) for r in rows] == [(False, "error_max_turns")] * 6
        assert sum("cap reached" in c.args[1] for c in session._log.call_args_list) == 1
        session._start_turn_state()
        assert session._auto_continue_count == 0
    elif end == "success":
        assert session._auto_continue_count == 0
    if end != "stop":
        session._turns.fire_auto_report.assert_called_once()
    session._turns.report_abnormal_end.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", [
    "steer", "late_limit", "failed_send", "reconnect", "slow_reconnect", "drain",
])
async def test_claude_pending_limit_does_not_duplicate_submission(session, claude, pending, monkeypatch, race):
    from app import restart_drain

    park = AsyncMock()
    monkeypatch.setattr("app.session.park_execution", park)
    if race == "reconnect":
        claude.reconnect.side_effect = [None, AssertionError("duplicate reconnect")]
    elif race == "slow_reconnect":
        async def reconnect():
            await pending.pop()

        claude.reconnect.side_effect = reconnect

    async def receive():
        if race == "slow_reconnect" and claude.reconnect.await_count:
            yield claude_result(is_error=False, stop_reason="end_turn")
            return
        if not pending:
            yield claude_result(errors=[CLAUDE_LIMIT])
            if race in {"reconnect", "slow_reconnect"}:
                return
        if race == "steer":
            await session.send("new input", provenance=MessageProvenance("user", ("user",)))
        elif race == "late_limit":
            session._handle_event(AgentEvent("provider_limit", metadata={"status": "rejected"}))
        elif race == "failed_send":
            claude.send.side_effect = RuntimeError("submission failed")
        elif race == "drain":
            monkeypatch.setattr(restart_drain, "drain_state", lambda *_: restart_drain.DrainState.SOFT_DRAIN)
        await pending.pop()
        if race in {"reconnect", "steer"}:
            yield claude_result(is_error=False, stop_reason="end_turn")

    claude._client = SimpleNamespace(receive_messages=receive)
    await asyncio.wait_for(session._persistent_event_loop(), timeout=2)
    assert not pending
    assert claude.reconnect.await_count == int(race in {"reconnect", "slow_reconnect"})
    assert park.await_count == int(race == "drain")
    assert claude.send.await_count == int(race not in {"late_limit", "drain"})
    if race == "steer":
        claude.send.assert_awaited_once_with("new input")
    if race == "failed_send":
        session._turns.report_abnormal_end.assert_called_once()
    assert not session._pending_messages
    assert session._turn_finished_event.is_set()
    assert session.status == AgentStatus.IDLE
