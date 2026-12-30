"""A viewed chat stays read. Runs the dashboard's unread code in Node and the reply watermark on SQLite."""

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import db

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("scenario", [
    "reply_without_bubble",
    "reply_above_trailing_service_rows",
    "unloaded_gap_is_read_at_the_end",
    "list_overtakes_open_chat",
    "second_window_does_not_restore_badge",
    "saved_badge_for_read_reply_clears_on_reload",
    "unseen_reply_stays_unread",
])
def test_unread_state_in_node(scenario):
    node = shutil.which("node")
    assert node, "Node is required for the unread state contract"
    result = subprocess.run(
        [node, "-", scenario], input=NODE_CHECK, cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_reply_watermark_skips_blank_text(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "orchestra.db")
    db.init_db()
    now = datetime.now(timezone.utc)
    for name in ("reader", "silent"):
        db.save_session({
            "id": name, "name": name, "scope": str(tmp_path / name), "cwd": str(tmp_path), "model": "sample",
            "system_prompt": "", "status": "idle", "session_id": None, "cost_usd": 0.0,
            "role": "orchestrator", "is_orchestrator": True, "created_at": now.isoformat(), "finished_at": None,
            "backend_type": "antigravity", "parent_id": None, "parent_name": None,
            "worktree_path": "", "branch": "", "color": "",
        })
    db.add_log("reader", now, "text", "Visible reply")
    reply = db.get_last_log_id("reader")
    for blank in ("", " \n", "\t\r\n", "\u00a0"):
        db.add_log("reader", now, "text", blank)
        db.add_log("silent", now, "text", blank)
    db.add_log("reader", now, "status", "turn ended (end_turn)")
    assert db.get_last_assistant_log_map(["reader", "silent"]) == {"reader": reply}
    db.add_log("reader", now, "text", "\n Next reply")
    assert db.get_last_assistant_log_map(["reader"])["reader"] == db.get_last_log_id("reader")


NODE_CHECK = r"""
// Runs the unmodified unread-state code from app.js in one or more fake browser windows.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('app/static/js/app.js', 'utf8');
function slice(start, end) {
    const from = source.indexOf(start);
    const to = source.indexOf(end, from);
    assert.ok(from >= 0 && to > from, `missing source section: ${start}`);
    return source.slice(from, to);
}
const code = [
    slice('const _CHAT_BOTTOM_GAP', 'function _stampChatLogNode'),
    slice('function _chatIsStampedMessage', 'const _TG_READ_POLL_ENABLED'),
    slice('function _scheduleChatReadCapture', 'function _syncChatJumpButton'),
    slice('function _chatLogView', 'function _createUnreadDivider'),
    slice('const _SEEN_ACTIVITY_KEY', 'function _renderOrchestrators'),
].join('\n');

const X = '/example/x';
const Y = '/example/y';
const UNREAD = 'orchestra_unread_scopes_v1';
const SEEN = 'orchestra_seen_activity_v1';
const RECEIPTS = 'orchestraChatReadReceipts';
const row = (scope, latest, extra = {}) => ({id: `id-${scope}`, name: scope, scope, status: 'idle',
    last_assistant_log_id: latest, ...extra});

function profile() {
    const data = new Map();
    const windows = [];
    return {
        data,
        open() {
            const listeners = [];
            const frames = [];
            const chat = {children: [], dataset: {}, clientHeight: 400, clientWidth: 600, scrollHeight: 400, scrollTop: 0,
                getBoundingClientRect: () => ({top: 0, bottom: 400, width: 600, height: 400})};
            const write = (key, value) => {
                if (data.get(key) === value) return;
                data.set(key, value);
                for (const other of windows) if (other !== listeners) for (const fn of other) fn({key});
            };
            const context = vm.createContext({
                console, Node: {ELEMENT_NODE: 1}, document: {visibilityState: 'visible'},
                localStorage: {getItem: key => data.get(key) ?? null, setItem: (key, value) => write(key, String(value)),
                    removeItem: key => data.delete(key)},
                addEventListener: (type, fn) => { if (type === 'storage') listeners.push(fn); },
                requestAnimationFrame: fn => frames.push(fn), cancelAnimationFrame() {},
                $: () => chat, updateOrchTabDots() {}, _syncChatJumpButton() {},
            });
            context.window = context;
            vm.runInContext(`
                let currentScope = null, selectedAgent = null, chatLogs = {}, orchData = [];
                let _chatSnapshotReady = true, _chatSessionId = null, scrollAfterLoad = false, _tgReadPending = null;
                const _TG_READ_ACK_ENABLED = false, _tgReadInbound = new Map();
                ${code}
                var page = {
                    view(scope, lastId, meta = {}) {
                        currentScope = selectedAgent = scope;
                        _chatSessionId = 'id-' + scope;
                        chatLogs = {[scope]: {lastId, unreadAfter: null, unreadGap: false, ...meta}};
                    },
                    session(id) { _chatSessionId = id; },
                    poll(rows) { _markUnreadTurns(orchData, rows); orchData = rows; },
                    capture: () => _captureChatReadFrontier(),
                    reachEnd: () => _releaseUnreadGap($()),
                    unread: scope => _unreadTabs.has(scope),
                };`, context);
            windows.push(listeners);
            const page = context.page;
            page.document = context.document;
            page.frame = () => { for (const fn of frames.splice(0)) fn(); };
            // Each node is [log id, timeline type, top, bottom] in viewport pixels.
            page.layout = (nodes, below = 0) => {
                chat.scrollHeight = chat.clientHeight + below;
                chat.children = nodes.map(([id, type, top, bottom]) => ({
                    nodeType: 1, hidden: false, style: {}, classList: {contains: () => false},
                    dataset: {chatLogId: String(id), chatTimelineType: type},
                    getBoundingClientRect: () => ({top, bottom, width: 500, height: bottom - top}),
                }));
            };
            return page;
        },
    };
}

function seed(user, {unread = [], seen = {}, receipts = {}}) {
    user.data.set(UNREAD, JSON.stringify(unread));
    user.data.set(SEEN, JSON.stringify(Object.fromEntries(Object.entries(seen).map(([scope, id]) =>
        [scope, {lastLogId: id, lastAssistantLogId: id}]))));
    user.data.set(RECEIPTS, JSON.stringify(Object.fromEntries(Object.entries(receipts).map(([scope, id]) =>
        [`${scope}\0${scope}`, id]))));
}
const stored = user => JSON.parse(user.data.get(UNREAD));

// X was read up to 10, has an unread reply and is now open beside an ordinary Y.
function openUnread(latest, lastId, meta) {
    const user = profile();
    seed(user, {unread: [X], seen: {[X]: 10, [Y]: 5}, receipts: {[X]: 10}});
    const page = user.open();
    page.poll([row(X, latest), row(Y, 5)]);
    assert.ok(page.unread(X));
    page.view(X, lastId, meta);
    return {user, page};
}

function staysReadUntilNewReply(user, page, latest) {
    assert.equal(page.unread(X), false, 'a viewed chat must lose its badge');
    assert.deepEqual(stored(user), []);
    page.view(Y, 5);
    // Later service activity and a Telegram cursor that lags or is missing change nothing.
    for (const extra of [{}, {last_turn_ts: '2026-01-01T12:00:00Z', total_turns: 9}, {tg_read_log_id: 0}, {tg_read_log_id: 10}]) {
        page.poll([row(X, latest, extra), row(Y, 5)]);
        assert.equal(page.unread(X), false, `reported unread again after ${JSON.stringify(extra)}`);
    }
    const reloaded = user.open();
    reloaded.poll([row(X, latest), row(Y, 5)]);
    assert.equal(reloaded.unread(X), false, 'reload must keep the chat read');
    reloaded.view(Y, 5);
    reloaded.poll([row(X, latest + 100), row(Y, 5)]);
    assert.equal(reloaded.unread(X), true, 'a new reply must mark the chat');
    assert.deepEqual(stored(user), [X]);
}

const scenarios = {
    reply_without_bubble() {
        const {user, page} = openUnread(12, 13);
        page.layout([[10, 'text', 0, 100], [13, 'status', 100, 120]]);
        page.capture();
        staysReadUntilNewReply(user, page, 12);
    },
    reply_above_trailing_service_rows() {
        const {user, page} = openUnread(12, 30, {unreadAfter: 10});
        page.layout([[10, 'text', -80, 40], [12, 'text', 40, 380], [30, 'status', 380, 460]], 60);
        page.capture();
        staysReadUntilNewReply(user, page, 12);
    },
    unloaded_gap_is_read_at_the_end() {
        const {user, page} = openUnread(5000, 5001, {unreadAfter: 10, unreadGap: true});
        page.layout([[4990, 'text', -100, 50], [5000, 'text', 50, 380], [5001, 'status', 380, 400]]);
        page.capture();
        assert.equal(JSON.parse(user.data.get(RECEIPTS))[`${X}\0${X}`], 10, 'a passive open must keep the receipt');
        assert.equal(JSON.parse(user.data.get(SEEN))[X].lastLogId, 10);
        page.reachEnd();
        page.frame();
        assert.equal(JSON.parse(user.data.get(RECEIPTS))[`${X}\0${X}`], 5001, 'the end of the chat must release the gap');
        assert.equal(JSON.parse(user.data.get(SEEN))[X].lastLogId, 5001);
        staysReadUntilNewReply(user, page, 5000);
    },
    list_overtakes_open_chat() {
        const user = profile();
        seed(user, {seen: {[X]: 10, [Y]: 5}, receipts: {[X]: 13}});
        const page = user.open();
        page.poll([row(X, 10), row(Y, 5)]);
        page.view(X, 13);
        page.layout([[10, 'text', 0, 100], [13, 'status', 100, 120]]);
        page.poll([row(X, 12), row(Y, 5)]);
        page.frame();
        staysReadUntilNewReply(user, page, 12);
    },
    second_window_does_not_restore_badge() {
        const user = profile();
        seed(user, {unread: [X], seen: {[X]: 10, [Y]: 5}});
        const [reader, other] = [user.open(), user.open()];
        for (const page of [reader, other]) page.poll([row(X, 12), row(Y, 5)]);
        reader.view(X, 12);
        reader.layout([[12, 'text', 0, 100]]);
        reader.capture();
        assert.equal(other.unread(X), false, 'the other window must drop the badge');
        other.poll([row(X, 12), row(Y, 6)]);
        assert.deepEqual(stored(user), [Y], 'saving another badge must not bring this one back');
        assert.ok(reader.unread(Y), 'the reader must adopt the new badge');
    },
    saved_badge_for_read_reply_clears_on_reload() {
        const user = profile();
        seed(user, {unread: [X, Y], seen: {[X]: 20, [Y]: 5}});
        const page = user.open();
        page.poll([row(X, 20, {tg_read_log_id: 20}), row(Y, 6)]);
        assert.equal(page.unread(X), false);
        assert.deepEqual(stored(user), [Y]);
    },
    unseen_reply_stays_unread() {
        const layouts = {
            'reply below the viewport': page => page.layout([[10, 'text', 0, 300], [12, 'text', 450, 700]], 300),
            'end of a long reply below the viewport': page => page.layout([[10, 'text', 0, 50], [12, 'text', 50, 900]], 500),
            'hidden document': page => { page.document.visibilityState = 'hidden'; page.layout([[12, 'text', 0, 100]]); },
            'chat of a replaced session': page => { page.session('retired'); page.layout([[12, 'text', 0, 100]]); },
            'list ahead of the rendered log': page => { page.view(X, 11); page.layout([[11, 'status', 0, 100]]); },
        };
        for (const [name, arrange] of Object.entries(layouts)) {
            const {user, page} = openUnread(12, 13, {unreadAfter: 10});
            arrange(page);
            page.capture();
            page.poll([row(X, 12), row(Y, 5)]);
            page.frame();
            assert.ok(page.unread(X), name);
            assert.deepEqual(stored(user), [X], name);
        }
    },
};

scenarios[process.argv[2]]();
"""
