"""Offline coverage of relay routing and its separation from local provider state."""
from pathlib import Path
from unittest.mock import AsyncMock
import tomllib

import pytest

from app import hub_relay, hub_pool, models, quota_gate
from app.backend_antigravity import AntigravityBackend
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
    ("hub-gpt-6.3-astra", "codex", "gpt-6.3-astra", CodexBackend),
    ("hub-claude-opus-5-5", "claude", "claude-opus-5-5", ClaudeBackend),
    ("hub-claude-sonnet-5-5", "claude", "claude-sonnet-5-5", ClaudeBackend),
    ("hub-grok-4.7", "grok", "grok-4.7", GrokBackend),
    ("hub-gemini-4-neon", "antigravity", "gemini-4-neon-high", AntigravityBackend),
    ("hub-gemini-4-hydrogen", "antigravity", "gemini-4-hydrogen-high", AntigravityBackend),
])
def test_native_backend_opt_in_preserves_hub_identity(tmp_path, monkeypatch, model, provider, underlying, backend):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr("app.prompting.skillcache_hints", lambda *a: "")
    monkeypatch.setattr("app.pipeline.provider_prompt_overlay", lambda *a: "")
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
        assert native._effort == "high"
    elif provider == "antigravity":
        assert native.effort == "high"
        assert native.app_session_id == "worker"
    else:
        assert native.reasoning_effort == "high"


def test_all_enables_antigravity_direct_relay(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    for model in ("hub-gemini-4-neon", "hub-gemini-4-hydrogen"):
        assert models.execution_backend_for_model(model) == "hub"
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    for model in ("hub-gemini-4-neon", "hub-gemini-4-hydrogen"):
        assert hub_relay.direct_backend_type(model) == "antigravity"
        assert hub_relay.relay_underlying_model(model) == model.removeprefix("hub-") + "-high"
        assert models.execution_backend_for_model(model) == "antigravity"
        assert models.backend_for_model(model) == "hub"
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


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5-6"])
def test_claude_relay_opts_use_isolated_home(tmp_path, monkeypatch, model):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180/")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "local"))
    backend = ClaudeBackend(f"hub-{model}", str(tmp_path), is_orchestrator=True)
    opts = backend._make_client().options
    assert opts.cli_path == str(tmp_path / "bin/claude")
    assert opts.model == model
    assert opts.effort == "high"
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
    monkeypatch.setenv("ORCHESTRA_HUB_LOCAL", "1")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    mock = AsyncMock(side_effect=AssertionError("local trace scrub must not run a shell"))
    monkeypatch.setattr(HubSsh, "run", mock)
    await HubSsh.from_env().scrub_traces("hub-0123456789abcdef", "mcp:abc")
    mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model,enabled,stored,target", [
    ("hub-gpt-6.2-sol", "codex", "hub", "codex"),
    ("hub-gpt-6.2-sol", "", "codex", "hub"),
    ("hub-gpt-6.2-sol", "codex", "codex", "codex"),
    ("hub-gemini-4-neon", "antigravity", "hub", "antigravity"),
    ("hub-gemini-4-neon", "", "antigravity", "hub"),
    ("hub-gemini-4-neon", "antigravity", "antigravity", "antigravity"),
])
async def test_reload_preserves_history_but_not_incompatible_native_id(
    tmp_path, monkeypatch, model, enabled, stored, target,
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
        "model": model, "backend_type": stored, "color": "#fff",
        "session_id": "previous-native-id", "context_pct": 30, "context_tokens": 500,
    })
    assert session.model == model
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

    monkeypatch.delenv("ORCHESTRA_HUB_RELAY_BASE", raising=False)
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


# ── Phase 2: Antigravity direct relay, orchestrator admission, hub_image P1 fix ──


