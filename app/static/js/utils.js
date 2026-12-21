/* utils.js — pure helpers, marked setup, autolink. Loaded before app.js. */

// Read the UI language at formatting time; standalone consumers default to English.
function orchLocale() {
    return typeof orchLang === 'function' && orchLang() === 'ru' ? 'ru-RU' : 'en-US';
}

function _runtimeStatusDetail(session) {
    const labels = {
        not_loaded: T('runtime not loaded'),
        hibernated: T('runtime hibernated'),
        detached: T('runtime detached'),
        attached: T('runtime connected; event reader not active'),
        listening: T('event reader active'),
        failed: T('runtime connection error'),
        writer_conflict: T('thread busy with another process'),
    };
    return [labels[session.runtime_connection], (typeof session.runtime_error === 'object' ? session.runtime_error?.message : session.runtime_error), session.lifecycle_status?.message,
        session.delivery_uncertain
            ? T('delivery not confirmed; restart this agent\'s CLI to free the queue (without resending)') : '',
        session.report_quota_hold ? _reportHoldLabel(session.report_quota_hold) : '']
        .filter(Boolean).join(' · ');
}

function _reportHoldLabel(hold) {
    return T('Report held by quota gate → {parent}', {parent: hold.parent_name});
}

// Client task/payment amounts use the configured billing currency; model costs are stored in USD.
const CUR = document.body.dataset.currency || '₽';
const MODEL_COST_CURRENCY = '$';
const $ = (s) => document.querySelector(s);
const taskNum = (par) => String(par || '').replace(/^[A-Z]+-/, '');

function _formatPercent(value, digits = 0) {
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(digits) : '—';
}


// === Кеш последнего успешного ответа (#197) ===
// Канал юзера теряет ~17% TLS-хендшейков. Провал в середине сессии переживают те панели,
// что держат данные в памяти, а вот ЗАГРУЗКА страницы не переживает ничего: память пуста,
// и первый же недошедший запрос даёт «нет данных» вместо интерфейса. Поэтому снимок
// последнего успеха живёт в localStorage — он и есть то, что рисуется, пока сеть молчит.
// Возраст снимка показывается всегда: тихо подсунуть вчерашние цифры хуже, чем не подсунуть.
const _SNAPSHOT_PREFIX = 'orchestra_snapshot:';
// Старше суток не показываем даже с меткой: за сутки меняется всё, включая состав агентов.
const _SNAPSHOT_MAX_AGE_MS = 86400000;

function snapshotSave(key, data) {
    try {
        localStorage.setItem(_SNAPSHOT_PREFIX + key, JSON.stringify({ts: Date.now(), data}));
    } catch (e) {
        // Переполнение квоты localStorage — не повод ронять обновление интерфейса,
        // но и молчать нельзя: кеш просто перестал бы работать без единого слова.
        console.warn(`snapshot ${key}: не сохранён — ${e.name}: ${e.message}`);
    }
}

// null = снимка нет или он протух. Иначе {data, ts, ageMs}.
function snapshotLoad(key) {
    let raw;
    try {
        raw = localStorage.getItem(_SNAPSHOT_PREFIX + key);
    } catch (e) {
        console.warn(`snapshot ${key}: не прочитан — ${e.name}: ${e.message}`);
        return null;
    }
    if (!raw) return null;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (e) {
        console.warn(`snapshot ${key}: битый JSON — ${e.name}`);
        return null;
    }
    const ts = Number(parsed?.ts);
    if (!ts || parsed?.data === undefined) return null;
    const ageMs = Date.now() - ts;
    if (ageMs < 0 || ageMs > _SNAPSHOT_MAX_AGE_MS) return null;
    return {data: parsed.data, ts, ageMs};
}

// "data from 14:32" — a timestamp, not relative age: user knows the hour,
// "5 minutes ago" must be kept in mind and recalculated.
function snapshotAgeLabel(ts) {
    const when = new Date(ts);
    const hh = String(when.getHours()).padStart(2, '0');
    const mm = String(when.getMinutes()).padStart(2, '0');
    return T('data from {hh}:{mm}', {hh, mm});
}

