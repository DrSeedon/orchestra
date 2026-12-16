"""Offline cross-provider contracts for attributable measurements."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from claude_agent_sdk import ResultMessage

from app import acp_mux, db
from app.backend_claude import ClaudeBackend
from app.backend_codex import CodexBackend, _CompactOperation
from app.backend_grok import GrokBackend
from app.backend_harness import HarnessBackend
from app.backend_hub import HubBackend
from app.backend_opencode import OpenCodeBackend
from app.session import AgentSession
from app.usage_analytics import _model_speed_analytics
from tests.test_antigravity_turn_health import backend_factory, ending, offline_acp, result, turn
from tests.test_backend_opencode import _FakeProcess
from tests.test_claude_isolated_profiles import PROFILE, PROFILE_OPUS, iso
from tests.test_openrouter_usage import _record


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "accounting.db")
    db.init_db()
    s = AgentSession(id="accounting", name="accounting", scope="/scope", cwd=str(tmp_path),
                     model="claude-opus-5-5[1m]", backend_type="claude")
    db.save_session(s._to_db_dict())
    s._spawn_bg = lambda coro: coro.close()
    s._log = lambda *a, **kw: None
    s._persist = lambda: None
    s._hibernate.schedule = lambda: None
    s._submit_db_write = lambda operation, *a, **kw: operation(*a, **kw)
    return s


def claude_result(key, api=1, wall=100, total=0, sid="native", error=False, output=1000):
    return ResultMessage(
        subtype="result", duration_ms=wall, duration_api_ms=api, is_error=error, num_turns=1,
        session_id=sid, stop_reason="end_turn", uuid=str(key), total_cost_usd=total,
        usage=dict(input_tokens=10000, cache_read_input_tokens=10000,
                   cache_creation_input_tokens=0, output_tokens=output),
    )


def test_claude_process_clock_and_independent_prices_reach_sql_and_speed(session):
    backend = ClaudeBackend(session.model, session.cwd)
    for i, (wall, api, cost) in enumerate([(1057, 1025, .5), (86, 1098, .8), (16, 1112, 1.1)]):
        event, = backend._convert(claude_result(i, api * 1000, wall * 1000, cost))
        session._turns.handle_turn_end(event)
    assert session.cost_usd_cached == pytest.approx(.186)
    assert session.cost_usd == pytest.approx(1.1)
    assert session._last_context["cache_hit"] == 50
    with db._conn() as conn:
        rows = conn.execute("SELECT * FROM turn_usage ORDER BY id").fetchall()
        assert [r["cost_usd"] for r in rows] == pytest.approx([.5, .3, .3])
        assert [r["output_tokens"] for r in rows] == [1000] * 3
        assert [r["provider_api_duration_ms"] for r in rows] == [1025000, 1098000, 1112000]
        assert [r["api_duration_ms"] for r in rows] == [1025000, 73000, 14000]
        assert all(r["api_duration_ms"] <= r["turn_duration_ms"] for r in rows)
        speed, = _model_speed_analytics(conn, days=1, now=datetime.now(timezone.utc))["current"]["last_hour"]
        assert speed["samples"] == 3 and speed["median_tokens_per_second"] == 13.7


def test_claude_clock_gaps_error_replay_reset_and_same_id_resume(tmp_path):
    backend = ClaudeBackend("claude-opus-5-5[1m]", str(tmp_path), resume_session_id="native")
    for i, (clock, expected) in enumerate([
        (20, 20), (23, 3), (33, 10), (None, None), (43, None), (50, 7), (4, 4), (0, 0), (0, 0),
    ]):
        event, = backend._convert(claude_result(i, clock, error=i == 1, output=100-i))
        assert event.metadata["api_duration_ms"] == expected
        assert event.metadata["output_tokens"] == 100-i
        assert event.metadata["duration_basis"] == ("api" if expected else "turn")
        assert not backend._convert(claude_result(i, 999))
    assert backend._convert(claude_result("a", 9))[0].metadata["api_duration_ms"] == 9
    assert backend._convert(claude_result("b", 14, sid="new"))[0].metadata["api_duration_ms"] == 14
    backend._reset_result_clock()
    assert backend._convert(claude_result("c", 30, sid="new"))[0].metadata["api_duration_ms"] == 30


def test_claude_missing_cost_reconciles_session_without_charging_later_turn(session):
    backend = ClaudeBackend(session.model, session.cwd)
    for i, total in enumerate([1.1, None, 1.3, 1.4, 0, 1.5]):
        event, = backend._convert(claude_result(i, total=total))
        session._turns.handle_turn_end(event)
        if i == 1:
            assert session._last_cost == 1.1
    assert session.cost_usd == pytest.approx(1.5)
    assert session.cost_usd_cached == pytest.approx(6 * .062)
    event, = backend._convert(claude_result("fresh", total=0, sid="new"))
    session._turns.handle_turn_end(event)
    with db._conn() as conn:
        rows = conn.execute("SELECT cost_usd FROM turn_usage ORDER BY id").fetchall()
    assert [r[0] for r in rows] == [1.1, None, None, pytest.approx(.1), None, None, 0]


@pytest.mark.parametrize("model", ["claude-opus-5-5[1m]", "hub-claude-opus-5-5",
                                    "hub-claude-sonnet-5-5", "hub-claude-haiku-5-5"])
def test_claude_options_and_catalog_pricing(model, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    backend = ClaudeBackend(model, str(tmp_path))
    assert backend._make_client().options.max_turns == 400
    assert backend.model == model.removeprefix("hub-")
    from app.models import resolve_model
    local = ClaudeBackend(resolve_model(backend.model), str(tmp_path))
    amount = backend._convert(claude_result(1))[0].metadata["cost_usd_cached"]
    assert amount > 0 and amount == local._convert(claude_result(1))[0].metadata["cost_usd_cached"]


def test_isolated_claude_uses_catalog_price(iso):
    iso.write({PROFILE: iso.cfg()})
    backend = ClaudeBackend(PROFILE_OPUS, str(iso.root))
    assert backend._price_model(backend.model) == PROFILE_OPUS
    assert backend._convert(claude_result(1))[0].metadata["cost_usd_cached"] == pytest.approx(.062)


def test_codex_partial_snapshots_and_stream_precedence(tmp_path):
    backend = CodexBackend("gpt-5.6-sol", str(tmp_path))
    backend._last_accounted_totals = {"input_tokens": 400, "output_tokens": 100}
    for partial in (None, {}, {"inputTokens": 1}, {"outputTokens": 4}):
        backend._record_total(partial)
    backend._begin_turn_accounting()
    backend._record_token_usage({"tokenUsage": {"total": {"inputTokens": 500, "outputTokens": 120}}})
    backend._record_token_usage({"tokenUsage": {"total": {"inputTokens": 600}}})
    event = backend._turn_completed({"id": "turn", "status": "completed",
                                     "usage": {"input_tokens": 700, "output_tokens": 150}})[-1]
    assert event.metadata["output_tokens"] == 20
    assert event.metadata["input_tokens"] == 100


@pytest.mark.parametrize("attached,api", [(True, None), (False, None), (True, 123), (False, 123)])
def test_codex_unclosed_tool_and_attach_keep_only_reliable_speed(tmp_path, attached, api):
    backend = CodexBackend("gpt-5.6-sol", str(tmp_path))
    backend._active_turn_started_monotonic = 0
    backend._timing_reattached = attached
    backend._tool_item_intervals.extend([(1, 5), (3, 7)])
    backend._tool_item_started_monotonic["open"] = 1
    meta = backend._finish_turn_timing(api)
    assert meta["tool_duration_sum_ms"] == 8000 and meta["tool_union_duration_ms"] == 6000
    assert meta["tool_intervals_missing"] == 1
    assert meta["provider_api_duration_ms"] == meta["api_duration_ms"] == api
    assert meta["duration_basis"] == ("api" if api else "incomplete")
    assert (meta["turn_duration_ms"] is None) == attached


@pytest.mark.asyncio
async def test_hub_reattach_does_not_time_only_the_tail(tmp_path, monkeypatch):
    from app import hub_workspace
    backend = HubBackend("hub-gpt-6.2-sol", str(tmp_path), resume_session_id="test")
    backend._ssh = object()
    backend._turn_active = True
    backend._reattach_context = {"run_id": "test"}

    async def replay(ctx):
        backend._usage_runs = [ctx]
        backend._usage_thread_id = "thread"
        from app.events import AgentEvent
        yield AgentEvent("text", "replay")

    backend._run_reattached_turn = replay
    monkeypatch.setattr(hub_workspace, "read_hub_turn_usage",
                        AsyncMock(return_value={"input_tokens": 100, "output_tokens": 1000}))
    event, = [e async for e in backend.events() if e.type == "turn_end"]
    assert event.metadata["output_tokens"] == 1000
    assert event.metadata["duration_basis"] == "incomplete" and event.metadata["turn_duration_ms"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [True, False])
async def test_acp_unmetered_step_retains_raw_reading_only(session, backend_factory, monkeypatch, initial):
    backend = backend_factory()
    session.backend_type = "antigravity"
    if not initial:
        await turn(backend, monkeypatch, result())
    await turn(backend, monkeypatch, {"stopReason": "end_turn"})
    events, _ = await turn(backend, monkeypatch, result(tokens=(150, 75, 30, 15)))
    event = ending(events)
    assert event.metadata["usage_scope"] == ("session" if initial else "interval")
    assert event.metadata["normalized_usage"]["unallocated"]["output_tokens"] == (30 if initial else 10)
    event.metadata.pop("profile_epoch", None)  # no background refresh in this persistence test
    session._turns.handle_turn_end(event)
    assert session.total_input_tokens == session.total_output_tokens == session.cost_usd == 0
    with db._conn() as conn:
        row = conn.execute("SELECT * FROM turn_usage").fetchone()
        assert row["output_tokens"] == 0 and row["cost_usd"] is None
    events, _ = await turn(backend, monkeypatch, result(tokens=(200, 80, 31, 16)))
    assert ending(events).metadata["output_tokens"] == 1


@pytest.mark.asyncio
async def test_acp_adjacent_fields_survive_partial_cost_and_token_gap(backend_factory, monkeypatch):
    backend = backend_factory()
    def cost(amount):
        return [{"sessionUpdate": "usage_update", "cost": {"amount": amount, "currency": "USD"}}]

    await turn(backend, monkeypatch, result(), rows=cost(1))
    events, _ = await turn(backend, monkeypatch, {"usage": {"input_tokens": 130}, "stopReason": "end_turn"})
    assert ending(events).metadata["input_tokens"] == 30
    events, _ = await turn(backend, monkeypatch, result(tokens=(150, 75, 30, 15)), rows=cost(1.3))
    meta = ending(events).metadata
    assert (meta["input_tokens"], meta["output_tokens"], meta["cache_read"]) == (20, 0, 0)
    assert meta["cost_unaccounted"] and not meta["normalized_usage"]["output_complete"]
    events, _ = await turn(backend, monkeypatch, {"stopReason": "end_turn"}, rows=[
        {"sessionUpdate": "usage_update", "usage": {"input_tokens": 160, "output_tokens": 32}},
        {"sessionUpdate": "usage_update", "usage": {"cache_read_tokens": 80}}, *cost(1.4),
    ])
    meta = ending(events).metadata
    assert (meta["input_tokens"], meta["output_tokens"], meta["cache_read"]) == (10, 2, 5)
    assert meta["cost_usd"] == pytest.approx(.1)


def test_mux_rebases_each_missing_counter_and_cost():
    owner = SimpleNamespace(usage_totals={"s": dict(input_tokens=100, output_tokens=50, cache_read_tokens=20)},
                            cost_totals={"s": 1})
    state = SimpleNamespace(owner=owner, session_id="s", reported_usage={}, reported_cost=None)
    def account(cost, **usage):
        state.reported_cost = cost
        return acp_mux._compute_accounting(state, {"usage": usage})["reported"]
    assert account(None, input_tokens=130) == {"input_tokens": 30}
    assert account(1.3, input_tokens=150, output_tokens=80, cache_read_tokens=40) == {"input_tokens": 20}
    assert account(1.4, input_tokens=160, output_tokens=90, cache_read_tokens=45) == dict(
        input_tokens=10, output_tokens=10, cache_read_tokens=5, cost_usd=.1)
    assert account(None) == account(2, input_tokens=200, output_tokens=100) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("times,expected", [([100000], 100000), ([90000, 10000], 100000),
                                            ([90000, None], None), ([None], None)])
async def test_acp_replay_needs_all_step_times(backend_factory, times, expected):
    backend = backend_factory()
    backend._turn_started_monotonic = None
    for elapsed in times:
        backend._mux_reported({"timing": {"turn_duration_ms": elapsed},
                               "accounting": {"input_tokens": 40, "output_tokens": 100,
                                              "accuracy": "reported"}})
    meta = backend._end(ok=True, terminal={}).metadata
    assert meta["output_tokens"] == 100 * len(times)
    assert meta["turn_duration_ms"] == expected
    assert meta["duration_basis"] == ("turn" if expected else "incomplete")


def test_grok_usage_fragments_and_late_completion_do_not_shift(tmp_path, monkeypatch):
    backend = GrokBackend("grok-4.5", str(tmp_path))
    backend._session_id = "s"
    backend._active_prompts = 3
    backend._prompt_starts = [1., 2., 2.]
    monkeypatch.setattr("app.backend_grok.time", SimpleNamespace(monotonic=lambda: 3.))
    backend._turn_completed({"promptId": "p", "usage": dict(inputTokens=1000, cachedReadTokens=400,
                                                           reasoningTokens=90, costUsdTicks=10000000)})
    event, = backend._finish_prompt("p", "end_turn", {"usage": {"outputTokens": 100}})
    meta = event.metadata
    assert (meta["turn_duration_ms"], meta["reasoning_tokens"], meta["output_tokens"]) == (2000, 90, 100)
    assert meta["event_id"] == "grok:s:p" and meta["cost_usd"] == pytest.approx(.001)
    backend._convert({"method": "_x.ai/session/prompt_complete", "params": {"promptId": "q"}})
    backend._turn_completed({"usage": {"outputTokens": 80}})
    assert not backend._convert({"method": "_prompt/result", "params": {"_meta": {"promptId": "q"}}})
    backend._turn_completed({"promptId": "q", "usage": {"outputTokens": 90}})
    event, = backend._finish_prompt("r", "end_turn")
    assert event.metadata["output_tokens"] == 0 and event.metadata["cost_usd"] is None
    backend._active_runner_turn_id = "runner"
    backend._tag_runner_terminal_events([event])
    assert event.metadata["event_id"] == "rt:runner:runner:turn_end"


def test_grok_exit_preserves_counters_and_zero_ticks(tmp_path):
    backend = GrokBackend("grok-4.5", str(tmp_path))
    backend._active_prompts = 1
    backend._turn_completed({"usage": dict(outputTokens=20, reasoningTokens=21, costUsdTicks=0)})
    event, = backend._convert({"method": "_process/exited", "params": {"returncode": 1}})
    assert event.metadata["event_id"] and event.metadata["cost_usd"] == 0
    assert event.metadata["reasoning_tokens"] is None and event.metadata["output_tokens"] == 20


@pytest.mark.parametrize("missing", ["completion_tokens", "cache", "time"])
def test_harness_coverage_is_independent(missing):
    backend = HarnessBackend("deepseek/deepseek-v4.1-flash", "/project")
    rounds = [_record("provider", str(i), 1000, .125, 3) for i in range(2)]
    for usage in rounds:
        usage["prompt_cache_hit_tokens"] = 5
    if missing == "time":
        rounds[1]["_provider_source_record"].pop("api_duration_ms")
    elif missing == "cache":
        rounds[1].pop("prompt_cache_hit_tokens")
    else:
        rounds[1].pop(missing)
        rounds[1].pop("completion_tokens_details")
    for usage in rounds:
        backend._accumulate(usage)
    meta = backend._turn_end(SimpleNamespace(round_usages=rounds, last_usage=rounds[-1]), True, "end_turn").metadata
    assert meta["output_tokens"] == (4 if missing == "completion_tokens" else 8)
    assert meta["normalized_usage"]["output_complete"] == (missing != "completion_tokens")
    assert meta["api_duration_ms"] == (None if missing == "time" else 2000)
    assert meta["reasoning_tokens"] == (None if missing == "completion_tokens" else 6)
    assert meta["cost_usd"] == .25


@pytest.mark.asyncio
async def test_harness_split_sse_usage():
    from app.harness.llm import OpenRouterClient
    data = (b'data: {"choices":[{"delta":{"content":"hi"}}],"usage":{"prompt_tokens":12}}\n\n'
            b'data: {"usage":{"completion_tokens":3,"cost":0}}\n\n'
            b'data: {"usage":{"completion_tokens":4}}\n\ndata: [DONE]\n\n')
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=data))) as http:
        client = OpenRouterClient(api_key="test", model="test:free", http=http)
        final = [event async for event in client.stream([{"role": "user", "content": "hi"}], [])][-1]
    assert final.usage["_provider_source_record"]["usage"] == dict(prompt_tokens=12, completion_tokens=4, cost=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_opencode_step_identity_cache_writes_and_missing_counters(tmp_path, monkeypatch, missing):
    tokens = dict(input=10, output=20, reasoning=0, cache={"read": 60, "write": 30})
    step = {"type": "step_finish", "part": {"id": "tool", "reason": "tool-calls", "tokens": tokens}}
    last = {"type": "step_finish", "part": {"id": "last", "reason": "stop", "tokens": {} if missing else tokens}}
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_FakeProcess([step, step, last])))
    backend = OpenCodeBackend("opencode/subq-savant-1.4-free", str(tmp_path))
    backend._connected, backend._binary = True, "offline"
    await backend.send("test")
    meta = [e async for e in backend.events()][-1].metadata
    assert meta["output_tokens"] == (20 if missing else 40)
    assert meta["reasoning_tokens"] == (None if missing else 0)
    assert meta["cache_hit"] == (None if missing else 60)
    assert meta["normalized_usage"]["output_complete"] is not missing


def test_speed_uses_dual_utc_bounds_and_independent_window_bases(session):
    now = datetime(2026, 1, 3, 12, tzinfo=timezone.utc)

    def put(key, ts, api=0, basis="model_estimate", **measurement):
        db.turn_usage_add(
            event_id=key, ts=ts, runtime="harness", session_id=session.id, model="model",
            input_tokens=1, output_tokens=100, cache_read_tokens=0, cache_create_tokens=0,
            ok=True, stop_reason="end_turn", cost_usd=0, api_duration_ms=api, turn_duration_ms=10000,
            duration_basis=basis, normalized_usage=measurement or None,
        )

    put("sqlite", "2026-01-02 13:15:00", accuracy="estimated")
    put("future", "2026-01-03T12:30Z")
    put("incomplete", now.isoformat(), 100, "incomplete")
    put("partial", now.isoformat(), output_complete=False)
    put("cache-only", "2026-01-04T00:30:00+13:00", 1000, "api", accuracy="unknown", output_complete=True)
    put("too-old", "2026-01-03T00:01:00+13:00")
    put("malformed", "2026-01-03T99:99")
    with db._conn() as conn:
        for days in (1, 7):
            speeds = _model_speed_analytics(conn, days=days, now=now)
            hour, = speeds["current"]["last_hour"]
            day, = speeds["current"]["last_day"]
            assert (hour["samples"], hour["duration_basis"], hour["median_tokens_per_second"]) == (1, "api", 100)
            assert (day["samples"], day["duration_basis"], day["median_tokens_per_second"]) == (2, "mixed", 55)
            assert day["estimated_output_samples"] == 1
            assert [p["duration_basis"] for p in speeds["series"]] == (
                ["turn", "api"] if days == 1 else ["turn", "turn", "api"])


def test_status_fallback_requires_real_turn_amount_and_deduplicates(session):
    from app.usage_analytics import build_usage_analytics
    with db._conn() as conn:
        for i, label in enumerate(["cost unaccounted", "$oops turn", "$0.00 turn", "$0.25 turn", "$99 turn"]):
            conn.execute("INSERT INTO logs(session_id, ts, type, content, event_id) VALUES (?,?,?,?,?)",
                         (session.id, datetime.now(timezone.utc).isoformat(), "status",
                          f"turn ended (end_turn, 1 turns, {label})", str(min(i, 3))))
    summary = build_usage_analytics(days=1)["summary"]
    assert summary["priced_turns"] == summary["unaccounted_turns"] == 2
    assert summary["observed_cost_usd"] == .25


@pytest.mark.parametrize("baseline,output", [(None, 0), ({}, 120), ({"input_tokens": 400, "output_tokens": 100}, 20)])
def test_codex_attachment_round_trip_preserves_unknown_and_snapshot(tmp_path, baseline, output):
    original = CodexBackend("gpt-5.6-sol", str(tmp_path))
    original._usage_baseline = baseline
    original._record_total({"inputTokens": 500, "outputTokens": 120, "reasoningOutputTokens": 25})
    recovered = CodexBackend(original.model, str(tmp_path))
    recovered._restore_turn_accounting(original._build_attachment_payload())
    meta = recovered._turn_completed({"id": "recovered", "status": "completed"})[-1].metadata
    assert meta["output_tokens"] == output and meta["duration_basis"] == "incomplete"
    assert bool(meta.get("cost_unaccounted")) == (baseline is None)


@pytest.mark.asyncio
async def test_last_only_compact_does_not_replace_accounting_baseline(tmp_path):
    backend = CodexBackend("gpt-5.6-sol", str(tmp_path))
    backend._thread_id = "thread"
    backend._record_total({"inputTokens": 400, "outputTokens": 100})
    op = _CompactOperation(1, "thread", asyncio.get_running_loop().create_future(),
                           backend._transport_generation, turn_id="compact", started=True)
    backend._compact_operation = op
    backend._route_notification({"method": "thread/tokenUsage/updated", "params": {
        "threadId": "thread", "turnId": "compact", "tokenUsage": {"last": {"totalTokens": 25}},
    }})
    assert op.context_tokens == 25
    backend._begin_turn_accounting()
    backend._record_total({"inputTokens": 500, "outputTokens": 120})
    assert backend._turn_completed({"id": "next", "status": "completed"})[-1].metadata["output_tokens"] == 20


@pytest.mark.asyncio
async def test_acp_first_measurement_without_cache_keeps_output(backend_factory, monkeypatch):
    backend = backend_factory()
    events, _ = await turn(backend, monkeypatch, {
        "stopReason": "end_turn", "usage": {"input_tokens": 30, "output_tokens": 7},
    })
    meta = ending(events).metadata
    assert meta["output_tokens"] == 7 and meta["normalized_usage"]["output_complete"]
    assert "usage_scope" not in meta
    assert meta["normalized_usage"]["cache_read_fraction"] is None


def test_identified_grok_fragments_are_owned_by_their_prompts(tmp_path):
    backend = GrokBackend("grok-4.5", str(tmp_path))
    backend._active_prompts = 2
    for key, value in [("p", 8), ("q", 4)]:
        backend._turn_completed({"promptId": key, "usage": {"outputTokens": value}})
    p, = backend._finish_prompt("p", "end_turn", {"usage": {"outputTokens": None}})
    q, = backend._finish_prompt("q", "end_turn")
    assert [event.metadata["output_tokens"] for event in (p, q)] == [8, 4]
    assert p.metadata["cost_usd"] is q.metadata["cost_usd"] is None


@pytest.mark.asyncio
async def test_release_clears_all_local_accounting_maps(tmp_path):
    from app.antigravity_acp import AcpProfile

    owner = AcpProfile(tmp_path)
    for i in range(100):
        sid = str(i)
        owner.sessions.add(sid)
        owner.accounting_gaps[sid] = {"tokens", "cost"}
        owner.usage_totals[sid] = {"input_tokens": 20}
        owner.cost_totals[sid] = .25
        await owner.release_session(sid)
        assert not owner.accounting_gaps and not owner.usage_totals and not owner.cost_totals


@pytest.mark.asyncio
async def test_grok_wall_starts_with_each_queued_submission(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    backend = GrokBackend("hub-grok-4.7", str(tmp_path))
    backend._session_id = "s"
    backend._proc = SimpleNamespace(returncode=None)
    backend._request = AsyncMock(return_value={})
    ticks = iter([10., 11., 12., 15.])
    monkeypatch.setattr("app.backend_grok.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    await backend.send("one")
    await backend.send("two")
    first, = backend._finish_prompt("a", "end_turn")
    second, = backend._finish_prompt("b", "end_turn")
    assert [first.metadata["turn_duration_ms"], second.metadata["turn_duration_ms"]] == [2000, 4000]
    await asyncio.sleep(0)