class _FakeAcpProcess:
    """Minimal in-memory ACP stdio responder for offline AcpProfile.start() checks."""

    def __init__(self, auth_method: str):
        import asyncio
        import json

        self.pid = 999999
        self.returncode = None
        self.requests: list[dict] = []
        self._stdout = asyncio.StreamReader()
        self._stderr = asyncio.StreamReader()
        self._stderr.feed_eof()
        self._auth_method = auth_method
        self._json = json
        self.stdout = self._stdout
        self.stderr = self._stderr
        self.stdin = self

    def write(self, data: bytes) -> None:
        msg = self._json.loads(data.decode())
        self.requests.append(msg)
        method = msg.get("method")
        rpc_id = msg.get("id")
        if method == "initialize":
            reply = {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": 1,
                    "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                    "authMethods": [{"id": self._auth_method}],
                },
            }
            self._stdout.feed_data((self._json.dumps(reply) + "\n").encode())
        elif method == "authenticate":
            reply = {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
            self._stdout.feed_data((self._json.dumps(reply) + "\n").encode())

    async def drain(self) -> None:
        return None

    async def wait(self) -> int:
        self.returncode = 0
        self._stdout.feed_eof()
        return 0


@pytest.mark.asyncio
async def test_antigravity_relay_isolated_from_personal_auth_and_external_mux(tmp_path, monkeypatch):
    import json
    from app import antigravity_acp, backend_antigravity
    from app.runtime_registry import BackendBuildContext

    root = tmp_path / "t3-vps"
    (root / "bin").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    wrapper = root / "bin" / "agy-wrapper"
    wrapper.write_text("#!/bin/sh\n")
    personal_home = tmp_path / "personal-antigravity-auth-home"
    personal_home.mkdir()
    sentinel = personal_home / "personal-sentinel.txt"
    sentinel.write_text("do-not-touch")

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180")
    monkeypatch.setenv("T3_VPS_AGY_PROXY_PORT", "18186")
    monkeypatch.setenv("HTTPS_PROXY", "http://198.51.100.10:9999")
    monkeypatch.setenv("GOOGLE_API_KEY", "should-be-stripped")
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", personal_home)
    monkeypatch.setattr(antigravity_acp, "_owners", {})
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda **_: {
        "active": True, "until": 9999999999.0, "message": "local personal cooldown",
    })
    monkeypatch.setattr("app.antigravity_acp.os.killpg", lambda *_: None)

    ctx = BackendBuildContext(
        model="hub-gemini-4-neon", provider="hub", cwd=str(tmp_path),
        system_prompt="prompt", resume_session_id=None,
        mcp_servers={"orchestra": {"command": "mock-mcp", "args": [], "env": {"ORCHESTRA_SESSION_ID": "s1"}}},
        is_orchestrator=True, scope=str(tmp_path), pipeline="default", role="orchestrator",
        profile="", effort=None, context_limit=0,
    )
    backend = AntigravityBackend(ctx)
    assert backend.model == "gemini-4-neon-high"
    assert backend.effort == "high"
    assert backend.home == (root / "antigravity-home").resolve()
    assert backend.home != personal_home.resolve()

    await backend.connect()
    assert backend._mux is None  # Must NEVER attach to agy-acp-mux.service
    assert backend._owner is not None
    assert backend._owner.home == backend.home
    assert backend._owner.relay_spec is not None

    spawned: dict = {}
    fake_proc = _FakeAcpProcess("oauth-personal")

    async def fake_exec(*cmd, **kwargs):
        spawned["cmd"] = list(cmd)
        spawned["env"] = dict(kwargs["env"])
        spawned["cwd"] = kwargs["cwd"]
        return fake_proc

    monkeypatch.setattr("app.antigravity_acp.asyncio.create_subprocess_exec", fake_exec)
    await backend._owner.start()
    try:
        assert spawned["cmd"][0] == str(wrapper)
        assert "acp" in spawned["cmd"]
        assert "--cloud_code_endpoint=http://127.0.0.1:18180/p/antigravity" in spawned["cmd"]
        assert spawned["env"]["HTTPS_PROXY"] == "http://127.0.0.1:18186"
        assert spawned["env"]["SSL_CERT_FILE"] == str(root / "config" / "ca-bundle.pem")
        assert spawned["env"]["NODE_EXTRA_CA_CERTS"] == str(root / "config" / "antigravity-ca.pem")
        assert "127.0.0.1" in spawned["env"]["NO_PROXY"].split(",")
        assert "GOOGLE_API_KEY" not in spawned["env"]
        assert "AGY_LLM_GATEWAY_URL" not in spawned["env"]
        assert "AGY_ACP_ENABLE_GATEWAY_AUTH" not in spawned["env"]
        assert spawned["env"]["HOME"] == str(backend.home)
        assert [r["method"] for r in fake_proc.requests] == ["initialize", "authenticate"]
        assert fake_proc.requests[1]["params"] == {"methodId": "oauth-personal"}

        settings = json.loads((backend.home / ".gemini/antigravity-acp/settings.json").read_text())
        config = json.loads((backend.home / ".gemini/config/config.json").read_text())
        assert settings["useG1Credits"] is False
        assert config["userSettings"]["useAiCredits"] is False
        assert (backend.home / ".gemini/antigravity-acp/antigravity-oauth-token").is_file()
        assert sentinel.read_text() == "do-not-touch"
        assert list(personal_home.iterdir()) == [sentinel]

        await backend.retarget_model("hub-gemini-4-hydrogen")
        assert backend.model == "gemini-4-hydrogen-high"
        assert backend._catalog_model == "hub-gemini-4-hydrogen"
    finally:
        await backend._owner.close("test cleanup")


