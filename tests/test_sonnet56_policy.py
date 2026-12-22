"""Offline selection and recovery contracts for the Sonnet cutover."""
import json
from types import SimpleNamespace

import pytest

from app import db, models, quota_gate
from app.hub_relay import relay_effort, relay_underlying_model

LOCAL55 = "claude-sonnet-5-5[1m]"
LOCAL56 = "claude-sonnet-5-6[1m]"
HUB55 = "hub-claude-sonnet-5-5"
HUB56 = "hub-claude-sonnet-5-6"


@pytest.fixture(autouse=True)
def _stable_worker_quota(tmp_path, monkeypatch):
    """Use real quota classification with synthetic account and project state."""
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(tmp_path / "projects.json"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")


def test_sonnet_defaults_and_quota_identity():
    assert models.DEFAULT_MODEL == models.resolve_model(" SONNET ") == LOCAL56
    assert models.resolve_model("sonnet5.6") == models.resolve_model("claude-sonnet-5-6") == LOCAL56
    assert models.HUB_SONNET_MODEL == models.HUB_SONNET56_MODEL == HUB56
    assert models.HUB_SONNET55_MODEL == HUB55
    assert models.CONTEXT_LIMITS[LOCAL56] == models.CONTEXT_LIMITS[HUB56] == 1_000_000
    assert models.TOKEN_PRICES[HUB56] == models.TOKEN_PRICES[LOCAL56] == models.TOKEN_PRICES[LOCAL55]
    assert quota_gate.quota_bucket_for_model("sonnet") == "anthropic"
    assert quota_gate.quota_bucket_for_model("sonnet5.5") == "anthropic"
    models.ensure_dashboard_visible(LOCAL56)
    with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
        models.ensure_spawn_allowed(LOCAL56)
    for alias, level in (("agy-sonnet", "medium"), ("agy-sonnet-high", "high")):
        route = f"antigravity/claude-sonnet-5-5-{level}"
        assert models.resolve_model(alias) == route
        assert quota_gate.quota_bucket_for_model(alias) == "antigravity_3p"
        models.ensure_spawn_allowed(route)


@pytest.mark.parametrize("alias", ["hub", " HUBSONNET ", "hubsonnet5.6"])
def test_hub_sonnet_requires_studio_and_direct_claude(tmp_path, monkeypatch, alias):
    scope = str(tmp_path / "project")
    assert models.resolve_model(alias) == HUB56
    assert quota_gate.quota_bucket_for_model(alias) is None
    assert relay_underlying_model(HUB56) == "claude-sonnet-5-6"
    assert relay_effort(HUB56, None) == "high"
    with pytest.raises(ValueError, match="does not support effort"):
        models.validate_model_effort(alias, "xhigh")
    with pytest.raises(ValueError, match="designated studio"):
        models.ensure_hub_worker_allowed(alias, scope=scope)
    (tmp_path / "projects.json").write_text(json.dumps({scope: {"allow_hub_claude": True}}))
    for gate in (models.ensure_dashboard_visible, models.ensure_spawn_allowed):
        gate(HUB56, scope=scope)
    assert models.execution_backend_for_model(HUB56) == "claude"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed(alias, scope=scope)
    for gate in (models.ensure_dashboard_visible, models.ensure_spawn_allowed):
        with pytest.raises(ValueError, match="direct Claude relay"):
            gate(HUB56, scope=scope)


@pytest.mark.parametrize("pin", ["scope", "repo"])
def test_deny_hub_applies_to_both_generations(tmp_path, pin):
    scope, repo = str(tmp_path / "studio"), str(tmp_path / "repo")
    (tmp_path / "accounts.json").write_text(json.dumps({
        "accounts": {}, "scope_policies": {scope if pin == "scope" else repo: {"deny_hub": True}},
    }))
    for alias in ("hub", "hubsonnet", "hubsonnet55"):
        with pytest.raises(ValueError, match="scope_pinned"):
            models.ensure_hub_worker_allowed(alias, scope=scope, repo_path=repo)


def _assert_recovery_only(model, scope):
    spec = models.get_model_spec(model)
    assert not spec.default_dashboard and not spec.default_agents
    assert models.resolve_model(model) == model
    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({model: {"agents": True, "dashboard": True}}))
    hidden = {"dashboard": False, "agents": False}
    assert models.get_model_flags(model, scope=scope) == hidden
    with pytest.raises(ValueError, match="hidden"):
        models.ensure_dashboard_visible(model, scope=scope)
    billing = "api_credit" if model == LOCAL55 else "subscription"
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(model, scope=scope, billing=billing)
    assert models.recommend_task_route("review", "worker", model, scope=scope)["recommended_model"] is None
    assert models.set_model_flags(model, dashboard=True, agents=True) == hidden


