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


@pytest.mark.parametrize("providers", ["all", "claude"])
def test_hubopus_needs_direct_relay_but_no_studio_grant(tmp_path, monkeypatch, providers):
    scope = str(tmp_path / "ordinary")
    projects = tmp_path / "projects.json"
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(projects))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    route = models.resolve_model(" HUBOPUS ")
    assert route == models.HUB_OPUS_MODEL == models.HUB_OPUS56_MODEL == "hub-claude-opus-5-6"
    assert models.HUB_OPUS_MODELS == {route, "hub-claude-opus-5-5"}
    assert quota_gate.quota_bucket_for_model("hubopus") is None
    assert not models.is_studio_scope(scope)
    models.ensure_project_model_allowed("hubopus", scope)
    models.ensure_dashboard_visible(route, scope=scope)
    models.ensure_spawn_allowed(route, scope=scope, role="specialist", model_reason="owner")
    models.ensure_spawn_allowed(route, scope=scope)
    assert models.validate_model_reason("hubopus", "owner", scope=scope) == ""
    projects.write_text(json.dumps({scope: {"allow_hub_claude": True}}))
    models.ensure_dashboard_visible(route, scope=scope)
    models.ensure_spawn_allowed(route, scope=scope)
    assert models.execution_backend_for_model(route) == "claude"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed("hubopus", scope=scope)
    projects.write_text("{}")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed(route, scope=scope)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    models.ensure_hub_worker_allowed(route, scope=scope)


def test_nonstudio_personal_pin_allows_hub_opus_only_with_direct_claude(tmp_path, monkeypatch):
    scope = str(tmp_path / "ordinary")
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({
        "accounts": {}, "scope_policies": {scope: {"deny_personal": True, "deny_hub": False}},
    }))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    models.ensure_spawn_allowed(models.HUB_OPUS56_MODEL, scope=scope)
    with pytest.raises(ValueError, match="scope_pinned.*denies personal"):
        models.ensure_project_model_allowed("opus", scope)
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_project_model_allowed("hubsonnet", scope)
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_spawn_allowed(models.HUB_OPUS56_MODEL, scope=scope)


@pytest.mark.parametrize("alias", ["hubopus", "hubopus55"])
@pytest.mark.parametrize("pin", ["scope", "repo"])
@pytest.mark.parametrize("project", ["studio", "ordinary"])
def test_opus_respects_deny_hub(alias, pin, project, monkeypatch, tmp_path):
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
async def test_stale_opt_ins_cannot_reopen_opus55(configured_hub):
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
            models.ensure_spawn_allowed(mid, billing="api_credit" if spec.runtime == "claude" else "subscription")
        assert models.recommend_task_route("review", "worker", alias)["recommended_model"] is None
        assert models.set_model_flags(mid, agents=True, dashboard=True) == {"dashboard": False, "agents": False}
    payload = await system.list_models(SimpleNamespace(headers={}))
    listed = {entry["id"] for entry in payload["models"]}
    assert listed.isdisjoint(legacy.values())
    assert {"hub-claude-opus-5-6", "claude-opus-5-6[1m]"} <= listed
    models.ensure_hub_worker_allowed("hubopus55")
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
