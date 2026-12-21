"""Offline Chromium tests for speculative history on dashboard tab switches."""

import hashlib
import json
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect

APP = Path(__file__).resolve().parents[1] / "app"
ORIGIN = "https://switch.invalid"
HISTORY = "**/api/sessions/a/logs?*"


def _row(session, log_id, text):
    return dict(id=log_id, session_id=session, type="text", content=text, ts="2026-12-10T12:00:00Z")


class History(NamedTuple):
    name: str
    query: dict
    prefetch: str | None
    conditional: str | None
    tag: str
    status: int


class Dashboard:
    """Serve the real dashboard, hold individual history responses across clicks."""

    def __init__(self, page):
        self.page = page
        self.agents = {}
        self.rows = {}
        self.logs = []
        self.acks = []
        self.hold = False
        self.pending = []
        self.status = 200
        for index, name in enumerate("abc", 1):
            head = 100 * index
            self.agents[name] = dict(
                name=name, id="s-" + name, scope="/demo/" + name, status="idle",
                is_orchestrator=True, role="orchestrator", model="synthetic",
                last_log_id=head, last_assistant_log_id=head,
            )
            self.rows[name] = [_row("s-" + name, head, "Initial " + name)]
        template = Environment(loader=FileSystemLoader(APP / "templates")).get_template("dashboard.html")
        self.html = template.render(is_owner_mode=True, tg_read_sync_enabled=True)
        page.context.route("**/*", self.route)
        page.expose_function("historyHeld", lambda: bool(self.pending))
        page.add_init_script("""
            window.__ORCH_LANG__ = 'en';
            window.sources = [];
            window.EventSource = class {
                constructor(url) {
                    this.url = url;
                    this.readyState = 1;
                    sources.push(this);
                    setTimeout(() => { if (this.readyState === 1) this.onopen?.({}); }, 0);
                }
                close() { this.readyState = 2; }
            };
            window.live = () => sources.filter(s => s.readyState === 1);
            window.offlineFrames = 0;
            function watch() {
                if (document.querySelector('#chat-offline-banner')?.getClientRects().length) offlineFrames++;
                requestAnimationFrame(watch);
            }
            requestAnimationFrame(watch);
        """)
        page.goto(ORIGIN)
        self.ready("a")

    def route(self, route):
        url = urlsplit(route.request.url)
        path = url.path
        query = dict(parse_qsl(url.query))
        if url.netloc != "switch.invalid":
            return route.abort()
        if path == "/":
            return route.fulfill(body=self.html, content_type="text/html")
        if path.startswith("/static/"):
            asset = (APP / path[1:]).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
            return route.abort()
        if path == "/api/orchestrators":
            return route.fulfill(json=list(self.agents.values()))
        if path == "/api/sessions":
            return route.fulfill(json=[a for a in self.agents.values() if a["scope"] == query["scope"]])
        if path.endswith("/logs"):
            name = path.split("/")[3]
            assert query["scope"] == self.agents[name]["scope"]
            limit = int(query.get("limit", 5000))
            before, after = int(query.get("before_id", 0)), int(query.get("after_id", 0))
            rows = self.rows[name]
            data = ([r for r in rows if r["id"] < before][-limit:] if before
                    else [r for r in rows if r["id"] > after][:limit])
            body = json.dumps(data, separators=(",", ":")).encode()
            tag = f'W/"{hashlib.md5(body).hexdigest()}"'
            headers = route.request.headers
            conditional = headers.get("if-none-match")
            prefetch = headers.get("x-orchestra-chat-prefetch")
            status = self.status if name == "a" else 200
            if status == 200 and conditional == tag:
                status = 304
            self.logs.append(History(name, query, prefetch, conditional, tag, status))
            response = dict(status=status, headers={"ETag": tag, "Cache-Control": "no-store"},
                            body=body if status == 200 else b"", content_type="application/json")
            if self.hold and name == "a":
                self.pending.append((route, response))
                return
            return route.fulfill(**response)
        if path.endswith("/read-ack"):
            self.acks.append((path, route.request.post_data_json))
        if path == "/api/native-requests/csrf":
            return route.fulfill(json={"token": "test"})
        if path == "/api/models":
            return route.fulfill(json={"models": [], "scope_policies": {}})
        if path.startswith(("/api/tasks", "/api/jobs", "/api/owner-activity")):
            return route.fulfill(json=[])
        return route.fulfill(json={}) if path.startswith("/api/") else route.abort()

    def tab(self, name):
        return self.page.locator(f'#orch-tabs .orch-tab[data-orch-name="{name}"]')

    def ready(self, name):
        self.page.wait_for_function(
            "n => typeof selectedAgent !== 'undefined' && selectedAgent === n && _chatSnapshotReady",
            arg=name,
        )
        self.page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

    def leave(self):
        self.tab("b").click()
        self.ready("b")
        self.logs.clear()

    def advance(self):
        self.rows["a"].append(_row("s-a", 305, "New reply"))
        self.agents["a"].update(last_log_id=305, last_assistant_log_id=305)

    def release(self):
        self.page.wait_for_function("() => historyHeld()")
        self.hold = False
        # A long stall can span multiple attempts of the same GET.
        for route, response in self.pending:
            route.fulfill(**response)
        self.pending.clear()


