"""Offline harness request, paging and cache telemetry contracts."""

from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.backend_harness import HarnessBackend, _cached_prompt_tokens
from app.harness.llm import LLMEvent
from app.harness.loop import AgentLoop, CONTEXT_GUARD_RATIO
from app.harness.mcp import MCPClient, _Server
from app.harness.sessions import validate_transcript
from app.session_turns import TurnManager


def server(client, name="source", tool="lookup"):
    srv = _Server(name, {})
    srv._alive = True
    srv.proc = SimpleNamespace(returncode=None)
    srv.tools = [{"name": tool}]
    client._register(srv)
    return srv


def call(name, **args):
    return {"id": "request", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


async def dispatch(loop, name, **args):
    events = [ev async for ev in loop._dispatch_tool(call(name, **args))]
    return events[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
@pytest.mark.parametrize("session_id", ["session-a", None])
async def test_mcp_archive_is_bounded_and_pageable_in_owner_scope(tmp_path, error, session_id):
    client = MCPClient()
    srv = server(client, tool="task_create")
    srv.call_tool = AsyncMock(return_value={
        "isError": error,
        "content": [{"text": "first " + "x" * 50_000}, {"text": "last"}],
    })
    loop = AgentLoop(None, client, str(tmp_path), [], [], 100_000, session_id=session_id)
    event = await dispatch(loop, "task_create")
    assert event.metadata["is_error"] is error
    assert len(event.content) < 13_000
    envelope = json.loads(event.content)
    assert envelope["read_with"].startswith("read_tool_result_page")
    assert envelope["preview"].startswith("[mcp error] first" if error else "first")
    assert envelope["preview"].endswith("last")
    page = dict(result_id=envelope["result_id"], cursor=envelope["total_chars"] - 8)
    other = AgentLoop(None, client, str(tmp_path), [], [], 100_000, session_id="session-b")
    assert "outside caller scope" in (await dispatch(other, "read_tool_result_page", **page)).content
    same = AgentLoop(None, client, str(tmp_path), [], [], 100_000, session_id=session_id)
    assert json.loads((await dispatch(same, "read_tool_result_page", **page)).content)["text"] == "xxx\nlast"
    await dispatch(loop, "task_create")
    assert srv.call_tool.await_count == (2 if error else 1)
    if error:
        assert "withdrawn" in json.loads(loop.history[-1]["content"])["preview"]


class Script:
    def __init__(self, *steps):
        self.steps = iter(steps)
        self.requests = []

    async def stream(self, messages, tools, abort):
        self.requests.append(deepcopy(messages))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        for i in step:
            yield LLMEvent("tool_call_done", tool_id=f"call-{i}", tool_name="lookup",
                           arguments=json.dumps({"key": i}))
        if not step:
            yield LLMEvent("text_delta", text="done")
        yield LLMEvent("final", finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("giant", [0, 3])
async def test_first_request_after_batch_keeps_small_results_and_giant_error(tmp_path, giant):
    client = MCPClient()
    values = ["one", "two", "three", "four"]
    values[giant] = 'bad input ' + 'Ж"\n' * 40_000
    srv = server(client)
    srv.call_tool = AsyncMock(side_effect=lambda name, args: {
        "isError": args["key"] == giant, "content": [{"text": values[args["key"]]}]})
    llm = Script(range(4), [])
    loop = AgentLoop(llm, client, str(tmp_path), [{"role": "assistant", "content": "old" * 240}],
                     [], 520, session_id="test")
    events = [ev async for ev in loop.run("work")]
    assert loop.ok
    request = llm.requests[1]
    validate_transcript(request)
    assert loop._estimate_messages(request) <= int(loop.max_context * CONTEXT_GUARD_RATIO)
    assert not any(m.get("content") == "old" * 240 for m in request)
    results = [m["content"] for m in request if m["role"] == "tool"]
    assert len(results) == 4
    for i, value in enumerate(values):
        if i != giant:
            assert results[i] == value
    envelope = json.loads(results[giant])
    assert envelope["preview"].startswith("[mcp error] bad input")
    error = next(ev for ev in events if ev.type == "tool_result" and ev.metadata["is_error"])
    assert envelope["result_id"] == json.loads(error.content)["result_id"]
    page = await dispatch(loop, "read_tool_result_page", result_id=envelope["result_id"],
                          cursor=30_000, limit=30)
    assert json.loads(page.content)["text"] == ("[mcp error] " + values[giant])[30_000:30_030]


@pytest.mark.asyncio
async def test_overflow_retries_even_when_only_tool_body_can_shrink(tmp_path):
    client = MCPClient()
    server(client).call_tool = AsyncMock(return_value={"content": [{"text": "x" * 8_000}]})
    request = httpx.Request("POST", "https://example.invalid/")
    error = httpx.HTTPStatusError("overflow", request=request, response=httpx.Response(
        400, request=request, text="context_length_exceeded"))
    llm = Script([0], error, [])
    loop = AgentLoop(llm, client, str(tmp_path), [], [], 100_000, status_line=False)
    _ = [ev async for ev in loop.run("work")]
    assert loop.ok and len(llm.requests) == 3 and loop.history_rewritten
    assert llm.requests[1][-1]["content"] == "x" * 8_000
    shortened = llm.requests[2][-1]
    assert shortened["tool_call_id"] == "call-0"
    assert len(shortened["content"]) < 4000
    assert json.loads(shortened["content"])["result_id"]
    validate_transcript(loop.history)


def test_tiny_budget_keeps_status_stub_or_fails_without_losing_exchange(tmp_path):
    history = [{"role": "assistant", "content": None, "tool_calls": [call("bash")]},
               {"role": "tool", "tool_call_id": "request", "content": "exit_code=7\n" + "x" * 3000}]
    loop = AgentLoop(None, None, str(tmp_path), history, [], 10_000)
    budget = loop._estimate_messages([history[0], {**history[1], "content": "x" * 100}])
    assert loop._fit_context(token_budget=budget)
    assert "exit_code=7" in history[1]["content"]
    assert "read_tool_result_page" in history[1]["content"]
    assert "result_id" in history[1]["content"]
    previous = deepcopy(history)
    assert not loop._fit_context(token_budget=5)
    assert history == previous


@pytest.mark.asyncio
async def test_health_changes_are_tail_only_and_survive_new_turns(tmp_path, monkeypatch):
    client = MCPClient()
    assert client.capability_changes() == ""
    srv = server(client)
    assert client.capability_changes() == ""
    monkeypatch.setattr(_Server, "start", AsyncMock(side_effect=OSError("private detail")))
    await client.connect({"missing": {}, "other": {}})
    history = [{"role": "system", "content": "rules"}]
    llm = Script([0], [1], [2], [])
    async def lookup(name, args):
        srv._alive = args["key"] == 2
        return {"content": [{"text": "ok"}]}

    srv.call_tool = lookup
    # The second call exercises the real reconnect failure and backoff.
    srv.stop = AsyncMock()
    loop = AgentLoop(llm, client, str(tmp_path), history, [], 100_000, status_line=False)
    _ = [ev async for ev in loop.run("task")]
    assert loop.ok
    first, down, unchanged, _ = llm.requests
    startup = first[-1]["content"]
    assert startup.startswith("[CAPABILITY CHANGES]")
    assert "missing" in startup and "other" in startup and "source" not in startup
    assert "private detail" not in startup
    assert down[-1]["content"] == "[CAPABILITY CHANGES] MCP unavailable: source"
    assert unchanged[-1]["role"] == "tool"
    assert history[:len(down)] == down
    srv._alive = True
    later = Script([], [])
    for _ in range(2):
        turn = AgentLoop(later, client, str(tmp_path), history, [], 100_000)
        _ = [ev async for ev in turn.run("next")]
    assert later.requests[0][-1]["content"] == "[CAPABILITY CHANGES] MCP recovered: source"
    assert later.requests[1][-1]["content"] == "next"
    assert sum(str(m["content"]).startswith("[CAPABILITY CHANGES]") for m in history) == 3


@pytest.mark.parametrize("usage, expected", [
    ({}, None), ({"prompt_tokens_details": {}}, None),
    ({"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 77}, 0),
    ({"prompt_tokens_details": {"cached_tokens": None}, "prompt_cache_hit_tokens": 11}, 11),
    ({"prompt_tokens_details": {}, "prompt_cache_hit_tokens": 10}, 10),
    ({"prompt_cache_hit_tokens": 0}, 0), ({"prompt_cache_hit_tokens": "123"}, 123),
    ({"prompt_cache_hit_tokens": False}, None), ({"prompt_cache_hit_tokens": -1}, None),
    ({"prompt_cache_hit_tokens": "invalid"}, None),
])
def test_cache_counter_sources(usage, expected):
    assert _cached_prompt_tokens(usage) == expected


def terminal(*counters):
    backend = HarnessBackend("test/model:free", ".")
    rounds = [{"prompt_tokens": 50_000, "completion_tokens": 3,
               **({"prompt_cache_hit_tokens": n} if n is not None else {})} for n in counters]
    for usage in rounds:
        backend._accumulate(usage)
    return backend._turn_end(SimpleNamespace(round_usages=rounds, last_usage=rounds[-1]),
                             True, "end_turn")


def test_unknown_cache_round_keeps_legacy_counts_and_does_not_trigger_alarm():
    session = SimpleNamespace(name="test", model="test/model:free", backend_type="harness",
                              _turn_start=None, _log=Mock())
    manager = TurnManager(session)
    manager._cache_bust.observe = Mock(wraps=manager._cache_bust.observe)
    for count in (20_000, None, 20_000, 0):
        event = terminal(count)
        assert event.metadata["cache_read"] == (count or 0)
        assert event.metadata["normalized_usage"]["cache_read"] == count
        manager._observe_prefix_cache(event)
        assert manager._cache_bust.observe.call_args.kwargs["cache_read"] == count
    session._log.assert_called_once()
    assert json.loads(session._log.call_args.args[1])["curr_cache_read"] == 0
    partial = terminal(4_000, None).metadata
    assert (partial["input_tokens"], partial["cache_read"]) == (96_000, 4_000)
    assert partial["normalized_usage"]["cache_read"] is None and partial["cache_hit"] is None
    assert terminal(0).metadata["cache_hit"] == 0.0


def test_unknown_and_zero_survive_persistence_and_daily_analytics():
    from app import db
    from app.usage_analytics import daily_usage

    db.init_db()
    for count in (None, 0):
        meta = terminal(count).metadata
        assert db.turn_usage_add(
            event_id=meta["event_id"], session_id="test", runtime="harness", model="test/model:free",
            ok=True, stop_reason="end_turn", cost_usd=0, input_tokens=meta["input_tokens"],
            output_tokens=meta["output_tokens"], cache_read_tokens=meta["cache_read"],
            cache_create_tokens=0, normalized_usage=meta["normalized_usage"])
    summary, = daily_usage(1)[0]["normalized_usage"].values()
    assert summary["unknown_turns"] == summary["measured_turns"] == 1
    assert summary["cache_read_fraction"] is None
    assert summary["observed_totals"]["cache_read"] == 0


@pytest.mark.asyncio
async def test_small_preview_cap_keeps_error_status_and_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_OUTPUT_CAP", "64")
    client = MCPClient()
    server(client).call_tool = AsyncMock(return_value={
        "isError": True, "content": [{"text": "error: " + "x" * 10_000}]})
    loop = AgentLoop(None, client, str(tmp_path), [], [], 100_000)
    event = await dispatch(loop, "lookup")
    envelope = json.loads(event.content)
    assert event.metadata["is_error"]
    assert len(envelope["preview"]) <= 64
    assert envelope["read_with"] == "read_tool_result_page"
    page = await dispatch(loop, "read_tool_result_page", result_id=envelope["result_id"])
    assert json.loads(page.content)["text"] == "[mcp error] error: " + "x" * 10_000


@pytest.mark.asyncio
async def test_cache_completeness_resets_each_turn_in_same_backend(tmp_path):
    backend = HarnessBackend("free/auto:free", str(tmp_path))
    backend._store = SimpleNamespace(session_id="test", append_messages=AsyncMock())
    backend._mcp = MCPClient()
    counters = iter([None, 0, 40_000])

    async def stream(*args, **kwargs):
        count = next(counters)
        usage = {"prompt_tokens": 50_000, "completion_tokens": 100}
        if count is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": count}
        yield LLMEvent("text_delta", text="answer")
        yield LLMEvent("final", finish_reason="stop", usage=usage)

    backend._llm = SimpleNamespace(stream=stream)
    for expected in [None, 0, 40_000]:
        await backend.send("request")
        event = [e async for e in backend.events()][-1]
        assert event.metadata["ok"]
        assert event.metadata["normalized_usage"]["cache_read"] == expected
        assert event.metadata["input_tokens"] == 50_000 - (expected or 0)
