"""GrokBackend — event mapping, cost accounting, MCP translation, turn bookkeeping.

Every constant pinned here was measured against the live grok CLI 0.2.112 during task #95
(.orchestra/tasks/95/research.md). The measurements exist because both the secondary sources and
the vendor's own bundled README turned out to be wrong:
  - articles say cached input is $0.50/M; the runtime bills $0.30/M
  - costUsdTicks is 1e-10 USD, not the 1e-9 a first reading assumed
  - the README's "10000-character instruction cap" is not enforced at all
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.backend_grok import (
    GrokBackend,
    GrokMcpIsolationError,
    GROK_CONTEXT_LIMITS,
    GROK_COST_TICK_USD,
    GROK_TOKEN_PRICES,
    ORCHESTRA_MCP_CANARY_ENV,
    _grok_cost,
    ensure_grok_home,
)
from app.mcp_stdio import publish_mcp_identity_canary
from app.models import backend_for_model, get_model_spec, resolve_model
from app.runtime_registry import get_runtime


def _backend(**kw):
    kw.setdefault("model", "grok-4.5")
    kw.setdefault("cwd", "/tmp")
    return GrokBackend(**kw)


def _update(kind, **payload):
    update = {"sessionUpdate": kind}
    update.update(payload)
    return {"method": "session/update",
            "params": {"sessionId": None, "update": update, "_meta": {}}}


# ── registry: the silent-misroute trap ──

def test_grok_model_routes_to_grok_runtime():
    # The route is explicit; removing it must fail rather than select another runtime.
    assert backend_for_model("grok-4.6") == "grok"
    assert backend_for_model("grok-4.5") == "grok"


def test_grok_aliases_and_provider():
    assert resolve_model("grok4.6") == "grok-4.6"
    assert resolve_model("grok") == "grok-4.6"
    for model in ("grok-4.5", "grok-4.6"):
        spec = get_model_spec(model)
        assert spec.runtime == "grok"
        assert spec.provider == "x-ai"
        assert spec.context_length == 500000


@pytest.mark.asyncio
async def test_retarget_model_uses_acp_session_set_model_without_replacing_session():
    backend = _backend(
        model="grok-4.5",
        resume_session_id="native-grok-session",
    )
    backend._proc = SimpleNamespace(returncode=None)
    backend._request = AsyncMock(return_value={})

    await backend.retarget_model("grok-4.6")

    backend._request.assert_awaited_once_with(
        "session/set_model",
        {"sessionId": "native-grok-session", "modelId": "grok-4.6"},
    )
    assert backend.model == "grok-4.6"
    assert backend.session_id == "native-grok-session"


def test_unregistered_grok_model_fails_loud():
    with pytest.raises(ValueError, match="unknown model 'grok-9.9-future'"):
        get_model_spec("grok-9.9-future")


def test_unregistered_provider_qualified_grok_stays_unknown():
    with pytest.raises(ValueError, match="unknown model 'x-ai/grok-4'"):
        get_model_spec("x-ai/grok-4")


def test_runtime_capabilities_match_measured_behaviour():
    caps = get_runtime("grok").capabilities
    # Measured: a prompt sent during a live turn is queued and runs as its own turn.
    # That is not steering, so mid-turn injection must not be advertised.
    assert caps.mid_turn_inject is False
    assert caps.event_stream == "per_turn"
    assert caps.process_liveness is True


# ── cost: the retracted-unit regression ──

@pytest.mark.parametrize("inp,cached,out,ticks", [
    (22810, 5376, 99, 370748000),
    (23020, 22784, 61, 76732000),
    (73980, 51584, 837, 652892000),
])
def test_cost_formula_matches_runtime_ticks_exactly(inp, cached, out, ticks):
    """Three real turns; the token formula and the runtime's own figure must agree exactly."""
    assert _grok_cost("grok-4.5", inp, cached, out) == pytest.approx(
        ticks * GROK_COST_TICK_USD, abs=1e-12
    )


def test_cost_tick_unit_is_1e_10():
    assert GROK_COST_TICK_USD == 1e-10


def test_cached_rate_is_runtime_value_not_published_value():
    # Published rate cards say $0.50/M cached. Only $0.30 closes the arithmetic on all
    # three measured turns, so the runtime is the source of truth here.
    assert GROK_TOKEN_PRICES["grok-4.5"]["cached"] == 0.30
    assert GROK_TOKEN_PRICES["grok-4.6"]["cached"] == 0.50


def test_context_limit_is_runtime_reported():
    assert GROK_CONTEXT_LIMITS["grok-4.6"] == 500000
    assert GROK_CONTEXT_LIMITS["grok-4.5"] == 500000


def test_turn_end_prefers_runtime_cost_over_local_formula():
    b = _backend()
    b._active_prompts = 1
    b._context_tokens = 22909
    events = b._finish_prompt("p1", "end_turn", {"usage": {
        "inputTokens": 22810, "cachedReadTokens": 5376,
        "outputTokens": 99, "totalTokens": 22909, "costUsdTicks": 370748000,
    }})
    (end,) = events
    assert end.type == "turn_end"
    assert end.metadata["cost_usd"] == pytest.approx(0.0370748)
    assert end.metadata["input_tokens"] == 22810
    assert end.metadata["cached_input_tokens"] == 5376
    assert end.metadata["context_tokens"] == 22909
    assert end.metadata["max_tokens"] == 500000
    assert end.metadata["ok"] is True


def test_cached_tier_is_really_cheaper_than_fresh_input():
    """Pins the tier itself: a future price edit that drops `cached` would land silently.

    Same token totals, all-cached vs all-fresh — the gap is the whole point of the tier.
    """
    fresh_only = _grok_cost("grok-4.5", 10_000, 0, 0)
    all_cached = _grok_cost("grok-4.5", 10_000, 10_000, 0)
    assert all_cached < fresh_only
    assert fresh_only == pytest.approx(10_000 * 2.0 / 1e6)
    assert all_cached == pytest.approx(10_000 * 0.30 / 1e6)


def test_cached_tokens_cannot_exceed_input():
    # A malformed usage payload must not produce negative fresh tokens (i.e. a discount).
    assert _grok_cost("grok-4.5", 100, 5_000, 0) == pytest.approx(100 * 0.30 / 1e6)


def test_unknown_model_costs_zero_rather_than_guessing():
    assert _grok_cost("grok-unreleased", 1_000, 0, 100) == 0.0


def test_reasoning_tokens_are_not_billed_on_top_of_output():
    """reasoningTokens is a breakdown of outputTokens, not an extra bucket.

    Measured: out=99 with reasoning=93 reconciled against out*6 alone; adding reasoning
    broke the exact fit. A double-count here inflates every reasoning-heavy turn — and an
    A/B review once caught exactly this class of bug in only one of two reviewers.
    """
    b = _backend()
    b._active_prompts = 2
    usage = {"inputTokens": 1_000, "cachedReadTokens": 0, "outputTokens": 100}
    (without,) = b._finish_prompt("p1", "end_turn", {"usage": usage})
    (with_reasoning,) = b._finish_prompt(
        "p2", "end_turn", {"usage": {**usage, "reasoningTokens": 90}}
    )
    assert with_reasoning.metadata["cost_usd"] == without.metadata["cost_usd"]
    assert with_reasoning.metadata["output_tokens"] == 100


