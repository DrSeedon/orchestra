const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function runtime({withUsage = true} = {}) {
    const context = vm.createContext({
        document: {readyState: 'loading', body: {dataset: {}}, addEventListener() {}},
        marked: {setOptions() {}, parse(value) { return value; }},
        DOMPurify: {addHook() {}},
        orchLang: () => 'en',
        T: (key, values = {}) => Object.entries(values).reduce(
            (label, [name, value]) => label.replaceAll(`{${name}}`, value), key,
        ),
        getComputedStyle: () => ({getPropertyValue: () => '#767676'}),
    });
    context.window = context;
    const scripts = ['theme.js', 'utils.js', ...(withUsage ? ['usage.js'] : []), 'quota-lines.js'];
    for (const file of scripts) {
        const path = join(__dirname, '../app/static/js', file);
        vm.runInContext(readFileSync(path, 'utf8'), context, {filename: file});
    }
    return context;
}

test('snapshot accounts use the additive array once and keep legacy fallback', () => {
    const context = runtime();
    assert.equal(vm.runInContext(`
        _usageQuotaProfiles({isolated_claude_configured: true})[0].id
    `, context), 'isolated-claude');
    assert.equal(vm.runInContext(`
        _usageQuotaProfiles({isolated_claude_configured: true, quota_profiles: []}).length
    `, context), 0);
    assert.equal(vm.runInContext(`
        _usageQuotaProfiles({
            isolated_claude_configured: true,
            quota_profiles: [
                {provider: 'claude', profile_id: 'a', history_provider: 'one', label: 'Same'},
                {provider: 'claude', profile_id: 'b', history_provider: 'two', label: 'Same'},
                {provider: 'claude', history_provider: 'invalid', label: 'Same'},
            ],
        }).map(p => [p.id, p.profileId, p.historyProvider].join('/')).join(',')
    `, context), 'isolated-claude/a/one,isolated-claude:b/b/two');
});

test('history follows profile identity across aliases and never follows labels', () => {
    const context = runtime();
    assert.equal(vm.runInContext(`
        const profile = {family: 'claude', profileId: 'target', historyProvider: 'isolated_claude:target'};
        const other = {profile_id: 'other', label: 'Same'};
        const wanted = {profile_id: 'target', label: 'Same'};
        _usageProfileObservation({providers: {
            'isolated_claude:target': other,
            isolated_claude: wanted,
            isolated_codex: wanted,
        }}, profile) === wanted
        && _usageProfileObservation({providers: {
            'isolated_claude:target': other,
            isolated_claude: {label: 'Same'},
            isolated_codex: wanted,
        }}, profile) === undefined
    `, context), true);
});

test('compact rendering localizes pace and countdown and rejects malformed reset times', () => {
    const context = runtime();
    const render = `
        Date.now = () => Date.parse('2026-12-16T10:00:00Z');
        const sample = {utilization: 36, window_minutes: 300, resets_at: '2026-12-16T12:15:00Z'};
        _usageCompactWindow(sample, '5h')
    `;
    const en = vm.runInContext(render, context);
    assert.match(en, /norm 55%/);
    assert.match(en, /2h 15m/);
    context.orchLang = () => 'ru';
    const ru = vm.runInContext("_usageCompactWindow(sample, '5h')", context);
    assert.match(ru, /2ч 15м/);
    const invalid = vm.runInContext("_usageCompactWindow({...sample, resets_at: 'bad'}, '5h')", context);
    assert.doesNotMatch(invalid, /NaN|usage-norm|usage-reset-time/);
});

test('partial profile charts keep the weekly plots and do not inherit gate rules', () => {
    const context = runtime();
    const partial = vm.runInContext(`
        Date.now = () => Date.parse('2026-12-16T10:00:00Z');
        const now = Date.now() / 1000;
        QuotaPanel.profilePanelHtml({
            family: 'antigravity', id: 'isolated-antigravity', label: 'Test account',
            profileId: 'account-a', historyProvider: 'isolated_antigravity',
            data: {fetched_at: now, seven_day: {utilization: 27, window_minutes: 10080, resets_at: '2026-12-18T10:00:00Z'}},
        })
    `, context);
    assert.match(partial, /data-ql-timeline=/);
    assert.match(partial, /data-ql-chart=/);
    assert.match(partial, /data-ql-weekly-pace/);
    assert.doesNotMatch(partial, /<svg[^>]*data-ql-5h|data-ql-threshold|Gate verdict/);
});

