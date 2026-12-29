"""Regression test for evaluating `_captureChatReadFrontier` from a partial app.js slice."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

NODE_CHECK = r"""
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

const partialCode = [
    slice('const _CHAT_BOTTOM_GAP', 'function _stampChatLogNode'),
    slice('function _chatIsStampedMessage', 'const _TG_READ_POLL_ENABLED'),
    slice('function _chatLogView', 'function _createUnreadDivider'),
].join('\n');

const data = new Map();
const chat = {
    children: [10, 12].map((id, i) => ({
        nodeType: 1,
        hidden: false,
        style: {},
        classList: {contains: () => false},
        dataset: {chatLogId: String(id), chatTimelineType: 'text'},
        getBoundingClientRect: () => ({top: i * 100, bottom: (i + 1) * 100, width: 500, height: 100}),
    })),
    dataset: {},
    clientHeight: 400,
    clientWidth: 600,
    scrollHeight: 400,
    scrollTop: 0,
    getBoundingClientRect: () => ({top: 0, bottom: 400, width: 600, height: 400}),
};

const context = vm.createContext({
    console,
    Node: {ELEMENT_NODE: 1},
    document: {visibilityState: 'visible'},
    localStorage: {
        getItem: key => data.get(key) ?? null,
        setItem: (key, value) => data.set(key, String(value)),
        removeItem: key => data.delete(key),
    },
    addEventListener() {},
    requestAnimationFrame() {},
    cancelAnimationFrame() {},
    $: () => chat,
    updateOrchTabDots() {},
    _syncChatJumpButton() {},
});
context.window = context;

const result = vm.runInContext(`
    let currentScope = '/scope', selectedAgent = 'agent-a', chatLogs = {}, orchData = [];
    let _chatSnapshotReady = true, scrollAfterLoad = false;
    const _TG_READ_ACK_ENABLED = false;
    ${partialCode}
    if (typeof _isAssistantChatNode !== 'undefined') throw new Error('_isAssistantChatNode must be undefined');
    if (typeof _recordReplySeen !== 'undefined') throw new Error('_recordReplySeen must be undefined');
    if (typeof _coveredReplyLogId !== 'undefined') throw new Error('_coveredReplyLogId must be undefined');
    _captureChatReadFrontier();
    const receiptWithoutOrch = _chatReadReceipt(_chatPositionKey());
    orchData = [{id: 'id-a', scope: '/scope', name: 'agent-a', last_log_id: 12}];
    chatLogs = {'agent-a': {lastId: 12, unreadAfter: null, unreadGap: false}};
    _captureChatReadFrontier();
    const receiptWithOrch = _chatReadReceipt(_chatPositionKey());
    ({receiptWithoutOrch, receiptWithOrch});
`, context);

assert.equal(result.receiptWithoutOrch, 12);
assert.equal(result.receiptWithOrch, 12);
"""


def test_partial_slice_without_assistant_helper():
    node = shutil.which("node")
    assert node, "Node is required for the unread slice guard test"
    result = subprocess.run(
        [node, "-"],
        input=NODE_CHECK,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_single_unread_tabs_add_call_site():
    source = (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")
    assert source.count("_unreadTabs.add(") == 1
