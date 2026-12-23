const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const staticRoot = path.resolve(__dirname, '../app/static');
const marked = require(path.join(staticRoot, 'css/vendor/marked.min.js'));
marked.setOptions({breaks: true, gfm: true});

function pacedChat() {
    let now = 100;
    let nextFrame = null;
    const bubble = {innerHTML: '', querySelector: () => null, appendChild() {}};
    const context = vm.createContext({
        marked,
        DOMPurify: {sanitize: html => html},
        document: {body: {dataset: {}}, addEventListener() {}, createElement: () => ({})},
        window: {},
        performance: {now: () => now},
        requestAnimationFrame: frame => { nextFrame = frame; return 1; },
        $: () => ({scrollTo() {}}),
        _chatAtBottom: () => true,
        _escHtml: text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
        bubble,
    });
    for (const script of ['live-activity.js', 'chat.js']) {
        const filename = path.join(staticRoot, 'js', script);
        vm.runInContext(fs.readFileSync(filename, 'utf8'), context, {filename});
    }
    vm.runInContext('streamBubble = bubble', context);
    return {
        push(chunk) {
            context.chunk = chunk;
            // Queue exactly the text the live render tick receives from SSE.
            vm.runInContext(`
                streamPending += chunk;
                _streamPacer.push(streamContent.length + streamPending.length, performance.now());
                requestAnimationFrame(_streamRenderTick);
            `, context);
        },
        advance(ms) {
            for (let elapsed = 0; elapsed < ms && nextFrame; elapsed += 16) {
                now += 16;
                const frame = nextFrame;
                nextFrame = null;
                frame(now);
            }
            return bubble.innerHTML;
        },
        history: text => context.renderRichMarkdown(text),
    };
}

const first = 'Подробная проверка `raw` и `aggregate`';
const second = ', затем сверка `total` и `delta` завершена.';
const suffix = '\n\nКонтрольный итог сохранён.';
const finalLabel = 'Подробная проверка <code>raw</code> и <code>aggregate</code>, '
    + 'затем сверка <code>total</code> и <code>delta</code> завершена.';

for (const tone of ['muted', 'ok']) {
    const opener = `:${tone}[`;
    const expected = `<p><span class="rich-badge rich-${tone}">${finalLabel}</span></p>\n`
        + '<p>Контрольный итог сохранён.</p>\n';

    test(`a paced :${tone} badge keeps its code spans and suffix across a split before ]`, () => {
        const chat = pacedChat();
        chat.push(opener + first);
        const early = chat.advance(160);
        assert.match(early, /Подробная/);
        assert.doesNotMatch(early, /aggregate/);
        assert.doesNotMatch(early, /:(?:muted|ok)\[/);

        const afterSecondCodeSpan = chat.advance(1500);
        assert.match(afterSecondCodeSpan, /Подробная проверка <code>raw<\/code> и <code>aggregate<\/code>/);
        assert.doesNotMatch(afterSecondCodeSpan, /:(?:muted|ok)\[|завершена/);

        chat.push(second);
        assert.match(chat.advance(1500), /<code>delta<\/code> завершена\./);
        chat.push(']' + suffix);
        assert.equal(chat.advance(1500), expected);
    });

    test(`complete :${tone} history renders the whole label and following paragraph`, () => {
        assert.equal(pacedChat().history(opener + first + second + ']' + suffix), expected);
    });
}