@pytest.fixture
def dashboard(browser):
    context = browser.new_context(viewport={"width": 1360, "height": 860}, service_workers="block")
    page = context.new_page()
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        yield Dashboard(page)
    finally:
        context.close()
    assert not errors


@pytest.mark.parametrize("running", [False, True])
def test_adjacent_head_advances_once_without_reading_then_reconciles(dashboard, running):
    d = dashboard
    p = d.page
    d.leave()
    if running:
        # A is still in memory but B now occupies the one parked DOM slot.
        d.tab("c").click()
        d.ready("c")
        d.logs.clear()
    receipt = """() => [_chatReadReceipt(_chatPositionKey('/demo/a', 'a')),
        _loadSeenActivity()['/demo/a'], ChatOfflineSnapshot.load('/demo/a', 'a')]"""
    before = p.evaluate(receipt)
    databases = p.evaluate("indexedDB.databases()")
    d.advance()
    if running:
        d.agents["a"]["status"] = "running"
    with p.expect_response(HISTORY):
        if running:
            p.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force:true}); }")
        else:
            p.evaluate("() => loadOrchestrators()")
    for _ in range(2):
        p.evaluate("() => loadOrchestrators()")
    # Cross both the read-ack dwell and a second background scheduling slot.
    p.wait_for_timeout(2200)
    assert len(d.logs) == 1
    log = d.logs[0]
    assert log.name == "a" and log.prefetch == "1"
    assert log.query["after_id"] == "99" and 1 < int(log.query["limit"]) <= 100
    assert p.evaluate(receipt) == before
    assert p.evaluate("!JSON.stringify(localStorage).includes('New reply')")
    assert p.evaluate("indexedDB.databases()") == databases
    active = "c" if running else "b"
    assert p.evaluate("n => live().length === 1 && live()[0].url.includes('/'+n+'/stream?')", active)
    assert p.evaluate("_TG_READ_ACK_ENABLED")
    assert not any("/a/" in path or data["scope"] == "/demo/a" for path, data in d.acks)
    if not running:
        expect(d.tab("a")).to_have_attribute("data-unread", "1")

    # An even newer row arrives after the prefetch. Keep validation in flight.
    d.rows["a"].append(_row("s-a", 309, "From validation"))
    d.hold = True
    with p.expect_request(HISTORY):
        d.tab("a").click()
    expect(p.locator("#chat")).to_contain_text("New reply")
    expect(p.locator('#chat [data-chat-log-id="305"]')).to_be_in_viewport()
    expect(p.locator("#chat")).not_to_contain_text("From validation")
    assert p.evaluate("$('#chat').inert && !_chatSnapshotReady && !live().length")
    assert p.evaluate(receipt) == before
    d.release()
    d.ready("a")
    assert d.logs[-1].prefetch is None
    expect(p.locator("#chat")).to_contain_text("From validation")
    assert p.evaluate("live().length === 1 && live()[0].url.endsWith('after_id=309')")
    p.evaluate("row => live()[0].onmessage({data:JSON.stringify(row)})", _row("s-a", 312, "From stream"))
    expect(p.locator("#chat")).to_contain_text("From stream")
    expect(p.locator('#chat [data-chat-log-id="305"]')).to_have_count(1)
    assert p.evaluate("offlineFrames") == 0


@pytest.mark.parametrize("intent", ["hover", "focus"])
def test_cold_intent_warms_bounded_tail_and_validates_etag(dashboard, intent):
    d = dashboard
    p = d.page
    with p.expect_response("**/api/sessions/b/logs?*"):
        getattr(d.tab("b"), intent)()
    p.wait_for_function("() => _lookupChatSnapshot('/demo/b', 'b')?.rows.at(-1)?.id === 200")
    log = d.logs[-1]
    assert log.name == "b" and log.prefetch == "1" and int(log.query["before_id"]) > 200
    assert 0 < int(log.query["limit"]) <= 100 and 0 < int(log.query["cap"]) <= 16384
    assert p.evaluate("selectedAgent === 'a' && !ChatOfflineSnapshot.load('/demo/b','b')")
    d.tab("b").click()
    d.ready("b")
    validation = d.logs[-1]
    assert validation.prefetch is None and validation.conditional == log.tag and validation.status == 304
    expect(p.locator("#chat")).to_contain_text("Initial b")
    assert p.evaluate("offlineFrames") == 0


