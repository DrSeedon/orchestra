"""Synthetic regression coverage for Claude profile preflight and ban handling."""

import configparser
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import claude_profile_login


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "sample-profile"
OTHER = "sample-other"
TOKEN = "synthetic-usage-value"


def _profile(root, profile_id):
    return {
        "display_name": profile_id,
        "config_dir": str(root / profile_id),
        "proxy_url": "http://127.0.0.1:18080",
    }


@pytest.mark.parametrize("explicit", [False, True])
def test_env_file_loads_registry_and_both_latch_stores_before_preflight(tmp_path, explicit):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    script = repo / "scripts" / "claude_profile_login.py"
    script.parent.mkdir(parents=True)
    script.write_bytes((ROOT / "scripts" / script.name).read_bytes())
    registry = tmp_path / "profiles.json"
    registry.write_text(json.dumps({"profiles": {
        key: _profile(tmp_path, key) for key in ("sample-file", "sample-db", "sample-env", "sample-inherited")
    }}), encoding="utf-8")
    accounts = tmp_path / "accounts.json"
    accounts.write_text(json.dumps({"accounts": {PROFILE: {
        "provider": "claude",
        "display_name": PROFILE,
        "auth_home": str(tmp_path / PROFILE),
        "allow_dashboard": False,
        "allow_agents": False,
        "proxy_url": "http://127.0.0.1:18080",
    }}}), encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    database = tmp_path / "operator.db"
    client_env = {
        "HOME": str(home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
        "ORCHESTRA_DISABLED_CLAUDE_PROFILES": "sample-inherited",
    }
    service_env = tmp_path / "operator.env" if explicit else repo / ".env"
    service_env.write_text(
        f"ORCHESTRA_DB_PATH={database}\n"
        f"ORCHESTRA_DISABLED_PROVIDERS_FILE={state / 'disabled_providers.json'}\n"
        f"ORCHESTRA_PROVIDER_ACCOUNTS_FILE={accounts}\n"
        f"ORCHESTRA_CLAUDE_PROFILES_FILE={registry}\n"
        "ORCHESTRA_DISABLED_CLAUDE_PROFILES=sample-env\n",
        encoding="utf-8",
    )
    latch_file = state / "disabled_claude_profiles.json"
    latch_file.write_text(json.dumps({
        "disabled_claude_profiles": ["claude-profile:sample-file"],
    }), encoding="utf-8")
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO kv VALUES (?, ?)",
            ("disabled_claude_profiles", '["claude-profile:sample-db"]'),
        )

    def run(*args):
        # A fresh interpreter exercises import-time DB path selection. Block socket
        # connects even if preflight unexpectedly advances past the latch.
        bootstrap = (
            "import runpy, sys\n"
            "def audit(event, args):\n"
            "    if event in ('socket.connect', 'socket.getaddrinfo'):\n"
            "        raise AssertionError('network disabled for synthetic test')\n"
            "sys.addaudithook(audit)\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.argv = sys.argv[2:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        env_args = ["--env-file", str(service_env)] if explicit else []
        return subprocess.run(
            [sys.executable, "-c", bootstrap, str(ROOT), str(script), *args, *env_args],
            cwd=tmp_path, env=client_env, capture_output=True, text=True, timeout=30, check=False,
        )

    listed = run("list")
    assert listed.returncode == 0, listed.stderr
    profiles = {item["profile"]: item for item in json.loads(listed.stdout)["profiles"]}
    assert set(profiles) == {PROFILE, "sample-file", "sample-db", "sample-env", "sample-inherited"}
    assert not profiles[PROFILE]["allow_dashboard"]
    assert not profiles[PROFILE]["allow_agents"]
    assert profiles["sample-file"]["disabled"]
    assert profiles["sample-env"]["disabled"]
    assert profiles["sample-inherited"]["disabled"]

    refused = run("login", "--profile", "sample-file")
    assert refused.returncode == claude_profile_login.EXIT_DISABLED, refused.stderr
    assert json.loads(refused.stdout)["stage"] == "latch"
    assert not (tmp_path / "sample-file").exists()

    # A missing file uses the SQLite latch mirror at the bootstrap DB path.
    latch_file.unlink()
    refused = run("preflight", "--profile", "sample-db")
    assert refused.returncode == claude_profile_login.EXIT_DISABLED, refused.stderr
    assert json.loads(refused.stdout)["stage"] == "latch"


@pytest.mark.parametrize("skip", [False, True])
def test_implicit_env_file_absent_or_explicitly_skipped(tmp_path, monkeypatch, capsys, skip):
    monkeypatch.setattr(claude_profile_login, "REPO_ROOT", tmp_path)
    monkeypatch.delenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", raising=False)
    args = ["preflight", "--profile", PROFILE]
    if skip:
        (tmp_path / ".env").write_text("ORCHESTRA_DISABLED_CLAUDE_PROFILES=sample-profile\n", encoding="utf-8")
        args += ["--env-file", ""]

    def load(profile_id):
        assert profile_id == PROFILE
        assert "ORCHESTRA_DISABLED_CLAUDE_PROFILES" not in os.environ
        return SimpleNamespace(proxy_env="SAMPLE_PROXY_URL")

    def preflight(_profile, env):
        assert "ORCHESTRA_DISABLED_CLAUDE_PROFILES" not in env
        return {"ok": True}

    monkeypatch.setattr(claude_profile_login, "_load_profile", load)
    monkeypatch.setattr(claude_profile_login, "run_preflight", preflight)
    assert claude_profile_login.main(args) == 0
    assert json.loads(capsys.readouterr().out)["ok"]


def test_env_file_values_are_scoped_and_filtered(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / "operator.env"
    env_file.write_text(
        "ORCHESTRA_DB_PATH=/synthetic/other.db\n"
        "ORCHESTRA_DISABLED_CLAUDE_PROFILES=sample-env\n"
        f"ANTHROPIC_API_KEY={TOKEN}\n"
        "ALLOW_DATACENTER_OAUTH_EGRESS=1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCHESTRA_DB_PATH", "/synthetic/inherited.db")
    monkeypatch.delenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ALLOW_DATACENTER_OAUTH_EGRESS", raising=False)

    def refuse(profile_id):
        assert os.environ["ORCHESTRA_DB_PATH"] == "/synthetic/inherited.db"
        assert os.environ["ORCHESTRA_DISABLED_CLAUDE_PROFILES"] == "sample-env"
        assert "ANTHROPIC_API_KEY" not in os.environ
        assert "ALLOW_DATACENTER_OAUTH_EGRESS" not in os.environ
        raise claude_profile_login.CliFailure(2, "config", "synthetic refusal")

    monkeypatch.setattr(claude_profile_login, "_load_profile", refuse)
    args = ["preflight", "--profile", PROFILE, "--env-file", str(env_file)]
    assert claude_profile_login.main(args) == 2
    assert "ORCHESTRA_DISABLED_CLAUDE_PROFILES" not in os.environ
    assert TOKEN not in capsys.readouterr().out

    env_file.write_text("ORCHESTRA_DB_PATH=${ANTHROPIC_API_KEY}\n", encoding="utf-8")
    assert claude_profile_login.main(args) == 2
    assert json.loads(capsys.readouterr().out)["stage"] == "env_file"

    env_file.unlink()
    assert claude_profile_login.main(args) == 2
    assert json.loads(capsys.readouterr().out)["stage"] == "env_file"


@pytest.fixture
def isolated_profiles(tmp_path, monkeypatch):
    from app import claude_profiles, db, models, provider_safety

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "orchestra.db")
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    registry = tmp_path / "profiles.json"
    registry.write_text(json.dumps({"profiles": {
        PROFILE: _profile(tmp_path, PROFILE), OTHER: _profile(tmp_path, OTHER),
    }}), encoding="utf-8")
    disabled_providers = tmp_path / "disabled_providers.json"
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(registry))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(disabled_providers))
    monkeypatch.setattr(provider_safety, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "clean-env.sh")
    for key in (
        "ORCHESTRA_DISABLED_CLAUDE_PROFILES", "ORCHESTRA_DISABLED_PROVIDERS", "CLAUDE_CONFIG_DIR",
        "CLAUDE_ENV_FILE", "SAMPLE_PROXY_URL", "ORCHESTRA_UPSTREAM_PROXY_PORT", "ALLOW_DATACENTER_OAUTH_EGRESS",
    ):
        monkeypatch.delenv(key, raising=False)
    claude_profiles.reset_claude_profiles_cache_for_tests()
    provider_safety.reset_provider_safety_state_for_tests()
    models.reload_claude_profile_models()
    yield
    registry.unlink()
    claude_profiles.reset_claude_profiles_cache_for_tests()
    provider_safety.reset_provider_safety_state_for_tests()
    models.reload_claude_profile_models()


