"""The dashboard's real scripts on a fake clock: send deadline, stream retry, storage and wait badge."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = file => fs.readFileSync('app/static/js/' + file + '.js', 'utf8');
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };

class Element {
    constructor(tag = 'div') {
        Object.assign(this, {tagName: tag, id: '', className: '', dataset: {}, style: {}, attributes: {},
            children: [], parentNode: null, listeners: {}, text: '', value: '', hidden: false,
            scrollHeight: 0, scrollTop: 0, clientHeight: 0, selectedOptions: []});
        const names = () => new Set(this.className.split(' ').filter(Boolean));
        const save = set => { this.className = [...set].join(' '); };
        this.classList = {
            add: (...v) => save(new Set([...names(), ...v])),
            remove: (...v) => save([...names()].filter(c => !v.includes(c))),
            contains: v => names().has(v),
            toggle: (v, on = !names().has(v)) => this.classList[on ? 'add' : 'remove'](v),
        };
    }
    get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
    set textContent(v) { this.replaceChildren(); this.text = String(v); }
    get parentElement() { return this.parentNode; }
    get isConnected() { return true; }
    appendChild(c) { c.remove(); c.parentNode = this; this.children.push(c); return c; }
    append(...cs) { cs.forEach(c => this.appendChild(c)); }
    after(c) { c.remove(); c.parentNode = this.parentNode; const s = this.parentNode.children; s.splice(s.indexOf(this) + 1, 0, c); }
    insertBefore(c, at) { this.appendChild(c); this.children.pop(); this.children.splice(this.children.indexOf(at), 0, c); }
    replaceChildren(...cs) { this.children.forEach(c => { c.parentNode = null; }); this.children = []; this.text = ''; this.append(...cs); }
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(c => c !== this); this.parentNode = null; }
    cloneNode() { const c = new Element(this.tagName); c.className = this.className; return c; }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    removeAttribute(k) { delete this.attributes[k]; }
    addEventListener(k, f) { this.listeners[k] = f; }
    matches(s) { return s[0] === '#' ? this.id === s.slice(1) : s[0] === '.' ? this.classList.contains(s.slice(1)) : false; }
    querySelectorAll(s) { return this.children.flatMap(c => [...(c.matches(s) ? [c] : []), ...c.querySelectorAll(s)]); }
    querySelector(s) { return this.querySelectorAll(s)[0] || null; }
}

function dashboard({lang = 'en', stored = {}} = {}) {
    let now = Date.parse('2026-01-10T12:00:00Z'), ids = 0;
    const timers = new Map(), events = new Map(), storage = new Map(Object.entries(stored));
    const d = {requests: [], sources: [], writes: [], warnings: [], storage, storageFails: false};
    const body = new Element('body'), column = new Element(), frame = new Element();
    body.dataset = {authEnabled: 'true'};
    body.append(column);
    column.append(frame);
    for (const [id, parent, tag] of [['chat', frame], ['compaction-indicator', column], ['chat-input', column, 'textarea'],
        ['connection-banner', column], ['pulse-card', column], ['orch-picker', column], ['agent-list', column]]) {
        const el = new Element(tag); el.id = id; parent.append(el); d[id] = el;
    }
    d['compaction-indicator'].className = 'hidden';
    const listen = (name, f) => events.set(name, [...(events.get(name) || []), f]);
    const start = (every, f, ms) => { timers.set(++ids, {at: now + ms, f, every: every && ms}); return ids; };
    const stop = id => { timers.delete(id); };
    const setTimeout = (f, ms = 0) => start(false, f, ms);
    const document = {
        body, documentElement: {}, readyState: 'loading', hidden: false, addEventListener: listen,
        get visibilityState() { return this.hidden ? 'hidden' : 'visible'; }, hasFocus: () => true,
        createElement: tag => new Element(tag), createDocumentFragment: () => new Element('fragment'),
        querySelector: s => body.querySelector(s), querySelectorAll: s => body.querySelectorAll(s),
        getElementById: id => body.querySelector('#' + id),
    };
    const localStorage = {
        getItem: k => storage.get(k) ?? null, removeItem: k => storage.delete(k),
        setItem(k, v) {
            d.writes.push(k);
            if (d.storageFails) throw new DOMException('full', 'QuotaExceededError');
            storage.set(k, v);
        },
    };
    const env = d.env = vm.createContext({
        __ORCH_LANG__: lang, document, localStorage, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
        navigator: {onLine: true}, location: {href: 'https://dash.invalid/'}, console: {log() {}, warn: (...a) => d.warnings.push(a.join(' '))},
        performance: {now: () => now}, TextEncoder, URLSearchParams, Response, Headers, DOMException, AbortController,
        AbortSignal: {any: list => AbortSignal.any(list), timeout(ms) {
            const c = new AbortController();
            setTimeout(() => c.abort(new DOMException('signal timed out', 'TimeoutError')), ms);
            return c.signal;
        }},
        setTimeout, clearTimeout: stop, setInterval: (f, ms) => start(true, f, ms), clearInterval: stop,
        requestAnimationFrame: f => setTimeout(f, 16), cancelAnimationFrame: stop, addEventListener: listen,
        LivePacer: class { reset() {} }, marked: {parse: t => t}, DOMPurify: {sanitize: t => t},
        fetch: (url, opts = {}) => new Promise((resolve, reject) => {
            if (url === '/api/role-icons') return resolve(new Response('{}'));
            const req = {url: String(url), opts, reject, aborted: false,
                reply: (value, status = 200) => { resolve(new Response(JSON.stringify(value), {status})); return settle(); }};
            opts.signal?.addEventListener('abort', () => { req.aborted = true; reject(opts.signal.reason); });
            d.requests.push(req);
        }),
        EventSource: class { constructor(url) { this.url = url; d.sources.push(this); } close() { this.closed = true; } },
    });
    env.window = env;
    vm.runInContext('Date = class extends Date { constructor(...a) { a.length ? super(...a) : super(Date.now()); } }', env);
    env.Date.now = () => now;
    d.jitter = value => { vm.runInContext('Math', env).random = () => value; };
    env.$ = document.querySelector;
    for (const file of ['i18n', 'connection', 'chat', 'app']) vm.runInContext(read(file), env, {filename: file});
    Object.assign(env, {
        renderAgentList() {}, _renderSessionsAndStats() {}, renderRestartPendingBanner() {}, updateStopButton() {}, liveAgentStatus() {},
        liveResetActivity() {}, fetchAgentContext() {}, _applyLiveAgentStatus() {}, _syncChatJumpButton() {}, _scheduleChatReadCapture() {},
        _markChatHasNewBelow() {}, snapshotSave() {}, snapshotLoad() {}, escHtml: String,
    });
    d.run = code => vm.runInContext(code, env);
    d.fire = name => (events.get(name) || []).forEach(f => f({}));
    d.hide = hidden => { document.hidden = hidden; d.fire('visibilitychange'); };
    d.advance = async ms => {
        const end = now + ms;
        for (;;) {
            const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
            if (!next || next[1].at > end) break;
            const [id, timer] = next;
            now = Math.max(now, timer.at);
            if (timer.every) timer.at += timer.every; else timers.delete(id);
            timer.f();
            await settle();
        }
        now = end;
        await settle();
    };
    d.timers = timers;
    d.pending = path => d.requests.filter(r => r.url.includes(path));
    d.open = () => {
        d.run(`currentScope = '/a'; selectedAgent = 'one'; _chatSnapshotReady = true; _chatSessionId = 'sid';
               chatLogs.one = {..._newChatLogState(), firstId: 1, lastId: 5}; scrollAfterLoad = false; connectSSE()`);
        return d.sources.at(-1);
    };
    d.push = (row, source = d.sources.at(-1)) => source.onmessage({data: JSON.stringify(row)});
    d.live = () => d.sources.filter(s => !s.closed);
    d.wait = () => body.querySelector('#tool-wait-indicator');
    return d;
}
const SEND = '/api/sessions/one/send';
const STORE = 'orchestraChatOfflineSnapshots';
const text = (id, content = 'reply ' + id) => ({id, session_id: 'sid', type: 'text', content, ts: ''});
const echo = (id, content) => ({id, session_id: 'sid', type: 'user_message', origin: 'user', content});
"""


