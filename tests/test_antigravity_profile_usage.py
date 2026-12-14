"""Tests for V-1528: universal config-driven isolated Antigravity quota polling, history, and UI."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from app import backend_antigravity as bagy
from app import db as db_mod
from app import models, provider_accounts, provider_safety
from app.routes import system as system_mod
from tests.test_codex_profile_usage import _assert_fits, _goto_dashboard, dashboard_browser  # noqa: F401


def _write_isolated_agy_home(home: Path, token_bytes: bytes = b'{"token":"isolated-only"}') -> Path:
    acp_dir = home / ".gemini" / "antigravity-acp"
    cli_dir = home / ".gemini" / "antigravity-cli"
    acp_dir.mkdir(parents=True, exist_ok=True)
    cli_dir.mkdir(parents=True, exist_ok=True)
    acp_tok = acp_dir / "antigravity-oauth-token"
    acp_tok.write_bytes(token_bytes)
    os.chmod(acp_tok, 0o600)
    cli_tok = cli_dir / "antigravity-oauth-token"
    if not cli_tok.exists():
        cli_tok.symlink_to(os.path.relpath(acp_tok, cli_dir))
    return home


def _configure_isolated_agy_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_id: str = "team-agy",
    badge: str = "Team",
    display_name: str = "Antigravity Team",
    disabled: bool = False,
    allow_dashboard: bool = True,
    proxy_url: str = "http://user:secretpass@127.0.0.1:8080",
    with_creds: bool = True,
) -> Path:
    auth_home = tmp_path / f"agy-home-{account_id}"
    auth_home.mkdir(parents=True, exist_ok=True)
    if with_creds:
        _write_isolated_agy_home(auth_home)
    cfg = tmp_path / "provider_accounts.json"
    cfg.write_text(json.dumps({
        "accounts": {
            account_id: {
                "provider": "antigravity",
                "auth_home": str(auth_home),
                "proxy_url": proxy_url,
                "expected_country": "NL",
                "badge": badge,
                "display_name": display_name,
                "allow_dashboard": allow_dashboard,
                "disabled": disabled,
            }
        }
    }), encoding="utf-8")
    latches = tmp_path / "disabled_providers.json"
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(cfg))
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS_FILE", str(latches))
    provider_accounts.reset_provider_accounts_cache_for_tests()
    system_mod._isolated_antigravity_usage_cache.clear()
    return auth_home


# ── Normalization tests ──────────────────────────────────────────────────────

def test_normalize_isolated_antigravity_full_and_3p_windows():
    raw = {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "id": "gemini",
                        "buckets": [
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.65, "reset_time": "2026-12-14T20:00:00Z"},
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.80, "reset_time": "2026-12-20T00:00:00Z"},
                        ],
                    },
                    {
                        "id": "third_party",
                        "buckets": [
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.50, "reset_time": "2026-12-14T20:00:00Z"},
                        ],
                    },
                ],
            }
        },
    }
    norm = bagy.normalize_isolated_antigravity_quota(raw)
    assert norm is not None
    assert norm["five_hour"]["utilization"] == 35
    assert norm["five_hour"]["window_minutes"] == 300
    assert norm["seven_day"]["utilization"] == 20
    assert norm["seven_day"]["window_minutes"] == 10080
    assert norm["third_party_five_hour"]["utilization"] == 50
    assert "third_party_seven_day" not in norm


def test_normalize_isolated_antigravity_hydrogen_only_single_window():
    raw = {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "id": "gemini-4-hydrogen",
                        "label": "Gemini 4 Hydrogen",
                        "buckets": [
                            {
                                "id": "gemini-4-hydrogen",
                                "window": "5h",
                                "models": ["gemini-4-hydrogen"],
                                "remaining_fraction": 0.72,
                                "reset_time": "2026-12-14T21:00:00Z",
                            },
                        ],
                    },
                ],
            }
        },
    }
    norm = bagy.normalize_isolated_antigravity_quota(raw)
    assert norm is not None
    assert norm["five_hour"]["utilization"] == 28
    assert norm["five_hour"]["window_minutes"] == 300
    assert norm["seven_day"] is None


def test_normalize_isolated_antigravity_rejects_malformed_and_nan():
    assert bagy.normalize_isolated_antigravity_quota({"status": "ERROR"}) is None
    assert bagy.normalize_isolated_antigravity_quota({
        "status": "SUCCESS",
        "command": {"data": {"groups": [{"buckets": [
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": float("nan"), "reset_time": "2026-12-14T21:00:00Z"},
        ]}]}},
    }) is None


# ── Isolation, egress & circuit-breaker tests ────────────────────────────────

def test_probe_isolated_antigravity_is_readonly_enforces_egress_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    auth_home = _configure_isolated_agy_account(tmp_path, monkeypatch)
    # Create a personal auth home with distinct credentials — must NEVER be read.
    personal_home = tmp_path / "personal-agy"
    _write_isolated_agy_home(personal_home, token_bytes=b'{"token":"PERSONAL_DO_NOT_READ"}')
    monkeypatch.setattr(bagy, "ANTIGRAVITY_AUTH_HOME", personal_home)

    account = provider_accounts.get_provider_account("team-agy")
    assert account is not None

    egress_calls: list[dict] = []
    observed_homes: list[Path] = []

    async def fake_egress(provider, *, account_id=None, env=None, proxy_url=None, require_residential_proxy=False, **_kw):
        egress_calls.append({
            "provider": provider,
            "account_id": account_id,
            "proxy_url": proxy_url,
            "require_residential_proxy": require_residential_proxy,
            "env_home": env.get("HOME") if env else None,
        })

    payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [{
                    "id": "gemini",
                    "buckets": [
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.6, "reset_time": "2026-12-14T21:00:00Z"},
                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75, "reset_time": "2026-12-20T00:00:00Z"},
                    ],
                }]
            }
        },
    }).encode("utf-8")

    class _FakeProc:
        returncode = 0
        pid = 999999

        async def communicate(self):
            return payload, b""

    async def fake_exec(*args, cwd=None, env=None, **_kw):
        observed_homes.append(Path(cwd))
        # Ensure we run inside an isolated temp copy, NEVER directly in account.auth_home or personal_home.
        assert Path(cwd).resolve() != auth_home.resolve()
        assert Path(cwd).resolve() != personal_home.resolve()
        tok = (Path(cwd) / ".gemini/antigravity-acp/antigravity-oauth-token").read_bytes()
        assert tok == b'{"token":"isolated-only"}'
        return _FakeProc()

    monkeypatch.setattr(provider_safety, "verify_provider_egress", fake_egress)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    before_entries = sorted(p.relative_to(auth_home).as_posix() for p in auth_home.rglob("*"))
    result = asyncio.run(bagy.probe_isolated_antigravity_quota(account))
    after_entries = sorted(p.relative_to(auth_home).as_posix() for p in auth_home.rglob("*"))

    assert result is not None
    assert result["five_hour"]["utilization"] == 40
    assert result["seven_day"]["utilization"] == 25
    assert before_entries == after_entries
    assert not (auth_home / ".orchestra-acp.lock").exists()
    assert len(egress_calls) == 1
    assert egress_calls[0]["provider"] == "antigravity"
    assert egress_calls[0]["account_id"] == "team-agy"
    assert egress_calls[0]["proxy_url"] == "http://user:secretpass@127.0.0.1:8080"
    assert egress_calls[0]["require_residential_proxy"] is True
    assert observed_homes and not observed_homes[0].exists()  # temp dir cleaned up

    # Missing credentials in isolated account -> returns None (ZERO fallback to personal_home).
    no_cred_home = _configure_isolated_agy_account(tmp_path, monkeypatch, account_id="empty-agy", with_creds=False)
    empty_acc = provider_accounts.get_provider_account("empty-agy")
    assert empty_acc is not None and not (no_cred_home / ".gemini").exists()
    assert asyncio.run(bagy.probe_isolated_antigravity_quota(empty_acc)) is None


def test_isolated_antigravity_tos_ban_trips_only_account_latch_not_personal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _configure_isolated_agy_account(tmp_path, monkeypatch)
    account = provider_accounts.get_provider_account("team-agy")
    assert account is not None

    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock(return_value=None))
    ban_payload = json.dumps({
        "status": "ERROR",
        "error": {"code": 403, "message": "Your account has been disabled for violation of Terms of Service"},
    }).encode("utf-8")

    class _BanProc:
        returncode = 1
        pid = 999998

        async def communicate(self):
            return ban_payload, b""

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_BanProc()))

    with pytest.raises(RuntimeError, match="account disabled"):
        asyncio.run(bagy.probe_isolated_antigravity_quota(account))

    assert provider_accounts.is_provider_account_disabled("team-agy") is True
    assert models.is_provider_disabled("antigravity") is False


# ── API, snapshot persistence & history tests ────────────────────────────────

def test_usage_snapshot_and_history_persist_isolated_antigravity_and_redact_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    auth_home = _configure_isolated_agy_account(tmp_path, monkeypatch, badge="Corp")
    db_path = tmp_path / "usage.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    db_mod.init_db()
    monkeypatch.setattr(system_mod, "is_owner_mode", lambda: True)
    monkeypatch.setattr(system_mod, "_sync_external_mux_antigravity_quota", AsyncMock(return_value=False))
    # Disable personal providers to verify isolated_antigravity still refreshes & persists independently.
    monkeypatch.setattr(
        system_mod, "is_provider_disabled",
        lambda p: p in ("claude", "codex", "grok", "antigravity", "harness"),
    )

    sample = {
        "five_hour": {"utilization": 31, "window_minutes": 300, "resets_at": "2026-12-14T21:00:00Z"},
        "seven_day": {"utilization": 14, "window_minutes": 10080, "resets_at": "2026-12-20T00:00:00Z"},
    }
    monkeypatch.setattr(system_mod, "_fetch_antigravity_account_usage", AsyncMock(return_value=sample))

    usage = asyncio.run(system_mod._get_usage_data(force_refresh=True, required_provider="isolated_antigravity"))
    assert usage["isolated_antigravity_configured"] is True
    assert usage["isolated_antigravity_label"] == "Antigravity Corp"
    assert usage["isolated_antigravity"]["five_hour"]["utilization"] == 31
    assert usage["isolated_antigravity"]["seven_day"]["utilization"] == 14
    assert usage["isolated_antigravity_error"] is None

    asyncio.run(system_mod._collect_usage_snapshot(respect_idle=False))
    hist = system_mod.usage_history_data(hours=24)
    assert hist["rows"], hist
    prov = hist["rows"][-1]["providers"].get("isolated_antigravity")
    assert prov is not None
    assert prov["label"] == "Antigravity Corp"
    assert prov["profile_id"] == "team-agy"
    assert [w["id"] for w in prov["windows"]] == ["five_hour", "seven_day"]
    assert [w["utilization"] for w in prov["windows"]] == [31, 14]

    # Error redaction: secret proxy password and auth_home path never leak in isolated_antigravity_error.
    system_mod._isolated_antigravity_usage_cache.clear()
    monkeypatch.setattr(
        system_mod,
        "_fetch_antigravity_account_usage",
        AsyncMock(side_effect=RuntimeError(f"proxy http://user:secretpass@127.0.0.1:8080 failed at {auth_home}")),
    )
    usage_err = asyncio.run(system_mod._get_usage_data(force_refresh=True))
    err_msg = usage_err["isolated_antigravity_error"] or ""
    assert err_msg
    assert "secretpass" not in err_msg
    assert str(auth_home) not in err_msg


# ── Browser Playwright tests (desktop + mobile) ──────────────────────────────

def _mock_isolated_agy_page(
    page,
    *,
    configured: bool = True,
    badge: str = "Team",
    windows: dict | None = None,
    history_rows: list | None = None,
    error: str | None = None,
):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    five_h_reset = (now + timedelta(hours=2, minutes=15)).isoformat().replace("+00:00", "Z")
    seven_d_reset = (now + timedelta(days=4)).isoformat().replace("+00:00", "Z")
    label = f"Antigravity {badge}" if badge else "Antigravity Team"

    if windows is None and configured:
        iso_payload = {
            "profile_id": "team-agy",
            "display_name": "Antigravity Team",
            "badge": badge,
            "label": label,
            "five_hour": {"utilization": 36, "window_minutes": 300, "resets_at": five_h_reset},
            "seven_day": {"utilization": 19, "window_minutes": 10080, "resets_at": seven_d_reset},
            "fetched_at": now.timestamp(),
        }
    elif configured and windows:
        iso_payload = {
            "profile_id": "team-agy",
            "display_name": "Antigravity Team",
            "badge": badge,
            "label": label,
            **windows,
            "fetched_at": now.timestamp(),
        }
    else:
        iso_payload = None

    usage = {
        "antigravity": {},
        "anthropic": None,
        "isolated_claude": None,
        "isolated_claude_configured": False,
        "isolated_codex": None,
        "isolated_codex_configured": False,
        "isolated_antigravity": iso_payload,
        "isolated_antigravity_configured": configured,
        "isolated_antigravity_label": label if configured else None,
        "isolated_antigravity_error": error,
        "codex": {
            "plan_type": "pro",
            "primary": {"utilization": 12, "window_minutes": 300, "resets_at": five_h_reset},
            "secondary": {"utilization": 8, "window_minutes": 10080, "resets_at": seven_d_reset},
        },
        "disabled_providers": ["claude", "grok", "antigravity"],
        "orchestra": {},
    }

    if history_rows is None and configured:
        history_rows = []
        for idx, lag_min in enumerate((180, 150, 120, 90, 60, 30, 0)):
            ts = (now - timedelta(minutes=lag_min)).isoformat()
            history_rows.append({
                "ts": ts,
                "providers": {
                    "isolated_antigravity": {
                        "label": label,
                        "windows": [
                            {"id": "five_hour", "label": "5h", "utilization": 12 + idx * 4,
                             "window_minutes": 300, "resets_at": five_h_reset},
                            {"id": "seven_day", "label": "7d", "utilization": 13 + idx,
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
            rows = history_rows or []
            oldest = rows[0]["ts"] if rows else ""
            route.fulfill(json={"step_minutes": 30, "oldest_ts": oldest, "rows": rows})
        elif parsed.path == "/api/usage/quota-map":
            route.fulfill(json={"data_available": False, "buckets": []})
        else:
            route.fallback()

    page.route("**/api/usage**", serve)


@pytest.mark.browser
def test_isolated_antigravity_desktop_chip_popover_and_2_history_svgs(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_isolated_agy_page(page, badge="Corp")
        _goto_dashboard(page, "ru")

        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-antigravity"]')
        expect(chip).to_have_count(1)
        expect(chip).to_be_visible()
        chip_text = chip.inner_text()
        assert "Antigravity Corp" in chip_text
        assert "36%" in chip_text
        assert "19%" in chip_text

        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-antigravity"]')
        expect(popover).to_be_visible()
        expect(popover.locator('[data-usage-provider="isolated-antigravity"]')).to_have_count(1)
        expect(popover.locator('[data-usage-history="isolated_antigravity"] svg')).to_have_count(2)
        expect(popover.locator('[data-usage-series="isolated_antigravity:five_hour"]')).to_have_count(1)
        expect(popover.locator('[data-usage-series="isolated_antigravity:seven_day"]')).to_have_count(1)
        _assert_fits(popover, 1280, 800)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_isolated_antigravity_hydrogen_single_window_and_unconfigured_hidden(dashboard_browser):  # noqa: F811
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    five_h_reset = (now + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_isolated_agy_page(
            page,
            badge="Lite",
            windows={"five_hour": {"utilization": 28, "window_minutes": 300, "resets_at": five_h_reset}, "seven_day": None},
            history_rows=[{
                "ts": (now - timedelta(minutes=30)).isoformat(),
                "providers": {"isolated_antigravity": {"label": "Antigravity Lite", "windows": [
                    {"id": "five_hour", "label": "5h", "utilization": 20, "window_minutes": 300, "resets_at": five_h_reset},
                ]}},
            }, {
                "ts": now.isoformat(),
                "providers": {"isolated_antigravity": {"label": "Antigravity Lite", "windows": [
                    {"id": "five_hour", "label": "5h", "utilization": 28, "window_minutes": 300, "resets_at": five_h_reset},
                ]}},
            }],
        )
        _goto_dashboard(page, "ru")

        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-antigravity"]')
        expect(chip).to_have_count(1)
        assert "Antigravity Lite" in chip.inner_text()
        assert "28%" in chip.inner_text()

        chip.click()
        popover = page.locator('#usage-popover[data-focus="isolated-antigravity"]')
        expect(popover).to_be_visible()
        expect(popover.locator('[data-usage-history="isolated_antigravity"] svg')).to_have_count(1)
        assert not errors, errors
    finally:
        page.close()

    # Unconfigured -> chip completely absent.
    page2 = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        _mock_isolated_agy_page(page2, configured=False)
        _goto_dashboard(page2, "ru")
        expect(page2.locator('#usage-bar [data-usage-compact-provider="isolated-antigravity"]')).to_have_count(0)
    finally:
        page2.close()


@pytest.mark.browser
def test_isolated_antigravity_mobile_quota_sheet_renders_without_overflow(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 390, "height": 844})
    try:
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _mock_isolated_agy_page(page, badge="Corp")
        _goto_dashboard(page, "ru")

        page.locator("#mobile-quotas-open").click()
        chip = page.locator('#usage-bar [data-usage-compact-provider="isolated-antigravity"]')
        expect(chip).to_be_visible()
        assert "Antigravity Corp" in chip.inner_text()
        assert "36%" in chip.inner_text()
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        assert overflow <= 1, f"mobile horizontal overflow: {overflow}px"
        assert not errors, errors
    finally:
        page.close()
