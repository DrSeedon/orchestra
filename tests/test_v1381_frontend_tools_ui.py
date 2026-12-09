"""Regression tests for V-1381 frontend tool card normalization and deduplication."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from playwright.sync_api import Browser, expect

from tests.test_frontend import _open_tool_correlation_page, dashboard_browser  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]

_NODE_HARNESS = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

class Element {
    constructor(tag) {
        this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {};
        this.style = {}; this.className = ''; this._text = ''; this.parentNode = null;
        this.listeners = {};
        this.classList = {
            add: (...values) => { this.className += ' ' + values.join(' '); },
            remove: value => { this.className = this.className.split(' ').filter(c => c !== value).join(' '); },
            contains: value => this.className.split(' ').includes(value),
            toggle: (value, force) => {
                const has = this.classList.contains(value);
                const next = force !== undefined ? Boolean(force) : !has;
                if (next && !has) this.classList.add(value);
                else if (!next && has) this.classList.remove(value);
                return next;
            },
        };
    }
    set textContent(text) { this.replaceChildren(); this._text = String(text); }
    get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
    set innerHTML(html) { this.textContent = String(html).replace(/<[^>]*>/g, ''); this._html = html; }
    get innerHTML() { return this._html || this.textContent; }
    get firstChild() { return this.children[0] || null; }
    get firstElementChild() { return this.children[0] || null; }
    get lastElementChild() { return this.children.at(-1) || null; }
    get childElementCount() { return this.children.length; }
    get nextSibling() { return this.parentNode?.children[this.parentNode.children.indexOf(this) + 1] || null; }
    get previousElementSibling() { return this.parentNode?.children[this.parentNode.children.indexOf(this) - 1] || null; }
    get isConnected() { return this === body || Boolean(this.parentNode?.isConnected); }
    appendChild(child) { child.remove(); child.parentNode = this; this.children.push(child); return child; }
    append(...children) { children.forEach(c => this.appendChild(c)); }
    insertBefore(child, anchor) {
        child.remove(); child.parentNode = this;
        const idx = this.children.indexOf(anchor);
        if (idx < 0) this.children.push(child); else this.children.splice(idx, 0, child);
        return child;
    }
    after(child) { if (this.nextSibling) this.parentNode.insertBefore(child, this.nextSibling); else this.parentNode.appendChild(child); }
    remove() {
        if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(c => c !== this);
        this.parentNode = null;
    }
    replaceChildren(...children) {
        this.children.forEach(c => { c.parentNode = null; }); this.children = []; this._text = ''; this.append(...children);
    }
    setAttribute(name, value) { this[name] = String(value); }
    addEventListener(name, handler) { (this.listeners[name] ||= []).push(handler); }
    matches(selector) {
        const excluded = selector.match(/:not\(([^)]+)\)/);
        if (excluded) { if (this.matches(excluded[1])) return false; selector = selector.replace(excluded[0], ''); }
        const attrs = [...selector.matchAll(/\[([^=\]]+)(?:="([^"]*)")?\]/g)];
        for (const [, key, expected] of attrs) {
            const value = key.startsWith('data-')
                ? this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] : this[key];
            if (value === undefined || (expected !== undefined && String(value) !== expected)) return false;
        }
        selector = selector.replace(/\[[^\]]+\]/g, '');
        const id = selector.match(/#([\w-]+)/);
        if (id && this.id !== id[1]) return false;
        for (const [, cls] of selector.matchAll(/\.([\w-]+)/g)) if (!this.classList.contains(cls)) return false;
        const tag = selector.match(/^[a-z]+/i);
        return !tag || this.tagName === tag[0].toUpperCase();
    }
    querySelectorAll(selector) {
        return this.children.flatMap(c => [...(c.matches(selector) ? [c] : []), ...c.querySelectorAll(selector)]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const body = new Element('body');
const chat = new Element('div'); chat.id = 'chat'; body.appendChild(chat);
global.document = {
    body,
    createElement: tag => new Element(tag),
    addEventListener() {},
    querySelector: selector => body.querySelector(selector),
    querySelectorAll: selector => body.querySelectorAll(selector),
};
global.window = global;
global.CSS = {escape: value => value};
global.$ = selector => body.querySelector(selector);
global.T = (text, args = {}) => text.replace(/\{(\w+)\}/g, (_, key) => args[key] ?? `{${key}}`);
global.DOMPurify = {sanitize: text => text};
global.marked = {parse: text => text};
global._escHtml = text => String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
global.NOTIFY_USER_TOOL = 'mcp__orchestra__notify_user';
global.taskNum = value => String(value || '').replace(/^[A-Z]+-/, '');
global.orchLocale = () => 'en-US';
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.performance = {now: () => 0};
global._chatAtBottom = () => false;

const root = process.argv[1];
for (const file of ['tool-renderers.js', 'live-activity.js', 'chat.js']) {
    const source = fs.readFileSync(path.join(root, 'app/static/js', file), 'utf8');
    vm.runInThisContext(source, {filename: file});
}
vm.runInThisContext(fs.readFileSync(path.join(root, 'app/static/css/vendor/diff_match_patch.js'), 'utf8'));

function countOccurrences(haystack, needle) {
    return haystack.split(needle).length - 1;
}

function renderCard(name, input, compact = false, id = 'tool-1') {
    const content = input === undefined ? name : `${name}: ${JSON.stringify(input)}`;
    const card = compact ? buildCompactToolLine('tool', content, null, {tool_use_id: id}) : new Element('div');
    if (!compact) _renderFullToolCall(content, {tool_use_id: id}, card);
    chat.appendChild(card);
    return card;
}

// 1. Technical prefix stripping across single/double hex, mcp__orchestra__, default_api:
assert.equal(canonicalToolName('mcp_orchestra_17bc9ad85b0f_send_message'), 'mcp__orchestra__send_message');
assert.equal(toolShortName('mcp_orchestra_17bc9ad85b0f_send_message'), 'send_message');
assert.equal(canonicalToolName('mcp_orchestra_17bc9ad85b0f_a1b2c3d4_spawn_worker'), 'mcp__orchestra__spawn_worker');
assert.equal(toolShortName('mcp_orchestra_17bc9ad85b0f_a1b2c3d4_spawn_worker'), 'spawn_worker');
assert.equal(canonicalToolName('mcp_orchestra_17bc9ad85b0f_a1b2c3d4_future_tool'), 'mcp__orchestra__future_tool');
assert.equal(toolShortName('mcp_orchestra_17bc9ad85b0f_a1b2c3d4_future_tool'), 'future_tool');
assert.equal(canonicalToolName('mcp__orchestra_17bc9ad85b0f__send_message'), 'mcp__orchestra__send_message');
assert.equal(canonicalToolName('mcp__orchestra_17bc9ad85b0f_deadbeef__restart_orchestra'), 'mcp__orchestra__restart_orchestra');
assert.equal(canonicalToolName('default_api:send_message'), 'mcp__orchestra__send_message');
assert.equal(toolShortName('default_api:send_message'), 'send_message');
assert.equal(canonicalToolName('default_api:mcp_orchestra_17bc9ad85b0f_orchestra_tool_call'), 'mcp__orchestra__orchestra_tool_call');
assert.equal(canonicalToolName('default_api:run_command'), 'Bash');
assert.equal(canonicalToolName('default_api:custom_tool'), 'custom_tool');
assert.equal(canonicalToolName('mcp_github_17bc9ad85b0f_list_issues'), 'mcp__github__list_issues');
assert.equal(toolShortName('mcp_github_17bc9ad85b0f_list_issues'), 'list_issues');
assert.equal(toolIcon('mcp_github_17bc9ad85b0f_list_issues'), '🐙');
// Non-hex custom tools stay untouched (existing safety contract).
assert.equal(canonicalToolName('mcp_orchestra_run_command'), 'mcp_orchestra_run_command');
assert.equal(canonicalToolName('mcp_orchestra_spawn_worker_extra'), 'mcp_orchestra_spawn_worker_extra');
assert.equal(canonicalToolName('mcp_unknown_tool'), 'mcp_unknown_tool');
// Newly added Orchestra tools are recognized with Orchestra icon and title.
for (const t of ['orchestra_tool_call', 'orchestra_tool_describe', 'skill_search', 'skill_get', 'skill_papercut', 'capsule_run', 'read_log_result_page']) {
    assert.equal(canonicalToolName(`mcp_orchestra_17bc9ad85b0f_${t}`), `mcp__orchestra__${t}`);
    assert.equal(toolIcon(`mcp_orchestra_17bc9ad85b0f_${t}`), '🎼');
    assert.equal(typeof ORCHESTRA_TOOL_TITLES[t], 'string');
}

// 2. Exact owner screenshot case: orchestra_tool_call wrapping restart_orchestra
chat.replaceChildren();
const screenshotInput = {
    arguments: {force: true, reason: 'fix 4de3cb714'},
    tool: 'restart_orchestra',
    toolSummary: 'Trigger immediate force restart for fix 4de3cb714',
};
const norm = normalizeToolCall('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', screenshotInput);
assert.equal(norm.name, 'mcp__orchestra__restart_orchestra');
assert.deepEqual(norm.input, {force: true, reason: 'fix 4de3cb714'});
assert.equal(norm.summary, 'Trigger immediate force restart for fix 4de3cb714');

const fullRestart = renderCard('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', screenshotInput, false, 'sc-1');
assert.equal(fullRestart.dataset.toolRawName, 'mcp__orchestra__restart_orchestra');
const fullHeader = fullRestart.children[0].textContent;
assert(fullHeader.includes('Restart Orchestra'), `header missing title: ${fullHeader}`);
assert(fullHeader.includes('Trigger immediate force restart for fix 4de3cb714'), `header missing summary: ${fullHeader}`);
assert(!fullHeader.includes('mcp_orchestra_'), `raw prefix leaked: ${fullHeader}`);
assert(!fullHeader.includes('orchestra_tool_call'), `wrapper name leaked: ${fullHeader}`);
const fieldsBox = fullRestart.querySelector('.orchestra-tool-fields');
assert(fieldsBox, 'expected visible Orchestra fields');
assert(fieldsBox.textContent.includes('Force') && fieldsBox.textContent.includes('true'));
assert(fieldsBox.textContent.includes('Reason') && fieldsBox.textContent.includes('fix 4de3cb714'));
assert(!fieldsBox.textContent.includes('arguments'), `nested arguments leaked: ${fieldsBox.textContent}`);
assert(!fieldsBox.textContent.includes('toolSummary'), `toolSummary leaked: ${fieldsBox.textContent}`);
assert(!fieldsBox.textContent.includes('restart_orchestra'), `wrapper tool field leaked: ${fieldsBox.textContent}`);
assert.equal(countOccurrences(fullRestart.textContent, 'Trigger immediate force restart for fix 4de3cb714'), 1);

// Compact view for same screenshot call
const compactRestart = renderCard('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', screenshotInput, true, 'sc-2');
assert.equal(compactRestart.dataset.toolRaw, 'mcp__orchestra__restart_orchestra');
assert(!compactRestart.textContent.includes('mcp_orchestra_'));
assert(!compactRestart.textContent.includes('orchestra_tool_call'));
assert(!compactRestart.textContent.includes('toolSummary'));
assert(compactRestart.textContent.includes('Restart Orchestra'));
assert.equal(countOccurrences(compactRestart.textContent, 'Trigger immediate force restart for fix 4de3cb714'), 1);

// ACP placeholder result for unwrapped orchestra_tool_call never renders red error
_renderFullToolResult('Run mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', null,
    {tool_use_id: 'sc-1', tool_is_error: false}, null, new Element('div'), d => chat.appendChild(d), false);
assert(!fullRestart.textContent.includes('❌'));
assert(fullRestart.textContent.includes('✅'));

// Zero-arg orchestra_tool_call and JSON-string arguments
const zeroArg = normalizeToolCall('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', {
    tool: 'test_lock_status', toolSummary: 'Check test lock',
});
assert.equal(zeroArg.name, 'mcp__orchestra__test_lock_status');
assert.deepEqual(zeroArg.input, {});
assert.equal(zeroArg.summary, 'Check test lock');

const strArg = normalizeToolCall('default_api:mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', {
    tool: 'stop_worker', arguments: '{"name":"w-1"}',
});
assert.equal(strArg.name, 'mcp__orchestra__stop_worker');
assert.deepEqual(strArg.input, {name: 'w-1'});

// Double-wrapped default_api:call_mcp_tool -> orchestra_tool_call -> restart_orchestra
const doubleWrapped = normalizeToolCall('default_api:call_mcp_tool', {
    ServerName: 'orchestra_17bc9ad85b0f',
    ToolName: 'orchestra_tool_call',
    Arguments: {tool: 'restart_orchestra', arguments: {force: false, reason: 'clean'}, toolSummary: 'Graceful restart'},
});
assert.equal(doubleWrapped.name, 'mcp__orchestra__restart_orchestra');
assert.deepEqual(doubleWrapped.input, {force: false, reason: 'clean'});
assert.equal(doubleWrapped.summary, 'Graceful restart');

// Malformed orchestra_tool_call stays safely visible without crashing
for (const bad of [{tool: ''}, {tool: 'restart_orchestra', arguments: [1, 2]}, {tool: 'orchestra_tool_call', arguments: {}}]) {
    assert.equal(normalizeToolCall('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', bad).name,
        'mcp__orchestra__orchestra_tool_call');
}

// 3. Deduplicating toolSummary and description in generic tools, Orchestra tools & compact view
chat.replaceChildren();
const genDup = renderCard('manage_task', {Action: 'list', toolSummary: 'List tasks', description: 'List tasks'}, false, 'dup-1');
assert.equal(countOccurrences(genDup.textContent, 'List tasks'), 1);
assert(!genDup.textContent.includes('toolSummary'));
assert(!genDup.textContent.includes('description'));
assert(genDup.textContent.includes('Action') && genDup.textContent.includes('list'));

const genDiff = renderCard('custom_tool', {name: 'alpha', toolSummary: 'Short title', description: 'Detailed explanation'}, false, 'dup-2');
assert.equal(countOccurrences(genDiff.textContent, 'Short title'), 1);
assert(genDiff.textContent.includes('Detailed explanation'));
assert(!genDiff.textContent.includes('toolSummary'));

const genSummaryOnly = renderCard('custom_tool', {toolSummary: 'Only summary'}, false, 'dup-3');
assert.equal(countOccurrences(genSummaryOnly.textContent, 'Only summary'), 1);
assert.equal(genSummaryOnly.querySelector('.tool-body'), null);

const compactGen = renderCard('manage_task', {Action: 'list', toolSummary: 'List tasks'}, true, 'dup-4');
assert.equal(countOccurrences(compactGen.textContent, 'List tasks'), 1);
assert(compactGen.querySelector('.compact-preview').textContent.includes('"Action":"list"'));

const directOrch = renderCard('mcp_orchestra_17bc9ad85b0f_set_timer', {
    body: 'Check deploy', delay_seconds: 60, toolSummary: 'Set deploy timer',
}, false, 'dup-5');
assert.equal(countOccurrences(directOrch.textContent, 'Set deploy timer'), 1);
assert(!directOrch.textContent.includes('toolSummary'));
assert(directOrch.textContent.includes('Check deploy'));

// Compact Orchestra card where reason matches toolSummary does not duplicate text
const compactSameReason = renderCard('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', {
    tool: 'restart_orchestra',
    arguments: {force: true, reason: 'Same summary'},
    toolSummary: 'Same summary',
}, true, 'dup-6');
assert.equal(countOccurrences(compactSameReason.textContent, 'Same summary'), 1);

// 4. Colon-prefixed default_api: tool call content + secondary render paths
chat.replaceChildren();
const defRead = renderCard('default_api:read_file', {Path: 'app/main.py', StartLine: 1, EndLine: 5}, false, 'def-1');
assert.equal(defRead.dataset.toolRawName, 'Read');
assert.equal(defRead.dataset.isRead, '1');
assert(defRead.textContent.includes('app/main.py'));

// Deferred get_worker_logs result extracts worker name through unwrapped call
const logsCard = renderCard('mcp_orchestra_17bc9ad85b0f_orchestra_tool_call', {
    tool: 'get_worker_logs', arguments: {name: 'worker-alpha', limit: 5},
}, false, 'logs-1');
_renderFullToolResult('🔧 step 1\n✅ step 2', null, {tool_use_id: 'logs-1'}, null, new Element('div'), d => chat.appendChild(d), false);
assert(logsCard.children[0].textContent.includes('worker-alpha'), `missing worker name: ${logsCard.children[0].textContent}`);

// Subagent live & settled logs strip raw prefixes and unwrap orchestra_tool_call
const saHost = new Element('div'); saHost.dataset.subagentId = 'sa-1';
const saBody = new Element('div'); saBody.className = 'sa-body'; saHost.appendChild(saBody);
chat.appendChild(saHost);
appendSubagentLog('sa-1', 'tool_input_stream', '{"to":"parent"}', {tool_name: 'mcp_orchestra_17bc9ad85b0f_send_message', item_id: 'i-1'});
assert(saBody.textContent.includes('send_message'));
assert(!saBody.textContent.includes('mcp_orchestra_'));
appendSubagentLog('sa-1', 'tool_use', 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call: {"tool":"restart_orchestra","arguments":{"force":true},"toolSummary":"Force restart"}', {item_id: 'i-1'});
assert(saBody.textContent.includes('restart_orchestra'));
assert(!saBody.textContent.includes('mcp_orchestra_'));
assert(!saBody.textContent.includes('orchestra_tool_call'));

// Subagent progress strips raw prefix from meta.tool
_renderSubagentLifecycleEntry('subagent_progress', 'id=sa-1 | tool=mcp_orchestra_17bc9ad85b0f_send_message | tokens=1200', null, {subagent_id: 'sa-1'}, chat, el => chat.appendChild(el));
assert(saHost.querySelector('.sa-progress').textContent.includes('using send_message'));
assert(!saHost.querySelector('.sa-progress').textContent.includes('mcp_orchestra_'));

// Compact event tool summary unwraps orchestra_tool_call and strips prefix
_renderCompactEvent('compact_event', JSON.stringify({
    action: 'tool', phase: 'draft', kind: 'tool_use', tool_use_id: 'c-1',
    tool_name: 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call',
    content: 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call: {"tool":"search_logs","arguments":{"query":"err"}}',
}), null, null, el => chat.appendChild(el), {event_id: 'cmp-1', id: 1}, chat);
const cmpCard = chat.querySelector('.compact-event-card');
const cmpSummaries = cmpCard.querySelectorAll('summary').map(el => el.textContent);
assert(cmpSummaries.some(text => text.includes('search_logs')), `missing search_logs summary: ${JSON.stringify(cmpSummaries)}`);
assert(cmpSummaries.every(text => !text.includes('mcp_orchestra_')), `raw prefix in summary: ${JSON.stringify(cmpSummaries)}`);

// Live streaming tool input card updates title for orchestra_tool_call once target tool arrives
liveRenderToolInput({tool_use_id: 'live-1', tool_name: 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call'}, '{"tool":"restart_orchestra","arguments":{"force":true}}', el => chat.appendChild(el));
const liveCard = chat.querySelector('[data-live-tool-input="live-1"]');
assert(liveCard.querySelector('.live-tool-input-head').textContent.includes('restart_orchestra'));
assert(!liveCard.querySelector('.live-tool-input-head').textContent.includes('mcp_orchestra_'));

// app.js & analytics.js helper checks
const appSource = fs.readFileSync(path.join(root, 'app/static/js/app.js'), 'utf8');
for (const fn of ['_notifyUserReason', '_callRowReason', '_subagentTitle', '_renderSubagentCard', '_renderTranscriptMsg', '_saCollapsible', '_subagentStatus', '_subagentDuration', '_meaningfulSummary', '_fmtDuration', '_fmtTokens']) {
    const re = new RegExp(`function ${fn}\\([\\s\\S]*?\\n\\}`, 'm');
    const m = appSource.match(re);
    if (m) vm.runInThisContext(m[0], {filename: `app.js:${fn}`});
}
assert.equal(_callRowReason({
    type: 'tool',
    content: 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call: {"tool":"notify_user","arguments":{"reason":"Need decision"}}',
}), 'Need decision');
assert.equal(_callRowReason({
    type: 'tool',
    content: 'default_api:mcp_orchestra_17bc9ad85b0f_notify_user: {"reason":"Direct ping"}',
}), 'Direct ping');
assert.equal(_subagentTitle({description: '', last_tool_name: 'mcp_orchestra_17bc9ad85b0f_send_message'}), 'send_message');
const transcriptHtml = _renderTranscriptMsg({
    type: 'assistant',
    content: [{
        type: 'tool_use',
        name: 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call',
        input: {tool: 'restart_orchestra', arguments: {force: true}},
    }],
});
assert(transcriptHtml.includes('restart_orchestra'));
assert(!transcriptHtml.includes('mcp_orchestra_'));
assert(!transcriptHtml.includes('orchestra_tool_call'));

console.log('PASS v1381_tools_ui');
"""


