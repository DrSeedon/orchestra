"""Playwright regression tests for V-1460: live SSE DOM ordering for ACP segments and tools."""

from __future__ import annotations

import pytest
from playwright.sync_api import Browser, Page

from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_v1403_chat_t3_collapse import _open_t3_chat_page


def _open_stream_order_page(
    browser: Browser,
    *,
    compact_mode: bool = False,
) -> tuple[Page, list[str], list[str]]:
    page = _open_t3_chat_page(browser, language="ru", compact_mode=compact_mode)
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    return page, console_errors, page_errors


def _chat_children_summary(page: Page) -> list[dict]:
    return page.evaluate("""() => [...document.querySelectorAll('#chat > *')].map(el => ({
        t3: el.dataset.t3ActivityGroup || '',
        sealed: el.dataset.t3Sealed || '',
        live: el.dataset.live || '',
        steps: el.dataset.t3StepCount || '',
        segId: el.dataset.segmentId || '',
        acpLive: el.dataset.acpSegmentLive || '',
        ia: el.dataset.chatInterAgent || '',
        streaming: el.classList.contains('streaming'),
        isBot: el.classList.contains('chat-bot'),
        logId: el.dataset.chatLogId || '',
        text: el.innerText.trim(),
    }))""")


def test_v1460_acp_thinking_stream_before_durable_text_preserves_dom_order(
    dashboard_browser: Browser,
):
    """Case 1 (exact University-orchestrator repro): thinking_stream(:4) before durable text(:3) must NEVER invert DOM order."""
    page, console_errors, page_errors = _open_stream_order_page(dashboard_browser)
    try:
        # 1..4: tool -> tool_result -> stream(:3) -> thinking_stream(:4) BEFORE durable text(:3)!
        mid_after_thought = page.evaluate("""() => {
            addChatEntry('tool', 'run_command: ' + JSON.stringify({CommandLine: 'python check_lr3.py', toolSummary: 'Run LR3 check'}), '2026-12-12T01:00:01Z', null, {id: 1549655, tool_use_id: 'acp:s:t:call_1'});
            addChatEntry('tool_result', 'ok', '2026-12-12T01:00:02Z', null, {id: 1549656, tool_use_id: 'acp:s:t:call_1'});
            addChatEntry('stream', 'Replacing LR3...', null, null, {item_id: 'acp:s:t:3'});
            addChatEntry('thinking_stream', 'Verified...', null, null, {item_id: 'acp:s:t:4'});
            return [...document.querySelectorAll('#chat > *')].map(el => ({
                t3: el.dataset.t3ActivityGroup || '',
                sealed: el.dataset.t3Sealed || '',
                live: el.dataset.live || '',
                segId: el.dataset.segmentId || '',
                acpLive: el.dataset.acpSegmentLive || '',
                streaming: el.classList.contains('streaming'),
                text: el.innerText.trim(),
            }));
        }""")
        assert len(mid_after_thought) == 3, mid_after_thought
        assert mid_after_thought[0]["t3"] == "1" and mid_after_thought[0]["sealed"] == "1"
        assert mid_after_thought[1]["segId"] == "acp:s:t:3"
        assert mid_after_thought[1]["acpLive"] == "0"
        assert mid_after_thought[1]["streaming"] is False
        assert "Replacing LR3..." in mid_after_thought[1]["text"]
        assert mid_after_thought[2]["t3"] == "1" and mid_after_thought[2]["live"] == "1" and mid_after_thought[2]["sealed"] == ""

        # 5: Durable text(:3) arrives late -> finalizes in-place ABOVE group2 without sealing group2!
        mid_after_durable_text3 = page.evaluate("""() => {
            addChatEntry('text', 'Replacing LR3...', '2026-12-12T01:00:04Z', null, {id: 1549660, event_id: 'acp:s:t:3'});
            return [...document.querySelectorAll('#chat > *')].map(el => ({
                t3: el.dataset.t3ActivityGroup || '',
                sealed: el.dataset.t3Sealed || '',
                live: el.dataset.live || '',
                segId: el.dataset.segmentId || '',
                logId: el.dataset.chatLogId || '',
                text: el.innerText.trim(),
            }));
        }""")
        assert len(mid_after_durable_text3) == 3, mid_after_durable_text3
        assert mid_after_durable_text3[1]["segId"] == "acp:s:t:3"
        assert mid_after_durable_text3[1]["logId"] == "1549660"
        assert mid_after_durable_text3[2]["t3"] == "1" and mid_after_durable_text3[2]["live"] == "1" and mid_after_durable_text3[2]["sealed"] == ""

        # 6..8: thinking(:4) -> stream(:5) -> text(:5)
        page.evaluate("""() => {
            addChatEntry('thinking', 'Verified...', '2026-12-12T01:00:05Z', null, {id: 1549664, event_id: 'acp:s:t:4'});
            addChatEntry('stream', 'Done!', null, null, {item_id: 'acp:s:t:5'});
            addChatEntry('text', 'Done!', '2026-12-12T01:00:06Z', null, {id: 1549668, event_id: 'acp:s:t:5'});
        }""")

        final_order = _chat_children_summary(page)
        assert len(final_order) == 4, final_order
        # Strict order: [group1(run_command), text3("Replacing LR3..."), group2(thinking4), text5("Done!")]
        assert final_order[0]["t3"] == "1" and final_order[0]["steps"] == "1" and final_order[0]["sealed"] == "1"
        assert final_order[1]["segId"] == "acp:s:t:3" and final_order[1]["isBot"] is True
        assert "Replacing LR3..." in final_order[1]["text"]
        assert final_order[2]["t3"] == "1" and final_order[2]["steps"] == "1" and final_order[2]["sealed"] == "1"
        assert final_order[3]["segId"] == "acp:s:t:5" and final_order[3]["isBot"] is True
        assert "Done!" in final_order[3]["text"]

        # Expand group2 to verify it holds thinking(:4) and group1 holds run_command
        groups = page.locator("#chat > .t3-activity-group")
        groups.nth(0).locator(".t3-activity-toggle").click()
        groups.nth(1).locator(".t3-activity-toggle").click()
        assert "Run LR3 check" in groups.nth(0).inner_text()
        assert "Verified..." in groups.nth(1).inner_text()

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


