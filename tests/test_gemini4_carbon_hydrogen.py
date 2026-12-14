import pytest
from unittest.mock import AsyncMock

from app import backend_hub, models, quota_gate
from app.pipeline import get_role, load_pipeline, resolve_effort


def test_carbon_and_hydrogen_aliases_and_context_limits():
    assert models.resolve_model("hubneon") == "hub-gemini-4-neon"
    assert models.resolve_model("hubcarbon") == "hub-gemini-4-carbon"
    assert models.resolve_model("hubhydrogen") == "hub-gemini-4-hydrogen"
    assert models.resolve_model("agy-carbon") == "antigravity/gemini-4-carbon-medium"
    assert models.resolve_model("agy-hydrogen") == "antigravity/gemini-4-hydrogen-high"

    for raw in (
        "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
        "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high",
    ):
        full = f"antigravity/{raw}"
        assert full in models.MODELS
        assert models.CONTEXT_LIMITS[full] == 1_000_000
        decision = quota_gate.evaluate_worker_admission(full, {}, {}, now=1000.0)
        assert decision.provider == "antigravity_gemini"


@pytest.mark.parametrize("scope", ["/home/exampleuser/orchestra", "/home/exampleuser/seedon", "/mnt/studio-alpha/game"])
@pytest.mark.parametrize("alias", ["hubneon", "hubhydrogen", "hub-gemini-4-neon", "hub-gemini-4-hydrogen"])
def test_neon_and_hydrogen_admitted_across_all_project_scopes(scope, alias, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_ALLOW_CLAUDE_ALL", raising=False)
    models.ensure_hub_worker_allowed(alias, role="worker", pipeline="default", scope=scope, task_id="t1")


def test_default_pipeline_effort_for_neon_and_hydrogen():
    load_pipeline.cache_clear()
    for role_name in ("orchestrator", "sub-orchestrator", "worker", "full-cycle"):
        role = get_role("default", role_name)
        assert resolve_effort(role.effort, "hub-gemini-4-neon", "hub") == "high"
        assert resolve_effort(role.effort, "hub-gemini-4-hydrogen", "hub") == "high"


@pytest.mark.asyncio
async def test_hub_backend_model_selection_supports_carbon_and_unlisted_hydrogen():
    hb = backend_hub.HubBackend(model="hub-gemini-4-hydrogen", cwd="/tmp")
    mc = AsyncMock()
    # Simulate current T3 capabilities where Carbon is listed and Hydrogen is omitted by onlyListed=true.
    mc.tool_call = AsyncMock(return_value={
        "providers": [{
            "providerInstanceId": "antigravity",
            "models": [{
                "id": "gemini-4-carbon",
                "options": [{
                    "id": "reasoningEffort",
                    "type": "select",
                    "options": [{"id": "low"}, {"id": "medium"}, {"id": "high"}],
                }],
            }],
        }],
    })

    for eff in ("low", "medium", "high"):
        sel = await hb._model_selection(mc, "hub-gemini-4-carbon", eff)
        assert sel == {
            "instanceId": "antigravity",
            "model": "gemini-4-carbon",
            "options": {"reasoningEffort": eff},
        }
    with pytest.raises(ValueError, match="does not support effort 'xhigh'"):
        await hb._model_selection(mc, "hub-gemini-4-carbon", "xhigh")

    for eff in ("low", "medium", "high", "xhigh"):
        sel = await hb._model_selection(mc, "hub-gemini-4-hydrogen", eff)
        assert sel == {
            "instanceId": "antigravity",
            "model": "gemini-4-hydrogen",
            "options": {"reasoningEffort": eff},
        }
    with pytest.raises(ValueError, match="does not support effort 'max'"):
        await hb._model_selection(mc, "hub-gemini-4-hydrogen", "max")

    # Unlisted Neon fallback + explicit listed Neon catalog path
    for eff in ("low", "medium", "high", "xhigh"):
        sel = await hb._model_selection(mc, "hub-gemini-4-neon", eff)
        assert sel == {
            "instanceId": "antigravity",
            "model": "gemini-4-neon",
            "options": {"reasoningEffort": eff},
        }
    with pytest.raises(ValueError, match="does not support effort 'max'"):
        await hb._model_selection(mc, "hub-gemini-4-neon", "max")

    hb_listed = backend_hub.HubBackend(model="hub-gemini-4-neon", cwd="/tmp")
    mc_listed = AsyncMock()
    mc_listed.tool_call = AsyncMock(return_value={
        "providers": [{
            "providerInstanceId": "antigravity",
            "models": [{
                "id": "gemini-4-neon",
                "options": [{
                    "id": "reasoningEffort",
                    "type": "select",
                    "options": [{"id": "low"}, {"id": "medium"}, {"id": "high"}, {"id": "xhigh"}],
                }],
            }],
        }],
    })
    for eff in ("low", "medium", "high", "xhigh"):
        sel = await hb_listed._model_selection(mc_listed, "hub-gemini-4-neon", eff)
        assert sel == {
            "instanceId": "antigravity",
            "model": "gemini-4-neon",
            "options": {"reasoningEffort": eff},
        }
    with pytest.raises(ValueError, match="does not support effort 'max'"):
        await hb_listed._model_selection(mc_listed, "hub-gemini-4-neon", "max")


def test_antigravity_gemini4_dashboard_visibility_and_frontend_tokens():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    assert "antigravity/gemini-4-hydrogen-xhigh" not in models.MODELS
    for raw in (
        "gemini-4-carbon-medium", "gemini-4-carbon-high", "gemini-4-carbon-low",
        "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low",
        "gemini-4-argon-medium", "gemini-pro-orchestrator",
        "claude-opus-5-5-high", "claude-sonnet-5-5-high",
    ):
        full = f"antigravity/{raw}"
        spec = models.get_model_spec(full)
        assert spec.default_dashboard is True
        assert spec.default_agents is (full in models.ANTIGRAVITY_G1_AGENT_MODELS)
        assert spec.context_length == 1_000_000
    assert models.get_model_spec("antigravity/gemini-3.6-flash-low").default_agents is False

    css = (root / "app/static/css/design-system.css").read_text()
    for token in ("--model-carbon:", "--model-hydrogen:", "--model-argon:"):
        assert token in css

    theme_js = (root / "app/static/js/theme.js").read_text()
    for fam in ("carbon", "hydrogen", "argon"):
        assert f"['{fam}'," in theme_js

    app_js = (root / "app/static/js/app.js").read_text()
    assert "['antigravity', 'Antigravity']" in app_js



@pytest.mark.asyncio
async def test_antigravity_agent_markdown_accepted_by_agy_cli(tmp_path, monkeypatch):
    import json
    from app import antigravity_acp, backend_antigravity, db
    from app.runtime_registry import BackendBuildContext, build_backend

    db.init_db()
    auth_home = tmp_path / "ag-home"
    auth_home.mkdir()
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", auth_home)
    monkeypatch.setattr(backend_antigravity, "external_acp_mux_enabled", lambda: False)
    cwd = tmp_path / "ws"
    cwd.mkdir()
    backend = build_backend(
        "antigravity",
        BackendBuildContext(
            model="antigravity/gemini-4-carbon-medium",
            provider="google-antigravity",
            cwd=str(cwd),
            system_prompt="# Orchestra Prompt\n\nKeep working.",
            resume_session_id=None,
            mcp_servers={
                "orchestra": {
                    "command": "/opt/orchestra/python",
                    "args": ["/opt/orchestra/mcp_stdio.py"],
                    "env": {"ORCHESTRA_SESSION_ID": "test-carbon-cli"},
                }
            },
            is_orchestrator=True,
            scope=str(cwd),
            pipeline="default",
            role="orchestrator",
            profile="",
            effort="medium",
            context_limit=1_000_000,
        ),
    )
    await backend.connect()
    assert backend.home == auth_home.resolve()
    assert backend._owner is not None
    assert "# Orchestra Prompt" in backend.system_prompt
    # ACP profile requires explicit no-credit settings and never rewrites profile files.
    with pytest.raises(antigravity_acp.AcpError, match="no-credit settings"):
        backend._owner._check_settings()
    cli_cfg = auth_home / ".gemini/antigravity-acp/settings.json"
    cli_cfg.parent.mkdir(parents=True, exist_ok=True)
    cli_cfg.write_text(json.dumps({"useG1Credits": False}), encoding="utf-8")
    user_cfg = auth_home / ".gemini/config/config.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(json.dumps({"userSettings": {"useAiCredits": False}}), encoding="utf-8")
    backend._owner._check_settings()



def test_antigravity_carbon_cost_turn_usage_and_5h_quota(monkeypatch):
    import time
    from app.backend_antigravity import (
        _antigravity_cost,
        normalize_antigravity_five_hour_quota,
    )
    from app import db
    from app.routes import system
    from app.runtime_registry import BackendBuildContext, build_backend
    from app.session_turns import _cached_quota_snapshot

    db.init_db()

    # 1M fresh ($2.00) + 2M cached ($0.20) + 0.1M output incl thinking ($1.00) = $3.20
    assert _antigravity_cost("gemini-4-carbon-medium", 1_000_000, 2_000_000, 100_000) == 3.2
    # Hydrogen: 1M fresh ($1.50) + 1M cached ($0.075) + 0.1M output ($0.75) = $2.325
    assert _antigravity_cost("gemini-4-hydrogen-high", 1_000_000, 1_000_000, 100_000) == 2.325
    # Legacy unpriced model keeps None -> cost_unaccounted=True
    assert _antigravity_cost("gemini-3.6-flash-low", 1_000, 500, 100) is None

    b = build_backend(
        "antigravity",
        BackendBuildContext(
            model="antigravity/gemini-4-carbon-medium",
            provider="google-antigravity",
            cwd="/tmp",
            system_prompt="test",
            resume_session_id="conv-123",
            mcp_servers={
                "orchestra": {
                    "command": "python3",
                    "args": [],
                    "env": {"ORCHESTRA_SESSION_ID": "sess-123"},
                }
            },
            is_orchestrator=True,
            scope="/tmp",
            pipeline="default",
            role="orchestrator",
            profile="",
            effort="medium",
            context_limit=1_000_000,
        ),
    )
    usage = {
        "input_tokens": 100_000,
        "output_tokens": 10_000,
        "thinking_tokens": 6_000,
        "cache_read_tokens": 500_000,
        "total_tokens": 110_000,
    }
    terminal = {
        "conversation_id": "conv-123",
        "status": "SUCCESS",
        "num_turns": 4,
        "duration_seconds": 12.345,
        "usage": usage,
    }
    # Seed zero cumulative baseline (as session/new does) so _turn_deltas computes exact turn deltas.
    b._baseline_key = b._conversation_key()
    b._cumulative = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens", "num_turns", "duration_seconds"),
        0,
    )
    deltas = b._turn_deltas(terminal)
    ev = b._end(ok=True, reason="end_turn", usage=deltas, terminal=terminal)
    assert ev.metadata["cost_unaccounted"] is False
    assert ev.metadata["cost_is_delta"] is True
    # 0.1*2.0 + 0.5*0.1 + 0.01*10.0 = 0.20 + 0.05 + 0.10 = 0.35
    assert ev.metadata["cost_usd"] == pytest.approx(0.35)
    assert ev.metadata["cost_usd_cached"] == pytest.approx(0.35)
    assert ev.metadata["event_id"].startswith("agy:conv-123:")
    assert ev.metadata["num_turns"] == 4
    assert ev.metadata["reasoning_tokens"] == 6000
    assert ev.metadata["turn_duration_ms"] == 12345

    raw_q = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.675,
                                "reset_time": "2026-11-19T19:00:07Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.95,
                                "reset_time": "2026-11-13T20:00:07Z",
                            },
                        ]
                    },
                    {
                        "buckets": [
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                                "reset_time": "2026-11-13T21:00:00Z",
                            }
                        ]
                    },
                ]
            },
        },
    }
    five_h = normalize_antigravity_five_hour_quota(raw_q)
    assert five_h["gemini-5h"]["remaining_fraction"] == pytest.approx(0.95)
    assert five_h["3p-5h"]["remaining_fraction"] == pytest.approx(1.0)

    now = time.time()
    monkeypatch.setattr(
        system,
        "_antigravity_usage_cache",
        {
            "data": {
                "gemini-weekly": {
                    "remaining_fraction": 0.675,
                    "reset_time": "2026-11-19T19:00:07Z",
                },
                "3p-weekly": {
                    "remaining_fraction": 0.35,
                    "reset_time": "2026-11-19T18:24:00Z",
                },
            },
            "five_hour": five_h,
            "ts": now,
        },
    )
    snap = _cached_quota_snapshot(
        "antigravity", "antigravity/gemini-4-carbon-medium", now=now
    )
    assert snap["state"]["quota_five_hour_pct"] == pytest.approx(5.0)
    assert snap["state"]["quota_seven_day_pct"] == pytest.approx(32.5)