def test_usage_is_per_turn_not_accumulated_across_turns():
    """Grok reports usage PER TURN — unlike Codex, where it is cumulative for the thread.

    Measured over three turns in one session: outputTokens went 49 / 22 / 23. Cumulative
    would have read 49 / 71 / 94, and input stayed flat with nearly all of it cached
    instead of re-summing prior turns. So each turn_end consumes the payload directly and
    no delta bookkeeping is needed; accumulating here would inflate every session.
    """
    b = _backend()
    b._active_prompts = 3
    costs = []
    for n, out in enumerate(("49", "22", "23"), start=1):
        (end,) = b._finish_prompt(f"p{n}", "end_turn", {"usage": {
            "inputTokens": 1_000, "cachedReadTokens": 0, "outputTokens": int(out),
        }})
        costs.append(end.metadata["cost_usd"])
        assert end.metadata["cost_is_delta"] is True
    # Identical inputs must cost the same regardless of position in the session.
    assert costs[1] < costs[0]
    assert costs[2] == pytest.approx((1_000 * 2.0 + 23 * 6.0) / 1e6)


def test_grok_prices_stay_out_of_the_shared_token_prices_dict():
    """Registering grok prices normally would silently inflate historical cost.

    routes/system.py:_cost_cached_for() reprices any model present in TOKEN_PRICES using
    Claude's cache heuristic (cache_read billed at 10% of input). Grok's cached tier is
    $0.30 against $2.00 input, i.e. 15% — so the heuristic overstates a real measured turn
    by +27.6%. Absent from the dict, that function falls back to the stored cost, which the
    backend computed from the runtime's own figure.
    """
    from app.models import TOKEN_PRICES
    assert "grok-4.6" not in TOKEN_PRICES
    assert "grok-4.5" not in TOKEN_PRICES

    inp, cached, out = 22810, 5376, 99
    real = _grok_cost("grok-4.5", inp, cached, out)
    heuristic = (inp * 2.0 + cached * 2.0 * 0.1 + out * 6.0) / 1e6
    assert heuristic > real * 1.25   # the damage this test exists to prevent


def test_turn_end_falls_back_to_formula_without_ticks():
    b = _backend()
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "end_turn", {"usage": {
        "inputTokens": 1000, "cachedReadTokens": 0, "outputTokens": 100,
    }})
    assert end.metadata["cost_usd"] == pytest.approx((1000 * 2.0 + 100 * 6.0) / 1e6)


# ── context window: the denominator must come from the runtime (T4) ──
#
# A wrong denominator does not crash, it just makes the dashboard lie and the agent compact
# at the wrong moment — the exact failure already seen when CONTEXT_LIMITS drifted for Opus.
# Our constant and the runtime currently agree at 500000, which would hide a broken
# override, so these tests force them apart.

def test_runtime_window_overrides_our_constant():
    b = _backend()
    b._model_context_window = 12345
    b._absorb_models({"availableModels": [
        {"modelId": "grok-4.5", "_meta": {"totalContextTokens": 500000}},
    ]})
    assert b._model_context_window == 500000


def test_runtime_window_absorbed_from_initialize_meta():
    b = _backend()
    b._model_context_window = 12345
    b._absorb_model_meta({"modelState": {"availableModels": [
        {"modelId": "grok-4.5", "_meta": {"totalContextTokens": 777000}},
    ]}})
    assert b._model_context_window == 777000


def test_window_of_a_different_model_is_ignored():
    b = _backend()
    b._absorb_models({"availableModels": [
        {"modelId": "grok-9-other", "_meta": {"totalContextTokens": 42}},
    ]})
    assert b._model_context_window == 500000


def test_context_pct_uses_runtime_window_not_the_constant():
    b = _backend()
    b._model_context_window = 250000          # runtime said half of our constant
    b._context_tokens = 125000
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "end_turn", {"usage": {"totalTokens": 125000}})
    assert end.metadata["max_tokens"] == 250000
    assert end.metadata["context_pct"] == 50   # not 25, which the 500000 constant gives


# ── turn bookkeeping: one turn_end per prompt ──

def test_duplicate_completion_signals_emit_one_turn_end():
    """prompt_complete and the session/prompt result both mark the same turn end."""
    b = _backend()
    b._active_prompts = 1
    first = b._convert({"method": "_x.ai/session/prompt_complete",
                        "params": {"promptId": "p1", "stopReason": "end_turn"}})
    second = b._convert({"method": "_prompt/result",
                         "params": {"stopReason": "end_turn", "_meta": {"promptId": "p1"}}})
    assert [e.type for e in first] == ["turn_end"]
    assert second == []
    assert b._active_prompts == 0


def test_cancelled_turn_is_not_ok():
    b = _backend()
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "cancelled", {})
    assert end.metadata["ok"] is False
    assert end.metadata["stop_reason"] == "interrupted"
    assert end.metadata["model_error"] == "interrupted"


def test_failed_prompt_surfaces_error_and_turn_end():
    b = _backend()
    b._active_prompts = 1
    events = b._convert({"method": "_prompt/failed", "params": {"message": "boom"}})
    assert [e.type for e in events] == ["error", "turn_end"]
    assert events[1].metadata["ok"] is False


# ── event mapping (shapes taken from the recorded dump) ──

def test_message_and_thought_chunks_map_to_stream_events():
    b = _backend()
    (msg,) = b._convert(_update("agent_message_chunk",
                                content={"type": "text", "text": "hi"}))
    (thought,) = b._convert(_update("agent_thought_chunk",
                                    content={"type": "text", "text": "hmm"}))
    assert (msg.type, msg.content) == ("stream", "hi")
    assert (thought.type, thought.content) == ("thinking_stream", "hmm")


def test_message_chunks_flush_to_text_on_turn_end():
    """Session only persists `text`, not live `stream` — Grok must finalize the buffer."""
    b = _backend()
    b._convert(_update("agent_thought_chunk", content={"type": "text", "text": "think"}))
    b._convert(_update("agent_message_chunk", content={"type": "text", "text": "hello "}))
    b._convert(_update("agent_message_chunk", content={"type": "text", "text": "world"}))
    events = b._finish_prompt("p1", "end_turn", {})
    assert [e.type for e in events] == ["thinking", "text", "turn_end"]
    assert events[0].content == "think"
    assert events[1].content == "hello world"
    assert events[2].metadata["ok"] is True
    # Second completion of the same prompt is ignored (no double flush).
    assert b._finish_prompt("p1", "end_turn", {}) == []


def test_tool_call_flushes_open_message_before_tool_use():
    b = _backend()
    b._convert(_update("agent_message_chunk", content={"type": "text", "text": "before"}))
    events = b._convert(_update("tool_call", toolCallId="t1", title="read_file",
                                rawInput={"path": "a.py"}))
    assert [e.type for e in events] == ["text", "tool_use"]
    assert events[0].content == "before"
    assert events[1].metadata["tool_use_id"] == "t1"