def test_v1460_late_durable_earlier_segment_inserts_before_newer_live_segment(
    dashboard_browser: Browser,
):
    """Case 2: late durable thinking(:2) / text(:2) STILL inserts BEFORE newer live stream(:3), while durable thinking(:4) appends AFTER."""
    page, console_errors, page_errors = _open_stream_order_page(dashboard_browser)
    try:
        # 2a: stream(:3) arrives first, then late durable thinking(:2) -> group(thinking2) BEFORE text3
        order_2a = page.evaluate("""() => {
            addChatEntry('stream', 'Final', null, null, {item_id: 'acp:s:t:3'});
            addChatEntry('thinking', 'Earlier thought', '2026-12-12T01:05:00Z', null, {id: 50001, event_id: 'acp:s:t:2'});
            return [...document.querySelectorAll('#chat > *')].map(el => ({
                t3: el.dataset.t3ActivityGroup || '',
                segId: el.dataset.segmentId || '',
                acpLive: el.dataset.acpSegmentLive || '',
                streaming: el.classList.contains('streaming'),
                text: el.innerText.trim(),
            }));
        }""")
        assert len(order_2a) == 2, order_2a
        assert order_2a[0]["t3"] == "1"
        assert order_2a[1]["segId"] == "acp:s:t:3"
        assert order_2a[1]["acpLive"] == "1"
        assert order_2a[1]["streaming"] is True
        assert "Final" in order_2a[1]["text"]

        # 2b: durable thinking(:4) arriving directly while stream(:3) is live MUST append AFTER text3 (Rule 2!)
        order_2b = page.evaluate("""() => {
            addChatEntry('thinking', 'Later thought', '2026-12-12T01:05:02Z', null, {id: 50002, event_id: 'acp:s:t:4'});
            return [...document.querySelectorAll('#chat > *')].map(el => ({
                t3: el.dataset.t3ActivityGroup || '',
                segId: el.dataset.segmentId || '',
                acpLive: el.dataset.acpSegmentLive || '',
                text: el.innerText.trim(),
            }));
        }""")
        assert len(order_2b) == 3, order_2b
        assert order_2b[0]["t3"] == "1"
        assert order_2b[1]["segId"] == "acp:s:t:3"
        assert order_2b[2]["t3"] == "1"

        # 2c: late durable text(:1) before live stream(:5) inserts in order
        order_2c = page.evaluate("""() => {
            const chat = document.querySelector('#chat');
            chat.replaceChildren();
            _acpSegments.clear();
            addChatEntry('stream', 'Segment five', null, null, {item_id: 'acp:s:t2:5'});
            addChatEntry('text', 'Segment one', '2026-12-12T01:06:00Z', null, {id: 50010, event_id: 'acp:s:t2:1'});
            return [...chat.children].map(el => ({
                segId: el.dataset.segmentId || '',
                acpLive: el.dataset.acpSegmentLive || '',
                text: el.innerText.trim(),
            }));
        }""")
        assert [row["segId"] for row in order_2c] == ["acp:s:t2:1", "acp:s:t2:5"], order_2c
        assert order_2c[1]["acpLive"] == "1"

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


