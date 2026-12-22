"""Offline Claude 5.6 selection through the unified provider account registry."""
import json

import pytest

from app import claude_profiles, db, models, quota_gate
from app.backend_claude import ClaudeBackend


ACCOUNT = "test-profile"
V55 = [
    {"suffix": "opus", "underlying": "claude-opus-5-5[1m]"},
    {"suffix": "sonnet", "underlying": "claude-sonnet-5-5[1m]"},
]
V56 = [
    {"suffix": "opus-56", "underlying": "claude-opus-5-6[1m]"},
    {"suffix": "sonnet-56", "underlying": "claude-sonnet-5-6[1m]"},
]


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Exercise the real admission functions without external telemetry."""


@pytest.fixture
def profile(tmp_path, monkeypatch, isolated_hub_env):
    config = tmp_path / "provider_accounts.json"
    scope = str(tmp_path / "project")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "legacy.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)

    def register(entries, default="claude-opus-5-5[1m]"):
        account = {
            "provider": "claude",
            "display_name": "Test Profile",
            "auth_home": str(tmp_path / "isolated"),
            "allowed_scopes": [scope],
            "default_model": default,
            "models": entries,
        }
        config.write_text(json.dumps({
            "accounts": {ACCOUNT: account},
            "scope_policies": {
                scope: {"allowed_accounts": [ACCOUNT], "deny_personal": True, "deny_hub": True},
            },
        }), encoding="utf-8")
        assert models.reload_claude_profile_models() == {
            "profiles": 1, "models": len(entries), "errors": [],
        }

    try:
        register(V55 + V56)
        yield scope, register
    finally:
        config.write_text("{}", encoding="utf-8")
        claude_profiles.reset_claude_profiles_cache_for_tests()
        models.reload_claude_profile_models()


@pytest.mark.parametrize(("family", "price_in", "price_out"), [
    ("opus", 4.0, 20.0),
    ("sonnet", 2.0, 10.0),
])
def test_versioned_profile_alias_keeps_exact_backend_id_and_rates(
    profile, tmp_path, family, price_in, price_out,
):
    scope, _ = profile
    alias = f"{ACCOUNT}-{family}-56"
    underlying = f"claude-{family}-5-6[1m]"
    scoped = f"{ACCOUNT}/{underlying}"
    assert models.resolve_model(alias) == models.resolve_model(scoped) == scoped
    assert models.resolve_model(f"{ACCOUNT}-{family}") == scoped
    assert models.claude_profile_for_model(alias) == models.provider_account_for_model(scoped) == ACCOUNT
    assert models.account_underlying_model(alias) == underlying
    assert models.backend_for_model(scoped) == "claude"
    assert models.get_model_spec(scoped).provider == "anthropic"
    assert models.CONTEXT_LIMITS[scoped] == 1_000_000
    prices = models.TOKEN_PRICES[scoped]
    assert (prices["input"], prices["output"]) == (price_in, price_out)
    assert prices == models.TOKEN_PRICES[underlying]
    assert models.resolve_model(f"{family}5.6") == underlying
    assert models.resolve_model(f"claude-{family}-5-6") == underlying

    backend = ClaudeBackend(model=alias, cwd=scope)
    assert backend.model == underlying
    assert backend._config_dir == str(tmp_path / "isolated")
    assert backend._price_model(backend.model) == backend._window_model_id() == scoped
    assert quota_gate.quota_bucket_for_model(alias) is None
    assert quota_gate.quota_bucket_for_model(underlying) == "anthropic"


@pytest.mark.parametrize("family", ["opus", "sonnet"])
def test_profile_scope_subscription_and_latches(profile, monkeypatch, family):
    scope, _ = profile
    scoped = models.resolve_model(f"{ACCOUNT}-{family}-56")
    personal = f"claude-{family}-5-6[1m]"
    with pytest.raises(ValueError, match="scope_pinned"):
        models.ensure_project_model_allowed(f"{family}5.6", scope)
    with pytest.raises(ValueError, match="scope_pinned"):
        models.ensure_project_model_allowed(f"hub{family}", scope)
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "claude")
    assert models.is_provider_disabled("claude")
    for gate in (models.ensure_dashboard_visible, models.ensure_spawn_allowed):
        gate(scoped, scope=scope)
        with pytest.raises(ValueError, match="not allowed in scope"):
            gate(scoped, scope=scope + "-other")
        with pytest.raises(ValueError, match="not allowed in scope"):
            gate(scoped)
        with pytest.raises(ValueError, match="scope_pinned"):
            gate(personal, scope=scope)
    with pytest.raises(ValueError, match="subscription"):
        models.ensure_spawn_allowed(scoped, scope=scope, billing="api_credit")

    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS")
    monkeypatch.setenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", ACCOUNT)
    assert not models.is_provider_disabled("claude")
    for gate in (models.ensure_dashboard_visible, models.ensure_spawn_allowed):
        with pytest.raises(ValueError, match="disabled"):
            gate(scoped, scope=scope)


def test_removing_versioned_entries_preserves_defaults_and_personal_aliases(profile):
    _, register = profile
    assert claude_profiles.DEFAULT_PROFILE_MODEL == "claude-opus-5-6[1m]"
    assert models.resolve_model(ACCOUNT) == f"{ACCOUNT}/claude-opus-5-6[1m]"
    register(V55)
    assert models.resolve_model(ACCOUNT) == f"{ACCOUNT}/claude-opus-5-5[1m]"
    assert models.DEFAULT_MODEL == "claude-sonnet-5-6[1m]"
    for family in ("opus", "sonnet"):
        previous = f"claude-{family}-5-5[1m]"
        current = f"claude-{family}-5-6[1m]"
        assert models.resolve_model(f"{ACCOUNT}-{family}") == f"{ACCOUNT}/{previous}"
        assert models.resolve_model(family) == current
        assert models.resolve_model(f"{family}5.5") == previous
        assert models.resolve_model(f"{family}5.6") == current
        assert models.provider_account_for_model(current) is None
        for removed in (f"{ACCOUNT}-{family}-56", f"{ACCOUNT}/{current}"):
            with pytest.raises(ValueError, match="unknown model"):
                models.resolve_model(removed)
    models.validate_model_registry()


@pytest.mark.parametrize("suffix", ["", "[1m]"])
def test_implicit_suffixes_and_old_profile_visibility(profile, suffix):
    scope, register = profile
    old = "claude-opus-5-5" + suffix
    current = "claude-opus-5-6" + suffix
    register([{"underlying": old}, {"underlying": current}], default=old)
    assert models.resolve_model(ACCOUNT) == models.resolve_model(f"{ACCOUNT}-opus") == f"{ACCOUNT}/{current}"
    legacy = f"{ACCOUNT}/{old}"
    assert models.resolve_model(legacy) == models.resolve_model(f"{ACCOUNT}-opus-55") == legacy
    assert models.account_underlying_model(legacy) == old
    assert quota_gate.quota_bucket_for_model(legacy) is None
    assert models.TOKEN_PRICES[legacy] == models.TOKEN_PRICES["claude-opus-5-5[1m]"]
    db.init_db()
    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({legacy: {"dashboard": True, "agents": True}}))
    assert models.get_model_flags(legacy, scope=scope) == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="hidden"):
        models.ensure_dashboard_visible(legacy, scope=scope)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(legacy, scope=scope)
    register([{"underlying": old}], default=old)
    assert models.resolve_model(ACCOUNT) == legacy
    assert models.get_model_flags(legacy) == {"dashboard": False, "agents": False}


def test_dual_version_profile_upgrades_sonnet_default_and_preserves_custom_aliases(profile):
    scope, register = profile
    old = "claude-sonnet-5-5[1m]"
    current = "claude-sonnet-5-6[1m]"
    register([V56[0], {"underlying": current}, {"suffix": "archive", "underlying": V55[0]["underlying"]},
              {"underlying": old}], default=old)
    scoped = f"{ACCOUNT}/{current}"
    assert models.resolve_model(ACCOUNT) == scoped
    assert models.resolve_model(f"{ACCOUNT}-sonnet") == scoped
    assert models.resolve_model(f"{ACCOUNT}-sonnet-56") == scoped
    assert models.resolve_model(f"{ACCOUNT}-archive") == f"{ACCOUNT}/claude-opus-5-5[1m]"
    assert models.resolve_model(f"{ACCOUNT}-opus") == f"{ACCOUNT}/claude-opus-5-6[1m]"
    legacy = f"{ACCOUNT}/{old}"
    assert models.resolve_model(f"{ACCOUNT}-sonnet-55") == models.resolve_model(legacy) == legacy
    assert models.account_underlying_model(legacy) == old
    assert models.TOKEN_PRICES[legacy] == models.TOKEN_PRICES[scoped] == models.TOKEN_PRICES[old]
    db.init_db()
    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({legacy: {"dashboard": True, "agents": True}}))
    assert models.get_model_flags(legacy, scope=scope) == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="hidden"):
        models.ensure_dashboard_visible(legacy, scope=scope)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(legacy, scope=scope)
