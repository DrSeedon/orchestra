"""Offline interleavings of dashboard requests across a process restart."""

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const connection = fs.readFileSync('app/static/js/connection.js', 'utf8');
const app = fs.readFileSync('app/static/js/app.js', 'utf8');
const api = app.slice(app.indexOf('const _API_TIMEOUT_MS'), app.indexOf('// === Rate Limit Banner'));
const key = 'orchestra_server_generation';
const earlier = '2026-01-10T08:00:00+00:00';
const later = '2026-01-10T09:00:00+00:00';

function reply(generation, start, extra = {}, status = 200, body = '{}') {
    return new Response(body, {status, headers: {
        'X-Orchestra-Build': 'page', 'X-Orchestra-Restarting': '0',
        ...(generation && {'X-Orchestra-Generation': generation}),
        ...(start && {'X-Orchestra-Started-At': start}),
        ...extra,
    }});
}

function harness(saved = '') {
    const storage = new Map([[key, saved]]);
    const requests = [], phases = [], drains = [], auth = [], builds = [], polls = [];
    const env = {
        AbortSignal, _TG_READ_POLL_ENABLED: false, T: value => value,
        navigator: {onLine: true}, setTimeout(fn, ms) { if (ms <= 800) fn(); }, clearTimeout() {},
        localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v)},
        document: {
            body: {dataset: {build: 'page'}}, getElementById() {},
            createElement() { builds.push('banner'); throw new Error('unexpected build banner'); },
        },
        console: {warn() {}},
        _pollNoteSuccess: () => polls.push('ok'), _pollNoteFailure: () => polls.push('failed'),
        _resetChatAuth: error => auth.push(error.message),
        onOrchestraConnectionPhaseChange: phase => phases.push(phase),
        onOrchestraDrainHeader: header => drains.push(header.state),
        fetch: url => new Promise(resolve => requests.push({url, resolve})),
    };
    env.window = env;
    vm.runInNewContext(connection + '\n' + api, env);
    return {...env.Connection, api: env.api, storage, requests, phases, drains, auth, builds, polls};
}

async function delayed() {
    const h = harness();
    const old = h.api('/api/models');
    const fresh = h.api('/api/orchestrators');
    await new Promise(setImmediate);
    assert.deepEqual(h.requests.map(r => r.url), ['/api/models', '/api/orchestrators']);
    h.requests[1].resolve(reply('new', later, {'X-Orchestra-Drain': 'soft_drain;busy=2'}));
    await fresh;
    h.requests[0].resolve(reply('old', earlier, {}, 200, '["result"]'));
    assert.deepEqual(await old, ['result']);
    assert.equal(h.state.generation, 'new');
    assert.equal(h.state.startedAt, later);
    assert.equal(h.storage.get(key), 'new');
    assert.equal(h.drain.busyCount, 2);
    assert.deepEqual(h.drains, ['soft_drain']);
    assert.deepEqual(h.phases, []);
    assert.deepEqual(h.polls, ['ok']);
    h.observe(reply('next', '2026-01-10T10:00:00Z'));
    assert.equal(h.state.phase, 'recovering');
    assert.equal(h.state.reason, 'restart');
    assert.equal(h.storage.get(key), 'next');
    assert.deepEqual(h.drains, ['soft_drain', 'open']);
}

async function body() {
    for (const status of [200, 503, 500]) {
        const h = harness();
        const seen = [];
        const pending = h.api('/api/models', {onResponse: resp => seen.push(resp.status)});
        await new Promise(setImmediate);
        const resp = reply('old', earlier, {}, status);
        let finish;
        resp[resp.ok ? 'json' : 'text'] = () => new Promise(resolve => { finish = resolve; });
        h.requests[0].resolve(resp);
        await new Promise(setImmediate);
        assert.deepEqual(seen, [status]);
        assert.equal(h.state.generation, 'old');
        h.observe(reply('new', later));
        if (status === 200) {
            finish('data');
            assert.equal(await pending, 'data');
        } else if (status === 503) {
            finish('{"error":{"code":"restart_pending"}}');
            await assert.rejects(pending, {name: 'RestartPendingError'});
        } else {
            finish('failed');
            await assert.rejects(pending, {status: 500, message: '500: failed'});
        }
        assert.deepEqual(h.phases, ['recovering']);
        assert.equal(h.state.failures.size, 0);
        assert.deepEqual(h.polls, []);
        assert.equal(h.requests.length, 1);
    }
}

