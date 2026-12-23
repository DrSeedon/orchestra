import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import db
from app.events import AgentEvent
from app.session import AgentSession, AgentStatus


PRIVATE_PAYLOAD = "synthetic runtime payload that must stay out of diagnostics"


@pytest.fixture
def running_session(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "session.db")
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    db.init_db()
    session = AgentSession(
        id="session", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
        system_prompt="", created_at=datetime.now(timezone.utc), status=AgentStatus.RUNNING,
    )
    scheduled = []

    def record_background(coro):
        scheduled.append(coro.cr_code.co_name)
        coro.close()

    session._spawn_bg = record_background
    session._hibernate.schedule = Mock()
    session._wake_durable_message_deliveries = Mock()
    session._turns.fire_auto_report = Mock()
    db.save_session(session._to_db_dict())
    return session, scheduled


def start_listener(session, listener):
    task = session._listen_task = asyncio.create_task(listener())
    task.add_done_callback(session._on_task_done)
    return task


async def chat_logs(session):
    await session._drain_persist()
    await session._await_log_futures()
    return db.get_logs(session.id)


async def assert_failure(session, caplog, reason):
    rows = await chat_logs(session)
    errors = [row["content"] for row in rows if row["type"] == "error"]
    assert len(errors) == 1
    assert reason in errors[0]
    assert sum(errors[0] in record.getMessage() for record in caplog.records) == 1
    assert PRIVATE_PAYLOAD not in caplog.text
    assert all(PRIVATE_PAYLOAD not in row["content"] for row in rows)
    assert session.status == AgentStatus.IDLE
    assert session._turn_finished_event.is_set()
    assert not session._last_turn_ok


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_per_turn_stream_loss_records_one_diagnostic(running_session, caplog, broken):
    session, _ = running_session
    session.backend_type = "hub"

    async def events():
        yield AgentEvent("status", "runtime started")
        if broken:
            raise ConnectionResetError(PRIVATE_PAYLOAD)

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    await assert_failure(
        session, caplog,
        "failed before reporting completion" if broken else "closed before reporting completion",
    )
    session._turns.fire_auto_report.assert_called_once_with(include_owner_initiated=True)
    session._wake_durable_message_deliveries.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("stop_reason", "model_error", "errors", "reason"), [
    ("process_exit_1", "server_error", ["server_error"], "runtime process exited"),
    ("error", "protocol", ["protocol"], "could not read or interpret its event stream"),
    ("protocol_error", "", [], "could not read or interpret its event stream"),
    ("provider_error", "", [], "model provider reported an error"),
    ("error", "", ["[ede_diagnostic] ignored"], "reported failure without an explanation"),
])
async def test_failed_turn_result_without_a_human_reason(
    running_session, caplog, stop_reason, model_error, errors, reason,
):
    session, scheduled = running_session

    async def events():
        yield AgentEvent("turn_end", PRIVATE_PAYLOAD, {
            "ok": False, "stop_reason": stop_reason, "model_error": model_error,
            "errors": errors, "stderr_tail": PRIVATE_PAYLOAD,
        })

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    await assert_failure(session, caplog, reason)
    assert session._last_stop_reason == stop_reason
    assert scheduled.count("_retry_after_server_error") == int(model_error == "server_error")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True])
async def test_no_fallback_after_an_explained_error(running_session, caplog, terminal):
    session, _ = running_session

    async def events():
        yield AgentEvent("error", "The model service rejected the request.")
        if terminal:
            yield AgentEvent("turn_end", metadata={
                "ok": False, "stop_reason": "error", "model_error": "protocol",
                "errors": ["protocol"],
            })

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    errors = [row["content"] for row in await chat_logs(session) if row["type"] == "error"]
    assert errors == ["The model service rejected the request."]
    assert "Turn failed:" not in caplog.text
    assert session.status == AgentStatus.IDLE


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "interrupted", "completed"])
async def test_bare_protocol_marker_waits_for_the_turn_outcome(running_session, caplog, outcome):
    session, _ = running_session
    terminal = {
        "failed": {"ok": False, "stop_reason": "error", "model_error": "protocol"},
        "interrupted": {"ok": False, "stop_reason": "interrupted"},
        "completed": {"ok": True, "stop_reason": "end_turn"},
    }[outcome]

    async def events():
        yield AgentEvent("error", "protocol")
        yield AgentEvent("turn_end", metadata=terminal)

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    if outcome == "failed":
        await assert_failure(session, caplog, "could not read or interpret its event stream")
    else:
        assert all(row["type"] != "error" for row in await chat_logs(session))
        assert "Turn failed:" not in caplog.text
        assert session.status == AgentStatus.IDLE


