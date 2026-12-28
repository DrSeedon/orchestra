import json
from contextlib import closing

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from app import mcp_stdio as mcp
from app.tool_output_compactor import ToolResultStore


@pytest.fixture(autouse=True)
def isolated_archive(monkeypatch):
    with closing(ToolResultStore()) as store:
        monkeypatch.setattr(mcp, "TOOL_RESULTS", store)
        monkeypatch.setattr(mcp, "SCOPE", "/example")
        monkeypatch.setattr(mcp, "SESSION_ID", "test-session")
        monkeypatch.setattr(mcp, "ROLE", "orchestrator")
        monkeypatch.setattr(mcp, "ACCESS_MODE", "full")
        monkeypatch.setattr(mcp, "DISABLED_TOOLS", [])
        monkeypatch.setattr(mcp, "_MCP_PROOF", "")
        monkeypatch.setattr(mcp, "_ACP_MCP_GUARD", False)
        yield


async def _call(name, arguments=None):
    handler = mcp.mcp._mcp_server.request_handlers[CallToolRequest]
    response = await handler(CallToolRequest(
        params=CallToolRequestParams(name=name, arguments=arguments or {}),
    ))
    return response.root


def _receipt(text):
    assert len(text) <= 12_000
    receipt = json.loads(text)
    assert receipt["result_id"]
    assert "read_log_result_page(" in receipt["read_with"]
    assert receipt["complete"] is False
    assert receipt["next_cursor"] == 0
    return receipt


async def _read_all(receipt):
    pages = []
    cursor = receipt["next_cursor"]
    while cursor is not None:
        response = await _call("read_log_result_page", {
            "result_id": receipt["result_id"], "cursor": cursor, "limit": 12_000,
        })
        assert not response.isError
        page = json.loads(response.content[0].text)
        assert page["result_id"] == receipt["result_id"]
        assert page["cursor"] == cursor
        pages.append(page["text"])
        cursor = page["next_cursor"]
        assert page["complete"] == (cursor is None)
    text = "".join(pages)
    assert len(text) == receipt["total_chars"]
    return text


def _mock_api(monkeypatch, responses):
    async def api(method, path, **kwargs):
        assert method == "GET"
        return responses[path]

    monkeypatch.setattr(mcp, "_api", api)