@pytest.mark.asyncio
async def test_antigravity_relay_par_server_fallback_uses_gateway_auth(tmp_path, monkeypatch):
    from app import antigravity_acp, backend_antigravity

    root = tmp_path / "t3-vps"
    (root / "bin").mkdir(parents=True)
    par = root / "bin" / "agy_acp_server.par"
    par.write_text("#!/bin/sh\n")

    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://127.0.0.1:18180")
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", tmp_path / "personal-auth")
    monkeypatch.setattr(antigravity_acp, "_owners", {})
    monkeypatch.setattr("app.antigravity_acp.os.killpg", lambda *_: None)

    spec = hub_relay.relay_cli_spec("antigravity")
    assert spec["binary_path"] == str(par)
    owner = antigravity_acp.get_profile(Path(spec["relay_home"]), relay_spec=spec)

    spawned: dict = {}
    fake_proc = _FakeAcpProcess("gateway")

    async def fake_exec(*cmd, **kwargs):
        spawned["cmd"] = list(cmd)
        spawned["env"] = dict(kwargs["env"])
        return fake_proc

    monkeypatch.setattr("app.antigravity_acp.asyncio.create_subprocess_exec", fake_exec)
    await owner.start()
    try:
        assert spawned["cmd"][0] == str(par)
        assert spawned["env"]["AGY_ACP_ENABLE_GATEWAY_AUTH"] == "1"
        assert spawned["env"]["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:18180/p/antigravity"
        assert spawned["env"]["ANTIGRAVITY_HARNESS_PATH"] == str(root / "bin" / "localharness_external")
        assert spawned["env"]["HTTPS_PROXY"] == "http://127.0.0.1:18186"
        assert fake_proc.requests[0]["params"]["clientInfo"]["name"] == "zed"
        assert fake_proc.requests[1]["params"] == {"methodId": "gateway"}
    finally:
        await owner.close("test cleanup")


@pytest.mark.asyncio
async def test_antigravity_direct_pool_and_spawn_do_not_require_t3(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_HUB_RELAY_BASE", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    fetch = AsyncMock(return_value={"available": True})
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits_http", fetch)
    assert await _REAL_FETCH_RELAY_LIMITS() == {"available": True}
    fetch.assert_awaited_once_with("http://127.0.0.1:18180")
    assert hub_pool.provider_for_model("hub-gemini-4-neon") == "antigravity"

    monkeypatch.setattr(models, "is_provider_disabled", lambda *_: False)
    monkeypatch.setattr(models, "get_model_flags", lambda *_: {"agents": True, "dashboard": True})
    monkeypatch.setattr("app.backend_hub.hub_configured", lambda: "missing T3 configuration")
    models.ensure_spawn_allowed("hub-gemini-4-neon")
    models.ensure_spawn_allowed("hub-gemini-4-hydrogen")


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,model_id,provider", [
    ("hubneon", "hub-gemini-4-neon", "antigravity"),
    ("hubopus", "hub-claude-opus-5-6", "claude"),
    ("hubsonnet", "hub-claude-sonnet-5-6", "claude"),
    ("hubsol", "hub-gpt-6.2-sol", "codex"),
])
async def test_orchestrator_hub_model_requires_direct_relay_enabled(
    tmp_path, monkeypatch, alias, model_id, provider,
):
    from app import db, manager as mm

    db.init_db()
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "t3-vps"))
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setattr(AgentSession, "start", AsyncMock())
    monkeypatch.setattr(mm, "get_active_pipeline", lambda *a, **k: "default")
    monkeypatch.setattr(mm.SessionManager, "_role_is_orchestrator", lambda *a, **k: True)
    monkeypatch.setattr(mm, "validate_spawn", lambda *a, **k: None)
    monkeypatch.setattr(mm, "get_role", lambda *a, **k: None)
    monkeypatch.setattr(mm, "_scaffold_role_docs", lambda *a, **k: None)
    monkeypatch.setattr(mm.SessionManager, "assemble_prompt", lambda self, **k: ("prompt", ""))
    monkeypatch.setattr(mm, "prompt_template_hash", lambda *a, **k: "h")
    mgr = mm.SessionManager()

    # Flag disabled -> orchestrator assignment is refused (both create_session and change_model).
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    direct_rule = ("requires direct Claude relay" if model_id in models.HUB_CLAUDE56_MODELS
                   else models.HUB_ORCHESTRATOR_DIRECT_REQUIRED_RULE)
    with pytest.raises(ValueError, match=direct_rule):
        await mgr.create_session(
            name="studio-alpha-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
            model=alias, is_orchestrator=True, role="orchestrator",
        )
    orch = AgentSession(
        id="orch-1", name="studio-alpha-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
        model="claude-sonnet-5-5[1m]", role="orchestrator", is_orchestrator=True,
        backend_type="claude",
    )
    refused = await orch.change_model(model_id)
    assert refused["ok"] is False
    assert direct_rule in refused["error"]
    assert refused["error_code"] == (
        models.HUB_SOL_ONLY_RULE if model_id in models.HUB_CLAUDE56_MODELS
        else models.HUB_ORCHESTRATOR_DIRECT_REQUIRED_RULE
    )
    assert orch.model == "claude-sonnet-5-5[1m]"

    # Flag enabled for this provider -> orchestrator assignment succeeds with native backend & MCP.
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", provider)
    created = await mgr.create_session(
        name="studio-alpha-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
        model=alias, is_orchestrator=True, role="orchestrator",
    )
    assert created.model == model_id
    assert created.backend_type == provider
    assert created.is_orchestrator is True
    assert "orchestra" in created.mcp_servers

    monkeypatch.setattr(orch, "_change_model_locked", AsyncMock(return_value={"ok": True, "changed": True}))
    monkeypatch.setattr(orch, "_persist", lambda: None)
    allowed = await orch.change_model(model_id)
    assert allowed["ok"] is True

    if model_id in models.HUB_CLAUDE56_MODELS:
        monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS")
        with pytest.raises(ValueError, match="designated studio project"):
            await mgr.create_session(
                name="ordinary-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
                model=alias, is_orchestrator=True, role="orchestrator",
                model_policy_override_reason="Owner approved specialist review",
            )
        orch._change_model_locked.reset_mock()
        refused = await orch.change_model(model_id, model_reason="Council specialist review")
        assert refused["ok"] is False
        assert "designated studio project" in refused["error"]
        orch._change_model_locked.assert_not_awaited()

    # Forbidden hub models remain refused for orchestrators even when all direct providers are enabled.
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    with pytest.raises(ValueError, match=models.HUB_SOL_ONLY_RULE):
        await mgr.create_session(
            name="other-orchestrator", scope=str(tmp_path), cwd=str(tmp_path),
            model="hub-gpt-6-luna", is_orchestrator=True, role="orchestrator",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local", "direct_codex"])
async def test_hub_image_uses_relay_codex_home_instead_of_foreign_codex_home(tmp_path, monkeypatch, mode):
    import json
    from app import hub_image as hi, hub_workspace as hw

    relay_root = tmp_path / "t3-vps"
    foreign_codex = tmp_path / "foreign-codex"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    session_uuid = "12345678-1234-1234-1234-123456789abc"
    expected_root = str((relay_root / "codex-home" / "generated_images").resolve())
    (ws_dir / hi.SESSION_FILE).write_text(json.dumps({
        "codex_thread_id": session_uuid,
        "generated_root": expected_root,
    }))

    monkeypatch.setenv("T3_VPS_ROOT", str(relay_root))
    monkeypatch.setenv("CODEX_HOME", str(foreign_codex))
    monkeypatch.setattr(hi, "RECOVERY_DIR", tmp_path / "recovery")
    if mode == "local":
        monkeypatch.setenv("ORCHESTRA_HUB_LOCAL", "1")
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
        ssh = hw.HubSsh("local", "", str(tmp_path))
    else:
        monkeypatch.delenv("ORCHESTRA_HUB_LOCAL", raising=False)
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")

        class _RecordingSsh:
            is_local = False

            def __init__(self):
                self.commands: list[str] = []

            async def run(self, command, **kwargs):
                self.commands.append(command)
                if command.startswith("if test -f"):
                    return (ws_dir / hi.SESSION_FILE).read_bytes()
                if command.startswith("readlink -m -- "):
                    assert str(relay_root / "codex-home" / "generated_images") in command
                    assert "${CODEX_HOME" not in command
                    return (expected_root + "\n").encode()
                return b""

        ssh = _RecordingSsh()

    state = hw.WorkspaceState("hub-0123456789abcdef", "", str(ws_dir))
    directory = await hi._session_directory(ssh, state)
    assert directory == f"{expected_root}/{session_uuid}"

    # Foreign CODEX_HOME record must be rejected when local/direct relay mode is active.
    (ws_dir / hi.SESSION_FILE).write_text(json.dumps({
        "codex_thread_id": session_uuid,
        "generated_root": str((foreign_codex / "generated_images").resolve()),
    }))
    hi._recovery_path(state).unlink(missing_ok=True)
    with pytest.raises(hi.ImageError, match="outside the configured Codex home"):
        await hi._session_directory(ssh, state)


@pytest.mark.asyncio
async def test_antigravity_relay_release_targets_relay_profile_not_personal_home(tmp_path, monkeypatch):
    from app import antigravity_acp, backend_antigravity, db
    from app.manager import SessionManager

    db.init_db()
    root = tmp_path / "t3-vps"
    personal_home = tmp_path / "personal-auth"
    personal_home.mkdir()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("T3_VPS_ROOT", str(root))
    monkeypatch.setattr(backend_antigravity, "ANTIGRAVITY_AUTH_HOME", personal_home)
    monkeypatch.setattr(antigravity_acp, "_owners", {})

    spec = hub_relay.relay_cli_spec("antigravity")
    relay_owner = antigravity_acp.get_profile(Path(spec["relay_home"]), relay_spec=spec)
    personal_owner = antigravity_acp.get_profile(personal_home)
    relay_release = AsyncMock()
    personal_release = AsyncMock()
    monkeypatch.setattr(relay_owner, "release_session", relay_release)
    monkeypatch.setattr(personal_owner, "release_session", personal_release)

    mgr = SessionManager()
    session = AgentSession(
        id="relay-agy-1", name="relay-agy", scope=str(tmp_path), cwd=str(tmp_path),
        model="hub-gemini-4-neon", backend_type="antigravity", session_id="acp-sid-1",
    )
    mgr.sessions[session.id] = session
    monkeypatch.setattr("app.manager.archive_session", lambda *_: None)
    monkeypatch.setattr(mgr, "_cleanup_cli_home", lambda *_: None)

    await mgr.remove(session.id)
    relay_release.assert_awaited_once_with("acp-sid-1")
    personal_release.assert_not_awaited()
