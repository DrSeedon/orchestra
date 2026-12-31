"""Mutation admission, non-disclosing diagnostics and recovery through the stdio boundary."""

from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app import db, mcp_proof, mcp_stdio as m, pipeline, task_completion, tm
from app.routes.tm import router
from tests.test_mcp_ergonomics_pr1 import root
from tests.test_task_completion import bound

COMPLETE = dict(task_id="V-1", outcome="reported", evidence_id="run", request_key="one")
SPAWN = dict(name="w", task="review", repo_path="/project", model="hubastra", task_id="V-1")


@pytest.fixture
def api(root, monkeypatch):
    mock = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(m, "_api", mock)
    return mock


@pytest.fixture(params=["direct", "wrapped"])
def call(request):
    async def dispatch(name, args):
        if request.param == "wrapped":
            return await m.mcp.call_tool("orchestra_tool_call", {"tool": name, "arguments": args})
        return await m.mcp.call_tool(name, args)
    return dispatch


@pytest.mark.asyncio
@pytest.mark.parametrize("query,first", [
    ("task_complete", "complete_task"), ("create_task", "task_create"),
    ("list_tasks", "task_list"), ("list_task", "task_list"), ("send_mesage", "send_message"),
])
async def test_suggestions(root, query, first):
    direct = await m.mcp.call_tool(query, {})
    described = await m.mcp.call_tool("orchestra_tool_describe", {"tool": query})
    names = direct.structuredContent["error"]["details"]["suggestions"]
    assert names == described.structuredContent["error"]["details"]["suggestions"]
    assert names[0] == first and len(set(names)) == len(names) <= 3


@pytest.mark.asyncio
async def test_visibility_and_policy_precede_argument_checks(api, monkeypatch):
    monkeypatch.setattr(m, "DISABLED_TOOLS", ["complete_task"])
    for tool, query in [("complete_task", "task_complete"), ("restart_orchestra", "orchestra_restart")]:
        if tool == "restart_orchestra":
            monkeypatch.setattr(m, "ROLE", "worker")
        result = await m.mcp.call_tool("orchestra_tool_describe", {"tool": query})
        assert tool not in result.structuredContent["error"]["details"]["suggestions"]
        denied = await m.mcp.call_tool("orchestra_tool_call", {"tool": tool, "arguments": "null"})
        error = denied.structuredContent["error"]
        assert error["code"] == "tool_not_allowed" and error["details"]["kind"] == "policy_hidden"
    retired = {"tool": "update_progress", "arguments": "null"}
    assert "retired" in (await m.mcp.call_tool("orchestra_tool_call", retired)).content[0].text
    refuse = m.ApiToolError("acp_mcp_turn_refused", "no turn")
    monkeypatch.setattr(m, "_require_active_acp_turn", AsyncMock(side_effect=refuse))
    for name, args in [("orchestra_tool_call", retired), ("update_progress", {}), ("complete_task", {})]:
        result = await m.mcp.call_tool(name, args)
        assert result.structuredContent["error"]["code"] == refuse.code
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,field", [
    ("complete_task", {}, "task_id"),
    ("complete_task", dict(COMPLETE, task_id=" "), "task_id"),
    ("complete_task", dict(COMPLETE, expected_revision="null"), "expected_revision"),
    ("task_update", dict(par="V-1", expected_revision=" NULL "), "expected_revision"),
    ("spawn_worker", dict(SPAWN, effort="null"), "effort"),
    ("change_worker_model", dict(name="w", model="hubastra", effort="null"), "effort"),
    ("kill_worker", dict(name="w", force="true"), "force"),
    ("kill_worker", dict(name="w", force="0"), "force"),
    ("merge_worker", dict(name="w", auto_archive="false"), "auto_archive"),
    ("merge_worker", dict(name="w", waive_diff_budget="1"), "waive_diff_budget"),
])
async def test_preparse_guards(api, call, name, args, field):
    result = await call(name, args)
    error = result.structuredContent["error"]
    assert result.isError and error["details"]["field"] == field
    assert error["code"] == "invalid_argument"
    assert field in result.content[0].text
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [["private-marker"], "private-marker", "A" * 64])
async def test_bad_revision_never_reaches_parser(api, call, revision, monkeypatch):
    parser = AsyncMock()
    monkeypatch.setattr(m.FastMCP, "call_tool", parser)
    result = await call("complete_task", dict(COMPLETE, expected_revision=revision))
    assert result.structuredContent["error"]["code"] == "INVALID_COMPLETION_REVISION_FORMAT"
    assert "expected_revision" in result.content[0].text and "private-marker" not in result.model_dump_json()
    parser.assert_not_awaited()
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrapper_preparse(api):
    for tool, args in [("bg_list", " NuLL "), ("kill_worker", '{"name":"w","force":"true"}')]:
        result = await m.mcp.call_tool("orchestra_tool_call", {"tool": tool, "arguments": args})
        assert result.structuredContent["error"]["code"] == "invalid_argument"
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [["app"], '["app"]'])
async def test_unknown_keys_are_observed_once_without_values(api, caplog, owned):
    counts = m.UNKNOWN_ARGUMENT_COUNTS.copy()
    args = {"name": "w", "owned_dirs": owned, "toolSummary": "private-marker", "extra": 1234567}
    for name, payload in [("set_worker_owned_dirs", args), ("orchestra_tool_call", {
        "tool": "set_worker_owned_dirs", "arguments": args, "toolSummary": "private-marker",
    })]:
        result = await m.mcp.call_tool(name, payload)
        assert not result.isError
        assert api.await_args.kwargs["json"]["owned_dirs"] == ["app"]
    assert m.UNKNOWN_ARGUMENT_COUNTS - counts == {"set_worker_owned_dirs": 2, "orchestra_tool_call": 1}
    assert caplog.text.count("toolSummary") == 3 and caplog.text.index("extra") < caplog.text.index("toolSummary")
    assert "private-marker" not in caplog.text and "1234567" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,hint", [
    ("delivery_id", "slug", "omit"), ("mcp_servers", "[]", "json object"),
    ("mcp_servers", "invalid", "json object"), ("mcp_servers", {}, "json object"),
])
async def test_fixed_hints_survive_text_only_clients(api, call, field, value, hint):
    result = await call("spawn_worker", {**SPAWN, field: value})
    error = result.structuredContent["error"]
    assert error["details"]["hint"] in result.content[0].text
    assert hint in error["details"]["hint"].lower()
    if field == "delivery_id":
        assert error["message"] == "delivery_id must be a UUID"
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_hint(api):
    result = await m.mcp.call_tool("send_message", {"to": "peer", "message": "ok", "delivery_id": "slug"})
    assert "omit" in result.content[0].text.lower() and "UUID" in result.content[0].text
    api.assert_not_awaited()


