import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import runaway_guard
from app.events import AgentEvent
from app.harness_guards import (
    CacheBustDetector, LoopDetector, fingerprint, result_fingerprint,
)
from app.runtime_history import PrefixCacheTracker
from app.runaway_guard import WrapUpAtLimits


def test_exact_repeat_canonicalizes_arguments_and_stops_on_five():
    guard = LoopDetector()
    first = fingerprint({"path": "note", "offset": 2})
    reordered = fingerprint({"offset": 2, "path": "note"})
    assert first == reordered
    output = fingerprint("same result")
    observations = [guard.observe("read_file", reordered, output) for _ in range(6)]
    assert [item.streak for item in observations] == [1, 2, 3, 4, 5, 6]
    assert [item.streak for item in observations if item.warn] == [3]
    assert [item.streak for item in observations if item.stop] == [5, 6]


def test_changed_arguments_result_or_intervening_tool_break_streak():
    guard = LoopDetector()
    for offset in range(10):
        assert guard.observe("read_file", fingerprint({"offset": offset}), "empty").streak == 1

    for result in ("new", "newer", "newest"):
        assert guard.observe("read_file", fingerprint({"offset": 9}), result).streak == 1

    guard.observe("sleep", fingerprint({"seconds": 1}), "done")
    assert guard.observe("read_file", fingerprint({"offset": 9}), "newest").streak == 1


@pytest.mark.parametrize("enabled,stop,warn_expected", [(False, 5, False), (True, 0, True)])
def test_loop_settings_can_disable_entire_guard_or_just_stop(enabled, stop, warn_expected):
    guard = LoopDetector(enabled=enabled, stop_streak=stop)
    observations = [guard.observe("tool", fingerprint({})) for _ in range(10)]
    assert any(item.warn for item in observations) == warn_expected
    assert not any(item.stop for item in observations)


@pytest.mark.parametrize("orchestrator", [False, True])
@pytest.mark.parametrize("trigger,hard_reason", [("tools", "tool_limit"), ("time", "wall_limit")])
def test_wrap_up_warns_once_at_85_percent_and_keeps_hard_limits(
    monkeypatch, orchestrator, trigger, hard_reason,
):
    monkeypatch.setattr(runaway_guard, "MAX_TOOLS_PER_TURN", 100)
    monkeypatch.setattr(runaway_guard, "MAX_ORCHESTRATOR_TOOLS_PER_TURN", 200)
    monkeypatch.setattr(runaway_guard, "MAX_TURN_WALL_SECONDS", 1000)
    tools = 200 if orchestrator else 100
    guard = WrapUpAtLimits()
    assert not guard.check((tools * .85 - 1, tools), (849, 1000))
    reached = (tools * .85, 849) if trigger == "tools" else (0, 850)
    assert guard.check((reached[0], tools), (reached[1], 1000))
    assert runaway_guard.turn_limit_reason(*reached, orchestrator=orchestrator) == ""
    hard = (tools, 849) if trigger == "tools" else (0, 1000)
    assert not guard.check((hard[0], tools), (hard[1], 1000))
    assert runaway_guard.turn_limit_reason(*hard, orchestrator=orchestrator) == hard_reason


@pytest.mark.parametrize(
    "runtime,ttl,elapsed,input_tokens,cached,expected",
    [
        ("codex", 300, 299, 20_000, 9_999, True),
        ("codex", 300, 300, 50_000, 0, False),
        ("codex", 300, 301, 50_000, 0, False),
        ("antigravity", 3300, 3299, 20_000, 0, True),
        ("antigravity", 3300, 3301, 50_000, 0, False),
        ("codex", 300, 20, 19_999, 0, False),
        ("codex", 300, 20, 50_000, 10_000, False),
        ("codex", 300, 20, 50_000, None, False),
    ],
)
def test_cache_bust_threshold_ttl_and_prefix_drift(runtime, ttl, elapsed, input_tokens, cached, expected):
    detector = CacheBustDetector()
    tracker = PrefixCacheTracker()
    tracker.observe(system_prompt="v1", tool_schemas=["a"], history=["old"],
                    skills_index="one")
    changes = tracker.observe(
        system_prompt="v2<worker-memory>new memory</worker-memory>",
        tool_schemas=["b"], history=["rewritten"], skills_index="two",
    )
    context = dict(runtime=runtime, model="model", ttl=ttl)
    assert detector.observe(**context, start=5, end=10, input_tokens=50_000,
                            cache_read=40_000) is None
    notice = detector.observe(
        **context, start=10 + elapsed, end=15 + elapsed, input_tokens=input_tokens,
        cache_read=cached, prefix_changes=changes,
    )
    if expected:
        assert notice == {
            "prev_cache_read": 40_000, "curr_cache_read": cached,
            "elapsed_s": elapsed, "model": "model",
            "changed_fields": ["system_prompt", "tool_schemas", "skill_index",
                               "worker_memory", "history_prefix"],
        }
    else:
        assert notice is None


