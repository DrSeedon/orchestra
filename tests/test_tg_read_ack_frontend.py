"""Real Chromium coverage for the opt-in dashboard read acknowledgement."""

from urllib.parse import parse_qs, urlsplit

import pytest

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401

pytestmark = pytest.mark.browser
ALPHA = "/example/alpha"
BETA = "/example/beta"


def _row(session, log_id, kind="text", content=None):
    return {"id": log_id, "session_id": session, "type": kind, "ts": "2026-01-01T12:00:00Z",
            "content": content or f"Reply {log_id}\n\n" + "\n\n".join(["Extended sample paragraph."] * 8)}


@pytest.fixture
def open_reader(dashboard_browser):
    pages = []

    def open_page(enabled=True):
        context = dashboard_browser.new_context(viewport={"width": 1280, "height": 760})
        page = context.new_page()
        errors = []
        pages.append((context, errors))
        page.on("pageerror", lambda error: errors.append(str(error)))
        agents = [
            {"id": name, "name": name, "scope": scope, "status": "idle", "role": "orchestrator",
             "is_orchestrator": True, "model": "sample", "last_log_id": 9000}
            for name, scope in (("alpha", ALPHA), ("beta", BETA))
        ]
        rows = {ALPHA: [_row("alpha", i) for i in range(1, 13)]
                + [_row("alpha", 13, "turn_end", "Turn complete.")],
                BETA: [_row("beta", 20)]}
        calls, pending, failures, csrf_calls = [], [], [], []
        hold = set()

        page.add_init_script("""(() => {
            window.__sources = [];
            window.EventSource = class {
                constructor(url) {
                    this.url = url;
                    this.readyState = 1;
                    __sources.push(this);
                    setTimeout(() => this.onopen?.({}), 0);
                }
                close() {this.readyState = 2;}
            };
            window.emitRow = row => __sources.filter(source => source.readyState === 1)
                .forEach(source => source.onmessage?.({data: JSON.stringify(row)}));
            window.setTestVisibility = value => {
                Object.defineProperties(document, {
                    visibilityState: {configurable: true, value},
                    hidden: {configurable: true, value: value === 'hidden'},
                });
                document.dispatchEvent(new Event('visibilitychange'));
            };
            // Headless Chromium can keep virtual tabs focused independently.
            let focused = true;
            Object.defineProperty(document, 'hasFocus', {value: () => focused});
            window.setTestFocus = value => {
                focused = value;
                window.dispatchEvent(new FocusEvent(value ? 'focus' : 'blur'));
            };
        })();""")

        def route_dashboard(route):
            response = route.fetch()
            html = response.text()
            if enabled:
                html = html.replace("<head>", '<head><meta name="tg-read-sync" content="enabled">', 1)
            route.fulfill(response=response, body=html)

        def route_api(route):
            url = urlsplit(route.request.url)
            scope = parse_qs(url.query).get("scope", [""])[0]
            if url.path == "/api/orchestrators":
                route.fulfill(json=agents)
            elif url.path == "/api/sessions":
                route.fulfill(json=[agent for agent in agents if agent["scope"] == scope])
            elif url.path.endswith("/logs") and url.path.startswith("/api/sessions/"):
                if scope in hold:
                    pending.append((route, scope))
                else:
                    route.fulfill(json=rows[scope])
            elif url.path == "/api/native-requests/csrf":
                csrf_calls.append(True)
                route.fulfill(json={"token": "synthetic-csrf"})
            elif url.path.endswith("/read-ack"):
                calls.append((url.path, route.request.post_data_json, route.request.headers.get("x-csrf-token")))
                status = failures.pop(0) if failures else 200
                route.fulfill(status=status, json={"ok": status == 200})
            elif url.path == "/api/models":
                route.fulfill(json={"models": [], "scope_policies": {}})
            elif url.path.startswith(("/api/tasks", "/api/jobs", "/api/owner-activity")):
                route.fulfill(json=[])
            elif url.path in ("/api/stats", "/api/usage", "/api/quotas", "/api/restart/pending"):
                route.fulfill(json={})
            else:
                route.continue_()

        page.route(tf._DASHBOARD_ORIGIN + "/", route_dashboard)
        page.route("**/api/**", route_api)
        page.goto(tf._DASHBOARD_ORIGIN + "/", wait_until="domcontentloaded")
        page.bring_to_front()
        _ready(page, "alpha")
        return page, (rows, calls, hold, pending, failures, csrf_calls)

    yield open_page
    for context, errors in pages:
        context.close()
        assert not errors


def _ready(page, name):
    page.wait_for_function(
        "name => _chatSnapshotReady && selectedAgent === name && !scrollAfterLoad && !_pendingChatRestore",
        arg=name,
    )
    page.evaluate("() => document.fonts.ready.then(() => undefined)")


def _pending(page, frontier):
    page.wait_for_function("id => _tgReadPending?.frontier === id", arg=frontier, timeout=8000)


def _interrupt_dwell(page, *, hide):
    # Arm the interruption in the browser so Python scheduling cannot consume
    # the remaining dwell between observing the timer and interrupting it.
    page.wait_for_function("""async hide => {
        if (_tgReadPending?.frontier !== 12) return false;
        await new Promise(resolve => setTimeout(resolve, 450));
        if (hide) setTestVisibility('hidden');
        else setTestFocus(false);
        return true;
    }""", arg=hide, timeout=8000)
    assert page.evaluate("_tgReadPending === null")
    page.wait_for_timeout(2050)


