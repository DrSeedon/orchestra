"""Verify Hub Claude selection through the registered MCP tool and persisted sessions."""

import pytest

from app import db, mcp_proof, mcp_stdio, models
from app.backend_claude import ClaudeBackend
from app.backend_hub import HubBackend
from app.manager import SessionManager, _make_mcp_config
from tests.test_mcp_relay_boundary import BASE_MODEL, STUDIO, _stable_worker_quota, boundary


OPUS56 = "hub-claude-opus-5-6"
OPUS55 = "hub-claude-opus-5-5"
SONNET56 = "hub-claude-sonnet-5-6"
SONNET55 = "hub-claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def isolate_optional_mcp_diagnostics(monkeypatch):
    monkeypatch.setattr(mcp_stdio, "LOOP_DETECT_ENABLED", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,canonical,effort", [
    ("hubopus", OPUS56, "high"), ("hubopus5.6", OPUS56, "high"), (OPUS56, OPUS56, "high"),
    ("hubsonnet", SONNET56, "high"), ("hubsonnet5.6", SONNET56, "high"), (SONNET56, SONNET56, "high"),
    ("hub", SONNET56, "high"),
])
async def test_mcp_switches_studio_sub_orchestrator_to_direct_claude56(boundary, model, canonical, effort):
    child = await boundary.manager.create_session(
        "sub", boundary.scope, boundary.scope, BASE_MODEL,
        role="sub-orchestrator", parent_name=mcp_stdio.WORKER_NAME,
    )
    args = {"name": child.name, "model": model}
    reply = await mcp_stdio.mcp.call_tool("change_worker_model", args)

    assert not reply.isError, reply.structuredContent
    assert f"→ {canonical}" in reply.structuredContent["result"]
    [(method, path, status, result)] = boundary.calls
    assert (method, path, status) == ("POST", "/api/sessions/sub/change-model", 200)
    assert (result["model"], result["runtime"]) == (canonical, "claude")
    assert result["history_transfer"]["mode"] == "chat_history_v1"
    await child._drain_persist()
    row = db.get_session(child.id)
    assert (row["model"], row["backend_type"], row["role"], row["is_orchestrator"], row["effort"]) == (
        canonical, "claude", "sub-orchestrator", 1, effort,
    )
    assert child.mcp_servers["orchestra"]["env"]["ORCHESTRA_ROLE"] == "sub-orchestrator"
    assert "ORCHESTRA_HUB_DIRECT_PROVIDERS" not in child.mcp_servers["orchestra"]["env"]
    assert child.mcp_servers["orchestra"]["env"][mcp_proof.PROOF_ENV] == mcp_proof.issue_mcp_proof(child.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,canonical", [("hubopus", OPUS56), ("hubsonnet", SONNET56)])
@pytest.mark.parametrize("boundary,status", [(STUDIO, 200), ("ordinary-projects", 409)], indirect=["boundary"])
async def test_sub_orchestrator_model_change_respects_studio_scope(boundary, monkeypatch, alias, canonical, status):
    sub = await boundary.manager.create_session(
        "sub", boundary.scope, boundary.scope, BASE_MODEL,
        role="sub-orchestrator", parent_name=mcp_stdio.WORKER_NAME,
    )
    child = await boundary.manager.create_session(
        "child", boundary.scope, boundary.scope, BASE_MODEL,
        role="worker", parent_name=sub.name,
    )
    env = _make_mcp_config(sub.name, sub.scope, role=sub.role, session_id=sub.id)["orchestra"]["env"]
    monkeypatch.setattr(mcp_stdio, "ROLE", env["ORCHESTRA_ROLE"])
    monkeypatch.setattr(mcp_stdio, "WORKER_NAME", env["WORKER_NAME"])
    monkeypatch.setattr(mcp_stdio, "SESSION_ID", env["ORCHESTRA_SESSION_ID"])
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", env[mcp_proof.PROOF_ENV])
    reply = await mcp_stdio.mcp.call_tool(
        "orchestra_tool_call",
        {"tool": "change_worker_model", "arguments": {"name": child.name, "model": alias}},
    )

    [(method, path, actual_status, result)] = boundary.calls
    assert (method, path, actual_status) == ("POST", f"/api/sessions/{child.name}/change-model", status)
    if status == 409:
        assert reply.isError
        assert f"{canonical} requires a designated studio project" in result["error"]
        assert child.model == db.get_session(child.id)["model"] == BASE_MODEL
        return

    assert not reply.isError, reply.structuredContent
    assert f"→ {canonical}" in reply.structuredContent["result"]
    await child._drain_persist()
    assert (child.model, child.backend_type, child.role, child.is_orchestrator) == (
        canonical, "claude", "worker", False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,direct,reason", [
    ("hubopus", "", "requires direct Claude relay"),
    ("hubopus55", "all", "disabled for agents"),
    ("hubsonnet", "", "requires direct Claude relay"),
    ("hubsonnet55", "all", "disabled for agents"),
    (SONNET55, "all", "disabled for agents"),
])
async def test_studio_sub_orchestrator_switch_refuses_unavailable_or_legacy_route(
    boundary, alias, direct, reason,
):
    child = await boundary.manager.create_session(
        "sub", boundary.scope, boundary.scope, BASE_MODEL,
        role="sub-orchestrator", parent_name=mcp_stdio.WORKER_NAME,
    )
    boundary.direct = direct

    reply = await mcp_stdio.mcp.call_tool("change_worker_model", {"name": child.name, "model": alias})

    assert reply.isError
    assert reason in reply.content[0].text
    [(_, path, status, result)] = boundary.calls
    assert (path, status) == ("/api/sessions/sub/change-model", 409)
    assert reason in result["error"]
    assert db.get_session(child.id)["model"] == BASE_MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize("direct,runtime", [("all", "claude"), ("", "hub")])
@pytest.mark.parametrize("alias,model,bare,effort", [
    ("hubopus55", OPUS55, "claude-opus-5-5", "max"),
    ("hubsonnet55", SONNET55, "claude-sonnet-5-5", "medium"),
])
async def test_old_claude55_row_hydrates_without_changing_model(
    tmp_path, monkeypatch, isolated_hub_env, direct, runtime, alias, model, bare, effort,
):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", STUDIO)
    tmp_path = tmp_path / STUDIO
    tmp_path.mkdir()
    with db._conn() as conn:
        conn.execute(
            "INSERT INTO sessions(id,name,scope,cwd,model,backend_type,session_id,created_at,effort,"
            "effort_pinned) VALUES ('old','old',?,?,?,?,?,'2026-01-01',?,1)",
            (str(tmp_path), str(tmp_path), model, runtime, "original-native-id", effort),
        )

    assert models.resolve_model(alias) == model
    models.ensure_hub_worker_allowed(model, scope=str(tmp_path))
    assert models.get_model_flags(model) == {"agents": False, "dashboard": False}
    row = db.get_session("old")
    manager = SessionManager()
    detached = manager._hydrate_row(row)
    restored = await manager._load_from_db(row)
    for session in (detached, restored):
        assert (session.model, session.backend_type, session.session_id) == (
            model, runtime, "original-native-id",
        )
        assert (session.effort, session.effort_pinned) == (effort, True)
    backend = restored._make_backend()
    if direct:
        assert isinstance(backend, ClaudeBackend)
        opts = backend._make_client().options
        assert (opts.model, opts.resume) == (bare, "original-native-id")
    else:
        assert isinstance(backend, HubBackend)
        assert (backend.model, backend.session_id) == (model, "original-native-id")
    await restored._drain_persist()
    assert db.get_session("old")["model"] == model
