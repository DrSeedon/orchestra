"""Task #39 Fix 6 — ClaudeBackend cleans up client on connect/reconnect failure (no zombie CLI)."""

from pathlib import Path
import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)
from claude_agent_sdk.types import ToolResultBlock, UserMessage

import app.backend_claude as backend_claude
from app.backend_claude import ClaudeBackend, _classify_bash_payload
from app.runtime_history import (
    HISTORICAL_TOOL_INSTRUCTION,
    NativeHistoryRejected,
    NativeHistoryUnsupported,
    render_claude_history,
)


def _backend():
    return ClaudeBackend(model="claude-sonnet-5-5[1m]", cwd="/tmp")


@pytest.mark.parametrize("resume", [None, "session"])
def test_init_reports_orchestra_failure_even_with_unchanged_session_id(resume):
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]", cwd="/tmp", resume_session_id=resume,
        mcp_servers={"orchestra": {"command": "python"}},
    )
    events = backend._convert(SystemMessage(subtype="init", data={
        "session_id": "session",
        "mcp_servers": [{"name": "orchestra", "status": "failed", "error": "private detail"}],
    }))
    assert backend.session_id == "session"
    assert [e.metadata.get("session_id") for e in events if "session_id" in e.metadata] == (
        [] if resume else ["session"]
    )
    assert any(e.type == "status" and "orchestra" in e.content and "failed" in e.content
               for e in events)
    assert "private detail" not in repr(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [True, False])
async def test_failed_orchestra_reconnects_once_without_blocking_stream(fails, caplog):
    backend = _backend()
    backend._mcp_servers = {"orchestra": {"command": "python"}}
    release = asyncio.Event()

    async def reconnect(name):
        await release.wait()
        if fails:
            raise RuntimeError("private detail")

    async def messages():
        for _ in range(2):
            yield SystemMessage(subtype="init", data={
                "mcp_servers": [{"name": "orchestra", "status": "failed"}],
            })
        yield AssistantMessage(content=[TextBlock(text="still streaming")], model=backend.model)
        release.set()
        await asyncio.sleep(0)

    client = SimpleNamespace(receive_messages=messages, reconnect_mcp_server=AsyncMock(side_effect=reconnect))
    backend._client = client
    async with asyncio.timeout(2):
        events = [event async for event in backend.events()]
    assert events[-1].content == "still streaming"
    client.reconnect_mcp_server.assert_awaited_once_with("orchestra")
    assert "private detail" not in caplog.text
    assert ("reconnect failed" in caplog.text) == fails


@pytest.mark.asyncio
async def test_closing_claude_stream_cancels_pending_orchestra_reconnect():
    backend = _backend()
    backend._mcp_servers = {"orchestra": {"command": "python"}}
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def reconnect(name):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def messages():
        yield SystemMessage(subtype="init", data={
            "mcp_servers": [{"name": "orchestra", "status": "failed"}],
        })

    backend._client = SimpleNamespace(receive_messages=messages, reconnect_mcp_server=reconnect)
    stream = backend.events()
    async with asyncio.timeout(2):
        await anext(stream)
        await started.wait()
        await stream.aclose()
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_orchestra_reconnect_ignores_non_failures_and_unmanaged_servers():
    backend = _backend()
    backend._mcp_servers = {"orchestra": {"command": "python"}}

    async def messages():
        for servers in (None, {}, [None], [{"name": "external", "status": "failed"}],
                        *([{"name": "orchestra", "status": s}]
                          for s in ("connected", "pending", "needs-auth", "disabled", {}))):
            yield SystemMessage(subtype="init", data={"mcp_servers": servers})
        backend._mcp_servers = {}
        yield SystemMessage(subtype="init", data={
            "mcp_servers": [{"name": "orchestra", "status": "failed"}],
        })

    client = SimpleNamespace(receive_messages=messages, reconnect_mcp_server=AsyncMock())
    backend._client = client
    events = [event async for event in backend.events()]
    assert len(events) == 2  # needs-auth and disabled are reported without a retry
    client.reconnect_mcp_server.assert_not_called()


def _history():
    return render_claude_history(
        [{
            "id": 1,
            "ts": "2026-08-11T10:00:00+00:00",
            "type": "user_message",
            "content": "remember",
        }],
        snapshot_id=1,
        session_id="11111111-2222-4333-8444-555555555555",
        cwd="/tmp",
        model="claude-sonnet-5-5[1m]",
    )


