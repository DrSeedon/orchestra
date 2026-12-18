"""Profile quota cards through the real dashboard and synthetic API responses."""

import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_v1328_quota_popover import _assert_fits, _mock_usage

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def _profiles(usage, now, rows):
    profile_rows = []
    profiles = []

    def add(family, account, label, values, *, third_party=False, stale=False, empty=False):
        prefix = f"isolated_{family}"
        key = prefix if not any(p["provider"] == family for p in profiles) else f"{prefix}:{account}"
        data = {"fetched_at": now.timestamp(), "stale": stale}
        if stale:
            data.update(fetched_at=(now - timedelta(hours=3)).timestamp(), stale_reason="Delayed sample")
        for window_id, minutes, value in zip(("five_hour", "seven_day"), (300, 10080), values):
            if value is not None:
                data[window_id] = {"id": window_id, "window_minutes": minutes, "utilization": value,
                                   "resets_at": (now + timedelta(minutes=minutes * .45)).isoformat()}
                if third_party:
                    alt = f"third_party_{window_id}"
                    data[alt] = {**data[window_id], "id": alt, "utilization": value + 11}
        profiles.append({"profile_id": account, "provider": family, "label": label,
                         "history_provider": key, "data": None if empty else data,
                         "error": "Sample unavailable" if empty else None})
        if not any(value is not None for value in values):
            return
        if key == "isolated_claude:account-b":
            # The cached history can still classify this profile as first in its family.
            key = "isolated_claude"
        for row in rows:
            at = datetime.fromisoformat(row["ts"])
            if "sample_ts" in row or at > now - timedelta(minutes=15):
                continue
            windows = []
            for item in data.values():
                if not isinstance(item, dict):
                    continue
                reset = datetime.fromisoformat(item["resets_at"])
                minutes = item["window_minutes"]
                cycle = timedelta(minutes=minutes)
                reset -= cycle * ((reset - at) // cycle)
                progress = 1 - (reset - at) / cycle
                windows.append({**item, "resets_at": reset.isoformat(),
                                "utilization": round(min(100, item["utilization"] * progress / .55), 1)})
            profile_rows.append({"ts": row["ts"], "providers": {key: {
                "profile_id": account, "observed_at": at.timestamp(), "windows": windows,
            }}})
        # A failed later poll cannot hide the valid trace.
        profile_rows.append({"ts": now.isoformat(), "providers": {
            key: {"profile_id": account, "status": "unavailable", "windows": []},
        }})

    add("claude", "account-a", "Claude Personal", (34, 41))
    add("claude", "account-b", "Claude Sample", (56, 68))
    add("codex", "account-c", "Codex Sample", (48, 62))
    add("antigravity", "account-d", "Antigravity Sample", (39, 51), third_party=True)
    add("antigravity", "account-e", "Antigravity Weekly", (None, 31), stale=True)
    add("codex", "account-f", "Codex Unavailable", (None, None), empty=True)
    add("claude", "account-g", "Claude History", (65, 81), empty=True)
    usage["quota_profiles"] = profiles
    return sorted(profile_rows, key=lambda row: row["ts"])


def _open(page, chip, *, title=False):
    if title:
        chip.locator(".usage-provider-title").click()
    else:
        chip.click()
    popover = page.locator("#usage-popover")
    expect(popover).to_be_focused()
    expect(chip).to_have_attribute("aria-expanded", "true")
    return popover


def _shot(target, name):
    root = os.environ.get("ORCHESTRA_QUOTA_PROFILE_SHOTS")
    if root:
        target.screenshot(path=str(Path(root) / f"{name}.png"), animations="disabled")


@pytest.mark.browser
@pytest.mark.parametrize("language,norm,unit,unavailable", [
    ("en", "norm", "h", "Limit data unavailable"),
    ("ru", "норма", "ч", "Данные лимита недоступны"),
])
def test_profile_quota_charts_match_primary(dashboard_browser, language, norm, unit, unavailable):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 1000})
    try:
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.clock.set_fixed_time(NOW)
        _mock_usage(page, now=NOW, configure=_profiles)
        _goto_dashboard(page, language)
        bar = page.locator("#usage-bar")
        expect(bar.locator("[data-usage-profile-id]")).to_have_count(7)
        expect(bar.locator('[data-usage-compact-provider="isolated-claude"]')).to_have_count(1)
        primary = {
            "primary-claude": bar.locator('[data-usage-compact-provider="claude"]'),
            "primary-codex": bar.locator('[data-usage-compact-provider="codex"]'),
            "primary-antigravity": bar.locator('[data-usage-compact-provider="antigravity"] [data-antigravity-bucket="gemini-weekly"]'),
        }
        def profile(account):
            return bar.locator(f'[data-usage-profile-id="account-{account}"]')

        chips = {**primary, "claude-personal": profile("a"), "claude-second": profile("b"),
                 "codex-extra": profile("c"), "antigravity-gemini": profile("d").locator('[data-antigravity-bucket="gemini-weekly"]'),
                 "antigravity-third-party": profile("d").locator('[data-antigravity-bucket="3p-weekly"]')}
        for name, chip in chips.items():
            popover = _open(page, chip)
            expect(popover.locator("svg.ql-chart")).to_have_count(3)
            expect(popover.locator("[data-ql-5h-history]").first).to_be_visible()
            expect(popover.locator("[data-ql-5h-pace]").first).to_be_visible()
            assert popover.locator("[data-ql-timeline-history]").count()
            expect(chip.locator(".usage-norm").first).to_contain_text(norm)
            expect(chip.locator(".usage-reset-time, .usage-agy-reset").first).to_contain_text(unit)
            expect(popover.locator("[data-usage-history]")).to_have_count(0)
            _assert_fits(popover, 1440, 1000)
            _shot(popover, f"{language}-{name}")
            if name in {"primary-codex", "claude-personal", "codex-extra", "antigravity-gemini"}:
                mark = popover.locator("[data-ql-detail]").first
                mark.hover()
                tooltip = popover.get_by_role("tooltip")
                expect(tooltip).to_contain_text(re.compile(r"actual \d+% · expected|факт \d+% · норма"))
                panel_box, tooltip_box = popover.bounding_box(), tooltip.bounding_box()
                assert tooltip_box["x"] >= panel_box["x"]
                assert tooltip_box["x"] + tooltip_box["width"] <= panel_box["x"] + panel_box["width"]
                _shot(popover, f"{language}-{name}-hover")
                _shot(page, f"{language}-{name}-dashboard-hover")
            if name in {"claude-personal", "claude-second"}:
                expect(popover.locator("[data-ql-label]")).to_contain_text("41%" if name == "claude-personal" else "68%")
                expect(popover.locator("[data-ql-weekly-pace]").first).to_be_attached()
                expect(popover.locator("[data-ql-threshold]")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(popover).to_have_count(0)
            expect(chip).to_be_focused()

        popover = _open(page, profile("d"), title=True)
        expect(popover.locator("svg.ql-chart")).to_have_count(6)
        page.keyboard.press("Escape")

        # Weekly-only accounts keep both weekly charts and have no synthetic 5h plot.
        popover = _open(page, profile("e"), title=True)
        expect(popover.locator("svg.ql-chart")).to_have_count(2)
        expect(popover.locator(".ql-focused-short .ql-focused-empty")).to_be_visible()
        expect(popover.locator(".ql-focused-details.usage-no-data")).to_have_attribute("title", "Delayed sample")
        expect(popover).not_to_contain_text("Delayed sample")
        expect(popover.locator("[data-ql-label]")).to_contain_text(re.compile("stale|устар"))
        _shot(popover, f"{language}-antigravity-weekly")
        page.keyboard.press("Escape")

        popover = _open(page, profile("f"))
        expect(popover).to_contain_text(unavailable)
        expect(popover.locator(".ql-focused-details.usage-no-data")).to_have_attribute("title", "Sample unavailable")
        expect(popover).not_to_contain_text("Sample unavailable")
        expect(popover.locator(".ql-focused-empty")).to_have_count(3)
        expect(popover.locator("svg")).to_have_count(0)
        _shot(popover, f"{language}-empty")
        page.keyboard.press("Escape")

        popover = _open(page, profile("g"))
        expect(popover).to_contain_text(unavailable)
        expect(popover.locator(".ql-focused-details.usage-no-data")).to_have_attribute("title", "Sample unavailable")
        expect(popover).not_to_contain_text("Sample unavailable")
        expect(popover.locator("svg")).to_have_count(3)
        expect(popover.locator("[data-ql-label]")).to_have_count(0)
        expect(popover.locator("[data-ql-timeline-history]").first).to_be_visible()
        _shot(popover, f"{language}-history-only")
        bar.locator("#usage-freshness").click()
        overview = page.locator('#usage-popover[data-focus=""]')
        expect(overview).to_be_visible()
        expect(overview.locator("[data-usage-profile-id]")).to_have_count(7)
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.browser
def test_profile_quota_mobile_focus_survives_reorder(dashboard_browser):  # noqa: F811
    page = dashboard_browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    try:
        page.clock.set_fixed_time(NOW)
        _mock_usage(page, now=NOW, configure=_profiles)
        _goto_dashboard(page, "ru")
        page.locator("#mobile-quotas-open").tap()
        chip = page.locator('#usage-bar [data-usage-profile-id="account-b"]')
        chip.press("Enter")
        popover = page.locator("#usage-popover")
        expect(popover).to_be_focused()
        expect(popover.locator("svg.ql-chart")).to_have_count(3)
        page.evaluate("""() => {
            [_usageData.quota_profiles[0], _usageData.quota_profiles[1]] =
                [_usageData.quota_profiles[1], _usageData.quota_profiles[0]];
            renderUsageBar();
        }""")
        expect(popover.locator('[data-usage-profile-id="account-b"]')).to_have_count(1)
        expect(popover.locator("[data-ql-label]")).to_contain_text("68%")
        expect(chip).to_have_attribute("aria-expanded", "true")
        assert popover.bounding_box()["width"] <= 390
        _shot(popover, "ru-mobile")
        page.locator("#mobile-chart-close").tap()
        expect(popover).to_have_count(0)
        expect(chip).to_be_focused()
        expect(page.locator("#mobile-quotas")).to_be_visible()
    finally:
        page.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_quota_profile_node_regressions():
    subprocess.run(
        ["node", "--test", str(Path(__file__).with_suffix(".cjs"))],
        check=True, timeout=30,
    )
