"""Offline V-1290 regressions using synthetic stream events and SQLite protobufs."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import antigravity_acp as acp
from app import backend_antigravity as agy
from app import provider_safety
from app.events import InjectedMessage, MessageProvenance
from app.usage_contract import KnownContext, UnknownContext


USER = MessageProvenance("user", ("owner",))
RETRY_ERROR = "API error (attempt 1): request failed: stream idle timeout (5m0s): context deadline exceeded"


@pytest_asyncio.fixture
async def offline_acp(tmp_path, monkeypatch):
    def unexpected_spawn(*args, **kwargs):
        pytest.fail("The scripted ACP peer must handle every subprocess request")

    monkeypatch.setattr(acp.AcpProfile, "start", AsyncMock())
    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", unexpected_spawn)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda _: None)
    monkeypatch.setattr(provider_safety, "get_antigravity_cooldown", lambda **_: None)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "0")
    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", tmp_path / "profile")
    try:
        yield
    finally:
        await acp.shutdown_profiles()


@pytest.fixture
def backend_factory(tmp_path, offline_acp):
    def build(*, resume=None, model="gemini-4-carbon-high"):
        return agy.AntigravityBackend(SimpleNamespace(
            model="antigravity/" + model, cwd=str(tmp_path), system_prompt="synthetic",
            mcp_servers={}, context_limit=1_000_000, resume_session_id=resume,
        ))

    return build


def text_update(text="answer", *, thinking=False):
    return {
        "sessionUpdate": "agent_thought_chunk" if thinking else "agent_message_chunk",
        "content": {"type": "text", "text": text},
    }


def result(*, reason="end_turn", tokens=(100, 50, 20, 10), turns=1, seconds=2.5):
    return {
        "stopReason": reason,
        "num_turns": turns,
        "duration_seconds": seconds,
        "usage": dict(zip(("input_tokens", "cache_read_tokens", "output_tokens",
                           "thinking_tokens"), tokens)),
    }


async def turn(backend, monkeypatch, terminal, *, rows=(), conversation="conversation-a", after_updates=None):
    calls = []

    async def request(owner, method, params, **kwargs):
        calls.append((method, params))
        if method in {"session/new", "session/resume"}:
            return {
                "sessionId": params.get("sessionId", conversation),
                "models": {"currentModelId": backend.model, "availableModels": [{"modelId": backend.model}]},
            }
        if method == "session/prompt":
            await kwargs["before_write"]()
            kwargs["on_written"]()
            for row in rows:
                owner.listeners[params["sessionId"]](row)
            if after_updates:
                after_updates()
            if isinstance(terminal, Exception):
                raise terminal
            return terminal
        pytest.fail(f"Unexpected ACP request {method}")

    await backend.connect()
    backend._owner.capabilities = {"sessionCapabilities": {"resume": {}}}
    monkeypatch.setattr(acp.AcpProfile, "request", request)
    await backend.send(InjectedMessage("synthetic prompt", USER, "synthetic-event"))
    events = await asyncio.wait_for(_collect_events(backend), timeout=3)
    await backend._task
    return events, calls


async def _collect_events(backend):
    return [event async for event in backend.events()]


def ending(events):
    ends = [event for event in events if event.type == "turn_end"]
    assert len(ends) == 1
    return ends[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    (), (text_update(),), (text_update("an"), text_update("swer")),
    (text_update("retry context", thinking=True), text_update()),
])
@pytest.mark.parametrize("notice", [
    "tool output", RETRY_ERROR,
])
async def test_successful_terminal_does_not_promote_diagnostic_text_to_turn_error(
    backend_factory, monkeypatch, rows, notice,
):
    diagnostic = {
        "sessionUpdate": "tool_call", "toolCallId": "diagnostic", "name": "read_file",
        "status": "completed", "rawOutput": notice,
    }
    events, calls = await turn(backend_factory(), monkeypatch, result(), rows=[diagnostic, *rows])
    end = ending(events)
    assert end.metadata["ok"] is True
    assert end.metadata["stop_reason"] == "end_turn"
    assert "model_error" not in end.metadata
    assert not any(event.type == "error" for event in events)
    assert [method for method, _ in calls].count("session/prompt") == 1


@pytest.mark.asyncio
async def test_replayed_sticky_error_does_not_poison_next_turn(backend_factory, monkeypatch):
    backend = backend_factory()
    for count in (1, 2):
        diagnostic = {
            "sessionUpdate": "tool_call", "toolCallId": "diagnostic", "name": "read_file",
            "status": "failed", "rawOutput": RETRY_ERROR,
        }
        events, calls = await turn(backend, monkeypatch, result(
            tokens=(100 * count, 50 * count, 20 * count, 10 * count),
            turns=count, seconds=2.5 * count,
        ), rows=[diagnostic, text_update()])
        assert ending(events).metadata["ok"] is True
        assert not any(event.type == "error" for event in events)
        assert [method for method, _ in calls] == (
            ["session/new", "session/prompt"] if count == 1 else ["session/prompt"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "max_turn_requests", "cancelled", "error"])
async def test_unrecovered_failure_after_prior_success_still_fails(backend_factory, monkeypatch, reason):
    backend = backend_factory()
    await turn(backend, monkeypatch, result())
    events, calls = await turn(backend, monkeypatch, result(reason=reason))
    end = ending(events)
    assert end.metadata["ok"] is False
    assert end.metadata["stop_reason"] == reason
    assert end.metadata["model_error"] == reason
    assert [method for method, _ in calls] == ["session/prompt"]
    # A failed terminal with unchanged totals must not charge the prior turn twice.
    assert end.metadata["input_tokens"] == 0
    assert end.metadata["cost_usd"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [
    (lambda: acp.AcpAccountDisabledError("ACP account disabled"), "credentials"),
    (lambda: acp.AcpRPCRejected(-32000), "protocol"),
    (lambda: acp.AcpQuotaCooldownError(message="ACP quota exhausted"), "antigravity_cooldown"),
])
@pytest.mark.parametrize("reply", ["answer", "partial"])
async def test_partial_or_completed_output_cannot_override_rpc_failure(
    backend_factory, monkeypatch, failure, reason, reply,
):
    events, calls = await turn(backend_factory(), monkeypatch, failure(), rows=[text_update(reply)])
    end = ending(events)
    assert end.metadata["ok"] is False
    assert end.metadata["model_error"] == reason
    assert end.metadata["assistant_text"] == reply
    assert sum(event.type == "error" for event in events) == 1
    assert [method for method, _ in calls].count("session/prompt") == 1


@pytest.mark.asyncio
async def test_tool_auth_failure_can_be_followed_by_successful_assistant_reply(backend_factory, monkeypatch):
    tool = {
        "sessionUpdate": "tool_call", "toolCallId": "read", "name": "read_file",
        "status": "failed", "rawOutput": "OAuth refused",
    }
    events, _ = await turn(backend_factory(), monkeypatch, result(), rows=[tool, text_update()])
    assert ending(events).metadata["ok"] is True
    assert ending(events).metadata["assistant_text"] == "answer"
    assert not any(event.type == "error" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [text_update("  ")], [text_update("thoughts", thinking=True)]])
async def test_non_assistant_output_does_not_recover_model_failure(backend_factory, monkeypatch, rows):
    events, _ = await turn(backend_factory(), monkeypatch, result(reason="refusal"), rows=rows)
    assert ending(events).metadata["stop_reason"] == "refusal"
    assert ending(events).metadata["ok"] is False


@pytest.mark.asyncio
async def test_output_without_terminal_is_still_protocol_failure(backend_factory, monkeypatch):
    events, _ = await turn(
        backend_factory(), monkeypatch, acp.AcpError("ACP transport EOF"), rows=[text_update()],
    )
    assert ending(events).metadata["ok"] is False
    assert ending(events).metadata["model_error"] == "protocol"
    assert sum(event.type == "error" for event in events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [
    {"error": {"message": "synthetic tool failure"}},
    {"error": "synthetic tool failure"},
    "synthetic tool failure",
])
async def test_tool_error_is_a_single_result_and_completed_turn_stays_ok(backend_factory, monkeypatch, output):
    tool = {
        "sessionUpdate": "tool_call", "toolCallId": "run", "name": "run_command", "status": "failed",
        "rawInput": {"CommandLine": "false"}, "rawOutput": output,
    }
    events, _ = await turn(backend_factory(), monkeypatch, result(), rows=[tool, tool])
    results = [event for event in events if event.type == "tool_result"]
    assert len(results) == 1
    assert results[0].metadata["is_error"] is True
    assert "synthetic tool failure" in results[0].content
    assert not any(event.type == "error" for event in events)
    assert ending(events).metadata["ok"] is True
    assert ending(events).metadata["stop_reason"] == "end_turn"


def varint(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def field(number, value):
    if isinstance(value, bytes):
        return varint(number * 8 + 2) + varint(len(value)) + value
    return varint(number * 8) + varint(value)


def metadata(used=183159, maximum=256000):
    window = (field(1, used) if used is not None else b"") + (field(4, maximum) if maximum is not None else b"")
    # Generation usage is different from occupied context; never sum these fields.
    usage = b"".join(field(key, value) for key, value in ((2, 999999), (3, 123), (5, 800000), (9, 100), (10, 23)))
    unknown = field(88, b"ignored") + varint(89 * 8 + 1) + b"12345678" + varint(90 * 8 + 5) + b"1234"
    return unknown + field(1, field(4, usage) + field(9, field(10, window)))


def write_metadata(backend, rows, *, conversation="conversation-a", wal=False):
    database = backend.home / ".gemini/antigravity-acp/conversations" / f"{conversation}.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB, size INTEGER)")
    connection.executemany("INSERT INTO gen_metadata VALUES (?, ?, ?)", [(idx, data, len(data)) for idx, data in rows])
    connection.commit()
    return connection, database


def test_latest_generation_context_overrides_aggregate_usage(backend_factory):
    backend = backend_factory()
    # Deliberately insert in non-idx order; latest generation beats aggregate usage.
    connection, _ = write_metadata(backend, [(9, metadata()), (1, metadata(42, 256000))])
    connection.close()
    context = agy._conversation_context(backend.home, "conversation-a", backend.context_limit)
    assert context == KnownContext(183159, 256000, 71)


@pytest.mark.asyncio
async def test_latest_acp_context_is_used_at_terminal(backend_factory, monkeypatch):
    backend = backend_factory()
    events, _ = await turn(backend, monkeypatch, result(), rows=[
        {"sessionUpdate": "usage_update", "used": 42, "size": 256000},
        {"sessionUpdate": "usage_update", "used": 183159, "size": 256000},
    ])
    end = ending(events)
    assert end.usage.current == KnownContext(183159, 256000, 71)
    assert end.usage.aggregate.input_tokens == 100
    assert end.usage.metadata()["max_tokens"] == 256000
    assert end.usage.metadata()["context_known"] is True


def test_metadata_reader_uses_read_only_uri_and_observes_wal(backend_factory, monkeypatch):
    backend = backend_factory()
    writer, database = write_metadata(backend, [(1, metadata())], wal=True)
    connect = sqlite3.connect
    opened = []

    def read_only(database_uri, **kwargs):
        opened.append((database_uri, kwargs))
        return connect(database_uri, **kwargs)

    monkeypatch.setattr(agy.sqlite3, "connect", read_only)
    try:
        before = database.read_bytes()
        assert agy._conversation_context(backend.home, "conversation-a", 1_000_000) == KnownContext(183159, 256000, 71)
        assert database.read_bytes() == before
        assert opened == [(database.resolve().as_uri() + "?mode=ro", {"uri": True, "timeout": 0.1})]
    finally:
        writer.close()


@pytest.mark.parametrize("used,maximum", [(0, 256000), (256000, 256000), (150000, 200000)])
def test_context_boundaries_use_cli_maximum(backend_factory, used, maximum):
    backend = backend_factory()
    connection, _ = write_metadata(backend, [(1, metadata(used, maximum))])
    connection.close()
    assert agy._conversation_context(backend.home, "conversation-a", 1_000_000) == KnownContext(used, maximum, int(used * 100 / maximum))


@pytest.mark.parametrize("payload", [
    b"", b"\x80", b"\x0a\x05x", b"\x00", b"\x0b", b"\x09xx", b"\x0dxx",
    b"\xff" * 11, field(1, 7), field(1, field(9, field(10, 3))),
    metadata(None, 256000), metadata(183159, None), metadata(1, 0), metadata(256001, 256000),
    b"x" * 1048577,
])
def test_corrupt_or_invalid_latest_metadata_is_unknown(backend_factory, payload):
    backend = backend_factory()
    connection, _ = write_metadata(backend, [(1, metadata()), (2, payload)])
    connection.close()
    context = agy._conversation_context(backend.home, "conversation-a", 1_000_000)
    # Never silently use the older valid row when the latest row is corrupt.
    assert isinstance(context, UnknownContext)


@pytest.mark.parametrize("case", ["missing", "empty", "missing-table", "corrupt-db", "text-blob"])
@pytest.mark.asyncio
async def test_missing_or_unreadable_metadata_never_breaks_turn(backend_factory, monkeypatch, case):
    backend = backend_factory()
    if case != "missing":
        connection, database = write_metadata(backend, [])
        if case == "missing-table":
            connection.execute("DROP TABLE gen_metadata")
        elif case == "text-blob":
            connection.execute("INSERT INTO gen_metadata VALUES (1, 'not bytes', 9)")
        connection.commit()
        connection.close()
        if case == "corrupt-db":
            database.write_bytes(b"invalid sqlite")
    events, _ = await turn(backend, monkeypatch, result())
    assert ending(events).metadata["ok"] is True
    assert isinstance(ending(events).usage.current, UnknownContext)
    assert not any(event.type == "error" for event in events)
    if case == "missing":
        assert not (backend.home / ".gemini/antigravity-acp/conversations").exists()


@pytest.mark.parametrize("conversation", [None, "../outside", "/absolute", "bad?mode=rw"])
def test_invalid_conversation_never_opens_a_database(backend_factory, monkeypatch, conversation):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid conversation attempted a database read")

    monkeypatch.setattr(agy.sqlite3, "connect", forbidden)
    assert isinstance(agy._conversation_context(backend_factory().home, conversation, 1000000), UnknownContext)


@pytest.mark.asyncio
async def test_multiturn_usage_is_delta_and_survives_backend_recreation(backend_factory, monkeypatch):
    backend = backend_factory()
    first, calls = await turn(backend, monkeypatch, result(tokens=(1000, 500, 100, 25), turns=3, seconds=5.25))
    assert [method for method, _ in calls] == ["session/new", "session/prompt"]
    assert ending(first).metadata["cost_usd"] == pytest.approx(.00305)
    backend = backend_factory(resume="conversation-a")
    second, calls = await turn(backend, monkeypatch, result(tokens=(1400, 800, 150, 40), turns=5, seconds=8))
    assert calls[0][0] == "session/prompt"
    assert calls[0][1]["sessionId"] == "conversation-a"
    end = ending(second)
    assert end.usage.aggregate.input_tokens == end.metadata["input_tokens"] == 400
    assert end.metadata["cached_input_tokens"] == end.metadata["cache_read"] == 300
    assert end.metadata["output_tokens"] == 50
    assert end.metadata["reasoning_tokens"] == 15
    assert end.metadata["num_turns"] == 2
    assert end.metadata["turn_duration_ms"] == 2750
    assert end.metadata["cost_usd"] == end.metadata["cost_usd_cached"] == pytest.approx(.00133)
    assert end.metadata["cost_is_delta"] is True
    assert end.metadata["cost_unaccounted"] is False
    assert backend._owner.usage_totals["conversation-a"] == {
        "input_tokens": 1400, "cache_read_tokens": 800, "output_tokens": 150,
        "thinking_tokens": 40, "num_turns": 5, "duration_seconds": 8,
    }
    third, _ = await turn(backend, monkeypatch, result(tokens=(1400, 800, 150, 40), turns=5, seconds=8))
    assert ending(third).metadata["cost_usd"] == 0
    assert ending(third).metadata["num_turns"] == 1
    assert ending(third).metadata["turn_duration_ms"] >= 1
    assert ending(third).metadata["event_id"] != end.metadata["event_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", ["conversation", "profile", "model", "counters", "single-counter"])
async def test_usage_baseline_resets_with_its_identity_or_counter_epoch(backend_factory, monkeypatch, reset):
    backend = backend_factory()
    await turn(backend, monkeypatch, result(tokens=(1000, 500, 100, 25), turns=3, seconds=5))
    owner = backend._owner
    next_result = result(tokens=(400, 300, 50, 15), turns=2, seconds=3)
    conversation = "conversation-a"
    if reset == "conversation":
        backend = backend_factory()
        conversation = "conversation-b"
    elif reset == "profile":
        monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", backend.home.with_name("second-profile"))
        backend = backend_factory()
    elif reset == "model":
        backend = backend_factory(model="gemini-4-argon-high")
        conversation = "conversation-b"
    elif reset == "single-counter":
        next_result = result(tokens=(1400, 300, 150, 40), turns=5, seconds=8)
    events, calls = await turn(backend, monkeypatch, next_result, conversation=conversation)
    end = ending(events)
    assert end.metadata["input_tokens"] == next_result["usage"]["input_tokens"]
    assert end.metadata["output_tokens"] == next_result["usage"]["output_tokens"]
    assert end.metadata["cache_read"] == next_result["usage"]["cache_read_tokens"]
    assert end.metadata["num_turns"] == next_result["num_turns"]
    assert end.metadata["turn_duration_ms"] == next_result["duration_seconds"] * 1000
    if reset in {"conversation", "model", "profile"}:
        assert [method for method, _ in calls] == ["session/new", "session/prompt"]
    if reset == "profile":
        assert backend._owner.epoch != owner.epoch
        assert owner.usage_totals["conversation-a"]["input_tokens"] == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, "invalid json", "[]",
    '{"model":"gemini-4-carbon-high","generation":"generation-a","conversation_id":"conversation-a"}'])
async def test_retired_conversation_state_is_ignored(backend_factory, monkeypatch, state):
    backend = backend_factory()
    backend.home.mkdir(parents=True)
    state_path = backend.home / "orchestra-conversation.json"
    if state is not None:
        state_path.write_text(state)
    events, _ = await turn(backend, monkeypatch, result())
    assert ending(events).metadata["ok"] is True
    assert ending(events).metadata["input_tokens"] == 100
    if state is None:
        assert not state_path.exists()
    else:
        assert state_path.read_text() == state


@pytest.mark.asyncio
async def test_absent_telemetry_preserves_primary_baseline_without_inventing_timing(backend_factory, monkeypatch):
    backend = backend_factory()
    await turn(backend, monkeypatch, result())
    events, _ = await turn(backend, monkeypatch, {"stopReason": "end_turn"})
    end = ending(events)
    assert end.metadata["input_tokens"] == 0
    assert end.metadata["num_turns"] == 1
    assert end.usage.aggregate.accuracy == "unknown"
    assert end.metadata["cost_unaccounted"] is True
    assert backend._owner.usage_totals[backend.session_id] == {
        "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 20, "num_turns": 1,
    }
    events, _ = await turn(backend, monkeypatch, result(tokens=(150, 75, 30, 15), turns=2, seconds=4))
    end = ending(events)
    assert end.metadata["input_tokens"] == 50
    assert end.metadata["reasoning_tokens"] == 0
    assert backend._owner.usage_totals[backend.session_id]["duration_seconds"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, True, "garbled", float("inf"), float("nan"), 1.5])
async def test_invalid_cumulative_counters_fail_soft(backend_factory, monkeypatch, bad):
    backend = backend_factory()
    terminal = result(tokens=(bad, bad, bad, bad), turns=bad, seconds=-1)
    events, _ = await turn(backend, monkeypatch, terminal)
    end = ending(events)
    assert end.metadata["ok"] is True
    assert end.metadata["input_tokens"] == end.metadata["output_tokens"] == end.metadata["cache_read"] == 0
    assert end.metadata["reasoning_tokens"] == 0
    assert end.metadata["num_turns"] == 1
    assert end.usage.aggregate.accuracy == "unknown"
    assert "duration_seconds" not in backend._owner.usage_totals[backend.session_id]


@pytest.mark.asyncio
async def test_failed_turn_spend_advances_baseline_without_becoming_success(backend_factory, monkeypatch):
    backend = backend_factory()
    events, _ = await turn(backend, monkeypatch, result(reason="refusal"))
    assert ending(events).metadata["ok"] is False
    assert ending(events).metadata["cost_usd"] > 0
    events, _ = await turn(backend, monkeypatch, result(tokens=(150, 75, 30, 15), turns=2, seconds=4))
    assert ending(events).metadata["input_tokens"] == 50
    assert ending(events).metadata["cost_usd"] == pytest.approx(.000202)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    lambda: acp.AcpAccountDisabledError("ACP account disabled"),
    lambda: acp.AcpQuotaCooldownError(message="ACP quota exhausted"),
])
@pytest.mark.parametrize("last_step", ["tool", "partial-response"])
async def test_intermediate_reply_does_not_hide_later_terminal_refusal(backend_factory, monkeypatch, failure, last_step):
    rows = [text_update("I will inspect the file")]
    if last_step == "tool":
        rows.append({
            "sessionUpdate": "tool_call", "toolCallId": "read", "name": "read_file",
            "status": "completed", "rawOutput": "file contents",
        })
    else:
        rows.append(text_update("partial"))
    events, _ = await turn(backend_factory(), monkeypatch, failure(), rows=rows)
    assert ending(events).metadata["ok"] is False
    assert sum(event.type == "error" for event in events) == 1


@pytest.mark.asyncio
async def test_interrupted_terminal_accounts_spend_and_stays_interrupted(backend_factory, monkeypatch):
    backend = backend_factory()

    def interrupt():
        backend._task.cancel()

    events, _ = await turn(backend, monkeypatch, result(), after_updates=interrupt)
    end = ending(events)
    assert end.metadata["ok"] is False
    assert end.metadata["stop_reason"] == "interrupt"
    assert end.metadata["input_tokens"] == 100
    assert end.metadata["cost_usd"] > 0
    events, _ = await turn(backend, monkeypatch, result(tokens=(150, 75, 30, 15), turns=2, seconds=4))
    assert ending(events).metadata["input_tokens"] == 50


@pytest.mark.asyncio
async def test_terminal_context_uses_current_acp_sample_without_reading_saved_conversation(backend_factory, monkeypatch):
    backend = backend_factory(resume="conversation-old")
    connection, _ = write_metadata(backend, [(1, metadata(12, 256000))], conversation="conversation-old")
    connection.close()
    events, calls = await turn(backend, monkeypatch, result(), rows=[
        {"sessionUpdate": "usage_update", "used": 183159, "size": 256000},
    ])
    assert calls[0][0] == "session/resume"
    assert calls[0][1]["sessionId"] == "conversation-old"
    assert ending(events).usage.current == KnownContext(183159, 256000, 71)