@pytest.mark.asyncio
async def test_stale_flags_cannot_reopen_legacy_sonnet(tmp_path, monkeypatch):
    from app.routes import system

    scope = str(tmp_path / "studio")
    for alias in ("sonnet5.5", "claude-sonnet-5-5", "sonnet5", "claude-sonnet-5-1m",
                  "claude-sonnet-4-5", "claude-sonnet-4-6"):
        assert models.resolve_model(alias) == LOCAL55
    assert models.resolve_model("hubsonnet55") == HUB55
    assert quota_gate.quota_bucket_for_model("hubsonnet55") is None
    for model in (LOCAL55, HUB55):
        _assert_recovery_only(model, scope)
    payload = await system.list_models(SimpleNamespace(headers={}))
    listed = {entry["id"] for entry in payload["models"]}
    assert listed.isdisjoint({LOCAL55, HUB55})
    assert {LOCAL56, HUB56} <= listed
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    models.ensure_hub_worker_allowed("hubsonnet55", scope=scope)
    assert models.execution_backend_for_model(HUB55) == "hub"
    with pytest.raises(ValueError, match="designated studio"):
        models.ensure_hub_worker_allowed("hubsonnet55", scope=str(tmp_path / "other"))


@pytest.mark.parametrize("model,backend", [(HUB55, "hub"), (HUB55, "claude"), (LOCAL55, "claude")])
def test_saved_sonnet_keeps_backend_thread_and_accounting(tmp_path, monkeypatch, model, backend):
    from app.manager import SessionManager
    from app.session import AgentSession

    scope = str(tmp_path / "studio")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "" if backend == "hub" else "claude")
    original = AgentSession(
        id="persisted", name="worker", scope=scope, cwd=scope, model=model, backend_type=backend,
        session_id="original-thread", cost_usd=1.5, effort="high",
    )
    db.save_session(original._to_db_dict())
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    restored = SessionManager().get_by_name(original.name, scope)
    assert (restored.model, restored.backend_type) == (model, backend)
    assert (restored.session_id, restored.cost_usd, restored.effort) == ("original-thread", 1.5, "high")


@pytest.mark.parametrize("suffix", ["", "[1m]"])
@pytest.mark.parametrize("explicit", [True, False])
def test_dual_profile_upgrades_only_declared_sonnet_and_reloads(tmp_path, suffix, explicit):
    scope = str(tmp_path / "project")
    old, new = "claude-sonnet-5-5" + suffix, "claude-sonnet-5-6" + suffix
    previous, current = {"underlying": old}, {"underlying": new}
    if explicit:
        previous["suffix"], current["suffix"] = "sonnet", "sonnet-56"
    config = tmp_path / "profiles.json"

    def register(entries):
        config.write_text(json.dumps({"profiles": {"sample": {
            "display_name": "Sample", "config_dir": str(tmp_path / "isolated"),
            "allowed_scopes": [scope], "default_model": old, "models": entries,
        }}}))
        assert models.reload_claude_profile_models() == {"profiles": 1, "models": len(entries), "errors": []}

    try:
        register([current, previous] if explicit else [previous, current])
        active, legacy = f"sample/{new}", f"sample/{old}"
        assert models.resolve_model("sample") == models.resolve_model("sample-sonnet") == active
        assert models.resolve_model("sample-sonnet-56") == active
        if not explicit:
            assert models.resolve_model("sample-sonnet-55") == legacy
        assert models.account_underlying_model(legacy) == old
        assert models.TOKEN_PRICES[legacy] == models.TOKEN_PRICES[active] == models.TOKEN_PRICES[LOCAL56]
        for model in (active, legacy):
            assert quota_gate.quota_bucket_for_model(model) is None
        _assert_recovery_only(legacy, scope)
        for gate in (models.ensure_dashboard_visible, models.ensure_spawn_allowed):
            gate(active, scope=scope)
            with pytest.raises(ValueError, match="not allowed in scope"):
                gate(active, scope=scope + "-other")
        register([previous])
        assert models.resolve_model("sample") == models.resolve_model("sample-sonnet") == legacy
        _assert_recovery_only(legacy, scope)
        with pytest.raises(ValueError, match="unknown model"):
            models.resolve_model("sample-sonnet-56")
        assert models.resolve_model("sonnet") == LOCAL56
        models.validate_model_registry()
    finally:
        config.write_text("{}")
        models.reload_claude_profile_models()
