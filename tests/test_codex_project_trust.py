"""Offline startup and isolation contracts for Codex project trust."""

import asyncio
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import backend_codex, provider_safety
from app.runtime_registry import BackendBuildContext, build_backend


MODEL = "gpt-6.3-astra"
FOREIGN_CONFIG = '''\
[projects."/example/foreign.project"]
trust_level = "trusted"
[mcp_servers.foreign]
command = "foreign-command"
'''


@pytest.fixture
def base_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    base = home / "codex"
    base.mkdir()
    (base / "config.toml").write_text(FOREIGN_CONFIG, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(base))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", raising=False)
    return base


def _startup_projects(cmd):
    assert tuple(cmd[-2:]) == ("app-server", "--stdio")
    indexes = [index for index, arg in enumerate(cmd) if arg.startswith("projects")]
    (index,) = indexes
    assert cmd[index - 1] == "-c"
    assert cmd[index].startswith("projects={")
    return tomllib.loads(cmd[index])["projects"]


def _trusted(*paths):
    return {str(path): {"trust_level": "trusted"} for path in paths}


def _servers(session_id, value):
    return {"orchestra": {
        "command": "mock-mcp",
        "enabled_tools": [],
        "env": {"ORCHESTRA_SESSION_ID": session_id, "INTERNAL_TOKEN": value},
    }}


def test_default_startup_trust_with_no_mcp(tmp_path, base_home):
    cwd = tmp_path / "project"
    cwd.mkdir()
    backend = backend_codex.CodexBackend(MODEL, str(cwd))

    assert _startup_projects(backend._codex_command()) == _trusted(cwd)
    assert backend._build_env()["CODEX_HOME"] == str(base_home)
    assert (base_home / "config.toml").read_text(encoding="utf-8") == FOREIGN_CONFIG


@pytest.mark.parametrize("same_project", [False, True], ids=["worktree", "deduplicated"])
def test_factory_uses_canonical_project_scope_and_cwd(tmp_path, base_home, same_project):
    project = tmp_path / 'project.with [brackets], = "quotes" # 日本語 🗂'
    worktree = project if same_project else tmp_path / 'worktree.with \\ backslash\tand café'
    worktree.mkdir()
    project.mkdir(exist_ok=True)
    project_link = tmp_path / "project-link"
    project_link.symlink_to(project, target_is_directory=True)
    worktree_link = tmp_path / "worktree-link"
    worktree_link.symlink_to(worktree, target_is_directory=True)
    servers = _servers("test-managed", "synthetic-mcp-value")
    servers["orchestra"]["env"]["ORCHESTRA_SCOPE"] = str(base_home)
    backend = build_backend("codex", BackendBuildContext(
        model=MODEL, provider="codex", cwd=str(worktree_link), scope=f"{project_link}/",
        system_prompt="", resume_session_id=None, mcp_servers=servers,
        is_orchestrator=False, pipeline="default", role="worker", profile="", effort=None,
        context_limit=272000,
    ))

    cmd = backend._codex_command()
    config = tomllib.loads((backend._prepare_codex_home() / "config.toml").read_text(encoding="utf-8"))
    assert _startup_projects(cmd) == config["projects"] == _trusted(worktree, project)
    assert "synthetic-mcp-value" not in repr(cmd)
    assert set(config["mcp_servers"]) == {"orchestra"}
    assert (base_home / "config.toml").read_text(encoding="utf-8") == FOREIGN_CONFIG


@pytest.mark.parametrize("scope", ["", ".", "global", "~/project", "https://example.invalid/repo", "/"])
def test_legacy_scope_labels_do_not_become_paths(tmp_path, monkeypatch, base_home, scope):
    (tmp_path / "global").mkdir()
    (base_home.parent / "project").mkdir()
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    monkeypatch.chdir(tmp_path)
    backend = backend_codex.CodexBackend(MODEL, str(cwd), scope=scope)

    assert _startup_projects(backend._codex_command()) == _trusted(cwd)


def test_scope_must_resolve_to_an_existing_directory(tmp_path, base_home):
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    file = tmp_path / "file"
    file.touch()
    loop = tmp_path / "loop"
    loop.symlink_to(loop)

    for candidate in (file, loop, tmp_path / "missing"):
        backend = backend_codex.CodexBackend(MODEL, str(cwd), scope=str(candidate))
        assert _startup_projects(backend._codex_command()) == _trusted(cwd)


