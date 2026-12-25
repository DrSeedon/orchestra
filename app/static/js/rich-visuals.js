// Only assistant messages opt in. Markdown, including ordinary code fences,
// always passes through the chat renderer and its existing sanitizer.
(() => {
    const keys = new WeakMap();

    function engines(method, root) {
        for (const engine of [window.OrchestraCharts, window.OrchestraWidgets]) {
            if (typeof engine?.[method] === 'function') engine[method](root);
        }
    }
    window.disposeVisuals = root => engines('dispose', root);
    window.suspendVisuals = root => engines('suspend', root);
    window.rebindVisualObserver = root => engines('rebind', root);

    function metadata(info, kind) {
        const attrs = Object.create(null);
        for (const m of info.matchAll(/(?:^|[ \t])(\w+)=(?:"((?:[^"\\]|\\.)*)"|(-?\d+))(?=[ \t]|$)/g)) {
            attrs[m[1]] = m[2]?.replace(/\\(["\\])/g, '$1') ?? m[3];
        }
        const height = /^-?\d+$/.test(attrs.height) ? Number(attrs.height) : kind === 'chart' ? 340 : 400;
        return {
            kind, title: attrs.title || '', desc: attrs.desc || '',
            height: Math.max(80, Math.min(1200, height)),
            libs: kind === 'widget' && attrs.libs === 'echarts' ? 'echarts' : '',
        };
    }

    function collect(text, slots, live, truncated) {
        if (!/^ {0,3}(?:`{3,}|~{3,})[ \t]*(?:chart|echarts|widget|html-widget)\b/im.test(text)) {
            return {markdown: text, prose: text};
        }

        // Record offsets while lexing. Searching for token.raw in the original
        // text could pick an identical example inside a quote or a larger fence.
        const tokenizer = new marked.Tokenizer();
        tokenizer.fences = function(src) {
            const token = marked.Tokenizer.prototype.fences.call(this, src);
            if (token) token.offset = normalized.length - src.length;
            return token;
        };
        // Marked normalizes newlines. Keep the original bytes inside each body.
        const crlf = [];
        const normalized = text.replace(/\r\n?/g, (match, pos) => {
            if (match.length === 2) crlf.push(pos - crlf.length);
            return '\n';
        });
        let extra = 0;
        function original(pos) {
            while (crlf[extra] < pos) extra++;
            return pos + extra;
        }

        let cursor = 0, markdown = '', prose = '', nonce;
        for (const token of marked.lexer(normalized, {...marked.defaults, tokenizer})) {
            if (token.type !== 'code' || token.offset == null) continue;
            const open = /^ {0,3}(`{3,}|~{3,})[ \t]*(chart|echarts|widget|html-widget)(?=[ \t\n]|$)([^\n]*)/i.exec(token.raw);
            if (!open) continue;
            const kind = /widget$/i.test(open[2]) ? 'widget' : 'chart';
            const engine = kind === 'widget' ? window.OrchestraWidgets : window.OrchestraCharts;
            const close = /\n {0,3}(`{3,}|~{3,})[ \t]*\n?$/.exec(token.raw);
            const closed = close && close[1][0] === open[1][0] && close[1].length >= open[1].length;
            const start = original(token.offset);
            markdown += text.slice(cursor, start);
            prose += text.slice(cursor, start) + '\n';
            // Retain readable source for unavailable engines, truncated rows
            // and unfinished final answers. Skip these bodies in image discovery.
            if (truncated || typeof engine?.create !== 'function' || (!closed && !live)) {
                cursor = original(token.offset + token.raw.length);
                markdown += text.slice(start, cursor);
                continue;
            }
            const spec = metadata(open[3], kind);
            const pending = !closed || (kind === 'widget' && live);
            const body = token.offset + open[0].length + 1;
            const end = token.offset + (closed ? close.index : token.raw.length);
            spec.source = end > body ? text.slice(original(body), original(end)) : '';
            cursor = original(token.offset + token.raw.length);

            nonce ??= crypto.getRandomValues(new Uint32Array(4)).join('-');
            const id = nonce + ':' + slots.size;
            slots.set(id, {spec, engine, pending, closed});
            markdown += '<div data-viz-token="' + id + '"></div>\n\n';
        }
        const tail = text.slice(cursor);
        return {markdown: markdown + tail, prose: prose + tail};
    }

    function skeleton({spec, closed}) {
        const card = document.createElement('div');
        card.className = 'viz-card viz-skeleton';
        const head = document.createElement('div');
        head.className = 'viz-head';
        const title = document.createElement('span');
        title.className = 'viz-title';
        const chart = spec.kind === 'chart';
        title.textContent = spec.title || (chart ? T('Chart') : T('Widget'));
        head.append(title);
        if (spec.desc) {
            const desc = document.createElement('span');
            desc.className = 'viz-desc';
            desc.textContent = spec.desc;
            head.append(desc);
        }
        const stage = document.createElement('div');
        stage.className = 'viz-stage';
        stage.style.height = spec.height + 'px';
        const label = document.createElement('div');
        label.className = 'viz-placeholder viz-pending';
        const lines = spec.source ? spec.source.split('\n').length : 0;
        label.textContent = closed ? T('Waiting for message to finish…')
            : (chart ? T('Building chart…') : T('Building widget…')) + ' ' + T('{n} lines', {n: lines});
        stage.append(label);
        card.append(head, stage);
        return card;
    }

    function insertCards(el, body, slots) {
        const previous = new Map();
        for (const card of el.querySelectorAll('.viz-card')) {
            const key = keys.get(card);
            if (key) previous.set(key, card);
        }
        const counts = new Map();
        for (const slot of body.querySelectorAll('div[data-viz-token]')) {
            const id = slot.getAttribute('data-viz-token');
            const block = slots.get(id);
            if (!block) continue;
            slots.delete(id);
            if (block.pending) {
                slot.replaceWith(skeleton(block));
                continue;
            }
            const signature = JSON.stringify(block.spec);
            const occurrence = counts.get(signature) || 0;
            counts.set(signature, occurrence + 1);
            const key = occurrence + ':' + signature;
            let card = previous.get(key);
            if (!card) {
                try {
                    card = block.engine.create(block.spec);
                    keys.set(card, key);
                } catch {
                    const source = document.createElement('code');
                    source.textContent = block.spec.source;
                    card = document.createElement('pre');
                    card.append(source);
                }
            }
            // Move retained cards before disposing the remaining old subtree.
            slot.replaceWith(card);
        }
    }

    function highlightCode(el) {
        if (typeof window.hljs?.highlightElement !== 'function') return;
        for (const code of el.querySelectorAll('pre > code[class^="language-"]')) {
            if (code.childElementCount || code.closest('.viz-card') || code.dataset.highlighted) continue;
            const lang = code.classList[0].slice('language-'.length);
            if (hljs.getLanguage(lang)) hljs.highlightElement(code);
        }
    }

    window.setRichMarkdown = function(el, text, {live = false, allowVisuals = false, truncated = false} = {}) {
        const slots = new Map();
        const {markdown, prose} = allowVisuals ? collect(text, slots, live, truncated) : {markdown: text, prose: text};
        const math = allowVisuals && !truncated && typeof window.OrchestraMath?.prepare === 'function'
            ? window.OrchestraMath.prepare(markdown) : null;
        const html = renderRichMarkdown(math?.text ?? markdown, live);
        if (!slots.size && !math?.hydrate) {
            if (el.querySelector('.viz-card')) window.disposeVisuals(el);
            el.innerHTML = html;
        } else {
            const body = document.createElement('div');
            body.innerHTML = html;
            math?.hydrate?.(body);
            if (slots.size) insertCards(el, body, slots);
            if (el.querySelector('.viz-card')) window.disposeVisuals(el);
            el.replaceChildren(...body.childNodes);
            if (el.isConnected && el.querySelector('.viz-card')) window.rebindVisualObserver(el);
        }
        if (allowVisuals && !live && !truncated && /(?:```|~~~)/.test(text)) highlightCode(el);
        return prose;
    };
})();