def test_cli_environment_injects_antigravity_proxy_and_preserves_local_no_proxy(
    tmp_path, monkeypatch
):
    from app.backend_antigravity import cli_environment

    monkeypatch.setenv("ANTIGRAVITY_PROXY_URL", "http://127.0.0.1:18080")
    monkeypatch.setenv("NO_PROXY", "internal.local")
    monkeypatch.delenv("no_proxy", raising=False)
    env = cli_environment(tmp_path / "home")

    assert env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:18080"
    assert env["https_proxy"] == "http://127.0.0.1:18080"
    assert env["http_proxy"] == "http://127.0.0.1:18080"
    for host in ("internal.local", "localhost", "127.0.0.1", "::1"):
        assert host in env["NO_PROXY"].split(",")
        assert host in env["no_proxy"].split(",")


@pytest.mark.asyncio
async def test_disabled_antigravity_provider_never_spawns_agy_in_readiness_or_usage(
    monkeypatch,
):
    from app import backend_antigravity as ba
    from app.models import set_provider_disabled
    from app.runtime_registry import RuntimeReadinessContext

    calls = []

    async def forbidden_cli(*args, **kwargs):
        calls.append(args)
        raise AssertionError("_cli must not be spawned while antigravity is disabled")

    monkeypatch.setattr(ba, "_cli", forbidden_cli)
    monkeypatch.setattr(ba, "_run_antigravity_quota_probe", forbidden_cli)
    set_provider_disabled("antigravity", True)

    readiness = await ba.antigravity_readiness(
        RuntimeReadinessContext(model="antigravity/gemini-4-carbon-medium", profile="")
    )
    assert readiness.credentials_ready is False
    assert readiness.catalog_ready is False
    assert "disabled" in readiness.reason.lower()

    assert isinstance(await ba.fetch_antigravity_usage(), dict)
    assert await ba.probe_antigravity_quota(allow_external=True) is None

    assert calls == []


