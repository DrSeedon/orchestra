"""Playwright tests for V-1444: subtle animated ambient background themes (0-restart frontend)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    dashboard_browser,
)

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_DIR = Path(__file__).resolve().parents[1] / ".orchestra/private/ambient-themes-20261211"
CAPTURE_ENABLED = os.environ.get("V1444_CAPTURE") == "1"


def _sample_orchestrators():
    return [
        {
            "id": "orch-1",
            "name": "Orchestra-orchestrator",
            "scope": "/home/exampleuser/orchestra",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "hub-gemini-4-neon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.42,
            "last_turn_ts": "2026-12-11T14:20:00Z",
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-2",
            "name": "studio-alpha-orchestrator",
            "scope": "/home/exampleuser/projects/studio-alpha",
            "status": "running",
            "any_running": True,
            "any_waiting": False,
            "model": "hub-gemini-4-neon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 1.18,
            "last_turn_ts": "2026-12-11T14:24:00Z",
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-3",
            "name": "seedon-orchestrator",
            "scope": "/home/exampleuser/projects/seedon",
            "status": "idle",
            "any_running": False,
            "any_waiting": True,
            "model": "hub-gpt-6.2-sol",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.31,
            "last_turn_ts": "2026-12-11T13:55:00Z",
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-4",
            "name": "University-orchestrator",
            "scope": "/home/exampleuser/projects/University",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "hub-gemini-4-neon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.14,
            "last_turn_ts": "2026-12-11T12:10:00Z",
            "cache_ttl_seconds": 3600,
        },
    ]


def _open_ambient_page(
    browser: Browser,
    *,
    language: str = "ru",
    viewport: dict | None = None,
    route_worktree: bool = False,
) -> tuple[Page, list[str], list[str]]:
    page = browser.new_page(viewport=viewport or {"width": 1440, "height": 900})
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    if route_worktree:
        for pattern, rel_path, mime in (
            ("**/static/js/ambient-themes.js*", "app/static/js/ambient-themes.js", "application/javascript"),
            ("**/static/js/app.js*", "app/static/js/app.js", "application/javascript"),
            ("**/static/css/style.css*", "app/static/css/style.css", "text/css"),
        ):
            body = (ROOT / rel_path).read_text(encoding="utf-8")
            page.route(pattern, lambda route, b=body, m=mime: route.fulfill(status=200, content_type=m, body=b))

    _goto_dashboard(page, language)
    page.wait_for_function(
        "() => Boolean(window.OrchestraAmbientThemes) && Boolean(document.getElementById('ambient-theme-btn'))",
        timeout=10000,
    )
    return page, console_errors, page_errors


def _canvas_non_transparent_pixels(page: Page) -> int:
    return page.evaluate(
        """() => {
            const c = document.getElementById('ambient-theme-canvas');
            if (!c || c.hidden || c.width === 0 || c.height === 0) return 0;
            const ctx = c.getContext('2d');
            const data = ctx.getImageData(0, 0, c.width, c.height).data;
            let count = 0;
            // Sample every 4th pixel for speed on HiDPI canvases
            for (let i = 3; i < data.length; i += 16) {
                if (data[i] > 0) count++;
            }
            return count;
        }"""
    )


def test_default_off_zero_errors_and_dynamic_load(dashboard_browser: Browser):
    page, console_errors, page_errors = _open_ambient_page(dashboard_browser, language="ru")
    try:
        state = page.evaluate("() => window.OrchestraAmbientThemes.getState()")
        assert state["theme"] == "off"
        assert state["running"] is False
        assert state["fpsCap"] <= 30

        api_keys = page.evaluate("() => Object.keys(window.OrchestraAmbientThemes)")
        for required in ("setTheme", "getTheme", "listThemes", "pause", "resume"):
            assert required in api_keys

        # Canvas is hidden & inactive when 'off'
        canvas = page.locator("#ambient-theme-canvas")
        assert canvas.count() == 1
        assert canvas.is_hidden()

        # Dynamically loaded script has ?v= cache-bust query
        script_src = page.evaluate(
            """() => {
                const s = document.querySelector('script[src*="/static/js/ambient-themes.js"]');
                return s ? s.getAttribute('src') : '';
            }"""
        )
        assert "/static/js/ambient-themes.js" in script_src
        assert "?v=" in script_src

        # Button sits in #top-strip with Russian tooltip
        btn = page.locator("#ambient-theme-btn")
        expect(btn).to_be_visible()
        title = btn.get_attribute("title") or ""
        assert "Фоновая тема" in title
        assert btn.get_attribute("data-ambient-active") == "false"

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
    finally:
        page.close()


def test_switch_themes_ui_persistence_canvas_pixels_and_pointer_passthrough(
    dashboard_browser: Browser,
):
    page, console_errors, page_errors = _open_ambient_page(dashboard_browser, language="ru")
    try:
        btn = page.locator("#ambient-theme-btn")
        popover = page.locator("#ambient-theme-popover")
        canvas = page.locator("#ambient-theme-canvas")

        # Open popover and check all 4 choices
        btn.click()
        expect(popover).to_be_visible()
        labels = popover.locator(".ambient-opt-name").all_text_contents()
        assert labels == ["Выкл", "Снег", "Звёздная ночь", "Живой лес"]

        for theme_id in ("snow", "stars", "forest"):
            if popover.is_hidden():
                btn.click()
                expect(popover).to_be_visible()
            popover.locator(f'button[data-ambient-choice="{theme_id}"]').click()
            expect(popover).to_be_hidden()

            assert page.evaluate("() => window.OrchestraAmbientThemes.getTheme()") == theme_id
            assert page.evaluate("() => document.documentElement.dataset.ambientTheme") == theme_id
            assert page.evaluate("() => localStorage.getItem('orchestra_ambient_theme_v1')") == theme_id

            expect(canvas).to_be_visible()
            pe = page.evaluate("() => getComputedStyle(document.getElementById('ambient-theme-canvas')).pointerEvents")
            assert pe == "none"

            # Wait briefly for animation frames and verify non-blank canvas pixels
            page.wait_for_timeout(120)
            px = _canvas_non_transparent_pixels(page)
            assert px > 40, f"Expected non-blank canvas for {theme_id}, got {px} sampled pixels"

            # Verify chat composer remains clickable & unobstructed
            chat_input = page.locator("#chat-input")
            chat_input.click()
            chat_input.fill(f"hello-{theme_id}")
            expect(chat_input).to_have_value(f"hello-{theme_id}")

        # Reload page: 'forest' must persist and render non-blank pixels
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function(
            "() => Boolean(window.OrchestraAmbientThemes) && window.OrchestraAmbientThemes.getTheme() === 'forest'",
            timeout=10000,
        )
        expect(page.locator("#ambient-theme-canvas")).to_be_visible()
        page.wait_for_timeout(120)
        assert _canvas_non_transparent_pixels(page) > 40

        # Switch back to 'off' via UI
        page.locator("#ambient-theme-btn").click()
        expect(page.locator("#ambient-theme-popover")).to_be_visible()
        page.locator('#ambient-theme-popover button[data-ambient-choice="off"]').click()
        expect(page.locator("#ambient-theme-canvas")).to_be_hidden()
        assert page.evaluate("() => localStorage.getItem('orchestra_ambient_theme_v1')") == "off"
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is False

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
    finally:
        page.close()


def test_visibility_pause_and_reduced_motion(dashboard_browser: Browser):
    page, console_errors, page_errors = _open_ambient_page(dashboard_browser, language="ru")
    try:
        # Activate 'snow' and confirm RAF is running
        page.evaluate("() => window.OrchestraAmbientThemes.setTheme('snow')")
        page.wait_for_timeout(80)
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is True

        # Manual pause / resume API
        page.evaluate("() => window.OrchestraAmbientThemes.pause()")
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is False
        page.evaluate("() => window.OrchestraAmbientThemes.resume()")
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is True

        # Visibility hidden pauses RAF immediately
        page.evaluate(
            """() => {
                Object.defineProperty(document, 'hidden', {configurable: true, value: true});
                document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is False

        # Visibility visible resumes RAF
        page.evaluate(
            """() => {
                Object.defineProperty(document, 'hidden', {configurable: true, value: false});
                document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        assert page.evaluate("() => window.OrchestraAmbientThemes.getState().running") is True

        # Emulate prefers-reduced-motion: reduce -> RAF stops, static frame renders
        page.emulate_media(reduced_motion="reduce")
        page.wait_for_timeout(80)
        state = page.evaluate("() => window.OrchestraAmbientThemes.getState()")
        assert state["reducedMotion"] is True
        assert state["running"] is False

        # Switching to 'stars' and 'forest' under reduced motion draws static non-blank frame without RAF
        for theme_id in ("stars", "forest"):
            page.evaluate("(id) => window.OrchestraAmbientThemes.setTheme(id)", theme_id)
            st = page.evaluate("() => window.OrchestraAmbientThemes.getState()")
            assert st["running"] is False
            assert _canvas_non_transparent_pixels(page) > 40

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Page errors: {page_errors}"
    finally:
        page.close()


def test_zero_external_urls_in_ambient_module():
    src = (ROOT / "app/static/js/ambient-themes.js").read_text(encoding="utf-8")
    assert "https://" not in src
    assert "http://" not in src


def test_capture_desktop_theme_screenshots(dashboard_browser: Browser):
    if not CAPTURE_ENABLED:
        return
    CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        orchs = _sample_orchestrators()
        page.route(
            "**/api/orchestrators*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(orchs),
            ),
        )
        _goto_dashboard(page, "ru")
        page.wait_for_function(
            "() => Boolean(window.OrchestraAmbientThemes) && typeof addChatEntry === 'function'",
            timeout=10000,
        )
        # Wait for initial polling/fetches to settle before populating realistic chat view
        page.evaluate(
            """() => {
                Object.defineProperty(document, 'hidden', {configurable: true, value: true});
                document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        page.wait_for_function(
            "() => !_pollCanRun() && !refreshInProgress && _pollTimers.size === 0 && _pollInFlight.size === 0",
            timeout=10000,
        )
        page.evaluate(
            """() => {
                selectedAgent = null;
                if (typeof eventSource !== 'undefined' && eventSource) {
                    eventSource.close();
                    eventSource = null;
                }
                // Restore document visibility so ambient canvas animates normally
                Object.defineProperty(document, 'hidden', {configurable: true, value: false});
                document.dispatchEvent(new Event('visibilitychange'));
                // Prevent background polling from resuming while capturing
                window._pollCanRun = () => false;

                // Populate right-panel session metadata so screenshot reflects live dashboard
                const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                setTxt('ai-name', 'Orchestra-orchestrator');
                setTxt('ai-model', 'Gemini 4 Neon');
                setTxt('ai-role', 'orchestrator');
                setTxt('ai-cost', '$0.42');
                setTxt('ai-branch', 'main');
                setTxt('ai-scope', '/home/exampleuser/orchestra');

                // Populate realistic Orchestra conversation with callout, code block, and user message
                const chat = document.getElementById('chat');
                chat.innerHTML = '';
                addChatEntry('user', 'Посмотри в T3 Code фоновые темы — добавь в Оркестру лёгкий снег, звёздную ночь и живой лес, чтобы на фоне спокойно жило и не отвлекало от работы.', '2026-12-11T14:18:00Z', null, {id: 9001});
                addChatEntry('text', [
                    '> [!ok] **V-1444 готов без рестарта сервера** — чистый `HTML5 <canvas>` (`≤28 fps`), авто-пауза при скрытии вкладки и поддержка `prefers-reduced-motion`.',
                    '',
                    'Добавлены три деликатные фоновые темы в компактное меню в верхней панели:',
                    '- **Снег** — три глубинных слоя снежинок с мягким ветровым покачиванием.',
                    '- **Звёздная ночь** — мерцающие звёзды, редкие метеоры и тихие вечерние светлячки.',
                    '- **Живой лес** — многослойный силуэт хвойного леса у нижнего края, звёздное небо, светлячки и редкие парящие птицы.',
                    '',
                    '```js',
                    'window.OrchestraAmbientThemes.setTheme("forest");',
                    'window.OrchestraAmbientThemes.getState(); // { theme: "forest", fpsCap: 28, running: true }',
                    '```',
                ].join('\\n'), '2026-12-11T14:21:00Z', null, {id: 9002});
                addChatEntry('user', 'Отлично, проверь на читаемость поверх чата и в классической теме.', '2026-12-11T14:22:00Z', null, {id: 9003});
                addChatEntry('text', 'Проверено на `winter-town`, `winter-pines` и `classic`: канвас закреплён на `z-index: -1` с `pointer-events: none`, текст, callout-карточки, код и поле ввода остаются полностью чёткими и кликабельными.', '2026-12-11T14:23:00Z', null, {id: 9004});
            }"""
        )

        # Capture in classic theme first? Wait: default Orchestra theme is winter-town,
        # let's capture in classic AND/OR default winter-town. Wait — let's check both!
        # Let's capture off/snow/stars/forest on default winter-town (what owner sees by default!)
        # AND classic-forest.png to verify classic theme too!
        for theme_id in ("off", "snow", "stars", "forest"):
            page.evaluate("(id) => window.OrchestraAmbientThemes.setTheme(id)", theme_id)
            if theme_id == "stars":
                # Give shooting star a moment to appear so we can inspect comet subtlety too
                page.wait_for_timeout(1950)
            else:
                page.wait_for_timeout(450)
            page.screenshot(path=str(CAPTURE_DIR / f"{theme_id}.png"))

        # Also capture the open popover over 'forest'
        page.locator("#ambient-theme-btn").click()
        expect(page.locator("#ambient-theme-popover")).to_be_visible()
        page.wait_for_timeout(150)
        page.screenshot(path=str(CAPTURE_DIR / "popover.png"))
        page.locator("#ambient-theme-btn").click()

        # Also capture 'forest' on classic theme so we verify classic layering too
        page.evaluate("() => { if (typeof setTheme === 'function') setTheme('classic'); window.OrchestraAmbientThemes.setTheme('forest'); }")
        page.wait_for_timeout(350)
        page.screenshot(path=str(CAPTURE_DIR / "forest-classic.png"))
    finally:
        page.close()