// One table owns provider labels, capacity routing and window shapes for every usage view.
// Ярлык окна берётся из его ДЛИТЕЛЬНОСТИ, а не из позиции в ответе провайдера:
// на free у Codex было одно окно в 30 дней, на Plus их два — 5 часов и неделя,
// и подпись «Основной» в обоих случаях не говорит читателю ничего (17.09.2026).
function windowLabel(windowMinutes) {
    if (windowMinutes === 300) return '5h';
    if (windowMinutes === 10080) return '7d';
    if (windowMinutes % 1440 === 0) return `${windowMinutes / 1440}d`;
    if (windowMinutes % 60 === 0) return `${windowMinutes / 60}h`;
    return `${windowMinutes}m`;
}

const _PROVIDER_META = {
    antigravity: {
        title: 'Antigravity', usageTitle: 'Antigravity',
        runtime: 'Gemini · workers', provider: 'google-antigravity', capacityKey: null,
        windowAccent: 'var(--provider-google-antigravity)',
        historyProviders: ['antigravity_gemini', 'antigravity_3p'],
        windows: () => [],
    },
    claude: {
        title: 'Claude Max', usageTitle: '☕ Claude Max', runtime: 'Opus · orchestrators',
        provider: 'anthropic', capacityKey: 'anthropic',
        windowAccent: 'var(--provider-anthropic-soft)',
        historyProviders: ['anthropic'],
        windows: c => [['5h', c.five_hour, 300], ['7d', c.seven_day, 10080]],
    },
    'isolated-claude': {
        title: 'Claude Team', usageTitle: 'Claude Team', compactTitle: 'Claude Team',
        runtime: 'Claude · isolated profile', provider: 'isolated-claude', capacityKey: null,
        windowAccent: 'var(--provider-isolated-claude-soft)',
        historyProviders: ['isolated_claude'],
        windows: c => [['5h', c.five_hour, 300], ['7d', c.seven_day, 10080]],
    },
    'isolated-codex': {
        title: 'Codex Team', usageTitle: 'Codex Team', compactTitle: 'Codex Team',
        runtime: 'Codex · isolated profile', provider: 'isolated-codex', capacityKey: null,
        windowAccent: 'var(--provider-isolated-codex-soft)',
        historyProviders: ['isolated_codex'],
        windows: c => [['5h', c.five_hour, 300], ['7d', c.seven_day, 10080]],
    },
    'isolated-antigravity': {
        title: 'Antigravity Team', usageTitle: 'Antigravity Team', compactTitle: 'Antigravity Team',
        runtime: 'Antigravity · isolated profile', provider: 'isolated-antigravity', capacityKey: null,
        windowAccent: 'var(--provider-isolated-antigravity-soft)',
        historyProviders: ['isolated_antigravity'],
        windows: c => [
            ...(c.five_hour ? [[windowLabel(c.five_hour.window_minutes || 300), c.five_hour, c.five_hour.window_minutes || 300]] : []),
            ...(c.seven_day ? [[windowLabel(c.seven_day.window_minutes || 10080), c.seven_day, c.seven_day.window_minutes || 10080]] : []),
            ...(c.third_party_five_hour ? [['3P 5h', c.third_party_five_hour, 300]] : []),
            ...(c.third_party_seven_day ? [['3P 7d', c.third_party_seven_day, 10080]] : []),
        ],
    },
    codex: {
        title: 'Codex Pro', usageTitle: '✦ Codex Pro', compactTitle: 'Codex',
        runtime: 'Sol · workers', provider: 'openai', capacityKey: 'codex',
        windowAccent: 'var(--provider-openai-soft)',
        historyProviders: ['codex', 'codex_spark'],
        windows: c => [c.primary, c.secondary].filter(Boolean).map(w => [windowLabel(w.window_minutes), w]),
    },
    grok: {
        title: 'Grok', usageTitle: '𝕏 Grok', compactTitle: 'Grok',
        runtime: 'Grok 4.5 · workers', provider: 'x-ai', capacityKey: 'grok',
        windowAccent: 'var(--ink-body)',
        historyProviders: ['grok'],
        windows: c => [['7d', c.primary]],
    },
    harness: {
        title: 'OpenRouter', usageTitle: 'OpenRouter',
        runtime: 'Own agent loop · free models', provider: 'openrouter', capacityKey: null,
        windowAccent: 'var(--provider-openrouter)',
        historyProviders: ['openrouter'],
        // Quota here is a REQUEST count per UTC day, not a rolling token window —
        // the openrouter bar in usage.js owns it (#368), so no window rows.
        windows: () => [],
    },
    hub: {
        title: 'Relay Hub', usageTitle: 'Relay Hub',
        runtime: 'Hub pool · workers', provider: 'hub', capacityKey: null,
        windowAccent: 'var(--provider-hub)',
        historyProviders: ['hub'],
        windows: () => [],
    },
    opencode: {
        title: 'OpenCode', usageTitle: 'OpenCode',
        runtime: 'OpenCode CLI', provider: 'opencode', capacityKey: null,
        windowAccent: 'var(--provider-opencode)',
        historyProviders: ['opencode'],
        windows: () => [],
    },
    unknown: {
        title: 'Unknown', usageTitle: 'Unknown runtime',
        runtime: 'Unclassified historical rows', provider: 'unknown', capacityKey: null,
        windowAccent: 'var(--provider-unknown)',
        historyProviders: ['unknown'],
        windows: () => [],
    },
};
const _PROVIDER_CAPACITY_KEY = Object.fromEntries(
    Object.entries(_PROVIDER_META).map(([id, meta]) => [id, meta.capacityKey])
);

