"""Reading a large chat to its end must survive project switches and page reloads."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401

pytestmark = pytest.mark.browser

BIG, OTHER = "/example/big", "/example/other"
KEY = f"{BIG}\0big"
LAST_PAGE = 2**31 - 1
JUMP = "#chat-jump-latest"
DIVIDER = "#chat > .chat-unread-divider"
WINDOW = 200


def _turns(count, start=1):
    """Mostly folded steps, like a working orchestrator: 20 rows and two messages per turn."""
    rows = []
    for index in range(start, start + count):
        step = index % 20
        row = dict(id=index * 13, session_id="big", ts="2026-01-01T12:00:00Z", type="thinking",
                   content=f"Reasoning step {index}")
        if step == 1:
            row.update(type="user_message", content=f"Question {index}")
        elif step == 16:
            row.update(type="text", content=f"Reply {index}. " + "Details of the finished work. " * 12)
        elif step in (17, 18, 19, 0):
            row.update(type="status", content=f"Turn status {index}")
        elif step % 3 == 0:
            row.update(type="tool", tool_name="Read", tool_use_id=f"call-{index}",
                       content='Read: {"file_path":"sample.txt"}')
        elif step % 3 == 1:
            row.update(type="tool_result", tool_name="Read", tool_use_id=f"call-{index - 1}",
                       content=f"File content {index}")
        rows.append(row)
    return rows


class Dashboard:
    def __init__(self, page, data):
        self.page, self.data = page, data
        self.requests, self.acks = [], []
        self.older_fails = self.down = False

    def orchestrators(self):
        replies = [row["id"] for row in self.data if row["type"] == "text"]
        common = dict(status="idle", role="orchestrator", is_orchestrator=True, model="sample")
        return [
            # The Telegram cursor stays far behind, as it did in production.
            dict(common, id="big", name="big", scope=BIG, last_log_id=self.data[-1]["id"],
                 last_assistant_log_id=max(replies), tg_read_log_id=self.data[10]["id"]),
            dict(common, id="other", name="other", scope=OTHER, last_log_id=13, last_assistant_log_id=13),
        ]

    def route(self, route):
        parsed = urlsplit(route.request.url)
        query = parse_qs(parsed.query)
        if parsed.path == "/api/orchestrators":
            route.fulfill(json=self.orchestrators())
        elif parsed.path == "/api/sessions":
            scope = query.get("scope", [""])[0]
            route.fulfill(json=[row for row in self.orchestrators() if row["scope"] == scope])
        elif parsed.path.endswith("/logs"):
            if self.down:
                return route.abort()
            before, limit = int(query["before_id"][0]), int(query["limit"][0])
            rows = self.data
            if parsed.path.split("/")[3] == "big":
                self.requests.append((before, limit))
                if self.older_fails and before != LAST_PAGE:
                    return route.fulfill(status=503, json={"error": "temporarily unavailable"})
            else:
                rows = [dict(id=13, session_id="other", type="text", content="Other project")]
            route.fulfill(json=[row for row in rows if row["id"] < before][-limit:])
        elif parsed.path == "/api/native-requests/csrf":
            route.fulfill(json={"token": "test-csrf"})
        elif parsed.path.endswith("/read-ack"):
            self.acks.append(route.request.post_data_json)
            route.fulfill(json={"ok": True})
        elif parsed.path == "/api/models":
            route.fulfill(json={"models": [], "scope_policies": {}})
        else:
            route.fulfill(json={})

    def ready(self, agent="big"):
        self.page.wait_for_function(
            "agent => selectedAgent === agent && _chatSnapshotReady && !scrollAfterLoad && !_pendingChatRestore",
            arg=agent)
        # Past the settle timer, which has its own chance to move the view.
        self.page.wait_for_timeout(700)

    def switch(self, name, scope):
        self.page.evaluate("([name, scope]) => selectOrchestrator(name, scope)", [name, scope])
        self.ready(name)

    def reload(self):
        self.page.reload(wait_until="domcontentloaded")
        self.ready()

    def emit(self, *rows):
        self.data.extend(rows)
        self.page.evaluate("rows => rows.forEach(emitRow)", rows)

    def view(self):
        return self.page.evaluate("""key => {
            const chat = $('#chat');
            return {
                gap: chat.scrollHeight - chat.scrollTop - chat.clientHeight,
                receipt: JSON.parse(localStorage.getItem('orchestraChatReadReceipts') || '{}')[key],
                dividers: document.querySelectorAll('.chat-unread-divider').length,
                rows: _renderedLogIds.size, nodes: chat.children.length,
                jump: !$('#chat-jump-latest').classList.contains('hidden'),
                unread: _unreadTabs.has(currentScope),
                seenReply: _loadSeenActivity()[currentScope]?.lastAssistantLogId,
                follow: _chatFollow, count: Number($('#chat-jump-latest').dataset.unreadCount || 0),
            };
        }""", KEY)

    def assert_read(self):
        view = self.view()
        assert view["gap"] <= 4, view
        assert view["receipt"] == self.data[-1]["id"], view
        assert (view["dividers"], view["jump"], view["unread"]) == (0, False, False), view
        assert view["rows"] <= WINDOW and view["nodes"] <= WINDOW, view


@pytest.fixture
def open_big(dashboard_browser):  # noqa: F811
    context = dashboard_browser.new_context(viewport={"width": 1280, "height": 760})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def open_chat(data, receipt, *, older_fails=False):
        dashboard = Dashboard(page, data)
        dashboard.older_fails = older_fails
        settings = {
            "lastOrchScope": BIG, "lastOrchName": "big",
            "orchestraChatReadReceipts": json.dumps({KEY: receipt}),
            "orchestra_unread_scopes_v1": json.dumps([BIG]),
            "orchestra_seen_activity_v1": json.dumps(
                {BIG: {"lastLogId": receipt, "lastAssistantLogId": receipt}}),
        }
        page.add_init_script(f"""
            window.__ORCH_LANG__ = 'en';
            if (!localStorage.getItem('seeded')) {{
                localStorage.setItem('seeded', '1');
                for (const [k, v] of Object.entries({json.dumps(settings)})) localStorage.setItem(k, v);
            }}
            window.sources = [];
            window.EventSource = class {{
                constructor(url) {{
                    this.url = url;
                    this.readyState = 1;
                    sources.push(this);
                    setTimeout(() => this.onopen?.({{}}), 0);
                }}
                close() {{ this.readyState = 2; }}
            }};
            window.emitRow = row => sources.filter(s => s.readyState === 1)
                .forEach(s => s.onmessage?.({{data: JSON.stringify(row)}}));
        """)

        def index(route):
            response = route.fetch()
            route.fulfill(response=response, body=response.text().replace(
                "<head>", '<head><meta name="tg-read-sync" content="enabled">', 1))

        page.route(tf._DASHBOARD_ORIGIN + "/", index)
        page.route("**/api/**", dashboard.route)
        page.goto(tf._DASHBOARD_ORIGIN + "/", wait_until="domcontentloaded")
        page.bring_to_front()
        dashboard.ready()
        return dashboard

    yield open_chat
    context.close()
    assert not errors


def _scroll_to_end(page):
    page.locator("#chat").hover()
    page.wait_for_function("""() => {
        const chat = $('#chat');
        chat.dispatchEvent(new WheelEvent('wheel'));
        chat.scrollTop = chat.scrollHeight;
        return chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2;
    }""")
    page.wait_for_timeout(100)


@pytest.mark.parametrize("older_fails", [False, True])
@pytest.mark.parametrize("reach_end", ["click", "scroll"])
def test_reading_to_the_end_survives_switches_and_reload(open_big, reach_end, older_fails):
    data = _turns(3000)
    receipt = data[25]["id"]
    big = open_big(data, receipt, older_fails=older_fails)
    page = big.page

    # Opening loads a bounded window and does not mark the unseen rows as read.
    assert sum(limit for _, limit in big.requests) <= WINDOW
    expect(page.locator(DIVIDER)).to_have_text("Unread messages (above loaded window)")
    view = big.view()
    assert view["receipt"] == receipt and view["jump"] and view["rows"] <= WINDOW

    if reach_end == "click":
        page.locator(JUMP).click()
        assert big.view()["gap"] <= 4, "the jump must land at once"
    else:
        _scroll_to_end(page)
    big.assert_read()
    page.wait_for_function("() => _tgReadSent.size > 0", timeout=6000)
    assert big.acks[-1]["last_seen_log_id"] == max(r["id"] for r in data if r["type"] in ("text", "user_message"))

    for _ in range(2):
        big.switch("other", OTHER)
        page.evaluate("() => loadOrchestrators()")
        big.requests.clear()
        big.switch("big", BIG)
        big.assert_read()
        assert big.requests == [(LAST_PAGE, 100)]
    big.reload()
    big.assert_read()
    big.reload()
    big.assert_read()

    # Only a new message brings the unread state back.
    big.switch("other", OTHER)
    data.extend(_turns(20, start=3001))
    big.switch("big", BIG)
    expect(page.locator(DIVIDER)).to_have_text("Unread messages")
    expect(page.locator(DIVIDER)).to_be_in_viewport()


def test_service_steps_after_the_receipt_do_not_reopen_as_unread(open_big):
    """Folded steps advance the journal while the last bubble keeps its older id."""
    data = _turns(616)
    big = open_big(data, data[-1]["id"])
    big.assert_read()
    steps = _turns(200, start=len(data) + 1)
    for row in steps:
        row.update(type="thinking", content="Working")
        row.pop("tool_name", None)
        row.pop("tool_use_id", None)
    big.emit(*steps[:20])
    big.page.wait_for_timeout(200)
    big.assert_read()
    # The agent keeps working while another project is open.
    big.switch("other", OTHER)
    data.extend(steps[20:60])
    big.switch("big", BIG)
    assert big.view()["dividers"] == 0 and big.view()["gap"] <= 4
    big.switch("other", OTHER)
    data.extend(steps[60:])
    big.switch("big", BIG)
    assert big.view()["dividers"] == 0 and big.view()["gap"] <= 4
    big.reload()
    assert big.view()["dividers"] == 0 and big.view()["gap"] <= 4


def test_long_live_session_reopens_with_a_bounded_window(open_big):
    data = _turns(200)
    big = open_big(data, data[-1]["id"])
    big.emit(*_turns(700, start=201))
    big.page.wait_for_timeout(300)
    big.switch("other", OTHER)
    big.switch("big", BIG)
    big.assert_read()


def test_partly_read_gap_keeps_the_receipt(open_big):
    data = _turns(3000)
    big = open_big(data, data[25]["id"])
    big.page.evaluate("""() => {
        const chat = $('#chat');
        chat.dispatchEvent(new WheelEvent('wheel'));
        chat.scrollTop = Math.floor((chat.scrollHeight - chat.clientHeight) / 2);
    }""")
    big.page.wait_for_timeout(2300)
    assert big.view()["receipt"] == data[25]["id"]
    assert big.acks == []


def test_jump_click_survives_a_live_badge_update(open_big):
    """The badge is redrawn while rows stream in, possibly between press and release."""
    data = _turns(3000)
    big = open_big(data, data[25]["id"])
    box = big.page.locator(f"{JUMP} .chat-jump-label").bounding_box()
    big.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    big.page.mouse.down()
    big.emit(*_turns(20, start=3001))
    big.page.evaluate("() => _syncChatJumpButton()")
    big.page.mouse.up()
    big.page.wait_for_timeout(200)
    view = big.view()
    assert view["gap"] <= 4 and view["receipt"] == data[-1]["id"], view
    assert (view["dividers"], view["jump"]) == (0, False), view


def _service_tail(messages, steps):
    data = _turns(messages)
    for row in _turns(steps, start=messages + 1):
        data.append(dict(id=row["id"], session_id="big", ts=row["ts"], type="thinking", content="Working"))
    return data


def test_service_only_tail_finds_the_messages_above_it(open_big):
    data = _service_tail(2000, 150)
    big = open_big(data, data[25]["id"])
    expect(big.page.locator(DIVIDER)).to_have_text("Unread messages (above loaded window)")
    assert big.view()["receipt"] == data[25]["id"]
    big.page.locator(JUMP).click()
    view = big.view()
    assert view["receipt"] == data[-1]["id"] and view["dividers"] == 0, view
    big.switch("other", OTHER)
    big.switch("big", BIG)
    assert big.view()["dividers"] == 0 and big.view()["gap"] <= 4
    big.reload()
    assert big.view()["dividers"] == 0 and big.view()["gap"] <= 4


def test_unknown_history_above_service_rows_is_not_read_without_input(open_big):
    data = _service_tail(2000, 150)
    receipt = data[25]["id"]
    big = open_big(data, receipt, older_fails=True)
    # The folded steps fit the screen, so the view is at the end with no message shown.
    assert big.view()["gap"] <= 4
    big.page.wait_for_timeout(2300)
    assert big.view()["receipt"] == receipt and big.view()["dividers"] == 1
    big.switch("other", OTHER)
    assert big.view()["receipt"] == receipt
    big.switch("big", BIG)
    assert big.view()["receipt"] == receipt
    big.page.locator("#chat").hover()
    big.page.mouse.wheel(0, 200)
    big.page.wait_for_function("([key, id]) => _chatReadReceipt(key) === id", arg=[KEY, data[-1]["id"]])
    assert big.view()["dividers"] == 0


@pytest.mark.parametrize("cover", ["hidden", "offline"])
def test_unseen_window_is_never_read(open_big, cover):
    data = _turns(3000)
    receipt = data[25]["id"]
    big = open_big(data, receipt)
    big.switch("other", OTHER)
    if cover == "hidden":
        big.page.evaluate("""() => {
            Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        big.switch("big", BIG)
    else:
        big.down = True
        big.page.context.set_offline(True)
        big.page.evaluate("([name, scope]) => selectOrchestrator(name, scope)", ["big", BIG])
        expect(big.page.locator("#chat")).to_have_attribute("data-offline-snapshot", "1")
    big.page.evaluate("() => { const chat = $('#chat'); chat.scrollTop = chat.scrollHeight; }")
    big.page.wait_for_timeout(2300)
    assert big.view()["receipt"] == receipt
    assert not [ack for ack in big.acks if ack["session_id"] == "big"]


def _short_window(kind):
    """An old receipt, unseen replies above, and a loaded window that fits the screen."""
    data = _turns(3000)
    for index in range(-200 if kind != "failed_backfill" else -100, 0):
        data[index] = dict(id=data[index]["id"], session_id="big", ts=data[index]["ts"], type="thinking",
                           content="Working")
    if kind != "failed_backfill":
        data[-1].update(type="text" if kind == "reply" else "user_message", content="Short message")
    return data


@pytest.mark.parametrize("kind", ["reply", "question", "failed_backfill"])
def test_short_window_is_read_only_after_a_deliberate_move_to_its_end(open_big, kind):
    data = _short_window(kind)
    receipt = data[25]["id"]
    big = open_big(data, receipt, older_fails=kind == "failed_backfill")
    page = big.page
    replies = [row["id"] for row in data if row["type"] == "text"]

    def assert_unread():
        view = big.view()
        assert view["gap"] <= 4, "the window must fit the screen"
        assert view["receipt"] == receipt and view["dividers"] == 1, view
        assert big.acks == []
        if kind != "reply":  # Its newest reply is above the window; no one has seen it.
            assert view["seenReply"] == receipt and view["unread"], view

    page.wait_for_timeout(2300)
    assert_unread()
    # Clicking an empty area, a row arriving meanwhile and scrolling up are not reading.
    box = page.locator("#chat").bounding_box()
    page.mouse.click(box["x"] + 5, box["y"] + box["height"] - 5)
    big.emit(dict(id=data[-1]["id"] + 13, session_id="big", type="thinking", content="Working"))
    page.mouse.wheel(0, -200)
    page.evaluate("() => loadOrchestrators()")
    page.wait_for_timeout(2300)
    assert_unread()
    big.switch("other", OTHER)
    big.switch("big", BIG)
    assert_unread()

    page.locator("#chat").hover()
    page.mouse.wheel(0, 200)
    page.wait_for_function("([key, id]) => _chatReadReceipt(key) === id", arg=[KEY, data[-1]["id"]])
    view = big.view()
    assert (view["dividers"], view["unread"], view["seenReply"]) == (0, False, max(replies)), view
    if kind != "failed_backfill":
        page.wait_for_function("() => _tgReadSent.size > 0", timeout=6000)
        assert len(big.acks) == 1


def _statuses(count, start):
    return [dict(id=(start + i) * 13, session_id="big", ts="2026-01-01T12:00:00Z", type="status",
                 content=f"Service notice {i}") for i in range(count)]


def test_status_heavy_tail_opens_and_reopens_bounded(open_big):
    data = _turns(400) + _statuses(800, 401)
    big = open_big(data, data[-1]["id"])
    view = big.view()
    assert view["nodes"] <= WINDOW + 2 and view["count"] == 0, view
    assert view["dividers"] == 0 and view["gap"] <= 4
    assert sum(limit for _, limit in big.requests) <= 300
    big.page.locator("#load-more-btn").wait_for(state="attached")


@pytest.mark.parametrize("warm", ["parked", "preview"])
def test_live_status_rows_stay_and_reopen_bounded(open_big, warm):
    data = _turns(200)
    big = open_big(data, data[-1]["id"])
    big.emit(*_statuses(520, 201))
    big.page.wait_for_timeout(300)
    assert big.view()["nodes"] <= WINDOW + 2
    big.switch("other", OTHER)
    big.page.evaluate("""drop => {
        if (drop) _disposeParkedChat();
        window.previewNodes = [];
        const mount = _mountChatMemoryPreview;
        _mountChatMemoryPreview = (...args) => {
            const frame = mount(...args);
            previewNodes.push(frame.chat.children.length);
            return frame;
        };
    }""", warm == "preview")
    big.switch("big", BIG)
    mounted = big.page.evaluate("previewNodes")
    assert all(count <= WINDOW + 2 for count in mounted), mounted
    assert mounted or warm == "parked", "the warm preview path must run"
    view = big.view()
    assert view["nodes"] <= WINDOW + 2 and view["dividers"] == 0 and view["gap"] <= 4, view


def test_rows_trimmed_while_reading_above_are_not_read_unseen(open_big):
    data = _turns(616)
    big = open_big(data, data[-1]["id"])
    page = big.page
    page.locator("#chat").hover()
    page.mouse.wheel(0, -900)
    page.wait_for_function("() => !_chatFollow && !_chatAtBottom()")
    replies = [dict(id=(700 + i) * 13, session_id="big", type="text", content=f"Late reply {i}") for i in range(400)]
    big.emit(*replies)
    first_deferred = page.evaluate("$('#chat')._deferredTail.firstId")
    page.evaluate("() => { const chat = $('#chat'); chat.scrollTop = chat.scrollHeight; }")
    page.wait_for_timeout(200)
    assert big.view()["receipt"] < first_deferred
    page.locator(JUMP).click()
    big.ready()
    assert big.view()["receipt"] == data[-1]["id"] and big.view()["gap"] <= 4


def _steps(start):
    common = dict(session_id="big", ts="2026-01-01T12:00:00Z")
    return [
        dict(common, id=start * 13, type="status", content="Service notice"),
        dict(common, id=(start + 1) * 13, type="tool", tool_name="Read", tool_use_id="live",
             content='Read: {"file_path":"sample.txt"}'),
        dict(common, id=(start + 2) * 13, type="tool_result", tool_name="Read", tool_use_id="live", content="ok"),
        dict(common, id=(start + 3) * 13, type="thinking", content="Working"),
    ]


def test_only_messages_count_as_new_below(open_big):
    data = _turns(616)
    big = open_big(data, data[-1]["id"])
    page = big.page
    page.locator("#chat").hover()
    page.mouse.wheel(0, -900)
    page.wait_for_function("() => !_chatFollow && !_chatAtBottom()")
    button = page.locator(JUMP)
    big.emit(*_steps(617))
    page.wait_for_timeout(200)
    expect(button).to_have_attribute("data-unread-count", "0")
    expect(button).to_have_text("↓ Jump to bottom")
    big.emit(dict(id=630 * 13, session_id="big", type="text", content="A real reply"))
    expect(button).to_have_attribute("data-unread-count", "1")
    expect(button.locator(".chat-jump-label")).to_have_text("↓ New below")
    button.click()
    assert big.view()["receipt"] == data[-1]["id"]


@pytest.mark.parametrize("focus", ["chat", "page"])
def test_end_key_follows_the_rows_that_arrive_next(open_big, focus):
    data = _turns(3000)
    big = open_big(data, data[25]["id"])
    page = big.page
    if focus == "chat":
        page.evaluate("() => { const chat = $('#chat'); chat.tabIndex = -1; chat.focus(); }")
    else:
        box = page.locator("#chat").bounding_box()
        page.mouse.click(box["x"] + 5, box["y"] + 40)
    page.keyboard.press("End")
    page.wait_for_function("() => { const c = $('#chat'); return c.scrollHeight - c.scrollTop - c.clientHeight <= 2; }")
    page.wait_for_timeout(300)
    assert big.view()["follow"] and big.view()["receipt"] == data[-1]["id"]
    big.emit(dict(id=data[-1]["id"] + 13, session_id="big", type="text",
                  content="\n\n".join(["Next reply paragraph."] * 8)))
    page.wait_for_timeout(300)
    view = big.view()
    assert view["gap"] <= 4 and view["count"] == 0 and view["receipt"] == data[-1]["id"], view


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_minimap_marker_reads_the_chat_only_when_it_lands_at_the_end(open_big, motion):
    data = _turns(3000)
    receipt = data[25]["id"]
    big = open_big(data, receipt)
    page = big.page
    page.emulate_media(reduced_motion=motion)
    markers = page.locator("#chat-timeline-track .chat-timeline-marker:visible")

    markers.nth(markers.count() // 2).click()
    page.wait_for_timeout(500)
    view = big.view()
    assert view["gap"] > 100 and not view["follow"], view
    assert view["receipt"] == receipt and view["dividers"] == 1 and big.acks == [], view

    markers.last.click()
    page.wait_for_timeout(500)
    big.assert_read()
    assert big.view()["follow"]
    page.wait_for_function("() => _tgReadSent.size > 0", timeout=6000)
    assert len(big.acks) == 1
    big.switch("other", OTHER)
    big.switch("big", BIG)
    big.assert_read()


def _direct_calls(count, start):
    """Messages to other agents keep a card of their own instead of folding into a group."""
    rows = []
    for index in range(start, start + count):
        common = dict(session_id="big", ts="2026-01-01T12:00:00Z", tool_use_id=f"direct-{index}",
                      tool_name="mcp__orchestra__send_message")
        rows += [
            dict(common, id=index * 26, type="tool",
                 content='mcp__orchestra__send_message: {"to":"worker","message":"Start"}'),
            dict(common, id=index * 26 + 13, type="tool_result", content="Message accepted"),
        ]
    return rows


@pytest.mark.parametrize("warm", ["cold", "parked", "preview"])
def test_direct_tool_cards_open_and_reopen_bounded(open_big, warm):
    data = _turns(200)
    calls = _direct_calls(400, 101)
    big = open_big(data + calls if warm == "cold" else data, (calls if warm == "cold" else data)[-1]["id"])
    if warm == "cold":
        assert big.view()["nodes"] <= WINDOW + 2
    else:
        big.emit(*calls)
        big.page.wait_for_timeout(300)
    big.switch("other", OTHER)
    big.page.evaluate("""drop => {
        if (drop) _disposeParkedChat();
        window.previewNodes = [];
        const mount = _mountChatMemoryPreview;
        _mountChatMemoryPreview = (...args) => {
            const frame = mount(...args);
            previewNodes.push(frame.chat.children.length);
            return frame;
        };
    }""", warm == "preview")
    big.switch("big", BIG)
    mounted = big.page.evaluate("previewNodes")
    assert all(count <= WINDOW + 2 for count in mounted), mounted
    assert mounted or warm != "preview", "the warm preview path must run"
    view = big.view()
    assert view["nodes"] <= WINDOW + 2 and view["dividers"] == 0 and view["gap"] <= 4, view
    assert big.page.locator("#chat > [data-chat-inter-agent]").count() >= 50