def _click_scope(page, name):
    page.locator(f'#orch-tabs .orch-tab[data-orch-name="{name}"]').click()


def _expected(name, scope, frontier):
    return (f"/api/sessions/{name}/read-ack",
            {"scope": scope, "session_id": name, "last_seen_log_id": frontier}, "synthetic-csrf")


def _jump(page):
    page.evaluate("_scrollChatToBottom()")


def test_read_ack_requires_uninterrupted_focused_visible_bottom_and_fresh_scope(open_reader):
    page, (rows, calls, hold, pending, _, _) = open_reader()
    _interrupt_dwell(page, hide=True)
    assert not calls

    page.evaluate("setTestVisibility('visible')")
    _jump(page)
    _pending(page, 12)
    _interrupt_dwell(page, hide=False)
    assert page.evaluate("!document.hasFocus()")
    assert not calls
    page.evaluate("setTestFocus(true)")

    _pending(page, 12)
    page.evaluate("""() => {
        const chat = $('#chat');
        chat.dispatchEvent(new WheelEvent('wheel'));
        chat.scrollTop = chat.scrollHeight - chat.clientHeight - 22;
        chat.dispatchEvent(new Event('scroll'));
    }""")
    page.wait_for_function("!_tgReadPending && _chatAtBottom()")
    page.wait_for_timeout(2050)
    assert not calls
    # Frequent read capture/paint work may run during the dwell.
    with page.expect_response("**/api/sessions/alpha/read-ack", timeout=10000):
        resumed_at = page.evaluate("""() => {
            const resumedAt = performance.now();
            _scrollChatToBottom();
            window.captures = setInterval(_captureChatReadFrontier, 15);
            return resumedAt;
        }""")
    page.evaluate("clearInterval(captures)")
    posted_at = page.wait_for_function("""() => performance.getEntriesByName(
        location.origin + '/api/sessions/alpha/read-ack').at(-1)?.startTime""").json_value()
    assert posted_at - resumed_at >= 2000
    assert calls == [_expected("alpha", ALPHA, 12)]

    hidden_reply = _row("alpha", 14)
    page.evaluate("row => { emitRow(row); $('#chat [data-chat-log-id=\"14\"]').hidden = true; }",
                  hidden_reply)
    page.evaluate("row => emitRow(row)", _row("alpha", 15))
    _jump(page)
    page.wait_for_timeout(2150)
    assert calls == [_expected("alpha", ALPHA, 12)]
    page.evaluate("""() => {
        $('#chat [data-chat-log-id="14"]').hidden = false;
        _scrollChatToBottom();
    }""")
    _pending(page, 15)

    hold.add(BETA)
    _click_scope(page, "beta")
    page.wait_for_timeout(2150)
    assert len(calls) == 1 and pending
    hold.clear()
    route, scope = pending.pop()
    with page.expect_response("**/api/sessions/beta/read-ack", timeout=10000):
        route.fulfill(json=rows[scope])
    assert calls[-1] == _expected("beta", BETA, 20)
    assert len(calls) == 2

    _click_scope(page, "alpha")
    _ready(page, "alpha")
    rows[ALPHA] += [hidden_reply, _row("alpha", 15)]
    page.reload(wait_until="domcontentloaded")
    _ready(page, "alpha")
    with page.expect_response("**/api/sessions/alpha/read-ack", timeout=10000):
        _jump(page)
    assert calls == [_expected("alpha", ALPHA, 12), _expected("beta", BETA, 20), _expected("alpha", ALPHA, 15)]


def test_failed_ack_recovers_on_re_view_once_and_sse_growth_is_monotone(open_reader):
    page, (_, calls, _, _, failures, csrf_calls) = open_reader()
    failures.append(403)
    with page.expect_response("**/api/sessions/alpha/read-ack"):
        _jump(page)
    assert calls == [_expected("alpha", ALPHA, 12)]
    page.wait_for_timeout(2150)
    assert len(calls) == len(csrf_calls) == 1
    page.evaluate("setTestVisibility('hidden')")
    with page.expect_response("**/api/sessions/alpha/read-ack"):
        page.evaluate("setTestVisibility('visible')")
    assert calls == [_expected("alpha", ALPHA, 12)] * 2
    assert len(csrf_calls) == 2

    page.evaluate("row => emitRow(row)", _row("alpha", 14, "turn_end", "Turn complete."))
    page.wait_for_timeout(2150)
    assert len(calls) == 2
    with page.expect_response("**/api/sessions/alpha/read-ack"):
        page.evaluate("row => { emitRow(row); _scrollChatToBottom(); }", _row("alpha", 15))
    assert calls[-1] == _expected("alpha", ALPHA, 15)


def test_absent_flag_leaves_local_read_position_and_skips_network(open_reader):
    page, (_, calls, _, _, _, csrf_calls) = open_reader(enabled=False)
    _jump(page)
    page.wait_for_timeout(2150)
    assert page.evaluate("_chatReadReceipt(_chatPositionKey())") == 13
    assert calls == csrf_calls == []
