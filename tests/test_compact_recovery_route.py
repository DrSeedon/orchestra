"""Offline compact authorization, with real MCP proofs and temporary session rows."""

import json
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.requests import Request

from app import auth, db, mcp_proof, mcp_stdio
from app.events import MessageProvenance
from app.models import HUB_HELIUM_MODEL, HUB_NEON_MODEL, reload_provider_account_models
from app.routes import sessions
from app.session import AgentSession

pytestmark = pytest.mark.asyncio
LOCAL = "antigravity/gemini-4-neon-medium"
ISOLATED = "test-account/gemini-4-neon-medium"


def _request(source="parent", *, proof=None, cookie=""):
    headers = []
    if source:
        headers.append((b"x-orchestra-session-id", source.encode()))
        if proof is None:
            proof = mcp_proof.issue_mcp_proof(source)
    if proof:
        headers.append((b"x-orchestra-mcp-proof", proof.encode()))
    if cookie:
        headers.append((b"cookie", f"session={cookie}".encode()))
    return Request({"type": "http", "headers": headers})


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-compact")
    monkeypatch.setenv("DASHBOARD_USER", "test")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    db.init_db()
    scope = str(tmp_path / "project")
    root = str(tmp_path / "root")
    monkeypatch.setattr(mcp_proof, "ORCHESTRA_SCOPE", root)
    for sid, name, project, role in (
        ("root", mcp_proof.ORCHESTRA_ORCHESTRATOR, root, "orchestrator"),
        ("parent", "lead", scope, "sub-orchestrator"),
        ("other", "other-lead", scope, "orchestrator"),
        ("worker", "sibling", scope, "worker"),
    ):
        source = AgentSession(id=sid, name=name, scope=project, cwd=project, role=role)
        db.save_session(source._to_db_dict())
    agent = AgentSession(id="child", name="target", scope=scope, cwd=scope,
                         model=HUB_NEON_MODEL, backend_type="antigravity",
                         parent_id="parent", parent_name="lead")
    db.save_session(agent._to_db_dict())
    agent.compact = AsyncMock(return_value={"ok": True, "summary": "done"})
    monkeypatch.setattr(sessions.manager, "ensure_loaded", AsyncMock(return_value=agent))
    return agent


async def _compact(target, request):
    return await sessions.compact_session(
        target.name, sessions.ScopeRequest(scope=target.scope), request,
    )


@pytest.mark.parametrize("sid,sender,profile", [
    ("parent", "lead", ""), ("root", mcp_proof.ORCHESTRA_ORCHESTRATOR, "personal"),
])
@pytest.mark.parametrize("with_cookie", [False, True])
async def test_verified_supervisor_compacts_as_agent(target, sid, sender, profile, with_cookie):
    target.profile = profile
    db.save_session(target._to_db_dict())
    cookie = auth.create_session("test") if with_cookie else ""
    assert (await _compact(target, _request(sid, cookie=cookie)))["ok"]
    target.compact.assert_awaited_once_with(
        provenance=MessageProvenance("agent", (sender,), "manual_compact"),
    )


@pytest.mark.parametrize("source,proof", [
    ("", None), ("parent", ""), ("parent", "0" * 64), ("missing", None),
    ("worker", None), ("other", None),
])
async def test_untrusted_or_unrelated_caller(target, source, proof):
    response = await _compact(target, _request(source, proof=proof))
    assert response.status_code == 403
    target.compact.assert_not_awaited()


@pytest.mark.parametrize("status,role,flag", [
    ("archived", "orchestrator", 1), ("closed", "orchestrator", 1),
    ("interrupted", "orchestrator", 1), ("idle", "worker", 1), ("idle", "orchestrator", 0),
])
async def test_parent_must_be_live_and_privileged(target, status, role, flag):
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET status=?, role=?, is_orchestrator=? WHERE id='parent'",
                     (status, role, flag))
    assert (await _compact(target, _request())).status_code == 403
    target.compact.assert_not_awaited()


@pytest.mark.parametrize("parent_id,parent_name", [
    ("other", "lead"), ("", "lead"), ("parent", "other-lead"), ("worker", "sibling"),
])
async def test_parent_must_own_target_by_id_with_no_conflicting_name(target, parent_id, parent_name):
    target.parent_id, target.parent_name = parent_id, parent_name
    db.save_session(target._to_db_dict())
    caller = "worker" if parent_id == "worker" else "parent"
    assert (await _compact(target, _request(caller))).status_code == 403
    target.compact.assert_not_awaited()


async def test_root_cannot_compact_itself(target):
    root = db.get_session("root")
    target.id, target.name, target.scope = root["id"], root["name"], root["scope"]
    target.parent_id = target.parent_name = ""
    target.role = "orchestrator"
    db.save_session(target._to_db_dict())
    assert (await _compact(target, _request("root"))).status_code == 403
    target.compact.assert_not_awaited()


