"""Frozen RED for #249 T4; frontend implementation belongs to the frontend worker."""

from pathlib import Path

import pytest
from playwright.sync_api import Browser, expect, sync_playwright


ROOT = Path(__file__).parent.parent
_ANTIGRAVITY_BACKEND = ROOT / "app" / "backend_antigravity.py"
pytestmark = pytest.mark.skipif(
    not _ANTIGRAVITY_BACKEND.is_file(),
    reason="#249 phase 2 not implemented (no app/backend_antigravity.py); follow-up #279",
)
UTILS_JS = ROOT / "app/static/js/utils.js"
CONNECTION_JS = ROOT / "app/static/js/connection.js"
USAGE_JS = ROOT / "app/static/js/usage.js"
STYLE_CSS = ROOT / "app/static/css/style.css"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        yield instance
        instance.close()


def _page(browser: Browser, antigravity, *, width: int = 1440):
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.set_content('<body><div id="usage-bar"></div></body>')
    page.evaluate(
        """() => {
            window.marked = {setOptions() {}, parse(value) { return value; }};
            window.DOMPurify = {addHook() {}};
        }"""
    )
    page.add_script_tag(path=str(UTILS_JS.with_name("theme.js")))
    page.add_script_tag(path=str(UTILS_JS))
    page.add_script_tag(path=str(CONNECTION_JS))
    page.add_script_tag(path=str(USAGE_JS))
    page.add_style_tag(path=str(ROOT / "app/static/css/design-system.css"))
    page.add_style_tag(path=str(STYLE_CSS))
    page.evaluate(
        """({antigravity, short}) => {
            const reset = new Date(Date.now() + 4 * 86400000).toISOString();
            _usageData = {
                anthropic: {
                    five_hour: {utilization: 12, resets_at: reset},
                    seven_day: {utilization: 31, resets_at: reset},
                },
                codex: {
                    primary: {utilization: 22, window_minutes: 10080, resets_at: reset},
                },
                grok: {
                    primary: {utilization: 10, window_minutes: 10080, resets_at: reset},
                },
                antigravity, antigravity_5h: short,
                antigravity_gate: {
                    "gemini-weekly": {state: "available", headroom_pp: 13.3},
                    "gemini-5h": {state: "available", headroom_pp: 95.0},
                },
                orchestra: {total_cost_usd: 5687, agents_count: 197},
            };
            renderUsageBar();
        }""",
        {"antigravity": antigravity, "short": {
            "gemini-5h": {"remaining_fraction": 0.85, "reset_time": "2033-05-20T04:33:20Z"},
            "3p-5h": {"remaining_fraction": 0.6, "reset_time": "2033-05-23T04:33:20Z"},
        } if antigravity and "gemini-weekly" in antigravity and "3p-weekly" in antigravity
             and antigravity["gemini-weekly"] and antigravity["3p-weekly"] else {}},
    )
    return page


def _three_groups():
    return {
        "gemini-weekly": {
            "remaining_fraction": 0.62,
            "reset_time": "2033-05-20T04:33:20Z",
        },
        "gemini-argon-wtu-weekly": {
            "remaining_fraction": 0.52,
            "reset_time": "2033-05-21T04:33:20Z",
        },
        "3p-weekly": {
            "remaining_fraction": 0.17,
            "reset_time": "2033-05-23T04:33:20Z",
        },
    }


