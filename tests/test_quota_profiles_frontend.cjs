const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function runtime() {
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
    for (const file of ['theme.js', 'utils.js', 'usage.js', 'quota-lines.js']) {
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