@pytest.mark.asyncio
@pytest.mark.parametrize("distinct_error", [False, True])
async def test_terminal_errors_keep_only_descriptions_new_to_the_turn(
    running_session, caplog, distinct_error,
):
    session, _ = running_session
    initial = "The model service rejected the request."
    later = "The model service closed the request before returning a response."
    terminal_errors = [initial, "error"]
    if distinct_error:
        terminal_errors.extend([later, later])

    session._handle_event(AgentEvent("error", initial))
    session._handle_event(AgentEvent("turn_end", metadata={
        "ok": False, "stop_reason": "error", "model_error": "error", "errors": terminal_errors,
    }))

    errors = [row["content"] for row in await chat_logs(session) if row["type"] == "error"]
    expected = [initial, f"turn FAILED: {later}"] if distinct_error else [initial]
    assert sorted(errors) == sorted(expected)
    assert "Turn failed:" not in caplog.text
    assert session.status == AgentStatus.IDLE


@pytest.mark.asyncio
@pytest.mark.parametrize("model_error", ["reader_failure", "server_error"])
async def test_reader_failure_takes_precedence_over_process_exit(running_session, caplog, model_error):
    session, scheduled = running_session

    async def events():
        yield AgentEvent("turn_end", metadata={
            "ok": False, "stop_reason": "process_exit_1", "model_error": model_error,
            "reader_failure": PRIVATE_PAYLOAD, "stderr_tail": PRIVATE_PAYLOAD,
            "errors": ["reader_failure"], "event_id": "failed-turn", "cost_usd": 0.02,
        })

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    await assert_failure(session, caplog, "could not read or interpret its event stream")
    assert session._last_stop_reason == "process_exit_1"
    assert session._turn_cost == pytest.approx(0.02)
    assert scheduled.count("_retry_after_server_error") == int(model_error == "server_error")


@pytest.mark.asyncio
async def test_exhausted_server_error_retry_keeps_one_diagnostic(running_session, caplog):
    session, scheduled = running_session
    session._server_error_retries = session.SERVER_ERROR_MAX_RETRIES
    session._handle_event(AgentEvent("turn_end", metadata={
        "ok": False, "stop_reason": "error", "model_error": "server_error",
        "errors": ["server_error"],
    }))

    await assert_failure(session, caplog, "model service reported a server error")
    assert "_retry_after_server_error" not in scheduled
    assert any("gave up after" in row["content"] for row in await chat_logs(session))


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
async def test_persistent_listener_keeps_its_reconnect_budget(running_session, caplog, recover):
    session, _ = running_session
    received = 0

    async def events():
        nonlocal received
        received += 1
        if recover and received == 2:
            yield AgentEvent("turn_end", metadata={"ok": True, "stop_reason": "end_turn"})
            return
        raise ConnectionResetError(PRIVATE_PAYLOAD)

    reconnect = AsyncMock()
    session._backend = SimpleNamespace(events=events, reconnect=reconnect, disconnect=AsyncMock())
    session.send = AsyncMock()
    await start_listener(session, session._persistent_event_loop)

    if recover:
        reconnect.assert_awaited_once()
        session.send.assert_awaited_once()
        assert session.send.call_args.kwargs["provenance"].subtype == "runtime_reconnect"
        assert session.status == AgentStatus.IDLE and session._last_turn_ok
        assert all(row["type"] != "error" for row in await chat_logs(session))
        assert PRIVATE_PAYLOAD not in caplog.text
    else:
        assert reconnect.await_count == session.MAX_CONSECUTIVE_FAILURES - 1
        assert session._backend is None
        await assert_failure(session, caplog, "after reconnect attempts")


