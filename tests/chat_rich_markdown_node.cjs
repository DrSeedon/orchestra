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
        ok: 'ok', green: 'ok', good: 'ok', success: 'ok', pass: 'ok',
        err: 'err', red: 'err', bad: 'err', fail: 'err', error: 'err', danger: 'err', crit: 'err',
        warn: 'warn', amber: 'warn', warning: 'warn', yellow: 'warn',
        info: 'info', blue: 'info',
        violet: 'violet', accent: 'violet', purple: 'violet',
        muted: 'muted', gray: 'muted', grey: 'muted',
        grad: 'grad',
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

test('muted callouts have a neutral card and preserve body and quote boundaries', () => {
    const html = render([
        '> [!MuTeD] 4. Example <literal> `🔧`',
        '> **Quoted** [Docs](https://example.test/)',
        '> > [!ViOlEt]',
        '> > Nested',
        '',
        'Outside',
    ].join('\r\n'));
    assert.match(html, /rich-callout rich-muted/);
    assert.match(html, /rich-callout-title.*4\. Example &lt;literal&gt; <code>🔧<\/code>/);
    assert.match(html, /<strong>Quoted<\/strong> <a href="https:\/\/example\.test\/">Docs<\/a>/);
    assert.match(html, /rich-callout rich-violet.*rich-callout-title.*Important/);
    assert.match(html, /<p>Nested<\/p>\n<\/div><\/div>\n<\/div><\/div>\n<p>Outside<\/p>/);
    assert.match(render('> [!muted]'), /rich-callout-title.*Muted/);
    assert.equal(render('> [!violet]'), render('> [!important]'));
});

