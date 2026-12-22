"""Exercise the dashboard heartbeat and polling scheduler with offline Node fixtures."""

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function response(status, headers = {}, url = '') {
    return {
        status, ok: status >= 200 && status < 300, headers: new Headers(headers),
        redirected: Boolean(url), url,
        json() { throw new Error('heartbeat read the response body'); },
    };
}
const build = (value = 'page-build') => ({'X-Orchestra-Build': value});
const healthy = () => response(200, build());

function deferred() {
    let resolve, reject;
    const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
    return {promise, resolve, reject};
}

function harness({hidden = false, scheduler = false} = {}) {
    const requests = [], replies = [], failures = [], successes = [], auth = [], drains = [];
    const elements = new Map(), events = new Map(), timers = new Map();
    let now = 1700000000000;
    let timerId = 0;

    function element() {
        const node = {
            dataset: {}, children: [], events: {},
            classList: {
                add() {}, remove() {}, contains() { return false; },
            },
            setAttribute() {},
            replaceChildren() { this.children = []; },
            append(...children) {
                this.children.push(...children);
                for (const child of children) if (child.id) elements.set(child.id, child);
            },
            addEventListener(name, callback) { this.events[name] = callback; },
        };
        return node;
    }
    const body = element();
    body.dataset.build = 'page-build';
    body.prepend = body.append;
    const document = {
        body, hidden, getElementById: id => elements.get(id), createElement: element,
        addEventListener: (name, callback) => events.set(name, callback),
    };
    elements.set('restart-btn', {...element(), disabled: true});
    const translate = (key, values = {}) => Object.entries(values).reduce(
        (result, [name, value]) => result.replaceAll('{' + name + '}', value), key,
    );

    const globals = {
        document, navigator: {onLine: true}, T: translate, console: {warn() {}},
        Date: class extends Date { static now() { return now; } },
        setTimeout(callback, ms) { timers.set(++timerId, {at: now + ms, callback}); return timerId; },
        clearTimeout(id) { timers.delete(id); },
        AbortSignal: {timeout: ms => ({ms})},
        _resetChatAuth: error => auth.push(error.message),
        _pollNoteSuccess: key => successes.push(key),
        _pollNoteFailure: (key, error) => failures.push([key, error.name]),
        onOrchestraDrainHeader: header => drains.push(header),
        selectedAgent: '', currentScope: '',
        resetChatTransientState() {}, refreshSessions() {}, loadOrchestrators() {},
        refreshOpenFolders() {}, fetchUsage() {},
        async fetch(url, options = {}) {
            requests.push({url, ...options, method: options.method ?? 'GET'});
            const reply = replies.shift();
            if (!reply) throw new Error('unexpected request');
            return reply;
        },
        addEventListener: (name, callback) => events.set(name, callback),
    };
    globals.loadModels = () => globals.fetch('/api/models');
    globals.window = globals;
    const context = vm.createContext(globals);
    vm.runInContext(fs.readFileSync('app/static/js/connection.js', 'utf8'), context);
    if (scheduler) {
        const app = fs.readFileSync('app/static/js/app.js', 'utf8');
        vm.runInContext(app.slice(app.indexOf('const _POLL_MAX_BACKOFF_MS'),
            app.indexOf('function scheduleRefresh()')), context);
        vm.runInContext('_initPollingVisibility(); Connection.init();', context);
    }

    async function advance(ms) {
        const end = now + ms;
        while (true) {
            const next = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
            if (!next || next[1].at > end) break;
            const [id, timer] = next;
            now = timer.at;
            timers.delete(id);
            timer.callback();
            await new Promise(setImmediate);
        }
        now = end;
    }
    return {
        connection: globals.Connection, requests, replies, failures, successes, auth, drains,
        elements, events, document, navigator: globals.navigator, advance,
        methods: () => requests.map(request => request.method),
        jump: ms => { now += ms; },
    };
}

