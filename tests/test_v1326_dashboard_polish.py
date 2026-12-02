"""V-1326: one left sidebar, settings popover, unclipped «Actions», single-provider usage popovers."""

import json
import os
from pathlib import Path

import pytest
from playwright.sync_api import Browser, expect

from tests.test_frontend import _goto_dashboard, _pin_english, dashboard_browser  # noqa: F401

SHOTS = Path(__file__).parent.parent / ".orchestra" / "tasks" / "V-1326"
SHOOT = os.environ.get("V1326_SHOTS") == "1"


def _open(browser: Browser, width=1440, height=900, language="en"):
    page = browser.new_page(viewport={"width": width, "height": height})
    if language == "en":
        _pin_english(page)
    _goto_dashboard(page, language)
    return page


def _shot(page, name):
    if SHOOT:
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / name))


def _inside_viewport(page, selector):
    return page.evaluate(
        """(sel) => {
            const r = document.querySelector(sel).getBoundingClientRect();
            return {left: r.left, top: r.top, right: r.right, bottom: r.bottom, w: innerWidth, h: innerHeight};
        }""",
        selector,
    )


def test_single_left_sidebar_with_title_next_to_hamburger(dashboard_browser):  # noqa: F811
    page = _open(dashboard_browser)
    # exactly one left column: projects, details/files/tasks/jobs and the footer live in it
    assert page.locator("aside.orch-sidebar").count() == 1
    sidebar = page.locator("#orch-sidebar")
    for inner in ("#orch-tabs", "#info-panel", "#file-tree", "#tasks-panel", "#jobs-panel",
                  "#new-orch-btn", "#sidebar-controls", ".left-tabs"):
        assert sidebar.locator(inner).count() == 1, inner
    assert page.locator(".orch-sidebar-title").count() == 0
    assert page.locator("#sidebar-collapse").count() == 0
    # nothing else sits between the sidebar and the chat column
    geometry = page.evaluate(
        """() => {
            const side = document.querySelector('#orch-sidebar').getBoundingClientRect();
            const chat = document.querySelector('#chat').getBoundingClientRect();
            const toggle = document.querySelector('#sidebar-toggle').getBoundingClientRect();
            const title = document.querySelector('.strip-title').getBoundingClientRect();
            return {sideLeft: side.left, sideRight: side.right, chatLeft: chat.left,
                    toggleRight: toggle.right, titleLeft: title.left, titleText: document.querySelector('.strip-title').innerText};
        }"""
    )
    assert 220 <= geometry["sideRight"] - geometry["sideLeft"] <= 290
    assert geometry["chatLeft"] - geometry["sideRight"] < 4
    assert 0 <= geometry["titleLeft"] - geometry["toggleRight"] < 16
    assert "Orchestra" in geometry["titleText"]
    # tabs switch content inside the same sidebar
    expect(page.locator("#projects-panel")).to_be_visible()
    for tab, panel in (("info", "#info-panel"), ("files", "#file-tree"), ("tasks", "#tasks-panel"),
                       ("jobs", "#jobs-panel"), ("projects", "#projects-panel")):
        page.locator(f'.left-tab[data-left-tab="{tab}"]').click()
        expect(page.locator(panel)).to_be_visible()
        assert page.locator(panel).evaluate("el => !!el.closest('#orch-sidebar')")
    # footer: stats + one settings button, no pile of loose controls
    footer = page.locator("#sidebar-controls")
    expect(footer.locator("#settings-btn")).to_be_visible()
    expect(footer.locator("#stats-line")).to_be_visible()
    assert footer.evaluate("el => [...el.children].filter(c => c.offsetParent !== null).length") == 2
    for loose in ("#lang-switch", "#compact-toggle-btn", "#analytics-btn", "#logout-btn"):
        expect(page.locator(loose)).to_be_hidden()
    _shot(page, "01_single_sidebar.png")
    # ☰ collapses the whole sidebar, chat takes the width
    before = page.locator("#chat").bounding_box()["width"]
    page.locator("#sidebar-toggle").click()
    expect(page.locator("#orch-sidebar")).to_be_hidden()
    assert page.locator("#chat").bounding_box()["width"] > before + 200
    page.locator("#sidebar-toggle").click()
    expect(page.locator("#orch-sidebar")).to_be_visible()
    page.close()