def test_hover_can_discover_new_reply_before_list_refresh(dashboard):
    d = dashboard
    d.leave()
    d.rows["a"].append(_row("s-a", 305, "Ahead of list"))
    with d.page.expect_response(HISTORY):
        d.tab("a").hover()
    assert d.logs[-1].query["after_id"] == "99"
    d.page.wait_for_function("() => _lookupChatSnapshot('/demo/a','a')?.rows.at(-1)?.id === 305")
    d.hold = True
    d.tab("a").click()
    expect(d.page.locator("#chat")).to_contain_text("Ahead of list")
    assert d.page.evaluate("$('#chat').inert && !_chatSnapshotReady")
    d.release()
    d.ready("a")
    expect(d.page.locator('#chat [data-chat-log-id="305"]')).to_have_count(1)


@pytest.mark.parametrize("fault", ["session", "gap", 403, 204])
def test_untrusted_background_history_is_not_previewed(dashboard, fault):
    d = dashboard
    p = d.page
    d.leave()
    d.advance()
    if fault == "session":
        d.rows["a"][-1]["session_id"] = "wrong"
    elif fault == "gap":
        d.rows["a"].pop(0)  # Server no longer has the anchor, e.g. after trimming.
    else:
        d.status = fault
    with p.expect_response(HISTORY):
        p.evaluate("() => loadOrchestrators()")
    p.wait_for_function("() => !_chatPrefetchFlight")
    if fault == 403:
        assert p.evaluate("!_lookupChatSnapshot('/demo/a','a') && !ChatOfflineSnapshot.load('/demo/a','a')")
    if fault == 204:
        assert p.evaluate("live().length === 1 && !offlineFrames && _chatSnapshotReady")
        d.status = 200
    d.rows["a"] = [_row("replacement", 401, "Correct history")]
    d.hold = True
    with p.expect_request(HISTORY):
        d.tab("a").click()
    expect(p.locator("#chat")).not_to_contain_text("New reply")
    d.release()
    if fault == 403:
        expect(p.locator("#chat .chat-load-state")).to_be_visible()
        assert p.evaluate("!live().length && !ChatOfflineSnapshot.load('/demo/a','a')")
    else:
        d.ready("a")
        expect(p.locator("#chat")).to_contain_text("Correct history")
        expect(p.locator("#chat")).not_to_contain_text("Initial a")


@pytest.mark.parametrize("action", ["open", "logout"])
def test_late_prefetch_cannot_overwrite_foreground_or_restore_logged_out_history(dashboard, action):
    d = dashboard
    p = d.page
    d.leave()
    d.advance()
    d.hold = True
    p.evaluate("() => loadOrchestrators()")
    p.wait_for_function("() => historyHeld()")
    d.hold = False
    if action == "open":
        d.rows["a"][-1]["content"] = "Corrected by server"
        d.tab("a").click()
        d.ready("a")
    else:
        p.evaluate("() => _resetChatAuth()")
    d.release()
    p.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    expect(p.locator("#chat")).not_to_contain_text("New reply")
    if action == "open":
        expect(p.locator("#chat")).to_contain_text("Corrected by server")
        assert p.evaluate("_lookupChatSnapshot('/demo/a', 'a').rows.at(-1).content") == "Corrected by server"
    else:
        assert p.evaluate("""!_chatHistorySnapshots.size && !live().length
            && !Object.keys(ChatOfflineSnapshot.readStore()).length""")


@pytest.mark.parametrize("fault", ["offline", "failure", "stall"])
def test_cold_fallback_and_recovery(dashboard, fault):
    d = dashboard
    p = d.page
    d.leave()
    d.tab("c").click()
    d.ready("c")
    # Keep only the existing offline snapshot, as on a fresh page.
    p.reload()
    d.ready("c")
    d.rows["a"].append(_row("s-a", 405, "Recovered"))
    if fault == "offline":
        p.context.set_offline(True)
    d.hold = fault != "failure"
    d.status = 500 if fault == "failure" else 200
    with p.expect_request(HISTORY):
        d.tab("a").click()
    banner = p.locator("#chat-offline-banner")
    if fault == "stall":
        p.wait_for_timeout(750)
        assert p.evaluate("offlineFrames") == 0
    expect(banner).to_be_visible(timeout=11000 if fault == "stall" else 2500)
    expect(p.locator("#chat")).to_contain_text("Initial a")
    assert p.evaluate("!_chatSnapshotReady && !live().length && $('#chat').dataset.offlineSnapshot === '1'")
    if d.hold:
        if fault == "offline":
            p.context.set_offline(False)
        d.release()
    else:
        d.status = 200
        p.evaluate("() => window.dispatchEvent(new Event('online'))")
    d.ready("a")
    expect(banner).to_be_hidden()
    expect(p.locator("#chat")).to_contain_text("Recovered")
