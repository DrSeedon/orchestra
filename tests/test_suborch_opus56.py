"""Verify Hub Opus selection through the registered MCP tool and persisted sessions."""

import pytest

from app import db, mcp_proof, mcp_stdio, models
from app.backend_claude import ClaudeBackend
from app.backend_hub import HubBackend
from app.manager import SessionManager, _make_mcp_config
from tests.test_mcp_relay_boundary import BASE_MODEL, boundary


OPUS56 = "hub-claude-opus-5-6"
OPUS55 = "hub-claude-opus-5-5"


@pytest.fixture(autouse=True)
def isolate_optional_mcp_diagnostics(monkeypatch):
    monkeypatch.setattr(mcp_stdio, "LOOP_DETECT_ENABLED", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["hubopus", "hubopus5.6", OPUS56])
async def test_mcp_switches_studio_sub_orchestrator_to_direct_opus56(boundary, model):
    child = await boundary.manager.create_session(
        "sub", boundary.scope, boundary.scope, BASE_MODEL,
        role="sub-orchestrator", parent_name=mcp_stdio.WORKER_NAME,
    )
    args = {"name": child.name, "model": model}
    reply = await mcp_stdio.mcp.call_tool("change_worker_model", args)

    assert not reply.isError, reply.structuredContent
    assert f"→ {OPUS56}" in reply.structuredContent["result"]
    [(method, path, status, result)] = boundary.calls
    assert (method, path, status) == ("POST", "/api/sessions/sub/change-model", 200)
    assert (result["model"], result["runtime"]) == (OPUS56, "claude")
    assert result["history_transfer"]["mode"] == "chat_history_v1"
    await child._drain_persist()
    row = db.get_session(child.id)
    assert (row["model"], row["backend_type"], row["role"], row["is_orchestrator"], row["effort"]) == (
        OPUS56, "claude", "sub-orchestrator", 1, "xhigh",
    )
    assert child.mcp_servers["orchestra"]["env"]["ORCHESTRA_ROLE"] == "sub-orchestrator"
    assert child.mcp_servers["orchestra"]["env"][mcp_proof.PROOF_ENV] == mcp_proof.issue_mcp_proof(child.id)


@pytest.mark.asyncio
async def test_studio_sub_orchestrator_can_call_change_worker_model(boundary, monkeypatch):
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
        {"tool": "change_worker_model", "arguments": {"name": child.name, "model": "hubopus"}},
    )

    assert not reply.isError, reply.structuredContent
    assert f"→ {OPUS56}" in reply.structuredContent["result"]
    await child._drain_persist()
    assert (child.model, child.backend_type, child.role, child.is_orchestrator) == (
        OPUS56, "claude", "worker", False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,direct,reason", [
    ("hubopus", "", "requires direct Claude relay"),
    ("hubopus55", "all", "disabled for agents"),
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
async def test_old_opus55_row_hydrates_without_changing_model(
    tmp_path, monkeypatch, isolated_hub_env, direct, runtime,
):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    with db._conn() as conn:
        conn.execute(
            "INSERT INTO sessions(id,name,scope,cwd,model,backend_type,session_id,created_at,effort,"
            "effort_pinned) VALUES ('old','old',?,?,?,?,?,'2026-01-01','max',1)",
            (str(tmp_path), str(tmp_path), OPUS55, runtime, "original-native-id"),
        )

    assert models.resolve_model("hubopus55") == OPUS55
    models.ensure_hub_worker_allowed(OPUS55, scope=str(tmp_path))
    assert models.get_model_flags(OPUS55) == {"agents": False, "dashboard": False}
    row = db.get_session("old")
    manager = SessionManager()
    detached = manager._hydrate_row(row)
    restored = await manager._load_from_db(row)
    for session in (detached, restored):
        assert (session.model, session.backend_type, session.session_id) == (
            OPUS55, runtime, "original-native-id",
        )
        assert (session.effort, session.effort_pinned) == ("max", True)
    backend = restored._make_backend()
    if direct:
        assert isinstance(backend, ClaudeBackend)
        opts = backend._make_client().options
        assert (opts.model, opts.resume) == ("claude-opus-5-5", "original-native-id")
    else:
        assert isinstance(backend, HubBackend)
        assert (backend.model, backend.session_id) == (OPUS55, "original-native-id")
    await restored._drain_persist()
    assert db.get_session("old")["model"] == OPUS55
