"""Tests for V-1523: isolated Codex account usage polling, history persistence, and dashboard UI.

All credentials, proxy URLs, workspace IDs, and usage payloads in this file are
synthetic and isolated under ``tmp_path``. Zero real tokens, zero live DBs, zero real network.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import expect

from app import db
from app import provider_accounts as pa
from app import provider_safety as ps
from app.routes import system
from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_v1328_quota_popover import _assert_fits

ACCOUNT_ID = "corp-codex"
WORKSPACE_ID = "ws-test-123"
SYNTHETIC_ACCESS_TOKEN = "syn-codex-access-tok-9876543210"
SYNTHETIC_REFRESH_TOKEN = "syn-codex-refresh-tok-DO-NOT-USE"
PERSONAL_ACCESS_TOKEN = "syn-personal-codex-tok-1111111111"
SYNTHETIC_PROXY_PASS = "syn-codex-proxy-pw-xyz987"
SYNTHETIC_PROXY_IP = "198.51.100.42"
SYNTHETIC_PROXY_URL = f"http://codexuser:{SYNTHETIC_PROXY_PASS}@{SYNTHETIC_PROXY_IP}:18089"
SYNTHETIC_EMAIL = "worker@example.test"
BAN_PAYLOAD = "403 Forbidden: Your account has been disabled for violation of Terms of Service"

SAMPLE_WHAM_USAGE = {
    "plan_type": "team",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {
            "used_percent": 34.5,
            "limit_window_seconds": 18000,
            "reset_after_seconds": 7200,
            "reset_at": 1797174000,
        },
        "secondary_window": {
            "used_percent": 22.0,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 300000,
            "reset_at": 1797584400,
        },
    },
}

SAMPLE_NORMALIZED_USAGE = {
    "five_hour": {
        "utilization": 34.5,
        "window_minutes": 300,
        "resets_at": "2026-12-13T15:00:00Z",
    },
    "seven_day": {
        "utilization": 22,
        "window_minutes": 10080,
        "resets_at": "2026-12-18T09:00:00Z",
    },
    "plan_type": "team",
}


def _make_jwt(**claims) -> str:
    payload = json.dumps({"https://issuer.test/auth": claims}).encode("utf-8")
    return "hdr." + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=") + ".sig"


def _reset_caches() -> None:
    system._isolated_codex_usage_cache.clear()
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
def codex_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": PERSONAL_ACCESS_TOKEN, "account_id": "ws-personal"}}),
        encoding="utf-8",
    )
    state = tmp_path / "state"
    state.mkdir()
    profile_dir = tmp_path / "profiles" / ACCOUNT_ID
    profile_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "vps"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(state / "provider_accounts.json"))
    monkeypatch.setenv("ORCHESTRA_CLAUDE_PROFILES_FILE", str(state / "claude_profiles.json"))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(state / "disabled_providers.json"))
    monkeypatch.delenv("ORCHESTRA_DISABLED_PROVIDERS", raising=False)
    monkeypatch.delenv("ORCHESTRA_DISABLED_CLAUDE_PROFILES", raising=False)
    monkeypatch.delenv("ORCHESTRA_RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.delenv("CODEX_PROXY_URL", raising=False)

    monkeypatch.setattr(system, "_USAGE_CACHE_FILE", state / "usage_cache.json")
    monkeypatch.setattr(db, "DB_PATH", state / "orchestra.db")
    db.init_db()

    pa.reset_provider_accounts_cache_for_tests()
    ps.reset_provider_safety_state_for_tests()
    _reset_caches()

    def write_accounts(accounts: dict) -> None:
        (state / "provider_accounts.json").write_text(
            json.dumps({"accounts": accounts}), encoding="utf-8",
        )
        pa.reset_provider_accounts_cache_for_tests()

    def write_auth(payload: dict | None = None, *, target_dir: Path | None = None) -> Path:
        root = target_dir or profile_dir
        root.mkdir(parents=True, exist_ok=True)
        path = root / "auth.json"
        data = payload if payload is not None else {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": SYNTHETIC_ACCESS_TOKEN,
                "refresh_token": SYNTHETIC_REFRESH_TOKEN,
                "account_id": WORKSPACE_ID,
            },
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def write_disabled(providers: list[str] | None = None) -> None:
        (state / "disabled_providers.json").write_text(
            json.dumps({"disabled_providers": providers or []}), encoding="utf-8",
        )

    yield {
        "home": home,
        "state": state,
        "profile_dir": profile_dir,
        "write_accounts": write_accounts,
        "write_auth": write_auth,
        "write_disabled": write_disabled,
    }

    pa.reset_provider_accounts_cache_for_tests()
    ps.reset_provider_safety_state_for_tests()
    _reset_caches()


def _default_codex_cfg(profile_dir: Path, **overrides) -> dict:
    cfg = {
        "provider": "codex",
        "display_name": "Codex Team",
        "badge": "Team",
        "auth_home": str(profile_dir),
        "proxy_url": SYNTHETIC_PROXY_URL,
        "expected_country": "NL",
        "expected_workspace_id": WORKSPACE_ID,
    }
    cfg.update(overrides)
    return cfg


# ── Backend unit tests ──────────────────────────────────────────────────────


def test_read_codex_credentials_isolated_only_and_never_uses_personal_or_refresh(codex_env):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
    account = pa.get_provider_account(ACCOUNT_ID)
    assert account is not None

    # No isolated auth.json yet -> MUST NOT fall back to personal ~/.codex/auth.json
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # Only refresh_token present -> MUST return None
    codex_env["write_auth"]({"auth_mode": "chatgpt", "tokens": {"refresh_token": SYNTHETIC_REFRESH_TOKEN, "account_id": WORKSPACE_ID}})
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # Symlinked auth.json pointing to personal ~/.codex/auth.json -> refused
    auth_path = codex_env["profile_dir"] / "auth.json"
    auth_path.unlink()
    auth_path.symlink_to(codex_env["home"] / ".codex" / "auth.json")
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # Hardlinked auth.json -> refused
    auth_path.unlink()
    auth_path.hardlink_to(codex_env["home"] / ".codex" / "auth.json")
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # Workspace mismatch -> refused fail-closed
    auth_path.unlink()
    codex_env["write_auth"]({"auth_mode": "chatgpt", "tokens": {"access_token": SYNTHETIC_ACCESS_TOKEN, "account_id": "ws-wrong"}})
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # API key present -> refused
    codex_env["write_auth"]({
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": "syn-key-not-allowed",
        "tokens": {"access_token": SYNTHETIC_ACCESS_TOKEN, "account_id": WORKSPACE_ID},
    })
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token is None and ws is None

    # Valid isolated auth.json -> reads only access_token & workspace id
    codex_env["write_auth"]()
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token == SYNTHETIC_ACCESS_TOKEN
    assert ws == WORKSPACE_ID
    assert token != PERSONAL_ACCESS_TOKEN
    assert token != SYNTHETIC_REFRESH_TOKEN

    # Valid JWT with workspace/plan pins
    codex_env["write_accounts"]({
        ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"], expected_plan_type="team"),
    })
    account = pa.get_provider_account(ACCOUNT_ID)
    jwt_tok = _make_jwt(chatgpt_account_id=WORKSPACE_ID, chatgpt_plan_type="team")
    codex_env["write_auth"]({"auth_mode": "chatgpt", "tokens": {"access_token": jwt_tok}})
    token, ws = system._read_codex_account_oauth_credentials(account)
    assert token == jwt_tok
    assert ws == WORKSPACE_ID


@pytest.mark.asyncio
async def test_fetch_refuses_missing_proxy_with_zero_http_calls(codex_env, monkeypatch):
    codex_env["write_accounts"]({
        ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"], proxy_url=""),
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
        await system._fetch_codex_account_usage(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)
    assert http_called is False


@pytest.mark.asyncio
async def test_fetch_refuses_when_egress_verification_fails_zero_http_calls(codex_env, monkeypatch):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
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
        await system._fetch_codex_account_usage(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)
    egress_mock.assert_awaited_once_with("codex", account_id=ACCOUNT_ID, proxy_url=SYNTHETIC_PROXY_URL)
    assert http_called is False


@pytest.mark.asyncio
async def test_fetch_uses_account_proxy_trust_env_false_verify_egress_and_wham_usage(codex_env, monkeypatch):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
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
            return httpx.Response(200, json=SAMPLE_WHAM_USAGE, request=httpx.Request("GET", url))

    egress_mock = AsyncMock(return_value={"ok": True, "account_id": ACCOUNT_ID})
    monkeypatch.setattr(ps, "verify_provider_egress", egress_mock)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    result = await system._fetch_codex_account_usage(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)

    egress_mock.assert_awaited_once_with("codex", account_id=ACCOUNT_ID, proxy_url=SYNTHETIC_PROXY_URL)
    assert captured["client_kwargs"]["proxy"] == SYNTHETIC_PROXY_URL
    assert captured["client_kwargs"]["trust_env"] is False
    assert captured["url"] == "https://chatgpt.com/backend-api/wham/usage"
    assert captured["headers"]["Authorization"] == f"Bearer {SYNTHETIC_ACCESS_TOKEN}"
    assert captured["headers"]["ChatGPT-Account-Id"] == WORKSPACE_ID
    assert result["plan_type"] == "team"
    assert result["five_hour"]["utilization"] == 34.5
    assert result["five_hour"]["window_minutes"] == 300
    assert result["five_hour"]["resets_at"].endswith("Z")
    assert result["seven_day"]["utilization"] == 22
    assert result["seven_day"]["window_minutes"] == 10080
    assert result["seven_day"]["resets_at"].endswith("Z")


@pytest.mark.asyncio
async def test_ban_on_isolated_codex_trips_only_account_latch_not_personal_codex(codex_env, monkeypatch):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
    codex_env["write_disabled"](providers=[])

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
        await system._fetch_codex_account_usage(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)

    assert pa.is_provider_account_disabled(ACCOUNT_ID) is True
    assert system.is_provider_disabled("codex") is False


@pytest.mark.asyncio
async def test_isolated_codex_usage_independent_of_personal_codex_latch(codex_env, monkeypatch):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
    codex_env["write_auth"]()
    # Disable personal claude, codex, grok, antigravity — isolated_codex MUST still fetch!
    codex_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    fetch_mock = AsyncMock(return_value=SAMPLE_NORMALIZED_USAGE)
    personal_fetch_mock = AsyncMock(side_effect=AssertionError("personal codex must not be fetched"))
    monkeypatch.setattr(system, "_fetch_codex_account_usage", fetch_mock)
    monkeypatch.setattr(system, "_fetch_codex_usage", personal_fetch_mock)
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())

    data = await system._get_usage_data()

    assert data["codex"] is None
    assert data["isolated_codex_configured"] is True
    assert data["isolated_codex_label"] == "Codex Team"
    assert data["isolated_codex"]["fetched_at"] > 0
    assert data["isolated_codex"] == {
        **SAMPLE_NORMALIZED_USAGE,
        "profile_id": ACCOUNT_ID,
        "display_name": "Codex Team",
        "badge": "Team",
        "label": "Codex Team",
        "resets_at": SAMPLE_NORMALIZED_USAGE["five_hour"]["resets_at"],
        "fetched_at": data["isolated_codex"]["fetched_at"],
    }
    assert data["isolated_codex_error"] is None
    fetch_mock.assert_awaited_once_with(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)

    # Now disable isolated Codex account latch -> stops fetching and marks unconfigured
    pa.set_provider_account_disabled(ACCOUNT_ID, True)
    fetch_mock.reset_mock()
    data_disabled = await system._get_usage_data(force_refresh=True)
    assert data_disabled["isolated_codex_configured"] is False
    assert data_disabled["isolated_codex"] is None
    assert data_disabled["isolated_codex_error"] is None
    assert data_disabled["isolated_codex_label"] is None
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_dashboard_selects_first_eligible_codex_account_and_does_not_reuse_another_login(codex_env, monkeypatch):
    accounts = {
        name: _default_codex_cfg(
            codex_env["profile_dir"].parent / name,
            badge="Team",
            display_name="Workspace Subscription",
            allow_dashboard=name != "hidden",
            disabled=name == "off",
        )
        for name in ("hidden", "off", "latched", ACCOUNT_ID, "backup")
    }
    codex_env["write_accounts"](accounts)
    codex_env["write_auth"]()
    codex_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])
    pa.set_provider_account_disabled("latched", True)

    fetch = AsyncMock(return_value=SAMPLE_NORMALIZED_USAGE)
    monkeypatch.setattr(system, "_fetch_codex_account_usage", fetch)
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())

    data = await system._get_usage_data()
    fetch.assert_awaited_once_with(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)
    assert data["isolated_codex_label"] == "Codex Team"
    assert data["isolated_codex"]["badge"] == "Team"
    assert data["isolated_codex"]["display_name"] == "Workspace Subscription"
    assert "isolated_codex" in system._quota_observation_from_cache()["providers"]

    # Disable corp-codex -> dynamically selects backup without reusing corp-codex's cached payload
    pa.set_provider_account_disabled(ACCOUNT_ID, True)
    assert system._dashboard_codex_account().account_id == "backup"
    assert "isolated_codex" not in system._quota_observation_from_cache()["providers"]
    data = await system._get_usage_data()
    assert data["isolated_codex"] is None
    assert data["isolated_codex_error"] == "no OAuth credentials"
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_snapshot_and_history_persist_isolated_codex_without_clobbering_personal_columns(codex_env, monkeypatch):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
    codex_env["write_auth"]()
    codex_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    # 1. Normalized provider snapshot shape matches isolated window contract
    account = system._dashboard_codex_account()
    cache = system._isolated_codex_cache(account)
    cache.update(data=SAMPLE_NORMALIZED_USAGE, ts=time.time())
    normalized = system._provider_usage_snapshot(
        None, None, None, isolated_codex=system._isolated_codex_payload(account, cache),
    )
    assert "codex" not in normalized
    assert "anthropic" not in normalized
    assert normalized["isolated_codex"] == {
        "profile_id": ACCOUNT_ID,
        "label": "Codex Team",
        "windows": [
            {"id": "five_hour", "label": "5h", "utilization": 34.5, "window_minutes": 300, "resets_at": "2026-12-13T15:00:00Z"},
            {"id": "seven_day", "label": "7d", "utilization": 22, "window_minutes": 10080, "resets_at": "2026-12-18T09:00:00Z"},
        ],
    }

    # 2. _collect_usage_snapshot(respect_idle=True) persists newer cached observation
    monkeypatch.setattr(system, "_sync_external_mux_antigravity_quota", AsyncMock())
    monkeypatch.setattr(system, "_fetch_codex_account_usage", AsyncMock(side_effect=AssertionError("should use newer cache")))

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
        "five_hour": {"utilization": 41.0, "window_minutes": 300, "resets_at": "2026-12-13T15:00:00Z"},
        "seven_day": {"utilization": 24, "window_minutes": 10080, "resets_at": "2026-12-18T09:00:00Z"},
        "plan_type": "team",
    }
    cache["ts"] = time.time() - system._USAGE_CACHE_TTL - 10
    ttl_fetch = AsyncMock(return_value=updated_usage)
    monkeypatch.setattr(system, "_fetch_codex_account_usage", ttl_fetch)

    await system._collect_usage_snapshot(respect_idle=True)
    ttl_fetch.assert_awaited_once_with(ACCOUNT_ID, SYNTHETIC_ACCESS_TOKEN, WORKSPACE_ID)

    with db._conn() as conn:
        rows = conn.execute(
            "SELECT five_hour_pct, seven_day_pct, provider_usage FROM usage_snapshots ORDER BY id ASC"
        ).fetchall()
    assert len(rows) == 2
    for row in rows:
        # Personal columns MUST stay NULL and personal codex MUST stay absent!
        assert row["five_hour_pct"] is None
        assert row["seven_day_pct"] is None
        providers = json.loads(row["provider_usage"])
        assert "codex" not in providers
        assert "anthropic" not in providers
        assert providers["isolated_codex"]["label"] == "Codex Team"
        assert [w["id"] for w in providers["isolated_codex"]["windows"]] == ["five_hour", "seven_day"]
    assert json.loads(rows[0]["provider_usage"])["isolated_codex"]["windows"][0]["utilization"] == 34.5
    assert json.loads(rows[1]["provider_usage"])["isolated_codex"]["windows"][0]["utilization"] == 41.0

    # History exposes isolated_codex series and drops rows belonging to another profile_id
    history = system.usage_history_data(hours=24, step_minutes=5)
    assert any("isolated_codex" in row.get("providers", {}) for row in history["rows"])
    with db._conn() as conn:
        conn.execute("UPDATE usage_snapshots SET provider_usage = ?", (
            json.dumps({
                "isolated_codex": {
                    "profile_id": "other-codex",
                    "label": "Other",
                    "windows": normalized["isolated_codex"]["windows"],
                }
            }),
        ))
    filtered = system.usage_history_data(hours=24, step_minutes=5)["rows"]
    assert all("isolated_codex" not in row["providers"] for row in filtered)


@pytest.mark.asyncio
async def test_api_usage_and_error_logs_never_leak_tokens_emails_ips_or_paths(codex_env, monkeypatch, caplog):
    codex_env["write_accounts"]({ACCOUNT_ID: _default_codex_cfg(codex_env["profile_dir"])})
    codex_env["write_auth"]()
    codex_env["write_disabled"](providers=["claude", "codex", "grok", "antigravity"])

    leaky_error = RuntimeError(
        f"proxy connect failed via {SYNTHETIC_PROXY_URL} for {SYNTHETIC_EMAIL} "
        f"workspace={WORKSPACE_ID} file={codex_env['profile_dir'] / 'auth.json'} "
        f"with Bearer {SYNTHETIC_ACCESS_TOKEN}"
    )
    monkeypatch.setattr(system, "_fetch_codex_account_usage", AsyncMock(side_effect=leaky_error))
    monkeypatch.setattr(system, "_refresh_antigravity_usage", AsyncMock())
    monkeypatch.setattr(system, "_maybe_refresh_openrouter_reconciliation", AsyncMock())
    monkeypatch.setattr(system, "is_owner_mode", lambda: True)

    with caplog.at_level(logging.WARNING, logger="orchestra.system"):
        payload = await system.get_usage()

    assert payload["isolated_codex_configured"] is True
    assert payload["isolated_codex"] is None
    assert payload["isolated_codex_error"] is not None

    serialized = json.dumps(payload, ensure_ascii=False)
    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (
        SYNTHETIC_ACCESS_TOKEN,
        SYNTHETIC_REFRESH_TOKEN,
        SYNTHETIC_PROXY_PASS,
        SYNTHETIC_PROXY_IP,
        SYNTHETIC_EMAIL,
        WORKSPACE_ID,
        str(codex_env["profile_dir"]),
        PERSONAL_ACCESS_TOKEN,
    ):
        assert secret not in serialized
        assert secret not in combined_logs


# ── Browser / Playwright tests ──────────────────────────────────────────────


def _mock_isolated_codex_page(
    page,
    *,
    badge="Team",
    usage_override: dict | None = None,
    history_rows: list | None = None,
):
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
        "isolated_claude_configured": False,
        "isolated_claude": None,
        "isolated_claude_error": None,
        "isolated_codex_configured": True,
        "isolated_codex_label": "Codex Team" if badge else "Unused",
        "isolated_codex": {
            "profile_id": ACCOUNT_ID,
            "badge": badge,
            "display_name": "Other display name" if badge else "Codex Team",
            "label": "Codex Team",
            "five_hour": {"utilization": 34, "window_minutes": 300, "resets_at": five_h_reset},
            "seven_day": {"utilization": 22, "window_minutes": 10080, "resets_at": seven_d_reset},
            "resets_at": five_h_reset,
        },
        "isolated_codex_error": None,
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
                    "isolated_codex": {
                        "label": "Codex Team",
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
def test_isolated_codex_chip_visible_and_popover_shows_history(dashboard_browser, width, height):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": width, "height": height})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_isolated_codex_page(page, badge="Team" if width == 1280 else "")
        _goto_dashboard(page, "ru")

        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-codex"]')
        expect(chip).to_have_count(1)
        expect(chip).to_be_visible()

        chip_text = chip.inner_text()
        assert "Codex Team" in chip_text
        assert "34%" in chip_text
        assert "22%" in chip_text
        assert "2h" in chip_text or "3d" in chip_text

        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-codex"]')
        expect(popover).to_be_visible()
        expect(popover.locator('[data-usage-provider="isolated-codex"]')).to_have_count(1)
        expect(popover.locator('[data-usage-provider="codex"]')).to_have_count(0)
        expect(popover.locator('[data-usage-history="isolated_codex"]')).to_have_count(1)
        expect(popover.locator('[data-usage-history="isolated_codex"] svg')).to_have_count(2)
        expect(popover.locator('[data-usage-series="isolated_codex:five_hour"]')).to_have_count(1)
        expect(popover.locator('[data-usage-series="isolated_codex:seven_day"]')).to_have_count(1)

        pop_text = popover.inner_text()
        assert "Codex Team" in pop_text
        assert "34%" in pop_text
        assert "22%" in pop_text
        assert "Сброс (Крск)" in pop_text

        _assert_fits(popover, width, height)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_isolated_codex_chip_unavailable_shows_no_data_not_zero_and_handles_sparse_history(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        single_row = [{
            "ts": now.isoformat(),
            "providers": {
                "isolated_codex": {
                    "label": "Codex Team",
                    "windows": [
                        {"id": "five_hour", "label": "5h", "utilization": 15,
                         "window_minutes": 300, "resets_at": (now + timedelta(hours=3)).isoformat()},
                        {"id": "seven_day", "label": "7d", "utilization": 10,
                         "window_minutes": 10080, "resets_at": (now + timedelta(days=5)).isoformat()},
                    ],
                }
            },
        }]
        _mock_isolated_codex_page(
            page,
            usage_override={
                "isolated_codex": None,
                "isolated_codex_configured": True,
                "isolated_codex_error": "temporary timeout",
            },
            history_rows=single_row,
        )
        _goto_dashboard(page, "ru")

        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-codex"]')
        expect(chip).to_have_count(1)
        expect(chip).to_contain_text("Codex Team")
        expect(chip.locator(".usage-no-data")).to_have_text("нет данных")
        assert "0%" not in chip.inner_text()

        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-codex"]')
        expect(popover).to_be_visible()
        expect(popover).to_contain_text("temporary timeout")
        expect(popover.locator('[data-usage-history="isolated_codex"]')).to_contain_text("Мало точек")
        _assert_fits(popover, 1280, 800)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_isolated_codex_chip_hidden_when_unconfigured(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_isolated_codex_page(
            page,
            usage_override={"isolated_codex": None, "isolated_codex_configured": False},
            history_rows=[],
        )
        _goto_dashboard(page, "ru")
        expect(page.locator('#usage-bar [data-usage-compact-provider="codex"]')).to_be_visible()
        expect(page.locator('#usage-bar [data-usage-compact-provider="isolated-codex"]')).to_have_count(0)
    finally:
        page.close()


@pytest.mark.browser
@pytest.mark.parametrize("width,height", [(700, 800), (390, 844)])
def test_isolated_codex_mobile_sheet_and_popover_clamping(dashboard_browser, width, height):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": width, "height": height})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_isolated_codex_page(page, badge="Team")
        _goto_dashboard(page, "ru")

        page.locator("#mobile-quotas-open").click()
        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-codex"]')
        expect(chip).to_be_visible()
        expect(chip).to_contain_text("Codex Team")
        chip.click()

        popover = page.locator('#usage-popover[data-focus="isolated-codex"]')
        expect(popover).to_be_visible()
        expect(popover.locator('[data-usage-history="isolated_codex"] svg')).to_have_count(2)
        box = popover.evaluate("""el => {
            const r = el.getBoundingClientRect();
            return {left: r.left, right: r.right, vw: innerWidth, scrollWidth: el.scrollWidth, clientWidth: el.clientWidth};
        }""")
        assert box["left"] >= 0 and box["right"] <= box["vw"] + 1, box
        assert box["scrollWidth"] <= box["clientWidth"] + 2, box
        assert not errors, errors
    finally:
        page.close()
