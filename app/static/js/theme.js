/* theme.js — дизайн-система в JS (V-876). Загружается до utils.js.
 *
 * Цвета здесь НЕ определяются: их единственный источник — токены в css/design-system.css.
 * Этот файл только отвечает «какой токен у этой модели / статуса / поставщика».
 * Для DOM отдаём `var(--token)` — браузер подставит значение сам; для canvas и
 * SVG-атрибутов, где var() не работает, — cssToken() с уже вычисленным значением.
 * Брендбук: docs/design-system.md.
 */

// Семейство модели по id, псевдониму или подписи: 'claude-opus-5-5[1m]', 'opus', 'Opus 5.5'.
// Spark раньше luna/sol: его id 'gpt-5.3-codex-spark' содержит «codex», а это псевдоним Sol.
const _MODEL_FAMILY_RULES = [
    ['spark', /spark/i],
    ['opus', /opus/i],
    ['sonnet', /sonnet/i],
    ['haiku', /haiku/i],
    ['fable', /fable|mythos/i],
    ['luna', /luna/i],
    ['astra', /astra/i],
    ['sol', /sol(?![a-z])|^codex$/i],
    ['grok', /grok/i],
    ['carbon', /carbon/i],
    ['hydrogen', /hydrogen/i],
    ['helium', /helium/i],
    ['argon', /argon/i],
];
// Каждый поставщик моделей обязан иметь токен --provider-<id> (tests/test_usage_analytics_frontend.py).
const _PROVIDER_COLORS = {
    anthropic: 'var(--provider-anthropic)', 'isolated-claude': 'var(--provider-isolated-claude)',
    'isolated-codex': 'var(--provider-isolated-codex)',
    'isolated-antigravity': 'var(--provider-isolated-antigravity)',
    openai: 'var(--provider-openai)', 'x-ai': 'var(--provider-x-ai)',
    openrouter: 'var(--provider-openrouter)', gigachat: 'var(--provider-gigachat)', deepseek: 'var(--provider-deepseek)',
    'google-antigravity': 'var(--provider-google-antigravity)',
    'gemini-web': 'var(--provider-gemini-web)',
    hub: 'var(--provider-hub)', opencode: 'var(--provider-opencode)', unknown: 'var(--provider-unknown)',
};

function modelFamily(id) {
    const text = String(id || '');
    for (const [family, rule] of _MODEL_FAMILY_RULES) {
        if (rule.test(text)) return family;
    }
    return null;
}

function _themeModelMeta(id) {
    return typeof _MODELS !== 'undefined' && Array.isArray(_MODELS) ? _MODELS.find(m => m.id === id) || null : null;
}

function providerColorVar(provider) {
    return _PROVIDER_COLORS[provider] || _PROVIDER_COLORS.unknown;
}

// Цвет модели для DOM: var(--model-<семейство>), иначе цвет её поставщика.
function modelColorVar(id, provider) {
    const meta = _themeModelMeta(id);
    const family = modelFamily(id) || modelFamily(meta?.label || meta?.name);
    return family ? `var(--model-${family})` : providerColorVar(provider || meta?.provider);
}

const _cssTokenCache = new Map();
// Вычисленное значение токена: '--model-opus' → '#fb923c'. Для canvas, Chart.js, SVG-атрибутов.
function cssToken(name, fallback = '') {
    if (!_cssTokenCache.has(name)) {
        const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
        if (!value) return fallback;  // стили ещё не загружены — не кешировать пустоту
        _cssTokenCache.set(name, value);
    }
    return _cssTokenCache.get(name);
}

function _resolveVar(value) {
    const match = /^var\((--[\w-]+)\)$/.exec(value);
    return match ? cssToken(match[1], '#94a3b8') : value;
}

// Вычисленный цвет модели — там, где var() не подставится (canvas, SVG-атрибуты).
function modelColor(id, provider) {
    return _resolveVar(modelColorVar(id, provider));
}

function providerColor(provider) {
    return _resolveVar(providerColorVar(provider));
}

// Подпись модели: label из /api/models, иначе id без служебных хвостов.
function modelShortLabel(id) {
    const meta = _themeModelMeta(id);
    return meta?.label || String(id || '').replace('claude-', '').replace('[1m]', '').replace('-1m', '') || '?';
}

