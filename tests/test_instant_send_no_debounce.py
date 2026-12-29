"""Run production composer handlers and the SSE callback without advancing a clock."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
const assert = require('node:assert/strict');
const read = file => require('node:fs').readFileSync(file, 'utf8');
const run = source => require('node:vm').runInThisContext(source);
// Share the queued-message tests' DOM double, without running their scenarios.
const dom = read('tests/queued_messages_v1134_node.cjs').split('const root =')[0];
new Function('require', dom)(require);
run(read('tests/queued_messages_v1134_setup.js'));
run(read('app/static/js/chat.js'));
const app = read('app/static/js/app.js');
for (const name of ['connectSSE', '_stampChatLogNode', '_newChatLogState']) {
    const start = app.indexOf('function ' + name + '(');
    assert.ok(start >= 0, name);
    run(app.slice(start, app.indexOf('\n}', start) + 2));
}
for (const selector of ['#chat-input', '#send-btn', '#send-after-turn-btn']) {
    const start = app.indexOf("$('" + selector + "').addEventListener(");
    assert.ok(start >= 0, selector);
    run(app.slice(start, app.indexOf(selector === '#chat-input' ? '\n    });' : ';', start)
        + (selector === '#chat-input' ? 8 : 1)));
}
const timers = [], rendered = [];
const noop = () => {};
Object.assign(global, {
    _chatLoading: false, _chatSnapshotReady: true, _chatLoadGeneration: 1, _CHAT_PAGE: 100,
    chatLogs: {}, _chatFollow: false, _TG_READ_ACK_ENABLED: false, scrollAfterLoad: false,
    _closeEventSource: noop, _armCallNotifications: noop, EventSource: class {},
    _wakeStatusRefreshFromStream: noop, _refreshContextAfterCompact: noop,
    _cacheChatLiveRow: noop, _appendChatOfflineSnapshot: noop, _maybeNotifyCall: noop,
    _markChatHasNewBelow: noop, orchData: [], currentSessions: [],
    setTimeout: (callback, ms) => timers.push(ms),
    addChatEntry: (type, text) => rendered.push([type, text]),
});
Object.defineProperty(global, 'navigator', {value: {onLine: true}, configurable: true});
console.warn = (_, error) => { throw error; };
connectSSE();
const input = $('#chat-input');
function send(text, button) {
    input.value = text;
    if (button) $(button).click();
    else input.listeners.keydown({key: 'Enter', preventDefault() {}});
}
function echo(id, content, origin = 'user') {
    eventSource.onmessage({data: JSON.stringify({type: 'user_message', origin, id, content})});
}
function bodies() {
    return requests.map(({url, options}) => {
        assert.equal(url, '/api/sessions/synthetic-agent/send');
        assert.equal(options.method, 'POST');
        const body = JSON.parse(options.body);
        assert.equal(body.channel, 'dashboard');
        assert.equal(body.scope, currentScope);
        return [body.message, body.after_turn];
    });
}
const bubbles = () => $('#chat').querySelectorAll('.chat-user');
const tick = () => new Promise(resolve => setImmediate(resolve));
"""


@pytest.mark.parametrize("button", ["null", "'#send-btn'"], ids=["enter", "click"])
def test_dispatch_in_same_event(button):
    _node(f"send('hello', {button});" + """
        assert.deepEqual(bodies(), [['hello', false]]);
        assert.equal(input.value, '');
        assert.deepEqual(bubbles().map(b => b.textContent), ['hello']);
        assert.equal($('.debounce-ring'), null);
        assert.deepEqual(timers, []);
    """)


@pytest.mark.parametrize("second", ["one more", "one"])
def test_rapid_posts_and_one_to_one_echoes(second):
    _node(f"const second = '{second}';" + """
        // Both handlers run in one JS task, before either POST resolves.
        send('one');
        send(second, '#send-btn');
        assert.deepEqual(bodies(), [['one', false], [second, false]]);
        assert.deepEqual(timers, []);
        assert.deepEqual(bubbles().map(b => b.textContent), ['one', second]);
        echo(10, 'another one');
        echo(11, 'one', 'agent');
        echo(12, second);
        echo(12, second); // reconnect replay must not consume the next identical message
        echo(13, 'one');
        assert.deepEqual(rendered, [['user_message', 'another one'], ['user_message', 'one']]);
        assert.deepEqual(bubbles().map(b => b.dataset.chatLogId),
                         second === 'one' ? ['12', '13'] : ['13', '12']);
        assert.equal(localMessages.size, 0);
    """)


