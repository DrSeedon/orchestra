"""Registered MCP calls through the offline session API and real admission gates."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app import db, manager, mcp_stdio, models
from tests.test_mcp_relay_boundary import (
    BASE_MODEL, STUDIO_TOKENS, _seed_worker, _stable_worker_quota, boundary,
)


SPAWN = "spawn_worker"
CHANGE = "change_worker_model"
OPUS = "hub-claude-opus-5-6"
SONNET = "hub-claude-sonnet-5-6"


@pytest.fixture(autouse=True)
def isolate_optional_mcp_diagnostics(monkeypatch):
    monkeypatch.setattr(mcp_stdio, "LOOP_DETECT_ENABLED", False)


async def _call(boundary, tool, model, **options):
    args = {"name": "test-worker", "model": model, **options}
    if tool == SPAWN:
        args.update(task="Review synthetic code", repo_path=boundary.scope)
    else:
        await _seed_worker(boundary)
    return await mcp_stdio.mcp.call_tool(tool, args)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [SPAWN, CHANGE])
@pytest.mark.parametrize("alias", ["hubopus", "hubopus5.6", OPUS])
@pytest.mark.parametrize("effort", [None, "xhigh", "max"])
async def test_opus_effort_inside_studios(boundary, tool, alias, effort, monkeypatch):
    monkeypatch.delenv(STUDIO_TOKENS)
    options = {"effort": effort} if effort else {}
    reply = await _call(boundary, tool, alias, **options)

    assert not reply.isError, reply.structuredContent
    expected = (
        [("/api/sessions", 201), ("/api/sessions/test-worker/initial-deliveries", 202)]
        if tool == SPAWN else [("/api/sessions/test-worker/change-model", 200)]
    )
    assert [(path, status) for _, path, status, _ in boundary.calls] == expected
    body = boundary.bodies[0]
    assert body["model"] == alias
    if effort is None:
        assert "effort" not in body
    else:
        assert body["effort"] == effort
    worker = boundary.manager.get_by_name("test-worker", boundary.scope)
    await worker._drain_persist()
    row = db.get_session(worker.id)
    assert (row["model"], row["backend_type"], row["effort"], bool(row["effort_pinned"])) == (
        OPUS, "claude", effort or "high", effort is not None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["ordinary-projects"], indirect=True)
@pytest.mark.parametrize("tool,same_model", [(SPAWN, False), (CHANGE, False), (CHANGE, True)])
@pytest.mark.parametrize("alias,canonical,options", [
    ("hubopus", OPUS, {}),
    ("hubopus5.6", OPUS, {"effort": "xhigh"}),
    (OPUS, OPUS, {"effort": "max"}),
    ("hubsonnet", SONNET, {}),
    ("hubsonnet5.6", SONNET, {}),
    (SONNET, SONNET, {}),
    ("hub", SONNET, {}),
])
async def test_registered_tools_refuse_hub_claude_in_ordinary_scope(
    boundary, tool, same_model, alias, canonical, options, monkeypatch, _stable_worker_quota,
):
    args = {"name": "test-worker", "model": alias, **options}
    initial_row = None
    if tool == SPAWN:
        path = "/api/sessions"
        args.update(task="Review synthetic code", repo_path=boundary.scope)
    else:
        path = "/api/sessions/test-worker/change-model"
        # A previously admitted session can still exist after the studio grant is revoked.
        with monkeypatch.context() as prior_grant:
            prior_grant.setenv(STUDIO_TOKENS, Path(boundary.scope).parent.name)
            prior_grant.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", boundary.direct)
            worker = await _seed_worker(boundary, canonical if same_model else BASE_MODEL)
            await worker._drain_persist()
        initial_row = db.get_session(worker.id)
    monkeypatch.delenv(STUDIO_TOKENS)
    allocate = Mock(wraps=manager.create_worktree)
    load = AsyncMock(wraps=boundary.manager.ensure_loaded)
    monkeypatch.setattr(manager, "create_worktree", allocate)
    monkeypatch.setattr(boundary.manager, "ensure_loaded", load)
    _, quota_fetch = _stable_worker_quota
    quota_fetch.reset_mock()

    reply = await mcp_stdio.mcp.call_tool(tool, args)

    assert reply.isError
    [(method, url, status, result)] = boundary.calls
    assert (method, url, status) == ("POST", path, 409)
    assert f"{canonical} requires a designated studio project" in result["error"]
    [body] = boundary.bodies
    assert (body["scope"], body["model"], body.get("effort")) == (boundary.scope, alias, options.get("effort"))
    allocate.assert_not_called()
    load.assert_not_awaited()
    quota_fetch.assert_not_awaited()
    assert db.get_session_by_name("test-worker", boundary.scope) == initial_row


@pytest.mark.asyncio
async def test_deferred_change_reports_applied_effort_and_retry(boundary):
    reply = await _call(boundary, CHANGE, "hubopus", effort="xhigh")
    assert not reply.isError, reply.structuredContent
    assert "effort=xhigh" in reply.structuredContent["result"]
    args = {"name": "test-worker", "model": "hubopus5.6", "effort": "max"}
    for changed in (True, False):
        reply = await mcp_stdio.mcp.call_tool("orchestra_tool_call", {"tool": CHANGE, "arguments": args})
        assert not reply.isError, reply.structuredContent
        assert boundary.calls[-1][3]["changed"] is changed
        message = reply.structuredContent["result"]
        assert "effort=max" in message
        assert "history transfer=unknown" not in message
        if changed:
            assert "native_resume" in message
    worker = boundary.manager.get_by_name("test-worker", boundary.scope)
    await worker._drain_persist()
    assert db.get_session(worker.id)["effort"] == "max"


@pytest.mark.asyncio
async def test_deferred_change_effort_schema_is_optional_and_narrow():
    schema = (await mcp_stdio.mcp.orchestra_tool_describe(CHANGE))["inputSchema"]
    assert "effort" not in schema["required"]
    choices = schema["properties"]["effort"]["anyOf"]
    assert {choice["type"] for choice in choices} == {"string", "null"}
    assert {value for choice in choices for value in choice.get("enum", [])} == {"xhigh", "max"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,alias,effort", [
    (CHANGE, "hubastra", "max"), (CHANGE, "hubneon", "xhigh"),
    (CHANGE, "hubopus55", "max"), (CHANGE, "opus", "xhigh"),
    (CHANGE, "hubsonnet", "max"), (CHANGE, "hub", "xhigh"),
    (SPAWN, "hubsonnet", "xhigh"), (SPAWN, "hubsol", "max"),
])
async def test_invalid_override_never_reaches_api(boundary, tool, alias, effort):
    reply = await _call(boundary, tool, alias, effort=effort)

    assert reply.isError
    error = reply.structuredContent["error"]
    assert error["code"] == "invalid_argument"
    assert error["details"]["field"] == "effort"
    assert not boundary.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [SPAWN, CHANGE])
@pytest.mark.parametrize("gate,reason", [
    ("direct", "direct Claude relay"), ("agents", "disabled for agents"),
    ("deny_hub", "scope_pinned"),
])
async def test_effort_respects_project_and_provider_gates(boundary, tool, gate, reason, tmp_path, monkeypatch):
    if gate == "direct":
        boundary.direct = ""
    elif gate == "agents":
        models.set_model_flags(OPUS, agents=False)
    elif gate == "deny_hub":
        config = tmp_path / "accounts.json"
        config.write_text(json.dumps({"accounts": {}, "scope_policies": {boundary.scope: {"deny_hub": True}}}))
        monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))

    reply = await _call(boundary, tool, "hubopus", effort="max")

    assert reply.isError
    assert reason in reply.content[0].text
    assert [status for _, _, status, _ in boundary.calls] == ([] if gate == "deny_hub" else [409])
    row = db.get_session_by_name("test-worker", boundary.scope)
    assert (row["model"] if row else None) == (BASE_MODEL if tool == CHANGE else None)


@pytest.mark.asyncio
async def test_explicit_effort_requires_proof_on_change(boundary, monkeypatch):
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", "invalid-proof")
    reply = await _call(boundary, CHANGE, "hubopus5.6", effort="max")

    assert reply.isError
    assert reply.structuredContent["error"]["code"] == "cross_scope_forbidden"
    assert boundary.calls[0][2] == 403
    assert db.get_session_by_name("test-worker", boundary.scope)["model"] == BASE_MODEL


@pytest.mark.asyncio
async def test_explicit_effort_requires_quota_on_spawn(boundary, _stable_worker_quota):
    pool, fetch = _stable_worker_quota
    pool["usable"] = 0
    reply = await _call(boundary, SPAWN, "hubopus", effort="max")

    assert reply.isError
    fetch.assert_awaited_once()
    assert boundary.calls[0][2] == 429
    assert db.get_session_by_name("test-worker", boundary.scope) is None