def test_imported_resume_uses_session_store_and_current_system_prompt():
    history = _history()
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        system_prompt="CURRENT ROLE",
        resume_session_id=history.session_id,
        history_import=history,
    )

    options = backend._make_client().options

    assert options.resume == history.session_id
    assert options.session_store is not None
    # V-1021: the appended text travels via --append-system-prompt-file, not inline.
    assert "append" not in options.system_prompt
    assert Path(options.extra_args["append-system-prompt-file"]).read_text(
        encoding="utf-8",
    ) == "CURRENT ROLE\n\n" + HISTORICAL_TOOL_INSTRUCTION


def test_ordinary_resume_keeps_the_role_in_the_system_channel_without_import_marker(
    tmp_path, monkeypatch,
):
    # Claude CLI does not persist the appended prompt in its transcript: an ordinary
    # resume must hand it over again, but without the history-import session store.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        system_prompt="CURRENT ROLE",
        resume_session_id="ordinary-session",
    )

    options = backend._make_client().options

    assert options.resume == "ordinary-session"
    assert options.session_store is None
    assert "append" not in options.system_prompt
    assert Path(options.extra_args["append-system-prompt-file"]).read_text(
        encoding="utf-8",
    ) == "CURRENT ROLE"
    assert HISTORICAL_TOOL_INSTRUCTION not in Path(
        options.extra_args["append-system-prompt-file"]).read_text(encoding="utf-8")


def test_resume_without_a_prompt_adds_no_empty_prompt_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    backend = ClaudeBackend(model="claude-sonnet-5-5[1m]", cwd="/tmp",
                            resume_session_id="ordinary-session")

    options = backend._make_client().options

    assert options.resume == "ordinary-session"
    assert options.system_prompt is None


def test_haiku_low_effort_reaches_claude_sdk_options():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp", effort="low")
    assert backend._make_client().options.effort == "low"


@pytest.mark.asyncio
async def test_retarget_model_uses_sdk_control_protocol_without_replacing_session():
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id="native-claude-session",
    )
    client = SimpleNamespace(
        set_model=AsyncMock(),
        options=SimpleNamespace(model="claude-sonnet-5-5[1m]"),
    )
    backend._client = client

    await backend.retarget_model("claude-opus-5[1m]")

    client.set_model.assert_awaited_once_with("claude-opus-5[1m]")
    assert client.options.model == "claude-opus-5[1m]"
    assert backend.model == "claude-opus-5[1m]"
    assert backend.session_id == "native-claude-session"


def test_wrong_history_import_type_fails_loud():
    with pytest.raises(TypeError, match="ClaudeHistoryImport"):
        ClaudeBackend(
            model="claude-sonnet-5-5[1m]",
            cwd="/tmp",
            history_import={"entries": []},
        )


@pytest.mark.asyncio
async def test_history_import_rejects_unpinned_sdk_before_cli_spawn():
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=_history().session_id,
        history_import=_history(),
    )

    with (
        patch("app.backend_claude.importlib.metadata.version", return_value="0.2.999"),
        patch("app.backend_claude.asyncio.create_subprocess_exec") as spawn,
        pytest.raises(NativeHistoryUnsupported, match="0.2.999"),
    ):
        await backend._verify_history_versions()

    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_history_import_requires_exact_cli_version():
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=_history().session_id,
        history_import=_history(),
    )
    process = AsyncMock()
    process.communicate = AsyncMock(return_value=(b"2.1.1970 (Claude Code)\n", b""))
    process.returncode = 0

    with (
        patch("app.backend_claude.importlib.metadata.version", return_value="0.2.164"),
        patch(
            "app.backend_claude.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ),
        pytest.raises(NativeHistoryUnsupported, match="2.1.1970"),
    ):
        await backend._verify_history_versions()


@pytest.mark.asyncio
async def test_history_schema_rejection_does_not_take_stale_resume_fallback():
    failed = AsyncMock()
    failed.connect = AsyncMock(side_effect=RuntimeError("CLI exited"))
    failed.disconnect = AsyncMock()
    history = _history()
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=history.session_id,
        history_import=history,
    )

    def capture_stderr():
        backend._stderr_tail = "No conversation found with session ID: imported"
        return failed

    with (
        patch.object(backend, "_verify_history_versions", new=AsyncMock()),
        patch.object(backend, "_make_client", side_effect=capture_stderr),
        patch.object(backend, "_resume_transcript_exists") as exists,
        pytest.raises(NativeHistoryRejected),
    ):
        await backend.connect()

    exists.assert_not_called()
    assert backend.resume_failed is False