function quotaRefreshRuntime({withUsage = true} = {}) {
    const context = runtime({withUsage});
    const buttons = new Map([
        ['#quota-lines-toggle', {}], ['#quota-gate-hour', {}], ['#quota-gate-error', {}],
    ]);
    const root = {
        paints: [],
        set innerHTML(html) { this.paints.push(html); },
        querySelector: selector => buttons.get(selector),
    };
    const requests = [];
    const paintedMaps = [];
    context.document.getElementById = id => id === 'quota-lines' ? root : null;
    context.document.querySelector = () => null;
    context.Connection = {ownsErrors: () => false, clear() {}};
    context.localStorage = {getItem: () => null, setItem() {}};
    context.api = url => new Promise((resolve, reject) => requests.push({url, resolve, reject}));
    context.paintMap = value => paintedMaps.push(value);
    const app = readFileSync(join(__dirname, '../app/static/js/app.js'), 'utf8');
    const shared = app.slice(app.indexOf('let _quotaMapFetchPromise'), app.indexOf('async function api(url'));
    vm.runInContext(shared, context);
    if (withUsage) vm.runInContext('renderUsageBar = () => paintMap(_quotaMapData?.id);', context);
    const run = script => vm.runInContext(script, context);
    const take = path => {
        const request = requests.shift();
        assert.equal(request?.url.split('?')[0], path);
        return request;
    };
    return {buttons, requests, paintedMaps, root, run, take};
}

for (const uncertain of [false, true]) {
    test(`an ${uncertain ? 'uncertain' : 'acknowledged'} override supersedes the first shared map`, async () => {
        const {buttons, requests, paintedMaps, run, take} = quotaRefreshRuntime();
        const tick = () => new Promise(resolve => setImmediate(resolve));
        const usage = run('fetchUsage()');
        await tick();
        take('/api/usage').resolve({});
        await tick();
        const old = take('/api/usage/quota-map');
        const panel = run('QuotaPanel.fetch()');
        run('QuotaPanel.render()');
        const override = buttons.get('#quota-gate-hour').onclick();
        const mutation = take('/api/usage/quota-override');
        if (uncertain) mutation.reject(new Error('response lost'));
        else mutation.resolve({ok: true});
        await tick();
        assert.equal(requests.length, 0);

        old.resolve({id: 'stale'});
        await tick();
        assert.equal(run('_quotaMapData?.id'), undefined);
        assert(!paintedMaps.includes('stale'));
        take('/api/usage/quota-map').resolve({
            id: 'fresh', rule: {gated_lanes: [], hard_stop_pct: 99, override_seconds_left: 60},
        });
        await tick();
        take('/api/usage/history').resolve({rows: []});
        await Promise.all([usage, panel, override]);
        assert.equal(run('_quotaMapData.id'), 'fresh');
        assert.equal(requests.length, 0);
        assert.match(run('QuotaPanel.gateChipHtml()'), /gate lifted/);

        const failedRefresh = run('QuotaPanel.fetch()');
        take('/api/usage/quota-map').reject(new Error('map offline'));
        await failedRefresh;
        assert.equal(run('_quotaMapData.id'), 'fresh');
        assert.match(run('QuotaPanel.gateChipHtml()'), /gate lifted/);
        if (uncertain) assert.equal(buttons.get('#quota-gate-error').textContent, 'response lost');
    });
}

test('a later override can reconcile while an earlier panel read waits for history', async () => {
    const {buttons, requests, root, run, take} = quotaRefreshRuntime();
    const tick = () => new Promise(resolve => setImmediate(resolve));
    const panel = run('QuotaPanel.fetch()');
    take('/api/usage/quota-map').resolve({
        id: 'old', rule: {gated_lanes: [], hard_stop_pct: 99, override_seconds_left: 60,
            override_until: '2026-01-01T10:00:00Z'},
    });
    await tick();
    const history = take('/api/usage/history');
    run('QuotaPanel.render()');
    root.paints.length = 0;
    const override = buttons.get('#quota-gate-hour').onclick();
    take('/api/usage/quota-override').resolve({ok: true});
    await tick();
    take('/api/usage/quota-map').resolve({
        id: 'new', rule: {gated_lanes: [], hard_stop_pct: 99, override_seconds_left: 0},
    });
    await tick();
    assert.equal(run('_quotaMapData.id'), 'new');
    assert.equal(root.paints.length, 0);

    history.resolve({rows: []});
    await Promise.all([panel, override]);
    assert.equal(root.paints.length, 1);
    assert.match(root.paints[0], /gate lifted · ceiling/);
    assert.equal(requests.length, 0);
});

test('a standalone quota panel still hides an owner-only refusal', async () => {
    const {root, run, take} = quotaRefreshRuntime({withUsage: false});
    const panel = run('QuotaPanel.fetch()');
    take('/api/usage/quota-map').resolve({data_available: false, error: 'owner_mode_only'});
    await new Promise(resolve => setImmediate(resolve));
    take('/api/usage/history').resolve({rows: []});
    await panel;
    assert.equal(root.hidden, true);
});