async function transport() {
    for (const status of [404, 405, 501, 204]) {
        const env = harness();
        env.replies.push(response(status), response(200, build('next-build')));
        await env.connection.heartbeat();
        assert.deepEqual(env.methods(), ['HEAD', 'GET']);
        assert.deepEqual(env.successes, ['heartbeat']);
        assert.deepEqual(env.failures, []);
        assert.equal(env.elements.get('build-reload-banner').dataset.build, 'next-build');
        assert.equal(env.requests[0].signal, env.requests[1].signal);
        for (const request of env.requests) {
            assert.equal(request.url, '/api/models');
            assert.equal(request.cache, 'no-store');
            assert.equal(request.signal.ms, 8000);
        }
        env.replies.push(healthy());
        await env.connection.heartbeat();
        assert.deepEqual(env.methods(), ['HEAD', 'GET', 'HEAD']);
    }

    for (const denial of [response(401), response(403), response(407), response(200, {}, '/login?next=1')]) {
        const env = harness();
        env.replies.push(denial);
        await env.connection.heartbeat();
        assert.deepEqual(env.methods(), ['HEAD']);
        assert.deepEqual(env.successes, ['heartbeat']);
        assert.equal(env.auth.length, denial.status === 401 || denial.redirected ? 1 : 0);
    }
    const fallbackAuth = harness();
    fallbackAuth.replies.push(response(405), response(401));
    await fallbackAuth.connection.heartbeat();
    assert.deepEqual(fallbackAuth.methods(), ['HEAD', 'GET']);
    assert.equal(fallbackAuth.auth.length, 1);

    for (const name of ['TypeError', 'TimeoutError', 'AbortError']) {
        const env = harness();
        const reply = deferred();
        env.replies.push(reply.promise);
        const pending = env.connection.heartbeat();
        reply.reject({name});
        await pending;
        assert.deepEqual(env.methods(), ['HEAD']);
        assert.deepEqual(env.failures, [['heartbeat', name]]);
        assert.equal(env.connection.state.failures.has('/api/models'), name === 'TypeError');
    }
    for (const status of [502, 503, 504]) {
        const outage = harness();
        outage.replies.push(response(status));
        await outage.connection.heartbeat();
        assert.deepEqual(outage.methods(), ['HEAD']);
        assert.deepEqual(outage.failures, [['heartbeat', 'TypeError']]);
    }

    const nested = harness();
    nested.replies.push(response(405), response(501));
    await nested.connection.heartbeat();
    assert.deepEqual(nested.methods(), ['HEAD', 'GET']);
    assert.deepEqual(nested.successes, ['heartbeat']);
}