@pytest.mark.asyncio
async def test_persistent_listener_reports_failed_reconnect_once(running_session, caplog):
    session, _ = running_session

    async def events():
        yield AgentEvent("status", "runtime started")

    reconnect = AsyncMock(side_effect=RuntimeError(PRIVATE_PAYLOAD))
    session._backend = SimpleNamespace(events=events, reconnect=reconnect)
    await start_listener(session, session._persistent_event_loop)

    reconnect.assert_awaited_once()
    await assert_failure(session, caplog, "stopped and could not reconnect")


@pytest.mark.asyncio
async def test_uncaught_listener_exception_is_a_single_safe_diagnostic(running_session, caplog):
    session, _ = running_session

    async def listener():
        raise RuntimeError(PRIVATE_PAYLOAD)

    with pytest.raises(RuntimeError):
        await start_listener(session, listener)

    await assert_failure(session, caplog, "listener failed before reporting completion")


@pytest.mark.asyncio
async def test_superseded_stream_failure_does_not_finish_the_new_turn(running_session, caplog):
    session, _ = running_session

    async def events():
        yield AgentEvent("status", "runtime started")
        session._turns.bump_turn_gen()
        raise ConnectionError(PRIVATE_PAYLOAD)

    session._backend = SimpleNamespace(events=events)
    await start_listener(session, session._turn_event_loop)

    assert session.status == AgentStatus.RUNNING and not session._turn_finished_event.is_set()
    session._turns.fire_auto_report.assert_not_called()
    assert all(row["type"] != "error" for row in await chat_logs(session))
    assert "Turn failed:" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("active_jobs", [False, True])
async def test_silent_fifteen_minute_turn_can_complete_successfully(
    running_session, monkeypatch, caplog, persistent, active_jobs,
):
    session, _ = running_session
    elapsed = asyncio.get_running_loop().time() - 15 * 60
    session._turn_start = session._last_msg_time = elapsed
    monkeypatch.setattr("app.bg_jobs.bg_manager", SimpleNamespace(has_active_jobs=lambda _: active_jobs))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def events():
        entered.set()
        await finish.wait()
        yield AgentEvent("turn_end", metadata={"ok": True, "stop_reason": "end_turn"})
        if persistent and active_jobs:
            await asyncio.Event().wait()

    session._backend = SimpleNamespace(events=events, reconnect=AsyncMock())
    listener = start_listener(session, session._persistent_event_loop if persistent else session._turn_event_loop)
    await entered.wait()
    assert session.status == AgentStatus.RUNNING and not listener.done()
    finish.set()
    if persistent and active_jobs:
        await session._turn_finished_event.wait()
        assert not listener.done()
        listener.cancel()
    await listener

    assert session.status == (AgentStatus.WAITING if active_jobs else AgentStatus.IDLE)
    assert session._last_turn_ok and session._turn_finished_event.is_set()
    session._backend.reconnect.assert_not_awaited()
    assert all(row["type"] != "error" for row in await chat_logs(session))
    assert "Turn failed:" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
async def test_intentional_stop_while_the_stream_ends(running_session, caplog, shutdown, persistent):
    session, _ = running_session
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def events():
        entered.set()
        await stopped.wait()
        if not shutdown:
            yield AgentEvent("turn_end", metadata={"ok": False, "stop_reason": "interrupt"})

    async def unlink():
        stopped.set()
        await session._listen_task

    session._backend = SimpleNamespace(events=events, interrupt=unlink, disconnect=unlink)
    listener = start_listener(session, session._persistent_event_loop if persistent else session._turn_event_loop)
    await entered.wait()
    if shutdown:
        await session.stop()
        assert session.status == AgentStatus.INTERRUPTED
        session._turns.fire_auto_report.assert_not_called()
        session._wake_durable_message_deliveries.assert_not_called()
    else:
        await session.interrupt()
        assert session.status == AgentStatus.IDLE
    await listener

    assert all(row["type"] != "error" for row in await chat_logs(session))
    assert "Turn failed:" not in caplog.text