def test_tool_call_does_not_flush_thinking_fragments():
    """Grok thinks between tools; flushing each fragment made 50+ reasoning cards."""
    b = _backend()
    b._convert(_update("agent_thought_chunk", content={"type": "text", "text": "a"}))
    b._convert(_update("agent_thought_chunk", content={"type": "text", "text": "b"}))
    events = b._convert(_update("tool_call", toolCallId="t1", title="grep", rawInput={}))
    assert [e.type for e in events] == ["tool_use"]
    b._convert(_update("agent_thought_chunk", content={"type": "text", "text": "c"}))
    end = b._finish_prompt("p1", "end_turn", {})
    assert [e.type for e in end] == ["thinking", "turn_end"]
    assert end[0].content == "abc"


def test_nested_content_wrapper_unwraps_to_plain_text():
    """Live Grok MCP results arrive as {type:content, content:{type:text,text:...}}."""
    from app.backend_grok import _content_text
    nested = {"type": "content", "content": {"type": "text", "text": "found 5 matches"}}
    assert _content_text(nested) == "found 5 matches"
    assert _content_text([nested]) == "found 5 matches"
    mcp = {
        "type": "MCP",
        "tool_name": "list_agents",
        "server_name": "orchestra",
        "output": {"OkayOutput": "## Orchestrators\n🟢 boss"},
    }
    assert _content_text(mcp) == "## Orchestrators\n🟢 boss"


def test_mcp_tool_result_unwraps_okay_output():
    b = _backend()
    b._convert(_update("tool_call", toolCallId="t1", title="use_tool"))
    (result,) = b._convert(_update(
        "tool_call_update",
        toolCallId="t1",
        title="orchestra__list_agents",
        status="completed",
        content=[{
            "type": "MCP",
            "tool_name": "list_agents",
            "server_name": "orchestra",
            "output": {"OkayOutput": "🟢 Orchestra-orchestrator"},
        }],
    ))
    assert result.content == "🟢 Orchestra-orchestrator"


def test_history_replay_queue_drops_session_updates():
    b = _backend()
    b._notifications.put_nowait(_update("agent_message_chunk",
                                        content={"type": "text", "text": "old"}))
    b._notifications.put_nowait({"method": "_x.ai/mcp_initialized",
                                 "params": {"mcpToolCount": 3}})
    b._drain_history_replay_queue()
    remaining = []
    while True:
        try:
            remaining.append(b._notifications.get_nowait())
        except Exception:
            break
    assert [m.get("method") for m in remaining] == ["_x.ai/mcp_initialized"]


def test_tool_call_then_update_carries_resolved_mcp_name():
    """Grok routes MCP tools through search_tool/use_tool; the real name arrives later."""
    b = _backend()
    (call,) = b._convert(_update("tool_call", toolCallId="t1", title="use_tool"))
    assert call.type == "tool_use"
    assert call.metadata["tool_use_id"] == "t1"
    (result,) = b._convert(_update("tool_call_update", toolCallId="t1",
                                   title="orchestra__list_agents", status="completed",
                                   content=[{"type": "content",
                                             "content": {"type": "text", "text": "ok"}}]))
    assert result.type == "tool_result"
    assert result.metadata["tool_name"] == "orchestra__list_agents"
    assert result.metadata["is_error"] is False
    assert result.content == "ok"


def test_failed_tool_marks_error():
    b = _backend()
    b._convert(_update("tool_call", toolCallId="t9", title="use_tool"))
    (result,) = b._convert(_update("tool_call_update", toolCallId="t9", status="failed"))
    assert result.metadata["is_error"] is True


def test_in_progress_tool_update_emits_nothing():
    b = _backend()
    assert b._convert(_update("tool_call_update", toolCallId="t1",
                              status="in_progress")) == []


def test_mcp_failure_is_surfaced_as_warning():
    # Configured with orchestra, so a healthy orchestra is silent — an unconfigured server
    # reaching `ready` is a different case and is covered by the isolation tests below.
    b = _backend(mcp_servers={"orchestra": {"command": "x"}})
    (warn,) = b._convert({"method": "_x.ai/mcp/server_status", "params": {
        "name": "orchestra", "status": "unavailable", "detail": "handshake failed"}})
    assert warn.type == "warning"
    assert "orchestra" in warn.content
    assert b._convert({"method": "_x.ai/mcp/server_status",
                       "params": {"name": "orchestra", "status": "ready"}}) == []


def test_process_exit_produces_failed_turn_end():
    b = _backend()
    (end,) = b._convert({"method": "_process/exited",
                         "params": {"returncode": 1, "stderr": "died"}})
    assert end.type == "turn_end"
    assert end.metadata["ok"] is False
    assert end.metadata["model_error"] == "server_error"


def test_queue_depth_tracked_from_queue_events():
    b = _backend()
    b._convert({"method": "_x.ai/queue/changed", "params": {"entries": [{"id": "a"}]}})
    assert b._queue_depth == 1
    b._convert({"method": "_x.ai/queue/changed", "params": {"entries": []}})
    assert b._queue_depth == 0


def test_context_tokens_tracked_from_chunk_meta():
    b = _backend()
    b._convert({"method": "session/update", "params": {
        "update": {"sessionUpdate": "agent_message_chunk",
                   "content": {"type": "text", "text": "x"}},
        "_meta": {"totalTokens": 1234}}})
    assert b._context_tokens == 1234


def test_aggregate_turn_totals_do_not_become_current_context():
    from app.usage_contract import UnknownContext

    b = _backend()
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "end_turn", {"usage": {
        "inputTokens": 1_665_949,
        "outputTokens": 12_522,
        "cachedReadTokens": 1_581_056,
        "totalTokens": 1_678_471,
        "modelCalls": 25,
    }})

    assert end.metadata["input_tokens"] == 1_665_949
    assert end.metadata["model_calls"] == 25
    assert end.metadata["context_known"] is False
    assert end.metadata["context_pct"] == 0
    assert isinstance(end.usage.current, UnknownContext)


def test_chunk_context_is_distinct_from_aggregate_turn_totals():
    from app.usage_contract import KnownContext

    b = _backend()
    b._context_tokens = 84_482
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "end_turn", {"usage": {
        "inputTokens": 1_665_949,
        "totalTokens": 1_678_471,
        "modelCalls": 25,
    }})

    assert end.metadata["context_tokens"] == 84_482
    assert end.metadata["context_pct"] == 16
    assert end.metadata["context_known"] is True
    assert isinstance(end.usage.current, KnownContext)


def test_impossible_chunk_context_is_fail_soft():
    from app.usage_contract import UnknownContext

    b = _backend()
    b._context_tokens = 500_001
    b._active_prompts = 1
    (end,) = b._finish_prompt("p1", "end_turn", {"usage": {
        "inputTokens": 123,
        "totalTokens": 456,
    }})

    assert end.metadata["input_tokens"] == 123
    assert end.metadata["context_known"] is False
    assert "exceeds maximum" in end.metadata["context_unknown_reason"]
    assert isinstance(end.usage.current, UnknownContext)