async function lifecycle() {
    const env = harness();
    const earlier = '2024-01-01T00:00:00Z', later = '2024-01-02T00:00:00Z';
    env.replies.push(response(200, {
        'X-Orchestra-Generation': 'first', 'X-Orchestra-Started-At': earlier,
        'X-Orchestra-Drain': 'state=soft_drain;remaining_s=15;busy=2;parked=3',
    }));
    await env.connection.heartbeat();
    assert.deepEqual(env.methods(), ['HEAD']);
    assert.equal(env.connection.state.phase, 'online');
    assert.equal(env.connection.state.startedAt, earlier);
    assert.deepEqual([env.connection.drain.state, env.connection.drain.remainingS,
        env.connection.drain.busyCount, env.connection.drain.parkedCount], ['soft_drain', 15, 2, 3]);

    env.replies.push(response(503, {
        'X-Orchestra-Restarting': '1', 'X-Orchestra-Drain': 'state=committing',
    }));
    await env.connection.heartbeat();
    assert.deepEqual(env.methods(), ['HEAD', 'HEAD']);
    assert.equal(env.connection.state.phase, 'restarting');
    assert.deepEqual(env.failures, [['heartbeat', 'TypeError']]);
    assert.equal(env.connection.drain.remainingS, 0);

    env.replies.push(response(200, {
        ...build('new-build'), 'X-Orchestra-Restarting': '0',
        'X-Orchestra-Generation': 'second', 'X-Orchestra-Started-At': later,
    }), response(200));
    await env.advance(2000);
    assert.deepEqual(env.methods(), ['HEAD', 'HEAD', 'HEAD', 'GET']);
    assert.equal(env.connection.state.phase, 'online');
    assert.equal(env.connection.state.generation, 'second');
    assert.equal(env.connection.state.startedAt, later);
    assert.equal(env.drains.at(-1).state, 'open');
    assert.equal(env.drains.at(-1).fromAbsence, true);
    assert.equal(env.elements.get('build-reload-banner').dataset.build, 'new-build');

    env.replies.push(response(200, {'X-Orchestra-Restart-Error': 'Restart%20denied'}));
    await env.connection.heartbeat();
    assert.equal(env.requests.length, 5);
    assert.equal(env.connection.state.reason, 'restart_failed');
    assert.equal(env.connection.state.message, 'Restart did not happen: Restart denied');
    assert.equal(env.elements.get('restart-btn').disabled, false);

    const expired = harness();
    expired.replies.push(response(200, {'X-Orchestra-Restarting': '1'}));
    await expired.connection.heartbeat();
    expired.jump(120001);
    expired.replies.push(healthy(), response(200));
    await expired.connection.heartbeat();
    await new Promise(setImmediate);
    assert.deepEqual(expired.methods(), ['HEAD', 'HEAD', 'GET']);
    assert.equal(expired.connection.state.phase, 'online');
}

async function ordering() {
    for (const late of ['unsupported', 'success', 'failure', 'get', 'get-failure']) {
        const env = harness();
        const old = deferred();
        const fallbackStarted = late.startsWith('get');
        env.replies.push(...(fallbackStarted ? [response(405)] : []), old.promise);
        const pending = env.connection.heartbeat();
        await new Promise(setImmediate);
        env.replies.push(response(200, {...build('newer'), 'X-Orchestra-Generation': 'newer'}));
        await env.connection.heartbeat();
        if (late.endsWith('failure')) old.reject(new TypeError('late failure'));
        else if (late === 'unsupported') old.resolve(response(405));
        else old.resolve(response(200, {...build('older'), 'X-Orchestra-Generation': 'older'}));
        await pending;

        assert.deepEqual(env.methods(), fallbackStarted ? ['HEAD', 'GET', 'HEAD'] : ['HEAD', 'HEAD']);
        assert.deepEqual(env.successes, ['heartbeat']);
        assert.deepEqual(env.failures, []);
        assert.equal(env.connection.state.generation, 'newer');
        assert.equal(env.elements.get('build-reload-banner').dataset.build, 'newer');
    }
}

async function visibility() {
    const env = harness({hidden: true, scheduler: true});
    await env.advance(10000);
    assert.deepEqual(env.methods(), []);
    env.replies.push(healthy());
    env.document.hidden = false;
    env.events.get('visibilitychange')();
    await env.advance(0);
    assert.deepEqual(env.methods(), ['HEAD']);
    env.document.hidden = true;
    env.events.get('visibilitychange')();
    await env.advance(10000);
    assert.deepEqual(env.methods(), ['HEAD']);

    env.navigator.onLine = false;
    env.document.hidden = false;
    env.events.get('visibilitychange')();
    await env.advance(0);
    assert.deepEqual(env.methods(), ['HEAD']);
    env.replies.push(healthy());
    env.navigator.onLine = true;
    env.events.get('online')();
    await env.advance(0);
    assert.deepEqual(env.methods(), ['HEAD', 'HEAD']);
}

({transport, lifecycle, ordering, visibility}[process.argv[1]])().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
"""


@pytest.mark.parametrize("scenario", ["transport", "lifecycle", "ordering", "visibility"])
def test_head_heartbeat(scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the offline heartbeat fixture")
    result = subprocess.run(
        [node, "-e", SCRIPT, scenario], cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
