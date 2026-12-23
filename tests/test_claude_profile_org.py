"""Synthetic account identity checks for isolated Claude profiles."""
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app import claude_profiles as cp
from app import provider_safety as safety
from app.routes import system
from scripts import claude_profile_login as login

ORG = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"


@pytest.fixture
def profile(tmp_path, monkeypatch):
    folder = tmp_path / "isolated"
    folder.mkdir(mode=0o700)
    registry = tmp_path / "profiles.json"
    registry.write_text(json.dumps({"profiles": {"sample": {
        "display_name": "Sample", "config_dir": str(folder), "expected_org_id": ORG.upper(),
        "proxy_url": "http://127.0.0.1:18080",
    }}}))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(registry))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(tmp_path / "disabled.json"))
    monkeypatch.delenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", raising=False)
    monkeypatch.setattr(safety, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "clean.sh")
    cp.reset_claude_profiles_cache_for_tests()
    yield cp.require_claude_profile("sample")
    cp.reset_claude_profiles_cache_for_tests()


@pytest.mark.parametrize("fields, accepted", [
    ({"orgId": ORG.upper()}, True),
    ({"organizationUuid": ORG.upper()}, True),
    ({"organizationUuid": ORG, "orgId": ORG.upper()}, True),
    ({"orgId": ORG, "history": [{"orgId": OTHER}]}, True),
    ({"orgId": None, "organization": {"uuid": ORG}}, False),
    ({"organizationUuid": OTHER, "history": [{"orgId": ORG}]}, False),
    ({"orgId": OTHER, "organizationUuid": ORG}, False),
    ({"orgId": ORG, "organizationUuid": OTHER}, False),
    ({"orgId": ORG, "organizationUuid": "invalid"}, False),
    ({"orgId": [], "organizationUuid": ORG}, False),
    ({"previousOrgId": ORG}, False),
    ({"oauthAccount": {"organizationUuid": ORG}}, False),
    ({}, False),
])
def test_initial_login_verifies_only_active_status(profile, monkeypatch, fields, accepted):
    status = {"loggedIn": True, "configDirectory": profile.config_dir, **fields}
    cli = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(status)))
    monkeypatch.setattr(login, "subprocess", SimpleNamespace(run=cli))
    monkeypatch.setattr(safety, "verify_provider_egress", AsyncMock(return_value={}))
    result = login.run_login(profile, {}, "synthetic-cli", None)
    assert [call.args[0][1:3] for call in cli.call_args_list] == [["auth", "login"], ["auth", "status"]]
    assert result["ok"] is accepted
    assert ORG not in json.dumps(result).lower() and OTHER not in json.dumps(result).lower()


def test_duplicate_active_field_and_unpinned_compatibility(profile):
    status = cp.parse_profile_auth_json(f'{{"orgId":"{OTHER}","orgId":"{ORG}"}}')
    assert cp.check_status_org(profile, status) != "match"
    unpinned = replace(profile, expected_org_id="")
    assert cp.check_status_org(unpinned, status) == "not_configured"
    cp.require_profile_org(unpinned)


@pytest.mark.parametrize("raw", [
    None, b"\xff", b"[]", b"{", b'{"oauthAccount":null}',
    json.dumps({"organizationUuid": ORG}).encode(),
    json.dumps({"oauthAccount": {"orgId": ORG}}).encode(),
    json.dumps({"oauthAccount": {"organizationUuid": OTHER}, "old": {"orgId": ORG}}).encode(),
    json.dumps({"oauthAccount": {"organizationUuid": "invalid"}}).encode(),
    f'{{"oauthAccount":{{}},"oauthAccount":{{"organizationUuid":"{ORG}"}}}}'.encode(),
])
def test_unverified_account_blocks_credentials(profile, raw, caplog):
    folder = Path(profile.config_dir)
    (folder / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic"}}))
    if raw is not None:
        (folder / ".claude.json").write_bytes(raw)
    assert system._read_claude_profile_oauth_credentials(profile) == (None, None)
    with pytest.raises(cp.ClaudeProfileError) as error:
        cp.require_profile_org(profile)
    for value in (ORG, OTHER, "synthetic", str(folder)):
        assert value not in str(error.value) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("change_during_egress", [False, True])
async def test_usage_rechecks_active_login(profile, monkeypatch, change_during_egress):
    folder = Path(profile.config_dir)
    account = folder / ".claude.json"
    account.write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG.upper()}}))
    (folder / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic"}}))
    assert system._read_claude_profile_oauth_credentials(profile) == ("synthetic", None)

    def switch_login(*args, **kwargs):
        account.write_text(json.dumps({"oauthAccount": {"organizationUuid": OTHER}}))

    if not change_during_egress:
        switch_login()
    verify = AsyncMock(side_effect=switch_login)
    client = Mock(side_effect=AssertionError("unexpected HTTP client"))
    monkeypatch.setattr(safety, "verify_provider_egress", verify)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(safety.EgressSafetyError) as error:
        await system._fetch_claude_profile_usage(profile.profile_id, "synthetic")
    assert verify.await_count == int(change_during_egress)
    client.assert_not_called()
    assert ORG not in str(error.value) and OTHER not in str(error.value)


@pytest.mark.asyncio
async def test_warm_usage_is_hidden_after_login_change(profile, monkeypatch):
    monkeypatch.setattr(system, "_isolated_claude_usage_cache", {})
    account_file = Path(profile.config_dir) / ".claude.json"
    account_file.write_text(json.dumps({"oauthAccount": {"organizationUuid": ORG}}))
    account = system._dashboard_claude_account()
    cache = system._isolated_cache(account)
    cache.update(data={"five_hour": {"utilization": 42}}, ts=time.time())
    view, _ = await system._dashboard_profile_usage("isolated_claude", False)
    assert view["isolated_claude"]["five_hour"]["utilization"] == 42

    probe = AsyncMock(side_effect=AssertionError("unexpected probe"))
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", probe)
    account_file.write_text(json.dumps({"oauthAccount": {"organizationUuid": OTHER}}))
    view, _ = await system._dashboard_profile_usage("isolated_claude", False)
    assert view["isolated_claude"] is None and not view["quota_profiles"]
    assert system._dashboard_claude_account() is None
    assert not system._append_profile_snapshots({})
    probe.assert_not_awaited()

    changed = replace(account, claude_profile=replace(profile, expected_org_id=OTHER))
    assert system._isolated_cache(changed)["data"] is None
    assert system.profile_ref(changed) != system.profile_ref(account)
