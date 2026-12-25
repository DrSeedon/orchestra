"""Codex app-server MCP completions through the session and runner log paths."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import db
from app.backend_codex import CodexBackend
from app.session import AgentSession
from scripts import tool_errors_digest as digest


TIMEOUT = "transport_timeout: ReadTimeout"
ERROR = {"code": "transport_timeout", "message": "ReadTimeout"}
CONTENT = [{"type": "text", "text": TIMEOUT}]


def item(**fields):
    return {
        "type": "mcpToolCall", "server": "orchestra", "tool": "list_agents",
        "id": "call", "arguments": {}, "status": "completed", "error": None,
        "result": {"content": CONTENT}, **fields,
    }


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "session.db")
    return CodexBackend(model="gpt-6-luna", cwd=str(tmp_path))


@pytest.mark.parametrize("fields", [
    {"status": "failed"},
    {"status": "failed", "result": {"content": CONTENT, "isError": False}},
    {"result": {"content": CONTENT, "isError": True}},
    {"result": {"content": [], "structuredContent": {"result": None, "error": ERROR}}},
    {"result": {"content": CONTENT, "structuredContent": {"error": TIMEOUT}}},
])
def test_failure_signals_keep_one_linked_result(backend, fields):
    use, result = backend._item_completed(item(**fields))
    assert use.type == "tool_use" and result.type == "tool_result"
    assert result.content == TIMEOUT
    assert result.metadata["is_error"] is True
    for event in (use, result):
        assert event.metadata["tool_use_id"] == "call"
        assert event.metadata["tool_name"] == "mcp__orchestra__list_agents"


@pytest.mark.parametrize("result", [None, {"content": CONTENT, "isError": True}])
def test_native_error_keeps_diagnostic_without_a_second_result(backend, result):
    events = backend._item_completed(item(error={"message": TIMEOUT}, result=result))
    assert [event.type for event in events] == ["tool_use", "tool_result", "error"]
    assert events[1].content == events[2].content == TIMEOUT
    assert events[1].metadata["is_error"] is True


def test_native_error_preserves_distinct_result_content(backend):
    _, result, error = backend._item_completed(item(
        error={"message": TIMEOUT}, result={"content": [{"type": "text", "text": "partial"}]},
    ))
    assert result.content == f"{TIMEOUT}\npartial"
    assert error.content == TIMEOUT


def test_failed_without_payload_still_reports_a_failure(backend):
    _, result = backend._item_completed(item(status="failed", result=None))
    assert result.type == "tool_result" and result.metadata["is_error"] is True
    assert result.content


def test_other_servers_own_their_structured_schema(backend):
    result = {"content": CONTENT, "structuredContent": {"error": ERROR}}
    _, event = backend._item_completed(item(server="example", result=result))
    assert event.metadata["is_error"] is False
    assert event.metadata["tool_name"] == "mcp__example__list_agents"


@pytest.mark.parametrize("fields", [
    {},
    {"structuredContent": {"result": {"error": ERROR, "isError": True}, "error": None}},
    {"structuredContent": {"result": "partial", "error": ERROR}, "isError": False},
    {"isError": "false", "structuredContent": None},
])
def test_success_does_not_infer_failure_from_text_or_domain_data(backend, fields):
    link = {"type": "resource_link", "uri": "file:///example", "name": "example"}
    _, result = backend._item_completed(item(result={"content": [*CONTENT, link], **fields}))
    assert result.metadata["is_error"] is False
    assert result.content == f"{TIMEOUT}\n{link}"


@pytest.mark.asyncio
async def test_session_logs_and_digest_with_runner_replay(backend, tmp_path):
    from app.mcp_stdio import mcp_tool_result

    db.init_db()
    now = datetime.now(timezone.utc)
    session = AgentSession(
        id="session", name="worker", scope="/example", cwd=str(tmp_path),
        created_at=now, system_prompt="", backend_type="codex", model=backend.model,
    )
    db.save_session(session._to_db_dict())
    backend.app_session_id = session.id

    # A direct success containing the exact diagnostic, and a native failure.
    for call_id, status in (("ok", "completed"), ("failed", "failed")):
        for event in backend._item_completed(item(id=call_id, status=status)):
            session._handle_event(event)

    # Project the stdio response onto the app-server McpToolCallResult fields.
    response = mcp_tool_result(error=ERROR, is_error=True).model_dump(mode="json", by_alias=True)
    assert response["isError"] is True
    result = {key: response.get(key) for key in ("content", "structuredContent", "_meta")}
    call = item(id="structured", tool="bg_create", result=result)
    for seq, method in enumerate(("item/started", "item/completed"), 1):
        wire = call if seq == 2 else {**call, "status": "inProgress", "result": None}
        frame = {"method": method, "params": {"item": wire, "turnId": "turn"}}
        meta = {"turn_id": "runner-turn", "seq": seq}
        events = await backend._commit_runner_events(meta, backend._convert_notification(frame), frame)
        assert [event.type for event in events] == ["tool_use" if seq == 1 else "tool_result"]
        session._handle_event(events[0])
    replay = await backend._commit_runner_events(meta, backend._convert_notification(frame), frame)
    assert replay == []
    # Redelivery to the session after the runner has already committed the log.
    session._handle_event(events[0])
    await asyncio.gather(*tuple(session._log_futures))

    agents = "mcp__orchestra__list_agents"
    jobs = "mcp__orchestra__bg_create"
    with db._conn() as conn:
        logs = conn.execute("""
            SELECT tool_use_id, tool_name, tool_is_error, content
            FROM logs WHERE type='tool_result' ORDER BY tool_use_id
        """)
        assert list(map(tuple, logs)) == [
            ("failed", agents, 1, TIMEOUT), ("ok", agents, 0, TIMEOUT),
            ("structured", jobs, 1, TIMEOUT),
        ]
        rows = conn.execute("""
            SELECT runtime, tool_use_id, tool_name, error_text FROM tool_errors ORDER BY tool_use_id
        """)
        assert list(map(tuple, rows)) == [
            ("codex", "failed", agents, TIMEOUT), ("codex", "structured", jobs, TIMEOUT),
        ]
        _, counts, sessions = digest.collect(conn, now - timedelta(hours=1), now + timedelta(hours=1))
        assert counts == {("codex", "transport"): 2}
        assert sessions["codex", "transport"] == {(session.scope, session.name)}