def test_settings_popover_is_unclipped_and_labelled(dashboard_browser):  # noqa: F811
    page = _open(dashboard_browser, language="ru")
    page.locator("#settings-btn").click()
    menu = page.locator("#settings-menu")
    expect(menu).to_be_visible()
    box = _inside_viewport(page, "#settings-menu")
    assert box["left"] >= 8 and box["top"] >= 8
    assert box["right"] <= box["w"] - 8 and box["bottom"] <= box["h"] - 8
    assert menu.evaluate("el => getComputedStyle(el).position") == "fixed"
    text = menu.inner_text()
    for label in ("Язык", "Режим просмотра", "Каталог моделей", "Аналитика", "Обновить", "Выход"):
        assert label in text, label
    for control in ("#lang-switch", "#compact-toggle-btn", "#models-catalog-btn", "#analytics-btn",
                    "#restart-btn", "#logout-btn"):
        expect(menu.locator(control).first).to_be_visible()
        r = menu.locator(control).first.bounding_box()
        assert r["x"] >= box["left"] and r["x"] + r["width"] <= box["right"] + 1, control
    _shot(page, "04_settings_popover.png")
    # label click proxies to the original handler (analytics modal opens), then the menu closes
    menu.locator('.settings-row[data-proxy="analytics-btn"] .settings-label').click()
    expect(page.locator("#analytics-modal")).to_be_visible()
    expect(menu).to_be_hidden()
    page.close()