def test_direct_relay_startup_keeps_only_session_projects(tmp_path, monkeypatch, base_home):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    relay_root = tmp_path / "relay"
    relay_home = relay_root / "codex-home"
    relay_home.mkdir(parents=True)
    relay_config = relay_home / "config.toml"
    routing = 'model_provider = "relay"\n[model_providers.relay]\nbase_url = "http://127.0.0.1:18180/v1"\n'
    relay_config.write_text(routing + FOREIGN_CONFIG, encoding="utf-8")
    cwd = tmp_path / "project"
    cwd.mkdir()
    backend = backend_codex.CodexBackend(f"hub-{MODEL}", str(cwd), mcp_servers=_servers("test-relay", "mcp-value"))

    cmd = backend._codex_command()
    config_path = Path(backend._build_env()["CODEX_HOME"]) / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert cmd[0] == str(relay_root / "bin" / "codex")
    assert _startup_projects(cmd) == config["projects"] == _trusted(cwd)
    assert config["model_providers"] == {"relay": {"base_url": "http://127.0.0.1:18180/v1"}}
    assert set(config["mcp_servers"]) == {"orchestra"}
    assert relay_config.read_text(encoding="utf-8") == routing + FOREIGN_CONFIG


@pytest.mark.asyncio
async def test_concurrent_isolated_sessions_share_home_and_keep_trust_per_process(tmp_path, monkeypatch, base_home):
    account_home = tmp_path / "account"
    account_home.mkdir(mode=0o700)
    auth_file = account_home / "auth.json"
    auth_file.write_text('{"tokens":{"account_id":"synthetic-workspace"}}', encoding="utf-8")
    auth_file.chmod(0o600)
    config = account_home / "config.toml"
    config.write_text(FOREIGN_CONFIG, encoding="utf-8")
    before = config.stat()
    profiles = tmp_path / "accounts.json"
    account = {
        "provider": "codex",
        "display_name": "Test Codex",
        "auth_home": str(account_home),
        "proxy_url": "http://127.0.0.1:18881",
        "expected_country": "DE",
        "models": [{"underlying": MODEL}],
    }
    profiles.write_text(json.dumps({"accounts": {"test-codex": account}}), encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(profiles))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(backend_codex.RuntimeProcessGroup, "create", lambda **kw: (None, "offline"))
    started = {}
    both_started = asyncio.Event()

    async def spawn(*cmd, cwd, env, **kwargs):
        assert env["CODEX_HOME"] == str(account_home)
        started[cwd] = cmd
        if len(started) == 2:
            both_started.set()
        await both_started.wait()
        return SimpleNamespace(pid=123, returncode=0, stderr=None, wait=AsyncMock(return_value=0))

    monkeypatch.setattr(backend_codex.asyncio, "create_subprocess_exec", spawn)
    launches = []
    for suffix in ("a", "b"):
        project = tmp_path / f"project-{suffix}"
        worktree = tmp_path / f"worktree-{suffix}"
        project.mkdir()
        worktree.mkdir()
        mock_value = f"synthetic-private-value-{suffix}"
        backend = backend_codex.CodexBackend(
            MODEL, str(worktree), scope=str(project), account_id="test-codex",
            mcp_servers=_servers(f"test-{suffix}", mock_value),
        )
        backend._notify = AsyncMock()
        backend._request = AsyncMock(side_effect=[{}, {"thread": {"id": f"thread-{suffix}"}}])
        launches.append((backend, _trusted(worktree, project), mock_value))

    try:
        async with asyncio.timeout(5):
            async with asyncio.TaskGroup() as group:
                for backend, _, _ in launches:
                    group.create_task(backend.connect())
        for backend, projects, mock_value in launches:
            cmd = started[backend.cwd]
            assert _startup_projects(cmd) == projects
            assert not any("synthetic-private-value" in arg or "mcp_servers" in arg for arg in cmd)
            method, params = backend._request.await_args.args
            assert method == "thread/start"
            assert params["config"]["projects"] == projects
            assert set(params["config"]["mcp_servers"]) == {"orchestra"}
            assert params["config"]["mcp_servers"]["orchestra"]["env"]["INTERNAL_TOKEN"] == mock_value
        assert config.read_text(encoding="utf-8") == FOREIGN_CONFIG
        after = config.stat()
        assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (
            before.st_ino, before.st_mtime_ns, before.st_ctime_ns,
        )
        assert (base_home / "config.toml").read_text(encoding="utf-8") == FOREIGN_CONFIG
        assert not backend_codex._CODEX_HOME_ROOT.exists()
    finally:
        await asyncio.gather(*(backend.disconnect() for backend, _, _ in launches))
