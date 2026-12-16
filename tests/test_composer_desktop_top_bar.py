"""V-1549: Desktop chat composer top action bar layout regressions.

Ensures #voice-controls, #stop-btn, #send-btn, and #send-after-turn-btn sit in
a single compact horizontal bar strictly above #chat-input on desktop viewports
(> 768px) with >= 64 px clearance above the viewport bottom so an OS bottom
dock/taskbar never overlaps them.
"""

import json
import os

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_v1328_quota_popover import _mock_usage

pytestmark = pytest.mark.browser


def _open_desktop_dashboard(dashboard_browser, *, width=1440, height=900, theme="winter-town", lang="en"):
    errors = []
    page = dashboard_browser.new_page(
        viewport={"width": width, "height": height},
        reduced_motion="reduce",
    )
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(6000)
    page.add_init_script(
        f"localStorage.setItem('orchestra_theme', {theme!r});"
        "localStorage.setItem('orchestra_ambient_theme_v1', 'off');"
    )
    _mock_usage(page)
    _goto_dashboard(page, lang)
    page.wait_for_function(
        "() => selectedAgent === 'fe-orch' && _chatSnapshotReady && Boolean(document.getElementById('voice-btn'))"
    )
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    return page, errors


def _box(page, selector):
    loc = page.locator(selector)
    expect(loc).to_be_visible()
    box = loc.bounding_box()
    assert box is not None, f"missing bounding box for {selector}"
    return box


def _assert_inside_viewport(box, width, height, label):
    assert box["x"] >= 0, (label, box)
    assert box["y"] >= 0, (label, box)
    assert box["x"] + box["width"] <= width + 0.5, (label, box)
    assert box["y"] + box["height"] <= height + 0.5, (label, box)


@pytest.mark.parametrize("theme,lang", [
    ("winter-town", "en"),
    ("classic", "ru"),
])
def test_desktop_composer_buttons_above_input_and_clear_of_dock(dashboard_browser, theme, lang):  # noqa: F811
    width, height = 1440, 900
    page, errors = _open_desktop_dashboard(dashboard_browser, width=width, height=height, theme=theme, lang=lang)
    try:
        # Verify chat.js sibling invariant inside .composer-row.
        siblings_ok = page.evaluate("""() => {
            const input = document.getElementById('chat-input');
            const voice = document.getElementById('voice-controls');
            const actions = document.querySelector('.composer-actions');
            return Boolean(
                input && voice && actions
                && input.parentElement === voice.parentElement
                && input.parentElement === actions.parentElement
            );
        }""")
        assert siblings_ok

        # Baseline idle state (#stop-btn hidden).
        expect(page.locator("#stop-btn")).to_be_hidden()
        idle_send = _box(page, "#send-btn")
        idle_after = _box(page, "#send-after-turn-btn")
        idle_voice = _box(page, "#voice-btn")
        idle_input = _box(page, "#chat-input")

        # Simulate active running turn so #stop-btn becomes visible.
        page.evaluate("updateStopButton('running')")
        expect(page.locator("#stop-btn")).to_be_visible()

        row_box = _box(page, ".composer-row")
        input_box = _box(page, "#chat-input")
        buttons = {
            "voice": _box(page, "#voice-btn"),
            "stop": _box(page, "#stop-btn"),
            "send": _box(page, "#send-btn"),
            "after": _box(page, "#send-after-turn-btn"),
        }

        # Every button visible, inside viewport, strictly above #chat-input, and >= 76 px (>= 64 px dock) above bottom.
        for name, box in buttons.items():
            _assert_inside_viewport(box, width, height, name)
            bottom = box["y"] + box["height"]
            assert bottom <= input_box["y"] + 0.5, (name, box, input_box)
            bottom_clearance = height - bottom
            assert bottom_clearance >= 76, (name, bottom_clearance, box, input_box)

        # #chat-input spans full width of .composer-row and respects desktop min-height >= 64px.
        assert input_box["width"] >= row_box["width"] - 4, (input_box, row_box)
        assert input_box["height"] >= 64 - 0.5, input_box

        # All 4 buttons aligned in one compact horizontal row without overlap.
        centers_y = [b["y"] + b["height"] / 2 for b in buttons.values()]
        assert max(centers_y) - min(centers_y) <= 3.0, buttons
        ordered = [buttons["voice"], buttons["stop"], buttons["send"], buttons["after"]]
        for left_box, right_box in zip(ordered, ordered[1:]):
            assert left_box["x"] + left_box["width"] <= right_box["x"] + 0.5, (left_box, right_box)

        # Toggling #stop-btn hidden <-> visible must NOT wrap or shift #send-btn, #send-after-turn-btn, #voice-btn, or #chat-input.
        assert abs(buttons["send"]["x"] - idle_send["x"]) <= 1.0, (buttons["send"], idle_send)
        assert abs(buttons["send"]["y"] - idle_send["y"]) <= 1.0, (buttons["send"], idle_send)
        assert abs(buttons["after"]["x"] - idle_after["x"]) <= 1.0, (buttons["after"], idle_after)
        assert abs(buttons["after"]["y"] - idle_after["y"]) <= 1.0, (buttons["after"], idle_after)
        assert abs(buttons["voice"]["x"] - idle_voice["x"]) <= 1.0, (buttons["voice"], idle_voice)
        assert abs(buttons["voice"]["y"] - idle_voice["y"]) <= 1.0, (buttons["voice"], idle_voice)
        assert abs(input_box["height"] - idle_input["height"]) <= 1.0, (input_box, idle_input)
        assert abs(input_box["y"] - idle_input["y"]) <= 1.0, (input_box, idle_input)

        # Toggle back to idle and verify #stop-btn hides cleanly again without jump.
        page.evaluate("updateStopButton('idle')")
        expect(page.locator("#stop-btn")).to_be_hidden()
        after_toggle_input = _box(page, "#chat-input")
        assert abs(after_toggle_input["height"] - idle_input["height"]) <= 1.0
        assert abs(after_toggle_input["y"] - idle_input["y"]) <= 1.0

        # Voice recording state: .voice-recording expands next to #voice-btn strictly above #chat-input without overlapping action buttons.
        page.evaluate("""() => {
            updateStopButton('running');
            const vc = document.getElementById('voice-controls');
            vc.dataset.state = 'recording';
            const timer = document.getElementById('voice-timer');
            if (timer) timer.textContent = '0:42';
        }""")
        rec_pill = _box(page, ".voice-recording")
        rec_input = _box(page, "#chat-input")
        rec_buttons = {
            "voice": _box(page, "#voice-btn"),
            "stop": _box(page, "#stop-btn"),
            "send": _box(page, "#send-btn"),
            "after": _box(page, "#send-after-turn-btn"),
        }
        _assert_inside_viewport(rec_pill, width, height, "voice-recording")
        assert rec_pill["y"] + rec_pill["height"] <= rec_input["y"] + 0.5, (rec_pill, rec_input)
        assert rec_pill["x"] >= rec_buttons["voice"]["x"] + rec_buttons["voice"]["width"] - 0.5, (rec_pill, rec_buttons["voice"])
        assert rec_pill["x"] + rec_pill["width"] <= rec_buttons["stop"]["x"] + 0.5, (rec_pill, rec_buttons["stop"])
        for name, box in rec_buttons.items():
            assert box["y"] + box["height"] <= rec_input["y"] + 0.5, (name, box, rec_input)
            assert height - (box["y"] + box["height"]) >= 76, (name, box)
        assert abs(rec_buttons["send"]["x"] - idle_send["x"]) <= 1.0
        assert abs(rec_buttons["after"]["x"] - idle_after["x"]) <= 1.0
        assert abs(rec_input["height"] - idle_input["height"]) <= 1.0
        if os.environ.get("PRINT_COMPOSER_BOXES") == "1":
            summary = {
                "theme": theme,
                "lang": lang,
                "viewport": {"width": width, "height": height},
                "composer_row": row_box,
                "chat_input": input_box,
                "buttons_running": {
                    k: {**v, "bottom": round(v["y"] + v["height"], 2), "clearance": round(height - (v["y"] + v["height"]), 2)}
                    for k, v in buttons.items()
                },
                "voice_recording": {**rec_pill, "bottom": round(rec_pill["y"] + rec_pill["height"], 2), "clearance": round(height - (rec_pill["y"] + rec_pill["height"]), 2)},
            }
            print("COMPOSER_BOXES:", json.dumps(summary))
        assert not errors
    finally:
        page.close()


