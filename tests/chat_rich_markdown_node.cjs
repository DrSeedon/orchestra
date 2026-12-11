const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const root = path.resolve(__dirname, '../app/static');
const marked = require(path.join(root, 'css/vendor/marked.min.js'));
marked.setOptions({breaks: true, gfm: true});
const sanitized = [];
const context = vm.createContext({
    marked,
    document: {body: {dataset: {}}, addEventListener() {}},
    window: {},
    LivePacer: class {},
    T: text => text,
    _escHtml: text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
    // Node has no DOM. Check that the generated HTML contains no active markup
    // from labels and that it always passes through the sanitizer.
    DOMPurify: {sanitize(html) {
        sanitized.push(html);
        return html;
    }},
});
vm.runInContext(fs.readFileSync(path.join(root, 'js/chat.js'), 'utf8'), context);

function render(text) {
    const calls = sanitized.length;
    const result = context.renderRichMarkdown(text);
    assert.equal(sanitized.length, calls + 1);
    assert.equal(result, sanitized.at(-1));
    return result;
}

test('semantic badges and aliases work within Markdown', () => {
    for (const [kind, tone] of Object.entries({
        ok: 'ok', green: 'ok', err: 'err', red: 'err', warn: 'warn', amber: 'warn',
        info: 'info', blue: 'info', violet: 'violet', accent: 'violet', muted: 'muted', grad: 'grad',
    })) {
        const html = render(`**Metric :${kind}[42]**`);
        assert.ok(html.includes(`<strong>Metric <span class="rich-badge rich-${tone}">42</span></strong>`), html);
    }
});

test('progress values clamp at both ends and use the exact color thresholds', () => {
    for (const [value, pct, tone] of [
        ['-4%', 0, 'ok'], ['59.9', 59.9, 'ok'], ['60%', 60, 'warn'],
        ['64.5% | 7d', 64.5, 'warn'], ['84.9', 84.9, 'warn'], ['85%', 85, 'err'],
        ['120', 100, 'err'],
    ]) {
        const html = render(`:bar[${value}]`);
        assert.ok(html.includes(`class="rich-bar rich-${tone}"`), html);
        assert.ok(html.includes(`<progress max="100" value="${pct}"`), html);
        assert.ok(html.includes(`<span>${pct}%${value.includes('|') ? ' · 7d' : ''}</span>`), html);
    }
    assert.equal(render(':bar[unknown]'), '<p>unknown</p>\n');
});

test('callout cards preserve nested lists, Markdown, code and reference links', () => {
    const html = render([
        '> [!oK] Итог проверки',
        '> - **Strong** :ok[PASS]',
        '>   > [!TIP]',
        '>   > [Docs][ref]',
        '>',
        '> ```js',
        '> :bar[5%]',
        '> ```',
        '',
        '[ref]: https://example.com/',
        '',
        'Outside',
    ].join('\n'));
    assert.match(html, /rich-callout rich-ok/);
    assert.match(html, /rich-callout-title.*Итог проверки/);
    assert.match(html, /<ul>[\s\S]*<strong>Strong<\/strong>.*rich-badge rich-ok/);
    assert.match(html, /rich-callout-title.*Tip/);
    assert.match(html, /<a href="https:\/\/example\.com\/">Docs<\/a>/);
    assert.match(html, /<pre><code class="language-js">:bar\[5%\]/);
    assert.match(html, /<\/div>\n<p>Outside<\/p>/);
    for (const [marker, tone] of Object.entries({
        err: 'err', warn: 'warn', info: 'info', NOTE: 'info',
        WARNING: 'warn', IMPORTANT: 'violet', CAUTION: 'err',
    })) {
        assert.match(render(`> [!${marker}]\n> Body`), new RegExp(`rich-callout rich-${tone}`));
    }
});

test('inline code, fenced code and unfinished streaming input stay intact', () => {
    for (const text of [
        '`literal :ok[PASS]` and ``:bar[64.5%] ` [!ok]``',
        '```md\n> [!ok]\n:warn[risk]\n```',
        '~~~md\n> [!err]\n:grad[half]',
        '- Example\n\n  ````md\n  ```\n  :grad[Milestone]\n  ````',
        '    > [!ok]\n    :ok[PASS]',
        '\\:ok[escaped]',
        'Streaming :ok[incomplete',
        'Streaming :bar[64.5% |',
        '> [!wa',
    ]) {
        assert.equal(render(text), marked.parse(text), text);
    }
    assert.match(render('Streaming :ok[complete]'), /rich-badge rich-ok/);
});

