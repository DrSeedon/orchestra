"""Unread history regression coverage for the merge gate and the dashboard in Chromium."""

import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "/example/unread"
KEY = f"{SCOPE}\0alpha"
LAST_PAGE = 2**31 - 1
DIVIDER = "#chat > .chat-unread-divider"
OLDER_ROUTE_HELD = "Older history route held"


def test_unread_history_node():
    node = shutil.which("node")
    assert node, "Node is required for the unread history contract"
    subprocess.run([node, ROOT / "tests/chat_unread_window.cjs"], check=True, timeout=15)


def _logs(count, *, workload=False):
    rows = []
    for index in range(1, count + 1):
        row = dict(id=index * 11, session_id="alpha", type="text",
                   content=f"Reply number {index}", ts="2026-01-01T12:00:00Z")
        if workload and index % 20 not in (0, 1, 6):
            row.update(type="thinking", content=f"Reasoning step {index}")
            if index % 4 == 2:
                row.update(type="tool", tool_name="Read", tool_use_id=f"call-{index}",
                           content='Read: {"file_path":"sample.txt"}')
            elif index % 4 == 3:
                row.update(type="tool_result", tool_name="Read", tool_use_id=f"call-{index - 1}",
                           content=f"File content {index}")
        rows.append(row)
    return rows


