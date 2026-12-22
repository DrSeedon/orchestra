"""Explicit Claude 5.6 catalog routes and admission, with no provider calls."""

import pytest

from app import db, models


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Only catalog checks run here. Keep the real worker admission functions installed."""


@pytest.mark.parametrize("family,input_price,output_price", [("opus", 4, 20), ("sonnet", 2, 10)])
def test_claude56_selection_and_accounting(family, input_price, output_price):
    bare = f"claude-{family}-5-6"
    model = bare + "[1m]"
    for alias in (model, bare, f"{family}5.6", f" {family.upper()}5.6 "):
        assert models.resolve_model(alias) == model
    spec = models.get_model_spec(model)
    assert (spec.runtime, spec.provider) == ("claude", "anthropic")
    assert models.CONTEXT_LIMITS[model] == 1_000_000
    assert (spec.price_input, spec.price_output) == (input_price, output_price)
    old = f"claude-{family}-5-5[1m]"
    assert models.TOKEN_PRICES[model] == models.TOKEN_PRICES[old]
    hub = models.resolve_model(f"hub{family}5.6")
    assert models.CONTEXT_LIMITS[hub] == 1_000_000
    assert models.TOKEN_PRICES[hub] == models.TOKEN_PRICES[model]
    assert models.calculate_cached_cost_usd(
        model, input_tokens=100_000, output_tokens=10_000, cache_read_tokens=20_000,
        cache_write_5m_tokens=30_000, cache_write_1h_tokens=40_000,
    ) == pytest.approx((218_500 * input_price + 10_000 * output_price) / 1_000_000)
    for alias in (f"{family}5.5", f"claude-{family}-5-5"):
        assert models.resolve_model(alias) == old
    assert models.resolve_model(family) == model
    assert models.resolve_model(f"hub{family}") == hub
    assert models.resolve_model(f"hub{family}55") == f"hub-claude-{family}-5-5"
    assert models.resolve_model("hub") == "hub-claude-sonnet-5-6"
    assert models.DEFAULT_MODEL == "claude-sonnet-5-6[1m]"
    models.validate_model_registry()


@pytest.mark.parametrize("old_first", [True, False])
def test_proxy_refresh_preserves_versioned_aliases_and_defaults(old_first):
    from tests.test_claude_isolated_profiles import _registry_snapshot

    with _registry_snapshot():
        ids = ("hubopus5.6", "sonnet5.6", "opus5.6", "hubsonnet5.6", "opus", "sonnet",
               "hubopus", "hubsonnet", "hub", "hubopus55", "opus5.5", "hubsonnet55", "sonnet5.5")
        if old_first:
            ids = ids[::-1]
        specs = {alias: models.get_model_spec(models.resolve_model(alias)) for alias in ids}
        models._clear_selectable_models()
        for spec in dict.fromkeys(specs.values()):
            models.register_model(spec)
        models._generate_semantic_aliases()
        for alias, spec in specs.items():
            assert models.resolve_model(alias) == spec.id


def test_proxy_without_claude56_keeps_only_explicit_legacy_routes():
    from tests.test_claude_isolated_profiles import _registry_snapshot

    with _registry_snapshot():
        old = {
            alias: models.get_model_spec(models.resolve_model(alias))
            for alias in ("opus5.5", "hubopus55", "sonnet5.5", "hubsonnet55")
        }
        models._clear_selectable_models()
        for spec in old.values():
            models.register_model(spec)
        models._generate_semantic_aliases()
        for alias, spec in old.items():
            assert models.resolve_model(alias) == spec.id
        for alias in ("opus", "hubopus", "sonnet", "hubsonnet", "hub"):
            with pytest.raises(ValueError, match="unknown model"):
                models.resolve_model(alias)


@pytest.mark.parametrize("family", ["opus", "sonnet"])
def test_claude56_personal_agent_requires_explicit_billing(family, monkeypatch):
    model = models.resolve_model(family)
    models.ensure_dashboard_visible(model)
    with pytest.raises(ValueError, match=models.AGENT_HUB_ROUTE_RULE):
        models.ensure_spawn_allowed(model, model_reason="requested by owner")
    models.ensure_spawn_allowed(model, billing="api_credit")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "claude")
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_spawn_allowed(model, billing="api_credit")


@pytest.mark.parametrize("family", ["opus", "sonnet"])
def test_hub56_requires_direct_relay_and_only_sonnet_requires_studio(family, monkeypatch, configured_hub):
    alias = f"hub{family}5.6"
    model = f"hub-claude-{family}-5-6"
    studio = "/projects/studio-alpha"
    assert models.resolve_model(alias) == models.resolve_model(model) == model
    assert models.backend_for_model(model) == "hub"
    assert models.get_model_spec(model).provider == "hub"
    assert models.scope_gate_kwargs(model, studio) == ({"scope": studio} if family == "sonnet" else {})
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    for route in (alias, model, f" {model.upper()} "):
        if family == "opus":
            models.ensure_project_model_allowed(route, "/other", repo_path=studio)
            assert models.validate_model_reason(route, "explicit owner request", scope="/other") == ""
        else:
            with pytest.raises(ValueError, match="designated studio project"):
                models.ensure_project_model_allowed(route, "/other", repo_path=studio)
            with pytest.raises(ValueError, match="designated studio project"):
                models.validate_model_reason(route, "explicit owner request", scope="/other")
    if family == "opus":
        models.ensure_dashboard_visible(model)
    else:
        with pytest.raises(ValueError, match="designated studio project"):
            models.ensure_dashboard_visible(model)
    # Even a configured legacy Hub and another enabled Direct provider cannot serve 5.6.
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.execution_backend_for_model(model)
    with pytest.raises(ValueError, match="direct relay"):
        models.ensure_hub_orchestrator_allowed(alias, is_orchestrator=True)
    for check in (models.ensure_dashboard_visible, models.ensure_spawn_allowed, models.ensure_hub_worker_allowed):
        with pytest.raises(ValueError, match="direct Claude relay"):
            check(model, scope=studio)
    legacy = f"hub{family}55"
    assert models.execution_backend_for_model(models.resolve_model(legacy)) == "hub"


@pytest.mark.parametrize("family", ["opus", "sonnet"])
def test_hub56_direct_studio_admission_and_revocation(family, monkeypatch):
    db.init_db()
    alias = f"hub{family}5.6"
    model = models.resolve_model(alias)
    studio = "/projects/studio-alpha"
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    assert models.execution_backend_for_model(model) == "claude"
    models.ensure_hub_orchestrator_allowed(alias, is_orchestrator=True)
    models.ensure_hub_worker_allowed(alias, scope=studio)
    models.ensure_dashboard_visible(model, scope=studio)
    models.ensure_spawn_allowed(model, scope=studio)
    if family == "opus":
        models.ensure_spawn_allowed(model, scope="/other", model_reason="owner")
    else:
        with pytest.raises(ValueError, match="designated studio project"):
            models.ensure_spawn_allowed(model, scope="/other", model_reason="owner")
    with pytest.raises(ValueError, match="billing"):
        models.ensure_spawn_allowed(model, scope=studio, billing="api_credit")
    models.set_model_flags(model, agents=False)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(model, scope=studio)
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(ValueError, match="direct Claude relay"):
        models.ensure_hub_worker_allowed(alias, scope=studio)


def test_hub56_effort_is_version_and_family_specific():
    for alias in ("hubopus", "hubopus5.6", "hubopus55"):
        for level in ("xhigh", "max"):
            models.validate_model_effort(alias, level)
            models.validate_effort_override(alias, level)
            assert models.is_effort_override(alias, level)
        assert models.HUB_EFFORT_OVERRIDES[models.resolve_model(alias)] == "max"
    for alias in ("hub", "hubsonnet", "hubsonnet5.6"):
        models.validate_model_effort(alias, "high")
        for effort in ("xhigh", "max", "persistent"):
            with pytest.raises(ValueError, match="effort"):
                models.validate_model_effort(alias, effort)
    for alias in ("hubsonnet5.6", "opus5.6", "sonnet5.6"):
        with pytest.raises(ValueError, match="effort override"):
            models.validate_effort_override(alias, "max")


def test_effort_override_excludes_defaults_and_persistent_mode():
    assert models.is_effort_override("hubneon", "xhigh")
    assert models.is_effort_override("hubastra", "max")
    assert not models.is_effort_override("hubastra", "xhigh")
    assert not models.is_effort_override("hubneon", "max")
    models.validate_model_effort("hubastra", "xhigh")
    models.validate_model_effort("hubastra", "persistent")
    for alias in ("hubopus", "hubopus55", "hubneon", "hubastra", "opus", "hubsonnet"):
        for level in (None, "high", "persistent"):
            assert not models.is_effort_override(alias, level)


def test_model_change_rejects_non_string_model():
    with pytest.raises(ValueError, match="model"):
        models.validate_model_change_effort([], "max")


@pytest.mark.parametrize("model", ["hubopus", " HUBOPUS5.6 ", models.HUB_OPUS56_MODEL])
def test_model_change_effort_accepts_only_explicit_hub_opus_56_levels(model):
    for level in (None, "xhigh", "max"):
        models.validate_model_change_effort(model, level)
    for level in ("low", "medium", "high", "persistent", "MAX", "", [], {}, 0, False):
        with pytest.raises(ValueError, match="effort"):
            models.validate_model_change_effort(model, level)


@pytest.mark.parametrize("model", ["hubopus55", "opus", "hubsonnet", "hubastra", "hubneon", "hubsol"])
def test_other_model_changes_keep_existing_effort_contract(model):
    models.validate_model_change_effort(model, None)
    for level in ("xhigh", "max"):
        with pytest.raises(ValueError, match="effort"):
            models.validate_model_change_effort(model, level)
