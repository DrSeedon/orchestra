// The markdown renderer hands us finalized widget fences only. DOM attributes
// are never a source of executable content, including during chat restoration.
(() => {
    'use strict';

    const cards = new WeakMap();
    const running = new Set();
    const heights = new Map();
    const clamp = value => Math.max(80, Math.min(1200, Math.ceil(value)));
    const tr = text => typeof window.T === 'function' ? window.T(text) : text;
    // The dashboard's frame-src 'self' header must also constrain navigation
    // of this frame itself. The meta policy covers the frame's own resources.
    const policy = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        + "img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; "
        + "object-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none';";

    const THEME_TOKENS = [
        '--bg', '--surface', '--surface-2', '--surface-3',
        '--border', '--border-soft', '--border-strong',
        '--ink', '--ink-strong', '--ink-body', '--ink-soft', '--ink-faint', '--ink-muted', '--ink-dim',
        '--accent', '--accent-strong', '--accent-ink', '--accent-mute', '--accent-alt', '--accent-soft',
        '--ok', '--warn', '--danger', '--danger-ink', '--info',
        '--font-sans', '--font-mono',
        '--r-sm', '--r-md', '--r-lg', '--r-pill',
    ];

    const NAMED_LUMINANCE = {
        white: 1, snow: 0.99, ivory: 0.99, ghostwhite: 0.97, whitesmoke: 0.96,
        aliceblue: 0.96, beige: 0.94, linen: 0.96, seashell: 0.97, oldlace: 0.97,
        floralwhite: 0.99, honeydew: 0.97, mintcream: 0.99, azure: 0.98,
        lightgray: 0.83, lightgrey: 0.83, silver: 0.75, gainsboro: 0.86,
        black: 0, midnightblue: 0.14, navy: 0.04, darkslategray: 0.27, darkslategrey: 0.27,
        dimgray: 0.41, dimgrey: 0.41,
    };

    function parseColorLuminance(raw) {
        if (typeof raw !== 'string') return null;
        const value = raw.trim().toLowerCase();
        if (!value) return null;
        if (Object.prototype.hasOwnProperty.call(NAMED_LUMINANCE, value)) {
            return NAMED_LUMINANCE[value];
        }
        const hex = /^#([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/.exec(value);
        if (hex) {
            const digits = hex[1];
            const pair = digits.length <= 4
                ? i => parseInt(digits[i] + digits[i], 16)
                : i => parseInt(digits.slice(i * 2, i * 2 + 2), 16);
            return (0.2126 * pair(0) + 0.7152 * pair(1) + 0.0722 * pair(2)) / 255;
        }
        const rgb = /^rgba?\(\s*([0-9.]+%?)\s*[,\s]\s*([0-9.]+%?)\s*[,\s]\s*([0-9.]+%?)(?:\s*[,/]\s*[0-9.]+%?)?\s*\)$/.exec(value);
        if (rgb) {
            const channel = part => part.endsWith('%') ? parseFloat(part) * 2.55 : parseFloat(part);
            const r = channel(rgb[1]), g = channel(rgb[2]), b = channel(rgb[3]);
            if (Number.isFinite(r) && Number.isFinite(g) && Number.isFinite(b)) {
                return Math.max(0, Math.min(1, (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255));
            }
        }
        const hsl = /^hsla?\(\s*[-0-9.a-z]+\s*[,\s]\s*[0-9.]+%\s*[,\s]\s*([0-9.]+)%(?:\s*[,/]\s*[0-9.]+%?)?\s*\)$/.exec(value);
        if (hsl) {
            const lightness = parseFloat(hsl[1]);
            if (Number.isFinite(lightness)) return Math.max(0, Math.min(1, lightness / 100));
        }
        return null;
    }

    function resolveColorScheme(tokens, styles) {
        const declared = (styles?.colorScheme || '').trim().toLowerCase();
        if (declared === 'dark' || declared === 'only dark') return 'dark';
        if (declared === 'light' || declared === 'only light') return 'light';
        const bgLum = parseColorLuminance(tokens['--surface']) ?? parseColorLuminance(tokens['--bg']);
        if (bgLum !== null) return bgLum < 0.5 ? 'dark' : 'light';
        const inkLum = parseColorLuminance(tokens['--ink']);
        if (inkLum !== null) return inkLum >= 0.5 ? 'dark' : 'light';
        return 'dark';
    }

    function safeCssValue(value) {
        if (typeof value !== 'string') return '';
        const trimmed = value.trim();
        if (!trimmed || /[{};<>\\\x00-\x1f\x7f]|\/\*|\*\//.test(trimmed)) return '';
        return trimmed;
    }

    function rootThemeCss(tokens, colorScheme) {
        const scheme = colorScheme === 'light' ? 'light' : 'dark';
        const parts = [`color-scheme:${scheme}`, 'color:var(--ink)', 'background:var(--surface)'];
        for (const name of THEME_TOKENS) {
            const value = safeCssValue(tokens[name]);
            if (value) parts.push(`${name}:${value}`);
        }
        return `:root{${parts.join(';')}}`;
    }

    function theme(styles = getComputedStyle(document.documentElement)) {
        return Object.fromEntries(THEME_TOKENS.map(name => [name, styles.getPropertyValue(name).trim()]));
    }

    // Serialized into the first script in the opaque frame. Bind native methods
    // now, before either library or widget code shares this realm.
    function bootstrap(token, hostOrigin, tokens, colorScheme) {
        'use strict';
        const host = window.parent;
        const post = host.postMessage.bind(host);
        const RO = window.ResizeObserver;
        const docEl = document.documentElement;
        const select = document.querySelector.bind(document);
        const rect = Function.call.bind(Element.prototype.getBoundingClientRect);
        const scroll = Function.call.bind(Object.getOwnPropertyDescriptor(Element.prototype, 'scrollHeight').get);
        const hasOwn = Function.call.bind(Object.prototype.hasOwnProperty);
        const max = Math.max;
        const style = docEl.style;
        const set = style.setProperty.bind(style);
        const keys = Object.keys(tokens);
        document.currentScript.remove();

        function apply(values, scheme) {
            if (scheme === 'dark' || scheme === 'light') set('color-scheme', scheme);
            if (!values || typeof values !== 'object') return;
            for (let i = 0; i < keys.length; i++) {
                const key = keys[i];
                if (hasOwn(values, key) && typeof values[key] === 'string') set(key, values[key]);
            }
        }
        apply(tokens, colorScheme);
        window.addEventListener('message', event => {
            if (event.source === host && event.origin === hostOrigin && event.data?.type === 'orch:theme') {
                apply(event.data.tokens, event.data.colorScheme);
            }
        });

        function measure(interaction) {
            const body = select('body');
            if (!body) return;
            const height = max(rect(body).height, scroll(body), rect(docEl).height);
            post({type: 'orch:resize', token, height, interaction}, hostOrigin);
        }
        const observer = new RO(() => measure(false));
        const observe = observer.observe.bind(observer);
        function ready() {
            const body = select('body');
            if (!body) return;
            observe(body);
            if (docEl !== body) observe(docEl);
            measure(false);
        }
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', ready, {once: true, capture: true});
        } else {
            ready();
        }
        window.addEventListener('load', () => measure(false), {once: true});
        const input = event => {
            if (event.isTrusted) measure(true);
        };
        window.addEventListener('pointerdown', input, true);
        window.addEventListener('keydown', input, true);
    }

    let library;
    function loadECharts() {
        if (library) return library;
        const script = document.querySelector('script#rich-visuals[data-echarts-src]');
        const url = new URL(script?.dataset.echartsSrc, location.href);
        if (!(script instanceof HTMLScriptElement) || url.origin !== location.origin
            || url.pathname !== '/static/css/vendor/echarts.min.js' || url.username || url.password) {
            throw new Error('Missing local ECharts asset');
        }
        library = fetch(url, {mode: 'same-origin', redirect: 'error'}).then(response => {
            if (!response.ok) throw new Error('ECharts unavailable');
            return response.text();
        }).then(js => js.replace(/<\/script/gi, match => '<\\/' + match.slice(2)))
            .catch(error => {
                library = null;
                throw error;
            });
        return library;
    }

    function frameDocument(source, token, vendor) {
        const styles = getComputedStyle(document.documentElement);
        const tokens = theme(styles);
        const colorScheme = resolveColorScheme(tokens, styles);
        const args = JSON.stringify([token, location.origin, tokens, colorScheme]).replace(/</g, '\\u003c');
        return '<!doctype html><html><head>'
            + `<meta http-equiv="Content-Security-Policy" content="${policy}">`
            + `<script>(${bootstrap})(...${args})<\/script>`
            + '<style>'
            + rootThemeCss(tokens, colorScheme)
            + 'body{display:flow-root;margin:0;background:var(--surface);color:var(--ink);'
            + 'font:14px/1.5 var(--font-sans,system-ui);accent-color:var(--accent)}'
            + 'input,button,select,textarea{font:inherit;color:inherit}</style>'
            + (vendor ? `<script>${vendor}\n<\/script>` : '')
            + '</head><body>' + source + '</body></html>';
    }

    function touch(state) {
        running.delete(state);
        running.add(state);
    }

    function reserve(state) {
        const width = state.stage.clientWidth;
        if (!width || state.width === width) return;
        state.width = width;
        // Exact source identity avoids collisions. Bound retained history.
        state.key = width + ':' + state.source;
        const saved = heights.get(state.key);
        state.height = saved?.height ?? state.initial;
        state.growth = saved?.growth ?? 0;
        state.stage.style.height = state.height + 'px';
    }

    function remember(state) {
        heights.delete(state.key);
        heights.set(state.key, {height: state.height, growth: state.growth});
        if (heights.size > 64) heights.delete(heights.keys().next().value);
    }

    window.addEventListener('message', event => {
        if (!event.isTrusted || !event.source || event.origin !== 'null') return;
        const data = event.data;
        if (data?.type !== 'orch:resize' || !Number.isFinite(data.height)) return;
        for (const state of running) {
            if (event.source !== state.frame?.contentWindow || data.token !== state.token) continue;
            if (data.interaction === true) touch(state);
            if (state.stage.hidden || !state.card.isConnected || isFull(state)) return;
            reserve(state);
            if (data.interaction === true && state.growth) {
                state.growth = 0;
                remember(state);
            }
            const height = clamp(data.height);
            if (state.growth >= 8 || Math.abs(height - state.height) < 4) return;
            state.growth = height > state.height ? state.growth + 1 : 0;
            state.height = height;
            state.stage.style.height = height + 'px';
            remember(state);
            return;
        }
    });

    window.addEventListener('orchestra:theme-change', () => {
        const styles = getComputedStyle(document.documentElement);
        const tokens = theme(styles);
        const colorScheme = resolveColorScheme(tokens, styles);
        for (const state of running) {
            state.frame?.contentWindow?.postMessage({type: 'orch:theme', tokens, colorScheme}, '*');
        }
    });

    function unmount(state) {
        running.delete(state);
        state.ticket = null;
        state.token = null;
        state.frame?.remove();
        state.frame = null;
        state.stage.replaceChildren(state.run);
        state.stop.hidden = true;
    }

    async function mount(state) {
        if (!state.bound || !state.card.isConnected || state.stopped || state.stage.hidden || state.ticket) return;
        reserve(state);
        if (running.size >= 3) unmount(running.values().next().value);
        touch(state);
        // A shared fetch may finish after Stop, eviction, parking or Reset.
        const ticket = {};
        state.ticket = ticket;
        state.stop.hidden = false;
        state.error.hidden = true;
        state.stage.replaceChildren(element('div', 'viz-placeholder', tr('Building widget…')));
        try {
            const vendor = state.libs === 'echarts' ? await loadECharts() : '';
            if (ticket !== state.ticket) return;
            if (!state.card.isConnected) return unmount(state);
            const frame = element('iframe', 'viz-widget-frame');
            frame.title = state.title;
            frame.setAttribute('sandbox', 'allow-scripts');
            frame.referrerPolicy = 'no-referrer';
            frame.loading = 'lazy';
            frame.style.cssText = 'display:block;width:100%;height:100%;border:0';
            state.token = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
            frame.srcdoc = frameDocument(state.source, state.token, vendor);
            state.frame = frame;
            state.stage.replaceChildren(frame);
        } catch {
            if (ticket !== state.ticket) return;
            unmount(state);
            state.error.hidden = false;
            state.stopped = true;
            showCode(state, true);
        }
    }

    const observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
            const state = cards.get(entry.target);
            if (!state?.bound || !entry.isIntersecting) continue;
            if (state.ticket) touch(state);
            else mount(state);
        }
    }, {rootMargin: '600px 0px'});

    function showCode(state, visible) {
        state.stage.hidden = visible;
        state.pre.hidden = !visible;
        state.code.setAttribute('aria-pressed', visible);
        state.visual.setAttribute('aria-pressed', !visible);
        if (visible && !state.pre.firstChild) {
            const code = element('code', 'language-xml', state.source);
            state.pre.append(code);
            try { window.hljs?.highlightElement(code); } catch { code.textContent = state.source; }
        }
        if (!visible) mount(state);
    }

    function isFull(state) {
        return document.fullscreenElement === state.card || state.card.classList.contains('viz-fullscreen');
    }

    function syncFull(state) {
        state.full.textContent = tr(isFull(state) ? 'Exit fullscreen' : 'Fullscreen');
    }

    async function fullscreen(state) {
        if (document.fullscreenElement === state.card) {
            try { await document.exitFullscreen(); } catch { /* detached while exiting */ }
            syncFull(state);
            return;
        }
        if (state.card.classList.contains('viz-fullscreen')) {
            state.card.classList.remove('viz-fullscreen');
        } else {
            try {
                await state.card.requestFullscreen();
            } catch {
                if (state.bound) state.card.classList.add('viz-fullscreen');
            }
        }
        syncFull(state);
    }

    function element(tag, className, text) {
        const node = document.createElement(tag);
        node.className = className;
        if (text) node.textContent = text;
        return node;
    }

    function button(action, label, handler) {
        const node = element('button', '', tr(label));
        node.type = 'button';
        node.dataset.action = action;
        node.addEventListener('click', event => {
            event.stopPropagation();
            handler();
        });
        return node;
    }

    function create(spec) {
        const {source, libs} = spec;
        const title = spec.title || source.match(/<title>([^<]+)<\/title>/i)?.[1]?.trim() || tr('Widget');
        const desc = spec.desc || source.match(/<meta\s+name=["']description["']\s+content=(["'])(.*?)\1/i)?.[2];
        const card = element('section', 'viz-card viz-widget');
        const head = element('div', 'viz-head');
        const tools = element('div', 'viz-tools');
        const tabs = element('div', 'viz-tabs');
        const stage = element('div', 'viz-stage');
        const pre = element('pre', 'viz-source');
        const error = element('div', 'viz-error', tr('Widget unavailable'));
        error.hidden = true;
        error.setAttribute('role', 'alert');
        const initial = Number.isFinite(spec.height) ? clamp(spec.height) : 400;
        stage.style.height = initial + 'px';
        const state = {card, stage, source, libs, title, initial, pre, error};
        cards.set(card, state);

        function reset() {
            if (!state.bound) return;
            unmount(state);
            state.stopped = false;
            showCode(state, false);
        }
        state.run = button('run', 'Run', reset);
        state.run.className = 'viz-placeholder';
        state.stop = button('stop', 'Stop', () => {
            state.stopped = true;
            unmount(state);
        });
        state.stop.hidden = true;
        state.visual = button('visual', 'Visual', () => showCode(state, false));
        state.code = button('code', 'Code', () => showCode(state, true));
        state.full = button('fullscreen', 'Fullscreen', () => fullscreen(state));
        card.addEventListener('fullscreenchange', () => syncFull(state));
        card.addEventListener('keydown', event => {
            if (event.key === 'Escape' && card.classList.contains('viz-fullscreen')) fullscreen(state);
        });
        const copy = button('copy', 'Copy', async () => {
            try {
                if (typeof window._copyTextToClipboard === 'function') await window._copyTextToClipboard(source);
                else await navigator.clipboard.writeText(source);
                copy.textContent = tr('Copied');
                setTimeout(() => { copy.textContent = tr('Copy'); }, 1500);
            } catch {
                showCode(state, true);
                window.getSelection()?.selectAllChildren(pre);
            }
        });
        tabs.append(state.visual, state.code);
        tools.append(tabs, copy, state.full, state.stop, button('reset', 'Reset', reset));
        head.append(element('div', 'viz-title', title), tools);
        card.append(head);
        if (desc) card.append(element('div', 'viz-desc', desc));
        stage.append(element('div', 'viz-placeholder', tr('Building widget…')));
        card.append(error, stage, pre);
        showCode(state, false);
        return card;
    }

    function visit(root, callback) {
        if (cards.has(root)) callback(cards.get(root));
        for (const card of root.querySelectorAll('.viz-widget')) {
            if (cards.has(card)) callback(cards.get(card));
        }
    }

    function bind(state) {
        if (state.bound) return;
        state.bound = true;
        reserve(state);
        observer.observe(state.card);
    }

    function suspend(state) {
        state.bound = false;
        observer.unobserve(state.card);
        unmount(state);
        if (isFull(state)) fullscreen(state);
    }

    window.OrchestraWidgets = {
        create,
        rebind: root => visit(root, bind),
        suspend: root => visit(root, suspend),
        dispose: root => visit(root, state => {
            suspend(state);
            cards.delete(state.card);
        }),
    };
})();
