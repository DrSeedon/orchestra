// Protect TeX from Markdown, then typeset only this render's surviving text slots.
(() => {
    'use strict';

    const assets = new Map();
    let renderer;

    function loadAsset(url, style) {
        if (assets.has(url)) return assets.get(url);
        const pending = new Promise((resolve, reject) => {
            const node = document.createElement(style ? 'link' : 'script');
            if (style) {
                node.rel = 'stylesheet';
                node.href = url;
            } else {
                node.src = url;
            }
            node.onload = resolve;
            node.onerror = () => {
                node.remove();
                reject();
            };
            document.head.append(node);
        }).catch(error => {
            assets.delete(url);
            throw error;
        });
        assets.set(url, pending);
        return pending;
    }

    async function loadMath() {
        const config = document.querySelector('script#rich-visuals')?.dataset;
        if (!config) return;
        const js = new URL(config.katexSrc, location.href);
        const css = new URL(config.katexCss, location.href);
        if (js.origin !== location.origin || css.origin !== location.origin ||
            js.pathname !== '/static/css/vendor/katex.min.js' ||
            css.pathname !== '/static/css/vendor/katex.min.css') return;
        await Promise.all([loadAsset(js.href, false), loadAsset(css.href, true)]);
        if (typeof window.katex?.render === 'function') renderer = window.katex;
    }

    // Use a throwaway copy with opaque text in place of balanced formulas. Marked
    // can then identify code, HTML and link destinations without first consuming
    // TeX's underscores, asterisks, escapes, or table pipes as Markdown.
    function proseSlots(probe, pattern) {
        const allowed = new Set();
        const links = new Set();
        const voidTag = /^<(?:area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr)\b/i;
        // The dashboard also linkifies file URLs and bare IPs after parsing.
        for (const [url] of probe.matchAll(/(?:file:\/\/\/|(?:\d{1,3}\.){3}\d{1,3}\/)[^\s<>\])]+/gi)) {
            for (const [id] of url.matchAll(pattern)) links.add(id);
        }
        let depth = 0;
        marked.walkTokens(marked.lexer(probe), token => {
            if (token.type === 'image' || token.type === 'link') {
                // Marked also walks alt text and autolinks as text children.
                for (const [id] of token.raw.matchAll(pattern)) links.add(id);
            }
            if (token.type === 'html' && !token.block) {
                if (/^<\//.test(token.raw)) depth = Math.max(0, depth - 1);
                else if (/^<[a-z]/i.test(token.raw) && !/\/>$/.test(token.raw) && !voidTag.test(token.raw)) depth++;
            }
            if (!depth && token.type === 'text' && !token.tokens) {
                for (const [id] of token.raw.matchAll(pattern)) {
                    if (!links.has(id)) allowed.add(id);
                }
            }
        });
        return allowed;
    }

    function maskFormulas(text, nonce, slots) {
        // Consume escaped pairs first. Single dollars must hug their contents
        // and cannot close before a digit (e.g. "$5 и $10").
        const delimiters = /\\[\\$]|\$+|\\[()]/g;
        let open;
        let end = 0;
        let probe = '';
        for (const match of text.matchAll(delimiters)) {
            const [mark] = match;
            const i = match.index;
            if (mark === '\\$' || mark === '\\\\') continue;
            if (open && open.close === mark) {
                const tex = text.slice(open.start + open.mark.length, i);
                if (tex.length <= 4096 && tex.trim() &&
                    !/\x60|\n[ \t]*(?:\r?\n|~~~)|<\/?[a-z][^>]*>/i.test(tex) &&
                    (mark === '$$' || !/[\r\n]/.test(tex)) &&
                    (mark !== '$' || (!/\s$/.test(tex) && !/\d/.test(text[i + 1])))) {
                    const id = 'M' + nonce + 'Z' + slots.size + 'Z';
                    probe += text.slice(end, open.start) + id;
                    end = i + mark.length;
                    slots.set(id, {raw: text.slice(open.start, end), tex, displayMode: mark === '$$'});
                    open = null;
                    continue;
                }
            }
            open = null;
            if (mark === '$$' || mark === '\\(' || (mark === '$' && !/\s/.test(text[i + 1]))) {
                open = {mark, close: mark === '\\(' ? '\\)' : mark, start: i};
            }
        }
        return probe + text.slice(end);
    }

    function render(jobs) {
        if (!renderer) return;
        for (const {host, spec} of jobs) {
            try {
                renderer.render(spec.tex, host, {
                    displayMode: spec.displayMode, trust: false, throwOnError: true,
                    maxExpand: 200, maxSize: 20, macros: {},
                });
            } catch {
                host.textContent = spec.raw;
            }
        }
    }

    // Replace slots synchronously, while the sanitized staging tree still exists.
    // The core can move its children immediately, even while the assets load.
    function hydrate(root, nonce, pattern, slots, allowed) {
        const jobs = [];
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const nodes = [];
        while (walker.nextNode()) {
            if (walker.currentNode.data.includes(nonce)) nodes.push(walker.currentNode);
        }
        for (const node of nodes) {
            const parts = [];
            let start = 0;
            for (const match of node.data.matchAll(pattern)) {
                const [id] = match;
                const i = match.index;
                const spec = slots.get(id);
                parts.push(node.data.slice(start, i));
                if (allowed.delete(id) && !node.parentElement?.closest('pre,code,textarea,script,style')) {
                    const host = document.createElement('span');
                    if (spec.displayMode) host.className = 'viz-math-display';
                    host.textContent = spec.raw;
                    parts.push(host);
                    jobs.push({host, spec});
                } else {
                    parts.push(spec.raw);
                }
                start = i + id.length;
            }
            node.replaceWith(...parts, node.data.slice(start));
        }
        if (!jobs.length) return;
        if (renderer) render(jobs);
        else return loadMath().then(() => render(jobs), () => {});
    }

    function prepare(text) {
        if (!text.includes('$') && !text.includes('\\(')) return {text};
        if (!window.marked?.walkTokens || !window.crypto?.getRandomValues) return {text};
        const slots = new Map();
        const nonce = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, '0')).join('');
        const pattern = new RegExp('M' + nonce + 'Z[0-9]+Z', 'g');
        const probe = maskFormulas(text, nonce, slots);
        if (!slots.size) return {text};
        const allowed = proseSlots(probe, pattern);
        if (!allowed.size) return {text};
        const markdown = probe.replace(pattern, id => allowed.has(id) ? id : slots.get(id).raw);
        return {text: markdown, hydrate: root => hydrate(root, nonce, pattern, slots, allowed)};
    }

    window.OrchestraMath = {prepare};
})();
