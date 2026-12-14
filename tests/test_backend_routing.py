"""Exhaustive model/runtime/provider routing."""

import pytest
from unittest.mock import AsyncMock

from app.models import (
    ALIASES,
    BACKENDS,
    CONTEXT_LIMITS,
    MODELS,
    PROVIDER_METADATA,
    TOKEN_PRICES,
    ModelSpec,
    backend_for_model,
    cache_policy_for_runtime,
    fetch_models_from_proxy,
    get_model_spec,
    register_model,
    resolve_model,
    unregister_model,
    validate_model_registry,
)
@pytest.fixture
def isolated_model_registry(monkeypatch):
    import app.models as registry

    for name in (
        "MODELS",
        "CONTEXT_LIMITS",
        "ALIASES",
        "BACKENDS",
        "MODEL_PROVIDERS",
        "TOKEN_PRICES",
        "MODEL_SPECS",
    ):
        monkeypatch.setattr(registry, name, dict(getattr(registry, name)))
    monkeypatch.setattr(registry, "_proxy_connected", False)
    return registry


def test_spark_is_registered_for_codex_workers():
    model_id = "gpt-5.3-codex-spark"
    assert MODELS[model_id] == "GPT-5.3 Codex Spark"
    assert CONTEXT_LIMITS[model_id] == 128000
    assert BACKENDS[model_id] == "codex"
    assert ALIASES["spark"] == model_id
    assert backend_for_model(model_id) == "codex"


def test_opus5_registry_and_aliases():
    model_id = "claude-opus-5[1m]"
    spec = get_model_spec(model_id)

    assert model_id not in MODELS
    assert spec.runtime == "claude"
    assert spec.provider == "anthropic"
    assert spec.context_length == 1_000_000
    assert TOKEN_PRICES[model_id]["input"] == 5.0
    assert TOKEN_PRICES[model_id]["output"] == 25.0
    assert resolve_model("opus") == "claude-opus-5-5[1m]"
    for retired_alias in ("opus5", "claude-opus-5", model_id):
        with pytest.raises(ValueError, match="unknown model"):
            resolve_model(retired_alias)
    # Legacy Opus aliases now resolve to the currently selectable Opus model.
    assert resolve_model("claude-opus-4-8[1m]") == "claude-opus-5-5[1m]"
    with pytest.raises(ValueError, match="unknown model"):
        resolve_model("claude-opus-4-6")
    assert "claude-opus-4-8[1m]" not in MODELS
    assert get_model_spec("claude-opus-4-8[1m]").runtime == "claude"


def test_backend_for_model_registered_wins():
    model_id = "claude-sonnet-5-5[1m]"
    assert model_id in BACKENDS
    assert backend_for_model(model_id) == "claude"


@pytest.mark.parametrize("model_id", [
    "deepseek/deepseek-v5-future",
    "gpt-9-future",
    "grok-9.9-future",
    "x-ai/grok-4",
])
def test_unknown_model_fails_loud_instead_of_inferring(model_id):
    with pytest.raises(ValueError, match="unknown model") as exc:
        backend_for_model(model_id)
    assert "registered models:" in str(exc.value)
    with pytest.raises(ValueError, match="unknown model"):
        resolve_model(model_id)


def test_registered_model_spec_wins_over_name_prefix():
    model_id = "gpt-served-by-openrouter"
    register_model(ModelSpec(
        id=model_id,
        name="GPT via OpenRouter",
        runtime="harness",
        provider="openrouter",
        context_length=123456,
    ))
    try:
        assert backend_for_model(model_id) == "harness"
        assert get_model_spec(model_id).provider == "openrouter"
        assert get_model_spec(model_id).context_length == 123456
    finally:
        unregister_model(model_id)


@pytest.mark.asyncio
async def test_transport_https_proxy_is_not_treated_as_a_model_registry_proxy(
    monkeypatch,
    isolated_model_registry,
):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12339")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("UPSTREAM_API", raising=False)
    fetch = AsyncMock(return_value=True)
    monkeypatch.setattr(isolated_model_registry, "fetch_models_from_proxy", fetch)

    await isolated_model_registry.refresh_models()

    fetch.assert_not_awaited()


def test_model_registration_rejects_unknown_runtime_and_provider():
    with pytest.raises(ValueError, match="unknown agent runtime"):
        register_model(ModelSpec(
            id="vendor/model",
            name="Missing runtime",
            runtime="not-registered",
            provider="vendor",
        ))
    with pytest.raises(ValueError, match="provider 'vendor'.*not registered"):
        register_model(ModelSpec(
            id="vendor/model",
            name="Missing provider metadata",
            runtime="harness",
            provider="vendor",
        ))


def test_persisted_legacy_sonnet_has_exact_compatibility_route():
    spec = get_model_spec("claude-sonnet-4-6")
    assert spec.runtime == "claude"
    assert spec.provider == "anthropic"
    assert spec.context_length == 200000
    assert "claude-sonnet-4-6" not in MODELS