def node(scenario):
    script = HARNESS + "\nprocess.exitCode = 1;\n(async () => {" + scenario + """
    process.exitCode = 0;
})().catch(error => { console.error(error); process.exitCode = 1; });"""
    result = subprocess.run(
        ["node", "-"], cwd=ROOT, input=script, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- /send deadline and unconfirmed acceptance ---

@pytest.mark.parametrize("caller", ["", "signal: d.env.AbortSignal.timeout(15000),"])
def test_send_has_one_fifteen_second_deadline(caller):
    node("""
        const d = dashboard();
        d.open();
        const call = (url, extra) => {
            const state = {};
            d.env.api(url, {method: 'POST', body: '{}', ...extra}).then(v => { state.value = v; }, e => { state.error = e.name; });
            return state;
        };
        const send = call(SEND, {""" + caller + """});
        const other = call('/api/sessions/one/interrupt');
        await d.advance(5001);
        assert.equal(other.error, 'TimeoutError', 'other mutations keep their own deadline');
        await d.advance(9000);
        assert.deepEqual(send, {});
        const late = call(SEND, {""" + caller + """});
        await d.advance(1000);
        assert.equal(send.error, 'TimeoutError');
        await d.pending('/send')[1].reply({ok: true});
        assert.deepEqual(late, {value: {ok: true}});
    """)


@pytest.mark.parametrize("lang,label", [("en", "Acceptance unconfirmed"), ("ru", "Приём не подтверждён")])
def test_timed_out_send_stays_visible_and_is_not_repeated(lang, label):
    node(f"const label = '{label}', d = dashboard({{lang: '{lang}'}});" + """
        d.open();
        d.push(echo(6, 'yes'));
        const input = d['chat-input'];
        input.value = 'yes';
        d.run('sendChat()');
        assert.equal(input.value, '');
        await d.advance(15001);
        const bubble = () => d.chat.querySelector('.chat-pending-queued');
        assert.equal(bubble().querySelector('.chat-pending-text').textContent, 'yes');
        assert.equal(bubble().querySelector('.chat-pending-badge').textContent, label);
        assert.equal(bubble().querySelector('.chat-pending-retry').hidden, false);
        d.run('_retryOfflineQueues()');
        await d.advance(60000);
        assert.equal(d.pending('/send').length, 1, 'a repeat could duplicate an accepted message');

        // It does not hold back the next message, and an older identical row is not proof.
        input.value = 'next';
        d.run('sendChat()');
        assert.equal(JSON.parse(d.pending('/send')[1].opts.body).message, 'next');
        await d.pending('/send')[1].reply({ok: true});
        d.run(`_reconcileAndMountPendingSendsForChat('/a', 'one', [${JSON.stringify(echo(6, 'yes'))}])`);
        assert.ok(bubble());
        d.push(echo(9, 'yes, but later'));
        assert.ok(bubble());
        d.push({...echo(10, '[12:34] yes'), display_content: 'yes'});
        assert.equal(bubble(), null);
        assert.equal(d.env._offlineQueuesSnapshot().sends.length, 0);
    """)


def test_unconfirmed_send_repeats_only_on_request():
    node("""
        const d = dashboard();
        d.open();
        d['chat-input'].value = 'hello';
        d.run('sendChat()');
        await d.advance(15001);
        d.chat.querySelector('.chat-pending-retry').listeners.click();
        assert.equal(d.pending('/send').length, 2);
        assert.equal(JSON.parse(d.pending('/send')[1].opts.body).after_turn, false);
        await d.pending('/send')[1].reply({ok: true});
        d.push(echo(8, 'hello'));
        assert.equal(d.chat.querySelector('.chat-pending-queued'), null);
    """)


def test_lost_reply_is_labelled_and_echo_stops_the_retry():
    node("""
        const d = dashboard();
        d.open();
        d['chat-input'].value = 'hello';
        d.run('sendChat()');
        d.pending('/send')[0].reject(new TypeError('Failed to fetch'));
        await settle();
        assert.equal(d.chat.querySelector('.chat-pending-badge').textContent, 'Acceptance unconfirmed · retrying');
        d.push(echo(7, 'hello'));
        await d.advance(60000);
        assert.equal(d.pending('/send').length, 1);
        assert.equal(d.chat.querySelector('.chat-pending-queued'), null);
    """)


# --- Deleted hot paths ---

def test_prefetch_and_live_tree_walk_are_gone():
    scripts = {path.name: path.read_text() for path in (ROOT / "app/static/js").glob("*.js")}
    app = scripts["app.js"]
    assert "createTreeWalker" not in app
    assert not [name for name, source in scripts.items() if "chatprefetch" in source.lower() or "prefetchchat" in source.lower()]
    assert "_prefetchUpdatedChats" not in app
    observer = app.split("new MutationObserver(", 1)[1].split("mutation.observe(", 1)[0]
    assert "_keepPinnedIfFollowing" in observer and "TreeSize" not in observer


def test_scope_switch_hides_pulse_and_rejects_its_late_reply():
    node("""
        const d = dashboard(), card = d['pulse-card'];
        card.append(new Element('span'));
        d.open();
        Object.assign(d.env, {_showChatFor() {}, _switchChatPanel() {}, updateAgentInfo() {}, updateInputState() {},
            restoreDraft() {}, refreshSessions() {}, _syncActiveOrchTab: () => true});
        const pulse = d.env.refreshPulse('/a');
        await settle();
        const option = {value: '/b', dataset: {name: 'two'}, index: 0};
        Object.assign(d['orch-picker'], {options: [option], selectedOptions: [option]});
        card.hidden = false;
        d.env.selectOrchestrator('two', '/b');
        assert.equal(card.hidden, true);
        assert.equal(d.run('currentScope'), '/b');
        await d.pending('/api/pulse/current')[0].reply({state: 'shadow', mode: 'watch'});
        await pulse;
        assert.equal(card.hidden, true, 'the previous project cannot reappear');
        assert.equal(d.pending('/api/pulse/current').length, 1);
        void d.env.refreshPulse('/b');
        await settle();
        assert.equal(d.pending('scope=%2Fb').length, 1, 'the next ordinary poll loads the new card');
    """)


# --- Stream reconnect ---

def test_stream_backoff_grows_and_only_stream_delivery_resets_it():
    node("""
        const d = dashboard();
        d.open();
        const delays = [];
        const fail = async () => {
            const before = d.sources.length;
            d.sources.at(-1).onerror();
            const [timer] = [...d.timers.values()].filter(t => String(t.f).includes('connectSSE'));
            const delay = timer.at - d.env.Date.now();
            await d.advance(delay - 1);
            // Polls and other endpoints succeed meanwhile. They say nothing about this stream.
            d.run("Connection.ok('/api/models'); Connection.ok('/api/sessions')");
            assert.equal(d.sources.length, before, 'no competing reconnect');
            await d.advance(1);
            assert.equal(d.sources.length, before + 1);
            assert.equal(d.live().length, 1);
            d.sources.at(-1).onopen();
            d.push({type: '__session', session_id: 'sid', agent_status: 'idle'});
            return delay;
        };
        for (const random of [0, 0.999]) {
            d.jitter(random);
            for (let i = 0; i < 7; i++) delays.push(await fail());
            d.push({type: '__heartbeat'});
        }
        assert.deepEqual(delays.slice(0, 7), [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
        delays.slice(7).forEach((delay, i) => {
            assert.ok(delay > delays[i] * 1.9 && delay <= 30000, `${delay}`);
        });
        d.push(text(9));
        d.jitter(0);
        assert.equal(await fail(), 1000);
    """)


@pytest.mark.parametrize("opens", [True, False])
def test_only_a_stream_that_never_opens_is_reported_down(opens):
    node(f"const opens = {str(opens).lower()};" + """
        const d = dashboard();
        d.open();
        for (let i = 0; i < 6; i++) {
            if (opens) d.sources.at(-1).onopen();
            d.sources.at(-1).onerror();
            await d.advance(30000);
            d.run(`Connection.ok('/api/sessions')`);
        }
        assert.equal(d.sources.length, 7);
        assert.equal(d.run('Connection.state.failures.size'), opens ? 0 : 1);
        assert.equal(d.run('Connection.state.phase'), opens ? 'online' : 'degraded');
        d.sources.at(-1).onopen();
        assert.equal(d.run('Connection.state.phase'), 'online');
    """)


def test_session_poll_does_not_bypass_the_stream_backoff():
    node("""
        const d = dashboard();
        d.open();
        d.run('_orchFreshAt = Date.now()');
        for (let i = 0; i < 5; i++) d.run('_sseErrorCount++');
        d.sources[0].onerror();
        const refresh = d.env.refreshSessions();
        await settle();
        await d.pending('/api/sessions?')[0].reply([{name: 'one', id: 'sid', scope: '/a', status: 'idle'}]);
        await d.pending('/api/stats')[0].reply({});
        await refresh;
        assert.equal(d.sources.length, 1);
        await d.advance(30000);
        assert.equal(d.sources.length, 2);
    """)


def test_returning_to_the_tab_reconnects_at_once():
    node("""
        const d = dashboard();
        d.open();
        d.run('_initPollingVisibility()');
        d.hide(true);
        d.jitter(0);
        d.sources[0].onerror();
        await d.advance(14999);
        assert.equal(d.sources.length, 1, 'a hidden tab retries slowly');
        await d.advance(1);
        assert.equal(d.sources.length, 2, 'but it still retries, for call notifications');
        d.sources[1].onerror();
        d.hide(false);
        assert.equal(d.sources.length, 3);
        await d.advance(60000);
        assert.equal(d.live().length, 1);
        assert.equal(d.sources.length, 3);
    """)


def test_silent_stream_is_replaced_only_when_silence_is_a_fault():
    node("""
        const d = dashboard();
        d.open();
        d.push({type: '__session', session_id: 'sid', agent_status: 'idle'});
        const check = async ms => { await d.advance(ms); d.run('_checkStreamFreshness()'); await d.advance(4001); };
        await check(300000);
        assert.equal(d.sources.length, 1, 'a server without heartbeats may be silent');
        d.push({type: '__heartbeat', agent_status: 'idle'});
        assert.equal(d.chat.children.length, 0);
        assert.equal(d.run('chatLogs.one.lastId'), 5);
        await check(16000);
        assert.equal(d.sources.length, 1, 'a late heartbeat is tolerated');
        await check(15000);
        assert.equal(d.sources.length, 2);
        assert.equal(d.live().length, 1);
        await check(31000);
        assert.equal(d.sources.length, 3, 'a connection that never answers is replaced too');
    """)


def test_failed_render_keeps_the_row_and_the_stream():
    node("""
        const d = dashboard();
        d.open();
        d.push(text(6));
        const render = d.env.addChatEntry;
        d.env.addChatEntry = () => { throw new Error('broken renderer'); };
        d.push(text(7, 'survivor'));
        d.env.addChatEntry = render;
        d.push(text(8));
        assert.equal(d.run('chatLogs.one.lastId'), 8);
        assert.deepEqual(Array.from(d.env.ChatOfflineSnapshot.load('/a', 'one').rows, r => r.id), [6, 7, 8]);
        assert.equal(d.chat._trimmed, true, 'an incomplete frame is not reused');
    """)


# --- Failures stay local until corroborated ---

def test_one_failed_poll_stays_local_and_real_loss_goes_offline():
    node("""
        const d = dashboard();
        d.open();
        const phase = () => d.run('Connection.state.phase');
        const poll = async (url, status = 502) => {
            const request = d.env.api(url).catch(() => {});
            await settle();
            await d.requests.at(-1).reply({}, status);
            await request;
        };
        await poll('/api/tasks');
        await d.advance(5000);
        assert.equal(phase(), 'online');
        await poll('/api/jobs', 200);
        d.run(`Connection.state.failures.set('/api/sessions/old/stream', {at: Date.now()})`);
        await poll('/api/tasks');
        await d.advance(2000);
        assert.equal(phase(), 'online', 'an unrelated old failure is not evidence of an outage');
        await poll('/api/tasks');
        assert.equal(phase(), 'degraded', 'a persistent failure is still reported');
        d.run('Connection.resetForTest(); Connection.set("online")');
        await d.advance(11000);
        await poll('/api/tasks');
        await d.advance(2000);
        assert.equal(phase(), 'offline');
    """)


def test_missing_older_page_does_not_reload_the_chat():
    node("""
        const d = dashboard();
        d.open();
        let recoveries = 0;
        d.env.resetChatTransientState = () => { recoveries++; };
        const rows = Array.from({length: 100}, (_, i) => text(200 + i));
        const page = d.env._expandChatUnreadHistory('one', '/a', rows, true, 50, null);
        await settle();
        await d.pending('/logs?')[0].reply({}, 503);
        assert.equal((await page).failedSoft, true);
        d.run("Connection.ok('/api/models')");
        await d.advance(3000);
        assert.equal(d.run('Connection.state.phase'), 'online');
        assert.equal(recoveries, 0);
    """)


@pytest.mark.parametrize("stale", [True, False])
def test_stalled_history_is_a_saved_copy_not_an_outage(stale):
    node(f"const stale = {str(stale).lower()};" + """
        const d = dashboard();
        d.open();
        let finish;
        Object.assign(d.env, {
            _fetchHistory: () => new Promise((_, reject) => { finish = reject; }),
            _loadChatOfflineSnapshot: () => ({sessionId: null, rows: [text(3)]}),
            _prepareChatAnchorRestore() {}, _renderChatLoadState() {}, addChatEntry() {},
        });
        void d.env._showChatFor('one', '/a');
        const banner = () => d.env.document.getElementById('chat-offline-banner');
        await d.advance(7999);
        assert.equal(banner(), null);
        await d.advance(1);
        assert.equal(banner().dataset.state, 'stale');
        assert.equal(banner().textContent, 'Saved copy · updates when the server replies');
        finish(Object.assign(new Error('gone'), stale ? {status: 500} : {name: 'TypeError'}));
        await settle();
        assert.equal(banner().dataset.state, stale ? 'stale' : 'offline');
    """)


@pytest.mark.parametrize("recovery", ["poll", "verified"])
def test_queued_send_wakes_only_on_verified_recovery(recovery):
    node(f"const verified = {str(recovery == 'verified').lower()};" + """
        const d = dashboard();
        d.open();
        Object.assign(d.env, {loadModels() {}, loadOrchestrators() {}, refreshSessions() {}, fetchUsage() {},
            refreshOpenFolders() {}, _showChatFor() {}});
        d.run(`_enqueuePendingSend({scope: '/a', agent: 'one', text: 'hi', initialStatus: 'waiting_network'})`);
        if (verified) {
            d.run(`Connection.fail('/api/sessions', new TypeError('down'), 3)`);
            assert.equal(d.run('Connection.state.phase'), 'offline');
        }
        d.run(`Connection.ok('/api/sessions')`);
        d.sources[0].onopen();
        await settle();
        assert.equal(d.pending('/send').length, verified ? 1 : 0);
    """)


# --- Coalesced storage and refreshes ---

def test_live_rows_share_one_storage_write():
    node("""
        const d = dashboard();
        d.open();
        d.run(`_pollRegister = (key, fn, ms) => { if (key === 'chat-snapshots') setInterval(fn, ms); }; scheduleRefresh()`);
        const writes = () => d.writes.filter(k => k === STORE).length;
        const saved = () => JSON.parse(d.storage.get(STORE))['/a\\u0000one'].rows.map(r => r.id);
        for (let id = 6; id < 46; id++) d.push(text(id));
        assert.equal(writes(), 0);
        assert.equal(d.env.ChatOfflineSnapshot.load('/a', 'one').rows.length, 30);
        await d.advance(2000);
        assert.equal(writes(), 1);
        assert.equal(saved().at(-1), 45);
        await d.advance(10000);
        assert.equal(writes(), 1, 'nothing new, nothing written');
        d.push(text(46));
        d.hide(true);
        assert.equal(saved().at(-1), 46);
        d.push(text(47));
        d.fire('pagehide');
        assert.equal(saved().at(-1), 47);

        // Access revocation must also discard rows that were not written yet.
        d.push(text(48));
        d.run(`_saveChatOfflineSnapshot('/a', 'one', [])`);
        await d.advance(5000);
        assert.equal(d.storage.has(STORE), false);
        d.push(text(49));
        d.env.ChatOfflineSnapshot.clear();
        await d.advance(5000);
        assert.equal(d.storage.has(STORE), false);
    """)


def test_full_storage_does_not_stop_navigation():
    node("""
        const d = dashboard();
        d.open();
        const opened = [];
        Object.assign(d.env, {_showChatFor: (name, scope) => opened.push([name, scope]), _switchChatPanel() {}, updateAgentInfo() {},
            updateInputState() {}, restoreDraft() {}, refreshSessions: () => opened.push('sessions'), _syncActiveOrchTab: () => true});
        d.push(text(6));
        d.storageFails = true;
        const option = {value: '/b', dataset: {name: 'two'}, index: 0};
        Object.assign(d['orch-picker'], {options: [option], selectedOptions: [option]});
        d.env.selectOrchestrator('two', '/b');
        assert.deepEqual(opened, [['two', '/b'], 'sessions']);
        assert.ok(d.writes.includes(STORE), 'the switch flushed the previous project');
    """)


def test_same_scope_refreshes_join_and_a_scope_change_cancels():
    node("""
        const d = dashboard();
        d.open();
        d.run('_orchFreshAt = Date.now()');
        const flights = [1, 2, 3].map(() => d.env.refreshSessions({force: true}));
        await settle();
        assert.deepEqual(d.requests.map(r => r.url), ['/api/sessions?scope=%2Fa', '/api/stats?scope=%2Fa']);
        let done = false;
        void Promise.all(flights).then(() => { done = true; });
        await d.requests[0].reply([]);
        assert.equal(done, false);
        await d.requests[1].reply({});
        assert.equal(done, true);
        assert.ok(d.requests.every(r => !r.aborted));

        void d.env.refreshSessions({force: true});
        await settle();
        d.run("currentScope = '/b'");
        void d.env.refreshSessions({force: true});
        await settle();
        assert.deepEqual(d.requests.slice(2).map(r => [r.url.slice(-1), r.aborted]),
            [['a', true], ['a', true], ['b', false], ['b', false]]);
    """)


def test_callers_that_joined_a_failed_refresh_share_one_new_attempt():
    node("""
        const d = dashboard();
        d.open();
        d.run('_orchFreshAt = Date.now()');
        void d.env.refreshSessions();
        await settle();
        let done = 0;
        for (let i = 0; i < 3; i++) void d.env.refreshSessions({force: true}).then(() => { done++; });
        await d.requests[1].reply({}, 503);
        await settle();
        assert.equal(d.requests.length, 4);
        assert.equal(done, 0);
        await d.requests[2].reply([]);
        await d.requests[3].reply({});
        await settle();
        assert.equal(done, 3);
        assert.equal(d.requests.length, 4);
    """)


def test_refresh_left_over_from_sleep_is_replaced():
    node("""
        const d = dashboard();
        d.open();
        d.run('_orchFreshAt = Date.now()');
        void d.env.refreshSessions();
        await settle();
        d.run('refreshController').startedAt -= 60000;
        void d.env.refreshSessions({force: true});
        await settle();
        assert.deepEqual(d.requests.map(r => r.aborted), [true, true, false, false]);
    """)


# --- Wait badge ---

@pytest.mark.parametrize("lang,tool,count,label", [
    ("en", "Bash", 2, "Waiting for Bash +1 to finish · "),
    ("ru", "Bash", 1, "Ждём завершения Bash · "),
    ("en", None, 0, "Message queued, waiting for the agent · "),
    ("ru", None, 0, "Сообщение в очереди, ждём агента · "),
])
def test_wait_badge_ticks_reconnects_and_clears(lang, tool, count, label):
    state = "null" if tool is None else f"'{tool}'"
    node(f"const label = '{label}', d = dashboard({{lang: '{lang}'}});"
         f"const wait = {{tool_name: {state}, tool_count: {count}, waiting_since: 100}};" + """
        d.open();
        const session = (state, clock, source) => d.push(
            {type: '__session', session_id: 'sid', agent_status: 'running', pending_tool_wait: state, server_time: clock}, source);
        const clocks = () => [...d.timers.values()].filter(t => t.every === 1000).length;
        session(null);
        assert.equal(d.wait(), null);
        session(wait, 165);
        assert.equal(d.wait().textContent, label + '01:05');
        assert.equal(d.wait().classList.contains('hidden'), false);
        session(wait, 165);
        assert.equal(clocks(), 1);
        await d.advance(2000);
        assert.equal(d.wait().textContent, label + '01:07');

        // Another agent, and a stream that was already replaced, cannot touch it.
        d.env.applyPendingToolWait('two', null);
        const old = d.sources[0];
        d.run('resetChatTransientState()');
        assert.equal(clocks(), 0);
        assert.equal(d.wait().classList.contains('hidden'), true);
        d.run('connectSSE()');
        session(wait, 172);
        session(null, 172, old);
        assert.equal(d.wait().textContent, label + '01:12');
        d.push({type: '__heartbeat', agent_status: 'running'});
        assert.equal(clocks(), 1);
        session(null);
        assert.equal(clocks(), 0);
        assert.equal(d.wait().textContent, '');
    """)


@pytest.mark.parametrize("session,shown", [("{}", True), ("{id: 'other'}", False), ("{scope: '/b'}", False), ("{name: 'two'}", False)])
def test_wait_badge_returns_from_the_session_list_before_the_stream(session, shown):
    node(f"const other = {session}, shown = {str(shown).lower()};" + """
        const d = dashboard();
        d.open();
        d.run('_orchFreshAt = Date.now()');
        const now = d.env.Date.now() / 1000;
        const poll = async state => {
            const at = d.requests.length;
            const refresh = d.env.refreshSessions();
            await settle();
            await d.requests[at].reply([{name: 'one', id: 'sid', scope: '/a', status: 'running', pending_tool_wait: state, ...other}]);
            await d.requests[at + 1].reply({});
            await refresh;
        };
        await poll({tool_name: null, waiting_since: now - 61});
        assert.equal(d.wait()?.textContent, shown ? 'Message queued, waiting for the agent · 01:01' : undefined);
        if (shown) {
            // Once the stream has spoken, an older poll reply cannot overrule it.
            d.push({type: '__session', session_id: 'sid', pending_tool_wait: null});
            await poll({tool_name: 'Bash', waiting_since: now});
            assert.equal(d.wait().classList.contains('hidden'), true);
        }
    """)
