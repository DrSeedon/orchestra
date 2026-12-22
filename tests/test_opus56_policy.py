"""New Opus selections, operator grants and compatibility with persisted routes."""
import json
from types import SimpleNamespace

import pytest

from app import db, models, quota_gate
from app.routes import system


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Use real model and quota gates with isolated database state."""
    db.init_db()


def test_only_hub_opus_and_sonnet_55_and_56_need_studio_scope():
    assert models._STUDIO_HUB_MODELS == {
        "hub-claude-opus-5-5", "hub-claude-opus-5-6",
        "hub-claude-sonnet-5-5", "hub-claude-sonnet-5-6",
    }
    assert models.resolve_model(" HUBOPUS ") == models.HUB_OPUS_MODEL == models.HUB_OPUS56_MODEL
    assert models.HUB_OPUS_MODELS == {"hub-claude-opus-5-6", "hub-claude-opus-5-5"}
    assert quota_gate.quota_bucket_for_model("hubopus") is None


@pytest.mark.parametrize("alias", ["hubopus", "hubopus55", "hubsonnet", "hubsonnet55"])
@pytest.mark.parametrize("grant", ["studio", "allow_hub_claude"])
def test_studio_grants_apply_to_exact_project_and_are_revocable(tmp_path, monkeypatch, alias, grant):
    scope = str(tmp_path / "ordinary")
    projects = tmp_path / "projects.json"
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(projects))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    route = models.resolve_model(alias)
    assert models.scope_gate_kwargs(route, scope) == {"scope": scope}
    for reason in ("direct owner order", "Triplet", "Quartet"):
        with pytest.raises(ValueError, match="designated studio project"):
            models.validate_model_reason(alias, reason, scope=scope)
    projects.write_text(json.dumps({scope: {grant: True}}))
    models.ensure_hub_worker_allowed(alias, scope=scope, repo_path=scope + "/work")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed(route, scope=scope + "/work", repo_path=scope)
    projects.write_text("{}")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed(route, scope=scope)


@pytest.mark.parametrize("providers", ["all", "claude"])
def test_hubopus_requires_studio_grant_and_direct_relay(tmp_path, monkeypatch, providers):
    scope = str(tmp_path / "ordinary")
    projects = tmp_path / "projects.json"
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(projects))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    route = models.resolve_model("hubopus")
    assert not models.is_studio_scope(scope)
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_dashboard_visible(route, scope=scope)
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_spawn_allowed(route, scope=scope, role="specialist", model_reason="owner")
    projects.write_text(json.dumps({scope: {"allow_hub_claude": True}}))
    models.ensure_project_model_allowed("hubopus", scope)
    models.ensure_dashboard_visible(route, scope=scope)
    models.ensure_spawn_allowed(route, scope=scope, role="specialist", model_reason="owner")
    models.ensure_spawn_allowed(route, scope=scope)
    assert models.validate_model_reason("hubopus", "owner", scope=scope) == ""
    assert models.execution_backend_for_model(route) == "claude"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed("hubopus", scope=scope)
    projects.write_text("{}")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed(route, scope=scope)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed(route, scope=scope)


def test_deny_personal_without_deny_hub_does_not_grant_studio_access(tmp_path, monkeypatch):
    scope = str(tmp_path / "ordinary")
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({
        "accounts": {}, "scope_policies": {scope: {"deny_personal": True, "deny_hub": False}},
    }))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_spawn_allowed(models.HUB_OPUS56_MODEL, scope=scope)
    with pytest.raises(ValueError, match="scope_pinned.*denies personal"):
        models.ensure_project_model_allowed("opus", scope)
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_project_model_allowed("hubsonnet", scope)
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "ordinary")
    models.ensure_spawn_allowed(models.HUB_OPUS56_MODEL, scope=scope)
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_spawn_allowed(models.HUB_OPUS56_MODEL, scope=scope)


@pytest.mark.parametrize("alias", ["hubopus", "hubopus55", "hubsonnet", "hubsonnet55"])
@pytest.mark.parametrize("pin", ["scope", "repo"])
@pytest.mark.parametrize("project", ["studio", "ordinary"])
def test_hub_claude_respects_deny_hub(alias, pin, project, monkeypatch, tmp_path):
    scope, repo = str(tmp_path / project), str(tmp_path / "work")
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({
        "accounts": {}, "scope_policies": {scope if pin == "scope" else repo: {"deny_hub": True}},
    }))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    with pytest.raises(ValueError, match="scope_pinned"):
        models.ensure_hub_worker_allowed(alias, scope=scope, repo_path=repo)
    if pin == "scope":
        route = models.resolve_model(alias)
        assert models.scope_gate_kwargs(route, scope) == {"scope": scope}
        with pytest.raises(ValueError, match="scope_pinned"):
            models.ensure_spawn_allowed(route, scope=scope, model_reason="owner")


@pytest.mark.asyncio
async def test_stale_opt_ins_cannot_reopen_opus55(configured_hub, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio")
    scope = "/studio"
    legacy = {"hubopus55": "hub-claude-opus-5-5", "opus5.5": "claude-opus-5-5[1m]"}
    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({
        mid: {"dashboard": True, "agents": True} for mid in legacy.values()
    }))
    for alias, mid in legacy.items():
        spec = models.get_model_spec(mid)
        assert not spec.default_dashboard and not spec.default_agents
        assert models.resolve_model(alias) == models.resolve_model(mid) == mid
        assert models.CONTEXT_LIMITS[mid] == spec.context_length
        assert models.get_model_flags(mid) == {"dashboard": False, "agents": False}
        with pytest.raises(ValueError, match="hidden"):
            models.ensure_dashboard_visible(mid)
        with pytest.raises(ValueError, match="disabled for agents"):
            models.ensure_spawn_allowed(mid, scope=scope, billing="api_credit" if spec.runtime == "claude" else "subscription")
        assert models.recommend_task_route("review", "worker", alias)["recommended_model"] is None
        assert models.set_model_flags(mid, agents=True, dashboard=True) == {"dashboard": False, "agents": False}
    payload = await system.list_models(SimpleNamespace(headers={}))
    listed = {entry["id"] for entry in payload["models"]}
    assert listed.isdisjoint(legacy.values())
    assert {"hub-claude-opus-5-6", "claude-opus-5-6[1m]"} <= listed
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed("hubopus55")
    models.ensure_hub_worker_allowed("hubopus55", scope=scope)
    assert models.TOKEN_PRICES[legacy["opus5.5"]] == models.TOKEN_PRICES[models.resolve_model("opus")]


def test_antigravity_and_personal_buckets_are_unchanged():
    for alias, level in (("agy-opus", "medium"), ("agy-opus-high", "high")):
        assert models.resolve_model(alias) == f"antigravity/claude-opus-5-5-{level}"
        assert quota_gate.quota_bucket_for_model(alias) == "antigravity_3p"
    assert quota_gate.quota_bucket_for_model("opus") == quota_gate.quota_bucket_for_model("opus5.5") == "anthropic"


@pytest.mark.parametrize("model,backend", [
    ("hub-claude-opus-5-5", "hub"),
    ("hub-claude-opus-5-5", "claude"),
    ("claude-opus-5-5[1m]", "claude"),
])
def test_legacy_session_hydrates_with_original_identity(tmp_path, monkeypatch, model, backend):
    from app.manager import SessionManager
    from app.session import AgentSession

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude" if backend == "claude" else "")
    original = AgentSession(
        id="persisted", name="worker", scope=str(tmp_path), cwd=str(tmp_path), model=model,
        backend_type=backend, session_id="original-thread", cost_usd=1.5, effort="xhigh",
    )
    assert original.backend_type == backend
    db.save_session(original._to_db_dict())
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    restored = SessionManager().get_by_name(original.name, original.scope)
    assert models.resolve_model(restored.model) == restored.model == model
    assert (restored.backend_type, restored.session_id) == (backend, "original-thread")
    assert (restored.cost_usd, restored.effort) == (1.5, "xhigh")