@pytest.mark.parametrize("explicit", [False, True])
def test_env_file_proxy_reaches_only_the_isolated_cli(isolated_profiles, tmp_path, monkeypatch, capsys, explicit):
    from app import provider_safety

    profile = _profile(tmp_path, PROFILE)
    profile.pop("proxy_url")
    profile["proxy_env"] = "SAMPLE_PROXY_URL"
    (tmp_path / "profiles.json").write_text(json.dumps({"profiles": {PROFILE: profile}}), encoding="utf-8")
    monkeypatch.setattr(claude_profile_login, "REPO_ROOT", tmp_path)
    env_file = tmp_path / ("operator.env" if explicit else ".env")
    proxy = "http://sample-user:sample-password@127.0.0.1:18080"
    env_file.write_text(
        f"SAMPLE_PROXY_URL={proxy}\n"
        "ORCHESTRA_UPSTREAM_PROXY_PORT=18081\n"
        f"ANTHROPIC_API_KEY={TOKEN}\n"
        "ALLOW_DATACENTER_OAUTH_EGRESS=1\n",
        encoding="utf-8",
    )
    egress = AsyncMock(return_value={"mode": "proxy"})
    monkeypatch.setattr(provider_safety, "verify_provider_egress", egress)

    def fake_cli(cmd, *, env, **_kwargs):
        assert cmd == ["synthetic-cli", "auth", "status", "--json"]
        assert env["CLAUDE_CONFIG_DIR"] == profile["config_dir"]
        assert env["HTTPS_PROXY"] == proxy
        assert not env.get("ANTHROPIC_API_KEY")
        assert "ALLOW_DATACENTER_OAUTH_EGRESS" not in env
        assert "ORCHESTRA_CLAUDE_PROFILES_FILE" not in env
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "loggedIn": True, "configDirectory": profile["config_dir"],
        }))

    monkeypatch.setattr(subprocess, "run", fake_cli)
    env_args = ["--env-file", str(env_file)] if explicit else []
    assert claude_profile_login.main([
        "status", "--profile", PROFILE, "--claude-bin", "synthetic-cli", *env_args,
    ]) == 0
    gate_env = egress.await_args.kwargs["env"]
    assert gate_env["ORCHESTRA_UPSTREAM_PROXY_PORT"] == "18081"
    assert "ALLOW_DATACENTER_OAUTH_EGRESS" not in gate_env
    assert "SAMPLE_PROXY_URL" not in os.environ
    output = capsys.readouterr().out
    assert "sample-password" not in output
    assert TOKEN not in output


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize(("status", "reason", "error", "banned"), [
    (401, "account_deactivated", "ProviderDisabledError", True),
    (401, "token_expired", "PermissionError", False),
    (429, "account_deactivated", "RuntimeError", False),
])
async def test_usage_classifies_401_before_stale_token(
    isolated_profiles, monkeypatch, caplog, isolated, status, reason, error, banned,
):
    from app import claude_profiles, db, models, provider_safety
    from app.routes import system

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url, *, headers):
            assert headers["Authorization"] == f"Bearer {TOKEN}"
            return httpx.Response(status, json={"error": reason, "message": TOKEN})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    with pytest.raises((provider_safety.ProviderDisabledError, PermissionError, RuntimeError)) as exc:
        if isolated:
            await system._fetch_claude_profile_usage(PROFILE, TOKEN)
        else:
            await system._fetch_anthropic_usage(TOKEN)

    assert type(exc.value).__name__ == error
    assert models.is_provider_disabled("claude") is (banned and not isolated)
    assert claude_profiles.is_claude_profile_disabled(PROFILE) is (banned and isolated)
    assert not claude_profiles.is_claude_profile_disabled(OTHER)
    incident = db.kv_get("provider_ban_incidents")
    assert bool(incident) is banned
    assert TOKEN not in caplog.text
    assert TOKEN not in incident
    assert TOKEN not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure_on", "reason", "banned", "attempts"), [
    (1, "account_deactivated", True, 1),
    (2, "account_deactivated", True, 2),
    (1, "token_expired", False, 2),
])
async def test_stale_resume_checks_profile_bans_on_both_attempts(
    isolated_profiles, tmp_path, monkeypatch, failure_on, reason, banned, attempts,
):
    from app import claude_profiles, models, provider_safety
    from app.backend_claude import ClaudeBackend

    backend = ClaudeBackend(model=PROFILE, cwd=str(tmp_path), resume_session_id="missing-session")
    launched = 0

    async def launch(**_kwargs):
        nonlocal launched
        launched += 1
        if launched == failure_on:
            backend._capture_stderr(f"API Error: 401 {reason}")
            raise RuntimeError("CLI startup failed")
        if launched == 1:
            raise RuntimeError("resume transcript missing")

    monkeypatch.setattr(backend, "_launch_client", launch)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    if banned:
        with pytest.raises(provider_safety.ProviderDisabledError):
            await backend.connect()
    else:
        await backend.connect()

    assert launched == attempts
    assert backend.resume_failed is (attempts == 2)
    assert claude_profiles.is_claude_profile_disabled(PROFILE) is banned
    assert not claude_profiles.is_claude_profile_disabled(OTHER)
    assert not models.is_provider_disabled("claude")


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_stale_resume_refreshes_profile_before_retry_egress(
    isolated_profiles, tmp_path, monkeypatch, removed,
):
    from app import provider_safety
    from app.backend_claude import ClaudeBackend

    backend = ClaudeBackend(model=PROFILE, cwd=str(tmp_path), resume_session_id="missing-session")
    updated = _profile(tmp_path, PROFILE)
    updated.update(proxy_url="http://127.0.0.1:19080", expected_country="NL")
    attempts = 0

    async def launch(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            return
        profiles = {OTHER: _profile(tmp_path, OTHER)}
        if not removed:
            profiles[PROFILE] = updated
        (tmp_path / "profiles.json").write_text(json.dumps({"profiles": profiles}), encoding="utf-8")
        raise RuntimeError("resume transcript missing")

    verify = AsyncMock()
    monkeypatch.setattr(backend, "_launch_client", launch)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", verify)

    if removed:
        with pytest.raises(provider_safety.ProviderDisabledError):
            await backend.connect()
        assert attempts == verify.await_count == 1
    else:
        await backend.connect()
        assert attempts == verify.await_count == 2
        assert verify.await_args.kwargs["proxy_url"] == updated["proxy_url"]
        assert verify.await_args.kwargs["expected_country"] == updated["expected_country"]


def test_oauth_kill_switch_is_ordered_before_runner():
    unit = configparser.ConfigParser(interpolation=None)
    unit.read(ROOT / "deploy/systemd/orchestra-oauth-killswitch.service", encoding="utf-8")
    assert "orchestra-runner.service" in unit["Unit"]["Before"].split()
