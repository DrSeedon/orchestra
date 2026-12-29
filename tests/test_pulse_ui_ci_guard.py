"""CI guard for Pulse dashboard polling and locale formatting."""
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent


NODE_GUARD = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const appSrc = fs.readFileSync('app/static/js/app.js', 'utf8');
const match = appSrc.match(
    /let pulseRequest = 0;\s*let pulseRefreshAt = 0;\s*async function refreshPulse\(scope, force = false\) \{[\s\S]*?\n\}/
);
assert.ok(match, 'refreshPulse block not found in app/static/js/app.js');
const refreshPulseSrc = match[0];

function makeHarness({dataset, bodyPresent = true, language = 'en', response = null}) {
    const calls = [];
    const localeArgs = [];
    const span = {textContent: ''};
    const detail = {textContent: ''};
    const button = {disabled: false, textContent: '', onclick: null};
    const card = {
        hidden: false,
        querySelector(sel) {
            if (sel === 'span') return span;
            if (sel === 'div') return detail;
            if (sel === 'button') return button;
            throw new Error('Unexpected selector: ' + sel);
        },
    };
    class SpyDate extends Date {
        toLocaleString(...args) {
            localeArgs.push(args);
            return super.toLocaleString(...args);
        }
    }
    const body = bodyPresent ? {dataset} : null;
    const context = vm.createContext({
        Date: SpyDate,
        encodeURIComponent,
        currentScope: '/scope',
        orchLocale: () => (language === 'ru' ? 'ru-RU' : 'en-US'),
        document: {
            body,
            getElementById(id) {
                return id === 'pulse-card' ? card : null;
            },
        },
        api: async (url, opts) => {
            calls.push({url, opts});
            return response;
        },
    });
    vm.runInContext(refreshPulseSrc, context);
    return {context, card, span, detail, button, calls, localeArgs};
}

(async () => {
    // 1. Auth disabled ('false') -> hides card, zero API calls (forced and unforced)
    for (const force of [true, false]) {
        const h = makeHarness({dataset: {authEnabled: 'false'}});
        h.card.hidden = false;
        await h.context.refreshPulse('/scope', force);
        assert.equal(h.card.hidden, true, `expected hidden when authEnabled=false (force=${force})`);
        assert.equal(h.calls.length, 0, `expected 0 api calls when authEnabled=false (force=${force})`);
    }

    // 2. authEnabled missing or document.body absent -> hides card, zero API calls
    for (const cfg of [{dataset: {}}, {dataset: {authEnabled: ''}}, {bodyPresent: false}]) {
        const h = makeHarness(cfg);
        h.card.hidden = false;
        await h.context.refreshPulse('/scope', true);
        assert.equal(h.card.hidden, true, 'expected hidden when authEnabled is missing');
        assert.equal(h.calls.length, 0, 'expected 0 api calls when authEnabled is missing');
    }

    // 3. Auth enabled ('true') -> fetches /api/pulse/current?scope=... and uses orchLocale()
    for (const [language, expectedLocale] of [['ru', 'ru-RU'], ['en', 'en-US']]) {
        const probeAt = '2026-10-06T12:15:00Z';
        const h = makeHarness({
            dataset: {authEnabled: 'true'},
            language,
            response: {
                project_id: 'demo',
                state: 'shadow',
                mode: 'watch',
                next_probe_at: probeAt,
                would_wakes_24h: 2,
                pause_reason: '',
            },
        });
        await h.context.refreshPulse('/scope', true);
        assert.equal(h.calls.length, 1, 'expected 1 api call when authEnabled=true');
        assert.equal(h.calls[0].url, '/api/pulse/current?scope=%2Fscope');
        assert.equal(h.card.hidden, false);
        assert.equal(h.span.textContent, 'shadow · watch');
        assert.equal(h.localeArgs.length, 1);
        assert.deepEqual(h.localeArgs[0], [expectedLocale]);
        const expectedFormatted = new Date(probeAt).toLocaleString(expectedLocale);
        assert.ok(
            h.detail.textContent.includes(expectedFormatted),
            `expected ${JSON.stringify(h.detail.textContent)} to include ${JSON.stringify(expectedFormatted)}`
        );
    }

    console.log('pulse UI CI guard: passed');
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""


def test_refresh_pulse_guards_auth_and_uses_orch_locale():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    result = subprocess.run(
        [node, "-"],
        input=NODE_GUARD,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
