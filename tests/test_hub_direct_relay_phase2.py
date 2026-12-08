"""Offline coverage of relay routing and its separation from local provider state."""
from pathlib import Path
from unittest.mock import AsyncMock
import tomllib

import pytest

from app import hub_relay, hub_pool, models, quota_gate
from app.backend_claude import ClaudeBackend
from app.backend_codex import CodexBackend
from app.backend_grok import GrokBackend
from app.backend_hub import HubBackend
from app.hub_workspace import HubSsh
from app.session import AgentSession
from app.session_turns import _cached_quota_snapshot

_REAL_ADMISSION = quota_gate.get_worker_admission
_REAL_FETCH_RELAY_LIMITS = hub_pool._fetch_relay_limits


@pytest.mark.parametrize("model,provider,underlying,backend", [
    ("hub-gpt-6.2-sol", "codex", "gpt-6.2-sol", CodexBackend),
    ("hub-gpt-6.2-astra", "codex", "gpt-6.2-astra", CodexBackend),
    ("hub-claude-opus-5-5", "claude", "claude-opus-5-5", ClaudeBackend),
    ("hub-claude-sonnet-5-5", "claude", "claude-sonnet-5-5", ClaudeBackend),
    ("hub-grok-4.7", "grok", "grok-4.7", GrokBackend),
])
def test_native_backend_opt_in_preserves_hub_identity(tmp_path, monkeypatch, model, provider, underlying, backend):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a: "")
    mcp = {"orchestra": {"command": "mock-mcp", "env": {"ORCHESTRA_SESSION_ID": "worker"},
                         "enabled_tools": ["send_message", "update_progress"]}}
    def session():
        return AgentSession(id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
                            worktree_path=str(tmp_path / "worktree"), model=model, mcp_servers=mcp,
                            backend_type="hub")
    legacy = session()
    assert legacy.backend_type == "hub"
    assert isinstance(legacy._make_backend(), HubBackend)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", f" {provider.upper()} ")
    active = session()
    native = active._make_backend()
    assert active.model == model
    assert active.backend_type == provider
    assert isinstance(native, backend)
    assert native.model == underlying
    assert native.cwd == str(tmp_path / "worktree")
    assert native._mcp_servers["orchestra"] == mcp["orchestra"]
    assert models.backend_for_model(model) == "hub"
    assert quota_gate.quota_bucket_for_model(model) is None
    assert _cached_quota_snapshot(provider, model)["display"] == ()
    assert hub_relay.direct_backend_type(underlying) is None
    if provider == "claude":
        assert native._effort == ("xhigh" if "opus" in model else "high")
    else:
        assert native.reasoning_effort == "high"


def test_all_includes_staged_antigravity(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    for model in ("hub-gemini-4-neon", "hub-gemini-4-hydrogen"):
        assert hub_relay.direct_backend_type(model) == "antigravity"
        assert hub_relay.relay_underlying_model(model) == model.removeprefix("hub-") + "-high"
        assert models.execution_backend_for_model(model) == "hub"
    assert not hub_relay.is_hub_direct_enabled("gpt-6.2-sol")
    assert not hub_relay.is_hub_direct_enabled("hub-unknown")


def test_codex_uses_relay_routing_and_private_mcp_config(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "managed")
    base = tmp_path / "codex-home"
    base.mkdir()
    config = base / "config.toml"
    config.write_text('model_provider = "relay"\n[model_providers.relay]\n'
                      'base_url = "http://127.0.0.1:18180/v1"\n'
                      '[mcp_servers.foreign]\ncommand = "not-ours"\n')
    original = config.read_text()
    mcp = {"orchestra": {"command": "mock-mcp", "env": {"ORCHESTRA_SESSION_ID": "worker"},
                         "enabled_tools": ["send_message"]}}
    backend = CodexBackend("hub-gpt-6.2-sol", str(tmp_path), mcp_servers=mcp)
    env = backend._build_env()
    assert backend._codex_command()[0] == str(tmp_path / "bin/codex")
    assert str(tmp_path / "bin") in env["PATH"].split(":")
    assert "127.0.0.1" in env["NO_PROXY"].split(",")
    assert Path(env["CODEX_HOME"]) != base
    managed = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())
    assert managed["model_provider"] == "relay"
    assert set(managed["mcp_servers"]) == {"orchestra"}
    assert managed["mcp_servers"]["orchestra"]["enabled_tools"] == ["send_message"]
    assert config.read_text() == original
    backend.retarget_model("hub-gpt-6.2-astra")
    assert backend.model == "gpt-6.2-astra"