@pytest.mark.parametrize("compact_mode", [False, True], ids=["default_mode", "compact_mode"])
def test_v1460_live_tool_after_live_acp_text_keeps_text_above_tool(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    """Case 3a: stream(acp:s:t:1) -> live tool(run_command) -> text(acp:s:t:1) -> tool_result -> text(acp:s:t:2)."""
    page, console_errors, page_errors = _open_stream_order_page(
        dashboard_browser,
        compact_mode=compact_mode,
    )
    try:
        page.evaluate("""() => {
            addChatEntry('stream', 'Running check...', null, null, {item_id: 'acp:s:t:1'});
            addChatEntry('tool', 'run_command: ' + JSON.stringify({CommandLine: 'pytest -q', toolSummary: 'Run pytest'}), '2026-12-12T01:10:01Z', null, {id: 60001, tool_use_id: 'acp:s:t:call_run'});
            addChatEntry('text', 'Running check...', '2026-12-12T01:10:02Z', null, {id: 60002, event_id: 'acp:s:t:1'});
            addChatEntry('tool_result', '5 passed', '2026-12-12T01:10:03Z', null, {id: 60003, tool_use_id: 'acp:s:t:call_run'});
            addChatEntry('text', 'All green', '2026-12-12T01:10:04Z', null, {id: 60004, event_id: 'acp:s:t:2'});
        }""")

        order = _chat_children_summary(page)
        assert len(order) == 3, order
        assert order[0]["segId"] == "acp:s:t:1" and "Running check..." in order[0]["text"]
        assert order[1]["t3"] == "1" and order[1]["steps"] == "1" and order[1]["sealed"] == "1"
        assert order[2]["segId"] == "acp:s:t:2" and "All green" in order[2]["text"]

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


def test_v1460_live_tool_after_legacy_stream_bubble_and_inter_agent_tool(
    dashboard_browser: Browser,
):
    """Case 3b & 3c: non-ACP streamBubble + live tool, and ACP live text + outgoing send_message tool."""
    page, console_errors, page_errors = _open_stream_order_page(dashboard_browser)
    try:
        # 3b: Legacy streamBubble -> live tool -> durable text -> tool_result -> final text (NO duplicate bubbles!)
        legacy_order = page.evaluate("""() => {
            addChatEntry('stream', 'Checking logs...', null, null, {});
            addChatEntry('tool', 'Bash: ' + JSON.stringify({command: 'tail -n 20 app.log', description: 'Tail app log'}), '2026-12-12T01:20:01Z', null, {id: 70001, tool_use_id: 'legacy-call-1'});
            addChatEntry('text', 'Checking logs...', '2026-12-12T01:20:02Z', null, {id: 70002});
            addChatEntry('tool_result', 'clean', '2026-12-12T01:20:03Z', null, {id: 70003, tool_use_id: 'legacy-call-1'});
            addChatEntry('text', 'Logs are clean.', '2026-12-12T01:20:04Z', null, {id: 70004});
            return [...document.querySelectorAll('#chat > *')].map(el => ({
                t3: el.dataset.t3ActivityGroup || '',
                sealed: el.dataset.t3Sealed || '',
                isBot: el.classList.contains('chat-bot'),
                logId: el.dataset.chatLogId || '',
                text: el.innerText.trim(),
            }));
        }""")
        assert len(legacy_order) == 3, legacy_order
        assert legacy_order[0]["isBot"] is True and legacy_order[0]["logId"] == "70002"
        assert "Checking logs..." in legacy_order[0]["text"]
        assert legacy_order[1]["t3"] == "1" and legacy_order[1]["sealed"] == "1"
        assert legacy_order[2]["isBot"] is True and legacy_order[2]["logId"] == "70004"
        assert "Logs are clean." in legacy_order[2]["text"]

        # 3c: ACP live text -> live inter-agent outgoing send_message tool -> durable text
        ia_order = page.evaluate("""() => {
            const chat = document.querySelector('#chat');
            chat.replaceChildren();
            _acpSegments.clear();
            addChatEntry('stream', 'Sending update to CTO...', null, null, {item_id: 'acp:s:t3:1'});
            addChatEntry('tool', 'mcp__orchestra__send_message: ' + JSON.stringify({to: 'orchestra-cto', message: 'Fix verified'}), '2026-12-12T01:25:01Z', null, {id: 71001, tool_use_id: 'acp:s:t3:call_msg'});
            addChatEntry('text', 'Sending update to CTO...', '2026-12-12T01:25:02Z', null, {id: 71002, event_id: 'acp:s:t3:1'});
            addChatEntry('tool_result', "Message sent to 'orchestra-cto'", '2026-12-12T01:25:03Z', null, {id: 71003, tool_use_id: 'acp:s:t3:call_msg'});
            return [...chat.children].map(el => ({
                segId: el.dataset.segmentId || '',
                ia: el.dataset.chatInterAgent || '',
                text: el.innerText.trim(),
            }));
        }""")
        assert len(ia_order) == 2, ia_order
        assert ia_order[0]["segId"] == "acp:s:t3:1" and "Sending update to CTO..." in ia_order[0]["text"]
        assert ia_order[1]["ia"] == "out" and "orchestra-cto" in ia_order[1]["text"]

        # 4: Unit check for _acpSegmentOrder helper
        orders = page.evaluate("""() => ({
            acpNumeric: _acpSegmentOrder('acp:sid:turn:3'),
            acpMsgNumeric: _acpSegmentOrder('acp:sid:turn:msg:12'),
            rtAcpNumeric: _acpSegmentOrder('rt:acp:step-1:7'),
            rtAcpWithIdx: _acpSegmentOrder('rt:acp:step-1:7:0'),
            acpNonNumeric: _acpSegmentOrder('acp:ui:A'),
            empty: _acpSegmentOrder(''),
            plain: _acpSegmentOrder('random-id'),
        })""")
        assert orders == {
            "acpNumeric": 3,
            "acpMsgNumeric": 12,
            "rtAcpNumeric": 7,
            "rtAcpWithIdx": 7,
            "acpNonNumeric": None,
            "empty": None,
            "plain": None,
        }, orders

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()