@pytest.mark.asyncio
async def test_tos_403_account_disabled_trips_circuit_breaker_and_marks_credentials_error(
    tmp_path, monkeypatch
):
    import os
    import stat
    from app import backend_antigravity as ba, db, provider_safety
    from app.models import is_provider_disabled, set_provider_disabled

    db.init_db()
    monkeypatch.setattr(provider_safety, "_tripped_incidents_mem", set())
    set_provider_disabled("antigravity", False)
    assert is_provider_disabled("antigravity") is False

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        """#!/usr/bin/env python3
import json, sys
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "conv-tos",
        "status": "ERROR",
        "response": "",
        "error": "This service has been disabled in this account for violation of Terms of Service. Please submit an appeal to continue using this product.",
        "num_turns": 1,
        "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "thinking_tokens": 0, "total_tokens": 0},
    },
}), flush=True)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

    auth_home = tmp_path / "auth"
    acp_tok = auth_home / ".gemini/antigravity-acp/antigravity-oauth-token"
    acp_tok.parent.mkdir(parents=True, exist_ok=True)
    acp_tok.write_text("dummy-token", encoding="utf-8")
    acp_tok.chmod(0o600)
    cli_tok = auth_home / ba.TOKEN_RELATIVE_PATH
    cli_tok.parent.mkdir(parents=True, exist_ok=True)
    cli_tok.symlink_to(os.path.relpath(acp_tok, cli_tok.parent))

    monkeypatch.setattr(ba, "ANTIGRAVITY_BIN", str(fake_agy))
    monkeypatch.setattr(ba, "ANTIGRAVITY_AUTH_HOME", auth_home)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock(return_value=None))

    with pytest.raises(RuntimeError, match="account disabled"):
        await ba._run_antigravity_quota_probe(auth_home)

    assert is_provider_disabled("antigravity") is True