// Бейдж модели — один компонент для списка агентов, «Инфо», чата и вкладок.
function modelBadge(id, {label, pill = false, className = ''} = {}) {
    const badge = document.createElement('span');
    badge.className = `ds-model${pill ? ' ds-pill' : ''}${className ? ' ' + className : ''}`;
    badge.style.setProperty('--ds-c', modelColorVar(id));
    badge.textContent = label || modelShortLabel(id);
    badge.title = id || '';
    badge.dataset.modelFamily = modelFamily(id) || 'other';
    badge.dataset.i18nSkip = '1';  // имя модели — данные, не надпись
    return badge;
}

// Hub workers are sessions whose model id starts with `hub-` (relay hub pool).
function isHubModel(id) {
    return typeof id === 'string' && id.startsWith('hub-');
}

function hubBadge() {
    const badge = document.createElement('span');
    badge.className = 'ds-model ds-pill';
    badge.style.setProperty('--ds-c', 'var(--provider-hub)');
    badge.textContent = 'Hub';
    badge.title = 'Relay Hub';
    badge.dataset.hubBadge = '1';
    badge.dataset.i18nSkip = '1';
    return badge;
}

function modelBadgeHtml(id, opts = {}) {
    return modelBadge(id, opts).outerHTML;
}

// Один словарь статусов на весь дашборд — бейджи списка, вкладки оркестраторов, «Инфо», чат.
// Иконка несёт состояние, цвет его дублирует (idle/waiting по одному оттенку не различить).
const _STATUS_ICON = {running: '⚡', idle: '☕️', waiting: '📆', broken: '⛔'};
// broken красный, а не серый: это не «нет данных», а «задачу слать бесполезно».
// error/stopped/starting/ready/quota приходят в сайдбаре, карточках и выводе инструментов.
const _STATUS_COLOR = Object.fromEntries(
    ['running', 'ready', 'idle', 'waiting', 'broken', 'error', 'stopped', 'starting', 'quota']
        .map(status => [status, `var(--status-${status === 'quota' ? 'waiting' : status})`]),
);
const _STATUS_BG = Object.fromEntries(
    ['running', 'ready', 'idle', 'waiting', 'broken', 'error', 'stopped', 'starting', 'quota']
        .map(status => [status, `var(--status-${status === 'quota' ? 'waiting' : status}-bg)`]),
);
// Геттеры: перевод берётся в момент показа, а theme.js может загрузиться раньше i18n.js.
const _STATUS_TITLE = {
    get running() { return T('running — agent is working on a task'); },
    get ready() { return T('ready — completed, unread'); },
    get waiting() { return T('waiting — agent is waiting for a background task or confirmation'); },
    get idle() { return T('idle — agent is free'); },
    get broken() { return T('broken — agent worktree does not exist: sending tasks is useless, needs respawn'); },
    get error() { return T('error'); },
    get stopped() { return T('stopped'); },
    get starting() { return T('starting'); },
    get quota() { return T('waiting — agent is waiting for a background task or confirmation'); },
};

function statusColor(status) {
    return _STATUS_COLOR[status] || _STATUS_COLOR.stopped;
}