def test_five_distinct_antigravity_windows_render_in_contract_order(browser):
    page = _page(browser, _three_groups())

    measured = page.evaluate(
        """() => ({
            providers: [...document.querySelectorAll('[data-usage-compact-provider]')]
                .map(node => node.dataset.usageCompactProvider),
            buckets: [...document.querySelectorAll(
                '[data-usage-compact-provider="antigravity"] [data-antigravity-bucket]'
            )].map(node => ({id: node.dataset.antigravityBucket, text: node.innerText})),
        })"""
    )

    assert measured["providers"] == ["antigravity", "codex", "claude", "grok"]
    assert [item["id"] for item in measured["buckets"]] == [
        "gemini-weekly",
        "3p-weekly",
    ]
    assert "15%" in measured["buckets"][0]["text"]
    assert "38%" in measured["buckets"][0]["text"]
    assert "40%" in measured["buckets"][1]["text"]
    assert "83%" in measured["buckets"][1]["text"]
    assert "Argon" not in page.locator("#usage-bar").inner_text()

    page.evaluate("openUsageOverview()")
    detail = page.locator('[data-usage-provider="antigravity"]')
    expect(detail).to_be_visible()
    detail_buckets = detail.locator("[data-antigravity-bucket]")
    expect(detail_buckets).to_have_count(2)
    assert detail_buckets.evaluate_all(
        "nodes => nodes.map(node => node.dataset.antigravityBucket)"
    ) == ["gemini-weekly", "3p-weekly"]
    expect(detail_buckets.nth(0)).to_contain_text("38%")
    expect(detail_buckets.nth(1)).to_contain_text("83%")
    expect(detail).not_to_contain_text("Argon")
    expect(detail.locator("[data-agy-window]")).to_have_count(4)
    expect(detail.locator('[data-agy-window="gemini-5h"]')).to_contain_text("15%")
    expect(detail.locator('[data-agy-window="3p-5h"]')).to_contain_text("40%")
    countdowns = detail_buckets.evaluate_all(
        "nodes => nodes.map(node => node.querySelector('[data-reset-countdown]')?.textContent || '')"
    )
    assert all(countdowns)
    assert countdowns[0] != countdowns[1]
    page.close()


@pytest.mark.parametrize(
    "antigravity,missing_bucket",
    [
        ({"gemini-weekly": None, "3p-weekly": None}, "gemini-weekly"),
        ({"3p-weekly": _three_groups()["3p-weekly"]}, "gemini-weekly"),
        ({"gemini-weekly": _three_groups()["gemini-weekly"]}, "3p-weekly"),
        (None, "gemini-weekly"),
    ],
)
def test_t4_null_or_missing_group_is_explicitly_unavailable_not_zero(
    browser,
    antigravity,
    missing_bucket,
):
    page = _page(browser, antigravity)

    compact = page.locator('[data-usage-compact-provider="antigravity"]')
    expect(compact).to_be_visible()
    bucket = compact.locator(f'[data-antigravity-bucket="{missing_bucket}"]')
    expect(bucket).to_contain_text("no data")
    expect(bucket).not_to_contain_text("0%")

    page.evaluate("openUsageOverview()")
    detail = page.locator(
        f'[data-usage-provider="antigravity"] '
        f'[data-antigravity-bucket="{missing_bucket}"]'
    )
    expect(detail).to_contain_text("Данные лимита недоступны")
    expect(detail).not_to_contain_text("0%")
    page.close()


def test_t4_antigravity_does_not_regress_desktop_usage_bar_overflow(browser):
    for width in (1280, 1440, 1680, 1920):
        page = _page(browser, _three_groups(), width=width)
        measured = page.evaluate(
            """() => {
                const bar = document.querySelector('#usage-bar');
                const info = document.querySelector('.usage-limits').getBoundingClientRect();
                const limits = document.querySelector('.usage-limits');
                return {
                    providers: [...document.querySelectorAll('[data-usage-compact-provider]')]
                        .map(node => node.dataset.usageCompactProvider),
                    infoRight: info.right,
                    infoVisible: info.width > 0 && info.height > 0,
                    viewport: innerWidth,
                    barScrollWidth: bar.scrollWidth,
                    barClientWidth: bar.clientWidth,
                    limitsWrap: getComputedStyle(limits).flexWrap,
                    text: bar.innerText,
                };
            }"""
        )
        assert measured["providers"] == ["antigravity", "codex", "claude", "grok"]
        assert measured["infoVisible"] is True
        assert measured["infoRight"] <= measured["viewport"]
        assert measured["barScrollWidth"] == measured["barClientWidth"]
        assert measured["limitsWrap"] == "wrap"
        assert "$5687" not in measured["text"]
        assert "197 agents" not in measured["text"]
        page.close()