@pytest.mark.asyncio
async def test_history_auth_failure_is_not_misreported_as_schema_fallback():
    failed = AsyncMock()
    failed.connect = AsyncMock(side_effect=RuntimeError("authentication required"))
    failed.disconnect = AsyncMock()
    history = _history()
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=history.session_id,
        history_import=history,
    )

    with (
        patch.object(backend, "_verify_history_versions", new=AsyncMock()),
        patch.object(backend, "_make_client", return_value=failed),
        patch.object(backend, "_resume_transcript_exists") as exists,
        pytest.raises(RuntimeError, match="authentication required"),
    ):
        await backend.connect()

    exists.assert_not_called()


@pytest.mark.asyncio
async def test_connect_timeout_disconnects_client():
    client = AsyncMock()
    client.connect = AsyncMock(side_effect=TimeoutError("connect timed out"))
    client.disconnect = AsyncMock()
    b = _backend()
    with patch.object(b, "_make_client", return_value=client):
        with pytest.raises(TimeoutError):
            await b.connect()
    client.disconnect.assert_awaited_once()
    assert b._client is None


@pytest.mark.asyncio
async def test_connect_cancelled_disconnects_client():
    client = AsyncMock()
    client.connect = AsyncMock(side_effect=asyncio.CancelledError())
    client.disconnect = AsyncMock()
    b = _backend()
    with patch.object(b, "_make_client", return_value=client):
        with pytest.raises(asyncio.CancelledError):
            await b.connect()
    client.disconnect.assert_awaited_once()
    assert b._client is None


@pytest.mark.asyncio
async def test_cold_starts_share_slots_and_queue_time_is_outside_deadline(monkeypatch):
    from app import backend_claude as claude

    monkeypatch.setattr(claude, "_CLAUDE_STARTUP_TIMEOUT", 0.25)
    monkeypatch.setattr(claude, "_CLAUDE_CONTENDED_STARTUP_TIMEOUT", 2.0)
    deadlines = []

    class StartupAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait_for(self, awaitable, timeout):
            deadlines.append(timeout)
            return await asyncio.wait_for(awaitable, timeout)

    monkeypatch.setattr(claude, "asyncio", StartupAsyncio())
    # Unrelated waits in the same event loop must not enter the SDK deadline list.
    await asyncio.wait_for(asyncio.sleep(0), timeout=0.5)
    first, second, cancelled, queued = [_backend() for _ in range(4)]
    entered = [asyncio.Event() for _ in range(4)]
    release = [asyncio.Event() for _ in range(4)]

    def fake_client(index):
        async def connect():
            entered[index].set()
            await release[index].wait()

        return AsyncMock(connect=AsyncMock(side_effect=connect), _transport=SimpleNamespace(is_ready=lambda: True))

    clients = [fake_client(index) for index in range(4)]
    for backend, client in zip((first, second, cancelled, queued), clients):
        monkeypatch.setattr(backend, "_make_client", lambda client=client: client)

    async with asyncio.TaskGroup() as group:
        first_call = group.create_task(first.connect())
        await entered[0].wait()
        second_call = group.create_task(second.connect())
        await entered[1].wait()
        cancelled_call = group.create_task(cancelled.connect())
        queued_call = group.create_task(queued.connect())
        await asyncio.sleep(0)
        assert not entered[2].is_set() and not entered[3].is_set()
        assert deadlines == [0.25, 2.0]
        cancelled_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_call
        clients[2].disconnect.assert_not_awaited()

        # A simultaneous call for the warm instance shares its first result.
        warm_call = group.create_task(second.connect())
        second_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second_call
        clients[1].disconnect.assert_awaited_once()
        await entered[3].wait()
        release[0].set()
        await first_call
        release[1].set()
        await warm_call
        await asyncio.sleep(0.3)
        assert not queued_call.done()
        release[3].set()
        await queued_call

    await second.connect()
    clients[1].connect.assert_has_awaits([call(), call()])
    assert clients[1].connect.await_count == 2
    clients[3].connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_resume_transcript_falls_back_to_fresh_client():
    failed = AsyncMock()
    failed.connect = AsyncMock(side_effect=RuntimeError("Check stderr output for details"))
    failed.disconnect = AsyncMock()
    fresh = AsyncMock()
    fresh.connect = AsyncMock()
    fresh.disconnect = AsyncMock()
    b = ClaudeBackend(
        model="claude-opus-5[1m]",
        cwd="/tmp",
        resume_session_id="missing-session",
    )

    with (
        patch.object(b, "_make_client", side_effect=[failed, fresh]),
        patch.object(b, "_resume_transcript_exists", return_value=False),
    ):
        await b.connect()

    failed.disconnect.assert_awaited_once()
    fresh.connect.assert_awaited_once()
    assert b.resume_failed is True
    assert b.session_id is None
    assert b._client is fresh