test('semantic labels, bar captions and callout titles escape HTML', () => {
    const payload = '<img src=x onerror=alert(1)>';
    for (const text of [`:ok[${payload}]`, `:grad[${payload}]`, `:bar[5% | ${payload}]`, `> [!ok] ${payload}`]) {
        const html = render(text);
        assert.doesNotMatch(html, /<img\b/);
        assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'), html);
    }
});

test('inline code spans work inside semantic badges without XSS', () => {
    const html = render(':muted[Дока `yookassa.ru` и `@yookassa_hack_dev_bot` с `<img src=x>`.]');
    assert.match(html, /<span class="rich-badge rich-muted">Дока <code>yookassa\.ru<\/code> и <code>@yookassa_hack_dev_bot<\/code> с <code>&lt;img src=x&gt;<\/code>\.<\/span>/);
    assert.doesNotMatch(html, /:muted\[/);
});

test('bold, italic and code render inside semantic badges and callout titles', () => {
    const html = render('> [!ok] **MVP собран и бьёт в `https://example.com`!**\n> :ok[**46/46 PASS** и `1548867` _ок_]');
    assert.match(html, /<div class="rich-callout-title">.*<strong>MVP собран и бьёт в <code>https:\/\/example\.com<\/code>!<\/strong>/);
    assert.match(html, /<span class="rich-badge rich-ok"><strong>46\/46 PASS<\/strong> и <code>1548867<\/code> <em>ок<\/em><\/span>/);
    assert.doesNotMatch(html, /\*\*46\/46|\*\*MVP/);
});

test('semantic badges and bars render inside callout titles, lists and tables without XSS', () => {
    const ownerRepro = '> [!warn] Заявление № `384989` (Seedon Orchestra) — статус :warn[**«Подготовка голосования»**]\n> - Пункт :ok[`code`] и :info[_text_]\n> | Поле | Статус |\n> | --- | --- |\n> | Голос | :warn[**«Подготовка голосования»**] |';
    const html = render(ownerRepro);
    assert.match(
        html,
        /<div class="rich-callout-title"><span aria-hidden="true">!<\/span> Заявление № <code>384989<\/code> \(Seedon Orchestra\) — статус <span class="rich-badge rich-warn"><strong>«Подготовка голосования»<\/strong><\/span><\/div>/,
    );
    assert.doesNotMatch(html, /:warn\[/);
    assert.match(html, /<span class="rich-badge rich-ok"><code>code<\/code><\/span>/);
    assert.match(html, /<span class="rich-badge rich-info"><em>text<\/em><\/span>/);
    assert.match(html, /<td><span class="rich-badge rich-warn"><strong>«Подготовка голосования»<\/strong><\/span><\/td>/);

    const mixedTitle = render('> [!info] Итог :ok[`PASS`] · :bar[64.5% | 7d] · `:warn[raw]` · \\:err[escaped]\n> Тело');
    assert.match(mixedTitle, /<span class="rich-badge rich-ok"><code>PASS<\/code><\/span>/);
    assert.match(mixedTitle, /<span class="rich-bar rich-warn"><progress max="100" value="64\.5" aria-hidden="true"><\/progress><span>64\.5% · 7d<\/span><\/span>/);
    assert.match(mixedTitle, /<code>:warn\[raw\]<\/code>/);
    assert.ok(mixedTitle.includes(':err[escaped]'), mixedTitle);
    assert.doesNotMatch(mixedTitle, /rich-badge rich-err/);

    const xssTitle = render('> [!warn] Статус :warn[<img src=x onerror=alert(1)>]\n> Тело');
    assert.doesNotMatch(xssTitle, /<img\b/);
    assert.match(xssTitle, /<span class="rich-badge rich-warn">&lt;img src=x onerror=alert\(1\)&gt;<\/span>/);
});
