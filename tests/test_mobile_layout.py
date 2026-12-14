"""V-1502: responsive dashboard in Chromium, using the real chat and usage renderers."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_send_file_universal_open_v1473 import _emit_send_file, _emit_send_files
from tests.test_v1328_quota_popover import _mock_usage

pytestmark = pytest.mark.browser
SHOTS = Path(__file__).resolve().parents[1] / ".orchestra/private/mobile-layout-verify-20261214"
REPORT = "/reports/december/weekly-summary.md"
MESSAGE = """### Сводка за неделю

Сборка прошла успешно. В отчёте — время ответа по проектам.

| Проект | Сессии | Медиана | 95-й процентиль | Завершено | Ожидают | Среднее время выполнения | Повторные запросы |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Orchestra | 84 | 1,2 с | 3,8 с | 82 | 2 | 4 мин | 3 |
| Dashboard | 32 | 0,9 с | 2,1 с | 32 | 0 | 2 мин | 1 |

```python
report = build_report(project="orchestra", period="previous_week", include_history=True, include_retries=True)
```

https://example.org/reports/weekly/0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
"""


def _shot(page, name):
    if os.environ.get("V1502_SHOTS") == "1" and page.viewport_size["width"] in (390, 1440):
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=SHOTS / f"{name}.png", animations="disabled")


def _inside(page, selector, *, tap=False):
    target = page.locator(selector)
    expect(target).to_be_visible()
    box = target.bounding_box()
    assert 0 <= box["x"] and box["x"] + box["width"] <= page.viewport_size["width"], (selector, box)
    assert 0 <= box["y"] and box["y"] + box["height"] <= page.viewport_size["height"], (selector, box)
    if tap:
        assert min(box["width"], box["height"]) >= 40, (selector, box)
    return box


def _fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.fixture
def open_dashboard(dashboard_browser):  # noqa: F811
    errors = []
    pages = []

    def start(width, height):
        page = dashboard_browser.new_page(viewport={"width": width, "height": height},
                                          is_mobile=width <= 768, has_touch=width <= 768,
                                          reduced_motion="reduce")
        pages.append(page)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(6000)
        page.add_init_script("""localStorage.setItem('orchestra_theme', 'winter-town');
            localStorage.setItem('orchestra_ambient_theme_v1', 'snow');""")
        _mock_usage(page)
        page.route("**/api/files/content?*", lambda route: route.fulfill(json={"content": MESSAGE}))
        _goto_dashboard(page, "ru")
        page.wait_for_function("""() => window.QuotaPanel?.providerPanelHtml('gemini')
            && window.OrchestraAmbientThemes && selectedAgent === 'fe-orch' && _chatSnapshotReady""")
        expect(page.locator("html")).to_have_attribute("data-theme", "winter-town")
        expect(page.locator("html")).to_have_attribute("data-ambient-theme", "snow")
        page.evaluate("""md => {
            addChatEntry('user_message', 'Подготовь отчёт за прошлую неделю.\\n[voice: /demo/brief.ogg (7s) — сообщение (без Deepgram)]',
                '2026-12-14T09:00:00Z', null, {id: 101, origin: 'user', origin_detail: {senders: ['user'], subtype: 'telegram'}});
            addChatEntry('text', md, '2026-12-14T09:00:20Z', null, {id: 102});
        }""", MESSAGE)
        _emit_send_file(page, REPORT, "summary")
        expect(page.locator("#chat .sf-file-name-link").first).to_be_visible()
        expect(page.locator("#chat audio")).to_be_visible()
        return page

    yield start
    for page in pages:
        page.close()
    assert not errors


def _panel(page, selector):
    _fits(page)
    _inside(page, selector)
    _inside(page, "#mobile-info-backdrop")
    assert page.locator(selector).evaluate("""el => {
        const color = getComputedStyle(el).backgroundColor;
        return color.startsWith('rgb(') || parseFloat(color.split(',').pop()) >= .95;
    }""")
    assert page.locator("#orch-sidebar:visible, #right-panel:visible, #mobile-quotas:visible").count() == 1


@pytest.mark.parametrize("width,height", [(390, 844), (360, 800), (768, 900)])
def test_mobile_chat_and_panels(open_dashboard, width, height):
    page = open_dashboard(width, height)
    _fits(page)
    for selector in ("#orch-sidebar", "#right-panel", "#usage-bar", "#chat-timeline", "#mobile-info-backdrop"):
        expect(page.locator(selector)).to_be_hidden()
    assert _inside(page, "#chat")["width"] >= width * .95
    assert 48 <= _inside(page, "#top-strip")["height"] <= 56
    expect(page.locator("#mobile-session-name")).to_have_text("fe-orch")
    expect(page.locator("#mobile-session-status")).not_to_be_empty()
    assert page.locator("#chat-input").evaluate("el => parseFloat(getComputedStyle(el).fontSize)") >= 16
    for button in ("sidebar-toggle", "mobile-quotas-open", "inspector-toggle", "attach-btn",
                   "voice-btn", "send-btn", "send-after-turn-btn"):
        _inside(page, f"#{button}", tap=True)
    for selector in ("#chat table", "#chat pre"):
        assert page.locator(selector).first.evaluate("""el => el.scrollWidth > el.clientWidth
            && getComputedStyle(el).overflowX === 'auto'"""), selector
    assert page.locator("#chat").evaluate("el => el.scrollWidth <= el.clientWidth")
    _shot(page, "mobile_chat")
    page.evaluate("updateStopButton('running')")
    for button in ("stop-btn", "send-btn", "send-after-turn-btn"):
        _inside(page, f"#{button}", tap=True)
    page.evaluate("updateStopButton('idle')")

    page.locator("#sidebar-toggle").tap()
    _panel(page, "#orch-sidebar")
    _inside(page, "#settings-btn")
    _shot(page, "mobile_left_drawer")
    _inside(page, "#ambient-theme-btn", tap=True)
    page.locator("#settings-btn").tap()
    _inside(page, "#settings-menu")
    page.locator("[data-close-menu]").tap()
    page.locator(".orch-tab").first.tap()
    expect(page.locator("#orch-sidebar")).to_be_hidden()
    page.locator("#sidebar-toggle").tap()
    page.touchscreen.tap(width - 10, 200)
    expect(page.locator("#orch-sidebar")).to_be_hidden()

    page.locator("#inspector-toggle").tap()
    _panel(page, "#right-panel")
    for selector in ("#agent-info", "#ai-model-change", "#agent-list", "[data-agent-name='notify-268-probe']"):
        _inside(page, selector)
    _shot(page, "mobile_right_drawer")
    page.locator("#ai-model-change").tap()
    _inside(page, "#model-picker-dd")
    page.locator("#model-picker-dd .mobile-close").tap()
    page.locator("#actions-menu-btn").tap()
    _inside(page, "#actions-menu")
    _inside(page, "#compact-btn")
    page.locator("#mobile-info-close").tap()
    expect(page.locator("#right-panel")).to_be_hidden()
    page.locator("#mobile-info-open").tap()
    page.locator("[data-agent-name='notify-268-probe']").tap()
    expect(page.locator("#right-panel")).to_be_hidden()
    expect(page.locator("#mobile-session-name")).to_have_text("notify-268-probe")

    page.locator("#mobile-quotas-open").tap()
    _panel(page, "#mobile-quotas")
    _shot(page, "mobile_quotas")
    usage = page.locator("#usage-bar")
    expect(usage).to_contain_text("Antigravity")
    assert usage.evaluate("el => el.scrollWidth <= el.clientWidth")
    for key, label in (("gemini", "Gemini"), ("3p", "Claude/3P"), ("codex", "Codex"),
                       ("isolated-claude", "Claude Corp")):
        attr = "data-usage-focus" if key in ("gemini", "3p") else "data-usage-compact-provider"
        selector = f'#usage-bar [{attr}="{key}"]'
        _inside(page, selector)
        chip = page.locator(selector)
        expect(chip).to_contain_text(label)
        expect(chip.locator(".usage-minibar")).to_have_count(2)
        expect(chip.locator(".usage-reset-time, .usage-agy-reset")).to_have_count(2)
        chip.tap()
        chart = f'#usage-popover[data-focus="{key}"]'
        _inside(page, chart)
        expect(page.locator(chart + " svg")).to_have_count(2 if key == "isolated-claude" else 3)
        assert page.locator(chart).evaluate("el => el.scrollWidth <= el.clientWidth")
        _inside(page, "#mobile-chart-close", tap=True)
        _fits(page)
        page.locator("#mobile-chart-close").tap()
        expect(page.locator(chart)).to_be_hidden()
    page.keyboard.press("Escape")
    expect(page.locator("#mobile-quotas")).to_be_hidden()
    _fits(page)


@pytest.mark.parametrize("width,height", [(390, 844), (360, 800)])
def test_mobile_file_preview(open_dashboard, width, height):
    page = open_dashboard(width, height)
    page.locator(".sf-file-name-link").first.tap()
    expect(page.locator("#file-preview-content")).to_contain_text("Сводка за неделю")
    _inside(page, ".file-preview-card")
    _fits(page)
    _inside(page, "#file-preview-close", tap=True)
    page.locator("#file-preview-close").tap()
    page.route("**/api/files/raw?*", lambda route: route.fulfill(
        content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="2160" height="2462"/>'))
    page.evaluate("openImageLightbox('/api/files/raw?path=full.png&preview=640')")
    expect(page.locator(".img-lightbox img")).to_have_attribute("src", "/api/files/raw?path=full.png")
    _inside(page, ".img-lightbox img")
    _inside(page, ".img-lightbox .mobile-close", tap=True)
    page.locator(".img-lightbox .mobile-close").tap()
    expect(page.locator(".img-lightbox")).to_have_count(0)
    _emit_send_files(page, [REPORT, "/reports/" + "weekly-" * 12 + ".pptx"], "bundle")
    expect(page.locator(".sf-file-item")).to_have_count(2)
    assert page.locator("#chat").evaluate("el => el.scrollWidth <= el.clientWidth")
    _fits(page)


@pytest.mark.parametrize("width,height", [(769, 850), (1024, 850), (1440, 900)])
def test_dashboard_columns(open_dashboard, width, height):
    page = open_dashboard(width, height)
    if width < 1200:
        page.locator("#sidebar-toggle").click()
    _fits(page)
    left, chat, right = [_inside(page, selector) for selector in ("#orch-sidebar", "#chat", "#right-panel")]
    assert left["x"] + left["width"] <= chat["x"]
    assert chat["x"] + chat["width"] <= right["x"]
    bar = _inside(page, "#usage-bar")
    assert bar["y"] + bar["height"] <= chat["y"]
    _inside(page, "#chat-timeline")
    _inside(page, "#send-after-turn-btn")
    _shot(page, "desktop_regression")


def test_mobile_picker_uses_upload_queue(open_dashboard):
    page = open_dashboard(430, 880)
    page.route("**/api/upload", lambda route: route.fulfill(json={"path": "/uploads/brief.txt"}))
    with page.expect_file_chooser() as picker:
        page.locator("#attach-btn").tap()
    picker.value.set_files({"name": "brief.txt", "mimeType": "text/plain", "buffer": b"brief"})
    expect(page.locator(".upload-file-card")).to_have_attribute("data-upload-status", "uploaded")
    assert "/uploads/brief.txt" in page.locator("#chat-input").input_value()
    _inside(page, ".upload-file-card")
    _inside(page, "#send-btn", tap=True)
    _fits(page)


def test_resize_preserves_desktop_preferences(open_dashboard):
    page = open_dashboard(1440, 900)
    page.locator("#inspector-toggle").click()
    expect(page.locator("#right-panel")).to_be_hidden()
    page.set_viewport_size({"width": 600, "height": 800})
    page.locator("#inspector-toggle").click()
    _panel(page, "#right-panel")
    page.locator("#mobile-settings").click()
    _panel(page, "#orch-sidebar")
    _inside(page, "#settings-menu")
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(page.locator("#mobile-info-backdrop")).to_be_hidden()
    expect(page.locator("#settings-menu")).to_be_hidden()
    expect(page.locator("#right-panel")).to_be_hidden()
    _inside(page, "#orch-sidebar")
    _inside(page, "#top-strip #ambient-theme-btn")
    _fits(page)