def test_settings_popover_closes_on_escape_and_outside_click(dashboard_browser):  # noqa: F811
    page = _open(dashboard_browser)
    page.locator("#settings-btn").click()
    expect(page.locator("#settings-menu")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#settings-menu")).to_be_hidden()
    page.locator("#settings-btn").click()
    expect(page.locator("#settings-menu")).to_be_visible()
    page.locator("#chat").click(position={"x": 40, "y": 40})
    expect(page.locator("#settings-menu")).to_be_hidden()
    page.close()


@pytest.mark.parametrize("width", [1440, 1100, 800])
def test_actions_dropdown_is_fixed_and_never_clipped(dashboard_browser, width):  # noqa: F811
    page = _open(dashboard_browser, width=width)
    if page.locator("#right-panel").is_hidden():
        page.locator("#inspector-toggle").click()
    page.locator("#actions-menu-btn").click()
    menu = page.locator("#actions-menu")
    expect(menu).to_be_visible()
    assert menu.evaluate("el => getComputedStyle(el).position") == "fixed"
    assert int(menu.evaluate("el => getComputedStyle(el).zIndex")) >= 9999
    box = _inside_viewport(page, "#actions-menu")
    assert box["left"] >= 8 and box["right"] <= box["w"] - 8, box
    assert box["right"] - box["left"] >= 260
    # every visible row (icon + title + description) lies fully inside the menu and is hit-testable
    rows = page.evaluate(
        """() => document.querySelectorAll('#actions-menu button').forEach(b => b.classList.remove('hidden')) || [...document.querySelectorAll('#actions-menu .action-row')]
            .filter(row => row.offsetParent !== null)
            .map(row => {
                const m = document.querySelector('#actions-menu').getBoundingClientRect();
                return [...row.querySelectorAll('button, b, small')].map(node => {
                    const r = node.getBoundingClientRect();
                    const cx = Math.min(Math.max(r.left + 2, 0), innerWidth - 1);
                    const hit = document.elementFromPoint(cx, r.top + r.height / 2);
                    return {inside: r.left >= m.left - 0.5 && r.right <= m.right + 0.5 && r.left >= 0 && r.right <= innerWidth,
                            hit: !!hit && document.querySelector('#actions-menu').contains(hit)};
                });
            }).flat()"""
    )
    assert rows and all(item["inside"] and item["hit"] for item in rows), rows
    if width == 1440:
        _shot(page, "02_actions_dropdown.png")
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    page.close()


def _seed_usage(page):
    # quota-lines data is private to its module; the fixture server serves the quota map
    page.wait_for_function(
        "() => ['gemini', '3p', 'codex', 'claude'].every(id => window.QuotaPanel.providerPanelHtml(id))",
        timeout=20000,
    )
    page.evaluate(
        """() => {
            const iso = (ms) => new Date(Date.now() + ms).toISOString();
            _usageData = {
                anthropic: {five_hour: {utilization: 12, resets_at: iso(3600e3), window_minutes: 300},
                            seven_day: {utilization: 30, resets_at: iso(86400e3), window_minutes: 10080}},
                codex: {primary: {utilization: 57, window_minutes: 300, resets_at: iso(5400e3)},
                        secondary: {utilization: 19, window_minutes: 10080, resets_at: iso(6 * 86400e3)}},
                antigravity: {'gemini-weekly': {remaining_fraction: 0.25, reset_time: iso(6 * 86400e3)},
                              '3p-weekly': {remaining_fraction: 0.73, reset_time: iso(4 * 86400e3)}},
                antigravity_5h: {'gemini-5h': {remaining_fraction: 0.25, reset_time: iso(8000e3)},
                                 '3p-5h': {remaining_fraction: 0.47, reset_time: iso(9000e3)}},
                openrouter: {available: true, daily: {count: 0, limit: 1000}, minute: {count: 0, limit: 20}},
                orchestra: {total_cost_usd: 5687, agents_count: 197},
            };
            renderUsageBar();
        }""",
        None,
    )


def _popover_state(page):
    return page.evaluate(
        """() => {
            const tip = document.querySelector('#usage-popover');
            if (!tip) return null;
            const r = tip.getBoundingClientRect();
            return {
                focus: tip.dataset.focus,
                providers: [...tip.querySelectorAll('[data-usage-provider]')].map(n => n.dataset.usageProvider),
                buckets: [...tip.querySelectorAll('[data-antigravity-bucket]')].map(n => n.dataset.antigravityBucket),
                charts: [...tip.querySelectorAll('[data-ql-chip-panel]')].map(n => n.dataset.qlChipPanel),
                svgs: tip.querySelectorAll('svg').length,
                text: tip.innerText,
                left: r.left, top: r.top, right: r.right, width: r.width, vw: innerWidth,
            };
        }"""
    )


def test_each_chip_opens_only_its_own_provider_card_with_its_chart(dashboard_browser):  # noqa: F811
    page = _open(dashboard_browser)
    _seed_usage(page)
    assert page.locator("#usage-info-btn").count() == 0
    bar = page.locator("#usage-bar")

    def click_and_read(selector):
        page.locator(selector).first.click()
        expect(page.locator("#usage-popover")).to_be_visible()
        state = _popover_state(page)
        anchor = page.locator(selector).first.bounding_box()
        # popover is anchored right under the clicked chip and clamped inside the viewport
        assert abs(state["top"] - (anchor["y"] + anchor["height"] + 6)) < 2, (selector, state, anchor)
        assert state["left"] >= 8 and state["right"] <= state["vw"] - 8
        assert 440 <= state["width"] <= 540
        assert state["left"] <= anchor["x"] + 2 or state["right"] == pytest.approx(state["vw"] - 8, abs=1)
        return state

    gem = click_and_read('[data-antigravity-bucket="gemini-weekly"]')
    assert gem["focus"] == "gemini" and gem["providers"] == ["antigravity"]
    assert gem["buckets"] == ["gemini-weekly"]
    assert gem["charts"] == ["gemini"] and gem["svgs"] >= 1
    assert "Claude/3P" not in gem["text"] and "Codex" not in gem["text"] and "OpenRouter" not in gem["text"]
    _shot(page, "03_gemini_popover.png")
    page.locator('[data-antigravity-bucket="gemini-weekly"]').first.click()  # same chip closes
    expect(page.locator("#usage-popover")).to_have_count(0)

    tp = click_and_read('[data-antigravity-bucket="3p-weekly"]')
    assert tp["focus"] == "3p" and tp["buckets"] == ["3p-weekly"] and tp["charts"] == ["3p"]
    assert "Gemini" not in tp["text"].replace("Claude/3P", "")
    page.keyboard.press("Escape")
    expect(page.locator("#usage-popover")).to_have_count(0)

    cx = click_and_read('[data-usage-compact-provider="codex"]')
    assert cx["providers"] == ["codex"] and cx["charts"] == ["codex"] and cx["svgs"] >= 1
    assert "Gemini" not in cx["text"] and "Claude/3P" not in cx["text"]
    bar.click(position={"x": 5, "y": 5})  # outside click closes
    page.locator("#chat").click(position={"x": 30, "y": 30})
    expect(page.locator("#usage-popover")).to_have_count(0)

    cl = click_and_read('[data-usage-compact-provider="claude"]')
    assert cl["providers"] == ["claude"] and cl["charts"] == ["claude"]
    page.keyboard.press("Escape")

    orr = click_and_read('[data-usage-compact-provider="openrouter"]')
    assert orr["providers"] == ["openrouter"] and orr["charts"] == []
    assert "Daily" in orr["text"] and "Gemini" not in orr["text"]
    page.keyboard.press("Escape")

    # the gate chip keeps its own compact rules card
    page.locator('[data-usage-compact-provider="gate"]').click()
    expect(page.locator("#quota-lines")).to_have_class(__import__("re").compile(r"ql-popover-open"))
    expect(page.locator("#usage-popover")).to_have_count(0)
    page.close()


def test_usage_popover_is_clamped_at_a_narrow_viewport(dashboard_browser):  # noqa: F811
    page = _open(dashboard_browser, width=700)
    _seed_usage(page)
    page.locator('[data-usage-compact-provider="openrouter"]').first.click()
    expect(page.locator("#usage-popover")).to_be_visible()
    state = _popover_state(page)
    assert state["left"] >= 8 and state["right"] <= state["vw"] - 8
    page.close()