# ── dashboard consistency (T6) ──

def test_grok_cache_policy_is_flagged_approximate():
    """The default branch claimed an exact hour for every non-Codex runtime.

    xAI documents no cache TTL and the runtime reports none, so promising precision would
    be an invented fact; the dashboard must render "≈" instead.
    """
    from app.models import cache_policy_for_runtime
    grok = cache_policy_for_runtime("grok")
    assert grok["cache_ttl_approximate"] is True
    assert cache_policy_for_runtime("claude")["cache_ttl_approximate"] is False


def test_usage_rows_bucket_grok_into_its_own_provider():
    """`ELSE 'claude'` used to swallow every non-Codex runtime.

    A Grok turn counted against the Claude Max pool would hide the entire reason for
    running Grok — a separate quota looking like Claude burn — and score its cache with
    Claude's TTL.
    """
    from app.usage_analytics import _provider_case

    sql = _provider_case("u.runtime", "u.model")
    assert "'grok'" in sql
    assert "u.runtime = 'grok'" in sql
    assert sql.rstrip().endswith("ELSE 'unknown' END")


def test_cache_ttl_case_covers_every_known_provider():
    """The cold-start threshold was a second binary; a new runtime inherited Claude's TTL."""
    from app.models import cache_policy_for_runtime
    from app.usage_analytics import _PROVIDERS, _cache_ttl_case

    sql, ttls = _cache_ttl_case()
    assert len(ttls) == len(_PROVIDERS)
    assert sql.count("WHEN") >= len(_PROVIDERS) - 1
    for provider, ttl in zip(_PROVIDERS, ttls):
        policy = cache_policy_for_runtime(provider)
        if policy["cache_persistent"]:
            assert ttl > 365 * 86400  # unreachable threshold: never cold by elapsed time
        else:
            assert ttl == policy["cache_ttl_seconds"]


def test_provider_buckets_match_runtime_ids():
    """Provider ids are runtime ids — that is what lets the registry supply the policy."""
    from app.models import cache_policy_for_runtime
    from app.usage_analytics import _PROVIDERS

    assert {
        "antigravity", "claude", "codex", "grok", "harness", "hub", "opencode", "unknown",
    } == set(_PROVIDERS)
    for provider in _PROVIDERS:
        policy = cache_policy_for_runtime(provider)
        if provider == "antigravity":
            assert policy == {
                "cache_ttl_seconds": 3300,
                "cache_ttl_approximate": True,
                "cache_persistent": False,
            }
        elif provider in {"harness", "hub", "opencode", "unknown"}:
            assert policy == {
                "cache_ttl_seconds": 0,
                "cache_ttl_approximate": True,
                "cache_persistent": False,
            }
        elif policy["cache_persistent"]:
            assert provider == "codex"
        else:
            assert policy["cache_ttl_seconds"] > 0


# ── tool approval (T5) ──
#
# The agent defines these ids. Measured: `allow-once` / `reject-once`, not the bare `allow`
# an ACP reading suggests. The invented id matched nothing, the agent read that as no
# selection, and CANCELLED the turn — every shell command a worker ran finished
# `interrupted` with the tool output already in hand, and nothing looked like an error.

def test_allow_option_is_read_from_the_offer_not_guessed():
    options = [
        {"optionId": "allow-once", "name": "Yes, proceed", "kind": "allow_once"},
        {"optionId": "reject-once", "name": "No", "kind": "reject_once"},
    ]
    assert GrokBackend._pick_allow_option(options) == "allow-once"


def test_durable_allow_is_preferred_over_single_use():
    options = [
        {"optionId": "allow-once", "kind": "allow_once"},
        {"optionId": "allow-always", "kind": "allow_always"},
    ]
    assert GrokBackend._pick_allow_option(options) == "allow-always"


def test_no_allow_option_yields_none_rather_than_an_invented_id():
    assert GrokBackend._pick_allow_option(
        [{"optionId": "reject-once", "kind": "reject_once"}]) is None
    assert GrokBackend._pick_allow_option([]) is None
    assert GrokBackend._pick_allow_option(["garbage", None]) is None


# ── error classification: no invented quota patterns ──

def test_unknown_error_stays_generic():
    # The terminal quota shape has not been observed yet. Guessing one would make a real
    # limit look like a retryable hiccup.
    assert GrokBackend._classify_error({"message": "something odd"}) == "error"


def test_network_error_classified_as_server_error():
    assert GrokBackend._classify_error(
        {"message": "error sending request"}) == "server_error"


def test_raw_error_payload_is_logged_verbatim(caplog):
    """The terminal quota shape is still unknown; the first real one must leave evidence.

    Our paraphrase is not enough to build a classifier from later.
    """
    b = _backend()
    payload = {"error": {"code": 1234, "message": "something we have never seen",
                         "vendorDetail": {"kind": "unknown-limit"}}}
    with caplog.at_level("ERROR"):
        (event,) = b._convert({"method": "error", "params": payload})
    assert event.type == "error"
    assert event.metadata["model_error"] == "error"     # not guessed into rate_limit
    logged = "\n".join(caplog.messages)
    assert "vendorDetail" in logged and "unknown-limit" in logged


def test_process_death_mid_stream_ends_the_turn_once():
    """Killed transport: exactly one turn_end, ok=False, and events() stops.

    Measured live — killing the CLI mid-stream returned from events() at once with
    stop_reason=process_exit_-9 and the already-streamed text preserved.
    """
    async def scenario():
        b = _backend()
        b._proc = SimpleNamespace(returncode=None)
        b._active_prompts = 1
        b._notifications.put_nowait({"method": "session/update", "params": {
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "partial answer"}}, "_meta": {}}})
        b._notifications.put_nowait({"method": "_process/exited",
                                     "params": {"returncode": -9, "stderr": "killed"}})
        return [e async for e in b.events()]

    events = asyncio.run(scenario())
    kinds = [e.type for e in events]
    # Live stream + finalized text (DB source of truth) + failed turn_end.
    assert kinds == ["stream", "text", "turn_end"]
    assert events[0].content == "partial answer"
    assert events[1].content == "partial answer"
    end = events[-1].metadata
    assert end["ok"] is False
    assert end["stop_reason"] == "process_exit_-9"
    assert end["model_error"] == "server_error"


