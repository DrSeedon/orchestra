import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from app import claude_profiles, hub_pool, models, provider_safety
from app.backend_claude import ClaudeBackend
from app.backend_hub import HUB_MODELS, HubBackend
from app.quota_gate import QuotaGateError, get_worker_admission
from app.session import AgentSession


ROUTES = (
    ("hub-claude-opus-5-6", "claude-opus-5-6"),
    ("hub-claude-sonnet-5-6", "claude-sonnet-5-6"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,bare,effort,expected,orchestrator", [
    (*ROUTES[0], None, "high", True),
    (*ROUTES[0], "xhigh", "xhigh", False),
    (*ROUTES[1], None, "high", False),
    (*ROUTES[0], "max", "max", False),
    (*ROUTES[1], "medium", "medium", True),
])
async def test_direct_session_launches_exact_claude_cli_model(
    isolated_hub_env, tmp_path, monkeypatch, model, bare, effort, expected, orchestrator,
):
    relay = tmp_path / "relay"
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180/")
    monkeypatch.setenv("ORCHESTRA_CAPTURE_THINKING", "0")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "personal-config"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-local-api-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-local-oauth")
    monkeypatch.setenv("HTTPS_PROXY", "http://synthetic-proxy.invalid:80")
    monkeypatch.setenv("UNRELATED_FIXTURE", "synthetic-ambient-value")
    monkeypatch.setattr(provider_safety, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "bash-clean.sh")
    cli = relay / "bin" / "claude"
    cli.parent.mkdir(parents=True)
    cli.write_text(f"#!{sys.executable}\n" + '''
import json
import os
import sys
from pathlib import Path

assert os.environ["ANTHROPIC_API_KEY"] == ""
assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "RELAY_MANAGED_DUMMY"
assert os.environ["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18180"
assert "HTTPS_PROXY" not in os.environ
assert "UNRELATED_FIXTURE" not in os.environ
assert "127.0.0.1" in os.environ["NO_PROXY"].split(",")
if "-v" in sys.argv:
    print("2.1.197")
    sys.exit(0)
Path("launch.json").write_text(json.dumps({
    "model": sys.argv[sys.argv.index("--model") + 1],
    "effort": sys.argv[sys.argv.index("--effort") + 1],
    "config": os.environ["CLAUDE_CONFIG_DIR"],
}))
model = sys.argv[sys.argv.index("--model") + 1]
for line in sys.stdin:
    request = json.loads(line)
    if request["type"] == "control_request":
        print(json.dumps({"type": "control_response", "response": {"subtype": "success",
            "request_id": request["request_id"], "response": {}}}), flush=True)
    elif request["type"] == "user":
        usage = {"input_tokens": 100, "output_tokens": 20,
                 "cache_read_input_tokens": 40, "cache_creation_input_tokens": 0}
        print(json.dumps({"type": "assistant", "message": {
            "id": "fixture-message", "model": model, "usage": usage,
            "content": [{"type": "text", "text": "ok"}],
        }}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success", "duration_ms": 4,
            "duration_api_ms": 2, "is_error": False, "num_turns": 1,
            "session_id": "fixture-session", "usage": usage,
            "modelUsage": {model: {"inputTokens": 100, "outputTokens": 20,
                                   "cacheReadInputTokens": 40}},
        }), flush=True)
''')
    cli.chmod(0o700)
    session = AgentSession(
        id="test-claude56", name="test-claude56", scope=str(tmp_path), cwd=str(tmp_path),
        model=model, backend_type="hub", effort=effort, _is_orchestrator=orchestrator,
    )
    backend = session._make_backend()
    assert isinstance(backend, ClaudeBackend)
    assert session.model == model
    assert models.backend_for_model(model) == "hub"
    assert backend._price_model(bare) == model
    assert backend.handoff_expected_capabilities()["effective_window"] == models.get_model_spec(model).context_length
    await backend.connect()
    try:
        assert json.loads((tmp_path / "launch.json").read_text()) == {
            "model": bare, "effort": expected, "config": str(relay / "claude-home"),
        }
        if expected in {"xhigh", "max"}:
            assert backend._client.options.thinking == {"type": "adaptive"}
        await backend.send("test")
        async with asyncio.timeout(5):
            async for event in backend.events():
                if event.type == "turn_end":
                    break
            else:
                pytest.fail("synthetic Claude turn ended without a result")
        expected_cost = models.calculate_cached_cost_usd(
            model, input_tokens=100, output_tokens=20, cache_read_tokens=40,
            cache_write_5m_tokens=0, cache_write_1h_tokens=0,
        )
        assert expected_cost is not None
        assert event.metadata["cost_usd_cached"] == round(expected_cost, 6)
        assert event.metadata["max_tokens"] == models.get_model_spec(model).context_length
    finally:
        await backend.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("model,bare", ROUTES)
