"""Contract tests: isolated Antigravity accounts, unified provider-account registry and
project scope pinning.

Fixtures are synthetic only (`corp-alpha`, `user@example.invalid`, loopback proxies,
`8.8.8.8`/`AS64512` style identities). No real organization, domain, e-mail,
org id, address or credential belongs in this file.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import antigravity_acp as acp
from app import backend_antigravity as agy
from app import claude_profiles as cp
from app import models
from app import provider_accounts as pa
from app import provider_safety as ps
from app import quota_gate
from app.events import InjectedMessage, MessageProvenance

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY = REPO_ROOT / "tests/acp_mock/fake_agy_acp.py"
USER = MessageProvenance("user", ("owner",))

ACCOUNT = "corp-alpha"
OTHER = "corp-beta"
CLAUDE_ACCOUNT = "corp-gamma"
MEDIUM = "gemini-4-neon-medium"
HIGH = "gemini-4-neon-high"
ACCOUNT_MEDIUM = f"{ACCOUNT}/{MEDIUM}"
ACCOUNT_HIGH = f"{ACCOUNT}/{HIGH}"
OTHER_MEDIUM = f"{OTHER}/{MEDIUM}"
CLAUDE_OPUS = "claude-opus-5-5[1m]"
CLAUDE_ACCOUNT_OPUS = f"{CLAUDE_ACCOUNT}/{CLAUDE_OPUS}"
PERSONAL = f"antigravity/{MEDIUM}"
HUB_NEON = "hub-gemini-4-neon"
EMAIL = "user@example.invalid"
BAN_TEXT = "403 Forbidden: Your account has been disabled for violation of Terms of Service"
PROXY_SECRET = "pw-synthetic-7c1"
LEAKS = {
    "GEMINI_API_KEY": "synthetic-gemini-key-leak",
    "GOOGLE_API_KEY": "synthetic-google-key-leak",
    "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/synthetic-adc.json",
    "GOOGLE_CLOUD_PROJECT": "synthetic-project",
    "TELEGRAM_BOT_TOKEN": "synthetic-telegram-leak",
    "INTERNAL_TOKEN": "synthetic-internal-leak",
    "ANTIGRAVITY_PROXY_URL": "http://evil.invalid:9997",
    "ORCHESTRA_RESIDENTIAL_PROXY_URL": "http://evil.invalid:9996",
    "HTTPS_PROXY": "http://evil.invalid:9999",
    "ALL_PROXY": "socks5://evil.invalid:9999",
    "NODE_OPTIONS": "--require /tmp/synthetic-pwn.js",
    "LD_PRELOAD": "/tmp/synthetic-pwn.so",
    "XDG_CONFIG_HOME": "/tmp/synthetic-personal-config",
}

# Captured at import: conftest replaces it with a stub for ordinary tests.
_REAL_GET_WORKER_ADMISSION = quota_gate.get_worker_admission


class Ctx:
    def __init__(self, root: Path, home: Path, state: Path, personal_agy: Path):
        self.root = root
        self.home = home
        self.state = state
        self.personal_agy = personal_agy
        self.accounts_file = state / "provider_accounts.json"
        self.disabled_file = state / "disabled_providers.json"

    def auth_home(self, account_id: str = ACCOUNT) -> Path:
        return self.root / "accounts" / account_id

    def cfg(self, account_id: str = ACCOUNT, **extra) -> dict:
        base = {
            "provider": "antigravity",
            "display_name": account_id.replace("-", " ").title(),
            "badge": account_id.split("-")[-1].upper(),
            "auth_home": str(self.auth_home(account_id)),
            "proxy_url": "http://127.0.0.1:18080",
            "expected_country": "NL",
            "models": [{"underlying": MEDIUM}, {"underlying": HIGH}],
        }
        base.update(extra)
        return base

    def claude_cfg(self, account_id: str = CLAUDE_ACCOUNT, **extra) -> dict:
        base = {
            "provider": "claude",
            "display_name": "Corp Gamma",
            "auth_home": str(self.auth_home(account_id)),
            "proxy_url": "http://127.0.0.1:18080",
            "models": [{"underlying": CLAUDE_OPUS}],
        }
        base.update(extra)
        return base

    def write(self, accounts: dict | None = None, *, policies: dict | None = None, raw: str | None = None) -> dict:
        if raw is not None:
            text = raw
        else:
            payload: dict = {"accounts": accounts or {}}
            if policies is not None:
                payload["scope_policies"] = policies
            text = json.dumps(payload)
        self.accounts_file.write_text(text, encoding="utf-8")
        cp.reset_claude_profiles_cache_for_tests()
        models.reload_claude_profile_models()
        return models.reload_provider_account_models()

    def personal_disabled(self, *providers: str) -> None:
        self.disabled_file.write_text(json.dumps({"disabled_providers": list(providers)}), encoding="utf-8")


@pytest.fixture
def acct(tmp_path, monkeypatch):
    from app import db

    db.init_db()
    home = tmp_path / "home"
    (home / ".gemini").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    personal_agy = tmp_path / "personal-agy-home"
    personal_agy.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "vps"))
    for var in (
        *ps.PROXY_ENV_VARS, *ps.NO_PROXY_ENV_VARS, "ANTIGRAVITY_PROXY_URL", "ORCHESTRA_RESIDENTIAL_PROXY_URL",
        "CORP_ALPHA_PROXY_URL", "ALLOW_DATACENTER_OAUTH_EGRESS", "ORCHESTRA_ENFORCE_PROVIDER_EGRESS",
        "ORCHESTRA_UPSTREAM_PROXY_PORT", "ORCHESTRA_DISABLED_PROVIDERS", "ORCHESTRA_DISABLED_CLAUDE_PROFILES",
        "ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS", "ORCHESTRA_HUB_DIRECT_PROVIDERS", "ORCHESTRA_RUNNER_RUNTIMES",
        "ORCHESTRA_EXTERNAL_ACP_MUX", "ORCHESTRA_HUB_ACP_MUX", "CLAUDE_CONFIG_DIR", "GEMINI_HOME", "CODEX_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTIGRAVITY_AUTH_HOME", str(personal_agy))
    monkeypatch.setattr(agy, "ANTIGRAVITY_AUTH_HOME", personal_agy)
    monkeypatch.setattr(agy, "ANTIGRAVITY_HOME_ROOT", tmp_path / "personal-agy-homes")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(state / "disabled_providers.json"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(state / "provider_accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(state / "claude_profiles.json"))
    monkeypatch.setattr(ps, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "orchestra-claude-bash-clean.sh")
    ctx = Ctx(tmp_path, home, state, personal_agy)
    # Personal Antigravity starts DISABLED: every account assertion proves independence.
    ctx.personal_disabled("antigravity")
    ps.reset_provider_safety_state_for_tests()
    cp.reset_claude_profiles_cache_for_tests()
    models.reload_claude_profile_models()
    models.reload_provider_account_models()
    yield ctx
    with contextlib.suppress(FileNotFoundError):
        ctx.accounts_file.unlink()
    cp.reset_claude_profiles_cache_for_tests()
    models.reload_claude_profile_models()
    models.reload_provider_account_models()
    ps.reset_provider_safety_state_for_tests()


@contextlib.contextmanager
def _listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()


def _closed_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _identity(country: str = "NL", *, asn: int = 64512, org: str = "Synthetic Broadband", hosting=False):
    return {"ip": "8.8.8.8", "country": country, "asn": asn, "org": org,
            "hosting": hosting, "source": "synthetic"}


def _context(model: str, tmp_path: Path, **extra):
    return SimpleNamespace(
        model=model, cwd=str(tmp_path), system_prompt="synthetic role", mcp_servers={},
        context_limit=1000, resume_session_id=None, profile="", **extra,
    )


def _account_latch(ctx: Ctx, account_id: str = ACCOUNT) -> Path:
    return ctx.state / "account-latches" / f"{account_id}.json"


# ── (1) registry, schema and overlap rejection ───────────────────────────────


def test_default_accounts_file_lives_in_untracked_data_dir(monkeypatch, tmp_path):
    from app import db

    monkeypatch.delenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", raising=False)
    assert pa.provider_accounts_file() == Path(db.DB_PATH).parent / "provider_accounts.json"
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "x.json"))
    assert pa.provider_accounts_file() == tmp_path / "x.json"


def test_missing_or_empty_file_registers_nothing(acct):
    before = set(models.MODEL_SPECS)
    assert models.reload_provider_account_models() == {"accounts": 0, "models": 0, "errors": []}
    assert acct.write(raw="") == {"accounts": 0, "models": 0, "errors": []}
    assert acct.write({}) == {"accounts": 0, "models": 0, "errors": []}
    assert set(models.MODEL_SPECS) == before
    assert models.provider_account_for_model(PERSONAL) is None


def test_antigravity_account_registers_namespaced_models_outside_selectable(acct):
    selectable = [spec.id for spec in models.SELECTABLE_MODEL_SPECS]
    summary = acct.write({ACCOUNT: acct.cfg()})
    assert summary == {"accounts": 1, "models": 2, "errors": []}

    spec = models.get_model_spec(ACCOUNT_MEDIUM)
    base = models.get_model_spec(PERSONAL)
    assert (spec.runtime, spec.provider) == ("antigravity", "google-antigravity")
    assert spec.provider_account == ACCOUNT and spec.underlying_model == MEDIUM and spec.claude_profile is None
    assert spec.context_length == base.context_length
    assert spec.name.startswith("Corp Alpha · ")
    assert models.resolve_model(ACCOUNT) == ACCOUNT_MEDIUM
    assert models.resolve_model(f"{ACCOUNT}-neon-high") == ACCOUNT_HIGH
    assert models.provider_account_for_model(ACCOUNT) == ACCOUNT
    assert models.antigravity_account_for_model(ACCOUNT_HIGH) == ACCOUNT
    assert models.account_underlying_model(ACCOUNT_HIGH) == HIGH
    assert models.provider_account_for_model(PERSONAL) is None
    # Generic aliases never land on an isolated account.
    assert models.resolve_model("agy-neon-medium") == PERSONAL
    assert [s.id for s in models.SELECTABLE_MODEL_SPECS] == selectable
    assert all(s.provider_account is None for s in models.SELECTABLE_MODEL_SPECS)
    assert models.supports_native_audio_input(ACCOUNT_MEDIUM)
    models.validate_model_registry()


def test_unknown_model_and_removed_account_are_unregistered(acct):
    summary = acct.write({ACCOUNT: acct.cfg(models=[{"underlying": "gemini-9-imaginary"}])})
    assert summary["models"] == 0 and "unknown or retired" in summary["errors"][0]
    acct.write({ACCOUNT: acct.cfg()})
    assert ACCOUNT_MEDIUM in models.MODEL_SPECS
    acct.write({})
    assert ACCOUNT_MEDIUM not in models.MODEL_SPECS and ACCOUNT not in models.ALIASES
    # An unregistered account-shaped id still reports its account (fail-closed boundary).
    assert models.provider_account_for_model(ACCOUNT_MEDIUM) == ACCOUNT
    assert models.provider_account_for_model("antigravity/gemini-4-neon-medium") is None
    assert models.provider_account_for_model("hub/gemini-4-neon") is None


def test_unified_file_reads_legacy_claude_profiles_through(acct):
    legacy = acct.state / "claude_profiles.json"
    legacy.write_text(json.dumps({"profiles": {CLAUDE_ACCOUNT: {
        "display_name": "Corp Gamma", "config_dir": str(acct.auth_home(CLAUDE_ACCOUNT)),
        "proxy_url": "http://127.0.0.1:18080",
    }}}), encoding="utf-8")
    acct.write({ACCOUNT: acct.cfg()})
    snapshot = pa.load_provider_accounts()
    assert snapshot.accounts[CLAUDE_ACCOUNT].provider == "claude"
    assert snapshot.accounts[CLAUDE_ACCOUNT].source == "claude_profiles"
    assert models.claude_profile_for_model(CLAUDE_ACCOUNT_OPUS) == CLAUDE_ACCOUNT
    assert models.get_model_spec(CLAUDE_ACCOUNT_OPUS).provider_account == CLAUDE_ACCOUNT
    # The same id in both files rejects both declarations.
    acct.write({CLAUDE_ACCOUNT: acct.cfg(CLAUDE_ACCOUNT)})
    assert CLAUDE_ACCOUNT not in pa.load_provider_accounts().accounts


def _bad_accounts(ctx: Ctx) -> dict[str, dict]:
    home = ctx.home
    return {
        "personal_agy_home": ctx.cfg(auth_home=str(ctx.personal_agy)),
        "inside_personal_agy": ctx.cfg(auth_home=str(ctx.personal_agy / "nested")),
        "parent_of_personal_agy": ctx.cfg(auth_home=str(ctx.personal_agy.parent)),
        "personal_gemini": ctx.cfg(auth_home=str(home / ".gemini")),
        "inside_personal_gemini": ctx.cfg(auth_home="~/.gemini/accounts/x"),
        "personal_claude": ctx.cfg(auth_home=str(home / ".claude")),
        "home_dir": ctx.cfg(auth_home=str(home)),
        "relay_root": ctx.cfg(auth_home=str(ctx.root / "vps" / "x")),
        "relative": ctx.cfg(auth_home="accounts/x"),
        "external_mux": ctx.cfg(use_external_mux=True),
        "no_residential": ctx.cfg(require_residential_proxy=False),
        "unknown_key": ctx.cfg(gemini_dir="/tmp/x"),
        "bad_provider": ctx.cfg(provider="gemini"),
        "bad_model": ctx.cfg(models=[{"underlying": "gpt-6.2-sol"}]),
        "default_not_listed": ctx.cfg(default_model=HIGH, models=[{"underlying": MEDIUM}]),
        "bad_country": ctx.cfg(expected_country="Netherlands"),
        "secret_env": ctx.cfg(env_overrides={"GEMINI_API_KEY": "x"}),
    }


@pytest.mark.parametrize("case", sorted([
    "personal_agy_home", "inside_personal_agy", "parent_of_personal_agy", "personal_gemini",
    "inside_personal_gemini", "personal_claude", "home_dir", "relay_root", "relative", "external_mux",
    "no_residential", "unknown_key", "bad_provider", "bad_model", "default_not_listed", "bad_country",
    "secret_env",
]))
def test_invalid_account_fails_closed_and_registers_nothing(acct, case):
    summary = acct.write({ACCOUNT: _bad_accounts(acct)[case]})
    assert summary["models"] == 0 and len(summary["errors"]) == 1, summary
    assert ACCOUNT not in pa.load_provider_accounts().accounts
    assert ACCOUNT_MEDIUM not in models.MODEL_SPECS


@pytest.mark.parametrize("reserved", ["antigravity", "claude", "hub", "codex", "gemini"])
def test_reserved_account_ids_are_refused(acct, reserved):
    summary = acct.write({reserved: acct.cfg(reserved)})
    assert summary["models"] == 0 and summary["errors"]


def test_symlinked_auth_home_into_personal_home_is_refused(acct):
    link = acct.root / "accounts" / "link"
    link.parent.mkdir(parents=True)
    link.symlink_to(acct.personal_agy, target_is_directory=True)
    summary = acct.write({ACCOUNT: acct.cfg(auth_home=str(link))})
    assert summary["models"] == 0 and summary["errors"]
    # A .gemini link planted inside a valid home is refused when the home is prepared.
    acct.write({ACCOUNT: acct.cfg()})
    home = acct.auth_home()
    home.mkdir(parents=True)
    (home / ".gemini").symlink_to(acct.home / ".gemini", target_is_directory=True)
    with pytest.raises(pa.ProviderAccountError, match="real directory"):
        pa.ensure_account_auth_home(pa.get_provider_account(ACCOUNT))


def test_overlapping_accounts_reject_both_across_providers(acct):
    summary = acct.write({
        ACCOUNT: acct.cfg(),
        OTHER: acct.cfg(OTHER, auth_home=str(acct.auth_home() / "nested")),
        CLAUDE_ACCOUNT: acct.claude_cfg(auth_home=str(acct.auth_home())),
    })
    assert summary["models"] == 0
    accounts = pa.load_provider_accounts().accounts
    assert not {ACCOUNT, OTHER, CLAUDE_ACCOUNT} & set(accounts)


def test_one_invalid_account_does_not_block_a_valid_one(acct):
    summary = acct.write({ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER, auth_home=str(acct.home))})
    assert summary["accounts"] == 1 and summary["models"] == 2 and len(summary["errors"]) == 1


def test_auth_home_is_private_and_token_tightened(acct):
    acct.write({ACCOUNT: acct.cfg()})
    account = pa.get_provider_account(ACCOUNT)
    home = pa.ensure_account_auth_home(account)
    assert stat.S_IMODE(os.lstat(home).st_mode) == 0o700
    for rel in pa.ANTIGRAVITY_HOME_TREE:
        assert stat.S_IMODE(os.lstat(home / rel).st_mode) == 0o700
    token = home / ".gemini/antigravity-acp/antigravity-oauth-token"
    token.write_text("synthetic", encoding="utf-8")
    token.chmod(0o644)
    pa.ensure_account_auth_home(account)
    assert stat.S_IMODE(os.lstat(token).st_mode) == 0o600
    assert pa.account_logged_in(account)


def test_validation_errors_never_echo_proxy_credentials(acct):
    summary = acct.write({ACCOUNT: acct.cfg(proxy_url=f"ftp://alpha:{PROXY_SECRET}@127.0.0.1:21")})
    assert summary["errors"] and PROXY_SECRET not in json.dumps(summary)


# ── (2) dashboard / API metadata ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_models_api_exposes_sanitized_account_metadata(acct):
    from app.routes import system

    scope = str(acct.root / "projects" / "alpha")
    acct.write(
        {ACCOUNT: acct.cfg(allowed_scopes=[scope], proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:18080"),
         OTHER: acct.cfg(OTHER, allow_dashboard=False)},
        policies={scope: {"allowed_accounts": [ACCOUNT], "deny_personal": True}},
    )
    payload = await system.list_models(SimpleNamespace(headers={}))
    entries = {entry["id"]: entry for entry in payload["models"]}
    entry = entries[ACCOUNT_MEDIUM]
    assert entry["account_id"] == ACCOUNT and entry["account_display_name"] == "Corp Alpha"
    assert entry["account_badge"] == "ALPHA" and entry["account_provider"] == "antigravity"
    assert entry["allowed_scopes"] == [scope] and entry["runtime"] == "antigravity"
    assert OTHER_MEDIUM not in entries
    assert "account_id" not in entries.get(PERSONAL, {})
    summaries = {a["id"]: a for a in payload["accounts"]}
    assert summaries[ACCOUNT]["provider"] == "antigravity" and summaries[ACCOUNT]["logged_in"] is False
    assert payload["scope_policies"][scope]["allowed_accounts"] == [ACCOUNT]
    text = json.dumps(payload)
    assert PROXY_SECRET not in text and str(acct.auth_home()) not in text and "auth_home" not in text

    catalog = await system.get_models_catalog()
    row = next(r for r in catalog["catalog"] if r["id"] == ACCOUNT_MEDIUM)
    # Personal Antigravity is latched; the account answers only to its own latch.
    assert row["account_id"] == ACCOUNT and row["provider_disabled"] is False
    personal_row = next(r for r in catalog["catalog"] if r["id"] == PERSONAL)
    assert personal_row["provider_disabled"] is True


# ── (3) scope pinning ────────────────────────────────────────────────────────


def test_scope_policy_pins_project_to_its_accounts(acct):
    pinned = str(acct.root / "projects" / "alpha")
    outside = str(acct.root / "projects" / "other")
    acct.write(
        {ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER),
         CLAUDE_ACCOUNT: acct.claude_cfg(models=[{"underlying": cp.OPUS56_MODEL}])},
        policies={pinned + "/": {
            "allowed_accounts": [ACCOUNT, CLAUDE_ACCOUNT], "deny_personal": True, "deny_hub": True,
            "default_model": ACCOUNT_MEDIUM,
        }},
    )
    for scope in (pinned, pinned + "/sub/dir"):
        models.ensure_dashboard_visible(ACCOUNT_MEDIUM, scope=scope)
        models.ensure_spawn_allowed(ACCOUNT_HIGH, scope=scope)
        models.ensure_spawn_allowed(f"{CLAUDE_ACCOUNT}/{cp.OPUS56_MODEL}", scope=scope)
        for refused in (PERSONAL, HUB_NEON, models.resolve_model("hubsonnet"), OTHER_MEDIUM,
                        CLAUDE_OPUS, cp.OPUS56_MODEL):
            with pytest.raises(ValueError, match="scope_pinned"):
                models.ensure_dashboard_visible(refused, scope=scope)
            with pytest.raises(ValueError, match="scope_pinned"):
                models.ensure_project_model_allowed(refused, scope)
            assert models.get_model_flags(refused, scope=scope) == {"dashboard": False, "agents": False}
        with pytest.raises(ValueError, match="scope_pinned"):
            models.ensure_spawn_allowed(HUB_NEON, scope=scope)
    assert models.scope_policy_refusal(PERSONAL, outside) is None
    assert models.scope_policy_refusal(HUB_NEON, outside) is None
    assert models.scope_gate_kwargs(PERSONAL, pinned) == {"scope": pinned}
    assert models.scope_gate_kwargs(PERSONAL, outside) == {}
    assert models.scope_gate_kwargs(ACCOUNT_MEDIUM, outside) == {"scope": outside}


def test_hub_and_personal_denials_are_independent(acct):
    pinned = str(acct.root / "projects" / "alpha")
    acct.write({ACCOUNT: acct.cfg()}, policies={pinned: {"deny_hub": True}})
    assert models.scope_policy_refusal(PERSONAL, pinned) is None
    assert "denies Relay Hub" in models.scope_policy_refusal(HUB_NEON, pinned)
    assert models.scope_policy_refusal(ACCOUNT_MEDIUM, pinned) is None
    acct.write({ACCOUNT: acct.cfg()}, policies={pinned: {"deny_personal": True}})
    assert "denies personal" in models.scope_policy_refusal(PERSONAL, pinned)
    assert models.scope_policy_refusal(HUB_NEON, pinned) is None


def test_invalid_policy_locks_the_scope_down(acct):
    pinned = str(acct.root / "projects" / "alpha")
    summary = acct.write({ACCOUNT: acct.cfg()}, policies={pinned: {"allowed_accounts": ["Bad Id!"]}})
    assert any("scope locked down" in e for e in summary["errors"])
    for model in (PERSONAL, HUB_NEON, ACCOUNT_MEDIUM):
        assert "invalid provider-account policy" in models.scope_policy_refusal(model, pinned)


def test_broken_file_keeps_last_known_good_pins(acct):
    pinned = str(acct.root / "projects" / "alpha")
    acct.write({ACCOUNT: acct.cfg()}, policies={pinned: {"allowed_accounts": [ACCOUNT], "deny_personal": True}})
    assert models.scope_policy_refusal(PERSONAL, pinned)
    acct.accounts_file.write_text("{not json", encoding="utf-8")
    models.reload_provider_account_models()
    # The accounts are gone, but the pin never silently opens the project.
    assert ACCOUNT_MEDIUM not in models.MODEL_SPECS
    assert models.scope_policy_refusal(PERSONAL, pinned)
    assert pa.scope_policy_for(pinned).from_last_known_good


def test_account_allowed_scopes_and_surfaces(acct):
    allowed = str(acct.root / "projects" / "alpha")
    acct.write({ACCOUNT: acct.cfg(allowed_scopes=[allowed], allow_agents=False)})
    models.ensure_dashboard_visible(ACCOUNT_MEDIUM, scope=allowed)
    with pytest.raises(ValueError, match="not allowed in scope"):
        models.ensure_dashboard_visible(ACCOUNT_MEDIUM, scope=str(acct.root / "projects" / "beta"))
    with pytest.raises(ValueError, match="not allowed for agents"):
        models.ensure_spawn_allowed(ACCOUNT_MEDIUM, scope=allowed)
    acct.write({ACCOUNT: acct.cfg()})
    with pytest.raises(ValueError, match="billing must be 'subscription'"):
        models.ensure_spawn_allowed(ACCOUNT_MEDIUM, billing="api_credits")


@pytest.mark.asyncio
async def test_change_model_route_and_tg_gate_enforce_scope_pins(acct, monkeypatch):
    from app.routes import sessions as sessions_routes
    from tests.mcp_request import verified_mcp_request

    pinned = str(acct.root / "projects" / "alpha")
    acct.write({ACCOUNT: acct.cfg()}, policies={pinned: {"allowed_accounts": [ACCOUNT], "deny_personal": True}})
    found = SimpleNamespace(change_model=AsyncMock(return_value={"ok": True, "changed": False}), tg_topic=False)
    loaded = AsyncMock(return_value=found)
    monkeypatch.setattr(sessions_routes.manager, "ensure_loaded", loaded)
    refused = await sessions_routes.change_model("worker", {"model": PERSONAL, "scope": pinned})
    assert refused.status_code == 409 and b"scope_pinned" in refused.body
    refused = await sessions_routes.change_model(
        "worker", {"model": PERSONAL, "scope": pinned, "via": "mcp"},
        verified_mcp_request(monkeypatch, pinned),
    )
    assert refused.status_code == 409
    loaded.assert_not_called()
    assert await sessions_routes.change_model("worker", {"model": ACCOUNT_MEDIUM, "scope": pinned}) == {
        "ok": True, "changed": False,
    }
    loaded.assert_awaited_once()
    found.change_model.assert_awaited_once_with(ACCOUNT_MEDIUM)


# ── (4) latch / ban isolation ────────────────────────────────────────────────


def test_account_ban_trips_only_that_account(acct):
    acct.personal_disabled()
    acct.write({ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER)})
    assert ps.classify_and_trip_if_banned("antigravity", payload=BAN_TEXT, account_id=ACCOUNT) == "credentials"

    assert pa.is_provider_account_disabled(ACCOUNT)
    assert not pa.is_provider_account_disabled(OTHER)
    assert not models.is_provider_disabled("antigravity")
    assert not models.is_provider_disabled("hub")
    assert json.loads(acct.disabled_file.read_text())["disabled_providers"] == []
    assert json.loads(_account_latch(acct).read_text())["disabled_providers"] == ["antigravity"]
    assert "account:corp-alpha" in models.list_provider_account_latches()[0]
    flags = models.get_model_flags(ACCOUNT_MEDIUM)
    assert flags == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_dashboard_visible(ACCOUNT_MEDIUM)
    models.ensure_dashboard_visible(OTHER_MEDIUM)

    pa.set_provider_account_disabled(ACCOUNT, False)
    assert not pa.is_provider_account_disabled(ACCOUNT)
    pa.sync_account_spawner_latch(pa.get_provider_account(ACCOUNT))
    assert json.loads(_account_latch(acct).read_text())["disabled_providers"] == []


def test_personal_and_hub_bans_never_latch_accounts(acct):
    acct.personal_disabled()
    acct.write({ACCOUNT: acct.cfg()})
    ps.trip_provider_circuit_breaker("antigravity", BAN_TEXT)
    models.set_provider_disabled("hub", True)
    try:
        assert models.is_provider_disabled("antigravity") and models.is_provider_disabled("hub")
        assert not pa.is_provider_account_disabled(ACCOUNT)
        assert not _account_latch(acct).exists()
        models.ensure_dashboard_visible(ACCOUNT_MEDIUM)
    finally:
        models.set_provider_disabled("hub", False)


def test_backend_ban_helper_routes_to_account_latch(acct):
    acct.personal_disabled()
    acct.write({ACCOUNT: acct.cfg()})
    agy._trip_antigravity_circuit_breaker("ACP confirmed account-disabled refusal", account_id=ACCOUNT)
    assert pa.is_provider_account_disabled(ACCOUNT)
    assert not models.is_provider_disabled("antigravity")


def test_latch_write_failure_still_fails_closed_in_process(acct, monkeypatch):
    acct.write({ACCOUNT: acct.cfg()})

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(models, "set_provider_account_latch", boom)
    ps.trip_provider_circuit_breaker("antigravity", BAN_TEXT, account_id=ACCOUNT)
    assert pa.is_provider_account_disabled(ACCOUNT)


def test_unreadable_latch_store_and_env_latch_fail_closed(acct, monkeypatch):
    acct.write({ACCOUNT: acct.cfg()})
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS", "account:corp-alpha")
    assert pa.is_provider_account_disabled(ACCOUNT)
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDER_ACCOUNTS")
    (acct.state / "disabled_provider_accounts.json").write_text("{broken", encoding="utf-8")
    assert pa.is_provider_account_disabled(ACCOUNT)


def test_config_disabled_account_stays_disabled(acct):
    acct.write({ACCOUNT: acct.cfg(disabled=True)})
    pa.set_provider_account_disabled(ACCOUNT, False)
    assert pa.is_provider_account_disabled(ACCOUNT)
    assert json.loads(pa.sync_account_spawner_latch(pa.get_provider_account(ACCOUNT)).read_text()) == {
        "disabled_providers": ["antigravity"],
    }


# ── (5) per-account fail-closed egress ───────────────────────────────────────


@pytest.mark.asyncio
async def test_account_egress_requires_its_own_proxy_even_with_datacenter_override(acct, monkeypatch):
    acct.personal_disabled()
    acct.write({ACCOUNT: acct.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    # A provider-wide proxy must never stand in for the account's own.
    monkeypatch.setenv("ANTIGRAVITY_PROXY_URL", "http://127.0.0.1:18081")
    probe = AsyncMock(return_value=_identity())
    monkeypatch.setattr(ps, "_probe_proxy_egress_identity", probe)
    with pytest.raises(ps.EgressSafetyError, match="residential proxy"):
        await ps.verify_provider_egress("antigravity", enforce_in_tests=True, account_id=ACCOUNT)
    with pytest.raises(ps.EgressSafetyError, match="residential proxy"):
        await ps.verify_provider_egress("antigravity", account_id=ACCOUNT)
    monkeypatch.delenv("ANTIGRAVITY_PROXY_URL")
    personal = await ps.verify_provider_egress("antigravity", enforce_in_tests=True)
    assert personal["mode"] == "datacenter_override"
    probe.assert_not_called()


@pytest.mark.asyncio
async def test_account_egress_fail_closed_matrix(acct, monkeypatch):
    acct.write({ACCOUNT: acct.cfg(), CLAUDE_ACCOUNT: acct.claude_cfg()})
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    kwargs = {"enforce_in_tests": True, "account_id": ACCOUNT}

    closed = f"http://127.0.0.1:{_closed_port()}"
    acct.write({ACCOUNT: acct.cfg(proxy_url=closed), CLAUDE_ACCOUNT: acct.claude_cfg()})
    with pytest.raises(ps.EgressSafetyError, match="unreachable"):
        await ps.verify_provider_egress("antigravity", **kwargs)

    with _listener() as port:
        proxy = f"http://127.0.0.1:{port}"
        acct.write({ACCOUNT: acct.cfg(proxy_url=proxy), CLAUDE_ACCOUNT: acct.claude_cfg()})
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(
            return_value=_identity("DE", asn=51167, org="Contabo GmbH", hosting=True),
        ))
        with pytest.raises(ps.EgressSafetyError, match="AS51167"):
            await ps.verify_provider_egress("antigravity", proxy_url=proxy, **kwargs)

    with _listener() as port:
        proxy = f"http://127.0.0.1:{port}"
        acct.write({
            ACCOUNT: acct.cfg(proxy_url=proxy),
            OTHER: acct.cfg(OTHER, proxy_url=proxy, expected_country="DE"),
            CLAUDE_ACCOUNT: acct.claude_cfg(),
        })
        ps.reset_provider_safety_state_for_tests()
        probe = AsyncMock(return_value=_identity("DE"))
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", probe)
        with pytest.raises(ps.EgressSafetyError, match="does not match expected_country 'NL'"):
            await ps.verify_provider_egress("antigravity", proxy_url=proxy, **kwargs)
        # A caller pin adds to the account's pin; it can never replace or drop it.
        for caller_pin in ("DE", ""):
            with pytest.raises(ps.EgressSafetyError, match="does not match expected_country 'NL'"):
                await ps.verify_provider_egress("antigravity", expected_country=caller_pin, **kwargs)
        ok = await ps.verify_provider_egress(
            "antigravity", proxy_url=proxy, enforce_in_tests=True, account_id=OTHER,
        )
        assert ok["account_id"] == OTHER and ok["country"] == "DE" and ok["expected_country"] == "DE"
        with pytest.raises(ps.EgressSafetyError, match="does not match expected_country 'NL'"):
            await ps.verify_provider_egress(
                "antigravity", expected_country="NL", enforce_in_tests=True, account_id=OTHER,
            )
        assert probe.await_count == 1  # identity cached per proxy, pin checked per call
        assert "account_id" not in ps._egress_cache[proxy]["result"]
        # An explicit proxy_url is an assertion about the launched CLI: it must be the
        # account's own proxy, never a substitute for it.
        with pytest.raises(ps.EgressSafetyError, match="does not match the account's own proxy"):
            await ps.verify_provider_egress("antigravity", proxy_url="http://127.0.0.1:18089", **kwargs)

    with pytest.raises(ps.EgressSafetyError, match="antigravity account"):
        await ps.verify_provider_egress("claude", account_id=ACCOUNT, enforce_in_tests=True)
    with pytest.raises(ps.ProviderDisabledError):
        await ps.verify_provider_egress("antigravity", account_id="corp-zeta", enforce_in_tests=True)
    pa.set_provider_account_disabled(ACCOUNT, True)
    with pytest.raises(ps.ProviderDisabledError):
        await ps.verify_provider_egress("antigravity", account_id=ACCOUNT)
    # A Claude account passed as account_id follows the #V-1448 profile path.
    ok = await ps.verify_provider_egress("claude", account_id=CLAUDE_ACCOUNT)
    assert ok["profile_id"] == CLAUDE_ACCOUNT and ok["mode"] == "pytest_bypass"


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["account_id", "profile_id"])
async def test_claude_account_egress_enforces_own_policy_without_caller_kwargs(acct, monkeypatch, via):
    """P1 regression: a bare Claude account call must not fall back to provider-wide policy."""
    acct.personal_disabled()
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    call = {"enforce_in_tests": True, via: CLAUDE_ACCOUNT}
    with _listener() as own_port, _listener() as decoy_port:
        own = f"http://127.0.0.1:{own_port}"
        decoy = f"http://127.0.0.1:{decoy_port}"
        # Provider-wide proxies point elsewhere; they must never stand in for the account's.
        monkeypatch.setenv("CLAUDE_PROXY_URL", decoy)
        monkeypatch.setenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", decoy)
        acct.write({CLAUDE_ACCOUNT: acct.claude_cfg(proxy_url=own, expected_country="NL")})

        # Uses ONLY the account's bound proxy.
        ps.reset_provider_safety_state_for_tests()
        probe = AsyncMock(return_value=_identity("NL"))
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", probe)
        ok = await ps.verify_provider_egress("claude", **call)
        assert ok["profile_id"] == CLAUDE_ACCOUNT and ok["expected_country"] == "NL"
        assert ok.get("mode") != "datacenter_override"
        assert [c.args[0] for c in probe.await_args_list] == [own]

        # Enforces the account's expected_country, which callers cannot drop.
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity("DE")))
        for extra in ({}, {"expected_country": ""}, {"expected_country": "DE"}):
            with pytest.raises(ps.EgressSafetyError, match="does not match expected_country 'NL'"):
                await ps.verify_provider_egress("claude", **call, **extra)

        # A datacenter exit fails closed even with ALLOW_DATACENTER_OAUTH_EGRESS=1.
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(
            return_value=_identity("NL", asn=51167, org="Contabo GmbH", hosting=True),
        ))
        with pytest.raises(ps.EgressSafetyError, match="AS51167"):
            await ps.verify_provider_egress("claude", **call)

        # Missing own proxy fails closed: no provider-wide fallback, no datacenter override,
        # and a caller cannot waive the account's residential requirement.
        acct.write({CLAUDE_ACCOUNT: acct.claude_cfg(
            proxy_url="", proxy_env="CORP_GAMMA_PROXY_URL", expected_country="NL",
        )})
        monkeypatch.delenv("CORP_GAMMA_PROXY_URL", raising=False)
        missing = AsyncMock(return_value=_identity("NL"))
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", missing)
        for extra in ({}, {"require_residential_proxy": False}):
            with pytest.raises(ps.EgressSafetyError, match="residential proxy required"):
                await ps.verify_provider_egress("claude", **call, **extra)
        # A foreign explicit proxy cannot substitute for the missing own proxy either.
        with pytest.raises(ps.EgressSafetyError, match="does not match the account's own proxy"):
            await ps.verify_provider_egress("claude", proxy_url=decoy, **call)
        missing.assert_not_called()

        # The unforced pytest path applies the same floor.
        with pytest.raises(ps.EgressSafetyError, match="residential proxy required"):
            await ps.verify_provider_egress("claude", **{via: CLAUDE_ACCOUNT})

    # Personal Claude still honors the operator override (contrast).
    acct.personal_disabled()
    monkeypatch.delenv("CLAUDE_PROXY_URL")
    monkeypatch.delenv("ORCHESTRA_RESIDENTIAL_PROXY_URL")
    personal = await ps.verify_provider_egress("claude", enforce_in_tests=True)
    assert personal["mode"] == "datacenter_override"


@pytest.mark.asyncio
async def test_unknown_claude_profile_egress_fails_closed(acct):
    acct.write({})
    with pytest.raises(ps.ProviderDisabledError):
        await ps.verify_provider_egress("claude", profile_id="corp-zeta", enforce_in_tests=True)
    with pytest.raises(ps.ProviderDisabledError):
        await ps.verify_provider_egress("claude", account_id="corp-zeta", enforce_in_tests=True)


def test_isolated_env_is_minimal_pinned_and_secret_free(acct):
    acct.write({ACCOUNT: acct.cfg(env_overrides={"TZ": "Europe/Amsterdam"})})
    account = pa.get_provider_account(ACCOUNT)
    base = {"PATH": "/usr/bin:/bin", "USER": "svc", "HOME": str(acct.home), **LEAKS}
    env = ps.build_isolated_antigravity_env(account, base_env=base, runtime_env={"BASH_ENV": "/x/clean.sh"})
    home = acct.auth_home().resolve()
    assert env["HOME"] == str(home) and env["GEMINI_HOME"] == str(home / ".gemini")
    for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        assert Path(env[var]).is_relative_to(home), var
    for var in (*ps.PROXY_ENV_VARS, "ANTIGRAVITY_PROXY_URL"):
        assert env[var] == "http://127.0.0.1:18080", var
    assert set(env["NO_PROXY"].split(",")) >= {"localhost", "127.0.0.1", "::1"}
    assert env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] == str(_account_latch(acct))
    assert env["ALLOW_DATACENTER_OAUTH_EGRESS"] == "0" and env["AGY_ALLOW_WHEN_DISABLED"] == "0"
    assert env["TZ"] == "Europe/Amsterdam" and env["BASH_ENV"] == "/x/clean.sh"
    for key, value in LEAKS.items():
        if key not in {"HTTPS_PROXY", "ALL_PROXY", "ANTIGRAVITY_PROXY_URL", "XDG_CONFIG_HOME"}:
            assert key not in env, key
        assert value not in env.values(), key
    assert str(acct.personal_agy) not in json.dumps(env) and str(acct.home / ".gemini") not in json.dumps(env)

    acct.write({ACCOUNT: acct.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    with pytest.raises(ps.EgressSafetyError, match="residential proxy is required"):
        ps.build_isolated_antigravity_env(pa.get_provider_account(ACCOUNT), base_env={"PATH": "/bin"})
    env = ps.build_isolated_antigravity_env(
        pa.get_provider_account(ACCOUNT),
        base_env={"PATH": "/bin", "CORP_ALPHA_PROXY_URL": "http://127.0.0.1:18082"},
    )
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:18082" and "CORP_ALPHA_PROXY_URL" not in env


def test_account_cli_environment_writes_clean_bash_hook_without_operator_file(acct, monkeypatch):
    acct.write({ACCOUNT: acct.cfg()})
    monkeypatch.setattr(agy, "ANTIGRAVITY_BASH_ENV", str(acct.root / "missing-bash-env.sh"))
    monkeypatch.setattr(agy, "ANTIGRAVITY_CLEAN_SHELL", str(acct.root / "missing-shell"))
    env = agy.account_cli_environment(pa.get_provider_account(ACCOUNT))
    hook = Path(env["BASH_ENV"])
    assert hook.is_relative_to(acct.auth_home().resolve())
    text = hook.read_text()
    assert "ANTIGRAVITY_PROXY_URL" in text and "HTTPS_PROXY" in text and "BASH_ENV" in text
    assert stat.S_IMODE(hook.stat().st_mode) == 0o600
    assert env["SHELL"] == "/bin/bash"


# ── (6) runtime: no external mux, own home, own state ────────────────────────


@pytest.mark.asyncio
async def test_backend_never_uses_external_mux_even_when_enabled(acct, monkeypatch, tmp_path):
    from app import acp_mux_policy

    acct.write({ACCOUNT: acct.cfg()})
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")

    def no_mux(*_args, **_kwargs):
        raise AssertionError("isolated accounts must never touch the shared ACP mux")

    monkeypatch.setattr(agy, "AcpMuxClient", no_mux)
    assert acp_mux_policy.use_external_mux_for_model(ACCOUNT_MEDIUM) is False
    assert acp_mux_policy.use_external_mux_for_model(PERSONAL) is True
    home = acct.auth_home().resolve()
    assert acp_mux_policy.mux_home_for_session({"model": ACCOUNT_MEDIUM}) == home

    backend = agy.AntigravityBackend(_context(ACCOUNT_MEDIUM, tmp_path))
    try:
        assert (backend.home, backend.model, backend._account_id) == (home, MEDIUM, ACCOUNT)
        await backend.connect()
        assert backend._mux is None and backend._owner.home == home
        assert backend._owner.account_id == ACCOUNT
        assert await backend.reattach({"session_id": "x", "turn_ref": "y"}) == {
            "reattached": False, "status": "isolated_account_no_mux",
        }
        # The account home can never be re-owned as a personal or relay profile.
        with pytest.raises(acp.AcpError, match="isolated accounts"):
            acp.get_profile(home)
    finally:
        await acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_removed_account_never_falls_back_to_personal_home(acct, tmp_path):
    from app import acp_mux_policy

    acct.write({})
    with pytest.raises(ValueError):
        acp_mux_policy.mux_home_for_session({"model": ACCOUNT_MEDIUM})
    with pytest.raises(ValueError):
        agy.AntigravityBackend(_context(ACCOUNT_MEDIUM, tmp_path))


@pytest.mark.asyncio
async def test_backend_retarget_stays_inside_account(acct, tmp_path):
    acct.write({ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER)})
    backend = agy.AntigravityBackend(_context(ACCOUNT_MEDIUM, tmp_path))
    await backend.retarget_model(ACCOUNT_HIGH)
    assert backend.model == HIGH and backend._catalog_model == ACCOUNT_HIGH
    for target in (OTHER_MEDIUM, PERSONAL):
        with pytest.raises(acp.AcpSessionError, match="another account"):
            await backend.retarget_model(target)
    assert backend.model == HIGH


@pytest.mark.asyncio
async def test_readiness_uses_account_state_only(acct, tmp_path):
    from app.runtime_registry import RuntimeReadinessContext

    acct.write({ACCOUNT: acct.cfg()})
    ctx = RuntimeReadinessContext(model=ACCOUNT_MEDIUM, profile="")
    ready = await agy.antigravity_readiness(ctx)
    assert "provider is disabled" not in ready.reason and ready.credentials_ready is False
    assert "Isolated Antigravity account" in ready.reason
    pa.set_provider_account_disabled(ACCOUNT, True)
    ready = await agy.antigravity_readiness(ctx)
    assert ready.catalog_ready is False and "corp-alpha" in ready.reason


def test_interactive_only_policy_covers_accounts(acct):
    acct.write({ACCOUNT: acct.cfg()})
    assert acp.is_consumer_model(ACCOUNT_MEDIUM)
    acp.ensure_interactive_input(ACCOUNT_MEDIUM, USER)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(ACCOUNT_MEDIUM, MessageProvenance("system", ("scheduler",)))


@pytest.mark.asyncio
async def test_account_turn_runs_in_process_with_isolated_env_latch_and_egress(acct, monkeypatch, tmp_path):
    """End to end over real stdio with the credential-free fake ACP peer."""
    carbon = "gemini-4-carbon-medium"  # advertised by the fake peer
    acct.write({ACCOUNT: acct.cfg(models=[{"underlying": carbon}])})
    home = pa.ensure_account_auth_home(pa.get_provider_account(ACCOUNT))
    for rel, content in {
        ".gemini/antigravity-acp/settings.json": {"useG1Credits": False},
        ".gemini/config/config.json": {"userSettings": {"useAiCredits": False}},
    }.items():
        (home / rel).write_text(json.dumps(content), encoding="utf-8")
    trace_file = tmp_path / "trace.jsonl"
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setattr(agy, "AcpMuxClient", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("mux")))
    monkeypatch.setattr(agy, "ANTIGRAVITY_BIN", str(FAKE_AGY))
    monkeypatch.setattr(agy, "_has_cached_credentials", lambda path: Path(path).resolve() == home)
    for name in ("LEAK_PROBE_TOKEN", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.setenv(name, "synthetic-leak")
    real_env = agy.account_cli_environment
    envs: list[dict] = []

    def traced_env(account, **kwargs):
        env = real_env(account, **kwargs)
        envs.append(dict(env))
        return {**env, "AGY_MOCK_TRACE": str(trace_file)}

    monkeypatch.setattr(agy, "account_cli_environment", traced_env)
    egress_calls: list[tuple[str, dict]] = []
    real_verify = ps.verify_provider_egress

    async def spy_verify(provider, **kwargs):
        egress_calls.append((provider, kwargs))
        return await real_verify(provider, **kwargs)

    monkeypatch.setattr(ps, "verify_provider_egress", spy_verify)
    activity: list[str] = []
    monkeypatch.setattr(ps, "record_provider_activity", activity.append)
    # Personal Antigravity is latched AND in quota cooldown: the account still runs.
    ps.trip_antigravity_cooldown("Individual quota reached, resets in 2h")

    backend = agy.AntigravityBackend(_context(f"{ACCOUNT}/{carbon}", tmp_path))
    try:
        await backend.send(InjectedMessage("hello", USER, "synthetic-event"))
        events = [event async for event in backend.events()]
        await backend._task
        end = next(e for e in events if e.type == "turn_end")
        assert end.metadata["ok"] is True, [e.content for e in events if e.type == "error"]

        trace = [json.loads(row) for row in trace_file.read_text().splitlines()]
        spawn = next(row for row in trace if row["method"] == "spawn")
        assert spawn["home"] == str(home)
        assert spawn["argv"][spawn["argv"].index("--gemini-dir") + 1] == str(home / ".gemini")
        env = envs[0]
        assert env["HOME"] == str(home) and env["HTTPS_PROXY"] == "http://127.0.0.1:18080"
        assert env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] == str(_account_latch(acct))
        assert "LEAK_PROBE_TOKEN" not in env and "TELEGRAM_BOT_TOKEN" not in env
        assert json.loads(_account_latch(acct).read_text()) == {"disabled_providers": []}
        assert egress_calls and all(
            provider == "antigravity" and kwargs.get("account_id") == ACCOUNT for provider, kwargs in egress_calls
        )
        assert activity == []  # never personal-subscription activity

        # The account's own cooldown blocks it; the personal one never did.
        ps.trip_antigravity_cooldown("Individual quota reached, resets in 1h", account_id=ACCOUNT)
        with pytest.raises(acp.AcpSessionError, match=r"\[corp-alpha\]"):
            await backend.send(InjectedMessage("again", USER, "synthetic-event-2"))
    finally:
        await acp.shutdown_profiles()


@pytest.mark.asyncio
async def test_account_spawn_refuses_when_account_latched(acct, monkeypatch, tmp_path):
    acct.write({ACCOUNT: acct.cfg()})
    pa.set_provider_account_disabled(ACCOUNT, True)
    home = acct.auth_home().resolve()
    owner = acp.get_profile(home, account_id=ACCOUNT)
    try:
        with pytest.raises(acp.AcpError, match="disabled"):
            await owner.start()
        assert owner.process is None
    finally:
        await acp.shutdown_profiles()


# ── (7) session boundary, cooldown and quota isolation ───────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new", "fresh"), [
    (PERSONAL, ACCOUNT_MEDIUM, True),
    (ACCOUNT_MEDIUM, PERSONAL, True),
    (ACCOUNT_MEDIUM, OTHER_MEDIUM, True),
    (ACCOUNT_MEDIUM, ACCOUNT_HIGH, False),
])
async def test_session_account_boundary_forces_fresh_runtime(acct, monkeypatch, tmp_path, old, new, fresh):
    from app.session import AgentSession

    acct.write({ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER)})
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    session = AgentSession(id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
                           model=old, session_id="native-id", backend_type="antigravity")
    switch = AsyncMock(return_value={"ok": True, "path": "fresh"})
    in_place = AsyncMock(return_value={"ok": True, "path": "in_place"})
    monkeypatch.setattr(session, "_change_runtime_chat_locked", switch)
    monkeypatch.setattr(session, "_change_model_in_place_locked", in_place)
    result = await session._change_model_locked(new)
    assert result["path"] == ("fresh" if fresh else "in_place")


def test_cooldowns_are_per_account(acct):
    acct.write({ACCOUNT: acct.cfg(), OTHER: acct.cfg(OTHER)})
    info = ps.trip_antigravity_cooldown("Individual quota reached, resets in 2h", account_id=ACCOUNT)
    assert "[corp-alpha]" in info["message"]
    assert ps.get_antigravity_cooldown(account_id=ACCOUNT) is not None
    assert ps.get_antigravity_cooldown(account_id=OTHER) is None
    assert ps.get_antigravity_cooldown() is None
    ps.trip_antigravity_cooldown("Individual quota reached, resets in 3h")
    ps.clear_antigravity_cooldown(account_id=ACCOUNT)
    assert ps.get_antigravity_cooldown(account_id=ACCOUNT) is None
    assert ps.get_antigravity_cooldown() is not None
    ps.clear_antigravity_cooldown()


@pytest.mark.asyncio
async def test_account_models_never_use_personal_quota_bucket(acct):
    acct.write({ACCOUNT: acct.cfg()})
    now = time.time()
    exhausted = {"antigravity_gemini": {"label": "Gemini", "windows": [{
        "id": "five_hour", "window_minutes": 300, "utilization": 100.0,
        "resets_at": datetime.fromtimestamp(now + 3600, timezone.utc).isoformat(),
    }]}}
    assert quota_gate._model_target(ACCOUNT) == (ACCOUNT_MEDIUM, None, "antigravity")
    assert quota_gate.quota_bucket_for_model(ACCOUNT_MEDIUM) is None
    for alias, level in (("agy-sonnet", "medium"), ("agy-sonnet-high", "high")):
        assert models.resolve_model(alias) == f"antigravity/claude-sonnet-5-5-{level}"
        assert quota_gate.quota_bucket_for_model(alias) == "antigravity_3p"
    decision = quota_gate.evaluate_worker_admission(
        ACCOUNT_MEDIUM, exhausted, {"antigravity_gemini": now}, now=now,
    )
    assert decision.state == "not_applicable" and decision.gated is False

    ps.trip_antigravity_cooldown("Individual quota reached, resets in 2h")
    assert quota_gate.evaluate_worker_admission(ACCOUNT_MEDIUM, {}, {}, now=now).state == "not_applicable"
    personal = quota_gate.evaluate_worker_admission(PERSONAL, {}, {}, now=now)
    assert personal.reason_key == "antigravity_cooldown"
    ps.clear_antigravity_cooldown()

    ps.trip_antigravity_cooldown("Individual quota reached, resets in 2h", account_id=ACCOUNT)
    blocked = quota_gate.evaluate_worker_admission(ACCOUNT_MEDIUM, {}, {}, now=now)
    assert blocked.state == "blocked" and blocked.provider == "account:corp-alpha"
    assert quota_gate.evaluate_worker_admission(PERSONAL, {}, {}, now=now).reason_key != "antigravity_cooldown"
    ps.clear_antigravity_cooldown(account_id=ACCOUNT)

    loader = AsyncMock(side_effect=AssertionError("personal quota must not be read"))
    real = await _REAL_GET_WORKER_ADMISSION(ACCOUNT_MEDIUM, observation_loader=loader)
    assert real.state == "not_applicable"
    loader.assert_not_called()

    from app import session_turns

    assert session_turns._cached_quota_snapshot("antigravity", ACCOUNT_MEDIUM) == \
        session_turns._unknown_quota_snapshot()


def test_account_sessions_are_not_personal_activity(acct, monkeypatch):
    from app.deps import manager

    acct.write({ACCOUNT: acct.cfg()})
    running = SimpleNamespace(status=SimpleNamespace(value="running"), model=ACCOUNT_MEDIUM)
    monkeypatch.setattr(manager, "sessions", {"w": running})
    ps.reset_provider_safety_state_for_tests()
    assert ps.has_recent_provider_activity("antigravity") is False

    # Positive control: the registry scan is live, so a running personal session counts.
    personal = SimpleNamespace(status=SimpleNamespace(value="running"), model=PERSONAL)
    monkeypatch.setattr(manager, "sessions", {"w": running, "p": personal})
    assert ps.has_recent_provider_activity("antigravity") is True


# ── (8) operator script ──────────────────────────────────────────────────────


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "gemini_profile_login_under_test", REPO_ROOT / "scripts" / "gemini_profile_login.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(capsys, *argv) -> tuple[int, dict]:
    code = _load_script().main(list(argv))
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1])


def _fake_agy(root: Path, *, login_rc: int = 0, write_token: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    cli = root / "agy"
    cli.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"root = Path({str(root)!r})\n"
        "with (root / 'calls.jsonl').open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}) + '\\n')\n"
        f"if {write_token!r} and '--login' in sys.argv:\n"
        "    gemini = Path(sys.argv[sys.argv.index('--gemini-dir') + 1])\n"
        "    token = gemini / 'antigravity-acp' / 'antigravity-oauth-token'\n"
        "    token.write_text('synthetic-token')\n"
        "    token.chmod(0o600)\n"
        f"sys.exit({login_rc})\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    return cli


def _calls(root: Path) -> list[dict]:
    path = root / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def ready_proxy(acct, monkeypatch):
    with _listener() as port:
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity()))
        yield f"http://127.0.0.1:{port}"


def test_script_list_is_sanitized(acct, capsys):
    acct.write({
        ACCOUNT: acct.cfg(proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:18080"),
        OTHER: acct.cfg(OTHER, auth_home=str(acct.personal_agy)),
        CLAUDE_ACCOUNT: acct.claude_cfg(),
    })
    code, payload = _run_script(capsys, "list")
    assert code == 2 and payload["ok"] is False
    assert [a["account"] for a in payload["accounts"]] == [ACCOUNT]
    assert payload["accounts"][0]["use_external_mux"] is False
    assert PROXY_SECRET not in json.dumps(payload) and len(payload["errors"]) == 1


def test_script_preflight_fail_closed_matrix(acct, capsys, monkeypatch):
    code, payload = _run_script(capsys, "preflight", "--account", "corp-zeta", "--env-file", "")
    assert (code, payload["stage"]) == (2, "config")
    code, payload = _run_script(capsys, "preflight", "--account", "antigravity", "--env-file", "")
    assert (code, payload["stage"]) == (2, "config")
    acct.write({CLAUDE_ACCOUNT: acct.claude_cfg()})
    code, payload = _run_script(capsys, "preflight", "--account", CLAUDE_ACCOUNT, "--env-file", "")
    assert code == 2 and "not antigravity" in payload["error"]

    acct.write({ACCOUNT: acct.cfg(disabled=True)})
    code, payload = _run_script(capsys, "preflight", "--account", ACCOUNT, "--env-file", "")
    assert (code, payload["stage"]) == (3, "latch")

    acct.write({ACCOUNT: acct.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    code, payload = _run_script(capsys, "preflight", "--account", ACCOUNT, "--env-file", "")
    assert (code, payload["stage"]) == (4, "proxy")

    acct.write({ACCOUNT: acct.cfg(proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:{_closed_port()}")})
    code, payload = _run_script(capsys, "preflight", "--account", ACCOUNT, "--env-file", "")
    assert (code, payload["stage"]) == (4, "egress") and "unreachable" in payload["error"]
    assert PROXY_SECRET not in json.dumps(payload)


def test_script_preflight_success_prepares_home_settings_and_latch(acct, capsys, monkeypatch, ready_proxy):
    acct.write({ACCOUNT: acct.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    env_file = acct.root / "service.env"
    env_file.write_text(
        f"CORP_ALPHA_PROXY_URL={ready_proxy}\nTELEGRAM_BOT_TOKEN=synthetic-telegram-leak\n", encoding="utf-8",
    )
    code, payload = _run_script(capsys, "preflight", "--account", ACCOUNT, "--env-file", str(env_file))
    assert code == 0 and payload["ok"] is True, payload
    assert payload["auth_home"]["mode"] == "0700" and payload["egress"]["country"] == "NL"
    assert payload["proxy"]["source"] == "env:CORP_ALPHA_PROXY_URL"
    home = acct.auth_home().resolve()
    assert json.loads((home / ".gemini/antigravity-acp/settings.json").read_text())["useG1Credits"] is False
    config = json.loads((home / ".gemini/config/config.json").read_text())
    assert config["userSettings"]["useAiCredits"] is False
    assert json.loads(_account_latch(acct).read_text()) == {"disabled_providers": []}
    assert "TELEGRAM_BOT_TOKEN" not in os.environ
    assert "synthetic-telegram-leak" not in json.dumps(payload)


def test_script_status_reports_login_presence_only(acct, capsys, ready_proxy):
    acct.write({ACCOUNT: acct.cfg(proxy_url=ready_proxy)})
    code, payload = _run_script(capsys, "status", "--account", ACCOUNT, "--env-file", "")
    assert code == 5 and payload["logged_in"] is False and "not logged in" in payload["error"]
    token = acct.auth_home().resolve() / ".gemini/antigravity-acp/antigravity-oauth-token"
    token.write_text("tok-content-4f2", encoding="utf-8")
    token.chmod(0o600)
    code, payload = _run_script(capsys, "status", "--account", ACCOUNT, "--env-file", "")
    assert code == 0 and payload["ok"] is True and payload["logged_in"] is True
    assert "tok-content-4f2" not in json.dumps(payload)


def test_script_login_runs_agy_in_isolated_env_then_verifies(acct, capsys, monkeypatch, ready_proxy):
    acct.write({ACCOUNT: acct.cfg(proxy_url=ready_proxy)})
    for key, value in LEAKS.items():
        monkeypatch.setenv(key, value)
    cli_root = acct.root / "fake-agy"
    cli = _fake_agy(cli_root)
    code, payload = _run_script(capsys, "login", "--account", ACCOUNT, "--env-file", "", "--agy-bin", str(cli))
    assert code == 0 and payload["ok"] is True and payload["logged_in"] is True, payload
    assert payload["via_ipc_launcher"] is False
    [call] = _calls(cli_root)
    home = acct.auth_home().resolve()
    assert call["argv"] == [
        "acp", "--login", "--disable-telemetry", "--gemini-dir", str(home / ".gemini"),
        "--app-data-dir", "antigravity-acp",
    ]
    env = call["env"]
    assert call["cwd"] == str(home) and env["HOME"] == str(home)
    assert env["XDG_CONFIG_HOME"] == str(home / ".config")
    for var in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "GRPC_PROXY", "ANTIGRAVITY_PROXY_URL"):
        assert env[var] == ready_proxy, var
    assert env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] == str(_account_latch(acct))
    for key, value in LEAKS.items():
        assert value not in env.values(), key
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "TELEGRAM_BOT_TOKEN", "INTERNAL_TOKEN", "LD_PRELOAD"):
        assert key not in env
    assert str(acct.personal_agy) not in json.dumps(env)


def test_script_login_never_reaches_cli_when_preflight_fails_or_busy(acct, capsys, monkeypatch, ready_proxy):
    import fcntl

    cli_root = acct.root / "fake-agy"
    cli = _fake_agy(cli_root)
    acct.write({ACCOUNT: acct.cfg(proxy_url=ready_proxy)})
    pa.set_provider_account_disabled(ACCOUNT, True)
    code, payload = _run_script(capsys, "login", "--account", ACCOUNT, "--env-file", "", "--agy-bin", str(cli))
    assert (code, payload["stage"]) == (3, "latch")
    pa.set_provider_account_disabled(ACCOUNT, False)

    acct.write({ACCOUNT: acct.cfg(proxy_url=f"http://127.0.0.1:{_closed_port()}")})
    code, payload = _run_script(capsys, "login", "--account", ACCOUNT, "--env-file", "", "--agy-bin", str(cli))
    assert (code, payload["stage"]) == (4, "egress")

    acct.write({ACCOUNT: acct.cfg(proxy_url=ready_proxy)})
    home = pa.ensure_account_auth_home(pa.get_provider_account(ACCOUNT))
    fd = os.open(home / ".orchestra-acp.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        code, payload = _run_script(capsys, "login", "--account", ACCOUNT, "--env-file", "", "--agy-bin", str(cli))
    finally:
        os.close(fd)
    assert (code, payload["stage"]) == (5, "busy")
    assert _calls(cli_root) == []


def test_script_subprocess_entrypoint(acct):
    acct.write({ACCOUNT: acct.cfg()})
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "gemini_profile_login.py"), "list"],
        capture_output=True, text=True, timeout=120, cwd=REPO_ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1])["accounts"][0]["account"] == ACCOUNT
    assert os.access(REPO_ROOT / "scripts" / "gemini_profile_login.py", os.X_OK)


# ── (9) dashboard ────────────────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_app_js_parses():
    subprocess.run(["node", "--check", str(REPO_ROOT / "app/static/js/app.js")], check=True, timeout=60)


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_dashboard_groups_account_models_and_respects_scope_pins():
    source = (REPO_ROOT / "app/static/js/app.js").read_text()
    visibility = source[source.index("function _isModelChoiceHidden("):source.index("\nconst _MODEL_PICKER_GROUPS")]
    renderer = source[source.index("function _renderModels(data) {"):source.index("\nasync function _loadModelsNow()")]
    script = r'''
let _MODELS = [], _modelsLoaded = false, _disabledProviders = [];
class El { constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.label = ''; this._value = ''; }
  appendChild(child) { this.children.push(child); }
  addEventListener() {}
  set innerHTML(v) { this.children = []; }
  get value() { return this._value; } set value(v) { this._value = v; } }
const select = new El('select');
const cwd = {value: ''};
const $ = selector => selector === '#orch-cwd' ? cwd : select;
const document = {createElement: tag => new El(tag)};
const _updateProxyStatus = () => {};
''' + visibility + renderer + r'''
const data = {
  models: [
    {id: 'antigravity/gemini-4-neon-medium', name: 'Neon', runtime: 'antigravity'},
    {id: 'hub-gemini-4-neon', name: 'Hub Neon', runtime: 'hub'},
    {id: 'corp-alpha/gemini-4-neon-medium', name: 'Alpha Neon', runtime: 'antigravity',
     account_id: 'corp-alpha', account_display_name: 'Corp Alpha', account_badge: 'ALPHA', allowed_scopes: []},
    {id: 'corp-beta/gemini-4-neon-medium', name: 'Beta Neon', runtime: 'antigravity',
     account_id: 'corp-beta', account_display_name: 'Corp Beta', account_badge: 'BETA', allowed_scopes: ['/proj/beta']},
  ],
  scope_policies: {'/proj/alpha': {allowed_accounts: ['corp-alpha'], deny_personal: true, deny_hub: true, locked: false},
                   '/proj/locked': {allowed_accounts: [], deny_personal: true, deny_hub: true, locked: true}},
};
const shape = () => select.children.map(c => c.tag === 'optgroup'
  ? {group: c.label, options: c.children.map(o => o.value)} : c.value);
cwd.value = '/proj/alpha/sub'; _renderModels(data); const pinned = shape();
cwd.value = '/proj/other'; _refreshOrchModelChoices(); const open = shape();
cwd.value = '/proj/beta'; _refreshOrchModelChoices(); const beta = shape();
cwd.value = '/proj/locked'; _refreshOrchModelChoices(); const locked = shape();
const groups = _modelAccountGroups(data.models).map(g => [g[0], g[1].length, g[2]]);
console.log(JSON.stringify({pinned, open, beta, locked, groups}));
'''
    result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=30)
    assert json.loads(result.stdout) == {
        "pinned": [{"group": "Corp Alpha · ALPHA", "options": ["corp-alpha/gemini-4-neon-medium"]}],
        "open": ["antigravity/gemini-4-neon-medium", "hub-gemini-4-neon",
                 {"group": "Corp Alpha · ALPHA", "options": ["corp-alpha/gemini-4-neon-medium"]}],
        "beta": ["antigravity/gemini-4-neon-medium", "hub-gemini-4-neon",
                 {"group": "Corp Alpha · ALPHA", "options": ["corp-alpha/gemini-4-neon-medium"]},
                 {"group": "Corp Beta · BETA", "options": ["corp-beta/gemini-4-neon-medium"]}],
        "locked": [],
        "groups": [["Corp Alpha · ALPHA", 1, "corp-alpha"], ["Corp Beta · BETA", 1, "corp-beta"]],
    }


# ── (10) hygiene ─────────────────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_operator_account_state_is_gitignored_and_untracked():
    paths = (
        "data/provider_accounts.json", "data/disabled_provider_accounts.json",
        "data/account-latches/corp-alpha.json",
    )
    for rel in paths:
        ignored = subprocess.run(["git", "check-ignore", "-q", rel], cwd=REPO_ROOT, check=False)
        assert ignored.returncode == 0, rel
    tracked = subprocess.run(["git", "ls-files", "--", *paths], cwd=REPO_ROOT,
                             capture_output=True, text=True, check=True)
    assert tracked.stdout.strip() == ""