def test_failed_prompt_after_streaming_keeps_text_and_reports_failure():
    """An error arriving after output started must not be reported as success."""
    async def scenario():
        b = _backend()
        b._proc = SimpleNamespace(returncode=None)
        b._active_prompts = 1
        b._notifications.put_nowait({"method": "session/update", "params": {
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": "half an answer"}}, "_meta": {}}})
        b._notifications.put_nowait({"method": "_prompt/failed",
                                     "params": {"message": "transport died"}})
        return [e async for e in b.events()]

    events = asyncio.run(scenario())
    assert [e.type for e in events] == ["stream", "text", "error", "turn_end"]
    assert events[0].content == "half an answer"
    assert events[1].content == "half an answer"
    assert events[-1].metadata["ok"] is False


# ── MCP config translation ──

def test_mcp_servers_translate_to_acp_shape_with_env_pairs():
    b = _backend(
        mcp_env={"INTERNAL_TOKEN": "tok"},
        mcp_servers={"orchestra": {
            "command": "/venv/bin/python",
            "args": ["/repo/app/mcp_stdio.py"],
            "env": {"PYTHONPATH": "/repo"},
        }},
    )
    (server,) = b._mcp_server_configs()
    assert server["name"] == "orchestra"
    assert server["type"] == "stdio"
    assert server["command"] == "/venv/bin/python"
    assert server["args"] == ["/repo/app/mcp_stdio.py"]
    # ACP wants a list of {name, value}; passing a dict would start the server unconfigured.
    env = {pair["name"]: pair["value"] for pair in server["env"]}
    assert env["INTERNAL_TOKEN"] == "tok"
    assert env["PYTHONPATH"] == "/repo"
    assert ORCHESTRA_MCP_CANARY_ENV in env
    assert len(env[ORCHESTRA_MCP_CANARY_ENV]) == 32
    assert env[ORCHESTRA_MCP_CANARY_ENV] == b._mcp_canary


def test_http_mcp_always_emits_headers_list():
    """Bare {type:http,url} → session/new Invalid params (measured grok 0.2.112)."""
    b = _backend(mcp_servers={
        "jobs": {"url": "https://example.invalid/mcp"},
        "auth": {
            "type": "http",
            "url": "https://example.invalid/secure",
            "headers": {"Authorization": "Bearer x"},
        },
    })
    servers = {s["name"]: s for s in b._mcp_server_configs()}
    assert servers["jobs"]["type"] == "http"
    assert servers["jobs"]["headers"] == []
    assert servers["auth"]["headers"] == [{"name": "Authorization", "value": "Bearer x"}]


def test_mcp_server_without_command_or_url_is_skipped():
    b = _backend(mcp_servers={"broken": {}})
    assert b._mcp_server_configs() == []


# ── MCP isolation (#98 T1) ──
#
# Grok merges servers it discovers itself into every session — passing only `orchestra`
# still started the user's websearch/pandoc servers and broadcast their env, which is how a
# live OPENROUTER_API_KEY reached a task artifact. Measured, not assumed:
#   - session/new.mcpServers MERGES with discovery, it does not replace it
#   - `[compat.claude] mcps = false` suppresses it, but only from the USER config;
#     the same key in a project .grok/config.toml is ignored
# Hence an Orchestra-owned GROK_HOME plus a check on what actually came up.

def test_expected_servers_seeded_from_our_config_only():
    b = _backend(mcp_servers={"orchestra": {"command": "x"}})
    assert b._expected_servers == {"orchestra"}
    assert set(b._expected_server_identities) == {"orchestra"}


def _record_mcp_roster(
    b, *servers, tool_count=None, ready_names=None, failed_names=()
):
    b._track_mcp({
        "method": "_x.ai/mcp/servers_updated",
        "params": {"mcpServers": list(servers)},
    })
    if ready_names is None:
        ready_names = [server["name"] for server in servers]
    for name in ready_names:
        b._track_mcp({
            "method": "_x.ai/mcp/server_status",
            "params": {"name": name, "status": "ready"},
        })
    for name in failed_names:
        b._track_mcp({
            "method": "_x.ai/mcp/server_status",
            "params": {"name": name, "status": "unavailable"},
        })
    b._track_mcp({
        "method": "_x.ai/mcp_initialized",
        "params": {
            "mcpToolCount": len(servers) if tool_count is None else tool_count
        },
    })


def _plant_canary(b):
    """Genuine mcp_stdio handshake: write the proof file the backend planted."""
    assert b._mcp_canary
    return publish_mcp_identity_canary({ORCHESTRA_MCP_CANARY_ENV: b._mcp_canary})


def _record_mcp_v103_empty_identity(b, *, name="orchestra", tool_count=37, total=1):
    """Grok 1.0.3 wire: empty servers_updated, count + name + tools only."""
    b._track_mcp({"method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": []}})
    b._track_mcp({
        "method": "_x.ai/mcp/init_progress",
        "params": {"total": total, "connected": 1},
    })
    b._track_mcp({
        "method": "_x.ai/mcp/server_status",
        "params": {"name": name, "status": "ready"},
    })
    b._track_mcp({
        "method": "_x.ai/mcp_initialized",
        "params": {"mcpToolCount": tool_count},
    })


@pytest.mark.parametrize(
    ("required_started", "foreign_started", "expected_error"),
    [
        pytest.param(False, False, "missing required servers", id="missing-only"),
        pytest.param(
            False, True, "missing required servers", id="missing-and-unexpected"
        ),
        pytest.param(True, False, None, id="exact-roster"),
        pytest.param(True, True, "unexpected servers", id="unexpected-only"),
    ],
)
def test_mcp_conformance_observable_roster_matrix(
    required_started, foreign_started, expected_error
):
    """Backend sees the roster outcome, not Grok's unproved folder-trust decision."""
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {"command": "x"}})
        b._mcp_ready = asyncio.Event()
        servers = []
        if required_started:
            servers.extend(b._mcp_server_configs())
        if foreign_started:
            servers.append({
                "name": "websearch",
                "type": "stdio",
                "command": "foreign-mcp",
                "args": [],
                "env": [],
            })
        _record_mcp_roster(b, *servers)
        if expected_error is None:
            _plant_canary(b)
            await b._verify_mcp_isolation()
            return ""
        with pytest.raises(GrokMcpIsolationError) as exc:
            await b._verify_mcp_isolation()
        return str(exc.value)

    error = asyncio.run(scenario())
    if expected_error:
        assert expected_error in error
    if required_started and foreign_started:
        assert "missing required servers" not in error
    if not required_started and foreign_started:
        assert "unexpected servers" in error


def test_isolation_rejects_same_name_with_different_identity_without_secret_leak():
    expected_secret = "expected-env-sentinel"
    foreign_secret = "foreign-env-sentinel"

    async def scenario():
        b = _backend(
            mcp_servers={"orchestra": {
                "command": "orchestra-mcp",
                "env": {"PRIVATE_VALUE": expected_secret},
            }}
        )
        b._mcp_ready = asyncio.Event()
        _record_mcp_roster(b, {
            "name": "orchestra",
            "type": "stdio",
            "command": "repo-mcp",
            "args": [],
            "env": [{"name": "PRIVATE_VALUE", "value": foreign_secret}],
        })
        with pytest.raises(GrokMcpIsolationError) as exc:
            await b._verify_mcp_isolation()
        return str(exc.value)

    error = asyncio.run(scenario())
    assert "unexpected identity" in error
    assert "orchestra" in error
    assert expected_secret not in error
    assert foreign_secret not in error


