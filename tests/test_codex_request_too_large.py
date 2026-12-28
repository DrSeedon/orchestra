"""Codex HTTP 413 handling through native notifications and session accounting."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import db
from app.antigravity_acp import REQUEST_TOO_LARGE
from app.backend_codex import CodexBackend
from app.events import MessageProvenance
from app.session import AgentSession, _REQUEST_TOO_LARGE_MESSAGE


MESSAGE = (
    "unexpected status 413 Payload Too Large: Maximum request body size 201326592 exceeded., "
    "url: http://127.0.0.1:9999/backend-api/codex/responses"
)


def connection_error(status, message=""):
    return {
        "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": status}},
        "message": message,
    }


@pytest.mark.parametrize("error", [
    connection_error(413, MESSAGE),
    connection_error(413),
    connection_error(413, "Request rejected"),
    {"codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 413}}},
    {"message": "413 Payload Too Large"},
    {"message": "Maximum request body size 201326592 exceeded."},
])
def test_request_size_takes_precedence_over_transport_error(error):
    assert CodexBackend._classify_error(error) == REQUEST_TOO_LARGE


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "codex-home")
    backend = CodexBackend(model="gpt-6.3-astra", cwd=str(tmp_path))
    backend._thread_id = "example-thread"
    backend._proc = SimpleNamespace(returncode=None, pid=None)
    backend._verify_access = AsyncMock()
    return backend


def test_transient_connection_error_still_reconnects(backend):
    error = connection_error(502, "Bad gateway")
    assert backend._classify_error(error) == "server_error"
    event, = backend._convert_notification({
        "method": "error", "params": {"willRetry": True, "error": error},
    })
    assert event.type == "status" and "reconnecting" in event.content
    raw, terminal = backend._turn_completed({"status": "failed"})
    assert raw.type == "error" and raw.content == "Bad gateway"
    assert terminal.metadata["stop_reason"] == "error"
    assert terminal.metadata["model_error"] == "server_error"


def test_failed_turn_only_emits_sanitized_terminal(backend):
    terminal, = backend._turn_completed({
        "id": "example-turn", "status": "failed", "error": connection_error(413, MESSAGE),
    })
    assert terminal.type == "turn_end"
    assert terminal.metadata["ok"] is False
    assert terminal.metadata["stop_reason"] == terminal.metadata["model_error"] == REQUEST_TOO_LARGE
    assert MESSAGE not in repr(terminal)


@pytest.fixture
def session(backend):
    db.init_db()
    session = AgentSession(
        id="example-session", name="example-worker", scope=backend.cwd, cwd=backend.cwd,
        model=backend.model, backend_type="codex", session_id=backend.session_id,
        parent_name="example-parent", created_at=datetime.now(timezone.utc),
    )
    session._backend = backend
    session.on_idle = AsyncMock()
    session._hibernate.schedule = Mock()
    db.save_session(session._to_db_dict())
    return session


async def finish_turn(session, turn_id, status, *notifications):
    backend = session._backend
    backend._active_turn_id = turn_id
    session._start_turn_state(input_provenance=MessageProvenance("user", ("user",)))
    for notification in notifications:
        backend._route_notification(notification)
    backend._route_notification({
        "method": "turn/completed", "params": {"turn": {"id": turn_id, "status": status}},
    })
    await session._turn_event_loop()
    if session._auto_report_task:
        await session._auto_report_task
    await session._drain_persist()
    await session._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize(("retry", "pct"), [(True, 37), (False, 97)])
async def test_error_notification_survives_until_terminal_and_recovers(session, retry, pct):
    session._retry_after_server_error = AsyncMock()
    session._auto_compact = AsyncMock()
    session._schedule_precompact_timer = Mock()
    await finish_turn(
        session, "oversized-turn", "failed",
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {
            "last": {"inputTokens": pct * 100}, "modelContextWindow": 10_000,
        }}},
        {"method": "error", "params": {
            "willRetry": retry, "error": connection_error(413, MESSAGE),
        }},
    )

    assert session._request_too_large is True
    diagnosis = session.to_dict()["runtime_error"]
    assert "HTTP 413" in diagnosis and "fresh context" in diagnosis
    assert session.to_dict()["context_pct"] == pct
    session.on_idle.assert_awaited_once()
    _, _, texts, reason, ok = session.on_idle.await_args.args
    assert diagnosis in texts and reason == REQUEST_TOO_LARGE and ok is False
    logs = db.get_logs(session.id)
    assert [log["content"] for log in logs if log["type"] == "error"] == [diagnosis]
    assert all(MESSAGE not in log["content"] and "codex reconnecting" not in log["content"] for log in logs)
    with db._conn() as connection:
        row = connection.execute(
            "SELECT ok, stop_reason FROM turn_usage WHERE event_id = ?", ("oversized-turn",),
        ).fetchone()
    assert tuple(row) == (0, REQUEST_TOO_LARGE)
    session._retry_after_server_error.assert_not_called()
    session._auto_compact.assert_not_called()
    session._schedule_precompact_timer.assert_not_called()
    assert await session._run_scheduled_compact() == {"ok": False, "deferred": True}

    # Quoting the error in a successful response or tool output is harmless.
    await finish_turn(
        session, "smaller-turn", "completed",
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {
            "last": {"inputTokens": 100}, "modelContextWindow": 10_000,
        }}},
        {"method": "item/commandExecution/outputDelta", "params": {"delta": MESSAGE}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": MESSAGE}}},
    )
    assert session._last_turn_ok and session._last_stop_reason == "end_turn"
    assert session._request_too_large is False
    assert session.to_dict()["runtime_error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    {"message": f"Error running remote compact task: {MESSAGE}"},
    connection_error(413),
])
async def test_native_compact_rejects_413_before_ack_or_terminal(session, backend, error):
    async def request(method, params):
        assert method == "thread/compact/start"
        backend._route_notification({"method": "error", "params": {
            **params, "turnId": "compact-turn", "willRetry": True, "error": error,
        }})
        await asyncio.Future()  # No ACK. The error must wake the compact caller.

    backend._request = request
    session._last_context = {"percentage": 37}
    result = await asyncio.wait_for(session.compact(), timeout=2)
    await session._await_log_futures()
    assert result["ok"] is False and result["mode"] == "native"
    assert result["before_pct"] == 37 and result["thread_id"] == backend.session_id
    assert result["request_too_large"] is True and session._request_too_large is True
    assert result["error"] == session.to_dict()["runtime_error"] == _REQUEST_TOO_LARGE_MESSAGE
    assert "HTTP 413" in result["error"] and MESSAGE not in repr(result)
    assert result["compact_diagnostics"]["will_retry"] is True
    logs = db.get_logs(session.id)
    assert [log["content"] for log in logs if log["type"] == "error"] == [_REQUEST_TOO_LARGE_MESSAGE]
    backend._route_notification({"method": "turn/completed", "params": {
        "turn": {"id": "compact-turn", "status": "failed"},
    }})
    assert not backend.compact_pending
    assert await session._run_scheduled_compact() == {"ok": False, "deferred": True}


@pytest.mark.asyncio
async def test_compact_terminal_413_supersedes_transient_warning(session, backend):
    async def request(method, params):
        backend._route_notification({"method": "error", "params": {
            **params, "turnId": "compact-turn", "willRetry": True,
            "error": connection_error(502, "Bad gateway"),
        }})
        backend._route_notification({"method": "turn/completed", "params": {
            **params, "turn": {"id": "compact-turn", "status": "failed", "error": connection_error(413)},
        }})
        return {}

    backend._request = request
    result = await session.compact()
    await session._await_log_futures()
    assert result["request_too_large"] is True
    assert result["error"] == _REQUEST_TOO_LARGE_MESSAGE
    assert result["compact_diagnostics"]["terminal_status"] == "failed"


@pytest.mark.asyncio
async def test_compact_exception_with_status_only(session, backend):
    failure = RuntimeError("Request rejected")
    failure.status_code = 413
    backend.compact_context = AsyncMock(side_effect=failure)
    result = await session.compact()
    await session._await_log_futures()
    assert result["request_too_large"] is True
    assert result["error"] == _REQUEST_TOO_LARGE_MESSAGE


@pytest.mark.asyncio
async def test_other_native_compact_failure_keeps_original_detail(session, backend):
    backend.compact_context = AsyncMock(side_effect=RuntimeError("Bad gateway"))
    result = await session.compact()
    await session._await_log_futures()
    assert result == {
        "ok": False, "mode": "native", "error": "RuntimeError: Bad gateway",
        "before_pct": 0, "thread_id": backend.session_id, "compact_diagnostics": {},
    }
    assert session._request_too_large is False
    assert session.to_dict()["runtime_error"] is None
    assert any(log["content"] == "native Codex compact failed: RuntimeError: Bad gateway"
               for log in db.get_logs(session.id))
