import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import backend_antigravity as agy, provider_safety
from app.hub_relay import relay_cli_spec
from app.provider_accounts import ProviderAccount


OPERATOR_ENV = "ORCHESTRA_AGY_AUTO_COMPACT_OVERRIDE"
VENDOR_ENV = "AGY_CLI_AUTO_COMPACT_OVERRIDE"


@pytest.fixture
def personal_home(tmp_path, monkeypatch):
    monkeypatch.setattr(agy, "ANTIGRAVITY_BASH_ENV", str(tmp_path / "missing-bash-env"))
    monkeypatch.setattr(agy, "ANTIGRAVITY_CLEAN_SHELL", str(tmp_path / "missing-shell"))
    monkeypatch.setenv(VENDOR_ENV, "95K")
    return tmp_path / "personal"


@pytest.mark.parametrize("override", ["80K", "99K", "100K", "422K", "749K", "750K"])
def test_personal_acp_maps_valid_operator_value(personal_home, monkeypatch, override):
    monkeypatch.setenv(OPERATOR_ENV, override)

    env = agy.cli_environment(personal_home)

    assert env[VENDOR_ENV] == override
    assert OPERATOR_ENV not in env
    assert os.environ[OPERATOR_ENV] == override
    assert os.environ[VENDOR_ENV] == "95K"


@pytest.mark.parametrize("override", [
    None, "", "0K", "79K", "751K", "1000K", "080K", "+80K", "-80K",
    "80k", " 80K", "80K ", "80 K", "80K\n", "80.0K", "8e1K", "80000", "8_0K",
    "８０K", "8٠K",
])
def test_personal_acp_ignores_invalid_or_unset_operator_value(personal_home, monkeypatch, override):
    if override is None:
        monkeypatch.delenv(OPERATOR_ENV, raising=False)
    else:
        monkeypatch.setenv(OPERATOR_ENV, override)

    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(agy.cli_environment(personal_home))


def test_personal_acp_reads_process_env_only(personal_home, monkeypatch, caplog):
    monkeypatch.delenv(OPERATOR_ENV, raising=False)
    monkeypatch.setattr(provider_safety, "build_provider_env", lambda _: {OPERATOR_ENV: "750K"})
    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(agy.cli_environment(personal_home))

    invalid_value = "synthetic-invalid-compact-value"
    monkeypatch.setenv(OPERATOR_ENV, invalid_value)
    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(agy.cli_environment(personal_home))
    assert invalid_value not in caplog.text


def test_personal_acp_keeps_oauth_and_proxy_settings(personal_home, monkeypatch):
    proxy = "http://127.0.0.1:19080"
    latch = personal_home.parent / "disabled.json"
    monkeypatch.setenv(OPERATOR_ENV, "750K")
    monkeypatch.setenv("ANTIGRAVITY_PROXY_URL", proxy)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:19081")
    monkeypatch.setenv("NO_PROXY", "*,.googleapis.com,internal.local")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(latch))
    for key in provider_safety.ANTIGRAVITY_FORBIDDEN_AUTH_ENV:
        monkeypatch.setenv(key, "synthetic-auth-override")

    env = agy.cli_environment(personal_home)

    assert env[VENDOR_ENV] == "750K"
    assert env["HOME"] == str(personal_home)
    assert env["GEMINI_HOME"] == str(personal_home / ".gemini")
    assert env["BROWSER"] == "/usr/bin/true"
    assert env["AGY_ACP_FORCE_FILE_STORAGE"] == "1"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] == str(latch)
    assert set(env[key] for key in provider_safety.PROXY_ENV_VARS) == {proxy}
    no_proxy = set(env["NO_PROXY"].split(","))
    assert no_proxy == {*provider_safety.SAFE_LOOPBACK_NO_PROXY, "internal.local"}
    assert env["NO_PROXY"] == env["no_proxy"]
    assert set(provider_safety.ANTIGRAVITY_FORBIDDEN_AUTH_ENV).isdisjoint(env)
    bash_env = Path(env["BASH_ENV"])
    assert bash_env.parent == personal_home / ".gemini"
    assert bash_env.stat().st_mode & 0o777 == 0o600


def test_hub_relay_ignores_personal_compact_settings(personal_home, monkeypatch):
    monkeypatch.setenv(OPERATOR_ENV, "750K")
    monkeypatch.setenv("ANTIGRAVITY_PROXY_URL", "http://127.0.0.1:19080")
    monkeypatch.setenv("T3_VPS_ROOT", str(personal_home.parent / "relay"))
    spec = relay_cli_spec("antigravity")
    home = Path(spec["relay_home"])

    env = agy.relay_cli_environment(home, spec)

    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(env)
    assert env["HOME"] == str(home)
    assert env["HTTPS_PROXY"] == spec["proxy_url"]


@pytest.mark.parametrize("explicit_base", [False, True])
def test_isolated_account_ignores_personal_compact_settings(personal_home, monkeypatch, explicit_base):
    monkeypatch.setenv(OPERATOR_ENV, "750K")
    monkeypatch.setenv("ANTIGRAVITY_PROXY_URL", "http://127.0.0.1:19080")
    account = ProviderAccount(
        account_id="isolated-test", provider="antigravity", display_name="Synthetic account",
        auth_home=str(personal_home.parent / "isolated"), proxy_url="http://127.0.0.1:19082",
    )
    base_env = {OPERATOR_ENV: "80K", VENDOR_ENV: "95K"} if explicit_base else None

    env = agy.account_cli_environment(account, base_env=base_env)

    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(env)
    assert env["HOME"] == account.auth_home
    assert env["HTTPS_PROXY"] == account.proxy_url


@pytest.mark.asyncio
async def test_personal_quota_launch_omits_compact_settings(personal_home, monkeypatch):
    monkeypatch.setenv(OPERATOR_ENV, "750K")
    acp_token = personal_home / ".gemini/antigravity-acp/antigravity-oauth-token"
    cli_token = personal_home / agy.TOKEN_RELATIVE_PATH
    acp_token.parent.mkdir(parents=True)
    acp_token.write_bytes(b"synthetic-token")
    cli_token.parent.mkdir(parents=True, exist_ok=True)
    cli_token.symlink_to(acp_token)
    output = (
        b'{"status":"SUCCESS","command":{"data":{"groups":[{"buckets":['
        b'{"id":"gemini-weekly","window":"weekly","remaining_fraction":0.5}]}]}}}'
    )
    launch = AsyncMock(return_value=SimpleNamespace(
        returncode=0, communicate=AsyncMock(return_value=(output, None)),
    ))
    egress = AsyncMock()
    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(provider_safety, "verify_provider_egress", egress)

    await agy._run_antigravity_quota_probe(personal_home)

    assert launch.await_args.args[1:] == ("--print", "/quota", "--output-format", "json")
    assert {OPERATOR_ENV, VENDOR_ENV}.isdisjoint(launch.await_args.kwargs["env"])
    egress.assert_awaited_once_with("antigravity", env=launch.await_args.kwargs["env"])