@pytest.mark.asyncio
async def test_existing_resume_transcript_does_not_hide_connect_failure():
    failed = AsyncMock()
    failed.connect = AsyncMock(side_effect=RuntimeError("upstream unavailable"))
    failed.disconnect = AsyncMock()
    b = ClaudeBackend(
        model="claude-opus-5[1m]",
        cwd="/tmp",
        resume_session_id="existing-session",
    )

    with (
        patch.object(b, "_make_client", return_value=failed),
        patch.object(b, "_resume_transcript_exists", return_value=True),
        pytest.raises(RuntimeError, match="upstream unavailable"),
    ):
        await b.connect()

    assert b.resume_failed is False


@pytest.mark.asyncio
async def test_reconnect_timeout_disconnects_client():
    client = AsyncMock()
    client.connect = AsyncMock(side_effect=TimeoutError("reconnect timed out"))
    client.disconnect = AsyncMock()
    b = _backend()
    with patch.object(b, "_make_client", return_value=client):
        with pytest.raises(TimeoutError):
            await b.reconnect()
    assert b._client is None


@pytest.mark.asyncio
async def test_reconnect_version_failure_disconnects_owned_client():
    history = _history()
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=history.session_id,
        history_import=history,
    )
    old_client = AsyncMock()
    backend._client = old_client
    backend._verify_history_versions = AsyncMock(
        side_effect=NativeHistoryUnsupported("version changed")
    )

    with pytest.raises(NativeHistoryUnsupported, match="version changed"):
        await backend.reconnect()

    old_client.disconnect.assert_awaited_once()
    assert backend._client is None


@pytest.mark.asyncio
async def test_disconnect_failure_propagates_after_local_cleanup(tmp_path):
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]", cwd=str(tmp_path), system_prompt="test",
    )
    client = AsyncMock()
    client.disconnect.side_effect = RuntimeError("transport still owned")
    config_path = tmp_path / "mcp.json"
    config_path.write_text("{}")
    backend._client = client
    backend._mcp_config_path = config_path

    with pytest.raises(RuntimeError, match="transport still owned"):
        await backend.disconnect()

    assert backend._client is None
    assert backend._mcp_config_path is None
    assert not config_path.exists()


@pytest.mark.asyncio
async def test_reconnect_materializes_replaced_db_history_store(monkeypatch):
    initial = _history()
    refreshed = render_claude_history(
        [
            {
                "id": 1,
                "ts": "2026-08-11T10:00:00+00:00",
                "type": "user_message",
                "content": "remember",
            },
            {
                "id": 2,
                "ts": "2026-08-11T10:01:00+00:00",
                "type": "text",
                "content": "new durable answer",
            },
        ],
        snapshot_id=2,
        session_id=initial.session_id,
        cwd="/tmp",
        model="claude-sonnet-5-5[1m]",
    )
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]",
        cwd="/tmp",
        resume_session_id=initial.session_id,
        history_import=initial,
    )
    old_client = AsyncMock()
    backend._client = old_client
    fresh_client = AsyncMock()
    captured = {}

    def make_client(*, options):
        captured["options"] = options
        return fresh_client

    backend.replace_history_import(refreshed)
    backend._verify_history_versions = AsyncMock()
    monkeypatch.setattr(backend_claude, "ClaudeSDKClient", make_client)
    monkeypatch.setattr(backend_claude.asyncio, "sleep", AsyncMock())

    await backend.reconnect()

    loaded = await captured["options"].session_store.load({
        "session_id": refreshed.session_id,
    })
    assert loaded == list(refreshed.entries)
    assert "new durable answer" in repr(loaded)
    backend._verify_history_versions.assert_awaited_once()
    old_client.disconnect.assert_awaited_once()
    fresh_client.connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_interrupt_returns_true_on_control_ack():
    client = AsyncMock()
    client.interrupt = AsyncMock()
    b = _backend()
    b._client = client

    assert await b.interrupt() is True
    client.interrupt.assert_awaited_once()


