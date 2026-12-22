"""Dashboard and Telegram handling of the persisted post-compaction reminder."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import Browser, expect

from app import db, tg_bridge, tg_read_registry as reads
from tests import test_frontend
from tests.test_tg_read_delivery import stream, world  # noqa: F401
from tests.test_tg_read_registry import DEST, ledger, log, safe  # noqa: F401
from tests.test_ui_unread_and_steer_order import (
    _base_logs,
    _base_orchs,
    _base_sessions,
    _open_v1520_harness,
)


WIRE_STATUS = "Post-compact reminder: re-read AGENTS.md and STATE.md"


def test_reminder_renderer_and_stream_in_node():
    node = shutil.which("node")
    assert node, "Node.js is required for the offline reminder regression"
    result = subprocess.run(
        [node, "-e", NODE_CHECK, WIRE_STATUS],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


NODE_CHECK = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// Run the dashboard scripts unchanged with a minimal browser environment.
class Element {
    children = [];
    dataset = {};
    style = {};
    className = '';
    textContent = '';
    classList = new Set();
    constructor() { this.classList.remove = this.classList.delete; }
    get lastElementChild() { return this.children.at(-1) || null; }
    insertBefore(child, anchor) {
        const index = anchor === null ? this.children.length : this.children.indexOf(anchor);
        assert.ok(index >= 0, 'anchor must belong to the chat');
        this.children.splice(index, 0, child);
        return child;
    }
    appendChild(child) { return this.insertBefore(child, null); }
    querySelector(selector) {
        return this.children.find(child => child.className.split(/\s+/).includes(selector.slice(1))) || null;
    }
    addEventListener() {}
    setAttribute() {}
}

function assertQuietMarker(marker, label) {
    assert.equal(marker.textContent, label);
    for (const field of ['chatNavKind', 'chatLogId', 'tgReadLogId']) {
        assert.equal(marker.dataset[field], undefined, `reminder lacks ${field}`);
    }
}

for (const [lang, label] of [
    ['ru', 'Напоминание после сжатия · перечитать AGENTS.md и STATE.md'],
    ['en', 'Post-compact reminder · re-read AGENTS.md and STATE.md'],
]) {
    const chat = Object.assign(new Element(), {scrollHeight: 1000, clientHeight: 400, scrollTop: 0});
    const jump = new Element();
    const elements = {'#chat': chat, '#chat-jump-latest': jump, 'meta[name="tg-read-sync"]': {content: 'enabled'}};
    const select = selector => elements[selector] || null;
    const storage = new Map();
    const context = vm.createContext({
        __ORCH_LANG__: lang, TextEncoder,
        $: select,
        document: {
            body: {dataset: {}}, documentElement: {}, readyState: 'loading', visibilityState: 'visible',
            querySelector: select, createElement: () => new Element(), addEventListener() {},
        },
        localStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value)},
        fetch: async url => { assert.equal(url, '/api/role-icons'); return {json: async () => ({})}; },
        EventSource: class { close() {} },
        LivePacer: class {},
        marked: {parse: text => text}, DOMPurify: {sanitize: text => text},
        clearTimeout() {}, requestAnimationFrame() {},
        console: {warn: (message, error) => { throw error || Error(message); }},
    });
    context.window = context;
    for (const script of ['i18n.js', 'chat.js', 'app.js']) {
        vm.runInContext(fs.readFileSync(`app/static/js/${script}`, 'utf8'), context, {filename: script});
    }
    vm.runInContext(`
        currentScope = '/sample'; selectedAgent = 'sample'; _chatSessionId = 'session';
        chatLogs.sample = {firstId: 1, lastId: 1};
        _chatSnapshotReady = true; scrollAfterLoad = false; _chatFollow = false;
    `, context);

    const reminder = {id: 1, session_id: 'session', type: 'status', content: process.argv[1]};
    const anchor = chat.appendChild(new Element());
    context.addChatEntry(reminder.type, reminder.content, null, anchor, reminder);
    assert.equal(chat.children.length, 2);
    assertQuietMarker(chat.children[0], label);
    assert.equal(chat.children[1], anchor, 'history inserts before the anchor');

    context.connectSSE();
    const stream = vm.runInContext('eventSource', context);
    const emit = row => stream.onmessage({data: JSON.stringify(row)});
    const live = {...reminder, id: 2};
    emit(live);
    emit(live);
    assert.equal(chat.children.length, 3, 'the same live log ID renders once');
    assertQuietMarker(chat.lastElementChild, label);
    assert.equal(vm.runInContext('chatLogs.sample.lastId', context), 2);
    assert.equal(jump.classList.has('has-unread'), false, 'a reminder leaves the scrolled-up chat read');

    const reply = {...reminder, id: 3, type: 'text', content: 'A new reply.'};
    emit(reply);
    assert.equal(chat.lastElementChild.innerHTML, reply.content);
    assert.equal(chat.lastElementChild.dataset.chatNavKind, 'agent');
    assert.equal(chat.lastElementChild.dataset.tgReadLogId, '3');
    assert.equal(jump.classList.has('has-unread'), true, 'a real reply still highlights the jump button');
    emit({...live, id: 4});
    assertQuietMarker(chat.lastElementChild, label);
    assert.equal(jump.classList.has('has-unread'), true, 'a reminder preserves earlier unread activity');
}
"""


@pytest.fixture
def dashboard_browser(tmp_path_factory, browser: Browser):
    # Close sync Playwright's loop before the async Telegram fixture runs.
    yield from test_frontend.dashboard_browser.__wrapped__(tmp_path_factory, browser)


