import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app import runaway_guard
from app.events import AgentEvent
from app.session import AgentSession, AgentStatus


def test_root_soft_limit_removed_while_hard_limits_and_wrapup_remain():
    """Owner decision 2026-12-10: RootOrchestratorWrapUp soft nudge is removed;
    hard limits (250 tools / 3600s) and 85% WrapUpAtLimits stay intact.
    """
    assert not hasattr(runaway_guard, "RootOrchestratorWrapUp")
    assert runaway_guard.turn_tool_limit(orchestrator=True) == runaway_guard.MAX_ORCHESTRATOR_TOOLS_PER_TURN
    assert runaway_guard.turn_tool_limit(orchestrator=False) == runaway_guard.MAX_TOOLS_PER_TURN
    assert runaway_guard.turn_wall_limit() == runaway_guard.MAX_TURN_WALL_SECONDS
    assert runaway_guard.turn_limit_reason(20, 125.0, orchestrator=True) == ""
    assert runaway_guard.turn_limit_reason(runaway_guard.MAX_ORCHESTRATOR_TOOLS_PER_TURN, 10.0, orchestrator=True) == "tool_limit"
    assert runaway_guard.turn_limit_reason(2, runaway_guard.MAX_TURN_WALL_SECONDS, orchestrator=True) == "wall_limit"

    wrap_up = runaway_guard.WrapUpAtLimits(ratio=0.85)
    assert not wrap_up.check((20, 250), (125.0, 3600.0))
    assert wrap_up.check((213, 250), (125.0, 3600.0))
    assert "85%" in wrap_up.reminder()
    assert not wrap_up.check((240, 250), (3500.0, 3600.0))


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime,tool_count,elapsed_s", [
    ("codex", 2, 125.0),
    ("codex", 20, 125.0),
    ("antigravity", 2, 125.0),
    ("antigravity", 20, 125.0),
])
async def test_root_orchestrator_does_not_emit_soft_limit_nudge(runtime, tool_count, elapsed_s):
    session = AgentSession(
        id="agent/test", name="agent", scope="/s", cwd=".",
        role="orchestrator", parent_name="", backend_type=runtime,
    )
    session.status = AgentStatus.RUNNING
    session._turn_start = asyncio.get_running_loop().time() - elapsed_s
    session._checkpoint_runaway_turn = AsyncMock()
    session._wake_durable_message_deliveries = Mock()
    session._handle_event = Mock(
        side_effect=lambda event: setattr(session, "status", AgentStatus.IDLE) if event.type == "turn_end" else None,
    )
    session._log = Mock()

    class Backend:
        send_turn_guard_hint = AsyncMock()

        async def events(self):
            for idx in range(tool_count):
                yield AgentEvent("tool_use", f"tool-{idx}")
            yield AgentEvent("text", "still running")
            yield AgentEvent("turn_end")

    session._backend = Backend()
    await asyncio.wait_for(session._turn_event_loop(), timeout=2)

    assert not any(c.args[0] == "root_orchestrator_soft_limit" for c in session._log.call_args_list)
    assert not any(c.args[0] == "turn_wrap_up_warned" for c in session._log.call_args_list)
    session._backend.send_turn_guard_hint.assert_not_awaited()
    assert session._handle_event.call_args.args[0].type == "turn_end"
    session._checkpoint_runaway_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_root_orchestrator_still_triggers_85_percent_hard_wrapup(monkeypatch):
    monkeypatch.setattr(runaway_guard, "MAX_ORCHESTRATOR_TOOLS_PER_TURN", 10)
    monkeypatch.setattr(runaway_guard, "WRAPUP_RATIO", 0.85)
    hint = asyncio.Event()
    session = AgentSession(
        id="agent/hard", name="agent", scope="/s", cwd=".",
        role="orchestrator", parent_name="", backend_type="codex",
    )
    session.status = AgentStatus.RUNNING
    session._turn_start = asyncio.get_running_loop().time()
    session._checkpoint_runaway_turn = AsyncMock()
    session._wake_durable_message_deliveries = Mock()
    session._handle_event = Mock(
        side_effect=lambda event: setattr(session, "status", AgentStatus.IDLE) if event.type == "turn_end" else None,
    )
    session._log = Mock()

    class Backend:
        send_turn_guard_hint = AsyncMock(side_effect=lambda _: hint.set())

        async def events(self):
            for idx in range(9):  # 9 >= 8.5 (85% of 10), below hard limit 10
                yield AgentEvent("tool_use", f"tool-{idx}")
            await asyncio.wait_for(hint.wait(), timeout=2)
            yield AgentEvent("text", "wrapped up")
            yield AgentEvent("turn_end")

    session._backend = Backend()
    await asyncio.wait_for(session._turn_event_loop(), timeout=2)

    assert sum(c.args[0] == "turn_wrap_up_warned" for c in session._log.call_args_list) == 1
    assert not any(c.args[0] == "root_orchestrator_soft_limit" for c in session._log.call_args_list)
    assert session._backend.send_turn_guard_hint.await_count == 1
    session._checkpoint_runaway_turn.assert_not_awaited()