function _escHtml(s) { return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
// DOM-based escaping is safer than regex — handles all edge cases without a lookup table
function escHtml(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML; }

// Claude injects XML-style tags (e.g. <thinking>) — strip them before markdown render to avoid display noise
function _stripXmlTags(text) {
    return text.replace(/<\/?[a-z][a-z0-9_-]*(?:\s[^>]*)?\s*>/gi, '');
}

// Форматируем ТЕКСТ файла, а не разобранный объект: JSON.parse превращает целые больше
// 2^53 в ближайший double (19-значный id показывался как ...200 вместо ...147), и значение,
// скопированное из окна просмотра, было неверным. Числа и строки переносятся посимвольно,
// добавляются только отступы — раскладка та же, что у JSON.stringify(x, null, 2).
function _prettyJsonText(raw) {
    let out = '', depth = 0, inStr = false;
    for (let i = 0; i < raw.length; i++) {
        const ch = raw[i];
        if (inStr) {
            out += ch;
            if (ch === '\\') out += raw[++i];
            else if (ch === '"') inStr = false;
            continue;
        }
        if (ch === '"') { inStr = true; out += ch; continue; }
        if (ch === ' ' || ch === '\n' || ch === '\r' || ch === '\t') continue;
        if (ch === '{' || ch === '[') {
            const close = ch === '{' ? '}' : ']';
            let j = i + 1;
            while (j < raw.length && ' \n\r\t'.includes(raw[j])) j++;
            if (raw[j] === close) { out += ch + close; i = j; continue; }
            out += ch + '\n' + '  '.repeat(++depth);
        } else if (ch === '}' || ch === ']') {
            out += '\n' + '  '.repeat(--depth) + ch;
        } else if (ch === ',') {
            out += ',\n' + '  '.repeat(depth);
        } else if (ch === ':') {
            out += ': ';
        } else {
            out += ch;
        }
    }
    return out;
}

marked.setOptions({ breaks: true, gfm: true });

function _escAttrValue(s) {
    return String(s)
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

function parseFileLineRange(spec) {
    if (!spec) return null;
    const m = /^#?L?(\d+)(?:-L?(\d+))?$/i.exec(String(spec).trim());
    if (!m) return null;
    const startLine = Number(m[1]);
    if (!Number.isInteger(startLine) || startLine < 1) return null;
    const rawEnd = m[2] ? Number(m[2]) : startLine;
    const endLine = Number.isInteger(rawEnd) && rawEnd >= startLine ? rawEnd : startLine;
    const linesLabel = endLine > startLine ? `L${startLine}-L${endLine}` : `L${startLine}`;
    return { startLine, endLine, linesLabel };
}

function parseFileUri(rawUri) {
    if (typeof rawUri !== 'string') return null;
    const trimmed = rawUri.trim();
    if (!/^file:\/\/\//i.test(trimmed)) return null;
    let rest = trimmed.replace(/^file:\/\//i, '');
    let startLine = null;
    let endLine = null;
    let linesLabel = '';
    const hashIdx = rest.indexOf('#');
    if (hashIdx >= 0) {
        const frag = rest.slice(hashIdx + 1);
        rest = rest.slice(0, hashIdx);
        const lineMatch = /^L(\d+)(?:-L?(\d+))?$/i.exec(frag);
        if (lineMatch) {
            const parsed = parseFileLineRange(frag);
            if (parsed) {
                startLine = parsed.startLine;
                endLine = parsed.endLine;
                linesLabel = parsed.linesLabel;
            }
        }
    }
    let decoded = rest;
    try {
        decoded = decodeURIComponent(rest);
    } catch {
        decoded = rest;
    }
    if (!decoded.startsWith('/') || decoded.length < 2) return null;
    if (/[\x00-\x1f\x7f]/.test(decoded)) return null;
    const title = linesLabel ? `${decoded} (${linesLabel})` : decoded;
    return { path: decoded, startLine, endLine, linesLabel, title };
}

function _labelMentionsLines(plainText, parsed) {
    if (!parsed || !parsed.linesLabel) return true;
    const t = String(plainText || '');
    const s = parsed.startLine;
    return new RegExp(`(?:#L|:L?|\\(\\s*L|\\bL)${s}(?:\\b|[-–])`, 'i').test(t);
}

function formatFileRefAnchorHtml(labelHtml, parsed, plainLabelText) {
    if (!parsed || !parsed.path) return labelHtml;
    const linesAttr = parsed.linesLabel ? ` data-file-lines="${_escAttrValue(parsed.linesLabel)}"` : '';
    const textForCheck = plainLabelText !== undefined
        ? plainLabelText
        : String(labelHtml || '').replace(/<[^>]*>/g, '');
    const linesSuffix = (parsed.linesLabel && !_labelMentionsLines(textForCheck, parsed))
        ? `<span class="file-ref-lines">${_escAttrValue(parsed.linesLabel)}</span>`
        : '';
    return `<a href="#" class="file-ref-link" data-file-path="${_escAttrValue(parsed.path)}"${linesAttr} title="${_escAttrValue(parsed.title)}">${labelHtml}${linesSuffix}</a>`;
}

// Convert file:/// anchors before DOMPurify strips the disallowed file: URI scheme,
// keeping full DOMPurify sanitization of all remaining attributes and children.
DOMPurify.addHook('beforeSanitizeAttributes', (node) => {
    if (!node || node.tagName !== 'A' || typeof node.getAttribute !== 'function') return;
    const rawHref = node.getAttribute('href');
    if (!rawHref || !/^file:\/\/\//i.test(rawHref.trim())) return;
    const parsed = parseFileUri(rawHref);
    if (!parsed) {
        node.removeAttribute('href');
        return;
    }
    node.setAttribute('href', '#');
    const existingClass = (node.getAttribute('class') || '').trim();
    const classes = existingClass ? existingClass.split(/\s+/) : [];
    if (!classes.includes('file-ref-link')) classes.push('file-ref-link');
    node.setAttribute('class', classes.join(' '));
    node.setAttribute('data-file-path', parsed.path);
    if (parsed.linesLabel) {
        node.setAttribute('data-file-lines', parsed.linesLabel);
    } else {
        node.removeAttribute('data-file-lines');
    }
    if (!node.getAttribute('title')) {
        node.setAttribute('title', parsed.title);
    }
    node.removeAttribute('target');
    node.removeAttribute('rel');
    if (parsed.linesLabel && node.ownerDocument && typeof node.querySelector === 'function'
        && !node.querySelector('.file-ref-lines')
        && !_labelMentionsLines(node.textContent || '', parsed)) {
        const badge = node.ownerDocument.createElement('span');
        badge.className = 'file-ref-lines';
        badge.textContent = parsed.linesLabel;
        node.appendChild(badge);
    }
});

// Remove structural tags DOMPurify would leave as text nodes — they'd break layout if injected via agent output
DOMPurify.addHook('uponSanitizeElement', (node) => {
    if (['STYLE', 'HTML', 'HEAD', 'BODY', 'META', 'LINK', 'TITLE', 'SCRIPT'].includes(node.tagName)) node.remove();
});

const _SAFE_IMG_SRC_RE = /^(?:\/(?:uploads|charts|api|static)\/|data:image\/(?:png|jpe?g|gif|webp|bmp);base64,)/i;
DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'IMG' && node.hasAttribute('src')) {
        const src = (node.getAttribute('src') || '').trim();
        if (!_SAFE_IMG_SRC_RE.test(src)) {
            node.removeAttribute('src');
        } else if (typeof _localImageRoute === 'function') {
            const route = _localImageRoute(src);
            if (route && _FILE_PREVIEW_IMAGE_RE.test(_localMediaPath(route))) {
                node.setAttribute('src', _imageCardUrl(src));
                node.setAttribute('loading', 'lazy');
                node.setAttribute('data-markdown-image-preview', '1');
            }
        }
    }
});

const _MARKDOWN_SANITIZE_OPTS = {
    ADD_TAGS: ['input'],
    ADD_ATTR: ['checked', 'disabled', 'type', 'loading', 'data-file-path', 'data-file-lines', 'target', 'rel'],
};

function _sanitizeHtmlForMarkdown(rawHtml) {
    if (typeof DOMPurify !== 'undefined' && typeof DOMPurify.sanitize === 'function') {
        return DOMPurify.sanitize(rawHtml, _MARKDOWN_SANITIZE_OPTS);
    }
    return rawHtml;
}

const _autolinkRe = /(?<!\w)((?:https?:\/\/|ftp:\/\/|file:\/\/\/)[^\s<>\]\)]+|(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?:\/[^\s<>\]\)]*)?)(?!\w)/gi;
// Sanitize before any DOM parsing, use an inert DOMParser document, and walk only text nodes.
function autolinkText(html) {
    const sanitized = _sanitizeHtmlForMarkdown(html);
    let container;
    if (typeof DOMParser === 'function') {
        const doc = new DOMParser().parseFromString(sanitized, 'text/html');
        container = doc?.body || null;
    }
    if (!container) {
        if (typeof DOMPurify !== 'undefined' && typeof DOMPurify.sanitize === 'function') {
            const frag = DOMPurify.sanitize(sanitized, {
                ..._MARKDOWN_SANITIZE_OPTS,
                RETURN_DOM_FRAGMENT: true,
            });
            container = document.createElement('div');
            if (frag) container.appendChild(frag);
        } else {
            return sanitized;
        }
    }
    const ownerDoc = container.ownerDocument || document;
    const walk = (node) => {
        if (node.nodeType === 3) {
            const t = node.textContent;
            if (!_autolinkRe.test(t)) return;
            // Reset lastIndex after test() — regex with /g retains state between calls
            _autolinkRe.lastIndex = 0;
            const frag = ownerDoc.createDocumentFragment();
            let last = 0, m;
            while ((m = _autolinkRe.exec(t)) !== null) {
                if (m.index > last) frag.appendChild(ownerDoc.createTextNode(t.slice(last, m.index)));
                const rawMatch = m[0];
                if (/^file:\/\/\//i.test(rawMatch)) {
                    let cleanMatch = rawMatch;
                    let trailing = '';
                    const punctM = /[.,;:!?'")\]}]+$/.exec(cleanMatch);
                    if (punctM) {
                        trailing = punctM[0];
                        cleanMatch = cleanMatch.slice(0, -trailing.length);
                    }
                    const parsed = parseFileUri(cleanMatch);
                    if (parsed) {
                        const a = ownerDoc.createElement('a');
                        a.setAttribute('href', '#');
                        a.setAttribute('class', 'file-ref-link');
                        a.setAttribute('data-file-path', parsed.path);
                        if (parsed.linesLabel) a.setAttribute('data-file-lines', parsed.linesLabel);
                        a.setAttribute('title', parsed.title);
                        a.textContent = parsed.path;
                        if (parsed.linesLabel) {
                            const badge = ownerDoc.createElement('span');
                            badge.className = 'file-ref-lines';
                            badge.textContent = parsed.linesLabel;
                            a.appendChild(badge);
                        }
                        frag.appendChild(a);
                        if (trailing) frag.appendChild(ownerDoc.createTextNode(trailing));
                    } else {
                        frag.appendChild(ownerDoc.createTextNode(rawMatch));
                    }
                } else {
                    const a = ownerDoc.createElement('a');
                    const href = rawMatch.match(/^https?:\/\/|^ftp:\/\//i) ? rawMatch : 'http://' + rawMatch;
                    a.href = href;
                    a.target = '_blank';
                    a.rel = 'noopener';
                    a.textContent = rawMatch;
                    frag.appendChild(a);
                }
                last = m.index + rawMatch.length;
            }
            if (last < t.length) frag.appendChild(ownerDoc.createTextNode(t.slice(last)));
            node.parentNode.replaceChild(frag, node);
        } else if (node.nodeType === 1 && !['A', 'PRE', 'CODE', 'SCRIPT', 'STYLE'].includes(node.tagName)) {
            [...node.childNodes].forEach(walk);
        }
    };
    [...container.childNodes].forEach(walk);
    return container.innerHTML;
}

const _origMarkedParse = marked.parse.bind(marked);
// Patch marked.parse to: (1) escape lone ~ so marked doesn't misinterpret as strikethrough,
// (2) sanitize HTML before parsing into an inert DOM fragment and autolinking bare URLs
marked.parse = (src, ...args) => {
    const escaped = src.replace(/(?<!\~)\~(?!\~)/g, '\\~');
    const html = _origMarkedParse(escaped, ...args);
    return autolinkText(_sanitizeHtmlForMarkdown(html));
};

// Global click handler: inline code in markdown acts as a copy button,
// but if the content looks like a URL it opens in a new tab instead
document.addEventListener('click', (e) => {
    if (e.target.closest('a')) return;
    const code = e.target.closest('.markdown-body code');
    if (!code || code.closest('pre')) return;
    const text = code.textContent.trim();
    if (/^(https?:\/\/|ftp:\/\/)/.test(text) || /^(\d{1,3}\.){3}\d{1,3}(:\d+)?(\/\S*)?$/.test(text)) {
        const url = /^https?:\/\/|^ftp:\/\//.test(text) ? text : 'http://' + text;
        window.open(url, '_blank', 'noopener');
        return;
    }
    navigator.clipboard.writeText(text).then(() => {
        code.classList.add('code-copied');
        const toast = document.createElement('div');
        toast.className = 'copy-toast';
        toast.textContent = `Copied: ${text.length > 50 ? text.slice(0, 50) + '…' : text}`;
        document.body.appendChild(toast);
        setTimeout(() => { code.classList.remove('code-copied'); toast.remove(); }, 1200);
    });
});
