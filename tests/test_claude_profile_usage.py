"""Tests for V-1495: isolated corporate Claude profile `corp-claude` usage & history.

All credentials, proxy URLs, and usage payloads in this file are synthetic and
isolated under ``tmp_path``. Zero real tokens, zero live DBs, zero real network.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import expect

from app import claude_profiles as cp
from app import db
from app import provider_safety as ps
from app.routes import system
from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_v1328_quota_popover import _assert_fits, _mock_usage

PROFILE_ID = "corp-claude"
SYNTHETIC_ACCESS_TOKEN = "syn-corp-access-tok-9876543210"
SYNTHETIC_REFRESH_TOKEN = "syn-corp-refresh-tok-DO-NOT-USE"
PERSONAL_ACCESS_TOKEN = "syn-personal-access-tok-1111111111"
SYNTHETIC_PROXY_PASS = "syn-proxy-pw-xyz987"
SYNTHETIC_PROXY_URL = f"http://corpuser:{SYNTHETIC_PROXY_PASS}@127.0.0.1:18089"
BAN_PAYLOAD = "403 Forbidden: Your account has been disabled for violation of Terms of Service"

SAMPLE_USAGE = {
    "five_hour": {"utilization": 34.5, "resets_at": "2026-12-13T15:00:00Z"},
    "seven_day": {"utilization": 22.0, "resets_at": "2026-12-18T09:00:00Z"},
}


def _reset_caches() -> None:
    system._isolated_claude_usage_cache.clear()
    system._usage_cache.clear()
    system._usage_cache.update({"data": None, "ts": 0.0, "error": None, "failed_at": 0.0})
    system._codex_usage_cache.clear()
    system._codex_usage_cache.update({"data": None, "ts": 0.0, "failed_at": 0.0})
    system._grok_usage_cache.clear()
    system._grok_usage_cache.update({"data": None, "ts": 0.0, "failed_at": 0.0})
    system._last_snapshot_persisted_ts.clear()
    system._stale_logged.clear()


@pytest.fixture
def corp_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": PERSONAL_ACCESS_TOKEN, "rateLimitTier": "max_5x"}}),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir()
    profile_dir = tmp_path / "profiles" / PROFILE_ID
    profile_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "vps"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(state / "provider_accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(state / "claude_profiles.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(state / "disabled_providers.json"))
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)
    monkeypatch.delenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", raising=False)
    monkeypatch.delenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.delenv("CLAUDE_PROXY_URL", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    monkeypatch.setattr(system, "_CREDENTIALS_PATH", home / ".claude" / ".credentials.json")
    monkeypatch.setattr(system, "_USAGE_CACHE_FILE", state / "usage_cache.json")
    monkeypatch.setattr(db, "DB_PATH", state / "orchestra.db")
    db.init_db()

    cp.reset_claude_profiles_cache_for_tests()
    ps.reset_provider_safety_state_for_tests()
    _reset_caches()

    def write_profiles(profiles: dict) -> None:
        (state / "claude_profiles.json").write_text(
            json.dumps({"profiles": profiles}), encoding="utf-8",
        )
        cp.reset_claude_profiles_cache_for_tests()

    def write_creds(payload: dict | None = None) -> Path:
        path = profile_dir / ".credentials.json"
        data = payload if payload is not None else {
            "claudeAiOauth": {
                "accessToken": SYNTHETIC_ACCESS_TOKEN,
                "refreshToken": SYNTHETIC_REFRESH_TOKEN,
                "rateLimitTier": "team_corp",
            }
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def write_disabled(providers: list[str] | None = None, profile_latches: list[str] | None = None) -> None:
        payload: dict = {"disabled_providers": providers or []}
        if profile_latches is not None:
            payload["disabled_claude_profiles"] = profile_latches
        (state / "disabled_providers.json").write_text(json.dumps(payload), encoding="utf-8")

    yield {
        "home": home,
        "state": state,
        "profile_dir": profile_dir,
        "write_profiles": write_profiles,
        "write_creds": write_creds,
        "write_disabled": write_disabled,
    }

    cp.reset_claude_profiles_cache_for_tests()
    ps.reset_provider_safety_state_for_tests()
    _reset_caches()


def _default_profile_cfg(profile_dir: Path, **overrides) -> dict:
    cfg = {
        "display_name": "Claude Corp",
        "config_dir": str(profile_dir),
        "proxy_url": SYNTHETIC_PROXY_URL,
        "expected_country": "NL",
        "require_residential_proxy": True,
    }
    cfg.update(overrides)
    return cfg


# ── Backend unit tests ──────────────────────────────────────────────────────


def test_read_credentials_isolated_only_and_never_uses_personal_or_refresh(corp_env):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    profile = cp.get_claude_profile(PROFILE_ID)
    assert profile is not None

    # No profile creds yet -> MUST NOT fall back to personal ~/.claude/.credentials.json
    token, tier = system._read_claude_profile_oauth_credentials(profile)
    assert token is None and tier is None

    # Only refreshToken present -> MUST return None
    corp_env["write_creds"]({"claudeAiOauth": {"refreshToken": SYNTHETIC_REFRESH_TOKEN}})
    token, tier = system._read_claude_profile_oauth_credentials(profile)
    assert token is None and tier is None

    # Symlinked credentials file pointing to personal ~/.claude/.credentials.json -> refused
    creds_path = corp_env["profile_dir"] / ".credentials.json"
    creds_path.unlink()
    creds_path.symlink_to(corp_env["home"] / ".claude" / ".credentials.json")
    token, tier = system._read_claude_profile_oauth_credentials(profile)
    assert token is None and tier is None

    # Valid isolated credentials file -> reads only accessToken & rateLimitTier
    creds_path.unlink()
    corp_env["write_creds"]()
    token, tier = system._read_claude_profile_oauth_credentials(profile)
    assert token == SYNTHETIC_ACCESS_TOKEN
    assert tier == "team_corp"
    assert token != PERSONAL_ACCESS_TOKEN
    assert token != SYNTHETIC_REFRESH_TOKEN


@pytest.mark.asyncio
async def test_fetch_refuses_missing_proxy_with_zero_http_calls(corp_env, monkeypatch):
    corp_env["write_profiles"]({
        PROFILE_ID: _default_profile_cfg(
            corp_env["profile_dir"],
            proxy_url="",
            require_residential_proxy=False,
        )
    })
    http_called = False

    class _ExplodingClient:
        def __init__(self, *args, **kwargs):
            nonlocal http_called
            http_called = True
            raise AssertionError("httpx.AsyncClient must never be instantiated without proxy")

    monkeypatch.setattr(httpx, "AsyncClient", _ExplodingClient)
    monkeypatch.setattr(ps, "verify_provider_egress", AsyncMock(return_value={"ok": True}))

    with pytest.raises(ps.EgressSafetyError, match="residential proxy"):
        await system._fetch_claude_profile_usage(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)
    assert http_called is False


@pytest.mark.asyncio
async def test_fetch_refuses_when_egress_verification_fails_zero_http_calls(corp_env, monkeypatch):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    http_called = False

    class _ExplodingClient:
        def __init__(self, *args, **kwargs):
            nonlocal http_called
            http_called = True
            raise AssertionError("httpx.AsyncClient must not run when verify_provider_egress raises")

    egress_mock = AsyncMock(side_effect=ps.EgressSafetyError("wrong country US != NL"))
    monkeypatch.setattr(ps, "verify_provider_egress", egress_mock)
    monkeypatch.setattr(httpx, "AsyncClient", _ExplodingClient)

    with pytest.raises(ps.EgressSafetyError, match="wrong country"):
        await system._fetch_claude_profile_usage(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)
    egress_mock.assert_awaited_once_with("claude", profile_id=PROFILE_ID)
    assert http_called is False


@pytest.mark.asyncio
async def test_fetch_uses_profile_proxy_trust_env_false_and_verify_egress(corp_env, monkeypatch):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    captured: dict = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            captured["url"] = url
            captured["headers"] = headers
            return httpx.Response(200, json=SAMPLE_USAGE, request=httpx.Request("GET", url))

    egress_mock = AsyncMock(return_value={"ok": True, "profile_id": PROFILE_ID})
    monkeypatch.setattr(ps, "verify_provider_egress", egress_mock)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    result = await system._fetch_claude_profile_usage(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)

    assert result == SAMPLE_USAGE
    egress_mock.assert_awaited_once_with("claude", profile_id=PROFILE_ID)
    assert captured["client_kwargs"]["proxy"] == SYNTHETIC_PROXY_URL
    assert captured["client_kwargs"]["trust_env"] is False
    assert captured["url"] == "https://api.anthropic.com/api/oauth/usage"
    assert captured["headers"]["anthropic-beta"] == "oauth-2025-04-20"
    assert captured["headers"]["Authorization"] == f"Bearer {SYNTHETIC_ACCESS_TOKEN}"


@pytest.mark.asyncio
async def test_ban_on_corp_trips_only_profile_latch_not_personal_claude(corp_env, monkeypatch):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    corp_env["write_disabled"](providers=[], profile_latches=[])

    class _BannedClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            return httpx.Response(403, text=BAN_PAYLOAD, request=httpx.Request("GET", url))

    monkeypatch.setattr(ps, "verify_provider_egress", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(httpx, "AsyncClient", _BannedClient)

    with pytest.raises(httpx.HTTPStatusError):
        await system._fetch_claude_profile_usage(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)

    assert cp.is_claude_profile_disabled(PROFILE_ID) is True
    assert system.is_provider_disabled("claude") is False


@pytest.mark.asyncio
async def test_corp_usage_independent_of_personal_claude_latch(corp_env, monkeypatch):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    corp_env["write_creds"]()
    # Disable personal claude, codex, grok, antigravity — isolated-claude MUST still fetch!
    corp_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    fetch_mock = AsyncMock(return_value=SAMPLE_USAGE)
    personal_fetch_mock = AsyncMock(side_effect=AssertionError("personal claude must not be fetched"))
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", fetch_mock)
    monkeypatch.setattr(system, "_fetch_anthropic_usage", personal_fetch_mock)
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())

    data = await system._get_usage_data()

    assert data["anthropic"] is None
    assert data["isolated_claude_configured"] is True
    assert data["isolated_claude_label"] == "Claude Corp"
    assert data["isolated_claude"]["fetched_at"] > 0
    assert data["isolated_claude"] == {
        **SAMPLE_USAGE, "profile_id": PROFILE_ID, "display_name": "Claude Corp",
        "badge": "", "fetched_at": data["isolated_claude"]["fetched_at"],
    }
    assert data["isolated_claude_error"] is None
    assert data["openrouter"] is not None
    fetch_mock.assert_awaited_once_with(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)

    # Now disable isolated-claude profile latch -> stops fetching and marks unconfigured
    cp.set_claude_profile_disabled(PROFILE_ID, True)
    fetch_mock.reset_mock()
    data_disabled = await system._get_usage_data(force_refresh=True)
    assert data_disabled["isolated_claude_configured"] is False
    assert data_disabled["isolated_claude"] is None
    assert data_disabled["isolated_claude_error"] is None
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_dashboard_selects_first_eligible_account_and_does_not_reuse_another_login(corp_env, monkeypatch):
    cfg = corp_env["state"] / "provider_accounts.json"
    accounts = {
        name: _default_profile_cfg(
            corp_env["profile_dir"].parent / name, provider="claude", badge="Corp",
            display_name="Subscription", allow_dashboard=name != "hidden", disabled=name == "off",
        )
        for name in ("hidden", "off", "latched", PROFILE_ID, "backup")
    }
    cfg.write_text(json.dumps({"accounts": accounts}))
    cp.reset_claude_profiles_cache_for_tests()
    corp_env["write_creds"]()
    corp_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])
    cp.set_claude_profile_disabled("latched", True)
    fetch = AsyncMock(return_value=SAMPLE_USAGE)
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", fetch)
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())
    data = await system._get_usage_data()
    fetch.assert_awaited_once_with(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)
    assert data["isolated_claude_label"] == "Claude Corp"
    assert data["isolated_claude"]["badge"] == "Corp"
    assert data["isolated_claude"]["display_name"] == "Subscription"
    assert "isolated_claude" in system._quota_observation_from_cache()["providers"]

    cp.set_claude_profile_disabled(PROFILE_ID, True)
    assert system._dashboard_claude_account().account_id == "backup"
    assert "isolated_claude" not in system._quota_observation_from_cache()["providers"]
    data = await system._get_usage_data()
    assert data["isolated_claude"] is None
    assert data["isolated_claude_error"] == "no OAuth credentials"
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_snapshot_and_history_persist_corp_without_clobbering_personal_columns(corp_env, monkeypatch):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    corp_env["write_creds"]()
    corp_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    # 1. Normalized provider snapshot shape matches anthropic window contract
    account = system._dashboard_claude_account()
    cache = system._isolated_cache(account)
    cache.update(data=SAMPLE_USAGE, ts=time.time())
    normalized = system._provider_usage_snapshot(
        None, None, None, isolated_claude=system._isolated_payload(account, cache),
    )
    assert "anthropic" not in normalized
    assert normalized["isolated_claude"] == {
        "profile_id": PROFILE_ID,
        "label": "Claude Corp",
        "windows": [
            {"id": "five_hour", "label": "5h", "utilization": 34.5, "window_minutes": 300, "resets_at": "2026-12-13T15:00:00Z"},
            {"id": "seven_day", "label": "7d", "utilization": 22.0, "window_minutes": 10080, "resets_at": "2026-12-18T09:00:00Z"},
        ],
    }

    # 2. _collect_usage_snapshot(respect_idle=True) persists newer cached observation
    monkeypatch.setattr(system, "_sync_external_mux_antigravity_quota", AsyncMock())
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", AsyncMock(side_effect=AssertionError("should use newer cache")))

    with monkeypatch.context() as transient:
        def fail_save(*args, **kwargs):
            raise OSError("storage unavailable")

        transient.setattr(db, "usage_save_snapshot", fail_save)
        with pytest.raises(OSError, match="storage unavailable"):
            await system._collect_usage_snapshot(respect_idle=True)
    # Retry the same observation once, then avoid duplicate samples.
    await system._collect_usage_snapshot(respect_idle=True)
    await system._collect_usage_snapshot(respect_idle=True)

    # 3. _collect_usage_snapshot(respect_idle=True) polls on TTL expiry and persists fresh row
    updated_usage = {
        "five_hour": {"utilization": 41.0, "resets_at": "2026-12-13T15:00:00Z"},
        "seven_day": {"utilization": 24.0, "resets_at": "2026-12-18T09:00:00Z"},
    }
    cache["ts"] = time.time() - system._USAGE_CACHE_TTL - 10
    ttl_fetch = AsyncMock(return_value=updated_usage)
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", ttl_fetch)

    await system._collect_usage_snapshot(respect_idle=True)
    ttl_fetch.assert_awaited_once_with(PROFILE_ID, SYNTHETIC_ACCESS_TOKEN)

    with db._conn() as conn:
        rows = conn.execute(
            "SELECT five_hour_pct, seven_day_pct, provider_usage FROM usage_snapshots ORDER BY id ASC"
        ).fetchall()
    assert len(rows) == 2
    for row in rows:
        # Personal anthropic columns MUST stay NULL — never overwritten by isolated_claude!
        assert row["five_hour_pct"] is None
        assert row["seven_day_pct"] is None
        providers = json.loads(row["provider_usage"])
        assert "anthropic" not in providers
        assert providers["isolated_claude"]["label"] == "Claude Corp"
        assert [w["id"] for w in providers["isolated_claude"]["windows"]] == ["five_hour", "seven_day"]
    assert json.loads(rows[0]["provider_usage"])["isolated_claude"]["windows"][0]["utilization"] == 34.5
    assert json.loads(rows[1]["provider_usage"])["isolated_claude"]["windows"][0]["utilization"] == 41.0

    # Old profile-specific keys are mapped on read without rewriting the database.
    history = system.usage_history_data(hours=24, step_minutes=5)
    assert any("isolated_claude" in row.get("providers", {}) for row in history["rows"])
    legacy = PROFILE_ID.replace("-", "_")
    with db._conn() as conn:
        conn.execute("UPDATE usage_snapshots SET provider_usage = ?", (
            json.dumps({legacy: {"label": "Old label", "windows": normalized["isolated_claude"]["windows"]}}),
        ))
    migrated = system.usage_history_data(hours=24, step_minutes=5)["rows"]
    assert migrated and all(legacy not in row["providers"] for row in migrated)
    assert migrated[0]["providers"]["isolated_claude"]["label"] == "Claude Corp"
    assert migrated[0]["providers"]["isolated_claude"]["windows"] == normalized["isolated_claude"]["windows"]
    with db._conn() as conn:
        assert legacy in json.loads(conn.execute("SELECT provider_usage FROM usage_snapshots").fetchone()[0])


@pytest.mark.asyncio
async def test_api_usage_and_error_logs_never_leak_token_or_proxy_secret(corp_env, monkeypatch, caplog):
    corp_env["write_profiles"]({PROFILE_ID: _default_profile_cfg(corp_env["profile_dir"])})
    corp_env["write_creds"]()
    corp_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    leaky_error = RuntimeError(
        f"proxy connect failed via {SYNTHETIC_PROXY_URL} with Bearer {SYNTHETIC_ACCESS_TOKEN}"
    )
    monkeypatch.setattr(system, "_fetch_claude_profile_usage", AsyncMock(side_effect=leaky_error))
    monkeypatch.setattr(system, "_refresh_antigravity_usage", AsyncMock())
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())
    monkeypatch.setattr(system, "is_owner_mode", lambda: True)

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        payload = await system.get_usage()

    assert payload["isolated_claude_configured"] is True
    assert payload["isolated_claude"] is None
    assert payload["isolated_claude_error"] is not None
    assert payload["openrouter"] is not None

    serialized = json.dumps(payload, ensure_ascii=False)
    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (SYNTHETIC_ACCESS_TOKEN, SYNTHETIC_REFRESH_TOKEN, SYNTHETIC_PROXY_PASS, PERSONAL_ACCESS_TOKEN):
        assert secret not in serialized
        assert secret not in combined_logs


# ── Browser / Playwright tests ──────────────────────────────────────────────


def _mock_corp_page(page, *, badge="Corp", usage_override: dict | None = None, history_rows: list | None = None):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    five_h_reset = (now + timedelta(hours=2, minutes=15)).isoformat()
    seven_d_reset = (now + timedelta(days=3, hours=4)).isoformat()

    usage = {
        "antigravity": {},
        "antigravity_5h": {},
        "anthropic": None,
        "codex": {
            "primary": {"utilization": 18, "window_minutes": 10080, "resets_at": seven_d_reset},
        },
        "grok": None,
        "isolated_claude_configured": True,
        "isolated_claude_label": "Claude Corp" if badge else "Unused",
        "isolated_claude": {
            "profile_id": PROFILE_ID, "badge": badge,
            "display_name": "Other display name" if badge else "Claude Corp",
            "five_hour": {"utilization": 34, "resets_at": five_h_reset},
            "seven_day": {"utilization": 22, "resets_at": seven_d_reset},
        },
        "isolated_claude_error": None,
        "openrouter": {
            "available": True,
            "daily": {"count": 5, "limit": 1000},
            "minute": {"count": 1, "limit": 20},
        },
        "disabled_providers": ["claude", "grok", "antigravity"],
        "orchestra": {},
    }
    if usage_override:
        usage.update(usage_override)

    if history_rows is None:
        history_rows = []
        for idx, lag_min in enumerate((180, 150, 120, 90, 60, 30, 0)):
            ts = (now - timedelta(minutes=lag_min)).isoformat()
            history_rows.append({
                "ts": ts,
                "providers": {
                    "isolated_claude": {
                        "label": "Claude Corp",
                        "windows": [
                            {"id": "five_hour", "label": "5h", "utilization": 10 + idx * 4,
                             "window_minutes": 300, "resets_at": five_h_reset},
                            {"id": "seven_day", "label": "7d", "utilization": 16 + idx,
                             "window_minutes": 10080, "resets_at": seven_d_reset},
                        ],
                    }
                },
            })

    def serve(route):
        parsed = urlsplit(route.request.url)
        if parsed.path == "/api/usage":
            route.fulfill(json=usage)
        elif parsed.path == "/api/usage/history":
            oldest = history_rows[0]["ts"] if history_rows else ""
            route.fulfill(json={"step_minutes": 30, "oldest_ts": oldest, "rows": history_rows})
        elif parsed.path == "/api/usage/quota-map":
            route.fulfill(json={"data_available": False, "buckets": []})
        else:
            route.fallback()

    page.route("**/api/usage**", serve)


@pytest.mark.browser
@pytest.mark.parametrize("width,height", [(1280, 800), (1440, 900)])
def test_corp_chip_replaces_openrouter_and_popover_shows_history(dashboard_browser, width, height):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": width, "height": height})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_corp_page(page, badge="Corp" if width == 1280 else "")
        _goto_dashboard(page, "ru")

        # Top bar renders Claude Corp and does NOT render OpenRouter
        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-claude"]')
        expect(chip).to_have_count(1)
        expect(chip).to_be_visible()
        expect(page.locator('#usage-bar [data-usage-compact-provider="openrouter"]')).to_have_count(0)

        chip_text = chip.inner_text()
        assert "Claude Corp" in chip_text
        assert "34%" in chip_text
        assert "22%" in chip_text
        assert "2h" in chip_text or "3d" in chip_text

        # Click opens focused popover with 5h/7d breakdown + SVG history sparklines
        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-claude"]')
        expect(popover).to_be_visible()
        expect(popover.locator('[data-usage-provider="isolated-claude"]')).to_have_count(1)
        expect(popover.locator('[data-usage-provider="openrouter"]')).to_have_count(0)
        expect(popover.locator('[data-usage-history="isolated_claude"]')).to_have_count(1)
        expect(popover.locator('[data-usage-history="isolated_claude"] svg')).to_have_count(2)
        expect(popover.locator('[data-usage-series="isolated_claude:five_hour"]')).to_have_count(1)
        expect(popover.locator('[data-usage-series="isolated_claude:seven_day"]')).to_have_count(1)

        pop_text = popover.inner_text()
        assert "Claude Corp" in pop_text
        assert "34%" in pop_text
        assert "22%" in pop_text
        assert "Сброс (Крск)" in pop_text

        _assert_fits(popover, width, height)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_corp_chip_unavailable_shows_no_data_not_zero_and_handles_sparse_history(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        # Single history point -> must render explicit message, not crash or draw broken SVG
        single_row = [{
            "ts": now.isoformat(),
            "providers": {
                "isolated_claude": {
                    "label": "Claude Corp",
                    "windows": [
                        {"id": "five_hour", "label": "5h", "utilization": 15,
                         "window_minutes": 300, "resets_at": (now + timedelta(hours=3)).isoformat()},
                        {"id": "seven_day", "label": "7d", "utilization": 10,
                         "window_minutes": 10080, "resets_at": (now + timedelta(days=5)).isoformat()},
                    ],
                }
            },
        }]
        _mock_corp_page(
            page,
            usage_override={
                "isolated_claude": None,
                "isolated_claude_configured": True,
                "isolated_claude_error": "temporary timeout",
            },
            history_rows=single_row,
        )
        _goto_dashboard(page, "ru")

        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-claude"]')
        expect(chip).to_have_count(1)
        expect(chip).to_contain_text("Claude Corp")
        expect(chip.locator(".usage-no-data")).to_have_text("нет данных")
        assert "0%" not in chip.inner_text()

        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-claude"]')
        expect(popover).to_be_visible()
        expect(popover).to_contain_text("temporary timeout")
        expect(popover.locator('[data-usage-history="isolated_claude"]')).to_contain_text("Мало точек")
        _assert_fits(popover, 1280, 800)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_corp_chip_hidden_when_unconfigured_and_gate_chip_positioned_after_corp(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_usage(page)
        _goto_dashboard(page, "ru")
        # DOMContentLoaded can precede both async usage responses. Check the
        # order and the negative assertions below only after the bar has rendered.
        expect(page.locator('#usage-bar [data-usage-compact-provider="codex"]')).to_be_visible()
        order = page.evaluate(
            """() => [...document.querySelectorAll('#usage-bar [data-usage-compact-provider]')]
                .map(el => el.dataset.usageCompactProvider)"""
        )
        assert "openrouter" not in order
        assert "isolated-claude" in order
        if "gate" in order:
            assert order.index("gate") == order.index("isolated-claude") + 1
    finally:
        page.close()

    page2 = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_corp_page(
            page2,
            usage_override={"isolated_claude": None, "isolated_claude_configured": False},
            history_rows=[],
        )
        _goto_dashboard(page2, "ru")
        expect(page2.locator('#usage-bar [data-usage-compact-provider="codex"]')).to_be_visible()
        expect(page2.locator('#usage-bar [data-usage-compact-provider="isolated-claude"]')).to_have_count(0)
        expect(page2.locator('#usage-bar [data-usage-compact-provider="openrouter"]')).to_have_count(0)
    finally:
        page2.close()