def test_claude_relay_opts_use_isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("MULTICODE_RELAY_BASE", "http://127.0.0.1:18180/")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "local"))
    backend = ClaudeBackend("hub-claude-opus-5-5", str(tmp_path), is_orchestrator=True)
    opts = backend._make_client().options
    assert opts.cli_path == str(tmp_path / "bin/claude")
    assert opts.model == "claude-opus-5-5"
    assert opts.effort == "xhigh"
    assert opts.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18180"
    assert opts.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-home")
    assert Path(opts.env["CLAUDE_CONFIG_DIR"]).is_dir()
    assert "127.0.0.1" in opts.env["NO_PROXY"].split(",")


def test_grok_relay_env_does_not_require_local_login(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", tmp_path / "grok-local-home")
    monkeypatch.setattr("app.backend_grok.GROK_USER_HOME", tmp_path / "absent")
    native = GrokBackend("hub-grok-4.7", str(tmp_path))
    env = native._build_env()
    assert native._relay_spec["binary_path"] == str(tmp_path / "bin/grok-wrapper")
    assert env["GROK_CLI_CHAT_PROXY_BASE_URL"].endswith("/grok/v1")
    assert env["GROK_XAI_API_BASE_URL"].endswith("/grok-media/v1")
    assert Path(env["GROK_HOME"]).name == "grok-relay-home"
    assert env["GROK_DISABLE_AUTOUPDATER"] == "1"


@pytest.mark.asyncio
async def test_hub_admission_is_still_pool_owned(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    mock = AsyncMock(return_value=object())
    monkeypatch.setattr("app.hub_pool.hub_admission", mock)
    model = "hub-gpt-6.2-sol"
    assert await _REAL_ADMISSION(model) is mock.return_value
    mock.assert_awaited_once_with(model)


@pytest.mark.asyncio
async def test_local_transport_never_executes_home_scrub(monkeypatch, tmp_path):
    monkeypatch.setenv("MULTICODE_HUB_LOCAL", "1")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    mock = AsyncMock(side_effect=AssertionError("local trace scrub must not run a shell"))
    monkeypatch.setattr(HubSsh, "run", mock)
    await HubSsh.from_env().scrub_traces("hub-0123456789abcdef", "mcp:abc")
    mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,stored,target", [("codex", "hub", "codex"), ("", "codex", "hub"),
                                                   ("codex", "codex", "codex")])