@pytest.mark.parametrize("lang,label", [
    ("ru", "Напоминание после сжатия · перечитать AGENTS.md и STATE.md"),
    ("en", "Post-compact reminder · re-read AGENTS.md and STATE.md"),
])
def test_reminder_is_a_quiet_marker_in_history_and_live_chat(
    dashboard_browser: Browser, lang: str, label: str,
):
    orchestrators = _base_orchs()
    alpha = orchestrators[0]
    logs = _base_logs()
    rows = logs[(alpha["scope"], alpha["name"])]
    rows[0]["content"] += "\n\nEarlier chat content." * 60
    historical = {
        "id": 105,
        "type": "status",
        "status_hidden": False,
        "session_id": alpha["id"],
        "ts": "2026-12-14T09:59:50Z",
        "content": WIRE_STATUS,
    }
    rows[-1]["id"] = 106
    rows.insert(-1, historical)
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser, orchestrators=orchestrators, sessions_by_scope=_base_sessions(),
        logs_by_key=logs, lang=lang,
    )
    try:
        chat = page.locator("#chat")
        marker = chat.locator(":scope > .chat-post-compact-reminder")
        expect(marker).to_have_text([label])
        expect(marker.first).to_be_visible()
        expect(chat.locator(".t3-activity-group[data-expanded='0']")).to_have_count(1)
        assert marker.first.evaluate("node => node.previousElementSibling.matches('.t3-activity-group')")
        page.wait_for_function("""() => _chatSnapshotReady && !scrollAfterLoad
            && window.__sseSources.some(source => !source._closed && source.onmessage)""")
        timeline = page.locator("#chat-timeline-track .chat-timeline-marker")
        timeline_labels = timeline.evaluate_all("nodes => nodes.map(node => node.title)")
        assert timeline_labels

        chat.hover()
        page.mouse.wheel(0, -4000)
        page.wait_for_function("() => !_chatFollow && !_chatAtBottom()")
        jump = page.locator("#chat-jump-latest")
        expect(jump).not_to_have_class(re.compile(r"\bhas-unread\b"))

        live = {**historical, "id": 109, "ts": "2026-12-14T10:01:00Z"}
        page.evaluate("row => { window.__emitSse(row); window.__emitSse(row); }", live)
        expect(marker).to_have_text([label, label])
        expect(marker.last).to_be_visible()
        expect(chat.locator(".chat-post-compact-reminder[data-chat-nav-kind], "
                            ".chat-post-compact-reminder[data-chat-log-id], "
                            ".chat-post-compact-reminder[data-tg-read-log-id]")).to_have_count(0)
        assert timeline.evaluate_all("nodes => nodes.map(node => node.title)") == timeline_labels
        expect(jump).to_have_attribute("data-unread-count", "0")
        expect(jump).not_to_have_class(re.compile(r"\bhas-unread\b"))

        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        expect(chat).to_contain_text("Beta ready.")
        rows.append(live)
        state["orchestrators"] = [{**alpha, "last_log_id": live["id"]}, *orchestrators[1:]]
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")
        alpha_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')
        expect(alpha_tab).to_have_attribute("data-unread", "0")
        expect(alpha_tab).not_to_have_class(re.compile(r"\bis-unread\b"))
        expect(alpha_tab).not_to_have_css("color", "rgb(255, 255, 255)")
        alpha_tab.click()
        expect(marker).to_have_text([label, label])
        page.wait_for_function("""() => _chatSnapshotReady && !scrollAfterLoad
            && window.__sseSources.some(source => !source._closed && source.onmessage)""")
        chat.hover()
        page.mouse.wheel(0, -4000)
        page.wait_for_function("() => !_chatFollow && !_chatAtBottom()")
        reply = {**live, "id": 110, "type": "text", "content": "A genuinely new reply."}
        page.evaluate("row => window.__emitSse(row)", reply)
        expect(jump).to_have_class(re.compile(r"\bhas-unread\b"))
        expect(jump).to_have_attribute("data-unread-count", "1")
        page.evaluate("row => window.__emitSse(row)", {**live, "id": 111})
        expect(marker).to_have_text([label, label, label])
        expect(jump).to_have_class(re.compile(r"\bhas-unread\b"))
        expect(jump).to_have_attribute("data-unread-count", "1")
        assert not console_errors
        assert not page_errors
    finally:
        state["context"].close()


@pytest.mark.asyncio
async def test_reminder_is_skipped_by_telegram_stream_and_read_ledger(world, monkeypatch):
    mirror = (-88, 10)
    tg_bridge.config["mirrors"] = {"agent": dict(chat_id=mirror[0], topic_id=mirror[1])}
    reply_id = log("text", "Visible reply")
    reminder_id = log("status", WIRE_STATUS)

    await stream(monkeypatch)

    assert [(chat, topic) for chat, topic, _ in world.bot.sent] == [DEST[1:], mirror]
    assert all("Visible reply" in body and WIRE_STATUS not in body for _, _, body in world.bot.sent)
    with db._conn() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT log_id, ack_id FROM tg_read_deliveries"
        )] == [(reply_id, reply_id)]
        assert conn.execute("SELECT through_id FROM tg_read_streams").fetchone()[0] == reminder_id
    assert safe(reply_id) == safe(reminder_id) == 501
    assert reads.read_state(*DEST[1:]) == (0, 0.0)
