import json
from unittest.mock import Mock

import pytest

from app import db
from app.acp_tools import ToolReducer
from app.events import AgentEvent
from app.session import AgentSession
from tests.test_antigravity_acp import stand, turn, end


def result(reducer, **patch):
    event, text, meta = reducer.apply({"toolCallId": "id", **patch})[-1]
    assert event == "tool_result"
    return AgentEvent(event, text, metadata=meta)


@pytest.fixture
def collect():
    db.init_db()
    session = Mock(backend_type="antigravity", scope="/scope", _tool_names_by_id={})
    session.name = "worker"
    session._submit_db_write.side_effect = lambda operation, *a, **kw: operation(*a, **kw)

    def apply(event):
        # End processing after collection via the normal ephemeral subagent path.
        event.metadata["subagent_id"] = "child"
        AgentSession._handle_event(session, event)
        with db._conn() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM tool_errors")]
    return apply


@pytest.mark.parametrize("blank", [None, {}, {"output": ""}, []])
def test_failure_revisions_enrich_same_row(collect, blank):
    reducer = ToolReducer()
    first, = collect(result(reducer, name="run_command", status="failed", rawOutput=blank))
    marker, payload = first["error_text"].split(" ", 1)
    assert marker == "FAILED_NO_DIAGNOSTIC"
    assert json.loads(payload) == {"source": "acp", "tool": "run_command", "revision": 1}
    with db._conn() as conn:
        conn.execute("UPDATE tool_errors SET ts = '2000-01-01'")
    enriched, = collect(result(reducer, rawOutput={"exitCode": 7, "stderr": "denied"}))
    assert enriched["id"] == first["id"] and enriched["ts"] == "2000-01-01"
    header, text = enriched["error_text"].split("\n", 1)
    assert json.loads(header)["exitcode"] == 7 and "denied" in text
    assert collect(result(reducer, rawOutput={})) == [enriched]


def test_empty_legacy_row_recovery_and_runtime_isolation():
    db.init_db()
    for runtime in ("antigravity", "codex"):
        assert db.tool_error_add("w", "", "tool", "", runtime=runtime, tool_use_id="id")
    assert not db.tool_error_add("w", "", "tool", "reason", runtime="antigravity", tool_use_id="id")
    with db._conn() as conn:
        assert dict(conn.execute("SELECT runtime, error_text FROM tool_errors")) == {
            "antigravity": "reason", "codex": "",
        }


def test_structured_content_and_metadata(collect):
    row, = collect(result(
        ToolReducer(), status="failed", name="call_mcp_tool",
        content=[{"type": "error", "error": {"code": -32000, "message": "refused"}}],
        _meta={"ServerName": "orchestra_deadbeef", "ToolName": "merge_worker"},
    ))
    header, text = row["error_text"].split("\n", 1)
    assert json.loads(header)["tool"] == "mcp__orchestra__merge_worker"
    assert json.loads(header)["code"] == -32000 and "refused" in text


def test_empty_success_is_never_collected(collect):
    assert collect(result(ToolReducer(), status="completed")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_prompt_guidance(stand, managed):
    db.init_db()
    backend = stand.backend(role="")
    if managed:
        backend.app_session_id = "managed-app"
    assert end(await turn(backend, "first")).metadata["ok"]
    first = next(row["role"] for row in stand.trace() if row["method"] == "prompt_start")
    if managed:
        registration = next(row for row in stand.trace() if row["method"] == "session/new")
        server = registration["params"]["mcpServers"][0]["name"]
        assert f"mcp_{server}_send_message" in first
        assert "Native send_message only knows local subagent conversation IDs" in first
    else:
        assert f"{backend.cwd}/path/to/file" in first
        assert "read_file, edit_file and write_file require absolute paths" in first


def test_bridge_redacts_failure_metadata_and_keeps_stable_identity():
    from tests.test_antigravity_acp_steer import _FakeSteerOwner, _make_backend

    backend = _make_backend(_FakeSteerOwner())
    backend._tools = ToolReducer()
    backend._turn_id = "turn"
    backend._secrets = ["fixture-sensitive-value"]
    backend._update({"sessionUpdate": "tool_call", "toolCallId": "id", "status": "failed"})
    backend._queue.get_nowait()  # tool_use
    first = backend._queue.get_nowait()
    backend._update({
        "sessionUpdate": "tool_call_update", "toolCallId": "id",
        "_meta": {"error": {"code": 42, "message": "refused fixture-sensitive-value"}},
    })
    late = backend._queue.get_nowait()
    assert first.metadata["tool_use_id"] == late.metadata["tool_use_id"]
    assert late.metadata["acp_revision"] > first.metadata["acp_revision"]
    assert "refused [redacted]" in late.metadata["acp_error_text"]
    assert "fixture-sensitive-value" not in late.metadata["acp_error_text"]
