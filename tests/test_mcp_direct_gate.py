"""Offline MCP preflight and server admission for direct Hub Claude routes."""
import json
from unittest.mock import AsyncMock

import pytest

from app import db, mcp_stdio as mcp, models


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Keep the real admission functions installed. These checks need no telemetry."""


@pytest.fixture
def api(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
    monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS", raising=False)
    monkeypatch.setattr(mcp, "SCOPE", "/projects/alpha")
    transport = AsyncMock(side_effect=mcp.ApiToolError(
        code="domain_error", message="server refused request", status=409,
    ))
    monkeypatch.setattr(mcp, "_api", transport)
    return transport


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["spawn", "change"])
@pytest.mark.parametrize("studio_visible", [False, True])
@pytest.mark.parametrize("model", [
    "hubopus5.6", "hubsonnet5.6", "hubsonnet", "hub", " HUB-CLAUDE-OPUS-5-6 ", "hub-claude-sonnet-5-6",
])
async def test_sanitized_client_forwards_studio_routes_and_propagates_refusal(
    api, operation, model, studio_visible, monkeypatch,
):
    if studio_visible:
        monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "alpha,other")
    with pytest.raises(mcp.ApiToolError, match="server refused request") as caught:
        if operation == "spawn":
            await mcp.spawn_worker("worker", "task", "/repo", model, model_reason="ignored")
        else:
            await mcp.change_worker_model("worker", model, model_reason="ignored", scope="/other")
    assert caught.value.status == 409
    api.assert_awaited_once()
    body = api.await_args.kwargs["json"]
    assert body["model"] == model
    assert "model_reason" not in body
    if operation == "spawn":
        assert api.await_args.args == ("POST", "/api/sessions")
        assert body["scope"] == mcp.SCOPE and body["repo_path"] == "/repo"
    else:
        assert api.await_args.args == ("POST", "/api/sessions/worker/change-model")
        assert body["scope"] == "/other" and body["via"] == "mcp"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["spawn", "change"])
@pytest.mark.parametrize("model", ["hubsonnet55", "hubluna", "hubhaiku", "hub-unknown", "hub-gpt-6-astra"])
async def test_unrelated_hub_refusals_still_fail_locally(api, operation, model):
    with pytest.raises(mcp.ApiToolError) as caught:
        if operation == "spawn":
            await mcp.spawn_worker("worker", "task", "/repo", model)
        else:
            await mcp.change_worker_model("worker", model)
    assert caught.value.code == models.HUB_SOL_ONLY_RULE
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["hubsonnet", "hubsonnet5.6"])
async def test_direct_model_effort_is_checked_before_dispatch(api, alias):
    with pytest.raises(mcp.ApiToolError, match="effort") as caught:
        await mcp.spawn_worker("worker", "task", "/repo", alias, effort="max")
    assert caught.value.code == "invalid_argument"
    api.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_reason_is_still_normalized(api):
    with pytest.raises(mcp.ApiToolError, match="server refused request"):
        await mcp.change_worker_model("worker", "luna", model_reason="  local processing  ")
    assert api.await_args.kwargs["json"]["model_reason"] == "local processing"


@pytest.fixture
def pinned_paths(tmp_path, monkeypatch, request):
    db.init_db()
    repo = str(tmp_path / "repo")
    scope = str(tmp_path / "project")
    monkeypatch.setattr(mcp, "SCOPE", scope)
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({
        "accounts": {}, "scope_policies": {repo if request.param == "repo" else scope: {"deny_hub": True}},
    }))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    return scope, repo


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_paths,operation", [
    ("scope", "spawn"), ("repo", "spawn"), ("scope", "change"),
], indirect=["pinned_paths"])
async def test_studio_routes_still_respect_local_scope_pins(api, pinned_paths, operation):
    _, repo = pinned_paths
    with pytest.raises(mcp.ApiToolError, match="scope_pinned"):
        if operation == "change":
            await mcp.change_worker_model("worker", "hubopus5.6")
        else:
            await mcp.spawn_worker("worker", "task", repo, "hubopus5.6")
    api.assert_not_awaited()


@pytest.mark.parametrize("alias", ["hubopus5.6", "hubsonnet5.6", "hubsonnet", "hub"])
@pytest.mark.parametrize("providers", ["all", "claude"])
def test_server_requires_direct_claude_and_scopes_sonnet_to_studios(alias, providers, monkeypatch):
    db.init_db()
    model = models.resolve_model(alias)
    scope = "/projects/alpha"
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "alpha")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    models.ensure_spawn_allowed(model, scope=scope)
    assert models.execution_backend_for_model(model) == "claude"
    if alias == "hubopus5.6":
        models.ensure_spawn_allowed(model, scope="/projects/other")
    else:
        with pytest.raises(ValueError, match="designated studio"):
            models.ensure_spawn_allowed(model, scope="/projects/other")
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_spawn_allowed(model, scope=scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_paths", ["scope", "repo"], indirect=True)
@pytest.mark.parametrize("alias", ["hubopus5.6", "hubsonnet5.6", "hubsonnet"])
async def test_server_rejects_cross_repo_pins_before_allocation(pinned_paths, alias, monkeypatch):
    from app.manager import SessionManager

    scope, repo = pinned_paths
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "project")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    manager = SessionManager()
    with pytest.raises(ValueError, match="scope_pinned"):
        await manager.create_session(
            "worker", scope, repo, alias, repo_path=repo, use_worktree=True, parent_name="parent",
        )
    assert not manager.sessions
