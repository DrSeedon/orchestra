import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from app import db
from app.events import AgentEvent, MessageProvenance
from app.session import AgentSession, AgentStatus


PROVIDER_MESSAGE = "⚠ request failed (code 413): Maximum request body size 201326592 exceeded"
USER = MessageProvenance("user", ("user",))


class OfflineBackend:
    def __init__(self):
        self.turns = []
        self.sent = []

    async def events(self):
        for event in self.turns.pop(0):
            yield event

    async def send(self, message):
        self.sent.append(message)

    async def connect(self):
        pass

    async def disconnect(self):
        pass


@pytest.fixture
def make_session(tmp_path):
    db.init_db()

    def make(runtime):
        session = AgentSession(
            id="example-session", name="example-worker", scope=str(tmp_path),
            cwd=str(tmp_path), model={
                "antigravity": "antigravity/gemini-4-neon-medium",
                "hub": "hub-gpt-6.2-sol",
            }[runtime],
            system_prompt="Example instructions", backend_type=runtime,
            parent_name="example-parent", session_id="example-thread",
            created_at=datetime.now(timezone.utc),
        )
        session.on_idle = AsyncMock()
        session._backend = OfflineBackend()
        session._hibernate.schedule = Mock()
        db.save_session(session._to_db_dict())
        return session

    return make


def terminal(*, event_id, ok, reason, **meta):
    return AgentEvent("turn_end", metadata={
        "ok": ok, "stop_reason": reason, "event_id": event_id, "cost_usd": 0,
        **meta,
    })


async def finish_turn(session, *events):
    session._backend.turns.append(events)
    session._start_turn_state(input_provenance=USER)
    await session._turn_event_loop()
    if session._auto_report_task:
        await session._auto_report_task
    await session._drain_persist()
    await session._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize(("runtime", "context_pct"), [("antigravity", 37), ("hub", 97)])
async def test_terminal_413_is_visible_and_recoverable(make_session, runtime, context_pct):
    session = make_session(runtime)
    backend = session._backend
    session._retry_after_server_error = AsyncMock()
    session._rate_limit_retry = AsyncMock()
    session._auto_compact = AsyncMock()
    session._schedule_precompact_timer = Mock()

    await finish_turn(
        session,
        AgentEvent("text", "I read the sample files."),
        AgentEvent("tool_use", "read_file sample.txt"),
        terminal(
            event_id="oversized-turn", ok=False, reason="request_too_large",
            context_known=True, context_pct=context_pct, context_tokens=context_pct * 100,
            max_tokens=10_000, model_error="server_error", errors=[PROVIDER_MESSAGE + " [example body]"],
        ),
    )

    view = session.to_dict()
    diagnosis = view["runtime_error"]
    assert "HTTP 413" in diagnosis
    assert "compact" in diagnosis and "fresh context" in diagnosis and "smaller batches" in diagnosis
    assert view["status"] == "idle" and view["runtime_connection"] == "attached"
    assert view["context_pct"] == context_pct
    assert db.get_session(session.id)["status"] == "idle"
    logs = db.get_logs(session.id)
    assert any(log["type"] == "error" and diagnosis in log["content"] for log in logs)
    assert any(log["type"] == "status" and "turn ended (request_too_large" in log["content"] for log in logs)
    assert all("[example body]" not in log["content"] and log["type"] != "provider_limit" for log in logs)
    with db._conn() as connection:
        row = connection.execute(
            "SELECT ok, stop_reason FROM turn_usage WHERE event_id = ?", ("oversized-turn",),
        ).fetchone()
    assert tuple(row) == (0, "request_too_large")
    session.on_idle.assert_awaited_once()
    _, _, texts, reason, ok = session.on_idle.await_args.args
    assert diagnosis in texts and reason == "request_too_large" and ok is False
    session._retry_after_server_error.assert_not_called()
    session._rate_limit_retry.assert_not_called()
    session._auto_compact.assert_not_called()
    session._schedule_precompact_timer.assert_not_called()
    assert session._session_limit_hit is False
    assert await session._run_scheduled_compact() == {"ok": False, "deferred": True}
    if runtime == "antigravity":
        result = await session.compact()
        assert result["ok"] is False and "antigravity_interactive_only" in result["error"]
        assert not backend.sent

    # A transport check and an interrupted follow-up do not establish recovery.
    assert await session._ensure_backend(activate=False) is backend
    await finish_turn(session, terminal(event_id="interrupted-turn", ok=False, reason="interrupted"))
    assert session.to_dict()["runtime_error"] == diagnosis

    await finish_turn(session, terminal(event_id="smaller-turn", ok=True, reason="end_turn"))
    assert session.to_dict()["runtime_error"] is None


@pytest.mark.asyncio
async def test_assistant_text_does_not_create_a_413_status(make_session):
    session = make_session("antigravity")
    await finish_turn(
        session,
        AgentEvent("text", PROVIDER_MESSAGE),
        terminal(event_id="assistant-quote", ok=True, reason="end_turn"),
    )
    assert session.to_dict()["runtime_error"] is None
    assert session._last_turn_ok is True
    assert any(log["type"] == "text" and log["content"] == PROVIDER_MESSAGE for log in db.get_logs(session.id))


