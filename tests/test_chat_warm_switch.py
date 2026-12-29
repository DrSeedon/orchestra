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