async def test_reload_preserves_history_but_not_incompatible_native_id(
    tmp_path, monkeypatch, enabled, stored, target,
):
    from app.manager import SessionManager

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", enabled)
    monkeypatch.setattr("app.manager.get_latest_runtime_handoff_for_session", lambda *_: None)
    monkeypatch.setattr("app.manager.get_confirmed_runtime_handoff_attempt", lambda *_: None)
    monkeypatch.setattr("app.manager.get_role", lambda *_: None)
    monkeypatch.setattr("app.manager.prompt_template_hash", lambda *_: "")
    monkeypatch.setattr("app.manager._make_mcp_config", lambda *a, **k: {})
    monkeypatch.setattr("app.manager.private_folder.ensure_main_private", lambda *_: None)
    manager = SessionManager()
    monkeypatch.setattr(manager, "_role_is_orchestrator", lambda *_: False)
    monkeypatch.setattr(manager, "assemble_prompt", lambda **_: ("prompt", ""))
    handoff = AsyncMock(return_value="prior dialog")
    monkeypatch.setattr(AgentSession, "_build_runtime_handoff", handoff)
    monkeypatch.setattr(AgentSession, "start", AsyncMock())
    session = await manager._load_from_db({
        "id": "worker", "name": "worker", "scope": str(tmp_path), "cwd": str(tmp_path),
        "model": "hub-gpt-6.2-sol", "backend_type": stored, "color": "#fff",
        "session_id": "previous-native-id", "context_pct": 30, "context_tokens": 500,
    })
    assert session.model == "hub-gpt-6.2-sol"
    assert session.backend_type == target
    if target != stored:
        assert not session.session_id
        assert session.runtime_handoff == "prior dialog"
        assert session.session_id_history[-1]["session_id"] == "previous-native-id"
        handoff.assert_awaited_once()
    else:
        assert session.session_id == "previous-native-id"
        handoff.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_relay_codex_model_retarget_keeps_hub_session_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    monkeypatch.setattr("app.session.save_session", lambda *_: None)
    session = AgentSession(id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
                           model="hub-gpt-6.2-sol", session_id="native-id")
    native = CodexBackend(session.model, session.cwd, resume_thread_id=session.session_id)
    session._backend = native
    monkeypatch.setattr(session, "_log", lambda *a, **k: None)
    result = await session._change_model_locked("hub-gpt-6.2-astra")
    assert result["ok"]
    assert session.model == "hub-gpt-6.2-astra"
    assert session.session_id == "native-id"
    assert native.model == "gpt-6.2-astra"


def test_analytics_provider_is_hub_even_for_native_runtime():
    import sqlite3
    from app.usage_analytics import _provider_case

    with sqlite3.connect(":memory:") as conn:
        result = conn.execute(
            f"SELECT {_provider_case('runtime', 'model')} FROM "
            "(SELECT 'codex' AS runtime, 'hub-gpt-6.2-sol' AS model)"
        ).fetchone()
    assert result == ("hub",)


@pytest.mark.asyncio
async def test_direct_pool_defaults_to_loopback_relay(monkeypatch):
    from app import hub_pool

    monkeypatch.delenv("MULTICODE_RELAY_BASE", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "grok")
    fetch = AsyncMock(return_value={"available": True})
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits_http", fetch)
    # conftest stubs the normal fetch; exercise the original via the saved callable.
    assert await _REAL_FETCH_RELAY_LIMITS() == {"available": True}
    fetch.assert_awaited_once_with("http://127.0.0.1:18180")
    assert hub_pool.provider_for_model("hub-grok-4.7") == "grok"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    assert hub_pool.provider_for_model("hub-grok-4.7") is None


def test_direct_worker_does_not_require_t3_configuration(monkeypatch):
    model = "hub-gpt-6.2-sol"
    monkeypatch.setattr(models, "is_provider_disabled", lambda *_: False)
    monkeypatch.setattr(models, "get_model_flags", lambda *_: {"agents": True, "dashboard": True})
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: "missing T3 configuration")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    with pytest.raises(ValueError, match="missing T3 configuration"):
        models.ensure_spawn_allowed(model)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    models.ensure_spawn_allowed(model)


@pytest.mark.asyncio
async def test_same_provider_local_relay_switch_requires_fresh_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    session = AgentSession(id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
                           model="hub-gpt-6.2-sol", session_id="native-id")
    switch = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(session, "_change_runtime_chat_locked", switch)
    assert (await session._change_model_locked("gpt-6.2-sol"))["ok"]
    switch.assert_awaited_once_with("gpt-6.2-sol", "hub-gpt-6.2-sol", "codex",
                                   clean_handoff=False)