@pytest.mark.asyncio
async def test_interrupt_is_bounded_when_control_ack_never_arrives(monkeypatch):
    async def never_returns():
        await asyncio.Event().wait()

    client = AsyncMock()
    client.interrupt = never_returns
    b = _backend()
    b._client = client
    monkeypatch.setattr(backend_claude, "CLAUDE_INTERRUPT_TIMEOUT", 0.02, raising=False)

    result = await asyncio.wait_for(b.interrupt(), timeout=0.2)

    assert result is False


def test_server_error_is_carried_into_terminal_turn_result():
    b = _backend()

    error_events = b._convert(AssistantMessage(
        content=[TextBlock("API Error: Response stalled mid-stream.")],
        model="claude-opus-5",
        error="server_error",
    ))
    result_events = b._convert(ResultMessage(
        subtype="result",
        duration_ms=301_000,
        duration_api_ms=301_000,
        is_error=True,
        num_turns=1,
        session_id="sdk-server-error",
        stop_reason="stop_sequence",
        errors=[],
    ))

    assert error_events[-1].type == "error"
    assert error_events[-1].metadata["model_error"] == "server_error"
    turn_end = result_events[-1]
    assert turn_end.type == "turn_end"
    assert turn_end.metadata["ok"] is False
    assert turn_end.metadata["model_error"] == "server_error"
    assert turn_end.metadata["errors"] == ["server_error"]

    next_result = b._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=1,
        session_id="sdk-server-error",
        stop_reason="stop_sequence",
    ))[-1]
    assert next_result.metadata["model_error"] == ""
    assert next_result.metadata["errors"] == []


def test_result_uuid_is_carried_as_durable_turn_event_id():
    event = _backend()._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=1,
        session_id="sdk-session",
        stop_reason="end_turn",
        uuid="result-uuid-1",
    ))[-1]

    assert event.metadata["event_id"] == "result-uuid-1"


def test_result_preserves_provider_api_duration_and_separate_reasoning_tokens():
    event = _backend()._convert(ResultMessage(
        subtype="result",
        duration_ms=120_000,
        duration_api_ms=10_000,
        is_error=False,
        num_turns=2,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={"input_tokens": 20, "output_tokens": 500, "reasoning_tokens": 45},
        uuid="timed-result",
    ))[-1]

    assert event.metadata["turn_duration_ms"] == 120_000
    assert event.metadata["api_duration_ms"] == 10_000
    assert event.metadata["reasoning_tokens"] == 45


def test_result_uses_deferred_context_without_losing_aggregate_usage():
    from app.usage_contract import DeferredContext

    event = _backend()._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=2,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 12_000,
            "output_tokens": 500,
            "cache_read_input_tokens": 8_000,
            "cache_creation_input_tokens": 1_000,
        },
    ))[-1]

    assert event.usage.aggregate.input_tokens == 12_000
    assert event.usage.aggregate.model_calls == 2
    assert isinstance(event.usage.current, DeferredContext)
    assert event.metadata["context_deferred"] is True
    assert event.metadata["context_known"] is False


def test_cached_cost_uses_sonnet_model_rates_and_cli_cache_ttls():
    backend = _backend()
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=1,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 100,
            "output_tokens": 500,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 400,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 100,
                "ephemeral_1h_input_tokens": 300,
            },
        },
    ))[-1]

    assert event.usage.aggregate.cache_create_tokens == 400
    assert event.metadata["cost_usd_cached"] == pytest.approx(0.00667)