@pytest.mark.parametrize("direct", ["", "claude"])
async def test_stale_t3_routes_reject_before_thread_operations(
    model, bare, direct, isolated_hub_env, tmp_path, monkeypatch,
):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    assert model not in HUB_MODELS
    monkeypatch.setitem(HUB_MODELS, model, ("claudeAgent", bare))
    with pytest.raises(ValueError, match="direct Claude relay"):
        HubBackend(model, str(tmp_path), resume_session_id="stale")
    backend = HubBackend("hub-claude-sonnet-5-5", str(tmp_path))
    client = AsyncMock()
    backend._mc = client
    with pytest.raises(ValueError, match="direct Claude relay"):
        await backend.retarget_model(model)
    with pytest.raises(ValueError, match="direct Claude relay"):
        await backend._model_selection(client, model, None)
    assert backend.model == "hub-claude-sonnet-5-5"
    backend.model = model
    with pytest.raises(ValueError, match="direct Claude relay"):
        await backend.send("prompt")
    client.tool_call.assert_not_awaited()
    if not direct:
        with pytest.raises(ValueError, match="direct Claude relay"):
            models.execution_backend_for_model(model)
        with pytest.raises(ValueError, match="direct Claude relay"):
            ClaudeBackend(model, str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [route[0] for route in ROUTES])
@pytest.mark.parametrize("usable", [1, 0])
async def test_relay_uses_claude_pool_admission(model, usable, isolated_hub_env, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    fetch = AsyncMock(return_value={
        "available": True,
        "providers": {"claude": {"accounts": 1, "usable": usable, "threshold_pct": 100}},
    })
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", fetch)
    decision = await get_worker_admission(model)
    assert decision.provider == "hub_claude"
    assert decision.gated and decision.state == ("available" if usable else "blocked")
    if usable:
        assert await hub_pool.require_hub_capacity(model) is None
    else:
        with pytest.raises(QuotaGateError):
            await hub_pool.require_hub_capacity(model)
    fetch.assert_awaited_once()


@pytest.mark.parametrize("bare", [route[1] for route in ROUTES])
def test_isolated_local_profile_keeps_exact_1m_model(bare, isolated_hub_env, tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    canonical = f"{bare}[1m]"
    config = tmp_path / "profile-config"
    profiles = tmp_path / "profiles.json"
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(profiles))
    monkeypatch.setattr(provider_safety, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "bash-clean.sh")
    profiles.write_text(json.dumps({"profiles": {"example-profile": {
        "display_name": "Test Profile", "config_dir": str(config),
        "proxy_url": "http://127.0.0.1:18080",
        "models": [{"underlying": canonical}],
    }}}))
    model = f"example-profile/{canonical}"
    models.reload_claude_profile_models()
    try:
        session = AgentSession(
            id="test-profile", name="test-profile", scope=str(tmp_path), cwd=str(tmp_path),
            model=model, backend_type="claude", _is_orchestrator=True,
        )
        backend = session._make_backend()
        options = backend._make_client().options
        argv = SubprocessCLITransport(prompt="test", options=options)._build_command()
        assert argv[argv.index("--model") + 1] == canonical
        assert Path(options.env["CLAUDE_CONFIG_DIR"]) == config
        assert options.env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
        assert backend._relay_spec is None
    finally:
        profiles.unlink()
        claude_profiles.reset_claude_profiles_cache_for_tests()
        models.reload_claude_profile_models()