def test_antigravity_desktop_renders_two_distinct_single_row_chips(browser):
    page = _page(browser, _three_groups(), width=1720)
    # Classic gives provider buckets distinct borders; winter themes use a shared border.
    page.evaluate("setTheme('classic', {persist: false})")
    compact = page.locator('[data-usage-compact-provider="antigravity"]')
    # Compact top bar shows both 5h and 7d windows for Gemini and Claude/3P (Argon removed)
    expect(compact.locator("[data-agy-window]")).to_have_count(4)
    expect(compact).to_contain_text("5h")
    expect(compact).to_contain_text("7d")
    expect(compact).not_to_contain_text("Argon")
    expect(compact).not_to_contain_text("+13.3")
    expect(compact).not_to_contain_text("■")
    metrics = compact.locator(".usage-agy-bucket").evaluate_all(
        """chips => chips.map(chip => ({
            top: chip.getBoundingClientRect().top,
            height: chip.getBoundingClientRect().height,
            borderColor: getComputedStyle(chip).borderColor,
            labelColor: getComputedStyle(chip.querySelector('.usage-agy-bucket-name')).color,
        }))"""
    )
    assert len(metrics) == 2
    assert len({m["top"] for m in metrics}) == 1
    assert max(m["height"] for m in metrics) < 26
    assert metrics[0]["borderColor"] != metrics[1]["borderColor"]
    assert metrics[0]["labelColor"] != metrics[1]["labelColor"]
    title_color = compact.locator(".usage-provider-title").evaluate("el => getComputedStyle(el).color")
    assert title_color != "rgb(148, 163, 184)"
    page.evaluate("openUsageOverview()")
    details = page.locator('[data-usage-provider="antigravity"]')
    expect(details).to_contain_text("headroom +95 pp")
    page.close()


def test_v1320_exact_provider_order_and_no_argon_or_gemini_web(browser):
    for width in (1440, 390):
        page = _page(browser, _three_groups(), width=width)
        page.evaluate(
            """() => {
                const now = Date.now();
                const r5h = new Date(now + 2 * 3600000).toISOString();
                const r7d = new Date(now + 4 * 86400000).toISOString();
                _usageData = {
                    disabled_providers: ["claude", "grok"],
                    antigravity: {
                        "gemini-weekly": {remaining_fraction: 0.62, reset_time: r7d},
                        "gemini-argon-wtu-weekly": null,
                        "3p-weekly": {remaining_fraction: 0.83, reset_time: r7d},
                    },
                    antigravity_5h: {
                        "gemini-5h": {remaining_fraction: 0.78, reset_time: r5h},
                        "3p-5h": {remaining_fraction: 0.65, reset_time: r5h},
                    },
                    codex: {
                        primary: {utilization: 14, window_minutes: 300, resets_at: r5h},
                        secondary: {utilization: 54, window_minutes: 10080, resets_at: r7d},
                    },
                    openrouter: {
                        available: true,
                        daily: {count: 0, limit: 1000},
                        minute: {count: 0, limit: 20},
                    },
                    gemini_web: {
                        available: true, total: 3, usable: 2,
                        accounts: [{slot: 1, label: "a@gmail.com", status: "ok", sessions: ["s1"]}],
                    },
                    orchestra: {},
                };
                renderUsageBar();
            }"""
        )
        providers = page.eval_on_selector_all(
            "[data-usage-compact-provider]",
            "nodes => nodes.map(node => node.dataset.usageCompactProvider)",
        )
        assert providers == ["antigravity", "codex"]
        bar_text = page.locator("#usage-bar").inner_text()
        assert "Argon" not in bar_text
        assert "Gemini Web" not in bar_text
        assert page.locator('[data-usage-compact-provider="gemini-web"]').count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # OpenRouter counters moved to the usage overview when isolated accounts
        # gained a place in the compact bar (V-1495).
        page.evaluate("openUsageOverview()")
        overview = page.locator("#usage-popover")
        expect(overview).to_be_visible()
        assert overview.locator("[data-usage-provider]").evaluate_all(
            "nodes => nodes.map(node => node.dataset.usageProvider)"
        ) == ["antigravity", "codex", "openrouter", "hub"]
        openrouter = overview.locator('[data-usage-provider="openrouter"]')
        expect(openrouter).to_contain_text("0/1000")
        expect(openrouter).to_contain_text("0/20")
        assert overview.locator('[data-usage-provider="gemini-web"]').count() == 0
        page.close()
