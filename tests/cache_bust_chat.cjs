const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function functions(file, names) {
    const source = fs.readFileSync(path.join(__dirname, '../app/static/js', file), 'utf8');
    return names.map(name => {
        const start = source.indexOf('function ' + name + '(');
        assert.ok(start >= 0, name);
        return source.slice(start, source.indexOf('\n}', start) + 2);
    }).join('\n');
}

const rows = [], visible = [], offline = [];
const noop = () => {};
const env = vm.createContext({
    _renderedLogIds: new Set(), _chatLoading: false, _chatSnapshotReady: true,
    selectedAgent: 'worker', currentScope: 'project', _chatLoadGeneration: 1,
    _CHAT_PAGE: 100, MAX_CHAT_NODES: 250, chatLogs: {}, _chatFollow: false,
    _closeEventSource: noop, _armCallNotifications: noop, EventSource: class {},
    _wakeStatusRefreshFromStream: noop, _refreshContextAfterCompact: noop,
    _cacheChatLiveRow: row => rows.push(row), _appendChatOfflineSnapshot: (_, __, row) => offline.push(row),
    console: {warn: (_, error) => { throw error; }},
    _resetChatFrameState: noop, $: () => null, updateLoadMoreBtn: noop,
    document: {createDocumentFragment: () => ({appendChild: assert.fail})},
    _createUnreadDivider: assert.fail, _recordScopeSeen: assert.fail, _markChatHasNewBelow: assert.fail,
    _scheduleChatReadCapture: assert.fail, _sealLiveStreamForChronologicalEntry: assert.fail,
    removeWaitingIndicator: assert.fail, HIDE_THINKING: false,
    _renderAcpSegment: (type, content) => { visible.push([type, content]); return true; },
});
vm.runInContext([
    functions('chat.js', ['_isPostCompactReminder', 'addChatEntry']),
    functions('app.js', ['_newChatLogState', '_chatProjection', '_renderHistory', 'connectSSE']),
].join('\n'), env);

const log = {id: 20, type: 'cache_bust_detected', content: '{"prev_cache_read":40000,"curr_cache_read":0}'};
env._renderHistory('worker', [log], {preview: true, unreadAfter: 19});
assert.equal(env.chatLogs.worker.lastId, 20);
env.addChatEntry(log.type, log.content, null, {}, {...log, id: 19}); // Older page
env.addChatEntry('stream', 'before');
env.connectSSE();
for (const follow of [false, true]) {
    env._chatFollow = follow;
    const raw = {...log, id: follow ? 22 : 21};
    env.eventSource.onmessage({data: JSON.stringify(raw)});
    assert.equal(env.chatLogs.worker.lastId, raw.id);
    assert.equal(JSON.stringify(rows.at(-1)), JSON.stringify(raw));
    assert.equal(JSON.stringify(offline.at(-1)), JSON.stringify(raw));
}
env.addChatEntry('stream', 'after');
env.addChatEntry('text', log.content); // Quoting a diagnostic remains visible.
env.addChatEntry('error', 'cache_bust_detected');
assert.deepEqual(visible, [
    ['stream', 'before'], ['stream', 'after'], ['text', log.content], ['error', 'cache_bust_detected'],
]);