def test_haiku_threshold_uses_each_unique_assistant_message_usage():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp")
    first_usage = {
        "input_tokens": 60000,
        "output_tokens": 20,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    backend._convert(AssistantMessage(
        content=[ToolUseBlock(id="read-1", name="Read", input={})],
        model="claude-haiku-5-5",
        message_id="haiku-request-1",
        usage=first_usage,
    ))
    backend._convert(AssistantMessage(
        content=[ToolUseBlock(id="read-2", name="Read", input={})],
        model="claude-haiku-5-5",
        message_id="haiku-request-1",
        usage=first_usage,
    ))
    backend._convert(AssistantMessage(
        content=[ToolUseBlock(id="read-3", name="Read", input={})],
        model="claude-haiku-5-5",
        message_id="haiku-request-2",
        usage={**first_usage},
    ))
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=4,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 120000,
            "output_tokens": 484,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "iterations": [{"input_tokens": 60000, "output_tokens": 57}],
        },
    ))[-1]

    assert event.metadata["cost_usd_cached"] == pytest.approx(0.012242)
    assert event.metadata["price_may_be_understated"] is False


def test_haiku_tier_with_unreconciled_output_uses_base_output_and_marks_uncertain():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp")
    backend._convert(AssistantMessage(
        content=[TextBlock(text="done")],
        model="claude-haiku-5-5",
        message_id="haiku-request-1",
        usage={
            "input_tokens": 120001,
            "output_tokens": 20,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ))
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=2,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 120001,
            "output_tokens": 484,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ))[-1]

    assert event.metadata["cost_usd_cached"] == pytest.approx(0.060242)
    assert event.metadata["price_may_be_understated"] is True


def test_haiku_long_prompt_tier_applies_to_all_token_categories():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp")
    request_usage = {
        "input_tokens": 100001,
        "output_tokens": 30,
        "cache_read_input_tokens": 10,
        "cache_creation_input_tokens": 20,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 0,
            "ephemeral_1h_input_tokens": 20,
        },
    }
    backend._convert(AssistantMessage(
        content=[TextBlock(text="done")],
        model="claude-haiku-5-5",
        message_id="haiku-long-request",
        usage=request_usage,
    ))
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=1,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage=request_usage,
    ))[-1]

    assert event.metadata["cost_usd_cached"] == pytest.approx(0.050096)
    assert event.metadata["price_may_be_understated"] is False


def test_haiku_prompt_at_tier_boundary_keeps_base_rates():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp")
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=1,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 100000,
            "output_tokens": 30,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ))[-1]

    assert event.metadata["cost_usd_cached"] == pytest.approx(0.010015)
    assert event.metadata["price_may_be_understated"] is False


def test_haiku_aggregate_without_per_request_usage_uses_base_and_marks_uncertain():
    backend = ClaudeBackend(model="claude-haiku-5-5", cwd="/tmp")
    event = backend._convert(ResultMessage(
        subtype="result",
        duration_ms=10,
        duration_api_ms=10,
        is_error=False,
        num_turns=2,
        session_id="sdk-session",
        stop_reason="end_turn",
        usage={
            "input_tokens": 120000,
            "output_tokens": 40,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ))[-1]

    assert event.metadata["cost_usd_cached"] == pytest.approx(0.01202)
    assert event.metadata["price_may_be_understated"] is True


def test_tool_failure_preserves_stable_use_id_and_explicit_error():
    backend = _backend()
    started = backend._convert(AssistantMessage(
        content=[ToolUseBlock(id="tool-1", name="Read", input={"file_path": "/x"})],
        model="claude-sonnet-5-5[1m]",
    ))
    completed = backend._convert(UserMessage(
        content=[ToolResultBlock(
            tool_use_id="tool-1",
            content="file not found",
            is_error=True,
        )],
    ))

    assert started[0].metadata["tool_use_id"] == "tool-1"
    assert completed[0].metadata == {
        "tool_use_id": "tool-1",
        "is_error": True,
    }
    assert completed[0].content == "file not found"


# --- #130: big-int tool arguments are flagged before a float64 parse eats them ---

_BIG = 1917704623170653147  # real Yandex.Direct ad id from .orchestra/tasks/129/research.md


def _warnings(caplog, tool_input, name="mcp__yandex-direct__update_text_ad"):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.backend_claude"):
        _backend()._convert(AssistantMessage(
            content=[ToolUseBlock(id="t-1", name=name, input=tool_input)],
            model="claude-sonnet-5-5[1m]",
        ))
    return [r.getMessage() for r in caplog.records if "big-int tool arg" in r.getMessage()]


def test_big_int_tool_arg_is_logged_with_tool_name_and_field_path(caplog):
    msgs = _warnings(caplog, {"ad_id": _BIG, "title2": "Договор"})

    assert len(msgs) == 1
    assert "mcp__yandex-direct__update_text_ad" in msgs[0]
    assert ".ad_id" in msgs[0]
    assert str(_BIG) in msgs[0]


def test_big_int_found_inside_nested_dicts_and_lists(caplog):
    msgs = _warnings(caplog, {"batch": [{"ids": [1, _BIG]}, {"ids": [2]}]})

    assert len(msgs) == 1
    assert ".batch[0].ids[1]" in msgs[0]


def test_every_big_int_gets_its_own_line(caplog):
    msgs = _warnings(caplog, {"a": _BIG, "b": -_BIG - 5})

    assert len(msgs) == 2
    assert {".a", ".b"} == {m.split(" = ")[0].rsplit(" ", 1)[-1] for m in msgs}


def test_safe_tool_args_log_nothing(caplog):
    # 2**53 itself is exactly representable; strings, bools and floats are not our business
    assert _warnings(caplog, {
        "ad_id": str(_BIG),
        "campaign_id": 713339200,
        "edge": 2 ** 53,
        "enabled": True,
        "ratio": 1.5,
        "text": f"id {_BIG} came back from list_ads",
    }) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("total_tokens", "expected"), [(10_000, True), (950_000, False)])
