"""Offline dashboard regression tests using Chromium's native EventSource."""

import json
import re
from contextlib import contextmanager
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_frontend import _load_i18n, _set_harness_document


APP = Path(__file__).resolve().parents[1] / "app"
SESSION = dict(id="original", scope="/example", name="worker", status="running",
               model="antigravity/demo", backend_type="antigravity", context_pct=46, context_known=True)
HIGH = dict(percentage=46, total_tokens=460000, max_tokens=1000000)
LOW = dict(percentage=9, total_tokens=91000, max_tokens=1000000, cache_hit=81)
pytestmark = pytest.mark.browser


@pytest.fixture
def inspector(browser):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.text.startswith("SSE parse:") else None)
    page.route("**/*", lambda route: route.abort())
    html = (APP / "templates/dashboard.html").read_text()
    _set_harness_document(page, re.sub(r"<script\b[^>]*>.*?</script>|<link\b[^>]*>", "", html, flags=re.S))
    _load_i18n(page)
    for script in ("theme", "utils", "live-activity", "connection", "chat", "app"):
        page.add_script_tag(path=APP / f"static/js/{script}.js")
    page.route("**/context?*", lambda route: route.fulfill(json=HIGH))
    page.evaluate("""session => {
        currentScope = session.scope;
        selectedAgent = session.name;
        renderAgentList([session]);
        _chatSnapshotReady = true;
        _chatSessionId = session.id;
    }""", SESSION)
    expect(page.locator("#ai-context")).to_have_text("46% (460k/1000k)")
    expect(page.locator("#ai-context-hint")).to_have_count(1)
    try:
        yield page
        assert not errors
    finally:
        page.close()


@contextmanager
def _hold_old_read(page):
    pending = []
    page.route("**/worker/context?*", lambda route: pending.append(route), times=1)
    with page.expect_request("**/worker/context?*"):
        page.evaluate("() => { window.oldRequest = fetchAgentContext(selectedAgent); }")
    try:
        yield
    finally:
        pending[0].fulfill(json=HIGH)
        page.evaluate("window.oldRequest")


def test_hidden_compaction_supersedes_inflight_context_while_running(inspector):
    page = inspector
    reset = dict(kind="hidden_autocompact", detected=True, prev_pct=46, new_pct=8)
    status = dict(id=11, session_id=SESSION["id"], type="status", agent_status="running",
                  ts="2026-01-01T10:00:00Z", content="🗜 Antigravity compacted context: 46% → 8%",
                  origin="platform", origin_detail=dict(subtype=reset["kind"], senders=["Antigravity"],
                                                       ref=json.dumps(reset)))
    handshake = dict(type="__session", session_id=SESSION["id"], agent_status="running")
    stream = "".join(f"data: {json.dumps(row)}\n\n" for row in (handshake, status))
    page.route("**/stream?*", lambda route: route.fulfill(content_type="text/event-stream", body=stream))
    page.route("**/context?*", lambda route: route.fulfill(json=LOW))
    with _hold_old_read(page):
        page.evaluate("connectSSE()")
        expect(page.locator(".chat-hidden-compact-banner")).to_have_count(1)
        page.evaluate("_closeEventSource()")
        expect(page.locator("#ai-context")).to_have_text("9% (91k/1000k) · cache 81.00%")
        expect(page.locator("#ai-context-hint")).to_have_count(0)
    page.evaluate("renderAgentList(currentSessions)")
    expect(page.locator("#ai-context")).to_have_text("9% (91k/1000k) · cache 81.00%")
    expect(page.locator("#ai-context-hint")).to_have_count(0)


def test_session_poll_recovers_missed_compaction_and_reused_name(inspector):
    page = inspector
    page.route("**/context?*", lambda route: route.fulfill(json=LOW))
    page.evaluate("session => renderAgentList([session])", {**SESSION, "context_pct": 9})
    expect(page.locator("#ai-context")).to_contain_text("9% (91k/1000k)")
    expect(page.locator("#ai-context-hint")).to_have_count(0)
    page.route("**/context?*", lambda route: route.fulfill(json={"known": False}))
    page.evaluate("session => renderAgentList([session])", {**SESSION, "id": "second", "context_pct": 9})
    expect(page.locator("#ai-context")).to_have_text("Context usage unknown")


def test_switch_away_and_back_does_not_reuse_pending_context(inspector):
    page = inspector
    page.route("**/logs?*", lambda route: route.fulfill(json=[]))
    page.route("**/stream?*", lambda route: route.fulfill(status=204))
    page.evaluate("other => renderAgentList([...currentSessions, other])",
                  {**SESSION, "id": "other", "name": "other", "model": "demo", "backend_type": "codex"})
    page.route("**/worker/context?*", lambda route: route.fulfill(json=LOW))
    with _hold_old_read(page):
        page.evaluate("selectAgent('other')")
        expect(page.locator("#ai-context")).to_have_text("46% (460k/1000k)")
        expect(page.locator("#ai-context-hint")).to_have_count(0)
        page.evaluate("selectAgent('worker')")
        expect(page.locator("#ai-context")).to_contain_text("9% (91k/1000k)")
    page.evaluate("renderAgentList(currentSessions)")
    expect(page.locator("#ai-context")).to_contain_text("9% (91k/1000k)")
    expect(page.locator("#ai-context-hint")).to_have_count(0)
