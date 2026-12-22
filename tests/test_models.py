import json

import pytest

from app import db
from app.models import (
    ALIASES, BACKENDS, CONTEXT_LIMITS, DEFAULT_MODEL, MODEL_FLAGS_KV_KEY,
    MODELS, RETIRED_SELECTABLE_MODEL_IDS, SELECTABLE_MODEL_SPECS,
    TOKEN_PRICES, ensure_spawn_allowed,
    get_model_flags, get_model_spec, hub_alternative_hint, resolve_model,
)
from app.routes import sessions as sessmod


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Exercise the real admission functions without external telemetry."""


def _enable_stale_flags(*ids):
    db.init_db()
    db.kv_set(MODEL_FLAGS_KV_KEY, json.dumps({
        mid: {"agents": True, "dashboard": True} for mid in ids
    }))


@pytest.mark.parametrize("model", [None, "claude-opus-5-5[1m]", "gpt-6.2-sol", "sonnet", "sol"])
def test_hub_alternative_hint_is_available_for_native_subscription_routes(model, monkeypatch):
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: None)

    hint = hub_alternative_hint(model)

    # Owner stack: name the recommended Hub routes and exclude forbidden routes (V-1318).
    for route in ("hubopus' (high effort)", "hubsonnet' (high)", "model='hubneon'",
                  "model='hubhelium'", "model='hubsol'", "model='hubastra'"):
        assert route in hint
    assert all(term in hint for term in ("specialist", "designated studio", "deny_hub", "Direct Relay", "quota"))
    assert all(route not in hint for route in ("hubluna", "hubargon", "hubcarbon", "hubhaiku"))


@pytest.mark.parametrize("model", [None, "claude-opus-5-5[1m]", "gpt-6.1-sol"])
def test_hub_alternative_hint_is_empty_when_unconfigured(model, monkeypatch):
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: "not configured")

    assert hub_alternative_hint(model) == ""


@pytest.mark.parametrize("model", ["hubsol", "hubsonnet", "grok", "missing-model"])
def test_hub_alternative_hint_is_empty_for_other_runtimes_and_unknown_models(model, monkeypatch):
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: None)

    assert hub_alternative_hint(model) == ""


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("sol", "gpt-6.2-sol"),
        ("astra", "gpt-6.3-astra"),
        ("astra62", "gpt-6.2-astra"),
        ("hubastra", "hub-gpt-6.3-astra"),
        ("hubastra62", "hub-gpt-6.2-astra"),
        ("luna", "gpt-6-luna"),
        ("agy-argon", "antigravity/gemini-4-argon-medium"),
    ],
)
def test_resolve_model_aliases(alias: str, expected: str) -> None:
    assert resolve_model(alias) == expected


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("sol", "gpt-6.2-sol"),
        ("luna", "gpt-6-luna"),
    ],
)
def test_create_session_request_resolves_model_alias(alias: str, expected: str) -> None:
    req = sessmod.CreateSessionRequest(name="w-child", cwd="/tmp", model=alias)
    assert req.model == expected


def test_sonnet_alias_selects_56_and_explicit_legacy_ids_keep_55():
    model_id = "claude-sonnet-5-5[1m]"
    assert resolve_model("sonnet") == DEFAULT_MODEL == "claude-sonnet-5-6[1m]"
    with pytest.raises(ValueError, match="unknown model"):
        resolve_model("claude-sonnet-5[1m]")
    assert resolve_model("claude-sonnet-4-6") == model_id
    assert resolve_model("claude-sonnet-4-5") == model_id
    assert resolve_model("claude-sonnet-5-1m") == model_id
    assert resolve_model("sonnet5") == model_id
    assert resolve_model("sonnet5.5") == model_id
    assert resolve_model("claude-sonnet-5-5") == model_id
    assert model_id in MODELS
    assert "claude-sonnet-5[1m]" not in MODELS
    assert MODELS[model_id] == "Sonnet 5.5 (1M)"
    assert CONTEXT_LIMITS[model_id] == 1_000_000
    assert TOKEN_PRICES[model_id]["input"] == 2.0
    assert TOKEN_PRICES[model_id]["output"] == 10.0
    assert BACKENDS[model_id] == "claude"
    _enable_stale_flags(model_id)
    assert get_model_flags(model_id) == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="disabled for agents"):
        ensure_spawn_allowed(model_id, billing="api_credit")


def test_selectable_models_match_the_curated_catalog():
    expected = {
        "claude-opus-5-6[1m]", "claude-sonnet-5-6[1m]",
        "hub-claude-opus-5-6", "hub-claude-sonnet-5-6",
        "claude-opus-5-5[1m]", "claude-sonnet-5-5[1m]", "gpt-6-luna",
        "gpt-5.3-codex-spark", "grok-4.6", "claude-opus-4-6[1m]",
        "claude-haiku-5-5", "claude-fable-5-1[1m]",
        "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra", "GigaChat-2", "GigaChat-2-Max", "GigaChat-3-Ultra",
        "GigaChat-2-Pro", "GigaChat-3-Lightning", "GigaChat-3-Pro",
        "hub-claude-haiku-5-5", "hub-claude-sonnet-5-5", "hub-claude-opus-5-5",
        "hub-gpt-6-luna", "hub-gpt-6.2-sol", "hub-gpt-6.2-astra", "hub-gpt-6.3-astra", "hub-grok-4.7",
        "hub-gemini-4-neon", "hub-gemini-4-argon", "hub-gemini-4-carbon", "hub-gemini-4-hydrogen",
        "hub-gemini-4-helium",
        "opencode/subq-savant-1.4-free", "opencode/deepseek-v4.1-flash-free", "opencode/hy4-flash-free",
    }
    # Antigravity (05.11.2026) and Gemini Web (05.11.2026) runtimes declare their own rows.
    from app.gemini_web_auth import MODELS as gemini_web_models
    from app.models import ANTIGRAVITY_RAW_MODELS
    expected |= {f"antigravity/{raw}" for raw in ANTIGRAVITY_RAW_MODELS}
    expected |= {f"gemini-web/{raw}" for raw in gemini_web_models}
    assert {spec.id for spec in SELECTABLE_MODEL_SPECS} == expected
    from app.models import FREE_POOL_MODEL_IDS
    assert set(MODELS) == expected | set(FREE_POOL_MODEL_IDS)
    retired_ids = RETIRED_SELECTABLE_MODEL_IDS
    assert retired_ids.isdisjoint(ALIASES.values())
    assert retired_ids.isdisjoint(MODELS)
    assert resolve_model("grok") == "grok-4.6"
    assert resolve_model("sol") == "gpt-6.2-sol"


def test_haiku_55_replaces_haiku_45_in_the_selectable_registry():
    model_id = "claude-haiku-5-5"
    assert resolve_model("haiku") == model_id
    assert model_id in MODELS
    assert "claude-haiku-4-5" not in MODELS
    assert CONTEXT_LIMITS[model_id] == 1_000_000
    assert TOKEN_PRICES[model_id]["input"] == 0.10
    assert TOKEN_PRICES[model_id]["output"] == 0.50
    with pytest.raises(ValueError, match="unknown model"):
        resolve_model("claude-haiku-4-5")


def test_claude_cache_rates_and_prompt_tier_are_registry_data():
    from app.models import TOKEN_PRICES

    for model_id in (
        "claude-fable-5-1[1m]", "claude-opus-5-5[1m]",
        "claude-sonnet-5-5[1m]", "claude-haiku-5-5",
        "claude-opus-4-6[1m]",
    ):
        assert TOKEN_PRICES[model_id]["cache_write_5m_multiplier"] == 1.25
        assert TOKEN_PRICES[model_id]["cache_write_1h_multiplier"] == 2.0

    assert TOKEN_PRICES["claude-fable-5-1[1m]"]["cache_read_multiplier"] == 0.025
    assert TOKEN_PRICES["claude-opus-5-5[1m]"]["cache_read_multiplier"] == 0.05
    assert TOKEN_PRICES["claude-sonnet-5-5[1m]"]["cache_read_multiplier"] == 0.05
    assert TOKEN_PRICES["claude-opus-4-6[1m]"]["cache_read_multiplier"] == 0.1
    assert TOKEN_PRICES["claude-haiku-5-5"]["prompt_price_threshold"] == 100000
    assert TOKEN_PRICES["claude-haiku-5-5"]["prompt_over_threshold_multiplier"] == 5.0


def test_codex_cache_read_multiplier_and_prices_match_codex_token_prices():
    from app.backend_codex import CODEX_TOKEN_PRICES
    from app.models import COMPAT_MODEL_SPECS, TOKEN_PRICES

    checked_ids: set[str] = set()
    for spec in (*SELECTABLE_MODEL_SPECS, *COMPAT_MODEL_SPECS.values()):
        if spec.runtime != "codex":
            continue
        prices = CODEX_TOKEN_PRICES.get(spec.id)
        if prices is None:
            continue
        checked_ids.add(spec.id)
        assert spec.cache_read_multiplier == pytest.approx(
            prices["cached"] / prices["input"]
        ), f"{spec.id}: cache_read_multiplier mismatch"
        if spec.price_input is not None or spec.price_output is not None:
            assert spec.price_input == prices["input"], f"{spec.id}: price_input mismatch"
            assert spec.price_output == prices["output"], f"{spec.id}: price_output mismatch"
            assert spec.price_input * spec.cache_read_multiplier == pytest.approx(
                prices["cached"]
            ), f"{spec.id}: cached price mismatch"
            assert "cache_read_multiplier" not in TOKEN_PRICES[spec.id]
        else:
            assert spec.id not in TOKEN_PRICES

    for mid in ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra"):
        assert mid in checked_ids
        assert get_model_spec(mid).cache_read_multiplier == 0.05


@pytest.mark.parametrize("model_id", ["gpt-6.1-terra"])
def test_astra_and_sol_are_manual_only_even_if_stored_flags_allow_agents(model_id):
    _enable_stale_flags(model_id)
    assert get_model_flags(model_id) == {"dashboard": True, "agents": False}
    with pytest.raises(ValueError, match="disabled for agents"):
        ensure_spawn_allowed(model_id)


def test_retired_models_keep_explicit_session_compatibility_without_becoming_selectable():
    import app.models as registry

    for model_id in (
        "gpt-5.6-luna", "gpt-5.6-sol", "gpt-6-sol", "gpt-5.6-terra",
        "gpt-5.5", "grok-4.5", "claude-opus-5[1m]", "claude-sonnet-5[1m]",
        "claude-opus-4-6",
    ):
        assert model_id in registry.COMPAT_MODEL_SPECS
        assert get_model_spec(model_id).id == model_id
        assert model_id not in MODELS
        with pytest.raises(ValueError, match="unknown model|retired"):
            resolve_model(model_id)


def test_worker_roles_use_admitted_hub_sol_model():
    from app.pipeline import load_pipeline

    for name in ("worker", "full-cycle"):
        role = load_pipeline("default").roles[name]
        assert role.model == "hub-gpt-6.2-sol"
        assert resolve_model(role.model) == "hub-gpt-6.2-sol"


@pytest.mark.parametrize("model", [
    "gpt-6.1-sol", "gpt-6-sol", "gpt-6-astra", "hub-gpt-6.1-sol", "hub-gpt-6-astra",
    "sol61", "gpt61sol", "astra6", "gpt6astra",
])
def test_retired_sol_astra_cannot_be_selected_even_with_enabled_flags(model):
    from app import models

    canonical = models.ALIASES.get(model, model)
    _enable_stale_flags(canonical)
    assert models.get_model_spec(canonical).id == canonical
    for guard in (models.resolve_model, models.ensure_spawn_allowed,
                  models.ensure_dashboard_visible, models.validate_model_reason):
        with pytest.raises(ValueError, match="retired"):
            guard(model)


def test_v1318_hub_luna_and_hub_terra_are_forbidden_while_hub_sol_astra_and_local_luna_pass(monkeypatch, configured_hub):
    from app import models

    _enable_stale_flags(*models.MODELS)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")

    assert models.HUB_LUNA_MODEL not in models.ALLOWED_HUB_WORKER_MODELS
    assert not any("terra" in mid for mid in models.ALLOWED_HUB_WORKER_MODELS)

    for forbidden in ("hubluna", "hub-gpt-6-luna", "hub-gpt-6.1-terra", "hub-gpt-6.2-terra"):
        with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE) as exc_info:
            models.ensure_hub_worker_allowed(forbidden)
        assert "hubluna" not in str(exc_info.value).split("; use ", 1)[1]
        with pytest.raises(ValueError):
            models.ensure_spawn_allowed(forbidden)

    with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE):
        models.ensure_spawn_allowed(models.resolve_model("hubluna"))

    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    for allowed in (
        "hubsol", "hub-gpt-6.2-sol", "hubastra", "hubastra62", "hub-gpt-6.2-astra",
        "hubastra63", "hub-gpt-6.3-astra",
        "hubneon", "hubhydrogen", "hubopus", "hubsonnet",
    ):
        resolved = models.resolve_model(allowed)
        context = models.scope_gate_kwargs(resolved, "/studio-alpha")
        models.ensure_hub_worker_allowed(allowed, **context)
        models.ensure_hub_worker_allowed(resolved, **context)
        models.ensure_spawn_allowed(resolved, **context)

    models.ensure_hub_worker_allowed("luna")
    models.ensure_spawn_allowed(models.resolve_model("luna"), model_reason="local cron watchdog")


@pytest.mark.parametrize("alias,model", [
    ("hubcarbon", "hub-gemini-4-carbon"),
    ("hubhaiku", "hub-claude-haiku-5-5"),
    ("hubargon", "hub-gemini-4-argon"),
    ("haiku", "claude-haiku-5-5"),
])
def test_v1319_historical_models_are_not_admitted_or_recommended(alias, model):
    from app import models

    _enable_stale_flags(model)
    assert models.resolve_model(alias) == model
    assert not models.get_model_spec(model).default_agents
    assert not models.get_model_flags(model)["agents"]
    if model.startswith("hub-"):
        for route in (alias, model):
            with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE):
                models.ensure_hub_worker_allowed(route, scope="/mnt/studio-alpha/game", role="specialist")
        with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE):
            models.ensure_spawn_allowed(model)
    else:
        with pytest.raises(ValueError, match="disabled for agents"):
            models.ensure_spawn_allowed(model, billing="api_credit")
    advice = models.recommend_task_route("Count files", "worker", alias)
    assert advice["selected_model"] == alias
    assert advice["recommended_model"] is None


def test_studio_scope_matches_configured_components_only(tmp_path, monkeypatch):
    from app import models

    monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS", raising=False)
    assert models.studio_path_tokens() == frozenset()
    assert not models.is_studio_scope("/studio-alpha/game")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", " Studio-Alpha, , studio-beta, studio-beta ")
    assert models.studio_path_tokens() == {"studio-alpha", "studio-beta"}
    for scope in ("/projects/STUDIO-ALPHA/game", "/studio-beta"):
        assert models.is_studio_scope(scope)
    for scope in ("", " ", "/not-studio-alpha", "/studio-alpha-extra", "/studio-alpha/../other"):
        assert not models.is_studio_scope(scope)
    (tmp_path / "ordinary").mkdir()
    (tmp_path / "studio-alpha").symlink_to(tmp_path / "ordinary")
    assert not models.is_studio_scope(str(tmp_path / "studio-alpha"))


@pytest.mark.parametrize("flag", ["studio", "allow_hub_claude"])
def test_studio_file_requires_exact_project_and_boolean_and_reloads(flag, tmp_path, monkeypatch):
    from app import models, hub_workspace

    config = tmp_path / "hub-projects.json"
    monkeypatch.delenv("ORCHESTRA_HUB_PROJECTS_FILE", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setattr(hub_workspace, "DATA_DIR", tmp_path)
    scope = str(tmp_path / "ordinary")
    for contents in ("{", "[]", "null", json.dumps({"*": {flag: True}}),
                     json.dumps({scope: {flag: 1}}), json.dumps({scope: {flag: "true"}})):
        config.write_text(contents)
        assert not models.is_studio_scope(scope)
    config.write_text(json.dumps({scope + "/": {flag: True}}))
    assert models.is_studio_scope(scope)
    assert not models.is_studio_scope(scope + "/child")
    models.ensure_project_model_allowed("hubsonnet", scope, repo_path=scope + "/child")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_project_model_allowed("hubsonnet", "/other", repo_path=scope)
    config.write_text(json.dumps({scope: {flag: False}}))
    assert not models.is_studio_scope(scope)


@pytest.mark.parametrize("route,legacy", [
    ("hub", "hub-claude-sonnet-5-5"),
    ("hubsonnet", "hub-claude-sonnet-5-5"),
    ("HUB-CLAUDE-SONNET-5-5", "hub-claude-sonnet-5-5"),
    ("hubopus", "hub-claude-opus-5-5"),
    ("HUB-CLAUDE-OPUS-5-5", "hub-claude-opus-5-5"),
])
def test_studio_admission_checks_aliases_and_worker_recovery(monkeypatch, route, legacy):
    from app import models, backend_hub

    scope = "/studio-alpha"
    backend = backend_hub.HubBackend(legacy, scope, scope=scope)
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    models.ensure_hub_worker_allowed(route, scope=scope)
    backend._ensure_model_allowed()
    _enable_stale_flags(legacy)
    with pytest.raises(ValueError, match="hidden"):
        models.ensure_dashboard_visible(legacy, scope=scope)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(legacy, scope=scope)
    monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS")
    with pytest.raises(ValueError, match="designated studio project"):
        models.ensure_hub_worker_allowed(route, scope=scope)
    with pytest.raises(ValueError, match="designated studio project"):
        backend._ensure_model_allowed()