@pytest.mark.asyncio
async def test_connection_and_writer_failures_take_precedence(make_session):
    session = make_session("hub")
    await finish_turn(session, terminal(event_id="failed-turn", ok=False, reason="request_too_large"))
    diagnosis = session.to_dict()["runtime_error"]
    session._runtime_error = "example connection failure"
    assert session.to_dict()["runtime_error"] == "example connection failure"
    assert session.to_dict()["runtime_connection"] == "failed"
    with pytest.raises(RuntimeError, match="example connection failure"):
        await session._ensure_backend(activate=False)

    writer_error = Mock()
    writer_error.envelope.return_value = {"code": "writer_conflict"}
    session._writer_health_error = Mock(return_value=writer_error)
    assert session.to_dict()["runtime_error"] == {"code": "writer_conflict"}
    assert session.to_dict()["runtime_connection"] == "writer_conflict"
    session._writer_health_error.return_value = None
    session._runtime_error = ""
    assert "HTTP 413" in diagnosis
    assert session.to_dict()["runtime_error"] == diagnosis
    session._cancel_precompact_timer("restart_cli")
    assert session.to_dict()["runtime_error"] == diagnosis
    session._cancel_precompact_timer("session_clear")
    assert session.to_dict()["runtime_error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["antigravity", "hub"])
async def test_compact_draft_413_preserves_context_without_retry(make_session, runtime):
    session = make_session(runtime)
    session._last_context = {"percentage": 37, "total_tokens": 3700, "max_tokens": 10_000, "known": True}
    context = session._last_context.copy()
    backend = session._backend
    backend.turns.append([
        AgentEvent("text", "Incomplete example draft"),
        AgentEvent("error", "[example body]"),
        terminal(event_id="compact-draft", ok=False, reason="request_too_large", session_id="unexpected-id"),
    ])
    session._make_backend = Mock(side_effect=AssertionError("compact tried to start another turn"))

    result = await asyncio.wait_for(session.compact(provenance=USER), timeout=1)
    await session._await_log_futures()

    assert result["ok"] is False and "HTTP 413" in result["error"]
    assert session.to_dict()["runtime_error"] == result["error"]
    assert session.session_id == "example-thread" and session._last_context == context
    assert session.status == AgentStatus.IDLE and not session._compacting
    assert len(backend.sent) == 1
    session._make_backend.assert_not_called()
    assert all("[example body]" not in log["content"] for log in db.get_logs(session.id))


@pytest.mark.asyncio
async def test_compact_audit_413_stops_before_final_or_ack(make_session, monkeypatch):
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "1")
    session = make_session("hub")
    session._log("user_message", "Review the example files.", provenance=USER)
    await session._await_log_futures()
    backend = session._backend
    backend.turns.extend([
        [AgentEvent("text", "Example draft"), terminal(event_id="draft", ok=True, reason="end_turn")],
        [
            AgentEvent("error", "[example audit body]"),
            terminal(event_id="audit", ok=False, reason="request_too_large"),
        ],
    ])
    session._make_backend = Mock(side_effect=AssertionError("compact tried to start an acknowledgement"))

    result = await asyncio.wait_for(session.compact(provenance=USER), timeout=5)
    await session._await_log_futures()

    assert result["ok"] is False and "HTTP 413" in result["error"]
    assert session.to_dict()["runtime_error"] == result["error"]
    assert session.session_id == "example-thread" and not session._compacting
    assert len(backend.sent) == 2
    session._make_backend.assert_not_called()
    assert all("[example audit body]" not in log["content"] for log in db.get_logs(session.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["antigravity", "hub"])
@pytest.mark.parametrize("ack_ok", [False, True])
async def test_compact_ack_disposition(make_session, monkeypatch, runtime, ack_ok):
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")
    session = make_session(runtime)
    session._last_context = {"percentage": 37, "total_tokens": 3700, "max_tokens": 10_000, "known": True}
    session.last_summary = "Existing summary"
    await finish_turn(
        session,
        terminal(event_id="original-failure", ok=False, reason="request_too_large",
                 context_known=True, context_tokens=3700, max_tokens=10_000),
    )
    context = session._last_context.copy()
    previous = session._backend
    previous.turns.append([
        AgentEvent("text", "Example draft"),
        terminal(event_id="draft", ok=True, reason="end_turn", session_id="example-thread"),
    ])
    ack_backend = OfflineBackend()
    ack_backend.turns.append([
        terminal(
            event_id="compact-ack", ok=ack_ok,
            reason="end_turn" if ack_ok else "request_too_large", session_id="example-candidate",
            context_known=True, context_tokens=100, max_tokens=10_000,
        ),
    ])
    session._make_backend = Mock(return_value=ack_backend)

    result = await asyncio.wait_for(session.compact(provenance=USER), timeout=5)
    await session._drain_persist()
    await session._await_log_futures()

    assert len(previous.sent) == len(ack_backend.sent) == 1
    assert session._compacting is False and session.status == AgentStatus.IDLE
    assert result["ok"] is ack_ok
    if ack_ok:
        assert session.to_dict()["runtime_error"] is None
        assert session.session_id == "example-candidate"
        assert session.last_summary == "Example draft"
        assert len(session.session_id_history) == 1
    else:
        assert "HTTP 413" in result["error"]
        assert session.to_dict()["runtime_error"] == result["error"]
        assert session.session_id == "example-thread" and session._last_context == context
        assert db.get_session(session.id)["session_id"] == "example-thread"
        assert session.last_summary == "Existing summary"
        assert not session.session_id_history