@pytest.mark.asyncio
async def test_exact_limit_and_escaped_receipt(monkeypatch):
    original = "error " + '\t"é\\' * 10_000
    at_limit = original[:12_000]
    assert mcp._present_bounded_output(at_limit) == at_limit
    just_over_limit = original[:12_001]
    assert await _read_all(_receipt(mcp._present_bounded_output(just_over_limit))) == just_over_limit
    receipt = _receipt(mcp._present_bounded_output(original))
    for key in ("SCOPE", "SESSION_ID"):
        with monkeypatch.context() as caller:
            caller.setattr(mcp, key, "other")
            failure = await _call("read_log_result_page", {"result_id": receipt["result_id"]})
            assert failure.isError
            assert failure.structuredContent["error"]["code"] == "tool_result_unavailable"
    assert await _read_all(receipt) == original


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "arguments", "path"), [
    ("search_logs", {"query": "example"}, "/api/logs/search"),
    ("get_log_context", {"log_id": 17}, "/api/logs/17/context"),
])
async def test_log_tools_preserve_short_json_and_paginate_both_levels(monkeypatch, name, arguments, path):
    row = {"id": 17, "content": "status ✓", "metadata": {"source": "example"}}
    payload = {"logs": [row], "scan_truncated": False}
    _mock_api(monkeypatch, {path: payload})
    short_result = await _call(name, arguments)
    assert not short_result.isError
    assert short_result.content[0].text == json.dumps(payload, ensure_ascii=False)
    assert json.loads(short_result.content[0].text) == payload

    raw_content = "original message café\n" * 2_000
    row["content"] = raw_content
    row["metadata"]["source"] = 'café"\\' * 7_000
    long_result = await _call(name, arguments)
    assert not long_result.isError
    archived = json.loads(await _read_all(_receipt(long_result.content[0].text)))
    leaf = archived["logs"][0]["content"]
    assert len(leaf) <= 12_000
    assert await _read_all(_receipt(leaf)) == raw_content
    assert archived == {**payload, "logs": [{**row, "content": leaf}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("dirty", [False, True])
async def test_worker_wip_preserves_header_and_archives_the_original(monkeypatch, dirty):
    head = "a" * 40
    review = {"changed_after_review": ["notes.md"]}
    readiness = {"worker_head": head, "worker_dirty": dirty}
    wip = {
        "readiness": readiness, "review": review, "worker_head": head,
        "status": "idle", "base_ref": "base", "uncommitted": ["notes.md"] if dirty else [],
    }
    _mock_api(monkeypatch, {"/api/sessions/test-worker/wip": wip})
    args = {"name": "test-worker"}
    readiness_line = "Merge readiness: " + json.dumps(readiness)
    head_line = f"Accept exact expected_head={head} with an acceptance_note."
    header = (
        "WIP for 'test-worker' | idle (vs base):" if dirty
        else "'test-worker' | idle: clean — no uncommitted changes, no unmerged commits (vs base)"
    )

    def expected():
        review_line = "Work review (advisory; not a merge permit): " + json.dumps(review, ensure_ascii=False)
        lines = [readiness_line, review_line, head_line, header]
        if dirty:
            lines.append("  Uncommitted (1): notes.md")
        return "\n".join(lines)

    short_result = await _call("worker_wip", args)
    assert not short_result.isError
    assert short_result.content[0].text == expected()

    review["changed_after_review"] = [f"file-{index}-" + "é" * 200 for index in range(200)]
    long_result = await _call("worker_wip", args)
    assert not long_result.isError
    receipt = _receipt(long_result.content[0].text)
    assert receipt["preview"].splitlines()[:3] == [readiness_line, head_line, header]
    assert await _read_all(receipt) == expected()


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "arguments", "path", "rows", "expected"), [
    ("list_agents", {}, "/api/sessions",
     lambda value: [{"name": "test-worker", "description": value}],
     lambda value: f'## Your workers\n⚪ ⚙️ **test-worker** | ? | ? | "{value}"'),
    ("list_orchestrators", {}, "/api/orchestrators",
     lambda value: [{"name": "lead", "scope": "/example", "description": value}],
     lambda value: f'🎯 **lead** | ? | example | $0.0000 | "{value}"'),
    ("task_list", {}, "/api/tm/tasks", lambda value: [{"title": value}],
     lambda value: json.dumps([{"title": value}], ensure_ascii=False)),
    ("bg_list", {}, "/api/bg/jobs",
     lambda value: [{"id": "job", "type": "run", "status": "running", "target_name": value}],
     lambda value: f"🚀 **job** | run | running | → {value}"),
    ("temp_rule_list", {}, "/api/temp-rules", lambda value: [{
        "id": "rule", "status": "active", "overdue": False, "project": "example",
        "targets": "all", "mode": "always", "expires_at": "", "author_name": "lead",
        "text": value, "reason": "",
    }], lambda value: f"rule [active] project=example targets=all mode=always date=none by=lead: {value} (reason: -)"),
    ("get_worker_logs", {"name": "test-worker"}, "/api/sessions/test-worker/logs",
     lambda value: [{"type": "error", "content": value}], lambda value: f"❌ error: {value}"),
])
async def test_formatted_tools_preserve_short_text_and_paginate_long_text(
    monkeypatch, name, arguments, path, rows, expected,
):
    value = 'café "example" \\'
    responses = {"/api/role-icons": {}, "/api/tm/tasks": [], path: rows(value)}
    _mock_api(monkeypatch, responses)
    short_result = await _call(name, arguments)
    assert not short_result.isError
    assert short_result.content[0].text == expected(value)

    value *= 2_500
    responses[path] = rows(value)
    long_result = await _call(name, arguments)
    assert not long_result.isError
    assert await _read_all(_receipt(long_result.content[0].text)) == expected(value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "path", "array_text"), [
    ("skill_search", None, False),
    ("list_timers", "/api/timers", True),
    ("list_approvals", "/api/approvals", True),
    ("list_pending_deliveries", "/api/pending-deliveries", False),
    ("outbox_list", "/api/outbox", True),
])
async def test_native_list_tools_keep_short_mcp_shape_and_archive_long_json(monkeypatch, name, path, array_text):
    row = {"description": 'café "example" \\'}
    records = [row]
    payload = {"deliveries": records} if name == "list_pending_deliveries" else records
    if path:
        _mock_api(monkeypatch, {path: payload})
    else:
        monkeypatch.setattr(mcp.mcp_skills, "search", lambda scope, query: records)

    short_result = await _call(name)
    assert not short_result.isError
    assert short_result.structuredContent == {"result": payload, "error": None}
    if array_text:
        expected = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
    else:
        expected = json.dumps(row if name == "skill_search" else payload, ensure_ascii=False, indent=2)
    assert [block.text for block in short_result.content] == [expected]

    records.extend({"description": f"{index} " + row["description"] * 500} for index in range(5))
    long_result = await _call("orchestra_tool_call", {"tool": name})
    assert not long_result.isError
    receipt = _receipt(long_result.content[0].text)
    assert long_result.structuredContent == {"result": receipt, "error": None}
    assert await _read_all(receipt) == json.dumps(payload, ensure_ascii=False, indent=2)
