"""GPT-6.3 Astra rollout (Stage 1 V-1456 + Stage 3 V-1462): 6.3 defaults with 6.2 rollback."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import (
    backend_codex,
    backend_hub,
    codex_speed,
    db,
    hub_pool,
    hub_relay,
    models,
    pipeline,
    provider_accounts,
    quota_gate,
)
from app.backend_codex import (
    CODEX_CONTEXT_LIMITS,
    CODEX_REASONING_EFFORTS,
    CODEX_TOKEN_PRICES,
    CodexBackend,
    _codex_cost,
)
from app.session import AgentSession

ROOT = Path(__file__).resolve().parents[1]


def test_astra63_model_specs_pricing_and_fast_allowance():
    native = models.get_model_spec("gpt-6.3-astra")
    assert native.name == "GPT-6.3 Astra"
    assert native.runtime == "codex"
    assert native.provider == "openai"
    assert native.context_length == 272000
    assert native.price_input == 8.0
    assert native.price_output == 40.0
    assert native.cache_read_multiplier == 0.05
    assert native.default_agents is True

    for mid in ("gpt-6.2-astra", "gpt-6.3-astra"):
        spec = models.get_model_spec(mid)
        assert spec.cache_read_multiplier == 0.05
        assert spec.price_input * spec.cache_read_multiplier == pytest.approx(
            CODEX_TOKEN_PRICES[mid]["cached"]
        )

    hub = models.get_model_spec("hub-gpt-6.3-astra")
    assert hub.name == "Hub: GPT-6.3 Astra"
    assert hub.runtime == "hub"
    assert hub.provider == "multicode"
    assert hub.default_agents is True

    assert CODEX_CONTEXT_LIMITS["gpt-6.3-astra"] == 272000
    assert CODEX_TOKEN_PRICES["gpt-6.3-astra"] == {
        "input": 8.0,
        "cached": 0.40,
        "write": 10.0,
        "output": 40.0,
    }
    standard = _codex_cost("gpt-6.3-astra", 1000, 800, 100, 20)
    expected = (100 * 8.0 + 800 * 0.40 + 100 * 10.0 + 20 * 40.0) / 1e6
    assert standard == pytest.approx(expected)
    assert _codex_cost("gpt-6.3-astra", 1000, 800, 100, 20, speed="fast") == pytest.approx(2 * standard)

    assert codex_speed.CODEX_FAST_ALLOWANCE["gpt-6.3-astra"] == 2
    assert codex_speed.codex_speed_view("codex", "gpt-6.3-astra", "fast") == {
        "codex_speed": "fast",
        "codex_fast_allowance_multiplier": 2,
    }
    assert codex_speed.codex_speed_view("hub", "hub-gpt-6.3-astra", "fast") == {
        "codex_speed": "standard",
        "codex_fast_allowance_multiplier": None,
    }


def test_astra63_stage3_canonical_aliases_and_62_rollback():
    assert models.resolve_model("astra") == "gpt-6.3-astra"
    assert models.resolve_model("astra63") == "gpt-6.3-astra"
    assert models.resolve_model("hubastra") == "hub-gpt-6.3-astra"
    assert models.resolve_model("hubastra63") == "hub-gpt-6.3-astra"
    # Stage 3 explicit fallback/rollback aliases preserved on 6.2.
    assert models.resolve_model("astra62") == "gpt-6.2-astra"
    assert models.resolve_model("hubastra62") == "hub-gpt-6.2-astra"
    assert models.HUB_ASTRA_MODEL == "hub-gpt-6.3-astra"
    assert models.HUB_ASTRA62_MODEL == "hub-gpt-6.2-astra"
    assert models.HUB_ASTRA63_MODEL == "hub-gpt-6.3-astra"
    assert provider_accounts.DEFAULT_CODEX_ACCOUNT_MODEL == "gpt-6.3-astra"
    # Retired error message references current Sol 6.2 / Astra 6.3 routes.
    with pytest.raises(ValueError, match="select Sol 6.2 or Astra 6.3"):
        models.resolve_model("gpt-6-astra")


def test_astra63_admission_native_and_hub(monkeypatch):
    monkeypatch.setattr(models, "_load_model_flags", lambda: {})
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: None)

    assert "gpt-6.3-astra" in models.NATIVE_CODEX_AGENT_MODELS
    assert "gpt-6.2-astra" in models.NATIVE_CODEX_AGENT_MODELS
    assert "gpt-6.3-astra" not in models.MANUAL_ONLY_MODEL_IDS
    assert "hub-gpt-6.3-astra" in models.ALLOWED_HUB_WORKER_MODELS
    assert "hub-gpt-6.2-astra" in models.ALLOWED_HUB_WORKER_MODELS

    for route in ("gpt-6.3-astra", "astra", "astra63", "astra62", "hub-gpt-6.3-astra", "hubastra", "hubastra63", "hubastra62"):
        resolved = models.resolve_model(route)
        models.ensure_hub_worker_allowed(route)
        models.ensure_hub_worker_allowed(resolved)
        models.ensure_spawn_allowed(resolved, scope="/projects/orchestra")
        models.ensure_dashboard_visible(resolved)


def test_astra63_hub_relay_and_hub_backend_mappings(monkeypatch):
    assert backend_hub.HUB_MODELS["hub-gpt-6.3-astra"] == ("codex", "gpt-6.3-astra")
    assert backend_hub.HUB_MODELS["hub-gpt-6.2-astra"] == ("codex", "gpt-6.2-astra")
    outbox = backend_hub.ORCHESTRATOR_OUTBOX_SECTION
    assert outbox.index("hub-gpt-6.3-astra") < outbox.index("hub-gpt-6.2-astra")
    assert hub_pool.provider_for_model("hub-gpt-6.3-astra") == "codex"
    assert hub_pool.provider_for_model("hubastra") == "codex"
    assert hub_pool.provider_for_model("hubastra63") == "codex"

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    assert hub_relay.direct_backend_type("hub-gpt-6.3-astra") is None
    assert hub_relay.relay_underlying_model("hub-gpt-6.3-astra") == "gpt-6.3-astra"
    assert hub_relay.relay_effort("hub-gpt-6.3-astra", None) == "high"
    assert models.execution_backend_for_model("hub-gpt-6.3-astra") == "hub"

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    assert hub_relay.direct_backend_type("hub-gpt-6.3-astra") == "codex"
    assert hub_relay.is_hub_direct_enabled("hub-gpt-6.3-astra") is True
    assert models.execution_backend_for_model("hub-gpt-6.3-astra") == "codex"
    assert models.backend_for_model("hub-gpt-6.3-astra") == "hub"


def test_astra63_effort_defaults_to_high_and_persistent_is_strictly_opt_in(tmp_path):
    assert "persistent" not in CODEX_REASONING_EFFORTS
    assert CODEX_REASONING_EFFORTS == {"low", "medium", "high", "xhigh", "max"}

    pipeline.load_pipeline.cache_clear()
    cfg = pipeline.load_pipeline("default")
    for role_name in cfg.roles:
        rr = pipeline.get_role("default", role_name)
        assert pipeline.resolve_effort(rr.effort, "gpt-6.3-astra", "codex") == "high", role_name
        assert pipeline.resolve_effort(rr.effort, "hub-gpt-6.3-astra", "hub") == "high", role_name
        assert pipeline.resolve_effort(rr.effort, "hub-gpt-6.3-astra", "codex") == "high", role_name
        assert pipeline.default_codex_effort("gpt-6.3-astra", role=role_name) == "high"
        assert pipeline.default_codex_effort("hub-gpt-6.3-astra", role=role_name) == "high"

    # Ordinary worker backend rejects non-catalog "persistent" and falls back to "high".
    ordinary = CodexBackend("gpt-6.3-astra", str(tmp_path), reasoning_effort="persistent")
    assert ordinary.reasoning_effort == "high"

    # Explicit evaluation actor may opt in to advertised effort strings.
    eval_backend = CodexBackend(
        "gpt-6.3-astra", str(tmp_path), reasoning_effort="persistent", evaluation_actor_id="eval-bench",
    )
    assert eval_backend.reasoning_effort == "persistent"


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,target", [
    ("gpt-6.2-sol", "gpt-6.3-astra"),
    ("hub-gpt-6.2-sol", "hub-gpt-6.3-astra"),
])
async def test_session_in_place_switch_to_astra63_sets_high_effort(tmp_path, monkeypatch, initial, target):
    db.init_db()
    if target.startswith("hub-"):
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    s = AgentSession(
        id=f"switch-{target}",
        name=f"switch-{target}",
        scope=str(tmp_path),
        cwd=str(tmp_path),
        model=initial,
        backend_type="codex",
        role="worker",
        is_orchestrator=False,
        effort="medium",
        pipeline="default",
        session_id="retained-native-id",
        mcp_servers={},
    )
    s._backend = CodexBackend(initial, str(tmp_path), resume_thread_id=s.session_id, reasoning_effort="medium")
    s._persist()
    await s._drain_persist()

    result = await s._change_model_in_place_locked(target, s.model, "codex")
    await s._await_log_futures()
    assert result["ok"] is True
    assert s.model == target
    assert s.effort == "high"
    assert s._backend.reasoning_effort == "high"
    assert s._backend.model == "gpt-6.3-astra"
    await s.abort_unpublished()


def test_astra63_quota_gate_routing_and_alternatives():
    assert quota_gate.quota_bucket_for_model("gpt-6.3-astra") == "codex"
    assert quota_gate.lane_for_model("gpt-6.3-astra", "codex") == "sol"
    assert quota_gate.quota_bucket_for_model("hub-gpt-6.3-astra") is None
    alts = quota_gate.ANTIGRAVITY_ALTERNATIVES["antigravity_gemini"]
    assert "hub-gpt-6.3-astra" in alts
    assert "hub-gpt-6.2-astra" in alts
    assert alts.index("hub-gpt-6.3-astra") < alts.index("hub-gpt-6.2-astra")


def test_astra63_frontend_selection_and_theme_metadata():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    app_js = (ROOT / "app/static/js/app.js").read_text()
    theme_js = (ROOT / "app/static/js/theme.js").read_text()
    tokens_css = (ROOT / "app/static/css/design-system.css").read_text()
    assert "--model-astra:" in tokens_css

    helpers = app_js[app_js.index("function _modelReasonForSelection("):app_js.index("async function _showModelPicker(")]
    family_block = theme_js[:theme_js.index("function _themeModelMeta(")]
    script = r"""
const assert = require('assert/strict');
const parts = JSON.parse(require('fs').readFileSync(0, 'utf8'));
function T(s) { return s; }
const window = { alert() { throw Error('unexpected alert'); }, prompt() { throw Error('unexpected prompt'); } };
eval(parts.helpers);
eval(parts.family_block);
assert.equal(_modelReasonForSelection('hub-gpt-6.3-astra'), '');
assert.equal(_modelReasonForSelection('gpt-6.3-astra'), '');
assert.equal(modelFamily('gpt-6.3-astra'), 'astra');
assert.equal(modelFamily('hub-gpt-6.3-astra'), 'astra');
"""
    res = subprocess.run(
        [node, "-e", script],
        input=json.dumps({"helpers": helpers, "family_block": family_block}),
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stdout + res.stderr
