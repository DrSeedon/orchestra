"""Real Chromium coverage: a viewed chat stays read, a new visible reply marks its tab."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401

pytestmark = pytest.mark.browser
TS = "2026-01-01T12:00:00Z"
REFRESH = "async () => { _orchFreshAt = 0; await refreshSessions({force: true}); }"


def _row(agent, log_id, kind="text", content=None):
    return {"id": log_id, "session_id": agent, "type": kind, "ts": TS,
            "content": f"Reply {log_id}" if content is None else content}


class Dashboard:
    """One browser profile. Every window shares its storage and the synthetic server state."""

    def __init__(self, browser):
        self.context = browser.new_context(viewport={"width": 1280, "height": 760})
        self.errors = []
        self.older_status = 200
        self.agents = {
            name: {"id": name, "name": name, "scope": f"/example/{name}", "status": "idle", "role": "orchestrator",
                   "is_orchestrator": True, "model": "sample", "last_assistant_log_id": 10, "tg_read_log_id": 0}
            for name in ("alpha", "beta")
        }
        self.rows = {name: [_row(name, 10)] for name in self.agents}
        self.context.add_init_script("""
            window.__ORCH_LANG__ = 'en';
            window.sources = [];
            window.EventSource = class {
                constructor(url) { this.url = url; this.readyState = 1; sources.push(this);
                    setTimeout(() => this.onopen?.({}), 0); }
                close() { this.readyState = 2; }
            };
            window.emitRow = row => sources.filter(s => s.readyState === 1)
                .forEach(s => s.onmessage?.({data: JSON.stringify(row)}));
        """)
        self.context.route("**/api/**", self._api)

    def _api(self, route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        if url.path == "/api/orchestrators":
            route.fulfill(json=list(self.agents.values()))
        elif url.path == "/api/sessions":
            route.fulfill(json=[a for a in self.agents.values() if a["scope"] == query["scope"][0]])
        elif url.path.endswith("/logs"):
            rows, limit = self.rows[url.path.split("/")[3]], int(query["limit"][0])
            before = int(query.get("before_id", ["0"])[0])
            if "after_id" in query:  # A slow click also triggers the hover prefetch.
                route.fulfill(json=[r for r in rows if r["id"] > int(query["after_id"][0])][:limit])
            elif before != 2**31 - 1 and self.older_status != 200:
                route.fulfill(status=self.older_status, json={"error": "temporarily unavailable"})
            else:
                route.fulfill(json=[r for r in rows if r["id"] < before][-limit:])
        elif url.path == "/api/models":
            route.fulfill(json={"models": [], "scope_policies": {}})
        elif url.path.startswith(("/api/tasks", "/api/jobs", "/api/owner-activity")):
            route.fulfill(json=[])
        else:
            route.fulfill(json={})

    def open(self):
        page = self.context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(tf._DASHBOARD_ORIGIN + "/", wait_until="domcontentloaded")
        self.ready(page)
        return page

    def post(self, name, *rows, latest=None):
        """Append rows. `latest` is the reply watermark that the server reports for them."""
        self.rows[name] += rows
        self.agents[name]["last_assistant_log_id"] = latest or max(r["id"] for r in self.rows[name] if r["type"] == "text")

    @staticmethod
    def ready(page, name=None):
        page.wait_for_function(
            """name => _chatSnapshotReady && !scrollAfterLoad && !_pendingChatRestore
                && !$('#chat').inert && (!name || selectedAgent === name)""", arg=name)
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")

    def select(self, page, name):
        _tab(page, name).click()
        self.ready(page, name)


def _tab(page, name):
    return page.locator(f'#orch-tabs .orch-tab[data-orch-name="{name}"]')


def _expect_unread(page, name, unread):
    expect(_tab(page, name)).to_have_attribute("data-unread", "1" if unread else "0")


@pytest.fixture
def dashboard(dashboard_browser):  # noqa: F811
    profile = Dashboard(dashboard_browser)
    yield profile
    profile.context.close()
    assert not profile.errors


@pytest.fixture
def beta_page(dashboard):
    """Alpha was read up to its first reply. Beta is open now."""
    page = dashboard.open()
    dashboard.select(page, "alpha")
    dashboard.select(page, "beta")
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", False)
    return page


def _assert_stays_read(dashboard, page):
    """Alpha was just viewed: leave it, then poll, stream, lag Telegram and reload."""
    dashboard.select(page, "beta")
    _expect_unread(page, "alpha", False)
    latest = dashboard.agents["alpha"]["last_assistant_log_id"]
    for receipt in (0, 10, latest - 1):
        dashboard.agents["alpha"].update(tg_read_log_id=receipt, total_turns=receipt)
        page.evaluate(REFRESH)
        _expect_unread(page, "alpha", False)
    # Service rows arrive in the background, then live after reopening.
    last = dashboard.rows["alpha"][-1]["id"]
    dashboard.post("alpha", _row("alpha", last + 1, "status", "waiting for background jobs"), latest=latest)
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", False)
    dashboard.select(page, "alpha")
    live = _row("alpha", last + 2, "status", "turn ended (end_turn)")
    dashboard.post("alpha", live, latest=latest)
    page.evaluate("row => emitRow(row)", live)
    dashboard.select(page, "beta")
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", False)
    page.reload(wait_until="domcontentloaded")
    dashboard.ready(page, "beta")
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", False)

    dashboard.post("alpha", _row("alpha", last + 50))
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", True)
    page.reload(wait_until="domcontentloaded")
    dashboard.ready(page, "beta")
    _expect_unread(page, "alpha", True)


def _arrive(dashboard, page, *rows, latest=None):
    dashboard.post("alpha", *rows, latest=latest)
    page.evaluate(REFRESH)
    _expect_unread(page, "alpha", True)


def test_ordinary_reply_and_live_stream_stay_read(dashboard, beta_page):
    _arrive(dashboard, beta_page, _row("alpha", 20), _row("alpha", 21, "status", "turn ended (end_turn)"))
    dashboard.select(beta_page, "alpha")
    live = _row("alpha", 30)
    dashboard.post("alpha", live)
    beta_page.evaluate("row => emitRow(row)", live)
    expect(beta_page.locator('#chat [data-chat-log-id="30"]')).to_be_in_viewport()
    _assert_stays_read(dashboard, beta_page)


def test_reported_reply_without_a_bubble_stays_read(dashboard, beta_page):
    _arrive(dashboard, beta_page, _row("alpha", 20),
            _row("alpha", 21, content=json.dumps({"message": "Wrap up", "tools": 40})),
            _row("alpha", 22, "status", "turn ended (end_turn)"))
    dashboard.select(beta_page, "alpha")
    _assert_stays_read(dashboard, beta_page)


def _scroll_reply_end(page, log_id, offset):
    """Put the end of a reply `offset` pixels above the bottom edge of the chat."""
    page.evaluate("""([id, offset]) => {
        const chat = $('#chat');
        const reply = chat.querySelector(`:scope > [data-chat-log-id="${id}"]`);
        chat.dispatchEvent(new WheelEvent('wheel'));
        chat.scrollTop += reply.getBoundingClientRect().bottom - chat.getBoundingClientRect().bottom + offset;
    }""", [log_id, offset])
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def test_reply_read_to_its_end_above_service_rows_stays_read(dashboard, beta_page):
    prose = "\n\n".join(["Extended sample paragraph."] * 60)
    _arrive(dashboard, beta_page, _row("alpha", 20, content=prose),
            *(_row("alpha", 21 + i, "status", f"Service notice {i}") for i in range(30)))
    dashboard.select(beta_page, "alpha")
    _scroll_reply_end(beta_page, 20, -200)
    dashboard.select(beta_page, "beta")
    _expect_unread(beta_page, "alpha", True)
    dashboard.select(beta_page, "alpha")
    _scroll_reply_end(beta_page, 20, 10)
    assert beta_page.evaluate("() => { const c = $('#chat'); return c.scrollHeight - c.scrollTop - c.clientHeight; }") > 80
    _assert_stays_read(dashboard, beta_page)


def test_newest_reply_after_unloaded_gap_stays_read_but_keeps_position(dashboard, beta_page):
    dashboard.older_status = 503
    _arrive(dashboard, beta_page, *(_row("alpha", 20 + i) for i in range(200)))
    dashboard.select(beta_page, "alpha")
    expect(beta_page.locator("#chat > .chat-unread-divider")).to_have_attribute("data-older-than-window", "1")
    dashboard.select(beta_page, "beta")
    _expect_unread(beta_page, "alpha", True)
    dashboard.select(beta_page, "alpha")
    beta_page.locator("#chat-jump-latest").click()
    beta_page.wait_for_function("() => { const c = $('#chat'); return c.scrollHeight - c.scrollTop - c.clientHeight <= 2; }")
    beta_page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    assert beta_page.evaluate("_chatReadReceipt(_chatPositionKey())") == 10
    _assert_stays_read(dashboard, beta_page)


def test_other_window_adopts_read_state_and_does_not_restore_it(dashboard, beta_page):
    other = dashboard.open()
    dashboard.select(other, "beta")
    dashboard.post("alpha", _row("alpha", 20))
    for page in (beta_page, other):
        page.evaluate(REFRESH)
        _expect_unread(page, "alpha", True)
    beta_page.bring_to_front()
    dashboard.select(beta_page, "alpha")
    _expect_unread(other, "alpha", False)
    # Another badge saved by the second window must not bring this one back.
    other.evaluate("() => { _unreadTabs.add('/example/other'); _saveUnreadScopes(); }")
    assert json.loads(other.evaluate("localStorage.getItem('orchestra_unread_scopes_v1')")) == ["/example/other"]
    _assert_stays_read(dashboard, beta_page)
