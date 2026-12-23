"""Contract tests: config-driven isolated Claude profiles with fail-closed egress.

Fixtures are synthetic only (`corp-alpha`, `user@example.invalid`, the
`00000000-0000-4000-8000-000000000001` UUID, loopback proxies). No real
organization, domain, e-mail, org id or credential belongs in this file.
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
from unittest.mock import AsyncMock, Mock

import pytest
from claude_agent_sdk import ResultMessage

from app import claude_profiles as cp
from app import models
from app import provider_safety as ps
from app import quota_gate

REPO_ROOT = Path(__file__).resolve().parent.parent

PROFILE = "corp-alpha"
OTHER = "corp-beta"
ORG_ID = "00000000-0000-4000-8000-000000000001"
OTHER_ORG_ID = "00000000-0000-4000-8000-000000000002"
EMAIL = "user@example.invalid"
OPUS = "claude-opus-5-6[1m]"
SONNET = "claude-sonnet-5-6[1m]"
PROFILE_OPUS = f"{PROFILE}/{OPUS}"
PROFILE_SONNET = f"{PROFILE}/{SONNET}"
OTHER_OPUS = f"{OTHER}/{OPUS}"
PERSONAL = OPUS
BAN_TEXT = "403 Forbidden: Your account has been disabled for violation of Terms of Service"
PROXY_SECRET = "pw-synthetic-9f3"
LEAKS = {
    "ANTHROPIC_API_KEY": "sk-ant-synthetic-leak",
    "ANTHROPIC_AUTH_TOKEN": "synthetic-auth-leak",
    "ANTHROPIC_BASE_URL": "https://attacker.invalid",
    "ORCHESTRA_CLAUDE_CREDIT_API_KEY": "synthetic-credit-leak",
    "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-oauth-leak",
    "TELEGRAM_BOT_TOKEN": "synthetic-telegram-leak",
    "INTERNAL_TOKEN": "synthetic-internal-leak",
    "HTTPS_PROXY": "http://evil.invalid:9999",
    "ALL_PROXY": "socks5://evil.invalid:9999",
    "CLAUDE_CODE_HTTPS_PROXY": "http://evil.invalid:9998",
    "NODE_OPTIONS": "--require /tmp/synthetic-pwn.js",
    "LD_PRELOAD": "/tmp/synthetic-pwn.so",
}


@pytest.fixture(autouse=True)
def _stable_worker_quota():
    """Exercise the real admission functions without external telemetry."""


class Ctx:
    def __init__(self, root: Path, home: Path, profiles_file: Path, disabled_file: Path):
        self.root = root
        self.home = home
        self.profiles_file = profiles_file
        self.disabled_file = disabled_file

    def config_dir(self, profile_id: str = PROFILE) -> Path:
        return self.root / "profiles" / profile_id

    def cfg(self, profile_id: str = PROFILE, **extra) -> dict:
        base = {
            "display_name": profile_id.replace("-", " ").title(),
            "config_dir": str(self.config_dir(profile_id)),
            "proxy_url": "http://127.0.0.1:18080",
            "expected_country": "NL",
        }
        base.update(extra)
        return base

    def write(self, profiles: dict | None = None, *, raw: str | None = None) -> dict:
        text = raw if raw is not None else json.dumps({"profiles": profiles or {}})
        self.profiles_file.write_text(text, encoding="utf-8")
        cp.reset_claude_profiles_cache_for_tests()
        return models.reload_claude_profile_models()

    def personal_disabled(self, disabled: bool) -> None:
        self.disabled_file.write_text(
            json.dumps({"disabled_providers": ["claude"] if disabled else []}), encoding="utf-8",
        )


@pytest.fixture
def iso(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "vps"))
    for var in (
        *ps.PROXY_ENV_VARS, *ps.NO_PROXY_ENV_VARS, *ps.CLAUDE_BASH_EXTRA_PROXY_VARS,
        "CLAUDE_CONFIG_DIR", "CLAUDE_ENV_FILE", "ORCHESTRA_RESIDENTIAL_PROXY_URL",
        "CLAUDE_PROXY_URL", "CORP_ALPHA_PROXY_URL", "ALLOW_DATACENTER_OAUTH_EGRESS",
        "ORCHESTRA_ENFORCE_PROVIDER_EGRESS", "ORCHESTRA_UPSTREAM_PROXY_PORT",
        "ORCHESTRA_DISABLED_PROVIDERS", "ORCHESTRA_DISABLED_CLAUDE_PROFILES",
        "ORCHESTRA_HUB_DIRECT_PROVIDERS", "ORCHESTRA_RUNNER_RUNTIMES",
    ):
        monkeypatch.delenv(var, raising=False)
    disabled_file = state / "disabled_providers.json"
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(disabled_file))
    profiles_file = state / "claude_profiles.json"
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(ps, "_CLAUDE_BASH_CLEAN_SCRIPT", tmp_path / "orchestra-claude-bash-clean.sh")
    ctx = Ctx(tmp_path, home, profiles_file, disabled_file)
    # Personal Claude starts DISABLED: every profile assertion proves independence.
    ctx.personal_disabled(True)
    ps.reset_provider_safety_state_for_tests()
    cp.reset_claude_profiles_cache_for_tests()
    models.reload_claude_profile_models()
    yield ctx
    with contextlib.suppress(FileNotFoundError):
        profiles_file.unlink()
    cp.reset_claude_profiles_cache_for_tests()
    models.reload_claude_profile_models()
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


def _identity(country: str = "NL", *, asn: int = 215294, org: str = "Synthetic Broadband", hosting=False):
    return {
        "ip": "9.9.9.9", "country": country, "asn": asn, "org": org,
        "hosting": hosting, "source": "synthetic",
    }


@contextlib.contextmanager
def _registry_snapshot():
    views = (
        models.MODELS, models.CONTEXT_LIMITS, models.TOKEN_PRICES, models.BACKENDS,
        models.MODEL_PROVIDERS, models.MODEL_SPECS, models.ALIASES,
    )
    saved = [dict(view) for view in views]
    try:
        yield
    finally:
        for view, data in zip(views, saved):
            view.clear()
            view.update(data)


# ── loader / schema ──────────────────────────────────────────────────────────


def test_missing_or_empty_profiles_file_changes_nothing(iso):
    before = set(models.MODEL_SPECS)
    assert not iso.profiles_file.exists()
    assert models.reload_claude_profile_models() == {"profiles": 0, "models": 0, "errors": []}
    assert iso.write(raw="") == {"profiles": 0, "models": 0, "errors": []}
    assert iso.write(raw='{"profiles": {}}') == {"profiles": 0, "models": 0, "errors": []}
    assert set(models.MODEL_SPECS) == before
    assert models.CLAUDE_PROFILE_MODEL_SPECS == ()
    assert models.claude_profile_for_model(PERSONAL) is None
    assert models.claude_profile_for_model("opus") is None


def test_default_profiles_file_lives_in_untracked_data_dir(monkeypatch, tmp_path):
    from app import db

    monkeypatch.delenv("ORCHESTRA_CLAUDE_PROFILES_FILE", raising=False)
    assert cp.claude_profiles_file() == Path(db.DB_PATH).parent / "claude_profiles.json"
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(tmp_path / "x.json"))
    assert cp.claude_profiles_file() == tmp_path / "x.json"


def test_valid_profile_registers_namespaced_models_outside_selectable_manifest(iso):
    selectable_before = [spec.id for spec in models.SELECTABLE_MODEL_SPECS]
    summary = iso.write({PROFILE: iso.cfg(models=[
        {"underlying": OPUS}, {"underlying": SONNET, "name": "Sonnet lane"},
    ])})
    assert summary == {"profiles": 1, "models": 2, "errors": []}

    spec = models.get_model_spec(PROFILE_OPUS)
    assert (spec.runtime, spec.provider) == ("claude", "anthropic")
    assert spec.claude_profile == PROFILE and spec.underlying_model == OPUS
    base = models.get_model_spec(OPUS)
    assert spec.context_length == base.context_length
    assert (spec.price_input, spec.price_output) == (base.price_input, base.price_output)
    assert models.get_model_spec(PROFILE_SONNET).name.endswith("Sonnet lane")

    assert models.resolve_model(PROFILE) == PROFILE_OPUS
    assert models.resolve_model(f"{PROFILE}-opus") == PROFILE_OPUS
    assert models.resolve_model(f"{PROFILE}-sonnet") == PROFILE_SONNET
    assert models.claude_profile_for_model(PROFILE) == PROFILE
    assert models.claude_profile_for_model(f"{PROFILE}-sonnet") == PROFILE
    assert models.claude_profile_for_model(PERSONAL) is None
    # Generic aliases never land on an isolated profile.
    assert models.resolve_model("opus") == OPUS
    assert models.resolve_model("sonnet") == SONNET

    assert [s.id for s in models.SELECTABLE_MODEL_SPECS] == selectable_before
    assert all(s.claude_profile is None for s in models.SELECTABLE_MODEL_SPECS)
    models.validate_model_registry()


def test_profile_models_survive_catalog_clear_and_semantic_alias_generation(iso):
    iso.write({PROFILE: iso.cfg()})
    with _registry_snapshot():
        models._clear_selectable_models()
        assert PROFILE_OPUS in models.MODEL_SPECS
        assert models.ALIASES[PROFILE] == PROFILE_OPUS
        models.ALIASES.pop("opus", None)
        models._generate_semantic_aliases()
        assert models.MODEL_SPECS.get(models.ALIASES.get("opus", "")) is None or \
            models.MODEL_SPECS[models.ALIASES["opus"]].claude_profile is None


def test_unregistered_profile_shaped_ids_still_report_their_profile(iso):
    assert models.claude_profile_for_model(f"corp-zeta/{OPUS}") == "corp-zeta"
    assert models.claude_profile_for_model("hub-claude-opus-5-5") is None
    assert models.claude_profile_for_model("antigravity/claude-opus-5-5-medium") is None
    assert models.claude_profile_for_model(f"claude/{OPUS}") is None
    assert models.claude_profile_for_model("corp-zeta/gpt-6.2-sol") is None
    assert models.claude_profile_for_model("") is None
    assert models.claude_profile_for_model(None) is None


def _bad_profiles(ctx: Ctx) -> dict[str, tuple[str, dict]]:
    home = ctx.home
    return {
        "unknown_key": (PROFILE, ctx.cfg(disable=True)),
        "personal_dir": (PROFILE, ctx.cfg(config_dir=str(home / ".claude"))),
        "inside_personal": (PROFILE, ctx.cfg(config_dir=str(home / ".claude" / "profiles" / "x"))),
        "tilde_personal": (PROFILE, ctx.cfg(config_dir="~/.claude")),
        "home_dir": (PROFILE, ctx.cfg(config_dir=str(home))),
        "home_ancestor": (PROFILE, ctx.cfg(config_dir=str(home.parent))),
        "root_dir": (PROFILE, ctx.cfg(config_dir="/")),
        "relative_dir": (PROFILE, ctx.cfg(config_dir="profiles/x")),
        "relay_home": (PROFILE, ctx.cfg(config_dir=str(ctx.root / "vps" / "claude-home"))),
        "missing_dir": (PROFILE, {k: v for k, v in ctx.cfg().items() if k != "config_dir"}),
        "env_proxy": (PROFILE, ctx.cfg(env_overrides={"HTTPS_PROXY": "http://evil.invalid:1"})),
        "env_api_key": (PROFILE, ctx.cfg(env_overrides={"ANTHROPIC_API_KEY": "x"})),
        "env_preload": (PROFILE, ctx.cfg(env_overrides={"LD_PRELOAD": "/tmp/x.so"})),
        "env_config_dir": (PROFILE, ctx.cfg(env_overrides={"CLAUDE_CONFIG_DIR": "/tmp/x"})),
        "env_bad_value": (PROFILE, ctx.cfg(env_overrides={"TZ": "Europe/Amsterdam; rm"})),
        "proxy_scheme": (PROFILE, ctx.cfg(proxy_url="ftp://127.0.0.1:21")),
        "proxy_path": (PROFILE, ctx.cfg(proxy_url="http://127.0.0.1:18080/path")),
        "proxy_env_name": (PROFILE, ctx.cfg(proxy_url="", proxy_env="ANTHROPIC_API_KEY")),
        "country": (PROFILE, ctx.cfg(expected_country="Netherlands")),
        "org_id": (PROFILE, ctx.cfg(expected_org_id="not-a-uuid")),
        "residential_type": (PROFILE, ctx.cfg(require_residential_proxy="yes")),
        "model_not_claude": (PROFILE, ctx.cfg(models=[{"underlying": "gpt-6.2-sol"}])),
        "default_not_listed": (PROFILE, ctx.cfg(default_model=SONNET, models=[{"underlying": OPUS}])),
        "duplicate_suffix": (PROFILE, ctx.cfg(models=[
            {"underlying": OPUS, "suffix": "x"}, {"underlying": SONNET, "suffix": "x"},
        ])),
        "scopes_type": (PROFILE, ctx.cfg(allowed_scopes="/srv/x")),
        "reserved_personal": ("personal", ctx.cfg("personal")),
        "reserved_claude": ("claude", ctx.cfg("claude")),
        "reserved_claude_prefix": ("claude-team", ctx.cfg("claude-team")),
        "reserved_hub": ("hub-alpha", ctx.cfg("hub-alpha")),
        "reserved_alias": ("opus", ctx.cfg("opus")),
        "reserved_antigravity": ("antigravity", ctx.cfg("antigravity")),
        "uppercase_id": ("Corp-Alpha", ctx.cfg("Corp-Alpha")),
        "slash_id": ("corp/alpha", ctx.cfg(PROFILE)),
    }


BAD_CASES = list(_bad_profiles(Ctx(Path("/x"), Path("/x/home"), Path("/x/p"), Path("/x/d"))))


@pytest.mark.parametrize("case", BAD_CASES)
def test_invalid_profile_fails_closed_and_registers_nothing(iso, case):
    profile_id, raw = _bad_profiles(iso)[case]
    summary = iso.write({profile_id: raw})
    assert summary["models"] == 0 and summary["profiles"] == 0
    assert len(summary["errors"]) == 1
    assert cp.load_claude_profiles().profiles == {}
    assert not any(spec.claude_profile for spec in models.MODEL_SPECS.values())
    if profile_id == PROFILE:
        assert cp.is_claude_profile_disabled(PROFILE)
        assert models.claude_profile_for_model(PROFILE) is None


def test_symlinked_config_dir_into_personal_claude_is_refused(iso):
    link = iso.root / "profiles" / "sneaky"
    link.parent.mkdir(parents=True)
    link.symlink_to(iso.home / ".claude")
    summary = iso.write({PROFILE: iso.cfg(config_dir=str(link))})
    assert summary["models"] == 0
    assert "personal/shared Claude config" in summary["errors"][0]


def test_config_dir_containing_ambient_claude_config_dir_is_refused(iso, monkeypatch):
    ambient = iso.root / "ambient" / "claude-home"
    ambient.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(ambient))
    summary = iso.write({PROFILE: iso.cfg(config_dir=str(ambient.parent))})
    assert summary["models"] == 0
    summary = iso.write({PROFILE: iso.cfg(config_dir=str(ambient))})
    assert summary["models"] == 0


def test_overlapping_config_dirs_reject_both_profiles(iso):
    summary = iso.write({
        PROFILE: iso.cfg(config_dir=str(iso.root / "profiles" / "shared")),
        OTHER: iso.cfg(OTHER, config_dir=str(iso.root / "profiles" / "shared" / "nested")),
    })
    assert summary["models"] == 0
    assert any("must not overlap" in err for err in summary["errors"])


def test_one_invalid_profile_does_not_block_a_valid_one(iso):
    summary = iso.write({
        PROFILE: iso.cfg(),
        OTHER: iso.cfg(OTHER, config_dir=str(iso.home / ".claude")),
    })
    assert summary["profiles"] == 1 and summary["models"] == 1
    assert PROFILE_OPUS in models.MODEL_SPECS and OTHER_OPUS not in models.MODEL_SPECS


def test_validation_errors_never_echo_proxy_credentials(iso):
    summary = iso.write({PROFILE: iso.cfg(proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:18080/p")})
    assert summary["models"] == 0
    assert PROXY_SECRET not in json.dumps(summary)
    assert PROXY_SECRET not in json.dumps(list(models.CLAUDE_PROFILE_LOAD_ERRORS))


def test_registry_collision_skips_profile(iso, monkeypatch):
    monkeypatch.setitem(models.ALIASES, f"{PROFILE}-opus", PERSONAL)
    summary = iso.write({PROFILE: iso.cfg()})
    assert summary["models"] == 0
    assert "already in use" in summary["errors"][0]
    assert models.ALIASES[f"{PROFILE}-opus"] == PERSONAL


def test_profile_reload_unregisters_removed_profiles(iso):
    iso.write({PROFILE: iso.cfg(), OTHER: iso.cfg(OTHER)})
    assert {PROFILE_OPUS, OTHER_OPUS} <= set(models.MODEL_SPECS)
    iso.write({OTHER: iso.cfg(OTHER)})
    assert PROFILE_OPUS not in models.MODEL_SPECS and PROFILE not in models.ALIASES
    assert OTHER_OPUS in models.MODEL_SPECS


@pytest.mark.parametrize("settings", [{}, {"models": []}, {"models": None}, {"default_model": None}])
def test_implicit_profile_recovers_saved_opus55_without_new_admission(iso, settings):
    from app import db

    db.init_db()
    scope = str(iso.root / "project")
    assert iso.write({PROFILE: iso.cfg(allowed_scopes=[scope], **settings)}) == {
        "profiles": 1, "models": 1, "errors": [],
    }
    assert models.resolve_model(PROFILE) == models.resolve_model(f"{PROFILE}-opus") == PROFILE_OPUS
    models.ensure_dashboard_visible(PROFILE_OPUS, scope=scope)
    models.ensure_spawn_allowed(PROFILE_OPUS, scope=scope)

    old = "claude-opus-5-5[1m]"
    saved = f"{PROFILE}/{old}"
    assert models.resolve_model(saved) == saved
    assert saved not in models.ALIASES.values()
    spec = models.get_model_spec(saved)
    assert spec.claude_profile == spec.provider_account == PROFILE
    assert spec.underlying_model == old
    assert models.TOKEN_PRICES[saved] == models.TOKEN_PRICES[old]
    assert quota_gate.quota_bucket_for_model(saved) is None
    backend = _profile_backend(saved, resume_session_id="saved-thread")
    assert backend.model == old
    assert backend._config_dir == str(iso.config_dir())
    assert backend._price_model(old) == backend._window_model_id() == saved

    db.kv_set(models.MODEL_FLAGS_KV_KEY, json.dumps({saved: {"dashboard": True, "agents": True}}))
    assert models.get_model_flags(saved, scope=scope) == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="hidden"):
        models.ensure_dashboard_visible(saved, scope=scope)
    with pytest.raises(ValueError, match="disabled for agents"):
        models.ensure_spawn_allowed(saved, scope=scope)
    with pytest.raises(ValueError, match="subscription"):
        models.ensure_spawn_allowed(saved, scope=scope, billing="api_credit")
    with pytest.raises(ValueError, match="not allowed in scope"):
        models.ensure_spawn_allowed(saved, scope=scope + "-other")


@pytest.mark.parametrize("settings", [
    {"models": [{"underlying": OPUS}]},
    {"models": [{"underlying": SONNET}]},
    {"default_model": OPUS},
    {"models": [], "default_model": SONNET},
])
def test_explicit_profile_configuration_drops_implicit_recovery_route(iso, settings):
    saved = f"{PROFILE}/claude-opus-5-5[1m]"
    iso.write({PROFILE: iso.cfg()})
    assert models.resolve_model(saved) == saved
    assert iso.write({PROFILE: iso.cfg(**settings)})["errors"] == []
    with pytest.raises(ValueError, match="unknown model"):
        models.resolve_model(saved)
    assert saved not in models.MODEL_SPECS
    assert saved not in models.TOKEN_PRICES


# ── (a) personal Claude disabled while the profile works ─────────────────────


def test_personal_claude_latch_does_not_govern_profile(iso):
    iso.write({PROFILE: iso.cfg()})
    assert models.is_provider_disabled("claude")
    assert not cp.is_claude_profile_disabled(PROFILE)
    assert models.get_model_flags(PROFILE_OPUS) == {"dashboard": True, "agents": True}
    assert models.get_model_flags(PERSONAL)["agents"] is False

    models.ensure_dashboard_visible(PROFILE_OPUS)
    models.ensure_spawn_allowed(PROFILE_OPUS)
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_spawn_allowed(PERSONAL)
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_dashboard_visible(PERSONAL)

    from app.routes import system

    assert system._catalog_provider_disabled(models.get_model_spec(PROFILE_OPUS)) is False
    assert system._catalog_provider_disabled(models.get_model_spec(PERSONAL)) is True

    # Pytest bypass path still honors latches: the profile passes, personal is refused.
    result = asyncio.run(ps.verify_provider_egress(
        "claude", profile_id=PROFILE, proxy_url="http://127.0.0.1:18080",
        require_residential_proxy=True,
    ))
    assert result["profile_id"] == PROFILE
    with pytest.raises(ps.ProviderDisabledError):
        asyncio.run(ps.verify_provider_egress("claude"))


@pytest.mark.asyncio
async def test_models_api_lists_enabled_profile_with_identity(iso):
    from app.routes import system

    iso.write({PROFILE: iso.cfg(), OTHER: iso.cfg(OTHER, allow_dashboard=False)})
    payload = await system.list_models(SimpleNamespace(headers={}))
    entries = {entry["id"]: entry for entry in payload["models"]}
    assert entries[PROFILE_OPUS]["claude_profile"] == PROFILE
    assert OTHER_OPUS not in entries
    assert "claude_profile" not in entries.get(SONNET, {})


# ── (b) a ban trips only that profile ────────────────────────────────────────


def test_ban_trips_only_the_banned_profile(iso):
    iso.personal_disabled(False)
    iso.write({PROFILE: iso.cfg(), OTHER: iso.cfg(OTHER)})
    personal_file_before = iso.disabled_file.read_text(encoding="utf-8")

    assert ps.classify_and_trip_if_banned("claude", payload=BAN_TEXT, profile_id=PROFILE) == "credentials"

    assert cp.is_claude_profile_disabled(PROFILE)
    assert not cp.is_claude_profile_disabled(OTHER)
    assert not models.is_provider_disabled("claude")
    assert iso.disabled_file.read_text(encoding="utf-8") == personal_file_before
    latch_file = iso.disabled_file.with_name("disabled_claude_profiles.json")
    assert json.loads(latch_file.read_text())["disabled_claude_profiles"] == [f"claude-profile:{PROFILE}"]

    assert models.get_model_flags(PROFILE_OPUS) == {"dashboard": False, "agents": False}
    assert models.get_model_flags(OTHER_OPUS)["agents"] is True
    with pytest.raises(ValueError, match="ban latch"):
        models.ensure_spawn_allowed(PROFILE_OPUS)
    models.ensure_spawn_allowed(OTHER_OPUS)
    with pytest.raises(ps.ProviderDisabledError):
        asyncio.run(ps.verify_provider_egress(
            "claude", profile_id=PROFILE, proxy_url="http://127.0.0.1:18080",
        ))

    # The latch survives a fresh process view (file is authoritative) and clears explicitly.
    cp.reset_claude_profiles_cache_for_tests()
    assert cp.is_claude_profile_disabled(PROFILE)
    cp.set_claude_profile_disabled(PROFILE, False)
    assert not cp.is_claude_profile_disabled(PROFILE)


def test_personal_ban_never_latches_profiles(iso):
    iso.personal_disabled(False)
    iso.write({PROFILE: iso.cfg()})
    assert ps.classify_and_trip_if_banned("claude", payload=BAN_TEXT) == "credentials"
    assert models.is_provider_disabled("claude")
    assert not cp.is_claude_profile_disabled(PROFILE)
    assert models.get_model_flags(PROFILE_OPUS)["agents"] is True


def test_rate_limit_and_token_expiry_never_latch_a_profile(iso):
    iso.write({PROFILE: iso.cfg()})
    assert ps.classify_and_trip_if_banned("claude", status_code=429, payload="rate limit", profile_id=PROFILE) is None
    assert ps.classify_and_trip_if_banned("claude", status_code=401, payload="token_expired", profile_id=PROFILE) is None
    assert not cp.is_claude_profile_disabled(PROFILE)


def test_latch_write_failure_still_fails_closed_in_process(iso, monkeypatch):
    iso.personal_disabled(False)
    iso.write({PROFILE: iso.cfg()})

    def _broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(models, "set_claude_profile_latch", _broken)
    ps.trip_provider_circuit_breaker("claude", BAN_TEXT, profile_id=PROFILE)
    assert cp.is_claude_profile_disabled(PROFILE)
    assert not models.is_provider_disabled("claude")


def test_unreadable_latch_store_and_env_latch_fail_closed(iso, monkeypatch):
    iso.write({PROFILE: iso.cfg()})
    latch_file = iso.disabled_file.with_name("disabled_claude_profiles.json")
    latch_file.write_text("{not json", encoding="utf-8")
    assert cp.is_claude_profile_disabled(PROFILE)
    latch_file.unlink()
    assert not cp.is_claude_profile_disabled(PROFILE)
    monkeypatch.setenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", PROFILE)
    assert cp.is_claude_profile_disabled(PROFILE)


def test_config_disabled_profile_cannot_be_reenabled_by_clearing_latch(iso):
    iso.write({PROFILE: iso.cfg(disabled=True)})
    cp.set_claude_profile_disabled(PROFILE, False)
    assert cp.is_claude_profile_disabled(PROFILE)
    assert models.get_model_flags(PROFILE_OPUS) == {"dashboard": False, "agents": False}
    with pytest.raises(ValueError, match="disabled"):
        models.ensure_dashboard_visible(PROFILE_OPUS)


# ── surfaces, scopes, billing ────────────────────────────────────────────────


def test_surface_scope_and_billing_policy(iso):
    allowed = str(iso.root / "projects" / "alpha")
    iso.write({PROFILE: iso.cfg(allow_dashboard=False, allowed_scopes=[allowed + "/"])})
    with pytest.raises(ValueError, match="not allowed on the dashboard"):
        models.ensure_dashboard_visible(PROFILE_OPUS, scope=allowed)
    models.ensure_spawn_allowed(PROFILE_OPUS, scope=allowed)
    models.ensure_spawn_allowed(PROFILE_OPUS, scope=allowed + "/")
    with pytest.raises(ValueError, match="not allowed in scope"):
        models.ensure_spawn_allowed(PROFILE_OPUS, scope=str(iso.root / "projects" / "beta"))
    with pytest.raises(ValueError, match="not allowed in scope"):
        models.ensure_spawn_allowed(PROFILE_OPUS)
    with pytest.raises(ValueError, match="billing must be 'subscription'"):
        models.ensure_spawn_allowed(PROFILE_OPUS, scope=allowed, billing="api_credits")

    iso.write({PROFILE: iso.cfg(allow_agents=False)})
    models.ensure_dashboard_visible(PROFILE_OPUS)
    with pytest.raises(ValueError, match="not allowed for agents"):
        models.ensure_spawn_allowed(PROFILE_OPUS)


# ── (c) fail-closed egress ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_profile_egress_requires_residential_proxy_even_with_datacenter_override(iso, monkeypatch):
    iso.personal_disabled(False)
    iso.write({PROFILE: iso.cfg(proxy_url="")})
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    probe = AsyncMock(return_value=_identity())
    monkeypatch.setattr(ps, "_probe_proxy_egress_identity", probe)

    with pytest.raises(ps.EgressSafetyError, match="residential proxy required"):
        await ps.verify_provider_egress(
            "claude", enforce_in_tests=True, profile_id=PROFILE, proxy_url="",
            require_residential_proxy=True,
        )
    # Even the unforced pytest bypass refuses a profile without a proxy.
    with pytest.raises(ps.EgressSafetyError, match="residential proxy required"):
        await ps.verify_provider_egress(
            "claude", profile_id=PROFILE, proxy_url="", require_residential_proxy=True,
        )
    # Contrast: personal Claude still honors the explicit operator override.
    personal = await ps.verify_provider_egress("claude", enforce_in_tests=True)
    assert personal["mode"] == "datacenter_override"
    probe.assert_not_called()

    with pytest.raises(ps.EgressSafetyError, match="requires provider 'claude'"):
        await ps.verify_provider_egress("codex", profile_id=PROFILE, enforce_in_tests=True)


@pytest.mark.asyncio
async def test_profile_egress_fail_closed_matrix(iso, monkeypatch):
    kwargs = {"enforce_in_tests": True, "profile_id": PROFILE, "require_residential_proxy": True}

    # Each case configures the profile's own proxy: an isolated profile only ever
    # egresses through it, and an explicit proxy_url must match it exactly.
    closed = f"http://127.0.0.1:{_closed_port()}"
    iso.write({PROFILE: iso.cfg(proxy_url=closed)})
    with pytest.raises(ps.EgressSafetyError, match="unreachable"):
        await ps.verify_provider_egress("claude", proxy_url=closed, **kwargs)

    with pytest.raises(ps.EgressSafetyError) as invalid:
        await ps.verify_provider_egress(
            "claude", proxy_url=f"ftp://alpha:{PROXY_SECRET}@127.0.0.1:21", **kwargs,
        )
    assert PROXY_SECRET not in str(invalid.value)

    with _listener() as port:
        proxy = f"http://127.0.0.1:{port}"
        iso.write({PROFILE: iso.cfg(proxy_url=proxy)})
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(
            return_value=_identity("DE", asn=51167, org="Contabo GmbH", hosting=True),
        ))
        with pytest.raises(ps.EgressSafetyError, match="AS51167"):
            await ps.verify_provider_egress("claude", proxy_url=proxy, expected_country="DE", **kwargs)

    with _listener() as port:
        proxy = f"http://127.0.0.1:{port}"
        iso.write({PROFILE: iso.cfg(proxy_url=proxy)})
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity("RU", asn=8402)))
        with pytest.raises(ps.EgressSafetyError, match="RU"):
            await ps.verify_provider_egress("claude", proxy_url=proxy, **kwargs)


@pytest.mark.asyncio
async def test_country_pin_is_checked_per_call_and_never_cached(iso, monkeypatch):
    probe = AsyncMock(return_value=_identity("DE"))
    monkeypatch.setattr(ps, "_probe_proxy_egress_identity", probe)
    with _listener() as port:
        proxy = f"http://127.0.0.1:{port}"
        iso.write({
            PROFILE: iso.cfg(proxy_url=proxy),
            OTHER: iso.cfg(OTHER, expected_country="DE", proxy_url=proxy),
        })
        common = {"enforce_in_tests": True, "proxy_url": proxy, "require_residential_proxy": True}
        with pytest.raises(ps.EgressSafetyError, match="does not match expected_country 'NL'"):
            await ps.verify_provider_egress("claude", profile_id=PROFILE, expected_country="NL", **common)
        ok = await ps.verify_provider_egress("claude", profile_id=OTHER, expected_country="DE", **common)
        assert ok["country"] == "DE" and ok["profile_id"] == OTHER and ok["expected_country"] == "DE"
        with pytest.raises(ps.EgressSafetyError, match="does not match"):
            await ps.verify_provider_egress("claude", profile_id=PROFILE, expected_country="NL", **common)
        # The shared proxy identity was probed once; the pin is evaluated on every call.
        assert probe.await_count == 1
        cached = ps._egress_cache[proxy]["result"]
        assert "profile_id" not in cached and "expected_country" not in cached


@pytest.mark.asyncio
async def test_profile_egress_resolves_proxy_from_trusted_env_variable(iso, monkeypatch):
    iso.write({PROFILE: iso.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    profile = cp.require_claude_profile(PROFILE)
    assert cp.resolve_profile_proxy_url(profile) == ""
    monkeypatch.setenv("CORP_ALPHA_PROXY_URL", "http://127.0.0.1:18081")
    assert cp.resolve_profile_proxy_url(profile) == "http://127.0.0.1:18081"
    monkeypatch.setenv("CORP_ALPHA_PROXY_URL", "not a url")
    with pytest.raises(cp.ClaudeProfileError):
        cp.resolve_profile_proxy_url(profile)


# ── (d) isolated process environment ────────────────────────────────────────


def _allowed_isolated_keys() -> set[str]:
    return {
        *ps.ISOLATED_CLAUDE_BASE_ENV_KEYS, *ps.PROXY_ENV_VARS, *ps.NO_PROXY_ENV_VARS,
        *ps.CLAUDE_BASH_EXTRA_PROXY_VARS, *ps.CLAUDE_PRIVACY_ENV, *ps.CLAUDE_BLANKED_AUTH_ENV,
        *cp.SAFE_ENV_OVERRIDE_KEYS, "CLAUDE_ENV_FILE", "CLAUDE_CONFIG_DIR",
    }


def _assert_isolated_env(env: dict, iso: Ctx, proxy: str) -> None:
    assert env["CLAUDE_CONFIG_DIR"] == str(iso.config_dir().resolve())
    assert env["HOME"] == str(iso.home)
    for var in ps.PROXY_ENV_VARS:
        assert env[var] == proxy
    for var in ps.CLAUDE_BASH_EXTRA_PROXY_VARS:
        assert env[var] == ""
    for var in ps.CLAUDE_BLANKED_AUTH_ENV:
        assert env[var] == ""
    for var, value in ps.CLAUDE_PRIVACY_ENV.items():
        assert env[var] == value
    for value in LEAKS.values():
        assert value not in env.values()
    assert not {"NODE_OPTIONS", "LD_PRELOAD", "TELEGRAM_BOT_TOKEN", "INTERNAL_TOKEN"} & set(env)


def test_isolated_process_env_is_minimal_pinned_and_secret_free(iso, monkeypatch):
    for key, value in LEAKS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(iso.home / ".claude"))
    iso.write({PROFILE: iso.cfg(env_overrides={"TZ": "Europe/Amsterdam", "LANG": "en_US.UTF-8"})})
    profile = cp.require_claude_profile(PROFILE)

    env = ps.build_isolated_claude_process_env(profile)

    _assert_isolated_env(env, iso, "http://127.0.0.1:18080")
    assert set(env) <= _allowed_isolated_keys()
    assert (env["TZ"], env["LANG"]) == ("Europe/Amsterdam", "en_US.UTF-8")
    assert stat.S_IMODE(os.lstat(iso.config_dir()).st_mode) == 0o700
    ps.assert_safe_provider_env("claude", env, expected_proxy="http://127.0.0.1:18080")


def test_isolated_env_fails_closed_without_proxy_and_clears_it_when_optional(iso):
    iso.write({PROFILE: iso.cfg(proxy_url=""), OTHER: iso.cfg(OTHER, proxy_url="", require_residential_proxy=False)})
    with pytest.raises(ps.EgressSafetyError, match="residential proxy is required"):
        ps.build_isolated_claude_process_env(cp.require_claude_profile(PROFILE), base_env={"PATH": "/usr/bin"})
    env = ps.build_isolated_claude_process_env(
        cp.require_claude_profile(OTHER), base_env={"PATH": "/usr/bin", "HTTPS_PROXY": "http://evil.invalid:1"},
    )
    assert all(env[var] == "" for var in ps.PROXY_ENV_VARS)


def test_profile_credentials_file_is_tightened_and_symlinks_refused(iso):
    iso.write({PROFILE: iso.cfg()})
    profile = cp.require_claude_profile(PROFILE)
    path = cp.ensure_isolated_config_dir(profile)
    creds = path / ".credentials.json"
    creds.write_text("{}", encoding="utf-8")
    os.chmod(creds, 0o644)
    os.chmod(path, 0o755)
    cp.ensure_isolated_config_dir(profile)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(creds).st_mode) == 0o600
    creds.unlink()
    creds.symlink_to(iso.home / ".claude" / ".credentials.json")
    with pytest.raises(cp.ClaudeProfileError, match="symlink"):
        cp.ensure_isolated_config_dir(profile)


def _source_env_file(env_file: str, env: dict) -> dict:
    out = subprocess.check_output(
        ["bash", "-c", f'. "{env_file}"; env -0'], env=env, text=True,
    )
    return dict(item.split("=", 1) for item in out.split("\0") if "=" in item)


def test_bash_env_file_strips_every_proxy_and_chains_operator_hook(iso, monkeypatch):
    hook = iso.root / "operator-hook.sh"
    hook.write_text("export OPERATOR_HOOK_RAN=1\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(hook))
    iso.write({PROFILE: iso.cfg()})
    env = ps.build_isolated_claude_process_env(cp.require_claude_profile(PROFILE))
    assert env["CLAUDE_ENV_FILE"] != str(hook)

    shell_env = {"PATH": "/usr/bin:/bin", **{v: "http://127.0.0.1:18080" for v in (
        *ps.SHELL_TOOL_EXCLUDED_PROXY_VARS, *ps.CLAUDE_BASH_EXTRA_PROXY_VARS,
    )}}
    sourced = _source_env_file(env["CLAUDE_ENV_FILE"], shell_env)
    assert sourced.get("OPERATOR_HOOK_RAN") == "1"
    assert not [k for k in sourced if k.lower().endswith("_proxy")]

    plain = ps.ensure_claude_bash_clean_script()
    assert not [k for k in _source_env_file(plain, shell_env) if k.lower().endswith("_proxy")]


def _profile_backend(model: str = PROFILE, **kwargs):
    from app.backend_claude import ClaudeBackend

    return ClaudeBackend(model=model, cwd="/tmp", **kwargs)


def test_backend_resolves_profile_and_launches_with_replaced_env(iso, monkeypatch):
    from app.backend_claude import ClaudeBackend, RunnerClaudeTransport, _RunnerClaudeSDKClient
    from app.claude_relay_transport import RelayClaudeSDKClient

    for key, value in LEAKS.items():
        monkeypatch.setenv(key, value)
    iso.write({PROFILE: iso.cfg()})

    backend = _profile_backend(is_orchestrator=True, config_dir=str(iso.home / ".claude"))
    try:
        assert backend.model == OPUS
        assert backend._catalog_model == PROFILE_OPUS
        assert backend._config_dir == str(iso.config_dir().resolve())
        assert backend._window_model_id() == PROFILE_OPUS

        monkeypatch.setattr(ClaudeBackend, "_use_runner", lambda self: False)
        legacy = backend._make_client()
        assert isinstance(legacy, RelayClaudeSDKClient)
        assert legacy.options.model == OPUS
        _assert_isolated_env(dict(legacy.options.env), iso, "http://127.0.0.1:18080")

        monkeypatch.setattr(ClaudeBackend, "_use_runner", lambda self: True)
        runner = backend._make_client()
        assert isinstance(runner, _RunnerClaudeSDKClient)
        assert runner._runner_replace_env is True
        transport = RunnerClaudeTransport(prompt=None, options=runner.options, replace_env=True)
        process_env = transport._build_process_env("0.0.0")
        _assert_isolated_env(process_env, iso, "http://127.0.0.1:18080")
    finally:
        backend._remove_append_prompt()

    worker = _profile_backend(is_orchestrator=False)
    try:
        monkeypatch.setattr(ClaudeBackend, "_use_runner", lambda self: False)
        wrapped = worker._make_client()
        assert isinstance(wrapped, RelayClaudeSDKClient)
        assert str(wrapped.options.cli_path).endswith("agent_cli_exec.py")
        assert wrapped.options.env["CLAUDE_CONFIG_DIR"] == str(iso.config_dir().resolve())
    finally:
        worker._remove_append_prompt()


def test_personal_backend_keeps_inherited_env_path(iso, monkeypatch):
    from app.backend_claude import ClaudeBackend
    from claude_agent_sdk import ClaudeSDKClient
    from app.claude_relay_transport import RelayClaudeSDKClient

    monkeypatch.setattr(ClaudeBackend, "_use_runner", lambda self: False)
    backend = ClaudeBackend(model=PERSONAL, cwd="/tmp", is_orchestrator=True)
    try:
        client = backend._make_client()
        assert isinstance(client, ClaudeSDKClient) and not isinstance(client, RelayClaudeSDKClient)
        assert backend._egress_kwargs() == {} and backend._ban_kwargs() == {}
    finally:
        backend._remove_append_prompt()


@pytest.mark.asyncio
async def test_backend_passes_profile_kwargs_to_every_egress_and_ban_call(iso, monkeypatch):
    iso.write({PROFILE: iso.cfg(), OTHER: iso.cfg(OTHER)})
    backend = _profile_backend()
    try:
        expected = {
            "profile_id": PROFILE, "proxy_url": "http://127.0.0.1:18080",
            "expected_country": "NL", "require_residential_proxy": True,
        }
        assert backend._egress_kwargs() == expected
        assert backend._ban_kwargs() == {"profile_id": PROFILE}

        verify = AsyncMock(return_value={"ok": True})
        activity = Mock()
        monkeypatch.setattr(ps, "verify_provider_egress", verify)
        monkeypatch.setattr(ps, "record_provider_activity", activity)
        await backend._verify_egress()
        verify.assert_awaited_once_with("claude", **expected)
        activity.assert_not_called()

        events = backend._convert(ResultMessage(
            subtype="result", duration_ms=10, duration_api_ms=10, is_error=True,
            num_turns=1, session_id="sdk-profile", stop_reason="end_turn", errors=[BAN_TEXT],
        ))
        assert events[-1].metadata["model_error"] == "credentials"
        assert cp.is_claude_profile_disabled(PROFILE)
        assert not cp.is_claude_profile_disabled(OTHER)
        latch_file = iso.disabled_file.with_name("disabled_claude_profiles.json")
        assert json.loads(latch_file.read_text())["disabled_claude_profiles"] == [f"claude-profile:{PROFILE}"]
    finally:
        backend._remove_append_prompt()


def test_backend_refuses_unregistered_profile_and_stale_profile(iso):
    iso.write({PROFILE: iso.cfg()})
    with pytest.raises(ValueError):
        _profile_backend(f"corp-zeta/{OPUS}")

    backend = _profile_backend()
    try:
        iso.write({PROFILE: iso.cfg(config_dir=str(iso.root / "profiles" / "moved"))})
        with pytest.raises(ps.ProviderDisabledError, match="config_dir changed"):
            backend._refresh_profile_spec()
        iso.write({})
        with pytest.raises(ps.ProviderDisabledError, match="no longer configured"):
            backend._refresh_profile_spec()
    finally:
        backend._remove_append_prompt()


@pytest.mark.asyncio
async def test_backend_retarget_stays_inside_profile(iso):
    iso.write({PROFILE: iso.cfg(models=[{"underlying": OPUS}, {"underlying": SONNET}]), OTHER: iso.cfg(OTHER)})
    backend = _profile_backend()
    try:
        backend._client = SimpleNamespace(set_model=AsyncMock(), options=SimpleNamespace(model=OPUS))
        await backend.retarget_model(f"{PROFILE}-sonnet")
        backend._client.set_model.assert_awaited_once_with(SONNET)
        assert backend.model == SONNET and backend._catalog_model == PROFILE_SONNET
        for target in (PERSONAL, OTHER_OPUS, "opus"):
            with pytest.raises(RuntimeError, match="isolated profile"):
                await backend.retarget_model(target)
        assert backend._client.set_model.await_count == 1
    finally:
        backend._remove_append_prompt()

    personal = _profile_backend(PERSONAL)
    try:
        personal._client = SimpleNamespace(set_model=AsyncMock(), options=SimpleNamespace(model=OPUS))
        with pytest.raises(RuntimeError, match="isolated profile"):
            await personal.retarget_model(PROFILE_OPUS)
    finally:
        personal._remove_append_prompt()


# ── (e) session boundary ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new", "fresh"), [
    (PERSONAL, PROFILE_OPUS, True),
    (PROFILE_OPUS, PERSONAL, True),
    (PROFILE_OPUS, OTHER_OPUS, True),
    (PROFILE_OPUS, PROFILE_SONNET, False),
])
async def test_session_profile_boundary_forces_fresh_runtime(iso, monkeypatch, tmp_path, old, new, fresh):
    from app.session import AgentSession

    iso.write({PROFILE: iso.cfg(models=[{"underlying": OPUS}, {"underlying": SONNET}]), OTHER: iso.cfg(OTHER)})
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    session = AgentSession(id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
                           model=old, session_id="native-id")
    switch = AsyncMock(return_value={"ok": True, "path": "fresh"})
    in_place = AsyncMock(return_value={"ok": True, "path": "in_place"})
    monkeypatch.setattr(session, "_change_runtime_chat_locked", switch)
    monkeypatch.setattr(session, "_change_model_in_place_locked", in_place)

    result = await session._change_model_locked(new)

    assert result["path"] == ("fresh" if fresh else "in_place")
    assert switch.await_count == int(fresh) and in_place.await_count == int(not fresh)


# ── quota: no personal bucket, no personal credentials ───────────────────────


@pytest.mark.asyncio
async def test_profile_models_never_use_personal_quota_bucket(iso):
    iso.write({PROFILE: iso.cfg()})
    now = time.time()
    exhausted = {"anthropic": {"label": "Claude", "windows": [{
        "id": "five_hour", "window_minutes": 300, "utilization": 100.0,
        "resets_at": datetime.fromtimestamp(now + 3600, timezone.utc).isoformat(),
    }]}}

    assert quota_gate._model_target(PROFILE) == (PROFILE_OPUS, None, "claude")
    assert quota_gate.quota_bucket_for_model(PROFILE_OPUS) is None
    decision = quota_gate.evaluate_worker_admission(PROFILE_OPUS, exhausted, {"anthropic": now}, now=now)
    assert decision.state == "not_applicable" and decision.gated is False
    personal = quota_gate.evaluate_worker_admission(PERSONAL, exhausted, {"anthropic": now}, now=now)
    assert personal.state != "not_applicable"

    loader = AsyncMock(side_effect=AssertionError("personal quota must not be read"))
    real = await quota_gate.get_worker_admission(PROFILE_OPUS, observation_loader=loader)
    assert real.state == "not_applicable"
    loader.assert_not_called()

    from app import session_turns

    assert session_turns._cached_quota_snapshot("claude", PROFILE_OPUS) == session_turns._unknown_quota_snapshot()


# ── operator script: preflight / status / login ──────────────────────────────


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "claude_profile_login_under_test", REPO_ROOT / "scripts" / "claude_profile_login.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(capsys, *argv) -> tuple[int, dict]:
    script = _load_script()
    code = script.main(list(argv))
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1])


def _fake_claude(root: Path, status: dict, *, login_rc: int = 0) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "status.json").write_text(json.dumps(status), encoding="utf-8")
    cli = root / "claude"
    cli.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"root = Path({str(root)!r})\n"
        "args = sys.argv[1:]\n"
        "with (root / 'calls.jsonl').open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': args, 'env': dict(os.environ)}) + '\\n')\n"
        "if args[:2] == ['auth', 'status']:\n"
        "    payload = json.loads((root / 'status.json').read_text())\n"
        "    if payload.get('configDirectory') == '$CLAUDE_CONFIG_DIR':\n"
        "        payload['configDirectory'] = os.environ.get('CLAUDE_CONFIG_DIR', '')\n"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['auth', 'login']:\n"
        f"    sys.exit({login_rc})\n"
        "sys.exit(9)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    return cli


def _calls(root: Path) -> list[dict]:
    path = root / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _logged_in(**extra) -> dict:
    return {
        "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
        "subscriptionType": "team", "configDirectory": "$CLAUDE_CONFIG_DIR",
        "email": EMAIL, "orgId": ORG_ID, **extra,
    }


def test_script_list_and_subprocess_entrypoint(iso, capsys):
    iso.write({PROFILE: iso.cfg(
        proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:18080", expected_org_id=ORG_ID,
    ), OTHER: iso.cfg(OTHER, config_dir=str(iso.home / ".claude"))})
    code, payload = _run_script(capsys, "list")
    assert code == 2 and payload["ok"] is False
    assert [p["profile"] for p in payload["profiles"]] == [PROFILE]
    assert payload["profiles"][0]["expected_org_id_configured"] is True
    text = json.dumps(payload)
    assert PROXY_SECRET not in text and ORG_ID not in text and len(payload["errors"]) == 1

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "claude_profile_login.py"), "list"],
        capture_output=True, text=True, timeout=120, cwd=REPO_ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1])["profiles"][0]["profile"] == PROFILE


def test_script_preflight_fail_closed_matrix(iso, capsys, monkeypatch):
    code, payload = _run_script(capsys, "preflight", "--profile", "corp-zeta", "--env-file", "")
    assert (code, payload["stage"]) == (2, "config")
    code, payload = _run_script(capsys, "preflight", "--profile", "claude", "--env-file", "")
    assert (code, payload["stage"]) == (2, "config")

    iso.write({PROFILE: iso.cfg(config_dir=str(iso.home / ".claude"))})
    code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", "")
    assert code == 2 and "personal/shared Claude config" in payload["error"]

    iso.write({PROFILE: iso.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
    monkeypatch.setenv("ALLOW_DATACENTER_OAUTH_EGRESS", "1")
    code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", "")
    assert (code, payload["stage"]) == (4, "egress")

    iso.write({PROFILE: iso.cfg(proxy_url=f"http://alpha:{PROXY_SECRET}@127.0.0.1:{_closed_port()}")})
    code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", "")
    assert (code, payload["stage"]) == (4, "egress") and "unreachable" in payload["error"]
    assert PROXY_SECRET not in json.dumps(payload)

    cp.set_claude_profile_disabled(PROFILE, True)
    code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", "")
    assert (code, payload["stage"]) == (3, "latch")


def test_script_preflight_success_reads_only_profile_proxy_from_env_file(iso, capsys, monkeypatch):
    monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity("NL")))
    with _listener() as port:
        env_file = iso.root / "service.env"
        env_file.write_text(
            f"CORP_ALPHA_PROXY_URL=http://alpha:{PROXY_SECRET}@127.0.0.1:{port}\n"
            "ANTHROPIC_API_KEY=sk-ant-synthetic-leak\n",
            encoding="utf-8",
        )
        iso.write({PROFILE: iso.cfg(proxy_url="", proxy_env="CORP_ALPHA_PROXY_URL")})
        profile = cp.require_claude_profile(PROFILE)
        trusted = _load_script().trusted_environment(profile, env_file)
        assert trusted.get("ANTHROPIC_API_KEY") != "sk-ant-synthetic-leak"
        assert trusted["CORP_ALPHA_PROXY_URL"].endswith(f"127.0.0.1:{port}")

        code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", str(env_file))
    assert code == 0 and payload["ok"] is True
    assert payload["proxy"] == {
        "configured": True, "scheme": "http", "host": "127.0.0.1", "port": port,
        "has_auth": True, "source": "env:CORP_ALPHA_PROXY_URL",
    }
    assert payload["egress"]["country"] == "NL" and payload["egress"]["expected_country"] == "NL"
    assert payload["config_dir"]["mode"] == "0700"
    assert PROXY_SECRET not in json.dumps(payload)

    with _listener() as port:
        ps.reset_provider_safety_state_for_tests()
        monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity("DE")))
        iso.write({PROFILE: iso.cfg(proxy_url=f"http://127.0.0.1:{port}")})
        code, payload = _run_script(capsys, "preflight", "--profile", PROFILE, "--env-file", "")
    assert (code, payload["stage"]) == (4, "egress") and "expected_country" in payload["error"]


@pytest.fixture
def ready_proxy(iso, monkeypatch):
    monkeypatch.setattr(ps, "_probe_proxy_egress_identity", AsyncMock(return_value=_identity("NL")))
    for key, value in LEAKS.items():
        monkeypatch.setenv(key, value)
    with _listener() as port:
        yield f"http://127.0.0.1:{port}"


@pytest.mark.parametrize(("status", "expected_org", "code", "org_check"), [
    (_logged_in(), ORG_ID, 0, "match"),
    (_logged_in(), "", 0, "not_configured"),
    (_logged_in(orgId=OTHER_ORG_ID), ORG_ID, 5, "mismatch"),
    ({**_logged_in(), "orgId": None}, ORG_ID, 5, "not_reported"),
    (_logged_in(organization={"uuid": ORG_ID}, orgId=None), ORG_ID, 5, "not_reported"),
    (_logged_in(loggedIn=False), ORG_ID, 5, "match"),
])
def test_script_status_checks_account_and_isolated_env(iso, capsys, ready_proxy, status, expected_org, code, org_check):
    fake_root = iso.root / "fake-claude"
    cli = _fake_claude(fake_root, status)
    iso.write({PROFILE: iso.cfg(proxy_url=ready_proxy, expected_org_id=expected_org)})

    rc, payload = _run_script(capsys, "status", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli))

    assert rc == code and payload["org_id_check"] == org_check
    assert payload["config_directory_matches"] is True
    assert payload["email_reported"] is True
    text = json.dumps(payload)
    assert EMAIL not in text and ORG_ID not in text and OTHER_ORG_ID not in text
    (call,) = _calls(fake_root)
    assert call["argv"] == ["auth", "status", "--json"]
    _assert_isolated_env(call["env"], iso, ready_proxy)


def test_script_status_rejects_cli_reporting_another_config_dir(iso, capsys, ready_proxy):
    fake_root = iso.root / "fake-claude"
    cli = _fake_claude(fake_root, _logged_in(configDirectory=str(iso.home / ".claude")))
    iso.write({PROFILE: iso.cfg(proxy_url=ready_proxy, expected_org_id=ORG_ID)})
    rc, payload = _run_script(capsys, "status", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli))
    assert rc == 5 and payload["config_directory_matches"] is False


def test_script_status_and_login_never_reach_cli_when_preflight_fails(iso, capsys, monkeypatch):
    fake_root = iso.root / "fake-claude"
    cli = _fake_claude(fake_root, _logged_in())
    iso.write({PROFILE: iso.cfg(proxy_url=f"http://127.0.0.1:{_closed_port()}")})
    rc, payload = _run_script(capsys, "status", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli))
    assert (rc, payload["stage"]) == (4, "egress")
    rc, payload = _run_script(
        capsys, "login", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli), "--email", EMAIL,
    )
    assert (rc, payload["stage"]) == (4, "egress")
    rc, payload = _run_script(
        capsys, "login", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli), "--email", "not-an-email",
    )
    assert (rc, payload["stage"]) == (2, "args")
    assert _calls(fake_root) == []


def test_script_login_runs_oauth_in_isolated_env_then_verifies(iso, capsys, ready_proxy):
    fake_root = iso.root / "fake-claude"
    cli = _fake_claude(fake_root, _logged_in())
    iso.write({PROFILE: iso.cfg(proxy_url=ready_proxy, expected_org_id=ORG_ID)})

    rc, payload = _run_script(
        capsys, "login", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(cli), "--email", EMAIL,
    )

    assert rc == 0 and payload["ok"] is True and payload["login_exit_code"] == 0
    assert EMAIL not in json.dumps(payload)
    login, status = _calls(fake_root)
    assert login["argv"] == ["auth", "login", "--claudeai", "--email", EMAIL]
    assert status["argv"] == ["auth", "status", "--json"]
    for call in (login, status):
        _assert_isolated_env(call["env"], iso, ready_proxy)

    failing_root = iso.root / "fake-claude-failing"
    failing = _fake_claude(failing_root, _logged_in(), login_rc=1)
    rc, payload = _run_script(capsys, "login", "--profile", PROFILE, "--env-file", "", "--claude-bin", str(failing))
    assert (rc, payload["stage"]) == (5, "claude_cli")
    assert [c["argv"][:2] for c in _calls(failing_root)] == [["auth", "login"]]


# ── (f) repository hygiene ───────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_operator_profile_state_is_gitignored_and_untracked():
    for rel in ("data/claude_profiles.json", "data/disabled_claude_profiles.json"):
        ignored = subprocess.run(["git", "check-ignore", "-q", rel], cwd=REPO_ROOT, check=False)
        assert ignored.returncode == 0, rel
    tracked = subprocess.run(
        ["git", "ls-files", "--", "data/claude_profiles.json", "data/disabled_claude_profiles.json"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )
    assert tracked.stdout.strip() == ""
