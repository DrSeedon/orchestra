"""Exercise the actual dashboard card renderers without a browser or server."""

import subprocess
from pathlib import Path

CARD_TESTS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

// Minimal DOM for the full tool call and result renderers. Chromium covers layout and navigation.
class Element {
    constructor(tag) {
        this.tagName = tag.toUpperCase();
        this.dataset = {};
        this.style = {};
        this.children = [];
        this.className = '';
        this.classList = {
            add: name => { this.className += ' ' + name; },
            remove: name => { this.className = this.className.split(' ').filter(c => c !== name).join(' '); },
            contains: name => this.className.split(' ').includes(name),
        };
    }
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
    append(...children) { children.forEach(child => this.appendChild(child)); }
    remove() { this.parentNode.children = this.parentNode.children.filter(child => child !== this); }
    addEventListener() {}
    querySelectorAll(selector) {
        const matches = el => selector.split(', ').some(s => s.startsWith('.')
            ? s.slice(1).split('.').every(cls => el.classList.contains(cls))
            : el.tagName === s.toUpperCase());
        return this.children.flatMap(el => [...(matches(el) ? [el] : []), ...el.querySelectorAll(selector)]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

const root = path.resolve(__dirname, '../app/static/js');
const source = name => fs.readFileSync(path.join(root, name), 'utf8');
const app = source('app.js');
function section(start, end) {
    const from = app.indexOf(start);
    const to = app.indexOf(end, from);
    assert.ok(from >= 0 && to > from, start);
    return app.slice(from, to);
}

function render(paths) {
    const card = new Element('div');
    const opened = [], downloaded = [];
    const document = {
        body: new Element('body'), addEventListener() {},
        createElement(tag) {
            const el = new Element(tag);
            if (tag === 'a') el.click = () => downloaded.push([el.href, el.download, el.target, el.rel]);
            return el;
        },
    };
    const ctx = vm.createContext({
        document, window: {open: (...args) => opened.push(args), location: new URL('https://dashboard.test/')},
        URL, card, $: () => document.body, NOTIFY_USER_TOOL: 'mcp__orchestra__notify_user',
        T: (s, args) => s.replace(/\{(\w+)\}/g, (_, key) => args[key]),
        DOMPurify: {sanitize: s => s}, _escHtml: text => text,
    });
    for (const name of ['tool-renderers.js', 'live-activity.js', 'chat.js']) {
        vm.runInContext(source(name), ctx, {filename: name});
    }
    // Load the app helpers without booting the dashboard pollers.
    vm.runInContext([
        section('const SEND_FILES_VISIBLE_LIMIT', 'const _chatDetailReads'),
        section('const _FILE_PREVIEW_RENDERER_RE', 'function _revokeFilePreviewBlobs'),
        section('function _isFilePreviewVideoPath', 'function _createFilePreviewVideo'),
        section('function isVideoMedia', 'function _imageScreenUrl'),
        section('function createMediaPreview', 'function _mobileCloseButton'),
    ].join('\n'), ctx);
    ctx._renderFullToolCall('mcp__orchestra__send_files: ' + JSON.stringify({paths, caption: 'Demo'}), {}, card);
    vm.runInContext('_t3ToolTargetOverride = card', ctx);
    return {
        card, opened, downloaded,
        result: (text, error = false) => ctx._renderFullToolResult(
            text, null, {tool_is_error: error}, null, new Element('div'), () => {}, false),
    };
}

const deck = '/project/.orchestra/private/demo/deck.html';
test('local actions work without a receipt and survive a failed delivery', () => {
    const {card, opened, downloaded, result} = render([deck]);
    const row = card.querySelector('.sf-file-item');
    const url = '/api/files/raw?path=' + encodeURIComponent(deck);
    assert.equal(row.querySelector('a').href, url);
    for (const receipt of [null, '{"ok":false}', '<tool_use_error>failed</tool_use_error>']) {
        if (receipt) result(receipt);
        const buttons = card.querySelector('.sf-file-item').querySelectorAll('button');
        assert.deepEqual(buttons.map(b => b.textContent), ['🔗 Open', '📥 Download']);
        buttons.forEach(b => b.onclick());
        assert.deepEqual(opened.pop(), [url, '_blank', 'noopener']);
        assert.deepEqual(downloaded.pop(), [url + '&download=1', 'deck.html', '_blank', 'noopener']);
    }
});

test('each album row keeps its own actions, previews and expansion across receipts', () => {
    const paths = [deck, ...['report.pdf', 'notes.docx', 'a + b&c#.csv', 'slide.png', 'track.mp3',
        'clip.mp4', 'data.bin', 'last.html'].map(name => '/tmp/demo/' + name)];
    const {card, opened, downloaded, result} = render(paths);
    const rows = card.querySelectorAll('.sf-file-item');
    assert.equal(rows.length, paths.length);
    for (const [i, row] of rows.entries()) {
        const buttons = row.querySelectorAll('button');
        const url = '/api/files/raw?path=' + encodeURIComponent(paths[i]);
        if (paths[i].endsWith('.bin')) {
            assert.equal(buttons.length, 1);
        } else {
            assert.equal(buttons.length, 2, paths[i]);
            buttons[0].onclick();
            assert.deepEqual(opened.pop(), [url, '_blank', 'noopener']);
        }
        buttons.at(-1).onclick();
        assert.deepEqual(downloaded.pop(), [url + '&download=1', path.basename(paths[i]), '_blank', 'noopener']);
    }
    assert.equal(rows.at(-1).style.display, 'none');
    card.querySelector('.sf-list-toggle').onclick();
    for (const state of ['QUEUED', 'SENT', 'DELIVERED']) {
        result('Files accepted; state=' + state + '; 9 files.');
        assert.equal(card.querySelectorAll('.sf-file-item').length, paths.length);
        assert.equal(card.querySelectorAll('.sf-file-item').at(-1).style.display, 'flex');
        assert.equal(card.querySelectorAll('.sf-actions').length, 1);
        assert.equal(card.querySelectorAll('.sf-thumb').length, 2);
    }
});
"""


def test_send_files_card_actions():
    subprocess.run(
        ["node", "-"],
        input=CARD_TESTS,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parent,
        check=True,
        timeout=15,
    )
