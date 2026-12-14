import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import hub_workspace, manager, workspace
from app.backend_antigravity import AntigravityBackend, relay_cli_environment
from app.backend_claude import ClaudeBackend
from app.backend_codex import CodexBackend
from app.backend_grok import GrokBackend
from app.pipeline import Worktree


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def relay_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "bin").mkdir()
    (tmp_path / "codex-home").mkdir()
    (tmp_path / "codex-home/config.toml").write_text(
        'model_provider = "relay"\n[model_providers.relay]\nbase_url = "http://127.0.0.1:18180/v1"\n'
    )
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "managed-codex")
    monkeypatch.setattr("app.backend_grok.GROK_HOME_DIR", tmp_path / "grok-local-home")
    monkeypatch.setattr("app.provider_safety.ensure_claude_bash_clean_script", lambda: "")
    secrets = {
        "INTERNAL_TOKEN": "test-mcp-auth-fixture",
        "TG_BRIDGE_TOKEN": "test-telegram-fixture",
        "WHATEVER_WE_NAME_IT": "test-unrelated-fixture",
        "ORCHESTRA_HUB_RELAY_TOKEN": "test-unscoped-relay-name",
        "ORCHESTRA_HUB_MCP_TOKEN": "test-unscoped-hub-token",
        "CLAUDE_CODE_OAUTH_TOKEN": "test-local-claude-oauth",
        "HTTPS_PROXY": "http://test-user:test-proxy-value@proxy.invalid:8080",
        "PYTHONPATH": str(tmp_path / "invalid-python-path"),
        "NODE_OPTIONS": "--invalid-node-option",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)

    mcp = tmp_path / "mock_mcp.py"
    mcp.write_text("import os\nassert os.environ['INTERNAL_TOKEN'] == 'test-mcp-auth-fixture'\n")
    monkeypatch.setattr(manager, "MCP_STDIO_CMD", [sys.executable, str(mcp)])
    monkeypatch.setattr(manager, "MCP_BASE_ENV", {"INTERNAL_TOKEN": secrets["INTERNAL_TOKEN"]})
    monkeypatch.setattr(manager, "get_role", lambda *a: None)
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    servers = manager._make_mcp_config(
        "worker", str(tmp_path), session_id="worker", pipeline="default",
        extra={"other": {"command": sys.executable}},
    )

    mcp_env = servers["orchestra"]["env"]
    assert mcp_env["ORCHESTRA_STUDIO_PATH_TOKENS"] == "studio-alpha"
    assert mcp_env["ORCHESTRA_HUB_PROJECTS_FILE"] == os.environ["ORCHESTRA_HUB_PROJECTS_FILE"]
    assert {"ORCHESTRA_HUB_RELAY_TOKEN", "ORCHESTRA_HUB_MCP_TOKEN"}.isdisjoint(mcp_env)

    # A fake provider checks its own env and the shell it launches. Claude also
    # boots the MCP process from the private config and answers SDK initialize.
    fake_cli = tmp_path / "bin/claude"
    fake_cli.write_text(f"#!{sys.executable}\n" + f"""
import json
import os
import subprocess
import sys

fixture_values = {set(secrets.values())!r}
assert fixture_values.isdisjoint(os.environ.values())
shell_env = subprocess.check_output(['/bin/sh', '-c', '/usr/bin/env'], text=True)
assert all(value not in shell_env for value in fixture_values)
if '-v' in sys.argv:
    with open('probe-ok', 'w') as stream:
        stream.write('ok')
    print('2.1.197')
if '--mcp-config' in sys.argv:
    config = sys.argv[sys.argv.index('--mcp-config') + 1]
    with open(config) as stream:
        mcp = json.load(stream)['mcpServers']['orchestra']
    subprocess.run([mcp['command'], *mcp['args']], env={{**os.environ, **mcp['env']}}, check=True)
    for line in sys.stdin:
        msg = json.loads(line)
        if msg['type'] == 'control_request':
            print(json.dumps({{'type': 'control_response', 'response': {{'subtype': 'success',
                'request_id': msg['request_id'], 'response': {{}}}}}}), flush=True)
""")
    fake_cli.chmod(0o700)
    return secrets, servers, fake_cli


