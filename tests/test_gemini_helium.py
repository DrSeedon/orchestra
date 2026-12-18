"""Offline Helium contracts. No transport startup or live quota reads."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import acp_mux, backend_antigravity as agy, db, hub_pool, hub_relay, models, quota_gate
from app.antigravity_acp import AcpProfile, AcpSessionError, ensure_interactive_input, select_model
from app.backend_hub import HubBackend
from app.events import MessageProvenance
from app.pipeline import get_role, resolve_effort

HUB = "hub-gemini-4-helium"
LEVELS = ("high", "medium", "low")
RAW = tuple(f"gemini-helium-{level}" for level in LEVELS)
LOCAL = tuple("antigravity/" + raw for raw in RAW)


def context(model, tmp_path, effort=None):
    return SimpleNamespace(
        model=model, effort=effort, profile="", cwd=str(tmp_path), system_prompt="",
        mcp_servers={}, context_limit=models.CONTEXT_LIMITS[model], resume_session_id=None,
    )


@pytest.mark.parametrize("model", (HUB, *LOCAL))
def test_exact_catalog_visibility_and_guards(tmp_path, monkeypatch, model):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "catalog.db")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    db.init_db()
    spec = models.get_model_spec(model)
    assert spec.default_dashboard and spec.default_agents
    assert spec.context_length == models.CONTEXT_LIMITS[model] == 1_000_000
    assert models.TOKEN_PRICES[model] == {"input": 1.5, "output": 7.5}
    assert models.supports_native_audio_input(model)
    models.ensure_dashboard_visible(model)
    models.ensure_spawn_allowed(model, role="worker", scope=str(tmp_path))
    with pytest.raises(ValueError, match="api_credit"):
        models.ensure_spawn_allowed(model, billing="api_credit")
    models.set_model_flags(model, agents=False)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(model, role="worker")
    models.set_model_flags(model, agents=True)
    models.set_provider_disabled(spec.runtime, True)
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_spawn_allowed(model, role="worker")


def test_only_requested_aliases_and_levels():
    models.validate_model_registry()
    aliases = {"hubhelium": HUB, "agy-helium": LOCAL[0],
               **{f"agy-helium-{level}": mid for level, mid in zip(LEVELS, LOCAL)}}
    assert {k: v for k, v in models.ALIASES.items() if "helium" in v} == aliases
    for alias, mid in aliases.items():
        assert models.resolve_model(alias.upper()) == mid
        assert models.supports_native_audio_input(alias)
    for invalid in (
        "helium", "gemini-helium-high", "hub-helium", "hubhelium-xhigh", HUB + "-xhigh",
        "hub-gemini-helium", "agy-helium-med", "agy-helium-xhigh", "agy-helium-high-extra",
        "antigravity/gemini-helium", "antigravity/gemini-helium-xhigh",
        "antigravity/gemini-4-helium-high",
    ):
        with pytest.raises(ValueError):
            models.resolve_model(invalid)
        assert not models.supports_native_audio_input(invalid)
    for invalid in ("gemini-helium-xhigh", "gemini-4-helium-high", "gemini-helium-high-extra"):
        assert not acp_mux.MODEL.fullmatch(invalid)
        with pytest.raises(AcpSessionError):
            acp_mux._model_request(invalid, None)


@pytest.mark.parametrize("level,raw,mid", zip(LEVELS, RAW, LOCAL))
def test_local_effort_quota_and_accounting(tmp_path, level, raw, mid):
    assert acp_mux.MODEL.fullmatch(raw)
    assert acp_mux._model_request(raw, None) == (raw, level)
    assert acp_mux._pool_quota_keys(raw) == ("gemini-weekly", "gemini-5h")
    assert quota_gate.quota_bucket_for_model(mid) == "antigravity_gemini"
    assert resolve_effort(get_role("default", "worker").effort, mid, "antigravity") == level
    backend = agy.AntigravityBackend(context(mid, tmp_path))
    assert backend.model == raw and backend._relay_spec is None
    with pytest.raises(ValueError, match="interactive_only"):
        ensure_interactive_input(mid, MessageProvenance("platform", ("Orchestra",), "scheduler"))
    assert agy._antigravity_cost(raw, 1_000_000, 1_000_000, 100_000) == 2.325
    estimate = agy.estimate_antigravity_turn_usage(mid, context_tokens=100_000, tool_calls=1)
    assert estimate["cost_usd"] == 0.1575


@pytest.mark.parametrize("weekly,short", [(99, 0), (0, 65)])
def test_gemini_quota_windows_block_workers(weekly, short):
    from app.routes.system import _provider_usage_snapshot

    now = 1_800_000_000

    def bucket(used):
        return {"remaining_fraction": 1 - used / 100, "reset_time": "2027-01-15T08:30:00Z"}

    providers = _provider_usage_snapshot(None, None, None, {"gemini-weekly": bucket(weekly)},
                                         {"gemini-5h": bucket(short)})
    for mid in LOCAL:
        decision = quota_gate.evaluate_worker_admission(
            mid, providers, {"antigravity_gemini": now}, now=now, _include_alternatives=False,
        )
        assert decision.state == "blocked" and decision.reason_key == "hard_stop"
        assert decision.lane == "agy_gemini"


def test_relay_identity_and_free_accounting(monkeypatch, tmp_path):
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    assert models.execution_backend_for_model(HUB) == "hub"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    assert models.execution_backend_for_model(HUB) == "antigravity"
    assert models.backend_for_model(HUB) == "hub"
    assert hub_pool.provider_for_model("hubhelium") == "antigravity"
    assert hub_pool.alternative_model(HUB) == HUB
    assert quota_gate.quota_bucket_for_model(HUB) is None
    assert hub_relay.relay_underlying_model(HUB) == "gemini-helium-high"
    backend = agy.AntigravityBackend(context(HUB, tmp_path))
    assert backend._catalog_model == HUB
    assert backend.model == RAW[0] and backend.effort == "high"
    assert backend.home == tmp_path / "relay" / "antigravity-home"
    end = backend._end(ok=True, reason="end_turn", terminal={}, usage={
        "input_tokens": 1_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 100_000,
    }).metadata
    assert end["billing_mode"] == "free" and end["cost_usd"] == 0
    assert end["api_equivalent_usd"] == 2.325


@pytest.mark.parametrize("model", (HUB, *LOCAL))
def test_explicit_xhigh_refused_before_transport(model, tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    for override in ("xhigh", {model: "xhigh"}):
        with pytest.raises(ValueError, match="xhigh"):
            resolve_effort(override, model, models.backend_for_model(model))
    with pytest.raises(ValueError, match="xhigh"):
        agy.AntigravityBackend(context(model, tmp_path, "xhigh"))
    with pytest.raises(ValueError, match="xhigh"):
        hub_relay.relay_effort(model, "xhigh")
    with pytest.raises(AcpSessionError):
        acp_mux._model_request(RAW[0], "xhigh")


@pytest.mark.asyncio
async def test_hub_selection_enforces_both_limits(tmp_path):
    for role in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
        assert resolve_effort(get_role("default", role).effort, HUB, "hub") == "high"
    with pytest.raises(ValueError, match="xhigh"):
        HubBackend(HUB, str(tmp_path), effort="xhigh")
    for levels in (None, (), ("medium", "xhigh")):
        backend = HubBackend(HUB, str(tmp_path))
        assert backend._effort == "high"
        advertised = [] if levels is None else [{
            "id": "gemini-helium", "options": [{"id": "reasoningEffort", "type": "select",
                "options": [{"id": level} for level in levels]}] if levels else [],
        }]
        client = AsyncMock()
        client.tool_call.return_value = {"providers": [
            {"providerInstanceId": "antigravity", "models": advertised},
        ]}
        for level in (*LEVELS, "xhigh", "max"):
            if level not in LEVELS or (levels is not None and level not in levels):
                with pytest.raises(ValueError, match="does not support effort"):
                    await backend._model_selection(client, HUB, level)
            else:
                assert await backend._model_selection(client, HUB, level) == {
                    "instanceId": "antigravity", "model": "gemini-helium",
                    "options": {"reasoningEffort": level},
                }


@pytest.mark.asyncio
async def test_acp_exact_selection_and_no_fallback(tmp_path):
    owner = AcpProfile(tmp_path)
    owner.request = AsyncMock(return_value={})
    owner.remember_model_state("sid", {"models": {"currentModelId": RAW[-1], "availableModels": [
        {"modelId": mid} for mid in (*RAW, "gemini-helium-xhigh", "gemini-4-helium-high")
    ]}})
    for level, raw in zip(LEVELS, RAW):
        assert await select_model(owner, "sid", RAW[0], level) == raw
        owner.request.assert_called_with("session/set_model", {"sessionId": "sid", "modelId": raw})
    assert owner.request.await_count == 3
    owner.request.reset_mock()
    for model, effort in ((RAW[0], "xhigh"), ("gemini-helium-xhigh", "high"), ("gemini-4-helium-high", None)):
        with pytest.raises(AcpSessionError):
            await select_model(owner, "sid", model, effort)
    owner.remember_model_state("sid", {"models": {"currentModelId": RAW[1], "availableModels": [{"modelId": RAW[1]}]}})
    with pytest.raises(AcpSessionError, match="not advertised"):
        await select_model(owner, "sid", RAW[0])
    owner.request.assert_not_called()


@pytest.mark.asyncio
async def test_acp_split_selector_checks_ack_and_disallows_extra_levels(tmp_path):
    owner = AcpProfile(tmp_path)

    def options(current):
        return {"configOptions": [
            {"id": "model", "currentValue": "gemini-helium", "options": [{"value": "gemini-helium"}]},
            {"id": "thought_level", "currentValue": current,
             "options": [{"value": level} for level in (*LEVELS, "xhigh")]},
        ]}

    owner.remember_model_state("sid", options("low"))
    owner.request = AsyncMock(side_effect=[options("high"), options("medium")])
    with pytest.raises(AcpSessionError, match="not confirmed"):
        await select_model(owner, "sid", RAW[1])
    assert await select_model(owner, "sid", RAW[1]) == RAW[1]
    owner.request.assert_called_with("session/set_config_option", {
        "sessionId": "sid", "configId": "thought_level", "value": "medium",
    })
    with pytest.raises(AcpSessionError):
        await select_model(owner, "sid", RAW[1], "xhigh")
    assert owner.request.await_count == 2


@pytest.mark.asyncio
async def test_relay_retarget_requires_ack_and_restores_previous_model(monkeypatch, tmp_path):
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    old = "hub-gemini-4-hydrogen"
    backend = agy.AntigravityBackend(context(old, tmp_path))
    owner = AcpProfile(tmp_path)
    owner.sessions.add("sid")
    backend.session_id = "sid"
    backend._owner = owner
    owner.request = AsyncMock(return_value={})
    offered = {"currentModelId": backend.model, "availableModels": [{"modelId": backend.model}]}
    owner.remember_model_state("sid", {"models": offered})
    with pytest.raises(AcpSessionError, match="not advertised"):
        await backend.retarget_model(HUB)
    assert backend._catalog_model == old and backend.model == "gemini-4-hydrogen-high"
    owner.request.assert_not_called()
    offered["availableModels"].append({"modelId": RAW[0]})
    owner.remember_model_state("sid", {"models": offered})
    await backend.retarget_model(HUB)
    assert backend._catalog_model == HUB and backend.model == backend._selected_model == RAW[0]
    assert backend.context_limit == 1_000_000


def test_isolated_helium_usage_does_not_invent_a_weekly_window():
    raw = {"status": "SUCCESS", "command": {"data": {"groups": [
        {"label": "Helium", "buckets": [
            {"id": "5h", "remaining_fraction": 0.72, "reset_time": "2027-01-15T08:30:00Z"},
        ]},
    ]}}}
    result = agy.normalize_isolated_antigravity_quota(raw)
    assert result["five_hour"]["utilization"] == 28
    assert result["seven_day"] is None