def test_running_turn_steers_immediately_and_explicit_queue_is_separate():
    _node("""
        currentSessions.push({name: selectedAgent, scope: currentScope, status: 'running'});
        send('steer');
        assert.deepEqual(bodies(), [['steer', false]]);
        send('later', '#send-after-turn-btn');
        $('#send-after-turn-btn').click();
        assert.deepEqual(bodies(), [['steer', false], ['later', true]]);
        assert.deepEqual(timers, []);
        requests[1].resolve({queued: true});
        requests[0].resolve({ok: true});
        await tick();
        assert.equal(input.value, '');
        assert.deepEqual(bubbles().map(b => b.textContent), ['steer']);
        echo(21, 'steer');
        echo(22, 'later');
        assert.deepEqual(rendered, [['user_message', 'later']]);
    """)


def test_late_queued_response_only_removes_its_own_bubble():
    _node("""
        send('first');
        send('second');
        assert.equal(requests.length, 2);
        requests[1].resolve({ok: true});
        requests[0].resolve({queued: true});
        await tick();
        assert.deepEqual(bubbles().map(b => b.textContent), ['second']);
        eventSource.onmessage({data: JSON.stringify({
            type: 'user_message', id: 25, origin: 'user', origin_detail: {subtype: 'dashboard'},
            content: '[12:34] second', display_content: 'second',
        })});
        assert.equal(bubbles()[0].dataset.chatLogId, '25');
        echo(26, 'first');
        assert.deepEqual(rendered, [['user_message', 'first']]);
    """)


def test_network_failure_retries_only_the_unconfirmed_post():
    _node("""
        send('retry');
        send('already delivered');
        echo(30, 'already delivered');
        for (const req of requests) req.reject(new TypeError('Failed to fetch'));
        await tick();
        assert.deepEqual(_offlineQueuesSnapshot().sends.map(q => q.text), ['retry']);
        assert.equal(bubbles().length, 2);
        _retryOfflineQueues();
        _retryOfflineQueues();
        assert.deepEqual(bodies(), [['retry', false], ['already delivered', false], ['retry', false]]);
        echo(31, 'retry');
        requests[2].resolve({ok: true});
        await tick();
        assert.equal(_offlineQueuesSnapshot().sends.length, 0);
        assert.equal(bubbles()[0].dataset.chatLogId, '30');
    """)


def test_offline_attachment_batch_sent_once_in_selection_order():
    _node(r"""
        navigator.onLine = false;
        const batch = {};
        const items = ['a.txt', 'b.txt'].map(name =>
            _createUploadQueueItem(null, name, {}, 'uploading', batch));
        send('files');
        for (const item of [...items].reverse()) {
            item.status = 'uploaded';
            item.path = '/uploads/' + item.filename;
            _flushComposerUploadBatch(batch);
            _onQueuedAttachmentChanged(item.claimedBySendId);
        }
        assert.equal(requests.length, 0);
        assert.equal(_offlineQueuesSnapshot().sends[0].attachmentCount, 2);
        navigator.onLine = true;
        _retryOfflineQueues();
        _retryOfflineQueues();
        const text = 'files\n/uploads/a.txt\n/uploads/b.txt';
        assert.deepEqual(bodies(), [[text, false]]);
        requests[0].resolve({ok: true});
        await tick();
        echo(41, text);
        assert.deepEqual(_offlineQueuesSnapshot(), {uploads: [], sends: []});
        assert.deepEqual(rendered, [['user_message', text]]);
    """)


def _node(scenario):
    script = HARNESS + "\n(async () => {" + scenario + "\n})().catch(e => { console.error(e); process.exitCode = 1; });"
    result = subprocess.run(
        ["node", "-"], cwd=ROOT, input=script, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