def test_desktop_composer_narrow_split_resize_and_attachments(dashboard_browser):  # noqa: F811
    # Narrow desktop split pane (769x850 triggers @container (max-width: 500px) with both panels pinned).
    width, height = 769, 850
    page, errors = _open_desktop_dashboard(dashboard_browser, width=width, height=height, theme="winter-town", lang="ru")
    try:
        page.locator("#sidebar-toggle").click()
        page.evaluate("updateStopButton('running')")
        expect(page.locator("#stop-btn")).to_be_visible()

        input_box = _box(page, "#chat-input")
        row_box = _box(page, ".composer-row")
        assert input_box["width"] >= row_box["width"] - 4, (input_box, row_box)
        for selector in ("#voice-btn", "#stop-btn", "#send-btn", "#send-after-turn-btn"):
            box = _box(page, selector)
            _assert_inside_viewport(box, width, height, selector)
            assert box["y"] + box["height"] <= input_box["y"] + 0.5, (selector, box, input_box)
            assert height - (box["y"] + box["height"]) >= 64, (selector, box)

        # Resize handle drag up increases #chat-input height; drag down clamps at >= 64px.
        handle = _box(page, "#input-resize-handle")
        cx = handle["x"] + handle["width"] / 2
        cy = handle["y"] + handle["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx, cy - 80, steps=4)
        page.mouse.up()
        grown = _box(page, "#chat-input")
        assert grown["height"] >= input_box["height"] + 50, (grown, input_box)
        send_after_grow = _box(page, "#send-btn")
        assert send_after_grow["y"] + send_after_grow["height"] <= grown["y"] + 0.5

        handle2 = _box(page, "#input-resize-handle")
        cx2 = handle2["x"] + handle2["width"] / 2
        cy2 = handle2["y"] + handle2["height"] / 2
        page.mouse.move(cx2, cy2)
        page.mouse.down()
        page.mouse.move(cx2, cy2 + 200, steps=4)
        page.mouse.up()
        shrunk = _box(page, "#chat-input")
        assert shrunk["height"] >= 64 - 0.5, shrunk
        send_after_shrink = _box(page, "#send-btn")
        assert height - (send_after_shrink["y"] + send_after_shrink["height"]) >= 64

        # Pasted preview strip and compaction indicator sit cleanly above the top action bar.
        page.evaluate("""() => {
            const ci = document.getElementById('compaction-indicator');
            ci.textContent = 'Compacting context...';
            ci.classList.remove('hidden');
            showImagePreview('/static/favicon.svg', '/tmp/sample.svg');
        }""")
        preview_box = _box(page, "#paste-preview")
        voice_box = _box(page, "#voice-btn")
        send_box = _box(page, "#send-btn")
        assert preview_box["y"] + preview_box["height"] <= voice_box["y"] + 0.5, (preview_box, voice_box)
        assert preview_box["y"] + preview_box["height"] <= send_box["y"] + 0.5, (preview_box, send_box)
        assert not errors
    finally:
        page.close()