// Custom 16x16 inline SVG status icons (T3 Code aesthetic — zero system emojis).
const _SVG_NS = 'http://www.w3.org/2000/svg';
const _STATUS_SVG_SHAPES = {
    running: [
        ['circle', {cx: '8', cy: '8', r: '5.5', opacity: '0.22'}],
        ['path', {d: 'M8 2.5A5.5 5.5 0 1 1 2.5 8'}],
    ],
    ready: [
        ['circle', {cx: '8', cy: '8', r: '5.75'}],
        ['path', {d: 'M5.4 8.15L7.15 9.9L10.75 6.25'}],
    ],
    waiting: [
        ['circle', {cx: '8', cy: '8', r: '5.75'}],
        ['path', {d: 'M8 4.8V8.15L10.25 9.45'}],
    ],
    idle: [
        ['circle', {cx: '8', cy: '8', r: '4.6', opacity: '0.52'}],
        ['circle', {cx: '8', cy: '8', r: '1.35', fill: 'currentColor', stroke: 'none', opacity: '0.72'}],
    ],
    broken: [
        ['path', {d: 'M8 2.55L13.85 12.85H2.15L8 2.55Z'}],
        ['path', {d: 'M8 6.3V9.1'}],
        ['circle', {cx: '8', cy: '11.1', r: '0.75', fill: 'currentColor', stroke: 'none'}],
    ],
    error: [
        ['circle', {cx: '8', cy: '8', r: '5.75'}],
        ['path', {d: 'M5.8 5.8L10.2 10.2M10.2 5.8L5.8 10.2'}],
    ],
    stopped: [
        ['circle', {cx: '8', cy: '8', r: '5.75'}],
        ['rect', {x: '5.9', y: '5.9', width: '4.2', height: '4.2', rx: '0.8', fill: 'currentColor', stroke: 'none'}],
    ],
    quota: [
        ['path', {d: 'M4.75 2.5H11.25M4.75 13.5H11.25'}],
        ['path', {d: 'M5.6 2.5C5.6 5.1 8 6.35 8 8C8 9.65 5.6 10.9 5.6 13.5'}],
        ['path', {d: 'M10.4 2.5C10.4 5.1 8 6.35 8 8C8 9.65 10.4 10.9 10.4 13.5'}],
    ],
    starting: [
        ['circle', {cx: '8', cy: '8', r: '5.5', 'stroke-dasharray': '3.1 2.8'}],
        ['circle', {cx: '8', cy: '8', r: '1.9', fill: 'currentColor', stroke: 'none'}],
    ],
};

function _normalizeStatusKey(status) {
    const key = String(status || 'idle').toLowerCase();
    return Object.hasOwn(_STATUS_SVG_SHAPES, key) ? key : 'stopped';
}

function statusIconElement(status, opts = {}) {
    const key = _normalizeStatusKey(status);
    const size = Number.isFinite(Number(opts.size)) ? Math.max(10, Math.min(32, Number(opts.size))) : 16;
    const extraClass = opts.className ? ` ${String(opts.className).replace(/[^\w\s-]/g, '').trim()}` : '';
    const svg = document.createElementNS(_SVG_NS, 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.65');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', `status-svg status-svg-${key}${extraClass}`);
    svg.dataset.statusIcon = key;
    for (const [tag, attrs] of _STATUS_SVG_SHAPES[key]) {
        const node = document.createElementNS(_SVG_NS, tag);
        for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
        svg.appendChild(node);
    }
    return svg;
}

function statusIconSvg(status, opts = {}) {
    const key = _normalizeStatusKey(status);
    const size = Number.isFinite(Number(opts.size)) ? Math.max(10, Math.min(32, Number(opts.size))) : 16;
    const extraClass = opts.className ? ` ${String(opts.className).replace(/[^\w\s-]/g, '').trim()}` : '';
    const body = _STATUS_SVG_SHAPES[key]
        .map(([tag, attrs]) => `<${tag} ${Object.entries(attrs).map(([k, v]) => `${k}="${v}"`).join(' ')}/>`)
        .join('');
    return `<svg viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="status-svg status-svg-${key}${extraClass}" data-status-icon="${key}">${body}</svg>`;
}

function setStatusBadgeContent(el, status, labelText = '', opts = {}) {
    if (!el) return;
    const size = opts.size ?? 14;
    const icon = statusIconElement(status, {size, className: opts.className || ''});
    if (labelText) {
        const span = document.createElement('span');
        span.className = 'ds-status-label';
        span.textContent = labelText;
        el.replaceChildren(icon, span);
    } else {
        el.replaceChildren(icon);
    }
}

// === Dashboard Theme (3 modes: winter-town default / winter-pines / classic) ===
const _THEME_STORAGE_KEY = 'orchestra_theme';
const _THEME_ORDER = ['winter-town', 'winter-pines', 'classic'];
const _VALID_THEMES = new Set(_THEME_ORDER);
const _THEME_LABELS = {
    'winter-town': 'Winter Town',
    'winter-pines': 'Winter Pines',
    classic: 'Classic',
};

function normalizeTheme(theme) {
    if (theme === 'winter') return 'winter-town';
    return _VALID_THEMES.has(theme) ? theme : 'winter-town';
}

