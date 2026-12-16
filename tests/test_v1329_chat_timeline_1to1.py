"""Offline geometry and pointer regression against the real dashboard chat."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_chat_answers_v1271 import _boot

pytestmark = pytest.mark.browser

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / ".orchestra/tasks/V-1329"
GEOMETRY = """() => {
    const chat = $('#chat');
    const track = $('#chat-timeline-track').getBoundingClientRect();
    const viewport = $('.chat-timeline-viewport')?.getBoundingClientRect();
    const chatTop = chat.getBoundingClientRect().top + chat.clientTop - chat.scrollTop;
    const scale = track.height / chat.scrollHeight;
    const markers = [...chat.children].flatMap(node => {
        const marker = node._chatTimelineMarker;
        if (!marker) return [];
        const rect = node.getBoundingClientRect();
        const tick = marker.getBoundingClientRect();
        const top = (rect.top - chatTop) * scale;
        return [{
            id: node.dataset.chatLogId,
            visible: node.offsetHeight > 0,
            shown: getComputedStyle(marker).display !== 'none',
            top: tick.top - track.top,
            height: tick.height,
            expectedTop: top,
            expectedHeight: Math.min(track.height - top, Math.max(3, rect.height * scale)),
        }];
    });
    return {
        markers, scroll: chat.scrollTop, total: chat.scrollHeight, client: chat.clientHeight,
        track: track.toJSON(),
        viewportTop: viewport ? viewport.top - track.top : null,
        viewportHeight: viewport?.height,
    };
}"""


@pytest.fixture
def timeline_page(browser):
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _boot(page)
        page.evaluate("""() => {
            initChatPositionMemory();
            window.compactMode = true;
            const paragraph = 'The chat keeps its place while the assistant works. '
                + 'The overview ruler on the right tracks the position of messages, '
                + 'tool calls and status updates across the conversation.';
            const owner = {origin: 'user', origin_detail: {senders: ['owner']}};
            const long = heading => heading + '\\n\\n' + Array(10).fill(paragraph).join('\\n\\n');
            const batch = start => Array.from({length: 20}, (_, i) => i % 2
                ? row(start + i, 'status', 'Checking dashboard layout')
                : row(start + i, 'tool', 'Bash: {"command":"node --check app/static/js/app.js"}'));
            _renderHistory(selectedAgent, [
                row(1, 'user_message', long('Review the chat overview'), owner),
                ...batch(2),
                row(22, 'text', long('First pass')),
                row(23, 'user_message', long('Check layout changes during a turn'), owner),
                ...batch(24),
                row(44, 'tool', 'mcp__orchestra__notify_user: {"reason":"Review is ready"}'),
                row(45, 'error', 'A synthetic check failed'),
                row(46, 'text', long('Final result')),
            ]);
            connectSSE();
        }""")
        yield page
        assert not errors
    finally:
        page.close()


def _settle(page):
    # ResizeObserver runs after rAF and can schedule a geometry pass for the next frame.
    page.evaluate("""() => new Promise(resolve => {
        const frame = n => n ? requestAnimationFrame(() => frame(n - 1)) : resolve();
        frame(4);
    })""")


def _geometry(page):
    _settle(page)
    return page.evaluate(GEOMETRY)


def _assert_geometry(state):
    for marker in state["markers"]:
        assert marker["shown"] == marker["visible"], marker
        if marker["visible"]:
            assert marker["top"] == pytest.approx(marker["expectedTop"], abs=2), marker
            assert marker["height"] == pytest.approx(marker["expectedHeight"], abs=1), marker
    scale = state["track"]["height"] / state["total"]
    assert state["viewportTop"] == pytest.approx(state["scroll"] * scale, abs=2)
    assert state["viewportHeight"] == pytest.approx(min(state["client"], state["total"]) * scale, abs=2)


def test_timeline_matches_chat_at_top_middle_and_bottom(timeline_page):
    page = timeline_page
    track = page.locator("#chat-timeline-track")
    expect(track.locator(".chat-timeline-marker")).to_have_count(46)
    for fraction, name in [(0, "01_top"), (0.5, "02_mid"), (1, "03_bottom")]:
        page.evaluate("f => { const chat = $('#chat'); chat.scrollTop = f * (chat.scrollHeight - chat.clientHeight); }", fraction)
        state = _geometry(page)
        assert state["total"] > state["client"]
        assert state["scroll"] == pytest.approx(fraction * (state["total"] - state["client"]), abs=1)
        _assert_geometry(state)
        if os.getenv("V1329_CAPTURE") == "1":
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=ARTIFACTS / f"{name}.png")

    routine = track.locator(".is-tool").first.evaluate("(el) => Number(getComputedStyle(el).zIndex)")
    for kind in ("user", "final", "notify", "error"):
        assert track.locator(f".is-{kind}").first.evaluate("(el) => Number(getComputedStyle(el).zIndex)") > routine


def test_timeline_scrubs_and_keeps_message_navigation(timeline_page):
    page = timeline_page
    page.evaluate("() => { $('#chat').scrollTop = 0; }")
    initial = _geometry(page)
    track = initial["track"]
    x = track["left"] + 3  # gutter alongside marker buttons
    y = track["top"] + 0.62 * track["height"]
    page.mouse.click(x, y)
    clicked = _geometry(page)
    target = (y - track["top"]) / track["height"] * clicked["total"] - clicked["client"] / 2
    assert clicked["scroll"] == pytest.approx(target, abs=4)
    _assert_geometry(clicked)

    # Grab the viewport a quarter of the way down and drag beyond the track.
    grab = track["top"] + clicked["viewportTop"] + clicked["viewportHeight"] / 4
    delta = -0.22 * track["height"]
    page.mouse.move(x, grab)
    page.mouse.down()
    page.mouse.move(x, grab + delta, steps=5)
    dragged = _geometry(page)
    assert dragged["scroll"] == pytest.approx(
        clicked["scroll"] + delta / track["height"] * clicked["total"], abs=4
    )
    _assert_geometry(dragged)
    page.mouse.move(x, track["bottom"] + 35, steps=5)
    page.mouse.up()
    bottom = _geometry(page)
    assert bottom["scroll"] == bottom["total"] - bottom["client"]
    assert page.evaluate("() => _chatFollow") is True
    _assert_geometry(bottom)

    def jumped_to(log_id):
        page.wait_for_function("""id => {
            const chat = $('#chat');
            // Collapsed tool rows have one minimap marker on the enclosing activity group.
            const node = chat.querySelector(`:scope > [data-chat-log-id="${id}"]`)
                || [...chat.querySelectorAll(':scope > .t3-activity-group')].find(group =>
                    group._t3State.items.some(item => item.rawPayload?.id === id));
            if (!node?._chatTimelineMarker) return false;
            const rect = node.getBoundingClientRect();
            const top = rect.top - chat.getBoundingClientRect().top + chat.scrollTop;
            const target = Math.max(0, Math.min(chat.scrollHeight - chat.clientHeight,
                top + (rect.height - chat.clientHeight) / 2));
            return node._chatTimelineMarker.classList.contains('is-active')
                && Math.abs(chat.scrollTop - target) < 3;
        }""", arg=log_id)

    page.locator("#chat-timeline-track .is-tool").nth(5).click()
    jumped_to(12)
    for button, log_id in [
        ("user-prev", 23), ("user-prev", 1), ("user-next", 23),
        ("final-next", 22), ("final-next", 46), ("final-prev", 22),
        ("notify-next", 44),
    ]:
        page.locator(f"#chat-{button}").click()
        jumped_to(log_id)

    # Starting a drag on a marker must scrub without activating that marker.
    marker = page.locator("#chat-timeline-track .is-user").first.bounding_box()
    page.mouse.move(marker["x"] + marker["width"] / 2, marker["y"] + 8)
    page.mouse.down()
    page.mouse.move(x, track["bottom"] + 20, steps=6)
    page.mouse.up()
    assert page.evaluate("() => $('#chat-timeline-track .is-active').classList.contains('is-notify')")
    scrubbed = _geometry(page)
    assert scrubbed["scroll"] == scrubbed["total"] - scrubbed["client"]


def test_timeline_resizes_with_expansion_images_filter_and_live_rows(timeline_page):
    page = timeline_page
    initial = _geometry(page)
    page.evaluate("""() => {
        const node = $('#chat [data-chat-log-id="1"]');
        const details = document.createElement('details');
        details.id = 'timeline-test-details';
        details.innerHTML = '<summary>More</summary><div style="height:600px"></div>';
        node.append(details);
        $('#load-more-btn').style.paddingBlock = '30px';
        $('#chat > .t3-activity-group').style.display = 'none';
    }""")
    collapsed = _geometry(page)
    _assert_geometry(collapsed)
    assert collapsed["markers"][0]["expectedTop"] != initial["markers"][0]["expectedTop"]
    assert not collapsed["markers"][1]["shown"]
    page.locator("#timeline-test-details summary").evaluate("(el) => el.click()")
    expanded = _geometry(page)
    assert expanded["total"] == collapsed["total"] + 600
    _assert_geometry(expanded)
    page.locator("#timeline-test-details summary").evaluate("(el) => el.click()")
    assert _geometry(page)["total"] == collapsed["total"]

    page.evaluate("""async () => {
        const img = document.createElement('img');
        $('#chat [data-chat-log-id="22"]').append(img);
        img.src = 'data:image/svg+xml,' + encodeURIComponent(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="500"/>');
        await img.decode();
        deliver(row(47, 'status', 'Live update'));
    }""")
    live = _geometry(page)
    assert live["total"] > collapsed["total"] + 500
    assert live["markers"][-1]["id"] == "47"
    _assert_geometry(live)

    page.set_viewport_size({"width": 1100, "height": 680})
    resized = _geometry(page)
    assert resized["track"]["height"] < live["track"]["height"]
    _assert_geometry(resized)
    page.locator("#settings-btn").click()
    page.locator("#chat-answers-toggle").click()
    filtered = _geometry(page)
    assert {marker["id"] for marker in filtered["markers"] if marker["shown"]} == {"22", "46"}
    _assert_geometry(filtered)
    page.locator("#chat-answers-toggle").click()
    _assert_geometry(_geometry(page))

    # A giant message keeps its true share, while minimum ticks can overlap
    # without changing any position, including beside the giant message.
    page.evaluate("""() => { $('#chat [data-chat-log-id="1"]').style.height = '30000px'; }""")
    dense = _geometry(page)
    assert dense["markers"][0]["height"] > dense["track"]["height"] * 0.85
    assert any(marker["visible"] and marker["height"] == 3 for marker in dense["markers"])
    _assert_geometry(dense)