async def test_connected_normal_handoff_receipt_uses_live_complete_context(
    total_tokens, expected, monkeypatch,
):
    monkeypatch.delenv("CLAUDE_BASH_HOOK_ENABLED", raising=False)
    backend = ClaudeBackend(
        model="claude-sonnet-5-5[1m]", cwd="/tmp", system_prompt="current",
        resume_session_id="validated-session",
    )
    prepared = SimpleNamespace(
        packet={"schema_version": 1, "recent_messages": []},
        packet_sha256="a" * 64,
        project_docs=(),
    )
    manifest = backend.build_handoff_manifest(
        prepared, validation_profile=False,
    )
    descriptor = backend.handoff_expected_capabilities()
    backend._client = SimpleNamespace(
        options=SimpleNamespace(
            model=backend.model,
            resume="validated-session",
            system_prompt=None,
            tools=None,
            allowed_tools=[],
            mcp_servers=None,
            disallowed_tools=descriptor["normal_tool_fingerprint"] and [
                "ScheduleWakeup", "CronCreate", "CronDelete", "CronList",
                "Workflow",
            ],
            setting_sources=["user", "project", "local"],
            permission_mode="default",
            can_use_tool=lambda *_args: None,
            hooks={"PreToolUse": [SimpleNamespace(
                matcher="Bash", hooks=[object()], timeout=None,
            )]},
        ),
        _query=SimpleNamespace(
            _initialization_result={
                "commands": [], "agents": [], "models": [],
            },
            get_mcp_status=AsyncMock(return_value={"mcpServers": []}),
        ),
    )
    backend._verify_pinned_versions = AsyncMock(return_value={
        "cli_version": descriptor["cli_version"],
        "sdk_version": descriptor["sdk_version"],
    })
    backend.context_usage = AsyncMock(return_value={
        "total_tokens": total_tokens,
        "max_tokens": 967_000,
    })

    receipt = await backend.verify_handoff_normal_surface(
        prepared=prepared,
        expected_configuration_sha256=manifest.configuration_sha256,
        expected_descriptor=descriptor,
    )

    assert receipt["ok"] is expected
    assert receipt["live_context_preflight"]["counting_method"] == (
        "provider_reported_complete_context"
    )
    assert receipt["live_context_preflight"]["candidate_upper_tokens"] == total_tokens
    if not expected:
        assert receipt["failure"]["kind"] == "context_overflow"


def test_classify_bash_payload_flags_large_bounded_quantifier():
    commands = {
        "grep -oE '.{0,100}школа.{0,100}' f.txt": "regex_blowup",
        "ugrep -oE '.{0,100}школа' f.txt": "regex_blowup",
        "rg '.{0,100}школа.{0,100}' f.txt": "regex_blowup",
    }
    for command, expected in commands.items():
        assert _classify_bash_payload({"command": command}) == expected, command