def test_v1381_tool_normalization_and_dedup_node():
    node = shutil.which("node")
    assert node, "Node is required for offline tool renderer checks"
    result = subprocess.run(
        [node, "-e", _NODE_HARNESS, str(ROOT)],
        text=True,
        capture_output=True,
        cwd=ROOT,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS v1381_tools_ui" in result.stdout


def test_v1381_tool_cards_in_browser_full_and_compact(dashboard_browser: Browser):
    for compact_mode in (False, True):
        page = _open_tool_correlation_page(dashboard_browser, compact_mode)
        page.evaluate("""() => {
            addChatEntry(
                'tool',
                'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call: ' + JSON.stringify({
                    arguments: {force: true, reason: 'fix 4de3cb714'},
                    tool: 'restart_orchestra',
                    toolSummary: 'Trigger immediate force restart for fix 4de3cb714',
                }),
                null, null, {id: 38101, tool_use_id: 'v1381-restart'},
            );
            addChatEntry(
                'tool_result',
                'Run mcp_orchestra_17bc9ad85b0f_orchestra_tool_call',
                null, null, {id: 38102, tool_use_id: 'v1381-restart', tool_is_error: 0},
            );
            addChatEntry(
                'tool',
                'default_api:mcp_orchestra_17bc9ad85b0f_a1b2c3d4_send_message: ' + JSON.stringify({
                    to: 'Orchestra-orchestrator',
                    message: 'Audit complete',
                    toolSummary: 'Report audit result',
                }),
                null, null, {id: 38103, tool_use_id: 'v1381-send'},
            );
            addChatEntry(
                'tool',
                'manage_task: ' + JSON.stringify({
                    Action: 'list',
                    toolSummary: 'List running tasks',
                    description: 'List running tasks',
                }),
                null, null, {id: 38104, tool_use_id: 'v1381-generic'},
            );
        }""")

        # V-1403: outgoing send_message stays directly visible outside collapsed noise groups
        send_card = page.locator('[data-tool-use-id="v1381-send"]')
        expect(send_card).to_be_visible()
        send_text = send_card.inner_text()
        assert "default_api:" not in send_text
        assert "mcp_orchestra_" not in send_text
        assert "Orchestra-orchestrator" in send_text

        # V-1403: ordinary tools collapse by default; expand activity groups & step rows to inspect full/compact cards
        for toggle in page.locator("#chat .t3-activity-toggle").all():
            toggle.click()
        for step_btn in page.locator("#chat .t3-step-header").all():
            step_btn.click()

        restart_card = page.locator('[data-tool-use-id="v1381-restart"]')
        expect(restart_card).to_be_visible()
        restart_text = restart_card.inner_text()
        assert "mcp_orchestra_" not in restart_text
        assert "orchestra_tool_call" not in restart_text
        assert "toolSummary" not in restart_text
        assert "Trigger immediate force restart for fix 4de3cb714" in restart_text
        assert restart_text.count("Trigger immediate force restart for fix 4de3cb714") == 1
        assert "❌" not in restart_text
        if not compact_mode:
            assert "fix 4de3cb714" in restart_text
            assert "true" in restart_text
            assert "arguments" not in restart_card.locator(".orchestra-tool-fields").inner_text()

        generic_card = page.locator('[data-tool-use-id="v1381-generic"]')
        expect(generic_card).to_be_visible()
        generic_text = generic_card.inner_text()
        assert generic_text.count("List running tasks") == 1
        assert "toolSummary" not in generic_text
        assert "description" not in generic_text
        page.close()
