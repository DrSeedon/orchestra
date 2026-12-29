"""Immediate sends through the real dashboard, with both HTTP responses held open."""

import pytest
from playwright.sync_api import expect

from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_ui_unread_and_steer_order import (
    _base_logs,
    _base_orchs,
    _base_sessions,
    _open_v1520_harness,
)


@pytest.mark.browser
def test_enter_and_click_send_independently_before_first_response(dashboard_browser):
    page, state, _, errors = _open_v1520_harness(
        dashboard_browser, orchestrators=_base_orchs(), sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(),
    )
    held = []
    try:
        page.wait_for_function("() => _chatSnapshotReady && eventSource?.onmessage != null")
        page.route("**/api/sessions/*/send", lambda route: held.append(route))
        # Measure dispatch before the input event finishes, independent of host/network speed.
        page.evaluate("""() => {
            const original = window.fetch;
            const posts = [];
            window.dispatches = [];
            window.fetch = (url, opts) => {
                if (String(url).endsWith('/send') && opts.method === 'POST')
                    posts.push(JSON.parse(opts.body).message);
                return original(url, opts);
            };
            for (const [selector, event] of [['#chat-input', 'keydown'], ['#send-btn', 'click']]) {
                document.querySelector(selector).addEventListener(event, () => {
                    dispatches.push([posts.slice(), document.querySelectorAll('.debounce-ring').length]);
                });
            }
        }""")
        composer = page.locator("#chat-input")
        messages = ["rapid", "rapid follow-up"]
        for index, message in enumerate(messages):
            composer.fill(message)
            with page.expect_request("**/api/sessions/*/send", timeout=3000) as pending:
                if index == 0:
                    composer.press("Enter")
                else:
                    page.locator("#send-btn").click()
            assert pending.value.method == "POST"
            assert pending.value.post_data_json == {
                "message": message, "channel": "dashboard", "scope": "/tmp/proj-a", "after_turn": False,
            }
            assert page.evaluate("dispatches.at(-1)") == [messages[:index + 1], 0]
            expect(composer).to_have_value("")

        users = page.locator("#chat .chat-user")
        expect(users).to_have_count(3)  # one existing history row
        assert users.all_text_contents()[-2:] == messages
        assert len(held) == 2
        for route in reversed(held):
            route.fulfill(json={"ok": True})
        for index in (1, 1, 0):  # out of order, including a reconnect replay
            page.evaluate("row => __emitSse(row)", {
                "type": "user_message", "origin": "user", "id": 501 + index,
                "origin_detail": {"senders": ["user"], "subtype": "dashboard"},
                "content": f"[12:34] {messages[index]}", "display_content": messages[index],
            })
        expect(users).to_have_count(3)
        for index, message in enumerate(messages):
            expect(users.nth(index + 1)).to_have_attribute("data-chat-log-id", str(501 + index))
            expect(users.nth(index + 1)).to_have_text(message)
        expect(page.locator(".debounce-ring")).to_have_count(0)
        assert not errors
    finally:
        state["context"].close()