test('muted and violet markers stay literal outside recognized quote headers', () => {
    for (const source of [
        'Inline [!muted] and `> [!violet]`',
        '> [!unknown] Title\n> [!muted] inside an existing quote',
        '> \\[!muted] Escaped',
        '\\> [!violet] Escaped quote',
        '> [!muted]tight',
        '> [!muted-extra] Unknown',
        '> `[!muted]`',
        '> ```md\n> > [!muted] Fenced\n> ```',
        '    > [!violet] Indented code',
    ]) {
        assert.equal(render(source), marked.parse(source), source);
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

    const mixedTitle = render('> [!info] Итог :ok[`PASS`] · :bar[64.5% | 7d] · `\\:warn[raw]` · `literal :warn[raw]` · \\:err[escaped]\n> Тело');
    assert.match(mixedTitle, /<span class="rich-badge rich-ok"><code>PASS<\/code><\/span>/);
    assert.match(mixedTitle, /<span class="rich-bar rich-warn"><progress max="100" value="64\.5" aria-hidden="true"><\/progress><span>64\.5% · 7d<\/span><\/span>/);
    assert.match(mixedTitle, /<code>\\:warn\[raw\]<\/code>/);
    assert.match(mixedTitle, /<code>literal :warn\[raw\]<\/code>/);
    assert.ok(mixedTitle.includes(':err[escaped]'), mixedTitle);
    assert.doesNotMatch(mixedTitle, /rich-badge rich-err/);

    const xssTitle = render('> [!warn] Статус :warn[<img src=x onerror=alert(1)>]\n> Тело');
    assert.doesNotMatch(xssTitle, /<img\b/);
    assert.match(xssTitle, /<span class="rich-badge rich-warn">&lt;img src=x onerror=alert\(1\)&gt;<\/span>/);
});

test('single backticked semantic badges and bars render everywhere without XSS', () => {
    assert.equal(render('`:info[3/4]`'), render(':info[3/4]'));
    assert.match(render('`:info[3/4]`'), /<span class="rich-badge rich-info">3\/4<\/span>/);

    const pair = render('`:violet[hubneon]` + `:violet[hubastra]`');
    assert.equal(pair, render(':violet[hubneon] + :violet[hubastra]'));
    assert.match(pair, /<span class="rich-badge rich-violet">hubneon<\/span> \+ <span class="rich-badge rich-violet">hubastra<\/span>/);

    const bar = render('`:bar[64.5% | 7d]`');
    assert.equal(bar, render(':bar[64.5% | 7d]'));
    assert.match(bar, /<span class="rich-bar rich-warn"><progress max="100" value="64\.5" aria-hidden="true"><\/progress><span>64\.5% · 7d<\/span><\/span>/);

    for (const [kind, tone] of Object.entries({
        ok: 'ok', green: 'ok', good: 'ok', success: 'ok', pass: 'ok',
        err: 'err', red: 'err', bad: 'err', fail: 'err', error: 'err', danger: 'err', crit: 'err',
        warn: 'warn', amber: 'warn', warning: 'warn', yellow: 'warn',
        info: 'info', blue: 'info',
        violet: 'violet', accent: 'violet', purple: 'violet',
        muted: 'muted', gray: 'muted', grey: 'muted',
        grad: 'grad',
    })) {
        const html = render(`\`:${kind}[42]\``);
        assert.equal(html, render(`:${kind}[42]`), kind);
        assert.ok(html.includes(`<span class="rich-badge rich-${tone}">42</span>`), html);
    }

    // Callout title, callout body, list items, and Markdown table cells.
    const composite = render([
        '> [!info] Воркер `:violet[hubneon]` · `:bar[64.5% | 7d]` · `:info[3/4]`',
        '> - Пара: `:violet[hubneon]` + `:violet[hubastra]`',
        '> - Прогресс: `:bar[64.5% | 7d]`',
        '>',
        '> | Model | Badge | Progress |',
        '> | --- | --- | --- |',
        '> | A | `:violet[hubneon]` | `:bar[64.5% \\| 7d]` |',
    ].join('\n'));
    assert.match(composite, /<div class="rich-callout-title"><span aria-hidden="true">ℹ<\/span> Воркер <span class="rich-badge rich-violet">hubneon<\/span> · <span class="rich-bar rich-warn"><progress max="100" value="64\.5" aria-hidden="true"><\/progress><span>64\.5% · 7d<\/span><\/span> · <span class="rich-badge rich-info">3\/4<\/span><\/div>/);
    assert.match(composite, /<li>Пара: <span class="rich-badge rich-violet">hubneon<\/span> \+ <span class="rich-badge rich-violet">hubastra<\/span><\/li>/);
    assert.match(composite, /<td><span class="rich-badge rich-violet">hubneon<\/span><\/td>/);
    assert.match(composite, /<td><span class="rich-bar rich-warn"><progress max="100" value="64\.5" aria-hidden="true"><\/progress><span>64\.5% · 7d<\/span><\/span><\/td>/);

    // Double-backtick span wrapping a badge with nested inline code, and nested code inside an outer badge.
    assert.match(render('`` :ok[`PASS`] ``'), /<span class="rich-badge rich-ok"><code>PASS<\/code><\/span>/);
    const nestedInOuter = render(':muted[см. `:warn[raw]` и `code`]');
    assert.match(nestedInOuter, /<span class="rich-badge rich-muted">см\. <code>:warn\[raw\]<\/code> и <code>code<\/code><\/span>/);
    assert.doesNotMatch(nestedInOuter, /rich-warn/);

    // XSS payloads inside backticked badges, bars, and callout titles stay safely escaped.
    const xss = '<img src=x onerror=alert(1)>';
    for (const sample of [
        `\`:ok[${xss}]\``,
        `\`:bar[5% | ${xss}]\``,
        `> [!warn] \`:warn[${xss}]\``,
    ]) {
        const html = render(sample);
        assert.doesNotMatch(html, /<img\b/);
        assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'), html);
    }
    const jsLink = render('`:ok[[click](javascript:alert(1))]`');
    assert.doesNotMatch(jsLink, /javascript:/i);
});

test('fenced, indented, mixed, escaped, multiline and incomplete backticked badges stay literal code', () => {
    for (const text of [
        '```\n:warn[raw]\n```',
        '```md\n`:info[3/4]`\n:warn[raw]\n```',
        '~~~md\n`:violet[hubneon]`\n:warn[raw]\n~~~',
        '    :warn[raw]\n    `:ok[PASS]`',
        '`literal :ok[PASS]`',
        '``:bar[64.5%] ` [!ok]``',
        '`\\:warn[raw]`',
        '\\:ok[escaped]',
        '`:ok[incomplete`',
        '`:ok[]`',
        '`:ok[   ]`',
        '`:ok[one] :warn[two]`',
        '`:bar[unknown]`',
        '`:ok[line1\nline2]`',
        '`` `:ok[PASS]` ``',
        '\\:bad[raw]',
        '`\\:bad[raw]`',
        '```\n:bad[raw]\n```',
        '```md\n`:bad[ACTIVE]`\n:fail[raw]\n```',
        '`status :bad[raw]`',
        '`:bad[a] :good[b]`',
        ':unknown[x]',
        '`:unknown[x]`',
    ]) {
        assert.equal(render(text), marked.parse(text), text);
        assert.doesNotMatch(render(text), /rich-badge|rich-bar/, text);
    }
});

test('GFM tables retain every column around semantic and literal inline markup', () => {
    const table = render([
        '| Metric | :info[Reading | live] | Tail |',
        '| :--- | :---: | ---: |',
        '| Bare | :bar[4.3% | 7d] | **first** |',
        '| Backticked | `:bar[4.3% | 7d]` | **second** |',
        '| Code label | :ok[`A | B`] | **third** |',
        '| Mixed code | `literal :ok[A | B]` | **fourth** |',
        String.raw`| Escaped marker | \:ok[A | B] | **fifth** |`,
        String.raw`| Escaped pipe | :bar[4.3% \| 7d] | **sixth** |`,
        '| Link label | :ok[[A | B](https://example.test/a_(b))] | **seventh** |',
        '| Invalid bar | :bar[invalid | label] | **eighth** |',
        '| Empty segment | :info[x || y] | **ninth** |',
        String.raw`| Double slash | :ok[A \\| B] | **tenth** |`,
        '',
        'After the table.',
    ].join('\n'));
    const bar = '<span class="rich-bar rich-ok"><progress max="100" value="4.3" aria-hidden="true"></progress><span>4.3% · 7d</span></span>';
    const body = table.match(/<tbody>([\s\S]+)<\/tbody>/)[1];
    const rows = [...body.matchAll(/<tr>([\s\S]*?)<\/tr>/g)].map(([, row]) => row);
    const cells = rows.map(row => [...row.matchAll(/<td align="(left|center|right)">(.*?)<\/td>/g)]);
    assert.match(table, /<th align="center"><span class="rich-badge rich-info">Reading \| live<\/span><\/th>/);
    assert.ok(cells.every(row => row.map(cell => cell[1]).join() === 'left,center,right'));
    assert.deepEqual(cells.map(row => row[1][2]), [
        bar, bar, '<span class="rich-badge rich-ok"><code>A | B</code></span>',
        '<code>literal :ok[A | B]</code>', ':ok[A | B]', bar,
        '<span class="rich-badge rich-ok"><a href="https://example.test/a_(b)" target="_blank" rel="noopener">A | B</a></span>',
        'invalid | label', '<span class="rich-badge rich-info">x || y</span>',
        String.raw`<span class="rich-badge rich-ok">A \\| B</span>`,
    ]);
    const tails = ['first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth'];
    assert.deepEqual(cells.map(row => row[2][2]), tails.map(tail => `<strong>${tail}</strong>`));
    assert.match(table, /<\/table>\n<p>After the table\.<\/p>/);
});

test('literal table markup keeps plain Markdown and respects block boundaries', () => {
    const table = [
        '| Item | :badge[A | B] | Tail |',
        '| --- | --- | --- |',
        '| Plain | :other-1[A | B] | [end](https://example.test/) |',
        '| Incomplete | :other[A | end |',
        '| Escaped | \\:badge[A | B] | `A \\| B` |',
    ].join('\n');
    const expectedInsideTable = table.replaceAll('A | B]', String.raw`A \| B]`);
    assert.equal(render(table), marked.parse(expectedInsideTable));
    const fence = `~~~md\n${table}\n~~~`;
    const paragraph = ':badge[A | B] and `:other[A | B]`';
    assert.equal(render(`${fence}\n\n${paragraph}`), marked.parse(`${fence}\n\n${paragraph}`));
    const ordinary = '| Item | Value | Tail |\n| --- | --- | --- |\n| A | `one | two` | Tail |';
    assert.ok(render(`:ok[Ready]\n\n${ordinary}`).endsWith(marked.parse(ordinary)));
});

test('empirical badge aliases render in tables, callout titles and backticks without leaking raw syntax', () => {
    const md = [
        '> [!warn] Статус :bad[ACTIVE — жжёт в минус] · `:warning[check]` · :good[OK]',
        '>',
        '> | Кампания | Статус | Заметка |',
        '> | --- | --- | --- |',
        '> | Direct | :bad[ACTIVE — жжёт в минус] | `:fail[CPA x3]` · :error[500] · :danger[stop] · :crit[P0] |',
        '> | Search | :good[ROAS 180%] | :success[live] · :pass[QA] · :warning[cap] · :yellow[slow] |',
        '> | Meta | :purple[test] | :gray[archived] · :grey[old] · `:bad[ACTIVE]` |',
    ].join('\n');
    const html = render(md);
    assert.match(html, /<div class="rich-callout-title">.*<span class="rich-badge rich-err">ACTIVE — жжёт в минус<\/span> · <span class="rich-badge rich-warn">check<\/span> · <span class="rich-badge rich-ok">OK<\/span><\/div>/);
    assert.match(html, /<td><span class="rich-badge rich-err">ACTIVE — жжёт в минус<\/span><\/td>/);
    assert.match(html, /<span class="rich-badge rich-err">CPA x3<\/span>/);
    assert.match(html, /<span class="rich-badge rich-err">500<\/span>/);
    assert.match(html, /<span class="rich-badge rich-err">stop<\/span>/);
    assert.match(html, /<span class="rich-badge rich-err">P0<\/span>/);
    assert.match(html, /<span class="rich-badge rich-ok">ROAS 180%<\/span>/);
    assert.match(html, /<span class="rich-badge rich-ok">live<\/span>/);
    assert.match(html, /<span class="rich-badge rich-ok">QA<\/span>/);
    assert.match(html, /<span class="rich-badge rich-warn">cap<\/span>/);
    assert.match(html, /<span class="rich-badge rich-warn">slow<\/span>/);
    assert.match(html, /<span class="rich-badge rich-violet">test<\/span>/);
    assert.match(html, /<span class="rich-badge rich-muted">archived<\/span>/);
    assert.match(html, /<span class="rich-badge rich-muted">old<\/span>/);
    assert.match(html, /<span class="rich-badge rich-err">ACTIVE<\/span>/);
    assert.doesNotMatch(html, /:(?:bad|fail|error|danger|crit|good|success|pass|warning|yellow|purple|gray|grey)\[/);
    // Unknown badge next to a real alias stays literal.
    const mixedUnknown = render(':bad[err] and :unknown[x] and \\:bad[raw]');
    assert.match(mixedUnknown, /<span class="rich-badge rich-err">err<\/span>/);
    assert.ok(mixedUnknown.includes(':unknown[x]'), mixedUnknown);
    assert.ok(mixedUnknown.includes(':bad[raw]'), mixedUnknown);
});

test('consecutive identical status badges coalesce into one row with ×N pill', () => {
    function makeEl(tag) {
        const el = {
            tagName: tag.toUpperCase(),
            className: '',
            textContent: '',
            dataset: {},
            style: { cssText: '' },
            children: [],
            parent: null,
            get lastElementChild() { return this.children[this.children.length - 1] || null; },
            get previousElementSibling() {
                if (!this.parent) return null;
                const i = this.parent.children.indexOf(this);
                return i > 0 ? this.parent.children[i - 1] : null;
            },
            appendChild(child) {
                child.parent = this;
                this.children.push(child);
                return child;
            },
            insertBefore(child, ref) {
                child.parent = this;
                const i = ref ? this.children.indexOf(ref) : -1;
                if (i >= 0) this.children.splice(i, 0, child);
                else this.children.push(child);
                return child;
            },
            querySelector(sel) {
                const cls = sel.startsWith('.') ? sel.slice(1) : '';
                return this.children.find(c => cls && c.className.split(/\s+/).includes(cls)) || null;
            },
        };
        return el;
    }

    const chat = makeEl('div');
    context.document.createElement = makeEl;
    context.document.getElementById = (id) => (id === 'chat' ? chat : null);
    context._formatChatTime = (d) => d.toISOString().slice(11, 19);
    context._parseRateLimitStatus = () => null;

    const appendInsert = (el) => chat.appendChild(el);
    for (let i = 0; i < 40; i++) {
        const ts = `2026-12-11T10:00:${String(i).padStart(2, '0')}Z`;
        assert.equal(context._renderStatusEntry('status', '⏹️ stopped (manual interrupt)', ts, null, appendInsert, {}, chat), true);
    }
    assert.equal(chat.children.length, 1);
    const firstBadge = chat.children[0];
    assert.equal(firstBadge.dataset.statusCount, '40');
    assert.equal(firstBadge.querySelector('.status-repeat-count').textContent, '×40');
    assert.equal(firstBadge.querySelector('.chat-time').textContent, '10:00:39');

    // A real message breaks the run; subsequent statuses form a new row.
    const msg = makeEl('div');
    msg.className = 'chat-bot';
    chat.appendChild(msg);
    assert.equal(context._renderStatusEntry('status', '⏹️ stopped (manual interrupt)', '2026-12-11T11:00:00Z', null, appendInsert, {}, chat), true);
    assert.equal(chat.children.length, 3);
    assert.equal(chat.children[2].dataset.statusCount, '1');
    assert.equal(chat.children[2].querySelector('.status-repeat-count'), null);

    // Prepending older identical statuses before `firstBadge` merges into `firstBadge` without overwriting its newer timestamp.
    const prependInsert = (el) => chat.insertBefore(el, firstBadge);
    for (let i = 0; i < 5; i++) {
        assert.equal(context._renderStatusEntry('status', '⏹️ stopped (manual interrupt)', `2026-12-11T09:00:0${i}Z`, firstBadge, prependInsert, {}, chat), true);
    }
    assert.equal(chat.children.length, 3);
    assert.equal(firstBadge.dataset.statusCount, '45');
    assert.equal(firstBadge.querySelector('.status-repeat-count').textContent, '×45');
    assert.equal(firstBadge.querySelector('.chat-time').textContent, '10:00:39');
});