def test_classify_bash_payload_keeps_narrow_pattern_boundary():
    for command in (
        "grep -oE 'foo.*bar' f.txt",
        "grep -c 'школа' f.txt",
        "rg '\\w{1,5}' f.txt",
    ):
        assert _classify_bash_payload({"command": command}) is None, command


def test_classify_bash_payload_blocks_destructive_delete_variants():
    commands = {
        "find . -type f -delete": "find_delete",
        "printf '%s\\0' file | xargs -0 rm -rf --": "xargs_recursive_rm",
        "rmdir -p old/tree": "rmdir_parents",
        "shred -u secret.txt": "shred",
        "git clean -fd": "git_clean",
    }
    for command, expected in commands.items():
        assert _classify_bash_payload({"command": command}) == expected, command

    for command in (
        "rmdir empty-dir", "git clean -nd", "git clean -nfdx",
        "printf x | xargs rm -- file",
    ):
        assert _classify_bash_payload({"command": command}) is None, command


def test_rmdir_parents_is_only_blocked_when_target_escapes_workspace(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    (workspace / "subdir").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert _classify_bash_payload(
        {"command": "rmdir -p docs/tasks/23"}, cwd=str(workspace),
    ) is None
    assert _classify_bash_payload(
        {"command": "rmdir -p ../../outside/tree"}, cwd=str(workspace),
    ) == "rmdir_parents"
    assert _classify_bash_payload(
        {"command": "cd subdir && rmdir -p docs"}, cwd=str(workspace),
    ) is None
    assert _classify_bash_payload(
        {"command": f"cd {outside} && rmdir -p tree"}, cwd=str(workspace),
    ) == "rmdir_parents"
    assert _classify_bash_payload(
        {"command": "cd $TARGET && rmdir -p tree"}, cwd=str(workspace),
    ) == "rmdir_parents"


def test_malformed_bash_only_blocks_when_destructive_command_is_recognizable():
    assert _classify_bash_payload({"command": 'rm -rf "/tmp/unfinished'}) == "recursive_rm"
    assert _classify_bash_payload({"command": 'rm "/tmp/unfinished'}) == "unparsed_rm"
    assert _classify_bash_payload({"command": "printf 'unfinished"}) is None


@pytest.mark.asyncio
async def test_malformed_bash_hook_denies_rm_but_allows_non_destructive_command():
    hook = backend_claude._make_pretooluse_hooks(_classify_bash_payload)[0].hooks[0]

    blocked = await hook({"tool_input": {"command": 'rm "/tmp/unfinished'}})
    allowed = await hook({"tool_input": {"command": "printf 'unfinished"}})

    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert allowed["hookSpecificOutput"].get("permissionDecision") is None


@pytest.mark.asyncio
async def test_saturated_default_executor_does_not_fail_open_destructive_bash():
    pool = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(pool)
    started = threading.Event()
    release = threading.Event()

    def occupy_executor():
        started.set()
        release.wait()

    blocker = loop.run_in_executor(None, occupy_executor)
    try:
        await asyncio.sleep(0.01)
        assert started.is_set()
        hook = backend_claude._make_pretooluse_hooks(_classify_bash_payload)[0].hooks[0]
        result = await hook({"tool_input": {"command": "rm -rf /tmp/example"}})
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    finally:
        release.set()
        await blocker
        pool.shutdown(wait=True)


@pytest.mark.asyncio
async def test_oversized_bash_command_is_denied_with_a_size_limit():
    hook = backend_claude._make_pretooluse_hooks(_classify_bash_payload)[0].hooks[0]
    command = "echo x" * (backend_claude._BASH_CLASSIFIER_MAX_BYTES // 5 + 1)
    result = await hook({"tool_input": {"command": command}})
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_classifier_exception_blocks_only_recognizable_dangerous_input():
    hook = backend_claude._make_pretooluse_hooks(
        lambda _tool_input: (_ for _ in ()).throw(RuntimeError("fail"))
    )[0].hooks[0]

    blocked = await hook({"tool_input": {"command": "grep -oE '.{0,100}школа.{0,100}' f.txt"}})
    allowed = await hook({"tool_input": {"command": "printf 'unfinished"}})

    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert allowed["hookSpecificOutput"].get("permissionDecision") is None