@pytest.mark.asyncio
@pytest.mark.parametrize("is_orchestrator", [False, True])
async def test_claude_sdk_relay_launch_scope(tmp_path, relay_fixture, monkeypatch, is_orchestrator):
    _, servers, _ = relay_fixture
    monkeypatch.delenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", raising=False)
    # The worker launcher still executes, with cgroup controls isolated from the host.
    monkeypatch.delenv("ORCHESTRA_AGENT_CGROUP", raising=False)
    monkeypatch.delenv("ORCHESTRA_AGENT_CGROUP_REQUIRED", raising=False)
    backend = ClaudeBackend("hub-claude-sonnet-5-5", str(tmp_path), mcp_servers=servers,
                            is_orchestrator=is_orchestrator)
    monkeypatch.setattr("app.backend_claude._CLAUDE_STARTUP_TIMEOUT", 5)
    await backend.connect()
    config = backend._mcp_config_path
    try:
        assert config.stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "probe-ok").is_file()
        assert backend._client.options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "RELAY_MANAGED_DUMMY"
    finally:
        await backend.disconnect()
    assert not config.exists()


@pytest.mark.parametrize("provider", ["codex", "grok", "antigravity"])
def test_relay_cli_and_child_shell_receive_only_scoped_env(tmp_path, relay_fixture, provider):
    secrets, servers, fake_cli = relay_fixture
    if provider == "codex":
        backend = CodexBackend("hub-gpt-6.2-sol", str(tmp_path), mcp_env=secrets, mcp_servers=servers)
        env = backend._build_env()
        mcp = tomllib.loads((Path(env["CODEX_HOME"]) / "config.toml").read_text())["mcp_servers"]["orchestra"]
    else:
        if provider == "grok":
            backend = GrokBackend("hub-grok-4.7", str(tmp_path), mcp_env=secrets, mcp_servers=servers)
            env = backend._build_env()
            orchestra, other = backend._mcp_server_configs()
            assert other["env"] == []
        else:
            backend = AntigravityBackend(SimpleNamespace(
                model="hub-gemini-4-neon", cwd=str(tmp_path), system_prompt="",
                mcp_servers=servers, context_limit=1000000, resume_session_id="",
            ))
            env = relay_cli_environment(backend.home, backend._relay_spec)
            orchestra, _ = backend._acp_mcp_servers("test-session-binding")
        mcp = {**orchestra, "env": {entry["name"]: entry["value"] for entry in orchestra["env"]}}

    assert set(secrets.values()).isdisjoint(env.values())
    assert {"INTERNAL_TOKEN", "WHATEVER_WE_NAME_IT", "TG_BRIDGE_TOKEN"}.isdisjoint(env)
    assert "127.0.0.1" in env["NO_PROXY"].split(",")
    subprocess.run([str(fake_cli)], env=env, cwd=tmp_path, check=True, timeout=5)
    subprocess.run([mcp["command"], *mcp["args"]], env={**env, **mcp["env"]}, cwd=tmp_path, check=True, timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,direct,keeps_env", [
    ("hub-gpt-6.2-sol", "codex", False),
    ("hub-gpt-6.2-sol", "", False),
    ("gpt-6.2-sol", "codex", True),
])
async def test_manager_worktree_dotenv_policy(tmp_path, monkeypatch, model, direct, keeps_env):
    from app.db import init_db
    from app.session import AgentSession

    init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    monkeypatch.setenv("ORCHESTRA_HUB_LOCAL", "1")
    monkeypatch.setattr("app.models.is_provider_disabled", lambda *_: False)
    monkeypatch.setattr(AgentSession, "start", AsyncMock())
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "test")
    (repo / ".env").write_text("FIXTURE=local\n")
    (repo / "copy-alias").symlink_to(".env")
    cfg = Worktree(copies=[".env", "copy-alias"], symlinks=[{"source": ".env", "target": "link-alias"}])
    monkeypatch.setattr(manager, "get_worktree_config", lambda _: cfg)
    sessions = manager.SessionManager()
    session = await sessions.create_session(
        name="worker-test", model=model, scope=str(repo), cwd=str(repo), use_worktree=True, repo_path=str(repo),
    )
    tree = Path(session.worktree_path)
    assert all((tree / name).exists() == keeps_env for name in (".env", "copy-alias", "link-alias"))
    if not direct:
        assert hub_workspace.HubSsh.from_env().is_local
        plan = hub_workspace.plan_upload(repo, known=[])
        assert ".env" not in plan.manifest
        assert any(path == ".env" and "env file" in reason for path, reason in plan.skipped)


def test_hub_refuses_tracked_dotenv_before_checkout(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / ".env").write_text("FIXTURE=tracked\n")
    _git(repo, "add", ".env")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "test")
    with pytest.raises(ValueError, match="tracked .env"):
        workspace.create_worktree(str(repo), "relay-worker", include_dotenv=False)
    assert "relay-worker" not in _git(repo, "worktree", "list").stdout