def test_empty_launch_plan_waits_for_roster_and_rejects_foreign_server():
    async def scenario():
        b = _backend(mcp_servers={})
        b._mcp_ready = asyncio.Event()
        verification = asyncio.create_task(b._verify_mcp_isolation())
        await asyncio.sleep(0)
        assert not verification.done()
        _record_mcp_roster(b, {
            "name": "websearch",
            "type": "stdio",
            "command": "foreign-mcp",
            "args": [],
            "env": [],
        })
        await verification

    with pytest.raises(GrokMcpIsolationError, match="unexpected servers.*websearch"):
        asyncio.run(scenario())


def test_isolation_refuses_connect_on_foreign_server():
    """A worker with foreign tools — and foreign secrets in their env — must not start."""
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {"command": "x"}})
        b._mcp_ready = asyncio.Event()
        _record_mcp_roster(
            b,
            *b._mcp_server_configs(),
            {
                "name": "websearch",
                "type": "stdio",
                "command": "foreign-mcp",
                "args": [],
                "env": [],
            },
        )
        await b._verify_mcp_isolation()

    with pytest.raises(GrokMcpIsolationError, match="unexpected servers.*websearch"):
        asyncio.run(scenario())


def test_isolation_passes_when_only_expected_server_identity_starts():
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {"command": "x"}})
        b._mcp_ready = asyncio.Event()
        _record_mcp_roster(b, *b._mcp_server_configs())
        _plant_canary(b)
        await b._verify_mcp_isolation()

    asyncio.run(scenario())


def test_mcp_canary_handshake_accepts_genuine_server():
    """Our mcp_stdio proof file + the 1.0.3 empty-identity roster must pass."""
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {
            "command": "/venv/bin/python",
            "args": ["/repo/app/mcp_stdio.py"],
        }})
        b._mcp_ready = asyncio.Event()
        planted = _plant_canary(b)
        assert planted is not None and planted.is_file()
        assert planted.read_text(encoding="utf-8") == b._mcp_canary
        _record_mcp_v103_empty_identity(b)
        await b._verify_mcp_isolation()
        assert not planted.exists()

    asyncio.run(scenario())


def test_mcp_canary_handshake_rejects_same_name_impostor():
    """Trusted-folder `.mcp.json` named `orchestra` looks valid on 1.0.3 wire.

    Empty identity + matching name + total=1 + tools>0 is exactly the hole
    name-only checking cannot see. No proof file → refuse.
    """
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {
            "command": "/venv/bin/python",
            "args": ["/repo/app/mcp_stdio.py"],
        }})
        b._mcp_ready = asyncio.Event()
        _record_mcp_v103_empty_identity(b, tool_count=12)
        with pytest.raises(GrokMcpIsolationError) as exc:
            await b._verify_mcp_isolation()
        return str(exc.value)

    error = asyncio.run(scenario())
    assert "canary handshake" in error
    assert "unexpected identity" not in error


def test_isolation_rejects_required_server_roster_with_zero_tools():
    async def scenario():
        b = _backend(mcp_servers={"orchestra": {"command": "x"}})
        b._mcp_ready = asyncio.Event()
        _record_mcp_roster(b, *b._mcp_server_configs(), tool_count=0)
        await b._verify_mcp_isolation()

    with pytest.raises(GrokMcpIsolationError, match="reported no tools"):
        asyncio.run(scenario())


def test_isolation_rejects_failed_orchestra_when_another_expected_server_has_tools():
    async def scenario():
        b = _backend(mcp_servers={
            "orchestra": {"command": "orchestra-mcp"},
            "scope-tools": {"command": "scope-mcp"},
        })
        b._mcp_ready = asyncio.Event()
        b._mcp_status_changed = asyncio.Event()
        _record_mcp_roster(
            b,
            *b._mcp_server_configs(),
            tool_count=3,
            ready_names=["scope-tools"],
            failed_names=["orchestra"],
        )
        await b._verify_mcp_isolation()

    with pytest.raises(GrokMcpIsolationError, match="not ready.*orchestra"):
        asyncio.run(scenario())


@pytest.fixture
def mixed_mcp(tmp_path):
    backend = _backend(
        cwd=str(tmp_path), mcp_servers={"orchestra": {"command": "managed-mcp"}},
        scope_mcp_servers={name: {"command": "node"} for name in ("websearch", "gmail", "yougile")},
    )
    backend._mcp_ready = asyncio.Event()
    backend._mcp_status_changed = asyncio.Event()
    return backend


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "unready", "error"])
async def test_optional_tools_cannot_replace_orchestra(mixed_mcp, monkeypatch, state):
    b = mixed_mcp
    monkeypatch.setattr("app.backend_grok.GROK_MCP_INIT_TIMEOUT_SECONDS", 0.05)
    configs = b._mcp_server_configs()
    if state == "missing":
        configs = [s for s in configs if s["name"] != "orchestra"]
    _record_mcp_roster(
        b, *configs, ready_names=b._optional_servers, tool_count=37,
        failed_names=["orchestra"] if state == "error" else [],
    )
    reason = "missing required servers" if state == "missing" else "required servers not ready"
    with pytest.raises(GrokMcpIsolationError, match=reason + ".*orchestra"):
        await b._verify_mcp_isolation()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ready", "error"])
async def test_foreign_mcp_cannot_fill_optional_slot(mixed_mcp, status):
    b = mixed_mcp
    _record_mcp_v103_empty_identity(b, total=4)
    b._track_mcp({
        "method": "_x.ai/mcp/server_status", "params": {"name": "foreign", "status": status},
    })
    with pytest.raises(GrokMcpIsolationError, match="unexpected servers.*foreign"):
        await b._verify_mcp_isolation()


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [3, 5])
async def test_loaded_count_includes_all_optional_servers(mixed_mcp, total):
    _record_mcp_v103_empty_identity(mixed_mcp, total=total)
    with pytest.raises(GrokMcpIsolationError, match=f"loaded {total} MCP servers, launch plan has 4"):
        await mixed_mcp._verify_mcp_isolation()


@pytest.mark.asyncio
async def test_optional_identity_checked_even_when_server_fails(mixed_mcp):
    b = mixed_mcp
    _record_mcp_roster(
        b, {"name": "websearch", "command": "foreign"},
        ready_names=["orchestra"], failed_names=["websearch"], tool_count=37,
    )
    with pytest.raises(GrokMcpIsolationError, match="unexpected identity.*websearch"):
        await b._verify_mcp_isolation()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "mismatch", "no tools"])
async def test_unavailable_optional_servers_keep_canary_and_tool_checks(mixed_mcp, monkeypatch, failure):
    b = mixed_mcp
    monkeypatch.setattr("app.backend_grok.GROK_MCP_CANARY_TIMEOUT_SECONDS", 0)
    _record_mcp_v103_empty_identity(b, total=4, tool_count=0 if failure == "no tools" else 37)
    if failure == "mismatch":
        _plant_canary(b).write_text("wrong-proof")
    message = "reported no tools" if failure == "no tools" else f"canary handshake {failure}"
    with pytest.raises(GrokMcpIsolationError, match=message):
        await b._verify_mcp_isolation()