def test_registry_validator_covers_every_selectable_model():
    validate_model_registry()
    assert set(MODELS) == set(BACKENDS)
    for model_id in MODELS:
        spec = get_model_spec(model_id)
        assert spec.runtime in PROVIDER_METADATA
        assert spec.provider != "unknown"


def test_proxy_refresh_does_not_promote_retired_ids_to_selectable_routes():
    import app.models as registry

    for model_id in registry.RETIRED_SELECTABLE_MODEL_IDS:
        assert registry._proxy_model_spec({
            "id": model_id, "runtime": "codex", "provider": "openai",
        }) is None
        with pytest.raises(ValueError, match="retired and cannot be registered"):
            registry.register_model(ModelSpec(
                id=model_id, name=model_id, runtime="harness", provider="openrouter",
            ))


def test_proxy_spec_keeps_model_specific_claude_cache_pricing():
    import app.models as registry

    spec = registry._proxy_model_spec({
        "id": "claude-haiku-5-5",
        "runtime": "claude",
        "provider": "anthropic",
        "pricing": {"prompt": "0.0000001", "completion": "0.0000005"},
    })

    assert spec is not None
    assert spec.cache_read_multiplier == 0.1
    assert spec.cache_write_5m_multiplier == 1.25
    assert spec.cache_write_1h_multiplier == 2.0
    assert spec.prompt_price_threshold == 100000
    assert spec.prompt_over_threshold_multiplier == 5.0


def test_declaring_one_spec_populates_every_derived_view(isolated_model_registry):
    """Adding a model must mean editing SELECTABLE_MODEL_SPECS and nothing else.

    The five dicts below used to be hand-maintained in parallel, so forgetting one
    made a model either invisible in the picker or fatal at spawn.
    """
    registry = isolated_model_registry
    spec = ModelSpec(
        id="claude-hypothetical-9",
        name="Hypothetical 9",
        runtime="claude",
        provider="anthropic",
        context_length=333000,
        price_input=1.25,
        price_output=6.5,
    )

    assert spec.id not in registry.MODELS

    registry.register_model(spec)

    assert registry.MODELS[spec.id] == "Hypothetical 9"
    assert registry.CONTEXT_LIMITS[spec.id] == 333000
    assert registry.BACKENDS[spec.id] == "claude"
    assert registry.MODEL_PROVIDERS[spec.id] == "anthropic"
    assert registry.TOKEN_PRICES[spec.id]["input"] == 1.25
    assert registry.TOKEN_PRICES[spec.id]["output"] == 6.5
    assert registry.get_model_spec(spec.id) is spec
    registry.validate_model_registry()


def test_derived_views_carry_exactly_the_declared_specs():
    """#366 (contract changed): the registry is now a SUPERSET of the manifest —
    dynamically registered catalog models legitimately extend every view. What
    must still hold exactly: every manifest spec is present and consistent, and
    TOKEN_PRICES keeps its old rule for manifest specs."""
    import app.models as registry

    declared = {spec.id for spec in registry.SELECTABLE_MODEL_SPECS}
    assert declared <= set(MODELS)
    assert declared <= set(CONTEXT_LIMITS)
    assert declared <= set(registry.MODEL_PROVIDERS)
    # Only priced specs reach TOKEN_PRICES; Codex/Grok price in their backends.
    assert {spec.id for spec in registry.SELECTABLE_MODEL_SPECS
            if spec.price_input is not None or spec.price_output is not None} \
        <= set(TOKEN_PRICES)
    for spec in registry.SELECTABLE_MODEL_SPECS:
        assert MODELS[spec.id] == spec.name
        assert CONTEXT_LIMITS[spec.id] == spec.context_length
        assert BACKENDS[spec.id] == spec.runtime
        assert registry.MODEL_PROVIDERS[spec.id] == spec.provider


def test_opus46_legacy_session_is_compatible_and_priced():
    """Retired Opus 4.6 remains loadable and priced without being selectable."""
    spec = get_model_spec("claude-opus-4-6")
    assert "claude-opus-4-6" not in MODELS
    assert spec.runtime == "claude"
    assert spec.provider == "anthropic"
    assert spec.context_length == 200000
    assert get_model_spec("claude-opus-4-6[1m]").context_length == 1_000_000
    assert TOKEN_PRICES["claude-opus-4-6"]["input"] == 5.0
    assert TOKEN_PRICES["claude-opus-4-6"]["output"] == 25.0
    with pytest.raises(ValueError, match="unknown model"):
        resolve_model("claude-opus-4-6")
    assert resolve_model("claude-opus-4-6[1m]") == "claude-opus-4-6[1m]"
    # A retired model remains only in the explicit persisted-session map.
    import app.models as registry
    assert "claude-opus-4-6" in registry.COMPAT_MODEL_SPECS


