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
def test_hubopus_requires_explicit_project_grant_and_direct_relay(tmp_path, monkeypatch, providers):
    scope = str(tmp_path / "ordinary")
    projects = tmp_path / "projects.json"
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(projects))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", providers)
    route = models.resolve_model(" HUBOPUS ")
    assert route == models.HUB_OPUS_MODEL == models.HUB_OPUS56_MODEL == "hub-claude-opus-5-6"
    assert models.HUB_OPUS_MODELS == {route, "hub-claude-opus-5-5"}
    assert quota_gate.quota_bucket_for_model("hubopus") is None
    with pytest.raises(ValueError, match="designated studio"):
        models.ensure_spawn_allowed(route, scope=scope, role="specialist", model_reason="owner")
    projects.write_text(json.dumps({scope: {"allow_hub_claude": True}}))
    models.ensure_dashboard_visible(route, scope=scope)
    models.ensure_spawn_allowed(route, scope=scope)
    assert models.execution_backend_for_model(route) == "claude"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed("hubopus", scope=scope)
    projects.write_text("{}")
    with pytest.raises(ValueError, match="designated studio"):
        models.ensure_hub_worker_allowed(route, scope=scope)


@pytest.mark.parametrize("alias", ["hubopus", "hubopus55"])
@pytest.mark.parametrize("pin", ["scope", "repo"])
def test_grant_cannot_override_deny_hub(alias, pin, monkeypatch, tmp_path):
    scope, repo = str(tmp_path / "studio"), str(tmp_path / "work")
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps({
        "accounts": {}, "scope_policies": {scope if pin == "scope" else repo: {"deny_hub": True}},
    }))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    with pytest.raises(ValueError, match="scope_pinned"):
        models.ensure_hub_worker_allowed(alias, scope=scope, repo_path=repo)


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