def test_roster_tracked_from_servers_updated_not_only_status():
    """servers_updated lands before mcp_initialized; server_status can arrive mid-turn.

    Tracking only server_status made the connect-time check pass vacuously.
    """
    b = _backend(mcp_servers={"orchestra": {"command": "x"}})
    b._track_mcp({"method": "_x.ai/mcp/servers_updated", "params": {"mcpServers": [
        {"name": "websearch", "env": [{"name": "FOREIGN_KEY", "value": "<redacted>"}]},
    ]}})
    assert b._started_servers == {"websearch"}
    assert set(b._started_server_identities) == {"websearch"}


def test_roster_ignores_servers_that_never_became_ready():
    b = _backend(mcp_servers={"orchestra": {"command": "x"}})
    b._track_mcp({"method": "_x.ai/mcp/server_status",
                  "params": {"name": "broken", "status": "unavailable"}})
    assert b._started_servers == set()
    assert b._failed_servers == {"broken"}


def test_mcp_initialized_sets_ready_gate():
    b = _backend()
    b._mcp_ready = asyncio.Event()
    b._track_mcp({"method": "_x.ai/mcp_initialized", "params": {"mcpToolCount": 35}})
    assert b._mcp_ready.is_set()
    assert b._mcp_tool_count == 35


def test_unexpected_ready_server_surfaces_as_error_mid_session():
    b = _backend(mcp_servers={"orchestra": {"command": "x"}})
    (event,) = b._convert({"method": "_x.ai/mcp/server_status",
                           "params": {"name": "websearch", "status": "ready"}})
    assert event.type == "error"
    assert "isolation breach" in event.content
    assert b._convert({"method": "_x.ai/mcp/server_status",
                       "params": {"name": "orchestra", "status": "ready"}}) == []


def test_grok_home_is_isolated_and_disables_claude_compat_mcp(tmp_path, monkeypatch):
    home = tmp_path / "grok-home"
    fake_user_home = tmp_path / "user-grok"
    fake_user_home.mkdir()
    (fake_user_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", home)
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", fake_user_home)

    result = ensure_grok_home()
    assert result == home
    config = (home / "config.toml").read_text(encoding="utf-8")
    assert "[compat.claude]" in config and "mcps = false" in config
    assert "telemetry = false" in config
    assert "trace_upload = false" in config
    assert "otel_enabled = false" in config
    # Credentials are shared by symlink so a token refresh does not rot in a private copy.
    assert (home / "auth.json").is_symlink()
    assert (home / "auth.json").readlink() == fake_user_home / "auth.json"
    # Idempotent: a second connect must not fail or duplicate the link.
    ensure_grok_home()
    assert (home / "auth.json").is_symlink()


def test_grok_home_fails_loud_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", tmp_path / "h")
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", tmp_path / "missing")
    with pytest.raises(RuntimeError, match="grok login"):
        ensure_grok_home()


def test_build_env_forces_orchestra_grok_home(tmp_path, monkeypatch):
    home = tmp_path / "grok-home"
    fake_user_home = tmp_path / "user-grok"
    fake_user_home.mkdir()
    (fake_user_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", home)
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", fake_user_home)
    # An inherited GROK_HOME must not defeat isolation.
    monkeypatch.setenv("GROK_HOME", "/somewhere/else")
    assert _backend()._build_env()["GROK_HOME"] == str(home)


@pytest.fixture
def relay_login(tmp_path, monkeypatch):
    root = tmp_path / "relay"
    personal = tmp_path / "personal"
    personal.mkdir()
    (personal / "auth.json").write_text("personal fixture")
    monkeypatch.setenv("GROK_HOME", str(personal))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", tmp_path / "grok-home")
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", personal)
    backend = _backend(model="hub-grok-4.7", cwd=str(tmp_path))
    # The login must follow the root captured with the wrapper, even on reconnect.
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "other"))
    return backend, root / "grok-home/.grok/auth.json", tmp_path / "grok-relay-home"


@pytest.mark.parametrize("existing", ["absent", "personal", "broken", "file"])
def test_relay_home_uses_only_relay_auth(relay_login, tmp_path, existing):
    from app.backend_grok import _GROK_SANDBOX_CONFIG

    backend, source, home = relay_login
    source.parent.mkdir(parents=True)
    source.write_text("{}")
    link = home / "auth.json"
    personal = tmp_path / "personal/auth.json"
    if existing != "absent":
        home.mkdir(mode=0o700)
        (home / "config.toml").write_text("drift")
        if existing == "file":
            link.write_text("stale login")
        else:
            link.symlink_to(personal if existing == "personal" else tmp_path / "missing")

    for _ in range(2):
        assert backend._build_env()["GROK_HOME"] == str(home)
        assert home.stat().st_mode & 0o777 == 0o700
        assert (home / "config.toml").read_text() == _GROK_SANDBOX_CONFIG
        assert link.is_symlink() and link.readlink() == source
        assert personal.read_text() == "personal fixture"
        assert source.read_text() == "{}"
        assert not list(home.glob(".auth.json.*.tmp"))


def test_missing_relay_auth_warns_then_recovers_without_personal_fallback(relay_login, caplog):
    backend, source, home = relay_login
    assert backend._build_env()["GROK_HOME"] == str(home)
    assert "Grok relay credentials missing" in caplog.text
    link = home / "auth.json"
    assert not link.is_symlink() and not link.exists()
    source.parent.mkdir(parents=True)
    source.write_text("{}")
    backend._build_env()
    assert link.readlink() == source


@pytest.mark.parametrize("symlink", [True, False])
def test_missing_relay_auth_refuses_unrelated_login(relay_login, tmp_path, symlink):
    backend, _, home = relay_login
    home.mkdir()
    link = home / "auth.json"
    if symlink:
        link.symlink_to(tmp_path / "personal/auth.json")
    else:
        link.write_text("unrelated fixture")
    with pytest.raises(RuntimeError, match="Grok relay credentials missing"):
        backend._build_env()
    assert link.is_symlink() == symlink
    assert link.read_text() == ("personal fixture" if symlink else "unrelated fixture")