@pytest.fixture
def reader(dashboard_browser):
    opened = []

    def open_chat(data, receipt, *, older="ok", receipt_session=None):
        context = dashboard_browser.new_context(viewport={"width": 1280, "height": 760})
        page = context.new_page()
        errors = []
        opened.append((context, errors))
        page.on("pageerror", lambda error: errors.append(str(error)))
        requests, acks, held = [], [], []
        controls = {"status": 200, "older": older}
        agents = [
            {"id": a, "name": a, "scope": SCOPE, "status": "idle", "role": "orchestrator",
             "is_orchestrator": a == "alpha", "model": "sample"}
            for a in ("alpha", "beta")
        ]
        agents[0].update(last_log_id=data[-1]["id"],
                         last_assistant_log_id=max(r["id"] for r in data if r["type"] == "text"))
        beta = [dict(id=11, session_id="beta", type="text", content="Other chat")]

        settings = {
            "lastOrchScope": SCOPE,
            "lastOrchName": "alpha",
            "orchestraChatReadReceipts": json.dumps({KEY: receipt} if receipt else {}),
            "orchestra_unread_scopes_v1": json.dumps([SCOPE]),
            "orchestra_seen_activity_v1": json.dumps({
                SCOPE: {"lastLogId": receipt, "lastAssistantLogId": receipt},
            }),
        }
        if receipt_session:
            settings["orchestraChatOfflineSnapshots"] = json.dumps({
                KEY: {"sessionId": receipt_session, "rows": [dict(id=receipt, type="text", content="Old chat")]},
            })
        page.add_init_script(f"""
            window.__ORCH_LANG__ = 'en';
            for (const [k, v] of Object.entries({json.dumps(settings)})) localStorage.setItem(k, v);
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

        def dashboard(route):
            response = route.fetch()
            route.fulfill(response=response, body=response.text().replace(
                "<head>", '<head><meta name="tg-read-sync" content="enabled">', 1))

        def api(route):
            parsed = urlsplit(route.request.url)
            query = parse_qs(parsed.query)
            if parsed.path == "/api/orchestrators":
                route.fulfill(json=agents[:1])
            elif parsed.path == "/api/sessions":
                route.fulfill(json=agents)
            elif parsed.path.endswith("/logs"):
                agent = parsed.path.split("/")[3]
                before = int(query["before_id"][0])
                limit = int(query["limit"][0])
                etag = route.request.headers.get("if-none-match")
                requests.append((agent, before, limit, etag))
                rows = [r for r in (data if agent == "alpha" else beta) if r["id"] < before][-limit:]
                if agent == "alpha" and before != LAST_PAGE and controls["older"] == "hold":
                    held.append((route, rows))
                    page.evaluate("message => console.debug(message)", OLDER_ROUTE_HELD)
                elif agent == "alpha" and before != LAST_PAGE and controls["older"] == "fail":
                    route.fulfill(status=503, json={"error": "temporarily unavailable"})
                elif agent == "alpha" and before == LAST_PAGE and controls["status"] == 304 and etag:
                    route.fulfill(status=304, headers={"ETag": '"alpha"'})
                else:
                    route.fulfill(json=rows, headers={"ETag": f'"{agent}"'})
            elif parsed.path == "/api/native-requests/csrf":
                route.fulfill(json={"token": "test-csrf"})
            elif parsed.path.endswith("/read-ack"):
                acks.append(route.request.post_data_json)
                route.fulfill(json={"ok": True})
            elif parsed.path == "/api/models":
                route.fulfill(json={"models": [], "scope_policies": {}})
            else:
                route.fulfill(json={})

        page.route(tf._DASHBOARD_ORIGIN + "/", dashboard)
        page.route("**/api/**", api)
        page.goto(tf._DASHBOARD_ORIGIN + "/", wait_until="domcontentloaded")
        page.bring_to_front()
        return page, requests, acks, held, controls

    yield open_chat
    for context, errors in opened:
        context.close()
        assert not errors


def _ready(page, agent="alpha"):
    page.wait_for_function(
        "agent => selectedAgent === agent && _chatSnapshotReady && !scrollAfterLoad && !_pendingChatRestore",
        arg=agent,
    )
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def _assert_divider(page, after):
    divider = page.locator(DIVIDER)
    expect(divider).to_be_in_viewport()
    expect(divider).to_have_text("Unread messages")
    assert divider.evaluate("node => Number(node.nextElementSibling.dataset.chatLogId)") == after


def _alpha_requests(requests):
    return [request[1:] for request in requests if request[0] == "alpha"]


@pytest.mark.browser
@pytest.mark.parametrize("unread", [140, 1500])
def test_unread_window_opens_at_sparse_receipt_with_context_and_live_tail(reader, unread):
    data = _logs(25 + unread, workload=True)
    receipt = 25 * 11 + 4
    page, requests, acks, _, _ = reader(data, receipt)
    _ready(page)
    if unread == 140:
        _assert_divider(page, 26 * 11)
    else:
        expect(page.locator(DIVIDER)).to_be_in_viewport()
        expect(page.locator(DIVIDER)).to_have_text("Unread messages (above loaded window)")
    window = data[10:] if unread == 140 else data[-200:]
    assert page.evaluate("() => [..._renderedLogIds]") == [row["id"] for row in window]
    assert _alpha_requests(requests)[0][:2] == (LAST_PAGE, 100)
    assert len(_alpha_requests(requests)) == 2
    assert page.evaluate("eventSource.url").endswith(f"after_id={data[-1]['id']}")
    assert page.evaluate("() => [_unreadTabs.has(currentScope), _loadSeenActivity()[currentScope].lastLogId]") == [
        True, receipt,
    ]
    incoming = dict(id=data[-1]["id"] + 11, session_id="alpha", type="text", content="Live reply")
    before = page.locator(DIVIDER).bounding_box()["y"]
    initial_count = int(page.locator("#chat-jump-latest").get_attribute("data-unread-count"))
    assert initial_count > 0
    page.evaluate("row => { emitRow(row); emitRow(row); }", incoming)
    expect(page.locator(f'#chat [data-chat-log-id="{incoming["id"]}"]')).to_have_count(1)
    expect(page.locator("#chat-jump-latest")).to_have_attribute("data-unread-count", str(initial_count + 1))
    assert page.locator(DIVIDER).bounding_box()["y"] == pytest.approx(before, abs=1)
    assert acks == []


@pytest.mark.browser
@pytest.mark.parametrize("receipt", [None, 200 * 11, 150 * 11])
def test_no_older_requests_for_unknown_read_or_covered_receipt(reader, receipt):
    page, requests, _, _, _ = reader(_logs(200), receipt)
    _ready(page)
    assert _alpha_requests(requests) == [(LAST_PAGE, 100, None)]
    assert page.evaluate("_renderedLogIds.size") == 100
    if receipt and receipt < 200 * 11:
        _assert_divider(page, receipt + 11)


@pytest.mark.browser
@pytest.mark.parametrize("failure", [False, True])
def test_partial_window_recovers_with_previous_100_without_false_ack(reader, failure):
    data = _logs(390 if not failure else 245, workload=True)
    receipt = 25 * 11
    page, requests, acks, _, controls = reader(data, receipt, older="fail" if failure else "ok")
    _ready(page)
    divider = page.locator(DIVIDER)
    expect(divider).to_have_attribute("data-older-than-window", "1")
    assert page.evaluate("_renderedLogIds.size") == (100 if failure else 200)
    # Check past the ACK dwell while the missing history is still unavailable.
    page.wait_for_timeout(2150)
    assert acks == []
    assert page.evaluate("() => [_chatReadReceipt(_chatPositionKey()), _loadSeenActivity()[currentScope].lastLogId]") == [
        receipt, receipt,
    ]
    controls["older"] = "ok"
    previous = page.locator("#load-more-btn")
    expect(previous).to_have_text("▲ Load previous 100")
    previous.click()
    page.wait_for_function("() => !$('#load-more-btn')?.disabled")
    expect(divider).to_have_attribute("data-older-than-window", "1")
    previous.click()
    _assert_divider(page, 26 * 11)
    assert [r[1] for r in _alpha_requests(requests)[-2:]] == [100, 100]


@pytest.mark.browser
@pytest.mark.parametrize("failure", [False, True])
def test_jump_past_unloaded_history_reads_and_acknowledges_the_chat(reader, failure):
    data = _logs(390 if not failure else 245, workload=True)
    page, _, acks, _, _ = reader(data, 25 * 11, older="fail" if failure else "ok")
    _ready(page)
    expect(page.locator(DIVIDER)).to_have_attribute("data-older-than-window", "1")
    page.locator("#chat-jump-latest").click()
    last = data[-1]["id"]
    assert page.evaluate("() => [_chatReadReceipt(_chatPositionKey()), _loadSeenActivity()[currentScope].lastLogId]") == [
        last, last,
    ]
    expect(page.locator(DIVIDER)).to_have_count(0)
    page.wait_for_function("() => _tgReadSent.size > 0", timeout=6000)
    assert [ack["last_seen_log_id"] for ack in acks] == [max(row["id"] for row in data if row["type"] == "text")]


@pytest.mark.browser
@pytest.mark.parametrize("status", [200, 304])
def test_switch_cancels_warm_expansion_and_retry_reopens_uncovered_receipt(reader, status):
    data = _logs(180)
    page, requests, acks, held, controls = reader(data, data[-1]["id"])
    _ready(page)
    page.evaluate("() => selectAgent('beta')")
    controls.update(status=status, older="hold")
    page.evaluate("key => { localStorage.setItem('orchestraChatReadReceipts', JSON.stringify({[key]: 25 * 11})); }", KEY)
    with page.expect_console_message(lambda message: message.text == OLDER_ROUTE_HELD):
        page.evaluate("""() => {
            const originalApi = api;
            api = (path, opts) => {
                if (path.includes('/alpha/logs') && !path.includes('before_id=2147483647')) {
                    window.olderSignal ??= opts.signal;
                }
                return originalApi(path, opts);
            };
            void selectAgent('alpha');
        }""")
    assert held
    assert page.evaluate("() => window.olderSignal && !olderSignal.aborted && !_chatSnapshotReady && !eventSource")
    assert _alpha_requests(requests)[1] == (LAST_PAGE, 100, '"alpha"')
    page.evaluate("() => selectAgent('beta')")
    assert page.evaluate("olderSignal.aborted")
    _ready(page, "beta")
    assert page.evaluate("() => $('#chat').textContent.includes('Other chat')")
    assert not any(ack["session_id"] == "alpha" for ack in acks)
    assert page.evaluate("key => _chatReadReceipt(key)", KEY) == 25 * 11
    controls["older"] = "ok"
    page.evaluate("() => selectAgent('alpha')")
    _ready(page)
    _assert_divider(page, 26 * 11)
    assert page.evaluate("eventSource.url").endswith(f"after_id={data[-1]['id']}")


@pytest.mark.browser
def test_stale_receipt_from_previous_session_uses_standard_tail(reader):
    page, requests, _, _, _ = reader(_logs(225), 25 * 11, receipt_session="old-session")
    _ready(page)
    expect(page.locator(DIVIDER)).to_have_count(0)
    assert _alpha_requests(requests) == [(LAST_PAGE, 100, None)]
    assert page.evaluate("_renderedLogIds.size") == 100


@pytest.mark.browser
def test_read_expanded_chat_reopens_with_only_the_standard_tail(reader):
    data = _logs(300)
    page, requests, _, _, controls = reader(data, 25 * 11)
    _ready(page)
    assert page.evaluate("_renderedLogIds.size") > 100
    page.locator("#chat-jump-latest").click()
    page.wait_for_function("last => _chatReadReceipt(_chatPositionKey()) === last", arg=data[-1]["id"])
    page.evaluate("() => selectAgent('beta')")
    controls["status"] = 304
    page.evaluate("() => selectAgent('alpha')")
    _ready(page)
    expect(page.locator(DIVIDER)).to_have_count(0)
    assert page.evaluate("_renderedLogIds.size") == 100
    assert _alpha_requests(requests) == [(LAST_PAGE, 100, None), (2211, 100, None), (LAST_PAGE, 100, '"alpha"')]


@pytest.mark.browser
def test_live_overflow_recovers_at_end_without_reading_unmounted_replies(reader):
    data = _logs(225)
    page, requests, acks, _, _ = reader(data, 25 * 11)
    _ready(page)
    incoming = _logs(440)[225:]
    data.extend(incoming)
    before = page.locator(DIVIDER).bounding_box()["y"]
    page.evaluate("rows => rows.forEach(emitRow)", incoming)
    assert page.locator(DIVIDER).bounding_box()["y"] == pytest.approx(before, abs=1)
    first_deferred = page.evaluate("$('#chat')._deferredTail.firstId")
    assert page.evaluate("$('#chat').children.length <= _chatTrimLimit")
    assert acks == []
    page.evaluate("""() => {
        const chat = $('#chat');
        chat.dispatchEvent(new WheelEvent('wheel'));
        chat.scrollTop = chat.scrollHeight;
    }""")
    page.wait_for_function("() => _chatSnapshotReady && !$('#chat')._deferredTail")
    _ready(page)
    _assert_divider(page, first_deferred)
    expect(page.locator(f'#chat [data-chat-log-id="{data[-1]["id"]}"]')).to_have_count(1)
    assert _alpha_requests(requests)[-1][:2] == (LAST_PAGE, 100)
    assert page.evaluate("eventSource.url").endswith(f"after_id={data[-1]['id']}")