@pytest.mark.asyncio
async def test_cache_warning_is_logged_once_to_session_with_reported_usage():
    from app.session_turns import TurnManager

    session = SimpleNamespace(name="worker", backend_type="antigravity", model="gemini",
                              _turn_start=asyncio.get_running_loop().time(), _log=Mock())
    turns = TurnManager(session)
    for cached, accuracy in [(40_000, "reported"), (0, "estimated"), (40_000, "reported"),
                             (0, "reported"), (0, "reported")]:
        turns._observe_prefix_cache(AgentEvent("turn_end", "", metadata={
            "input_tokens": 20_000, "cache_read": cached,
            "normalized_usage": {"accuracy": accuracy},
            "prefix_cache_changes": ["tool_schemas_changed"],
        }))
    session._log.assert_called_once()
    kind, payload = session._log.call_args.args
    assert kind == "cache_bust_detected"
    assert '"changed_fields": ["tool_schemas"]' in payload


@pytest.mark.asyncio
async def test_session_stops_on_five_even_with_mcp_hint_in_third_result(tmp_path):
    from app.harness_guards import LoopObservation, mcp_guard_hint
    from app.session import AgentSession, AgentStatus

    async def events():
        for idx in range(1, 8):
            meta = {"tool_use_id": str(idx), "tool_name": "mcp__orchestra__list_agents"}
            yield AgentEvent("tool_use", "", metadata={**meta, "raw_input": {}})
            hint = mcp_guard_hint(LoopObservation(3, True, False).reminder()) if idx == 3 else ""
            yield AgentEvent("tool_result", "agents" + hint, metadata=meta)

    s = AgentSession(id="test", name="worker", model="gpt-6.2-sol", backend_type="codex",
                     scope=str(tmp_path), cwd=str(tmp_path))
    s.status = AgentStatus.RUNNING
    s._backend = SimpleNamespace(events=events, interrupt=AsyncMock(), disconnect=AsyncMock())
    s._handle_event = Mock()
    s._persist = Mock()
    s._log = Mock()
    s._turns.report_abnormal_end = Mock(wraps=s._turns.report_abnormal_end)
    s._turns.fire_auto_report = Mock()
    s._hibernate.schedule = Mock()
    s._wake_durable_message_deliveries = Mock()
    s._spawn_bg = Mock(side_effect=lambda coro: coro.close())
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("app.mailbox.claim", lambda *_: [])
        await s._turn_event_loop()

    assert s._handle_event.call_count == 10
    assert [c.args[0] for c in s._log.call_args_list] == ["loop_detected", "error"]
    assert s._last_stop_reason == "loop_limit"
    assert s.status == AgentStatus.IDLE
    assert s._auto_continue_count == 0


@pytest.mark.asyncio
async def test_mcp_note_preserves_structured_result_and_resets_across_turns(monkeypatch):
    from app import mcp_stdio

    turn = "first"

    async def binding(method, path, **kwargs):
        assert (method, path) == ("GET", "/api/mcp/guard-turn")
        return {"turn": turn}

    result = mcp_stdio.mcp_tool_result(result={"agents": []})
    monkeypatch.setattr(mcp_stdio, "_api", binding)
    monkeypatch.setattr(mcp_stdio, "SESSION_ID", "test-session")
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", "test-proof")
    monkeypatch.setattr(mcp_stdio.OrchestraMCP, "_call_tool", AsyncMock(return_value=result))
    server = mcp_stdio.OrchestraMCP("test")
    args = {"scope": "/test"}
    responses = [await server.call_tool("list_agents", args) for _ in range(3)]
    assert responses[:2] == [result, result]
    third = responses[-1]
    assert "Повторяющийся идентичный вызов #3" in third.content[-1].text
    assert third.structuredContent == result.structuredContent
    assert result_fingerprint(third.content[-1].text, is_error=False) == result_fingerprint(
        result.content[-1].text, is_error=False,
    )
    assert result_fingerprint(json.dumps(third.content[-1].text), is_error=False) == result_fingerprint(
        json.dumps(result.content[-1].text), is_error=False,
    )
    turn = "second"
    assert await server.call_tool("list_agents", args) == result


def test_acp_tool_fingerprints_keep_distinct_args_beyond_display_limit():
    from app.acp_tools import ToolReducer

    reducer = ToolReducer()
    prefix = "x" * 32_000
    events = [reducer.apply({
        "toolCallId": str(index), "name": "run_command", "status": "completed",
        "rawInput": {"command": prefix + suffix}, "rawOutput": prefix + suffix,
    }) for index, suffix in enumerate(("a", "b"))]
    first, second = [event[-1][2] for event in events]
    assert first["raw_input"] == second["raw_input"]
    assert first["guard_args_hash"] != second["guard_args_hash"]
    assert first["guard_output_truncated"] and second["guard_output_truncated"]