def test_cache_policy_is_explicit_and_unknown_is_conservative():
    assert cache_policy_for_runtime("claude") == {
        "cache_ttl_seconds": 3600,
        "cache_ttl_approximate": False,
        "cache_persistent": False,
    }
    assert cache_policy_for_runtime("codex") == {
        "cache_ttl_seconds": 0,
        "cache_ttl_approximate": False,
        "cache_persistent": True,
    }
    assert cache_policy_for_runtime("harness") == {
        "cache_ttl_seconds": 0,
        "cache_ttl_approximate": True,
        "cache_persistent": False,
    }
    assert cache_policy_for_runtime("not-registered") == {
        "cache_ttl_seconds": 0,
        "cache_ttl_approximate": True,
        "cache_persistent": False,
    }


@pytest.mark.asyncio
async def test_models_api_exposes_runtime_provider_and_capabilities():
    from fastapi import Response

    from app.routes.system import list_models

    # #15 добавил маршруту параметр response — версия фронта уезжает заголовком
    response = await list_models(Response())
    sol = next(model for model in response["models"] if model["id"] == "gpt-6.2-sol")
    assert sol["runtime"] == "codex"
    assert sol["provider"] == "openai"
    assert sol["capabilities"]["event_stream"] == "per_turn"
    spark = next(model for model in response["models"] if model["id"] == "gpt-5.3-codex-spark")
    assert spark["runtime"] == "codex"
    assert spark["provider"] == "openai"
    assert spark["context_length"] == 128000
    assert set(response["provider_metadata"]) == set(PROVIDER_METADATA)
    assert response["provider_metadata"]["unknown"]["cache_ttl_seconds"] == 0


@pytest.mark.asyncio
async def test_proxy_model_fetch_omits_empty_authorization_header(monkeypatch):
    captured = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "gpt-6-luna", "context_length": 258400}]}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url, headers):
            captured["headers"] = headers
            return _Response()

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("app.models.httpx.AsyncClient", _Client)
    monkeypatch.setattr("app.models._proxy_connected", False)

    assert await fetch_models_from_proxy() is True
    assert captured["headers"] == {}


@pytest.mark.asyncio
async def test_paid_proxy_models_without_explicit_runtime_are_not_smuggled_into_harness(
    monkeypatch,
    isolated_model_registry,
):
    payload = {"data": [
        {
            "id": "deepseek/deepseek-v4-flash",
            "context_length": 1048576,
            "pricing": {"prompt": "0.000000098", "completion": "0.000000196"},
        },
        {
            "id": "deepseek/deepseek-v4-pro",
            "context_length": 1048576,
            "pricing": {"prompt": "0.000000435", "completion": "0.000000870"},
        },
    ]}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url, headers):
            return _Response()

    monkeypatch.setattr("app.models.httpx.AsyncClient", _Client)

    before = dict(isolated_model_registry.MODEL_SPECS)
    with pytest.raises(ValueError, match="must declare runtime/backend"):
        await isolated_model_registry.fetch_models_from_proxy(enterprise_mode=True)
    assert isolated_model_registry.MODEL_SPECS == before


@pytest.mark.asyncio
async def test_unreviewed_proxy_model_without_route_fails_before_mutation(
    monkeypatch,
    isolated_model_registry,
):
    before = dict(isolated_model_registry.MODEL_SPECS)

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "meta/new-model", "context_length": 1000}]}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url, headers):
            return _Response()

    monkeypatch.setattr("app.models.httpx.AsyncClient", _Client)

    with pytest.raises(ValueError, match="meta/new-model.*runtime/backend"):
        await isolated_model_registry.fetch_models_from_proxy(enterprise_mode=True)
    assert isolated_model_registry.MODEL_SPECS == before


@pytest.mark.asyncio
async def test_proxy_model_with_removed_opencode_runtime_is_rejected(
    monkeypatch,
    isolated_model_registry,
):
    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{
                "id": "x-ai/grok-4",
                "runtime": "opencode",
                "provider": "x-ai",
                "context_length": 256000,
            }]}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url, headers):
            return _Response()

    monkeypatch.setattr("app.models.httpx.AsyncClient", _Client)

    before = dict(isolated_model_registry.MODEL_SPECS)
    with pytest.raises(ValueError, match="provider 'x-ai' is not registered for runtime 'opencode'"):
        await isolated_model_registry.fetch_models_from_proxy(enterprise_mode=True)
    assert isolated_model_registry.MODEL_SPECS == before

    class _RemovedRuntimeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{
                "id": "x-ai/grok-4",
                "runtime": "removed-runtime",
                "provider": "x-ai",
                "context_length": 256000,
            }]}

    class _RemovedRuntimeClient(_Client):
        async def get(self, _url, headers):
            return _RemovedRuntimeResponse()

    monkeypatch.setattr("app.models.httpx.AsyncClient", _RemovedRuntimeClient)
    with pytest.raises(ValueError, match="unknown agent runtime 'removed-runtime'"):
        await isolated_model_registry.fetch_models_from_proxy(enterprise_mode=True)
    assert isolated_model_registry.MODEL_SPECS == before