function _themeIconSvg(theme) {
    const key = normalizeTheme(theme);
    if (key === 'winter-town') {
        return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="theme-svg"><path d="M8 1.8V14.2M2.6 4.9L13.4 11.1M13.4 4.9L2.6 11.1M6.4 3.2L8 4.8L9.6 3.2M6.4 12.8L8 11.2L9.6 12.8"/></svg>';
    }
    if (key === 'winter-pines') {
        return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="theme-svg"><path d="M8 2L4.2 7.2H6.5L3.4 11.5H12.6L9.5 7.2H11.8L8 2Z"/><path d="M8 11.5V14.2"/></svg>';
    }
    return '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="theme-svg"><path d="M12.6 10.2A5.2 5.2 0 0 1 5.8 3.4A5.4 5.4 0 1 0 12.6 10.2Z"/></svg>';
}

function getTheme() {
    const attr = document.documentElement?.dataset?.theme;
    if (attr === 'winter' || _VALID_THEMES.has(attr)) return normalizeTheme(attr);
    try {
        const saved = localStorage.getItem(_THEME_STORAGE_KEY);
        if (saved === 'winter' || _VALID_THEMES.has(saved)) return normalizeTheme(saved);
    } catch {}
    return 'winter-town';
}

function _syncThemeToggleButtons(theme = getTheme()) {
    const active = normalizeTheme(theme);
    const tr = typeof T === 'function' ? T : (s => s);
    const label = tr(_THEME_LABELS[active]);
    const tip = tr(`Switch theme: ${_THEME_LABELS[active]}`);

    const topBtn = document.getElementById('theme-toggle');
    if (topBtn) {
        topBtn.dataset.themeActive = active;
        topBtn.setAttribute('aria-pressed', String(active !== 'classic'));
        topBtn.title = tip;
        topBtn.setAttribute('aria-label', tip);
        topBtn.innerHTML = `${_themeIconSvg(active)}<span class="theme-toggle-label"></span>`;
        topBtn.querySelector('.theme-toggle-label').textContent = label;
    }

    const switcher = document.getElementById('theme-switcher');
    if (switcher) {
        switcher.querySelectorAll('button[data-theme-choice]').forEach(btn => {
            const choice = normalizeTheme(btn.dataset.themeChoice);
            const isSelected = choice === active;
            btn.classList.toggle('is-active', isSelected);
            btn.setAttribute('aria-pressed', String(isSelected));
            const text = tr(_THEME_LABELS[choice]);
            btn.title = text;
            btn.innerHTML = `${_themeIconSvg(choice)}<span></span>`;
            btn.querySelector('span').textContent = text;
        });
    }
}

function setTheme(theme, {persist = true} = {}) {
    const next = normalizeTheme(theme);
    if (document.documentElement) {
        document.documentElement.dataset.theme = next;
    }
    if (persist) {
        try { localStorage.setItem(_THEME_STORAGE_KEY, next); } catch {}
    }
    _cssTokenCache.clear();
    _syncThemeToggleButtons(next);
    if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
        window.dispatchEvent(new CustomEvent('orchestra:theme-change', {detail: {theme: next}}));
    }
    return next;
}

function toggleTheme() {
    const idx = _THEME_ORDER.indexOf(getTheme());
    return setTheme(_THEME_ORDER[(idx + 1) % _THEME_ORDER.length]);
}

function _initThemeUi() {
    const current = getTheme();
    if (document.documentElement) {
        document.documentElement.dataset.theme = current;
    }
    _syncThemeToggleButtons(current);
    const topBtn = document.getElementById('theme-toggle');
    if (topBtn && topBtn.dataset.themeBound !== '1') {
        topBtn.dataset.themeBound = '1';
        topBtn.addEventListener('click', () => toggleTheme());
    }
    const switcher = document.getElementById('theme-switcher');
    if (switcher && switcher.dataset.themeBound !== '1') {
        switcher.dataset.themeBound = '1';
        switcher.addEventListener('click', event => {
            const btn = event.target.closest('button[data-theme-choice]');
            if (!btn) return;
            event.stopPropagation();
            setTheme(btn.dataset.themeChoice);
        });
    }
}

if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', _initThemeUi);
    } else {
        _initThemeUi();
    }
}