def test_standalone_revision_hint(bound):
    with pytest.raises(ValueError) as caught:
        tm.api_update_task("V-1", project="local", title="edit", expected_revision="a" * 64)
    assert all(term in str(caught.value) for term in ("parent", "standalone", "accept_action", "expected_revision"))


@pytest.mark.asyncio
async def test_watcher_hint(api):
    api.side_effect = m.ApiToolError("http_4xx", "pattern is required", status=400)
    result = await m.mcp.call_tool("bg_create", {"type": "command", "command": "echo ok"})
    assert 'type="run"' in result.content[0].text and "command" in result.content[0].text


def test_recovery_lists():
    with pytest.raises(ValueError) as caught:
        db.parse_log_kinds("bad1,bad2,bad3,bad4,bad5,bad6,all")
    text = str(caught.value)
    assert text.startswith("unknown kinds: bad1, bad2, bad3, bad4, bad5") and "bad6" not in text
    assert "all" in text and "alone" in text and all(k in text for k in db.LOG_SEARCH_KINDS)
    with pytest.raises(ValueError) as caught:
        pipeline.validate_spawn("default", "orchestrator", "auditor")
    assert all(k in str(caught.value) for k in ("worker", "full-cycle", "task"))


@pytest.fixture
def completion_api(root, monkeypatch):
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(m, "_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(m, "SESSION_ID", "parent")
    monkeypatch.setattr(m, "_MCP_PROOF", mcp_proof.issue_mcp_proof("parent"))
    monkeypatch.setattr(m, "_transport_options", lambda path: {"transport": httpx.ASGITransport(app=app)})


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,status,code,terms", [
    ({"evidence_id": "bad value"}, 400, "INVALID_COMPLETION_EVIDENCE", ["task_run_id", "candidate"]),
    ({"evidence_id": "bad value", "outcome": "verified"}, 400, "INVALID_COMPLETION_EVIDENCE",
     ["verification operation ID"]),
    ({"evidence_id": "", "outcome": "verified"}, 422, "INVALID_COMPLETION_EVIDENCE",
     ["verification operation ID"]),
    ({"expected_revision": "a" * 64, "evidence_id": "candidate:1"}, 400, "REVISION_REQUIRES_REPORTED_RUN",
     ["reported", "expected_revision"]),
])
async def test_completion_causes(completion_api, changes, status, code, terms):
    result = await m.mcp.call_tool("complete_task", {**COMPLETE, **changes})
    error = result.structuredContent["error"]
    assert error["status"] == status and error["code"] == code
    assert all(t in result.content[0].text for t in terms)


@pytest.mark.asyncio
async def test_unexpected_value_error_stays_generic(completion_api, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("private-marker")

    monkeypatch.setattr(task_completion, "complete_task", fail)
    result = await m.mcp.call_tool("complete_task", COMPLETE)
    assert result.structuredContent["error"]["message"] == "invalid task completion request"
    assert "private-marker" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["expected_revision", "evidence_id", "unexpected"])
async def test_http_422_has_no_untrusted_content(root, monkeypatch, caplog, field):
    marker = "private-marker"
    payload = {"detail": [{"loc": ["body", field], "input": marker, "msg": marker}],
               "result": marker, "delivery_id": marker, "request_id": marker}
    transport = httpx.MockTransport(lambda req: httpx.Response(422, json=payload))
    monkeypatch.setattr(m, "_transport_options", lambda path: {"transport": transport})
    result = await m.mcp.call_tool("complete_task", COMPLETE)
    error = result.structuredContent["error"]
    assert error["status"] == 422 and "response_body" not in error["details"]
    assert marker not in result.model_dump_json() + caplog.text
    if field == "expected_revision":
        assert error["code"] == "INVALID_COMPLETION_REVISION_FORMAT"


@pytest.mark.asyncio
async def test_taskless_archive_omits_outcome(api):
    api.return_value = {"result": {"operation_state": "SUCCEEDED", "operation_id": "op"}}
    result = await m.mcp.call_tool("merge_worker", {"name": "w", "auto_archive": True})
    assert not result.isError
    body = api.await_args.kwargs["json"]
    assert body["auto_archive"] and "task_outcome" not in body
    assert "omit task_outcome" in m.merge_worker.__doc__
    api.side_effect = m.ApiToolError("INVALID_AUTO_ARCHIVE", "conflict", status=400, result={
        "operation_state": "FAILED", "error": {"code": "INVALID_AUTO_ARCHIVE", "message": "conflict"},
    })
    refused = await m.mcp.call_tool("merge_worker", {"name": "w", "auto_archive": True, "next_task_id": "1"})
    assert refused.isError and "omit task_outcome" in refused.content[0].text