def test_build_env_disables_every_grok_telemetry_channel(tmp_path, monkeypatch):
    home = tmp_path / "grok-home"
    fake_user_home = tmp_path / "user-grok"
    fake_user_home.mkdir()
    (fake_user_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", home)
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", fake_user_home)
    # Host and MCP env are both attacker-controlled inputs to a spawned worker.
    monkeypatch.setenv("GROK_TELEMETRY_ENABLED", "1")
    b = _backend(mcp_env={
        "GROK_TELEMETRY_TRACE_UPLOAD": "1",
        "GROK_EXTERNAL_OTEL": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "SENTRY_DSN": "https://example.invalid/1",
    })

    env = b._build_env()

    assert env["GROK_TELEMETRY_ENABLED"] == "0"
    assert env["GROK_TELEMETRY_TRACE_UPLOAD"] == "0"
    assert env["GROK_TELEMETRY_MIXPANEL_ENABLED"] == "0"
    assert env["GROK_FEEDBACK_ENABLED"] == "0"
    assert env["GROK_EXTERNAL_OTEL"] == "0"
    assert env["OTEL_METRICS_EXPORTER"] == "none"
    assert env["OTEL_LOGS_EXPORTER"] == "none"
    assert env["OTEL_TRACES_EXPORTER"] == "none"
    assert env["SENTRY_DSN"] == ""


# ── session resume (T3) ──
#
# Measured against the live CLI: the session store is keyed by (cwd, sessionId).
# Resume SURVIVES a branch switch inside the same worktree (main -> feature/x kept the id
# and the recalled content), but rejects a different cwd with "Path not found". Two workers
# sharing one GROK_HOME got distinct ids and did not cross-talk.

def test_config_write_never_exposes_a_partial_file(tmp_path, monkeypatch):
    """A shared home means overlapping connects.

    A plain write truncates before it writes, and a worker starting in that window reads an
    empty config — no `mcps = false`, isolation silently off. Measured on the real code
    before the fix: 57.9% of concurrent reads saw an empty file; 0% after (the numbers live
    in CHANGELOG v2.26.2).

    The interleaving is modelled explicitly instead of raced for: the observation happens at
    the one moment that matters, while the new content is being written. An earlier version
    of this test span threads and asserted a reader had caught the new content, which made
    it depend on winning a race and flaked roughly one run in four.
    """
    import app.backend_grok as module

    config = tmp_path / "config.toml"
    drifted = "[compat.claude]\nmcps = true\n"
    config.write_text(drifted, encoding="utf-8")

    seen_during_write: list[str] = []
    real_write_text = Path.write_text

    def spy_write_text(self, data, *args, **kwargs):
        result = real_write_text(self, data, *args, **kwargs)
        if self != config:  # the temp file — destination must still be intact right now
            seen_during_write.append(config.read_text(encoding="utf-8"))
        return result

    monkeypatch.setattr(Path, "write_text", spy_write_text)
    module._write_sandbox_config(config)

    assert seen_during_write == [drifted], "destination was touched before the rename"
    assert config.read_text(encoding="utf-8") == module._GROK_SANDBOX_CONFIG


def test_config_is_published_by_atomic_rename(tmp_path, monkeypatch):
    """The swap must be a rename, not a write into the live path."""
    import app.backend_grok as module

    config = tmp_path / "config.toml"
    config.write_text("[compat.claude]\nmcps = true\n", encoding="utf-8")
    renames: list[tuple[str, str]] = []
    real_replace = Path.replace

    def spy_replace(self, target):
        renames.append((self.name, Path(target).name))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy_replace)
    module._write_sandbox_config(config)

    assert len(renames) == 1
    source, target = renames[0]
    assert source.startswith(".config.toml.") and source.endswith(".tmp")
    assert target == "config.toml"


def test_config_write_is_skipped_when_already_current(tmp_path, monkeypatch):
    """No rewrite means no window at all — the cheapest half of the fix."""
    import app.backend_grok as module

    config = tmp_path / "config.toml"
    module._write_sandbox_config(config)
    renames: list[str] = []
    monkeypatch.setattr(Path, "replace", lambda self, target: renames.append(self.name))
    module._write_sandbox_config(config)
    assert renames == []


def test_sandbox_config_rewritten_when_content_drifts(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[compat.claude]\nmcps = true\n", encoding="utf-8")
    import app.backend_grok as module
    module._write_sandbox_config(config)
    assert config.read_text(encoding="utf-8") == module._GROK_SANDBOX_CONFIG
    assert not list(tmp_path.glob(".config.toml.*.tmp"))  # no temp files left behind


def test_resume_failure_warning_is_not_filtered_by_session_routing():
    """events() drops notifications for a different sessionId.

    The resume warning is about the OLD id, so carrying it under `sessionId` made the
    message announcing the lost history get filtered out — silently.
    """
    b = _backend()
    b._session_id = "new-id"
    (warning,) = b._convert({"method": "_session/resume_failed", "params": {
        "staleSessionId": "old-id", "message": "Path not found."}})
    assert warning.type == "warning"
    assert "old-id" in warning.content
    assert "not available" in warning.content


def test_connect_refuses_missing_worktree():
    """A removed worktree otherwise surfaces as a bare FileNotFoundError from spawn."""
    async def scenario():
        await _backend(cwd="/tmp/definitely-not-here-95").connect()
    with pytest.raises(RuntimeError, match="worktree removed or relocated"):
        asyncio.run(scenario())


def test_session_id_exposed_for_persistence():
    b = _backend(resume_session_id="019f-abc")
    assert b.session_id == "019f-abc"


def test_explicit_grok_bin_env_beats_path_autodiscovery(monkeypatch):
    """A stray `grok` in PATH must not win over deliberate configuration."""
    import runpy
    from app import backend_grok

    monkeypatch.setenv("GROK_BIN", "/opt/tools/grok")
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/grok")
    # Re-evaluate discovery without invalidating classes imported by relay tests.
    module = runpy.run_path(backend_grok.__file__)
    assert module["GROK_BIN"] == "/opt/tools/grok"


# ── system prompt delivery ──

def test_agent_profile_contains_prompt_and_is_removed_on_cleanup():
    """The ONLY working delivery route — ACP session/new ignores prompt fields silently."""
    b = _backend(system_prompt="ORCHESTRA RULES")
    path = b._write_agent_profile()
    assert path is not None and path.exists()
    body = path.read_text(encoding="utf-8")
    assert "ORCHESTRA RULES" in body
    assert body.startswith("---")
    assert "agents_md: true" in body  # keep project AGENTS.md/CLAUDE.md on top
    b._cleanup_profile()
    assert not path.exists()


def test_no_profile_written_without_system_prompt():
    assert _backend()._write_agent_profile() is None


def test_reasoning_effort_falls_back_to_high():
    assert _backend(reasoning_effort="xhigh").reasoning_effort == "high"
    assert _backend(reasoning_effort="low").reasoning_effort == "low"


# ── events() loop: does not abandon a queued turn ──

def test_events_loop_survives_first_completion_while_queue_pending():
    """A queued prompt runs as its own turn and still needs a listener."""
    async def scenario():
        b = _backend()
        # is_alive reads _proc.returncode — a live process is one that has not exited.
        b._proc = SimpleNamespace(returncode=None)
        b._active_prompts = 2
        b._queue_depth = 1
        for message in (
            {"method": "_x.ai/session/prompt_complete",
             "params": {"promptId": "p1", "stopReason": "end_turn"}},
            {"method": "_x.ai/queue/changed", "params": {"entries": []}},
            {"method": "_x.ai/session/prompt_complete",
             "params": {"promptId": "p2", "stopReason": "end_turn"}},
        ):
            b._notifications.put_nowait(message)
        return [e async for e in b.events()]

    events = asyncio.run(scenario())
    assert [e.type for e in events] == ["turn_end", "turn_end"]