async function heartbeat() {
    const h = harness();
    const old = h.heartbeat();
    h.observe(reply('new', later));
    h.requests[0].resolve(reply('old', earlier, {
        'X-Orchestra-Build': 'previous', 'X-Orchestra-Drain': 'committing',
        'X-Orchestra-Restarting': '1', 'X-Orchestra-Restart-Error': 'expired',
    }));
    await old;
    assert.equal(h.state.generation, 'new');
    assert.deepEqual(h.builds, []);
    assert.deepEqual(h.drains, []);
    assert.deepEqual(h.phases, []);
}

async function retry() {
    const h = harness();
    h.observe(reply('new', later));
    const pending = h.api('/api/models');
    await new Promise(setImmediate);
    const broken = reply('old', earlier);
    broken.json = async () => { throw new TypeError('interrupted body'); };
    h.requests[0].resolve(broken);
    await new Promise(setImmediate);
    assert.equal(h.requests.length, 2);
    h.requests[1].resolve(reply('new', later, {}, 304, null));
    assert.equal(await pending, null);
    assert.deepEqual(h.polls, ['ok']);
    assert.deepEqual(h.phases, []);
}

function auth() {
    const h = harness();
    h.observe(reply('new', later));
    h.observe(reply('old', earlier, {}, 401));
    h.observe({redirected: true, url: '/login?next=1', headers: reply('old', earlier).headers});
    assert.equal(h.auth.length, 2);
    assert.equal(h.storage.get(key), 'new');
    assert.deepEqual(h.phases, []);
}

function precision() {
    const h = harness();
    const start = '2026-01-10T09:00:00.123400Z';
    h.observe(reply('first', start));
    h.observe(reply('old', '2026-01-10T11:00:00.123399+02:00'));
    assert.equal(h.state.generation, 'first');
    h.observe(reply('first', earlier));
    assert.equal(h.state.startedAt, start);
    h.observe(reply('same-time', '2026-01-10T04:00:00.1234-05:00'));
    assert.equal(h.state.generation, 'same-time');
    assert.equal(h.state.phase, 'recovering');
}

function unknown() {
    for (const time of ['', 'invalid', '0', '2026-01-10T08:00:00', '2025-02-30T00:00:00Z', later]) {
        const h = harness();
        h.observe(reply('first', later));
        h.observe(reply('second', time));
        assert.equal(h.storage.get(key), 'second', time);
        assert.equal(h.state.phase, 'recovering');
    }
    const h = harness('saved');
    h.observe(reply('', later));
    h.observe(reply('new', earlier));
    assert.equal(h.state.generation, 'new');
    assert.equal(h.state.phase, 'recovering');
    h.observe(reply('no-start', ''));
    h.observe(reply('next', '2026-01-10T07:00:00Z'));
    assert.equal(h.state.generation, 'next');
    h.observe(reply('', later));
    h.observe(reply('after-orphan', earlier));
    assert.equal(h.state.generation, 'after-orphan');
}

const cases = {delayed, body, heartbeat, retry, auth, precision, unknown};
process.exitCode = 1; // An unresolved fake fetch must not pass when Node exits.
Promise.resolve().then(() => cases[process.argv[1]]()).then(() => { process.exitCode = 0; })
    .catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.parametrize("scenario", ["delayed", "body", "heartbeat", "retry", "auth", "precision", "unknown"])
def test_connection_generation_order(scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the offline dashboard fixture")
    result = subprocess.run(
        [node, "-e", SCRIPT, scenario], cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