async def test_foreign_scope_denied_before_load(target):
    result = await sessions.compact_session(
        target.name, sessions.ScopeRequest(scope=mcp_proof.ORCHESTRA_SCOPE), _request(),
    )
    assert result.status_code == 403
    assert json.loads(result.body)["code"] == "cross_scope_forbidden"
    sessions.manager.ensure_loaded.assert_not_awaited()


@pytest.mark.parametrize("field,value", [
    ("id", "replacement"), ("scope", "/different"), ("name", "renamed"),
    ("parent_id", "other"), ("model", LOCAL), ("profile", "custom"),
])
async def test_loaded_agent_must_match_authorized_target(target, field, value):
    name, scope = target.name, target.scope
    setattr(target, field, value)
    result = await sessions.compact_session(name, sessions.ScopeRequest(scope=scope), _request())
    assert result.status_code == 403
    target.compact.assert_not_awaited()


@pytest.mark.parametrize("model,profile,direct", [
    (LOCAL, "", True), (ISOLATED, "", True), (HUB_NEON_MODEL, "custom", True),
    (HUB_NEON_MODEL, "", False), ("hub-gemini-unknown", "", True),
    ("hub-gpt-6.3-astra", "", True),
])
async def test_agent_exception_is_only_for_direct_hub_gemini(target, monkeypatch, model, profile, direct):
    target.model, target.profile = model, profile
    db.save_session(target._to_db_dict())
    if not direct:
        monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    assert (await _compact(target, _request("root"))).status_code == 403
    target.compact.assert_not_awaited()


async def test_registered_isolated_consumer_rejects_mcp_even_with_cookie(target, tmp_path):
    settings = tmp_path / "accounts.json"
    settings.write_text(json.dumps({"accounts": {"test-account": {
        "provider": "antigravity", "display_name": "Test", "auth_home": str(tmp_path / "isolated"),
        "proxy_url": "http://127.0.0.1:18080", "expected_country": "NL",
        "models": [{"underlying": "gemini-4-neon-medium"}],
    }}}))
    try:
        assert reload_provider_account_models()["models"] == 1
        target.model = ISOLATED
        db.save_session(target._to_db_dict())
        cookie = auth.create_session("test")
        assert (await _compact(target, _request("root", cookie=cookie))).status_code == 403
        target.compact.assert_not_awaited()
        assert (await _compact(target, _request("", cookie=cookie)))["ok"]
    finally:
        settings.write_text("{}")
        reload_provider_account_models()


@pytest.mark.parametrize("model", [LOCAL, HUB_NEON_MODEL])
async def test_dashboard_operator_keeps_manual_provenance(target, model):
    target.model = model
    db.save_session(target._to_db_dict())
    assert (await _compact(target, _request("", cookie=auth.create_session("test"))))["ok"]
    target.compact.assert_awaited_once_with(
        provenance=MessageProvenance("user", ("operator",), "manual_compact"),
    )


@pytest.mark.parametrize("operator", [False, True])
async def test_scope_pin_blocks_cross_scope_root_and_operator(target, tmp_path, operator):
    (tmp_path / "accounts.json").write_text(json.dumps({
        "scope_policies": {target.scope: {"deny_hub": True}},
    }))
    request = _request("", cookie=auth.create_session("test")) if operator else _request("root")
    result = await _compact(target, request)
    assert result.status_code == 403
    assert "scope_pinned" in json.loads(result.body)["error"]
    target.compact.assert_not_awaited()


async def test_compact_worker_through_http_with_mcp_proof(target, monkeypatch):
    from app.main import app

    target.model = HUB_HELIUM_MODEL
    db.save_session(target._to_db_dict())
    monkeypatch.setattr(mcp_stdio, "SCOPE", mcp_proof.ORCHESTRA_SCOPE)
    monkeypatch.setattr(mcp_stdio, "SESSION_ID", "root")
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", mcp_proof.issue_mcp_proof("root"))
    monkeypatch.setattr(mcp_stdio, "_INTERNAL_TOKEN", "test-compact")
    monkeypatch.setattr(httpx, "AsyncClient", partial(
        httpx.AsyncClient, transport=httpx.ASGITransport(app=app),
    ))
    result = await mcp_stdio.compact_worker(target.name, scope=target.scope)
    assert "done" in result
    sessions.manager.ensure_loaded.assert_awaited_once_with(target.name, target.scope)
    target.compact.assert_awaited_once_with(
        provenance=MessageProvenance("agent", (mcp_proof.ORCHESTRA_ORCHESTRATOR,), "manual_compact"),
    )
