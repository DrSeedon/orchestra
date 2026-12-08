import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app import runaway_guard
from app.events import AgentEvent
from app.session import AgentSession, AgentStatus


@pytest.mark.parametrize("budget", ["tools", "wall"])
def test_root_advisory_fires_once_without_reducing_the_hard_limit(monkeypatch, budget):
    monkeypatch.setattr(runaway_guard, "ROOT_ORCH_SOFT_TOOLS", 15)
    monkeypatch.setattr(runaway_guard, "ROOT_ORCH_SOFT_WALL_S", 120)
    advisory = runaway_guard.RootOrchestratorWrapUp()
    assert not advisory.check(14, 119)
    reached = (15, 119) if budget == "tools" else (14, 120)
    assert advisory.check(*reached)
    assert runaway_guard.turn_limit_reason(*reached, orchestrator=True) == ""
    assert not advisory.check(20, 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("role,parent_name,runtime,budget,should_warn,should_inject", [
    ("orchestrator", "", "codex", "wall", True, True),
    ("orchestrator", "", "codex", "tools", True, True),
    ("orchestrator", "", "antigravity", "wall", True, False),
    ("sub-orchestrator", "ceo", "codex", "tools", False, False),
    ("worker", "ceo", "codex", "tools", False, False),
])
async def test_root_listener_warns_without_ending_the_turn(
    monkeypatch, role, parent_name, runtime, budget, should_warn, should_inject,
):
    monkeypatch.setattr(runaway_guard, "ROOT_ORCH_SOFT_TOOLS", 1)
    monkeypatch.setattr(runaway_guard, "ROOT_ORCH_SOFT_WALL_S", 60)
    warned = asyncio.Event()
    hint = asyncio.Event()
    session = AgentSession(
        id="agent/test", name="agent", scope="/s", cwd=".",
        role=role, parent_name=parent_name, backend_type=runtime,
    )
    session.status = AgentStatus.RUNNING
    session._turn_start = asyncio.get_running_loop().time() - (59.95 if budget == "wall" else 0)
    session._checkpoint_runaway_turn = AsyncMock()
    session._wake_durable_message_deliveries = Mock()
    session._handle_event = Mock(
        side_effect=lambda event: setattr(session, "status", AgentStatus.IDLE) if event.type == "turn_end" else None,
    )
    session._log = Mock(side_effect=lambda kind, _: warned.set() if kind == "root_orchestrator_soft_limit" else None)

    class Backend:
        send_turn_guard_hint = AsyncMock(side_effect=lambda _: hint.set())

        async def events(self):
            if budget == "tools":
                yield AgentEvent("tool_use")
            if should_warn:
                await warned.wait()
            if should_inject:
                await hint.wait()
            yield AgentEvent("text", "still running")
            yield AgentEvent("turn_end")

    session._backend = Backend()
    await asyncio.wait_for(session._turn_event_loop(), timeout=2)

    assert sum(c.args[0] == "root_orchestrator_soft_limit"
               for c in session._log.call_args_list) == int(should_warn)
    assert session._backend.send_turn_guard_hint.await_count == int(should_inject)
    assert session._handle_event.call_args.args[0].type == "turn_end"
    session._checkpoint_runaway_turn.assert_not_awaited()
