// Cap DOM nodes to avoid memory growth during long agent sessions
// Потолок узлов в живой вкладке. 500 держалось «на глаз» и для чата оркестратора значит
// ≈109 000 px: замер 21.08 — 100 сообщений его журнала это 21 861 px, а за 12 часов
// набегает 554 строки, то есть вкладка упирается в потолок за полдня и дальше тормозит
// на каждом кадре. 200 узлов ≈ 44 000 px при той же странице входа в 100 сообщений;
// старшее уходит из DOM, но не из истории — оно возвращается кнопкой «загрузить ещё».
const MAX_CHAT_NODES = 200;
function fmtCost(v) {
    v = Number(v) || 0;
    const digits = v !== 0 && v < 0.01 ? 4 : 2;
    return MODEL_COST_CURRENCY + v.toLocaleString(orchLocale(), {minimumFractionDigits: digits, maximumFractionDigits: digits});
}
function _modelMeta(id) {
    return _MODELS.find(m => m.id === id) || null;
}
function _modelLabel(id) {
    const meta = _modelMeta(id);
    return meta?.label || id || '?';
}
// Цвет модели — из дизайн-системы (theme.js → токены design-system.css).
function _modelColor(id) {
    return modelColorVar(id);
}
let currentScope = null;
let selectedAgent = null;
let chatLogs = {};
let currentSessions = [];

function _newChatLogState() {
    return {
        lastId: 0,
        firstId: null,
        canLoadOlder: false,
        olderPageLoaded: false,
        unreadAfter: null,
        unreadGap: false,
    };
}
// One entry per optimistic bubble, including repeated messages with identical text.
const localMessages = new Set();
let refreshController = null;
let scrollAfterLoad = true;
// Следуем ли за новыми сообщениями. Правило как в мессенджерах: внизу — следуем,
// ушёл читать выше — не трогаем вообще. Снимается в обработчике scroll.
let _chatFollow = true;
let _replayingHistory = false;
let _chatTrimLimit = MAX_CHAT_NODES;
let drafts = {};

const _CHAT_BOTTOM_GAP = 80;
const _CHAT_READ_RECEIPTS_KEY = 'orchestraChatReadReceipts';
const _CHAT_READ_RECEIPTS_MAX = 250;
let _pendingChatRestore = null;
let _chatHasNewBelow = false;
let _chatReadCaptureRaf = null;
let _chatDocumentWasVisible = typeof document === 'undefined' || document.visibilityState === 'visible';
let _chatUserScrolledSinceLoad = false;

function _chatIsDocumentVisible() {
    return typeof document === 'undefined' || document.visibilityState === 'visible';
}

function _chatPositionKey(scope = currentScope, agent = selectedAgent) {
    return scope && agent ? `${scope}\u0000${agent}` : '';
}

function _chatNodeLogId(node) {
    const raw = node?.dataset?.chatLogId ?? node?.dataset?.logId;
    const id = Number(raw);
    return Number.isFinite(id) && id > 0 ? id : null;
}

// Чтение scrollHeight/scrollTop/clientHeight заставляет браузер посчитать раскладку
// СИНХРОННО. На вставке сообщений это делалось на каждый узел (замер аудита: 6.9 мс на
// узел, 405 мс на пачку). В пределах одного кадра ответ измениться не может — юзер за
// кадр никуда не уехал, — поэтому меряем один раз и переиспользуем. Кеш живёт до конца
// кадра и сбрасывается любым скроллом: только он двигает положение по-настоящему.
let _atBottomCache = null;
function _chatAtBottom(chat = $('#chat')) {
    if (_atBottomCache !== null) return _atBottomCache;
    _atBottomCache = !chat || chat.scrollHeight - chat.scrollTop - chat.clientHeight < _CHAT_BOTTOM_GAP;
    requestAnimationFrame(() => { _atBottomCache = null; });
    return _atBottomCache;
}

function _chatReadReceipts() {
    const merged = {};
    try {
        const legacyRaw = typeof sessionStorage !== 'undefined'
            ? sessionStorage.getItem(_CHAT_READ_RECEIPTS_KEY)
            : null;
        if (legacyRaw) {
            const legacy = JSON.parse(legacyRaw);
            if (legacy && typeof legacy === 'object' && !Array.isArray(legacy)) {
                for (const [k, v] of Object.entries(legacy)) {
                    const id = Number(v);
                    if (k && Number.isFinite(id) && id > 0) merged[k] = id;
                }
            }
        }
    } catch {}
    try {
        const raw = typeof localStorage !== 'undefined'
            ? localStorage.getItem(_CHAT_READ_RECEIPTS_KEY)
            : null;
        if (raw) {
            const parsed = JSON.parse(raw);
            if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                for (const [k, v] of Object.entries(parsed)) {
                    const id = Number(v);
                    if (k && Number.isFinite(id) && id > 0) {
                        merged[k] = Math.max(Number(merged[k]) || 0, id);
                    }
                }
            }
        }
    } catch (e) {
        console.warn('Chat read receipts unavailable:', e.name, e.message);
    }
    return merged;
}

function _chatReadReceipt(key) {
    if (!key) return null;
    const id = Number(_chatReadReceipts()[key]);
    return Number.isFinite(id) && id > 0 ? id : null;
}

function _saveChatReadReceipt(key, id) {
    const numId = Number(id);
    if (!key || !Number.isFinite(numId) || numId <= 0) return;
    try {
        const receipts = _chatReadReceipts();
        if (Number(receipts[key]) >= numId) return;
        // Bounded LRU map in localStorage (0 IndexedDB history mirrors).
        delete receipts[key];
        receipts[key] = numId;
        const keys = Object.keys(receipts);
        if (keys.length > _CHAT_READ_RECEIPTS_MAX) {
            for (const oldKey of keys.slice(0, keys.length - _CHAT_READ_RECEIPTS_MAX)) {
                delete receipts[oldKey];
            }
        }
        if (typeof localStorage !== 'undefined') {
            localStorage.setItem(_CHAT_READ_RECEIPTS_KEY, JSON.stringify(receipts));
        }
    } catch (e) {
        console.warn('Chat read receipt save failed:', e.name, e.message);
    }
}

function _stampChatLogNode(node, payload) {
    const id = Number(payload?.id);
    if (!node || !Number.isFinite(id)) return;
    node.dataset.chatLogId = String(Math.max(id, Number(node.dataset.chatLogId) || 0));
    if (_TG_READ_ACK_ENABLED && Number.isSafeInteger(id) && id > 0) {
        const reply = _isVisibleReplyLogRow(payload);
        if ((reply || payload.type === 'user_message') && id > (Number(node.dataset.tgReadLogId) || 0)) {
            node.dataset.tgReadLogId = String(id);
            node.dataset.tgReadReply = reply ? '1' : '0';
        }
    }
}

// Обрезанное сообщение не должно выглядеть законченным. Маркер вешается в _insert —
// единственной воронке, через которую узлы попадают в чат, поэтому он один на все ветки
// отрисовки (текст, инструмент, картинка).
function _fmtKb(bytes) {
    return bytes >= 1048576 ? T('{value} MB', {value: (bytes / 1048576).toFixed(1)}) : T('{value} KB', {value: Math.round(bytes / 1024)});
}

function _toolResultImageSrc(content) {
    const data = content.match(/['"]?data['"]?\s*[:=]\s*['"]([A-Za-z0-9+/=\s]{100,})['"]/);
    if (!data) return '';
    const media = content.match(/['"]?media_type['"]?\s*[:=]\s*['"]([^'"]+)['"]/);
    return `data:${media?.[1] || 'image/png'};base64,${data[1].replace(/\s/g, '')}`;
}

function _loadImageSrc(img, src) {
    if (!src) return Promise.resolve(false);
    return new Promise(resolve => {
        const done = ok => {
            img.onload = null;
            img.onerror = null;
            resolve(ok);
        };
        img.onload = () => done(true);
        img.onerror = () => done(false);
        img.src = src;
    });
}

async function _restoreToolResultImage(img, payload) {
    if (!payload?.id) return false;
    try {
        const full = await api(`/api/logs/${payload.id}`);
        const src = _toolResultImageSrc(full.content || '');
        return _loadImageSrc(img, src);
    } catch (e) {
        console.warn(`Image result ${payload.id} unavailable: ${e.name}: ${e.message}`);
        return false;
    }
}

async function _loadToolResultImage(img, origPath, inlineSrc, payload) {
    if (origPath) {
        if (await _loadImageSrc(img, _imageCardUrl(_sendFileRawUrl(origPath)))) return true;
    }
    if (await _loadImageSrc(img, inlineSrc)) return true;
    return _restoreToolResultImage(img, payload);
}

const SEND_FILES_VISIBLE_LIMIT = 8;

function _sendFileName(path) {
    return String(path || '').split('/').pop() || '?';
}

function _sendFileRawUrl(path, download = false) {
    return `/api/files/raw?path=${encodeURIComponent(path)}${download ? '&download=1' : ''}`;
}

// Форматы, которые браузер ОТКРЫВАЕТ, а не предлагает сохранить. Картинки сюда не входят:
// у них уже есть превью и лайтбокс по клику, вторая кнопка была бы дублем.
const _SEND_FILE_OPENABLE = /\.(html?|pdf|txt|md|json|csv|log|xml|ya?ml)$/i;
// The file viewer has no lightbox, so there media also gets the new-tab button.
const _FILE_MEDIA_OPENABLE = /\.(png|jpe?g|gif|webp|bmp|ico|svg|mp4|webm|mov|m4v|mp3|ogg|oga|wav|m4a|opus|flac)$/i;
// Code, config, markup, and structured text formats rendered inside #file-preview-modal.
const _SEND_FILE_TEXT_PREVIEWABLE = /\.(?:markdown|tsv|jsonl|ndjson|toml|ini|cfg|conf|rels|properties|rst|tex|py|pyi|js|mjs|cjs|ts|tsx|jsx|css|scss|less|sh|bash|zsh|fish|sql|cs|cpp|cc|cxx|c|h|hpp|hh|go|rs|java|kt|kts|swift|rb|php|r|lua|ps1|bat|cmd|dockerfile|makefile|cmake|gradle|tf|tfvars|hcl|proto|graphql|gql|diff|patch|vue|svelte|astro|dart|scala|ex|exs|erl|zig|nim|pl|pm|jl|sol|glsl|hlsl|wgsl|shader|plist|service|timer|socket|gitignore|dockerignore|editorconfig)$/i;
const _SEND_FILE_SPECIAL_TEXT_NAME = /^(?:Dockerfile(?:\.[^/]+)?|Makefile|GNUmakefile|Procfile|Jenkinsfile|Vagrantfile|README|LICENSE|CHANGELOG|\.env\.(?:example|sample|template)|\.gitignore|\.dockerignore|\.editorconfig)$/i;

function _isSendFilePreviewable(filePath) {
    const p = String(filePath || '').trim();
    if (!p) return false;
    if (_SEND_FILE_OPENABLE.test(p) || _FILE_MEDIA_OPENABLE.test(p)) return true;
    if (typeof _FILE_PREVIEW_RENDERER_RE !== 'undefined' && _FILE_PREVIEW_RENDERER_RE.test(p)) return true;
    if (_SEND_FILE_TEXT_PREVIEWABLE.test(p)) return true;
    return _SEND_FILE_SPECIAL_TEXT_NAME.test(_sendFileName(p));
}

function _openSendFilePreview(filePath, sourceEl) {
    if (!filePath) return;
    if (typeof openFilePreview === 'function') {
        openFilePreview(filePath, {sourceEl});
    } else {
        _openSendFile(filePath);
    }
}

function _createSendFileNameEl(filePath) {
    const label = _sendFileName(filePath);
    if (_isSendFilePreviewable(filePath)) {
        const link = document.createElement('a');
        link.className = 'sf-file-name sf-file-name-link';
        link.href = _sendFileRawUrl(filePath);
        link.textContent = label;
        link.title = filePath;
        link.dataset.sendFilePath = filePath;
        link.addEventListener('click', (e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
            e.preventDefault();
            e.stopPropagation();
            _openSendFilePreview(filePath, link.closest('.sf-file-item')?.querySelector('img.sf-thumb'));
        });
        return link;
    }
    const name = document.createElement('div');
    name.className = 'sf-file-name';
    name.textContent = label;
    name.title = filePath;
    return name;
}

function _openSendFile(path) {
    // `download=1` НЕ ставим: именно этот флаг заставляет браузер сохранять вместо показа.
    window.open(_sendFileRawUrl(path), '_blank', 'noopener');
}

function _downloadSendFile(path) {
    const link = document.createElement('a');
    link.href = _sendFileRawUrl(path, true);
    link.download = _sendFileName(path);
    link.target = '_blank';
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
}

function _sendFileButton(label, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.style.cssText = 'padding:3px 10px;font-size:11px;border-radius:6px;border:1px solid rgba(99,102,241,0.3);background:rgba(15,23,42,0.95);color:var(--accent-mute);cursor:pointer;transition:all 0.15s;backdrop-filter:blur(8px)';
    button.onmouseenter = () => { button.style.borderColor = 'rgba(99,102,241,0.6)'; button.style.color = '#c7d2fe'; };
    button.onmouseleave = () => { button.style.borderColor = 'rgba(99,102,241,0.3)'; button.style.color = '#a5b4fc'; };
    button.onclick = onClick;
    return button;
}

function _sendFilePaths(node) {
    try {
        const paths = JSON.parse(node?.dataset.filePaths || '[]');
        return Array.isArray(paths) ? paths.filter(path => typeof path === 'string' && path) : [];
    } catch {
        return [];
    }
}

// File actions depend on the local paths. A delivery receipt may arrive late or be absent from history.
function renderSendFilesToolCard(node, paths) {
    if (!node || !Array.isArray(paths)) return;
    const list = document.createElement('div');
    list.className = 'sf-file-list';
    list.style.cssText = 'display:flex;flex-direction:column;gap:5px;margin-top:5px';
    const rows = [];
    paths.forEach((path, index) => {
        const row = document.createElement('div');
        row.className = 'sf-file-item';
        row.style.cssText = 'display:flex;align-items:flex-start;gap:7px;flex-wrap:wrap;padding:3px 0';
        if (index >= SEND_FILES_VISIBLE_LIMIT) row.style.display = 'none';

        if (_FILE_PREVIEW_IMAGE_RE.test(path) || _isFilePreviewVideoPath(path)) {
            const rawUrl = _sendFileRawUrl(path);
            const media = createMediaPreview(rawUrl, {
                className: 'sf-thumb', alt: _sendFileName(path),
                style: 'display:block;width:44px;height:44px;object-fit:cover;border-radius:6px;cursor:pointer;border:1px solid rgba(99,102,241,0.2)',
            });
            media.onerror = () => media.remove();
            row.appendChild(media);
        }

        const details = document.createElement('div');
        details.style.cssText = 'min-width:0;flex:1;overflow:hidden';
        const name = _createSendFileNameEl(path);
        const pathEl = document.createElement('div');
        pathEl.textContent = path;
        pathEl.title = path;
        pathEl.style.cssText = 'font-size:10px;color:var(--ink-ghost);overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
        details.append(name, pathEl);
        row.appendChild(details);
        if (_SEND_FILE_OPENABLE.test(path) || _isSendFilePreviewable(path)) {
            row.appendChild(_sendFileButton(T('🔗 Open'), () => _openSendFile(path)));
        }
        row.appendChild(_sendFileButton(T('📥 Download'), () => _downloadSendFile(path)));
        list.appendChild(row);
        rows.push(row);
    });

    if (paths.length > SEND_FILES_VISIBLE_LIMIT) {
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'sf-list-toggle';
        toggle.textContent = T('▼ Show all {n} files', {n: paths.length});
        toggle.style.cssText = 'align-self:flex-start;padding:2px 8px;font-size:11px;border:0;background:transparent;color:var(--accent-mute);cursor:pointer';
        let expanded = false;
        toggle.onclick = () => {
            expanded = !expanded;
            rows.slice(SEND_FILES_VISIBLE_LIMIT).forEach(row => { row.style.display = expanded ? 'flex' : 'none'; });
            toggle.textContent = expanded
                ? T('▲ Show fewer files')
                : T('▼ Show all {n} files', {n: paths.length});
        };
        list.appendChild(toggle);
    }
    node.appendChild(list);
    if (paths.length > 1) {
        const actions = document.createElement('div');
        actions.className = 'sf-actions';
        actions.style.cssText = 'margin-top:4px;display:flex;gap:6px;flex-wrap:wrap';
        actions.appendChild(_sendFileButton(T('📥 Download all'), () => paths.forEach(_downloadSendFile)));
        node.appendChild(actions);
    }
}

function _sendFilesResultInfo(content, fallbackCount = 0) {
    let parsed = null;
    try { parsed = JSON.parse(content); } catch {}
    const body = parsed && typeof parsed === 'object' && parsed.result !== undefined ? parsed.result : parsed;
    const text = typeof body === 'string' ? body : content;
    const hasError = Boolean(parsed && typeof parsed === 'object' && (parsed.error || parsed.ok === false))
        || /\b(error|failed|rejected|unknown)\b/i.test(text || '');
    let count = null;
    if (body && typeof body === 'object') {
        if (Array.isArray(body.files)) count = body.files.length;
        else for (const key of ['accepted_count', 'accepted', 'count']) {
            if (typeof body[key] !== 'boolean' && Number.isFinite(Number(body[key]))) {
                count = Number(body[key]);
                break;
            }
        }
    }
    const countMatch = String(text || '').match(/(\d+)\s+(?:files?|файл(?:а|ов)?)\b/i);
    if (count === null && countMatch) count = Number(countMatch[1]);
    if (count === null) count = hasError ? 0 : fallbackCount;
    return {hasError, count: Math.max(0, count)};
}

const _chatDetailReads = new Map();

function _attachTruncNotice(node, row, type, ts, segment = null) {
    const shown = new TextEncoder().encode(row.content || '').length;
    if (type === 'text' && !(row.trunc > shown)) return;
    const notice = document.createElement('div');
    notice.className = 'trunc-notice';
    const text = document.createElement('span');
    text.textContent = T('✂️ shown {shown} of {total}', {shown: _fmtKb(shown), total: _fmtKb(row.trunc)});
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'trunc-load';
    btn.textContent = T('load full');
    const loadDetail = async () => {
        const chat = $('#chat');
        if (!chat?.contains(node) || chat.inert || btn.disabled) return;
        const generation = _chatLoadGeneration;
        const agent = selectedAgent, scope = currentScope, sessionId = _chatSessionId;
        const signal = _chatLoadController?.signal;
        const key = JSON.stringify([generation, scope, agent, sessionId, row.id, type]);
        btn.disabled = true;
        btn.textContent = T('loading…');
        const reset = () => {
            _chatDetailReads.delete(key);
            btn.disabled = false;
            btn.textContent = T('load full');
        };
        signal?.addEventListener('abort', reset, {once: true});
        let pending = _chatDetailReads.get(key);
        if (!pending) {
            pending = api(`/api/logs/${row.id}`, {signal, cache: 'no-store'});
            _chatDetailReads.set(key, pending);
        }
        try {
            const full = await pending;
            if (signal?.aborted || !_chatLoadIsCurrent(generation, agent, scope)
                || _chatSessionId !== sessionId || chat !== $('#chat') || !chat.contains(node)
                || !node.contains(btn) || chat.inert) return;
            if (full?.id !== row.id || full.type !== type || typeof full.content !== 'string'
                || full.session_id !== (row.session_id || sessionId)
                || (sessionId && full.session_id !== sessionId)) throw new TypeError('Wrong chat detail');
            if (type === 'text') {
                if (_chatNodeLogId(node) !== row.id || !_chatMatchesPrefix(row, full.content)) {
                    throw new TypeError('Changed chat detail');
                }
                const body = document.createElement('div');
                let prose = full.content;
                if (typeof _setAssistantMarkdown === 'function') prose = _setAssistantMarkdown(body, full.content);
                else body.innerHTML = renderRichMarkdown(full.content);
                renderImages(body, prose);
                addCopyBtn(body, full.content);
                const stamp = node.querySelector(':scope > .chat-time');
                const top = chat.scrollTop;
                window.disposeVisuals?.(node);
                node.replaceChildren(...body.childNodes, ...(stamp ? [stamp] : []));
                window.rebindVisualObserver?.(node);
                if (segment) segment.content = full.content;
                chat.scrollTop = top;
                _atBottomCache = null;
                _chatFollow = _chatFollow && _chatAtBottom(chat);
                _rememberChatBody(chat._snapshot, full);
                _recomputeChatTimelineFinals();
                _scheduleChatTimelineHeights();
            } else {
                const before = node.previousSibling;
                addChatEntry(type, full.content, ts, node, {...full, id: null, trunc: 0});
                if (node.previousSibling === before) throw new TypeError('Unchanged detail');
                _stampChatLogNode(node.previousSibling, full);
                window.disposeVisuals?.(node);
                node.remove();
            }
        } catch (e) {
            if (!signal?.aborted) btn.textContent = T('failed ({name}) — try again', {name: e.name});
        } finally {
            signal?.removeEventListener('abort', reset);
            _chatDetailReads.delete(key);
            if (!signal?.aborted) btn.disabled = false;
        }
    };
    btn.addEventListener('click', loadDetail);
    // A direct link can await this exact loader without clicking markup from a reply.
    notice._loadDetail = loadDetail;
    notice.append(text, btn);
    node.appendChild(notice);
}

function _chatIsStampedMessage(node, includeActivity = false) {
    return node.nodeType === Node.ELEMENT_NODE && _chatReadAnchorId(node, includeActivity) && !node.hidden
        && !node.classList.contains('hidden') && node.style?.display !== 'none';
}

// Status rows are stamped too, but only messages can be unread.
function _chatIsMessageNode(node) {
    const type = node.dataset.chatTimelineType;
    return _chatIsStampedMessage(node) && !node.dataset.chatTimelineService && _isChatMessageType(type);
}

function _isChatMessageType(type) {
    return !type || type === 'stream' || _CHAT_VISIBLE_CONVERSATION_TYPES.has(type);
}

function _chatReadAnchorId(node, includeActivity = false) {
    return _chatNodeLogId(node) || (includeActivity ? Number(node.dataset?.chatActivityLogId) : null);
}

function _chatStampedNodes(chat = $('#chat'), includeActivity = false) {
    if (!chat) return [];
    const checkLayout = chat.clientHeight > 0 && chat.clientWidth > 0;
    const nodes = [];
    for (const node of chat.children) {
        if (!_chatIsStampedMessage(node, includeActivity)) continue;
        if (checkLayout) {
            const rect = node.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) continue;
        }
        nodes.push(node);
    }
    return nodes;
}

function _prevVisibleChatNode(el) {
    let cur = el?.previousElementSibling || null;
    while (cur) {
        if (_chatNodeLogId(cur)
            && !cur.hidden
            && !cur.classList.contains('hidden')
            && !cur.classList.contains('chat-unread-divider')
            && (!cur.style || cur.style.display !== 'none')
            && cur.dataset?.t3ActivityGroup !== '1'
            && cur.dataset?.t3RestartCluster !== '1') {
            const rect = cur.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) return cur;
        }
        cur = cur.previousElementSibling;
    }
    return null;
}

function _captureChatReadFrontier(options = {}) {
    if (_TG_READ_ACK_ENABLED) {
        if (options.forceWhenHiding) _leaveTgReadView();
        else _updateTgReadAck();
    }
    if (scrollAfterLoad || _pendingChatRestore) return;
    if ($('#chat')?.dataset?.offlineSnapshot === '1' || $('#chat')?.inert) return;
    const forceWhenHiding = Boolean(options && options.forceWhenHiding);
    if (!_chatIsDocumentVisible() && !(forceWhenHiding && _chatDocumentWasVisible)) return;
    const chat = $('#chat');
    const key = _chatPositionKey();
    if (!chat || !key) return;
    const bounds = chat.getBoundingClientRect();
    if (bounds.height <= 0 || bounds.width <= 0) return;
    const bottomGap = chat.scrollHeight - chat.scrollTop - chat.clientHeight;
    if (_atBottomCache !== null) _atBottomCache = bottomGap < _CHAT_BOTTOM_GAP;
    const trulyAtBottom = bottomGap <= 4;
    const meta = _chatLogView();
    const activeOrch = typeof orchData !== 'undefined' && Array.isArray(orchData)
        ? orchData.find(o => o.scope === currentScope && o.name === selectedAgent)
        : null;
    let lastVisibleId = null;
    let endedReplyId = null;
    let lastStampedId = null;
    const firstDeferred = chat._deferredTail?.firstId ?? Infinity;
    for (const node of chat.children) {
        if (!_chatIsStampedMessage(node)) continue;
        const id = _chatNodeLogId(node);
        if (id >= firstDeferred) continue;
        const rect = node.getBoundingClientRect();
        if (rect.height <= 0 || rect.width <= 0) continue;
        lastStampedId = Math.max(lastStampedId || 0, id);
        if (rect.bottom <= bounds.bottom + 2 && typeof _isAssistantChatNode === 'function' && _isAssistantChatNode(node)) endedReplyId = Math.max(endedReplyId || 0, id);
        if (rect.top < bounds.bottom - 1 && rect.bottom > bounds.top + 1) {
            lastVisibleId = Math.max(lastVisibleId || 0, id);
        }
    }
    // Trailing service rows or an unloaded gap can keep the reader off the confirmed end.
    // The newest reply is still read once its own end has been on screen.
    if (activeOrch && !chat._deferredTail && _chatSnapshotReady && typeof _recordReplySeen === 'function') {
        // The cursor can point above an unloaded gap, at a reply nobody has seen.
        const covered = trulyAtBottom && !meta?.unreadGap && typeof _coveredReplyLogId === 'function'
            ? _coveredReplyLogId(activeOrch, endedReplyId)
            : endedReplyId;
        _recordReplySeen(activeOrch, covered);
    }
    if (meta?.unreadGap) return;
    if (trulyAtBottom && lastStampedId) {
        lastVisibleId = Math.max(lastVisibleId || 0, lastStampedId);
    }
    // Folded steps have no stamped bubble, so the end of the chat is the journal cursor.
    if (trulyAtBottom && !chat._deferredTail && meta && _chatSnapshotReady) {
        lastVisibleId = Math.max(lastVisibleId || 0, meta.lastId);
    }
    if (lastVisibleId) _saveChatReadReceipt(key, lastVisibleId);
    if (trulyAtBottom && !chat._deferredTail && currentScope && selectedAgent) {
        if (activeOrch && typeof _recordScopeSeen === 'function') {
            const seenLogId = Math.max(
                lastVisibleId || 0,
                Number(chatLogs[selectedAgent]?.lastId) || 0,
                Number(activeOrch.last_log_id) || 0,
            );
            _recordScopeSeen(
                currentScope,
                activeOrch,
                seenLogId > 0 ? seenLogId : null,
                _coveredReplyLogId(activeOrch, _maxVisibleAssistantLogIdInChat(chat)),
            );
            if (!_hasExplicitVisibleWatermark(activeOrch)
                && (!meta?.unreadAfter || (_chatSnapshotReady && (activeOrch.last_log_id || 0) <= meta.lastId))) {
                _clearCurrentScopeUnread(currentScope);
            }
        }
    }
}

// Reaching the end reads the chat even when older unread rows were never loaded. Only a
// deliberate move there counts: a short window can fit the screen as soon as it opens.
function _releaseUnreadGap(chat) {
    const meta = _chatLogView();
    if (!meta?.unreadGap || chat.scrollHeight - chat.scrollTop - chat.clientHeight > 4) return;
    meta.unreadGap = false;
    [...chat.children].find(node => node.dataset.olderThanWindow)?.remove();
    _scheduleChatReadCapture();
}

const _TG_READ_POLL_ENABLED = document.querySelector('meta[name="tg-read-poll"]')?.content === 'enabled';
const _tgReadInbound = new Map();
const _TG_READ_ACK_ENABLED = document.querySelector('meta[name="tg-read-sync"]')?.content === 'enabled';
const _TG_READ_ACK_DWELL = 2000;
const _tgReadSent = new Map();
const _tgReadFailed = new Map();
const _tgReadInFlight = new Set();
let _tgReadView = 0;
let _tgReadPending = null;
let _tgReadCsrf = null;

function _cancelTgReadAck() {
    if (!_tgReadPending) return;
    clearTimeout(_tgReadPending.timer);
    _tgReadPending = null;
}

function _leaveTgReadView() {
    _tgReadView += 1;
    _cancelTgReadAck();
}

function _tgReadAtBottom(chat) {
    return chat.clientHeight > 0 && _chatAtBottom(chat)
        && chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2
        && _countUnreadBelowViewport(chat) === 0;
}

function _tgReadCandidate() {
    const chat = $('#chat');
    if (!_chatSnapshotReady || !_chatSessionId || !currentScope || !selectedAgent
        || scrollAfterLoad || _pendingChatRestore || _chatLogView()?.unreadGap
        || !chat || chat.inert || chat._preview || chat._deferredTail
        || chat.dataset.offlineSnapshot === '1' || chat.dataset.agent !== selectedAgent
        || chat.dataset.scope !== currentScope || navigator.onLine === false
        || document.visibilityState !== 'visible' || !document.hasFocus() || !_tgReadAtBottom(chat)) return null;

    const key = JSON.stringify([currentScope, selectedAgent, _chatSessionId]);
    if (_tgReadInFlight.has(key)) return null;
    const sent = Math.max(_tgReadSent.get(key) || 0, _tgReadInbound.get(key) || 0);
    const bounds = chat.getBoundingClientRect();
    let frontier = sent;
    let hiddenReply = Infinity;
    for (const node of chat.children) {
        const id = Number(node.dataset?.tgReadLogId);
        if (!(id > sent)) continue;
        const rect = node.getBoundingClientRect();
        if (node.hidden || !rect.width || !rect.height || getComputedStyle(node).visibility !== 'visible') {
            if (node.dataset.tgReadReply === '1') hiddenReply = Math.min(hiddenReply, id);
        } else if (rect.top < bounds.bottom - 1 && rect.bottom > bounds.top + 1
            && rect.bottom <= bounds.bottom + 2) {
            frontier = Math.max(frontier, id);
        }
    }
    if (frontier === sent || frontier >= hiddenReply) return null;
    const failed = _tgReadFailed.get(key);
    if (failed && (frontier < failed.frontier
        || (failed.frontier === frontier && (failed.view === _tgReadView || failed.attempts >= 2)))) return null;
    return {key, frontier, generation: _chatLoadGeneration, scope: currentScope,
        agent: selectedAgent, sessionId: _chatSessionId, view: _tgReadView};
}

function _sameTgReadCandidate(left, right) {
    return left && right && left.key === right.key && left.generation === right.generation
        && left.frontier === right.frontier;
}

function _updateTgReadAck() {
    const candidate = _tgReadCandidate();
    if (_sameTgReadCandidate(candidate, _tgReadPending)) return;
    _cancelTgReadAck();
    if (!candidate) return;
    _tgReadPending = candidate;
    candidate.timer = setTimeout(async () => {
        let posting = false;
        try {
            if (!_sameTgReadCandidate(candidate, _tgReadCandidate())) return;
            _tgReadCsrf ??= api('/api/native-requests/csrf', {cache: 'no-store', timeoutMs: 5000}).catch(error => {
                _tgReadCsrf = null;
                throw error;
            });
            const {token} = await _tgReadCsrf;
            if (_tgReadPending !== candidate || !_sameTgReadCandidate(candidate, _tgReadCandidate())) return;
            posting = true;
            _tgReadInFlight.add(candidate.key);
            await api(`/api/sessions/${encodeURIComponent(candidate.agent)}/read-ack`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
                body: JSON.stringify({scope: candidate.scope, session_id: candidate.sessionId,
                    last_seen_log_id: candidate.frontier}),
            });
            _tgReadSent.set(candidate.key, candidate.frontier);
            _tgReadFailed.delete(candidate.key);
        } catch (error) {
            if (error.status === 401 || error.status === 403) _tgReadCsrf = null;
            const failed = _tgReadFailed.get(candidate.key);
            _tgReadFailed.set(candidate.key, {frontier: candidate.frontier, view: candidate.view,
                attempts: failed?.frontier === candidate.frontier ? failed.attempts + 1 : 1});
        } finally {
            if (posting) _tgReadInFlight.delete(candidate.key);
            if (_tgReadPending === candidate) _cancelTgReadAck();
            _updateTgReadAck();
        }
    }, _TG_READ_ACK_DWELL);
}

function _countUnreadBelowViewport(chat = $('#chat')) {
    if (!chat) return 0;
    let count = chat._deferredTail?.messages || 0;
    if (chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2) return count;
    const key = _chatPositionKey();
    const lastRead = key ? _chatReadReceipt(key) : null;
    if (lastRead === null) return count;
    const bounds = chat.getBoundingClientRect();
    if (bounds.height <= 0 || bounds.width <= 0) return count;
    for (const node of chat.children) {
        if (!_chatIsMessageNode(node) || _chatNodeLogId(node) <= lastRead) continue;
        const rect = node.getBoundingClientRect();
        if (rect.height > 0 && rect.width > 0 && rect.top >= bounds.bottom - 1) {
            count += 1;
        }
    }
    return count;
}

function _scheduleChatReadCapture() {
    if (!_chatIsDocumentVisible()) return;
    if (_chatReadCaptureRaf) cancelAnimationFrame(_chatReadCaptureRaf);
    _chatReadCaptureRaf = requestAnimationFrame(() => {
        _chatReadCaptureRaf = null;
        _captureChatReadFrontier();
        _syncChatJumpButton();
    });
}

function _syncChatJumpButton() {
    const chat = $('#chat');
    const button = $('#chat-jump-latest');
    if (!chat || !button) return;
    const unreadBelow = _countUnreadBelowViewport(chat);
    if (!chat._deferredTail && (chat.scrollHeight <= chat.clientHeight + 1 || (unreadBelow === 0 && _chatAtBottom(chat)))) {
        _chatHasNewBelow = false;
        button.classList.add('hidden');
        button.classList.remove('has-unread');
        button.dataset.unreadCount = '0';
        return;
    }
    if (unreadBelow > 0) {
        _chatHasNewBelow = true;
        button.classList.add('has-unread');
        button.dataset.unreadCount = String(unreadBelow);
        const label = document.createElement('span');
        label.className = 'chat-jump-label';
        label.textContent = T('↓ New below');
        const badge = document.createElement('span');
        badge.className = 'chat-jump-badge';
        badge.textContent = String(unreadBelow);
        button.replaceChildren(label, badge);
        const title = T('{count} unread messages below — jump to bottom', {count: unreadBelow});
        button.title = title;
        button.setAttribute('aria-label', title);
    } else if (_chatHasNewBelow) {
        button.classList.add('has-unread');
        button.dataset.unreadCount = '0';
        button.textContent = T('↓ New below');
        const title = T('New messages below — jump to bottom');
        button.title = title;
        button.setAttribute('aria-label', title);
    } else {
        button.classList.remove('has-unread');
        button.dataset.unreadCount = '0';
        button.textContent = T('↓ Jump to bottom');
        const title = T('Jump to chat bottom');
        button.title = title;
        button.setAttribute('aria-label', title);
    }
    button.classList.remove('hidden');
}

function _markChatHasNewBelow(type) {
    const chat = $('#chat');
    if (scrollAfterLoad) return;
    if (!_isChatMessageType(type)) return _syncChatJumpButton();
    if (_chatIsDocumentVisible() && _chatAtBottom(chat) && _countUnreadBelowViewport(chat) === 0) return;
    _chatHasNewBelow = true;
    _syncChatJumpButton();
}

// Держим низ, пока юзер внизу. Спрашивать _chatAtBottom() в момент вызова нельзя:
// содержимое уже выросло, и мы формально «не внизу» — решает состояние _chatFollow,
// снятое обработчиком scroll ДО роста. Склейка через rAF: поток дописывает текст
// десятками мутаций подряд, а прижать достаточно один раз за кадр.
let _followPinRaf = null;
// Поднимается обработчиками ввода и означает «следующее событие scroll — от юзера».
let _userScrolled = false;
// The same input points towards the end of the chat.
let _chatEndIntent = false;
const _CHAT_END_KEYS = new Set(['End', 'PageDown', 'ArrowDown', ' ']);
const _CHAT_START_KEYS = new Set(['Home', 'PageUp', 'ArrowUp']);
function _pinChatBottom(chat) {
    chat.scrollTop = chat.scrollHeight;
}

// Срезать самые старые узлы. Режем ТОЛЬКО когда юзер внизу и следует за потоком:
// иначе кнопка «загрузить ещё» бессмысленна — добранная история исчезала бы от первого
// же нового сообщения, и текст под курсором прыгал бы вверх на высоту срезанного.
// Прокрутка вверх раньше выключала обрезку ЦЕЛИКОМ, и при чтении истории узлы копились
// без предела — отсюда лаги на длинных диалогах. Режем всегда, меняется только КОНЕЦ:
// следуешь за потоком — уходит самое старое; читаешь историю — уходит хвост снизу,
// который сейчас не на экране. Обе стороны сохраняют узел под курсором на месте.
const MAX_CHAT_NODES_DETACHED = 300;
function _trimChatNodes(chat) {
    if (!chat || _replayingHistory) return;
    const follow = _chatFollow && !chat._deferredTail;
    const limit = follow ? _chatTrimLimit : Math.max(MAX_CHAT_NODES_DETACHED, _chatTrimLimit);
    if (chat.children.length <= limit) return;
    chat._trimmed = true;
    while (chat.children.length > limit) {
        const node = follow ? chat.firstChild : chat.lastChild;
        const id = _chatReadAnchorId(node, true);
        if (!follow && id) {
            // The journal can replay this suffix when the reader reaches the end of the mounted window.
            chat._deferredTail ??= {firstId: id, messages: 0};
            chat._deferredTail.firstId = Math.min(chat._deferredTail.firstId, id);
            if (_chatIsMessageNode(node) && node.getBoundingClientRect().height > 0) chat._deferredTail.messages++;
        }
        window.disposeVisuals?.(node);
        chat.removeChild(node);
    }
}

function _collapseLoadedArchiveAtBottom(chat) {
    if (!_chatFollow || typeof _chatTrimLimit === 'undefined'
        || _chatTrimLimit === MAX_CHAT_NODES || chat?._deferredTail) return;
    _chatTrimLimit = MAX_CHAT_NODES;
    _trimChatNodes(chat);
}

function _chatReaderCanFollow(chat) {
    if (chat._deferredTail) return false;
    const atEnd = _chatLogView()?.unreadAfter ? chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2 : _chatAtBottom(chat);
    return atEnd && _countUnreadBelowViewport(chat) === 0;
}

function _keepPinnedIfFollowing() {
    if (!_chatFollow || _followPinRaf || !_chatIsDocumentVisible() || $('#chat')?.inert) return;
    _followPinRaf = requestAnimationFrame(() => {
        _followPinRaf = null;
        const chat = $('#chat');
        if (_chatFollow && _chatIsDocumentVisible() && chat) _pinChatBottom(chat);
        if (_TG_READ_ACK_ENABLED) _updateTgReadAck();
    });
}

function _scrollChatToBottom() {
    const chat = $('#chat');
    if (!chat) return;
    if (_refreshDeferredChatTail(chat, true)) return;
    _chatUserScrolledSinceLoad = true;
    _chatHasNewBelow = false;
    _chatFollow = true;
    _collapseLoadedArchiveAtBottom(chat);
    chat.scrollTop = chat.scrollHeight;
    _atBottomCache = null;
    _releaseUnreadGap(chat);
    _captureChatReadFrontier();
    _syncChatJumpButton();
}

function _refreshDeferredChatTail(chat, jump = false) {
    if (!chat._deferredTail) return false;
    if (_chatSnapshotReady && !chat.inert && chat.dataset.offlineSnapshot !== '1') {
        _dropChatSnapshot(chat._snapshot);
        void _showChatFor(selectedAgent, currentScope, {preserveExisting: true, restoreUnread: !jump});
    }
    return true;
}

let _chatTimelineObserver = null;
let _chatTimelineController = null;
let _chatAnswersOnly = false;
let _chatTimelineSizeObserver = null;
let _chatTimelineHeightRaf = 0;
const CHAT_MARKER_MIN_PX = 3;

const NOTIFY_USER_TOOL = 'mcp__orchestra__notify_user';
const FINAL_AGENT_TEXT_MIN_LENGTH = 200;  // ≈200 visible chars: useful turn summary, not short chatter

// Оркестратор зовёт юзера ТОЛЬКО этим вызовом (#241), поэтому таких строк мало и они
// и есть «свежее», ради которого юзер иначе пролистывал бы весь поток.
function _isNotifyUserNode(node) {
    return (node?.dataset.toolRawName || node?.dataset.toolRaw) === NOTIFY_USER_TOOL;
}

function _notifyUserReason(node) {
    const content = node?.dataset.toolContent || '';
    if (typeof splitToolCallContent === 'function' && typeof normalizeToolCall === 'function') {
        const sp = splitToolCallContent(content);
        return normalizeToolCall(sp.name, sp.body).input?.reason || '';
    }
    const colonIdx = content.indexOf(':');
    if (colonIdx < 0) return '';
    try { return JSON.parse(content.slice(colonIdx + 1)).reason || ''; } catch { return ''; }
}

// Строку разбираем ДО отрисовки: про уведомление решает живой поток, а не готовый узел.
function _callRowReason(row) {
    if (row?.type !== 'tool') return null;
    const content = typeof row.content === 'string' ? row.content : '';
    if (typeof splitToolCallContent === 'function' && typeof normalizeToolCall === 'function') {
        const sp = splitToolCallContent(content);
        const norm = normalizeToolCall(row.tool_name || sp.name, sp.body);
        if (norm.name !== NOTIFY_USER_TOOL) return null;
        return norm.input?.reason || '';
    }
    const colonIdx = content.indexOf(':');
    if (colonIdx < 0) return null;
    if (canonicalToolName(content.slice(0, colonIdx).trim()) !== NOTIFY_USER_TOOL) return null;
    try { return JSON.parse(content.slice(colonIdx + 1)).reason || ''; } catch { return ''; }
}

// Один зов — одно уведомление: поток переподключается, история дорисовывается сверху, и
// одна и та же строка приходит не раз. Ключ — id строки журнала, он глобальный.
const _notifiedCallIds = new Set();
let _notifyLiveArmed = false;
let _notifyArmTimer = null;

function _armCallNotifications(lastId) {
    clearTimeout(_notifyArmTimer);
    // История уже на экране → поток отдаёт только строки новее неё, всё пришедшее настоящее.
    _notifyLiveArmed = lastId > 0;
    // Запасной режим (истории нет, её везёт сам поток): пачка приходит сразу за подключением,
    // поэтому взводимся после неё, а не молчим до следующего реконнекта.
    if (!_notifyLiveArmed) _notifyArmTimer = setTimeout(() => { _notifyLiveArmed = true; }, 2000);
}

function _maybeNotifyCall(row, agent) {
    const reason = _callRowReason(row);
    if (reason === null || !_notifyLiveArmed) return null;
    const id = Number(row.id);
    if (!Number.isFinite(id) || _notifiedCallIds.has(id)) return null;
    _notifiedCallIds.add(id);
    if (!('Notification' in window) || Notification.permission !== 'granted') return null;
    const notification = new Notification(T('🔔 {agent} is calling', {agent: agent || 'Orchestrator'}), {
        body: reason || T('no details'),
        tag: `orchestra-call-${id}`,   // вторая защита от дубля, уже на стороне ОС
        requireInteraction: true,      // юзера нет у экрана — зов не должен успеть исчезнуть
    });
    notification.onclick = () => {
        window.focus();
        const node = $('#chat')?.querySelector(`[data-chat-log-id="${id}"]`);
        if (node) _jumpChatTimelineNode(node, node._chatTimelineMarker);
        notification.close();
    };
    return notification;
}

// Разрешение просим ТОЛЬКО по клику: запрос, всплывший на загрузке, юзер отклонит один раз —
// и канал потерян навсегда, второй раз браузер не спросит.
function _addNotifyPermissionBtn() {
    const timeline = $('#chat-timeline');
    if (!timeline || $('#chat-notify-permission')) return;
    if (!('Notification' in window) || Notification.permission !== 'default') return;
    const btn = document.createElement('button');
    btn.id = 'chat-notify-permission';
    btn.type = 'button';
    btn.className = 'chat-notify-permission';
    btn.textContent = '🔔';
    btn.title = T('Enable browser notifications for orchestrator calls');
    btn.setAttribute('aria-label', btn.title);
    btn.addEventListener('click', async () => {
        try { await Notification.requestPermission(); } catch (e) { console.warn('Notification permission:', e.name, e.message); }
        btn.remove();   // решение принято — второй раз браузер всё равно не спросит
    });
    timeline.prepend(btn);
}

function _chatTimelineKind(type, node) {
    if (type === 'user_message') return node.dataset.from ? 'worker' : 'user';
    if (type === 'tool' && _isNotifyUserNode(node)) return 'notify';
    if (type === 'tool' || type === 'tool_result') return 'tool';
    if (type === 'error') return 'error';
    if (type.includes('subagent') || type.includes('background')) return 'worker';
    if (type === 'system' || type === 'notification' || type === 'status') return 'status';
    return 'agent';
}

function _chatTimelineText(node) {
    if (node.textContent.length > 512 && !node.querySelector('.trunc-notice')) return node.textContent.trim();
    const copy = node.cloneNode(true);
    copy.querySelectorAll('.chat-time, .copy-btn, .typing-cursor, .trunc-notice').forEach(el => el.remove());
    return copy.textContent.trim();
}

function _isChatTimelineAgentText(node) {
    return ['text', 'assistant', 'stream'].includes(node?.dataset.chatTimelineType)
        && !node.dataset.chatTimelineService;
}

function _initChatAnswersToggle() {
    const chat = $('#chat');
    if (!chat || $('#chat-answers-toggle')) return;
    const button = document.createElement('button');
    button.id = 'chat-answers-toggle';
    button.type = 'button';
    button.className = 'chat-answers-toggle';
    button.textContent = T('AI replies only');
    button.setAttribute('aria-controls', 'chat');
    try { _chatAnswersOnly = localStorage.getItem('chatAnswersOnly') === 'true'; } catch (_) {}
    const sync = () => {
        button.setAttribute('aria-pressed', String(_chatAnswersOnly));
        $('#chat')?.classList.toggle('chat-answers-only', _chatAnswersOnly);
        $('#chat-timeline')?.classList.toggle('chat-answers-only', _chatAnswersOnly);
        _atBottomCache = null;
        _syncChatTimelineControls();
        _scheduleChatTimelineHeights();
    };
    button.addEventListener('click', () => {
        const follow = _chatFollow;
        _chatAnswersOnly = !_chatAnswersOnly;
        try { localStorage.setItem('chatAnswersOnly', String(_chatAnswersOnly)); } catch (_) {}
        sync();
        if (follow) _pinChatBottom($('#chat'));
        if (_TG_READ_ACK_ENABLED) _updateTgReadAck();
        _syncChatJumpButton();
    });
    // Лежит вместе с остальными настройками чата (рядом с режимом отображения), а не отдельной полосой.
    const settingsAnchor = $('#compact-toggle-btn');
    if (settingsAnchor) {
        button.classList.add('chat-answers-toggle-inline');
        settingsAnchor.insertAdjacentElement('afterend', button);
    } else chat.parentElement.before(button);
    sync();
}

function _chatTimelineLabel(node, kind) {
    const labels = {user: T('My message'), worker: T('Worker message'), tool: T('Tool'),
                    error: T('Error'), status: T('Status'), agent: T('Agent response'),
                    final: T('Final response'), notify: T('Orchestrator calls')};
    const reason = kind === 'notify' ? _notifyUserReason(node) : '';
    return reason
        ? `${labels[kind]}: ${reason}${node.dataset.chatNavTime || ''}`
        : `${labels[kind]}${node.dataset.chatNavTime || ''}`;
}

function _setChatTimelineNodeKind(node, kind) {
    if (!node?.dataset.chatNavKind) return;
    node.dataset.chatNavKind = kind;
    const marker = node._chatTimelineMarker;
    if (!marker) return;
    marker.className = `chat-timeline-marker is-${kind}`;
    const label = _chatTimelineLabel(node, kind);
    node.dataset.chatNavLabel = label;
    marker.title = label;
    marker.setAttribute('aria-label', label);
}

// Keep one final candidate per user/worker-delimited turn; a later text replaces it.
// This also handles history prepends.
function _recomputeChatTimelineFinals() {
    const chat = $('#chat');
    if (!chat) return;
    const finalNodes = new Set();
    let latestText = null;
    for (const node of chat.children) {
        if (node.dataset.chatTimelineType === 'user_message') {
            if (latestText) finalNodes.add(latestText);
            latestText = null;
        } else if (_isChatTimelineAgentText(node)) {
            latestText = node;
        }
    }
    if (latestText) finalNodes.add(latestText);
    for (const node of chat.children) {
        if (node.dataset.chatNavBaseKind) {
            const final = finalNodes.has(node)
                && _chatTimelineText(node).length >= FINAL_AGENT_TEXT_MIN_LENGTH;
            _setChatTimelineNodeKind(node, final ? 'final' : node.dataset.chatNavBaseKind);
        }
    }
}

function _tagChatTimelineNode(node, type, ts) {
    if (!node || node.dataset.chatNavKind) return;
    const kind = _chatTimelineKind(type, node);
    let time = '';
    if (ts) {
        const date = new Date(ts);
        if (!Number.isNaN(date.getTime()) && typeof _formatChatTime === 'function') {
            time = `, ${_formatChatTime(date)}`;
        }
    }
    node.dataset.chatTimelineType = type;
    if (_isChatTimelineAgentText(node)) node.dataset.chatAnswer = '1';
    node.dataset.chatNavBaseKind = kind;
    node.dataset.chatNavTime = time;
    node.dataset.chatNavKind = kind;
    node.dataset.chatNavLabel = _chatTimelineLabel(node, kind);
}

function _addChatTimelineMarker(node) {
    const track = $('#chat-timeline-track');
    if (!track || !node?.dataset.chatNavKind || node._chatTimelineMarker) return;
    const marker = document.createElement('button');
    const kind = node.dataset.chatNavKind;
    marker.type = 'button';
    marker.className = `chat-timeline-marker is-${kind}`;
    if (_isChatTimelineAgentText(node)) marker.dataset.chatAnswer = '1';
    marker.title = node.dataset.chatNavLabel;
    marker.setAttribute('aria-label', node.dataset.chatNavLabel);
    marker.addEventListener('click', () => _jumpChatTimelineNode(node, marker));

    let previous = node.previousElementSibling;
    while (previous && !previous._chatTimelineMarker) previous = previous.previousElementSibling;
    if (previous?._chatTimelineMarker) {
        track.insertBefore(marker, previous._chatTimelineMarker.nextSibling);
    } else {
        track.prepend(marker);
    }
    node._chatTimelineMarker = marker;
}

function _removeChatTimelineMarker(node) {
    const marker = node?._chatTimelineMarker;
    if (!marker) return;
    marker.remove();
    node._chatTimelineMarker = null;
}

function _syncChatTimelineHeights() {
    const chat = $('#chat');
    const track = $('#chat-timeline-track');
    if (!chat || !track) return;
    const trackHeight = track.getBoundingClientRect().height;
    const scrollHeight = chat.scrollHeight;
    if (!trackHeight || !scrollHeight) return;
    const chatTop = chat.getBoundingClientRect().top + chat.clientTop - chat.scrollTop;
    const scale = trackHeight / scrollHeight;
    const spans = [];
    // Read every message before writing marker styles to avoid repeated layouts.
    for (const node of chat.children) {
        const marker = node._chatTimelineMarker;
        if (!marker) continue;
        if (!node.offsetHeight || (_chatAnswersOnly && marker.dataset.chatAnswer !== '1')) {
            spans.push({marker, hidden: true});
            continue;
        }
        const rect = node.getBoundingClientRect();
        const top = Math.max(0, Math.min(trackHeight, (rect.top - chatTop) * scale));
        const height = Math.min(trackHeight - top, Math.max(CHAT_MARKER_MIN_PX, rect.height * scale));
        spans.push({marker, hidden: false, top, height});
    }
    let visibilityChanged = false;
    for (const {marker, hidden, top, height} of spans) {
        if (marker.hidden !== hidden) {
            marker.hidden = hidden;
            visibilityChanged = true;
        }
        if (hidden) continue;
        marker.style.top = `${top}px`;
        marker.style.height = `${height}px`;
    }
    if (visibilityChanged) _syncChatTimelineControls();
    _syncChatTimelineViewport(chat, track);
}

function _syncChatTimelineViewport(chat, track) {
    const viewport = track.querySelector('.chat-timeline-viewport');
    if (!viewport) return;
    const {scrollHeight, clientHeight, scrollTop} = chat;
    viewport.style.top = `${scrollHeight ? scrollTop / scrollHeight * 100 : 0}%`;
    viewport.style.height = `${scrollHeight ? Math.min(100, clientHeight / scrollHeight * 100) : 100}%`;
}

function _settleChatTimelineMove(chat) {
    _releaseUnreadGap(chat);
    _chatFollow = _chatAtBottom(chat);
    if (_chatFollow) _collapseLoadedArchiveAtBottom(chat);
    _syncChatJumpButton();
}

function _initChatTimelineTrack(chat, track, signal) {
    const viewport = document.createElement('div');
    viewport.className = 'chat-timeline-viewport';
    viewport.setAttribute('aria-hidden', 'true');
    track.append(viewport);

    let viewportRaf = 0;
    chat.addEventListener('scroll', () => {
        if (viewportRaf) return;
        viewportRaf = requestAnimationFrame(() => {
            viewportRaf = 0;
            _syncChatTimelineViewport(chat, track);
        });
    }, {passive: true, signal});
    signal.addEventListener('abort', () => {
        cancelAnimationFrame(viewportRaf);
        viewport.remove();
    }, {once: true});

    const scrub = (clientY, offset) => {
        const rect = track.getBoundingClientRect();
        if (!rect.height) return;
        _cancelFastScrollChat();
        _cancelChatTimelineFollow();
        chat.scrollTop = (clientY - rect.top) / rect.height * chat.scrollHeight - offset;
        _atBottomCache = null;
        _syncChatJumpButton();
    };
    let gesture = null;
    track.addEventListener('pointerdown', event => {
        if (event.button !== 0 || gesture || chat.scrollHeight <= chat.clientHeight) return;
        const rect = track.getBoundingClientRect();
        if (!rect.height) return;
        const marker = event.target.closest('.chat-timeline-marker');
        const centerOffset = chat.clientHeight / 2;
        const grabOffset = (event.clientY - rect.top) / rect.height * chat.scrollHeight - chat.scrollTop;
        const insideViewport = grabOffset >= 0 && grabOffset <= chat.clientHeight;
        gesture = {
            id: event.pointerId,
            marker,
            startY: event.clientY,
            offset: insideViewport ? grabOffset : centerOffset,
            scrubbing: !marker && !insideViewport,
        };
        track.setPointerCapture(gesture.id);
        if (gesture.scrubbing) scrub(event.clientY, gesture.offset);
    }, {signal});
    track.addEventListener('pointermove', event => {
        if (gesture?.id !== event.pointerId) return;
        if (!gesture.scrubbing) {
            if (Math.abs(event.clientY - gesture.startY) < 4) return;
            gesture.scrubbing = true;
        }
        scrub(event.clientY, gesture.offset);
    }, {signal});
    const finish = event => {
        if (gesture?.id !== event.pointerId) return;
        const {marker, scrubbing, offset} = gesture;
        gesture = null;
        if (event.type === 'pointerup') {
            if (marker && !scrubbing) {
                // Capture keeps the release on the track, so activate the tapped button here.
                marker.click();
                return;
            }
            scrub(event.clientY, scrubbing ? offset : chat.clientHeight / 2);
        } else if (!scrubbing) return;
        _settleChatTimelineMove(chat);
    };
    track.addEventListener('pointerup', finish, {signal});
    track.addEventListener('pointercancel', finish, {signal});
    track.addEventListener('lostpointercapture', finish, {signal});
}

function _scheduleChatTimelineHeights() {
    if (_chatTimelineHeightRaf) return;
    _chatTimelineHeightRaf = requestAnimationFrame(() => {
        _chatTimelineHeightRaf = 0;
        _syncChatTimelineHeights();
    });
}

// Счёт берём из самой дорожки, а не из отдельных счётчиков: пара «инкремент при вставке /
// декремент при удалении» — вторая копия истины, которая расходится с нарисованным.
function _syncChatTimelineControls() {
    const track = $('#chat-timeline-track');
    for (const [cls, countId, prevId, nextId, label] of [
        ['is-user', '#chat-user-count', '#chat-user-prev', '#chat-user-next', T('Me')],
        ['is-notify', '#chat-notify-count', '#chat-notify-prev', '#chat-notify-next', '🔔'],
        ['is-final', '#chat-final-count', '#chat-final-prev', '#chat-final-next', '🏁'],
    ]) {
        const total = track ? [...track.querySelectorAll(`.${cls}`)]
            .filter(marker => !marker.hidden && (!_chatAnswersOnly || marker.dataset.chatAnswer === '1')).length : 0;
        const count = $(countId);
        if (count) count.textContent = `${label} ${total}`;
        for (const id of [prevId, nextId]) {
            const button = $(id);
            if (button) button.disabled = total === 0;
        }
    }
    const notifyNav = $('#chat-notify-nav');
    // Зовов нет — полосу навигации не показываем вовсе, чтобы не занимала место впустую.
    if (notifyNav) notifyNav.classList.toggle('hidden', !track?.querySelector('.is-notify'));
    const finalNav = $('#chat-final-nav');
    if (finalNav) finalNav.classList.toggle('hidden', !track?.querySelector('.is-final'));
}

let _chatFastScrollRaf = 0;

function _cancelFastScrollChat() {
    if (_chatFastScrollRaf) {
        cancelAnimationFrame(_chatFastScrollRaf);
        _chatFastScrollRaf = 0;
    }
}

function _fastSmoothScrollChat(chat, targetTop, durationMs = 160, onSettled = null) {
    if (!chat) return;
    _cancelFastScrollChat();
    const liveGoal = () => {
        const maxTop = Math.max(0, chat.scrollHeight - chat.clientHeight);
        return Math.max(0, Math.min(maxTop, targetTop));
    };
    const initialGoal = liveGoal();
    const start = chat.scrollTop;
    const reduced = typeof window.matchMedia === 'function'
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduced || durationMs <= 0 || Math.abs(initialGoal - start) < 1) {
        chat.scrollTop = initialGoal;
        _atBottomCache = null;
        _syncChatJumpButton();
        onSettled?.();
        return;
    }
    const t0 = performance.now();
    const step = (now) => {
        const p = Math.max(0, Math.min(1, (now - t0) / durationMs));
        const eased = 1 - Math.pow(1 - p, 3);
        const goal = liveGoal();
        chat.scrollTop = start + (goal - start) * eased;
        _atBottomCache = null;
        if (p < 1) {
            _chatFastScrollRaf = requestAnimationFrame(step);
        } else {
            _chatFastScrollRaf = 0;
            chat.scrollTop = goal;
            _syncChatJumpButton();
            onSettled?.();
        }
    };
    _chatFastScrollRaf = requestAnimationFrame(step);
}

function _cancelChatTimelineFollow() {
    clearTimeout(window._scrollResetTimer);
    scrollAfterLoad = false;
    _pendingChatRestore = null;
    _chatFollow = false;
}

function _jumpChatTimelineNode(node, marker) {
    if (!node?.isConnected || !node.offsetHeight) return;
    if (_chatAnswersOnly && !_isChatTimelineAgentText(node)) return;
    _cancelChatTimelineFollow();
    $('#chat-timeline-track')?.querySelector('.is-active')?.classList.remove('is-active');
    marker?.classList.add('is-active');
    const chat = $('#chat');
    if (chat) {
        const rect = node.getBoundingClientRect();
        const top = rect.top - chat.getBoundingClientRect().top + chat.scrollTop;
        const target = top + (rect.height - chat.clientHeight) / 2;
        _fastSmoothScrollChat(chat, target, 160, () => {
            // A jump that stops short of the end, or cannot scroll at all, reads nothing.
            if (chat._deferredTail || chat.scrollHeight <= chat.clientHeight
                || chat.scrollHeight - chat.scrollTop - chat.clientHeight > 4) return;
            _settleChatTimelineMove(chat);
        });
    } else {
        node.scrollIntoView({block: 'center', behavior: 'smooth'});
    }
    _syncChatJumpButton();
}

function _jumpChatTimelineKind(markerClass, direction) {
    const markers = [...document.querySelectorAll(`#chat-timeline-track .${markerClass}`)]
        .filter(marker => !marker.hidden && (!_chatAnswersOnly || marker.dataset.chatAnswer === '1'));
    if (!markers.length) return;
    const active = markers.findIndex(marker => marker.classList.contains('is-active'));
    const index = active < 0
        ? (direction < 0 ? markers.length - 1 : 0)
        : (active + direction + markers.length) % markers.length;
    const marker = markers[index];
    const node = [...$('#chat').children].find(child => child._chatTimelineMarker === marker);
    _jumpChatTimelineNode(node, marker);
}

// Полосу зовов строим здесь, а не в шаблоне: так вся фича живёт в одном файле и доезжает
// до юзера без рестарта, как и остальная статика.
function _addNotifyNav() {
    const timeline = $('#chat-timeline');
    if (!timeline || $('#chat-notify-nav')) return;
    const nav = document.createElement('div');
    nav.id = 'chat-notify-nav';
    nav.className = 'chat-timeline-user-nav is-notify-nav hidden';
    nav.innerHTML = `
        <button id="chat-notify-prev" type="button" title="${T('Previous orchestrator call')}" aria-label="${T('Previous orchestrator call')}">↑</button>
        <span id="chat-notify-count">🔔 0</span>
        <button id="chat-notify-next" type="button" title="${T('Next orchestrator call')}" aria-label="${T('Next orchestrator call')}">↓</button>`;
    timeline.prepend(nav);
}

function _addFinalNav() {
    const timeline = $('#chat-timeline');
    if (!timeline || $('#chat-final-nav')) return;
    const nav = document.createElement('div');
    nav.id = 'chat-final-nav';
    nav.className = 'chat-timeline-user-nav is-final-nav hidden';
    nav.innerHTML = `
        <button id="chat-final-prev" type="button" title="${T('Previous final response')}" aria-label="${T('Previous final response')}">↑</button>
        <span id="chat-final-count">🏁 0</span>
        <button id="chat-final-next" type="button" title="${T('Next final response')}" aria-label="${T('Next final response')}">↓</button>`;
    timeline.prepend(nav);
}

function initChatTimeline() {
    const chat = $('#chat');
    if (!chat || _chatTimelineObserver) return;
    _chatTimelineController = new AbortController();
    const {signal} = _chatTimelineController;
    _initChatAnswersToggle();
    _addNotifyPermissionBtn();
    _addNotifyNav();
    _addFinalNav();
    // Заводим ДО первого прохода по детям, иначе уже существующие узлы останутся без наблюдения.
    // Ловит и раскрытие/сворачивание, и догрузку картинки, и перенос текста при смене ширины.
    _chatTimelineSizeObserver = new ResizeObserver(_scheduleChatTimelineHeights);
    _chatTimelineSizeObserver.observe(chat);
    const track = $('#chat-timeline-track');
    if (track) {
        _initChatTimelineTrack(chat, track, signal);
        _chatTimelineSizeObserver.observe(track);
    }
    chat.addEventListener('load', _scheduleChatTimelineHeights, {capture: true, signal});
    chat.addEventListener('wheel', _cancelFastScrollChat, {passive: true, signal});
    chat.addEventListener('touchstart', _cancelFastScrollChat, {passive: true, signal});
    chat.addEventListener('pointerdown', _cancelFastScrollChat, {passive: true, signal});
    for (const node of chat.children) {
        _addChatTimelineMarker(node);
        _chatTimelineSizeObserver.observe(node, {box: 'border-box'});
    }
    _recomputeChatTimelineFinals();
    _syncChatTimelineControls();
    _scheduleChatTimelineHeights();
    _chatTimelineObserver = new MutationObserver(records => {
        for (const record of records) {
            for (const node of record.removedNodes) {
                if (node.nodeType !== Node.ELEMENT_NODE) continue;
                _chatTimelineSizeObserver.unobserve(node);
                _removeChatTimelineMarker(node);
            }
            for (const node of record.addedNodes) {
                if (node.nodeType !== Node.ELEMENT_NODE) continue;
                _addChatTimelineMarker(node);
                _chatTimelineSizeObserver.observe(node, {box: 'border-box'});
            }
        }
        _recomputeChatTimelineFinals();
        _syncChatTimelineControls();
        _scheduleChatTimelineHeights();
    });
    _chatTimelineObserver.observe(chat, {childList: true});
    if (track?.dataset.controlsReady) return;
    if (track) track.dataset.controlsReady = '1';
    $('#chat-user-prev')?.addEventListener('click', () => _jumpChatTimelineKind('is-user', -1));
    $('#chat-user-next')?.addEventListener('click', () => _jumpChatTimelineKind('is-user', 1));
    $('#chat-notify-prev')?.addEventListener('click', () => _jumpChatTimelineKind('is-notify', -1));
    $('#chat-notify-next')?.addEventListener('click', () => _jumpChatTimelineKind('is-notify', 1));
    $('#chat-final-prev')?.addEventListener('click', () => _jumpChatTimelineKind('is-final', -1));
    $('#chat-final-next')?.addEventListener('click', () => _jumpChatTimelineKind('is-final', 1));
}

function _prepareChatAnchorRestore(enable = true) {
    clearTimeout(window._scrollResetTimer);
    if (_chatReadCaptureRaf) {
        cancelAnimationFrame(_chatReadCaptureRaf);
        _chatReadCaptureRaf = null;
    }
    _chatUserScrolledSinceLoad = _userScrolled = _chatEndIntent = false;
    const key = _chatPositionKey();
    const afterId = enable ? _chatReadReceipt(key) : null;
    _pendingChatRestore = afterId ? {key, afterId} : null;
    _chatHasNewBelow = false;
    const button = $('#chat-jump-latest');
    if (button) {
        button.classList.add('hidden');
        button.classList.remove('has-unread');
        button.dataset.unreadCount = '0';
    }
}

function _chatLogView() {
    return typeof chatLogs === 'undefined' ? null : chatLogs[selectedAgent];
}

function _createUnreadDivider() {
    const divider = document.createElement('div');
    divider.className = 'chat-unread-divider';
    divider.setAttribute('role', 'separator');
    return divider;
}

function _placeUnreadDivider(chat, afterId) {
    const staged = chat.querySelector(':scope > .chat-unread-divider');
    const meta = _chatLogView();
    const nodes = _chatStampedNodes(chat, Boolean(meta?.expandedUnread));
    const unread = node => _chatReadAnchorId(node, true) > afterId;
    const firstUnread = nodes.find(unread) || (meta?.unreadAfter && _chatStampedNodes(chat, true).find(unread));
    const olderThanWindow = meta?.unreadAfter ? meta.unreadGap
        : Boolean(firstUnread && firstUnread === nodes[0] && (meta?.firstId == null || afterId < meta.firstId));
    if (!firstUnread && !olderThanWindow) {
        staged?.remove();
        return null;
    }
    const divider = staged || _createUnreadDivider();
    if (olderThanWindow) divider.dataset.olderThanWindow = '1';
    else delete divider.dataset.olderThanWindow;
    divider.textContent = olderThanWindow ? T('Unread messages (above loaded window)') : T('Unread messages');
    chat.insertBefore(divider, firstUnread || chat.firstChild);
    return divider;
}

function _scrollToUnreadDivider(chat, divider, prevReadNode, olderThanWindow) {
    if (!chat || !divider) return;
    const maxScroll = Math.max(0, chat.scrollHeight - chat.clientHeight);
    if (olderThanWindow) {
        chat.scrollTop = 0;
        return;
    }
    const chatRect = chat.getBoundingClientRect();
    const dividerTop = divider.getBoundingClientRect().top - chatRect.top + chat.scrollTop;
    let contextAbove = 12;
    if (prevReadNode) {
        const prevHeight = prevReadNode.getBoundingClientRect().height;
        const maxPeek = Math.max(40, Math.floor(chat.clientHeight * 0.35));
        contextAbove = Math.min(Math.max(prevHeight + 8, 12), maxPeek);
    }
    const target = Math.max(0, Math.min(maxScroll, Math.round(dividerTop - contextAbove)));
    chat.scrollTop = target;
}

function _restoreChatAnchor(key) {
    if (!key || key !== _chatPositionKey()) return false;
    const chat = $('#chat');
    if (!chat) return false;
    const pending = _pendingChatRestore && _pendingChatRestore.key === key ? _pendingChatRestore : null;
    if (!pending) return false;
    _pendingChatRestore = null;
    const divider = _placeUnreadDivider(chat, pending.afterId);
    if (!divider) {
        _scrollChatToBottom();
        scrollAfterLoad = false;
        _captureChatReadFrontier();
        return false;
    }
    _scrollToUnreadDivider(chat, divider, _prevVisibleChatNode(divider), divider.dataset.olderThanWindow === '1');
    _atBottomCache = null;
    scrollAfterLoad = false;
    const unreadBelow = _countUnreadBelowViewport(chat);
    _chatFollow = unreadBelow === 0 && chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2;
    _chatHasNewBelow = unreadBelow > 0;
    _syncChatJumpButton();
    if (_chatIsDocumentVisible()) _scheduleChatReadCapture();
    return true;
}

function _scheduleChatInitialSettle() {
    const key = _chatPositionKey();
    clearTimeout(window._scrollResetTimer);
    window._scrollResetTimer = setTimeout(() => {
        if (key !== _chatPositionKey()) return;
        scrollAfterLoad = false;
        const restored = _restoreChatAnchor(key);
        if (!restored && _chatIsDocumentVisible()) {
            _captureChatReadFrontier();
        }
        _syncChatJumpButton();
    }, 500);
}

// === Актуальный snapshot истории чата ===
// Only the server tail can confirm a preview and authorize the live cursor.
const _sessionIds = {};  // _chatPositionKey() -> session.id, сверяется с handshake SSE
// The initial tail stays at 100 raw rows, with a separate cap on each row.
const _CHAT_PAGE = 100;
const _CHAT_ROW_CAP = 16384;

function initChatPositionMemory() {
    const chat = $('#chat');
    const button = $('#chat-jump-latest');
    if (!chat || !button || chat.dataset.positionReady === '1') return;
    chat.dataset.positionReady = '1';
    chat.classList.add('chat-scroller');
    chat._positionController = new AbortController();
    const {signal} = chat._positionController;
    // Returns true when the view is being replaced by a fresh tail.
    const followReader = () => {
        if (_chatEndIntent) _releaseUnreadGap(chat);
        if (chat._deferredTail && chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 2) {
            _captureChatReadFrontier();
            if (_refreshDeferredChatTail(chat)) return true;
        }
        _chatFollow = _chatReaderCanFollow(chat);
        _collapseLoadedArchiveAtBottom(chat);
        return false;
    };
    chat.addEventListener('scroll', () => {
        _atBottomCache = null;   // положение изменилось — кеш кадра больше не годится
        if (_TG_READ_ACK_ENABLED && !_tgReadAtBottom(chat)) _leaveTgReadView();
        // Состояние следования меняет ТОЛЬКО ввод юзера (см. _userScrolled ниже).
        // По любому событию scroll его пересчитывать нельзя: браузерный scroll
        // anchoring сам подкручивает позицию при изменении высоты над вьюпортом и шлёт
        // такое же событие. Замер: высота +1326 px, scrollTop уехал +328 САМ, и
        // следование выключалось на ровном месте. Кнопку и отметку прочтения обновляем
        // в любом случае.
        if (_userScrolled) {
            if (followReader()) return;
            // One key press or drag sends many scroll events, so the input lasts until scrollend.
            if (!('onscrollend' in chat)) _userScrolled = _chatEndIntent = false;
        }
        _syncChatJumpButton();
        _scheduleChatReadCapture();
    }, {passive: true, signal});
    chat.addEventListener('scrollend', () => {
        if (!_userScrolled) return;
        _atBottomCache = null;
        if (followReader()) return;
        _userScrolled = _chatEndIntent = false;
        _syncChatJumpButton();
        _scheduleChatReadCapture();
    }, {passive: true, signal});
    // Ввод, которым юзер двигает чат: колесо, тач, клавиши, перетаскивание полосы.
    // Отпускание кнопки/пальца тоже считаем вводом — иначе после перетаскивания
    // полосы вниз состояние осталось бы от первого события середины жеста.
    const noteInput = (endIntent, atEnd = endIntent) => {
        _userScrolled = _chatUserScrolledSinceLoad = true;
        _chatEndIntent = endIntent;
        // A window that fits the screen sends no scroll event.
        if (atEnd) _releaseUnreadGap(chat);
    };
    chat.addEventListener('wheel', event => {
        noteInput(!(event.deltaY < 0), event.deltaY > 0 && !event.ctrlKey);
    }, {passive: true, signal});
    let touchY = null;
    chat.addEventListener('touchstart', () => { touchY = null; }, {passive: true, signal});
    chat.addEventListener('touchmove', event => {
        const y = event.touches?.[0]?.clientY;
        noteInput(y < touchY && touchY !== null);
        touchY = y ?? null;
    }, {passive: true, signal});
    // After a click in the chat the page body keeps the focus, but the keys still scroll the chat.
    document.addEventListener('keydown', event => {
        const inside = chat.contains(event.target);
        if (!inside && event.target !== document.body) return;
        if (event.target.closest('input, textarea, select, [contenteditable]')
            || (event.key === ' ' && event.target.closest('button'))) return;
        const end = _CHAT_END_KEYS.has(event.key) && !(event.key === ' ' && event.shiftKey);
        if (end || event.key === ' ' || _CHAT_START_KEYS.has(event.key)) noteInput(end, end && inside);
    }, {passive: true, signal});
    chat.addEventListener('pointerdown', event => {
        // Only a press on the scrollbar can drag the view to the end.
        noteInput(event.target === chat && event.offsetX >= chat.clientWidth, false);
    }, {passive: true, signal});
    for (const type of ['touchend', 'pointerup']) {
        chat.addEventListener(type, () => {
            // pointerup/touchend приходят ПОСЛЕ последнего scroll — пересчитываем сразу,
            // иначе состояние осталось бы от середины жеста. A flick keeps scrolling after
            // touchend, so there the input lasts until scrollend.
            _chatUserScrolledSinceLoad = true;
            if (type === 'pointerup') _userScrolled = false;
            _chatFollow = _chatReaderCanFollow(chat);
            _collapseLoadedArchiveAtBottom(chat);
            _syncChatJumpButton();
        }, {passive: true, signal});
    }
    // Высота растёт не только от новых узлов: поток дописывает текст в УЖЕ вставленный
    // блок инструмента, картинки и подсветка кода дорастают после вставки. На таких
    // изменениях никто не прижимал низ — замер на живом потоке: 44 строки, высота
    // 13583 → 14691, а вид уехал на 716 px от низа (то же самое и в main, это не
    // регрессия #59, а вторая половина той же задачи).
    const mutation = new MutationObserver(() => _keepPinnedIfFollowing());
    mutation.observe(chat, {childList: true, subtree: true, characterData: true});
    signal.addEventListener('abort', () => mutation.disconnect(), {once: true});
    if (typeof ResizeObserver === 'function') {
        const resize = new ResizeObserver(() => {
            if (signal.aborted) return;
            _atBottomCache = null;
            if (_chatFollow && _chatIsDocumentVisible()) _keepPinnedIfFollowing();
            _syncChatJumpButton();
        });
        resize.observe(chat);
        signal.addEventListener('abort', () => resize.disconnect(), {once: true});
    }
    // Событие load не всплывает — отсюда capture.
    chat.addEventListener('load', _keepPinnedIfFollowing, {capture: true, signal});
    if (button.dataset.positionReady) return;
    button.dataset.positionReady = '1';
    button.addEventListener('click', _scrollChatToBottom);
    document.addEventListener('visibilitychange', () => {
        if (_chatIsDocumentVisible()) {
            _chatDocumentWasVisible = true;
            _scheduleChatReadCapture();
            _syncChatJumpButton();
        } else {
            _captureChatReadFrontier({forceWhenHiding: true});
            _chatDocumentWasVisible = false;
        }
    });
    window.addEventListener('beforeunload', () => _captureChatReadFrontier({forceWhenHiding: true}));
    window.addEventListener('pagehide', () => _captureChatReadFrontier({forceWhenHiding: true}));
    if (_TG_READ_ACK_ENABLED) {
        window.addEventListener('focus', _updateTgReadAck);
        window.addEventListener('blur', _leaveTgReadView);
        window.addEventListener('online', _updateTgReadAck);
        window.addEventListener('offline', _leaveTgReadView);
    }
}

window.compactMode = localStorage.getItem('compactToolMode') === 'true';

const _COMPOSER_DRAFTS_STORAGE_KEY = 'orchestra_composer_drafts_v1';
const _DRAFT_SAVE_DEBOUNCE_MS = 200;
const _draftScopeByAgent = new Map();
let _draftSaveTimer = null;

function _draftStorageKey(scope, agent) {
    if (!agent) return '';
    return `${scope || ''}\u0000${agent}`;
}

function _readDraftStore() {
    try {
        const raw = sessionStorage.getItem(_COMPOSER_DRAFTS_STORAGE_KEY);
        if (!raw) return {};
        const parsed = JSON.parse(raw);
        return (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) ? parsed : {};
    } catch {
        return {};
    }
}

function _writeDraftStore(store) {
    try {
        if (!store || !Object.keys(store).length) {
            sessionStorage.removeItem(_COMPOSER_DRAFTS_STORAGE_KEY);
        } else {
            sessionStorage.setItem(_COMPOSER_DRAFTS_STORAGE_KEY, JSON.stringify(store));
        }
    } catch {}
}

function _normalizeDraftEntry(entry) {
    const text = typeof entry?.text === 'string' ? entry.text : '';
    const images = Array.isArray(entry?.images) ? entry.images.filter(Boolean) : [];
    return { text, images };
}

function _isDraftNonEmpty(entry) {
    return Boolean(entry && (entry.text.length > 0 || (Array.isArray(entry.images) && entry.images.length > 0)));
}

function _setStoredDraft(scope, agent, entry) {
    const key = _draftStorageKey(scope, agent);
    if (!key) return;
    const normalized = _normalizeDraftEntry(entry);
    const store = _readDraftStore();
    if (_isDraftNonEmpty(normalized)) {
        store[key] = normalized;
    } else {
        delete store[key];
    }
    _writeDraftStore(store);
}

function _persistDraftForCurrent(entry) {
    if (!selectedAgent) return;
    _draftScopeByAgent.set(selectedAgent, currentScope || '');
    _setStoredDraft(currentScope, selectedAgent, entry);
}

function _loadDraftForCurrent() {
    if (!selectedAgent) return {};
    const scope = currentScope || '';
    if (Object.prototype.hasOwnProperty.call(drafts, selectedAgent)
        && _draftScopeByAgent.get(selectedAgent) === scope) {
        return drafts[selectedAgent] || {};
    }
    const key = _draftStorageKey(scope, selectedAgent);
    const store = _readDraftStore();
    if (key && Object.prototype.hasOwnProperty.call(store, key)) {
        const entry = _normalizeDraftEntry(store[key]);
        drafts[selectedAgent] = entry;
        _draftScopeByAgent.set(selectedAgent, scope);
        return entry;
    }
    if (Object.prototype.hasOwnProperty.call(drafts, selectedAgent)
        && !_draftScopeByAgent.has(selectedAgent)) {
        return drafts[selectedAgent] || {};
    }
    return {};
}

function _captureCurrentDraft() {
    if (!selectedAgent) return;
    const input = $('#chat-input');
    if (!input) return;
    const entry = { text: input.value, images: Array.isArray(pastedImages) ? [...pastedImages] : [] };
    drafts[selectedAgent] = entry;
    _persistDraftForCurrent(entry);
}

function _scheduleDraftPersist() {
    if (_draftSaveTimer) clearTimeout(_draftSaveTimer);
    _draftSaveTimer = setTimeout(() => {
        _draftSaveTimer = null;
        _captureCurrentDraft();
    }, _DRAFT_SAVE_DEBOUNCE_MS);
}

function persistDrafts() {
    if (_draftSaveTimer) {
        clearTimeout(_draftSaveTimer);
        _draftSaveTimer = null;
    }
    _captureCurrentDraft();
    const store = _readDraftStore();
    let changed = false;
    for (const [agent, scope] of _draftScopeByAgent.entries()) {
        if (!Object.prototype.hasOwnProperty.call(drafts, agent)) continue;
        const key = _draftStorageKey(scope, agent);
        if (!key) continue;
        const normalized = _normalizeDraftEntry(drafts[agent]);
        if (_isDraftNonEmpty(normalized)) {
            store[key] = normalized;
        } else {
            delete store[key];
        }
        changed = true;
    }
    if (changed) _writeDraftStore(store);
}

function hasUnsentDraft() {
    const input = $('#chat-input');
    if (input && input.value.trim().length > 0) return true;
    if (Array.isArray(pastedImages) && pastedImages.length > 0) return true;
    return Object.keys(_readDraftStore()).length > 0;
}

function _syncDraftAfterSend(targetScope, targetName) {
    if (!targetName) return;
    const scope = targetScope || '';
    if (targetName === selectedAgent && scope === (currentScope || '')) {
        const input = $('#chat-input');
        const entry = {
            text: input ? input.value : '',
            images: Array.isArray(pastedImages) ? [...pastedImages] : [],
        };
        if (_isDraftNonEmpty(entry)) {
            drafts[targetName] = entry;
        } else {
            delete drafts[targetName];
        }
        _draftScopeByAgent.set(targetName, scope);
        _setStoredDraft(scope, targetName, entry);
        return;
    }
    if (Object.prototype.hasOwnProperty.call(drafts, targetName)
        && (!_draftScopeByAgent.has(targetName) || _draftScopeByAgent.get(targetName) === scope)) {
        const entry = _normalizeDraftEntry(drafts[targetName]);
        _setStoredDraft(scope, targetName, entry);
    }
}

window.App = Object.assign(window.App || {}, {
    persistDrafts,
    hasUnsentDraft,
    syncDraftAfterSend: _syncDraftAfterSend,
});

function saveDraft() {
    if (selectedAgent) {
        drafts[selectedAgent] = { text: $('#chat-input').value, images: [...pastedImages] };
        if (typeof _persistDraftForCurrent === 'function') _persistDraftForCurrent(drafts[selectedAgent]);
    }
}
function restoreDraft() {
    const d = (typeof _loadDraftForCurrent === 'function' ? _loadDraftForCurrent() : drafts[selectedAgent]) || {};
    $('#chat-input').value = d.text || '';
    clearPastePreview({preserveActiveUploads: true});
    if (d.images && d.images.length) {
        pastedImages = [...d.images];
        d.images.forEach(url => showImagePreview(url));
    }
    if (typeof _syncComposerUploadsForSession === 'function') {
        _syncComposerUploadsForSession(currentScope, selectedAgent);
    }
    _noteDraftRestored();
}


document.addEventListener('DOMContentLoaded', () => {
    _loadAmbientThemes().catch(() => {});
    initResizableFilePanel();
    switchLeftTab('projects');
    const attachments = $('#chat-attachments');
    $('#attach-btn')?.addEventListener('click', () => {
        if (!$('#chat-input').disabled) attachments.click();
    });
    attachments?.addEventListener('change', () => {
        if (attachments.files.length && !$('#chat-input').disabled) {
            void _handleChatDrop($('#chat-input'), attachments);
        }
        attachments.value = '';
    });
    $('#mobile-stop')?.addEventListener('click', () => $('#stop-btn').click());
    window.OrchestraOwnerActivity?.init();
    $('#send-btn').addEventListener('click', sendChat);
    $('#codex-speed-toggle')?.addEventListener('click', changeCodexSpeed);
    const mobileModel = window.matchMedia('(max-width: 768px)');
    placeAgentModel(mobileModel);
    mobileModel.addEventListener('change', placeAgentModel);
    $('#send-after-turn-btn').addEventListener('click', () => sendChat({afterTurn: true}));
    $('#stop-btn').addEventListener('click', stopAgent);
    $('#chat-input').addEventListener('keydown', (e) => {
        window.OrchestraOwnerActivity?.noteActivity('dashboard_typing');
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(); }
    });
    $('#chat-input').addEventListener('paste', handlePaste);
    $('#chat-input').addEventListener('input', () => {
        window.OrchestraOwnerActivity?.noteActivity('dashboard_typing');
        const text = $('#chat-input').value;
        const container = $('#paste-preview');
        if (container) {
            for (const w of [...container.querySelectorAll('[data-url]')]) {
                const fp = w.dataset.filePath || w.dataset.url;
                if (!text.includes(fp)) {
                    w.remove();
                    pastedImages = pastedImages.filter(u => u !== w.dataset.url);
                }
            }
            if (!container.children.length) container.remove();
        }
        _scheduleDraftPersist();
    });
    window.addEventListener('beforeunload', () => persistDrafts());
    window.addEventListener('pagehide', () => persistDrafts());
    const _rh = $('#input-resize-handle');
    if (_rh) {
        const _ta = $('#chat-input');
        let _ry, _rh0;
        _rh.addEventListener('mousedown', (e) => {
            _ry = e.clientY;
            _rh0 = _ta.offsetHeight;
            const onMove = (e) => { _ta.style.height = Math.max(40, Math.min(300, _rh0 + (_ry - e.clientY))) + 'px'; };
            const onUp = () => { document.removeEventListener('mousemove', onMove); document.removeEventListener('mouseup', onUp); };
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
            e.preventDefault();
        });
    }
    $('#orch-picker').addEventListener('change', onOrchestratorChange);
    $('#new-orch-btn').addEventListener('click', () => {
        $('#new-orch-modal').classList.remove('hidden');
        $('#new-orch-modal').classList.add('flex');
        $('#project-picker').classList.add('hidden');
        loadProfilesDropdown();
        loadPipelinesDropdown();
        loadModels();
        $('#orch-cwd').focus();
    });
    $('#orch-pipeline').addEventListener('change', populateRoleDropdown);
    $('#modal-close').addEventListener('click', closeModal);
    $('#new-orch-modal').addEventListener('click', (e) => {
        if (e.target === $('#new-orch-modal')) closeModal();
    });
    $('#create-orch-btn').addEventListener('click', createOrchestrator);
    $('#orch-cwd').addEventListener('input', () => {
        const path = $('#orch-cwd').value.trim();
        if (path && !$('#orch-name').value.trim()) {
            $('#orch-name').value = autoNameFromPath(path);
        }
    });
    $('#orch-cwd').addEventListener('change', () => {
        const path = $('#orch-cwd').value.trim();
        if (path) $('#orch-name').value = autoNameFromPath(path);
    });
    // Account models and scope pins depend on the project path.
    $('#orch-cwd').addEventListener('input', _refreshOrchModelChoices);
    $('#orch-cwd').addEventListener('change', _refreshOrchModelChoices);
    $('#browse-btn')?.addEventListener('click', showProjectPicker);
    initTabContextMenu();
    initHiddenTabsBtn();
    initChatDrop();
    initVoiceInput();
    initChatPositionMemory();
    initChatTimeline();
    $('#logout-btn')?.addEventListener('click', () => _resetChatAuth(), {capture: true});
    $('#restart-btn').addEventListener('click', restartServer);
    // Client modal (available with auth)
    const clientBtn = document.getElementById('client-btn');
    if (clientBtn) clientBtn.addEventListener('click', openClientModal);
    const clientClose = document.getElementById('client-modal-close');
    if (clientClose) clientClose.addEventListener('click', closeClientModal);
    const clientModal = document.getElementById('client-modal');
    if (clientModal) clientModal.addEventListener('click', (e) => { if (e.target === clientModal) closeClientModal(); });
    initProfilesManager();
    $('#orch-name')?.addEventListener('keydown', (e) => { if (e.key === 'Enter') createOrchestrator(); });
    $('#orch-cwd')?.addEventListener('keydown', (e) => { if (e.key === 'Enter') { if (!$('#orch-name').value.trim()) $('#orch-name').value = autoNameFromPath($('#orch-cwd').value); $('#orch-name').focus(); }});
    $('#view-prompt-btn').addEventListener('click', openPromptModal);
    $('#compact-btn').addEventListener('click', compactAgent);
    $('#restart-cli-btn').addEventListener('click', restartCli);
    $('#clear-session-btn')?.addEventListener('click', clearSession);
    $('#prompt-modal-close').addEventListener('click', closePromptModal);
    $('#prompt-modal').addEventListener('click', (e) => { if (e.target === $('#prompt-modal')) closePromptModal(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closePromptModal(); closeFilePreview(); closeModal(); closeClientModal(); } });
    const compactBtn = $('#compact-toggle-btn');
    if (compactBtn) {
        const syncCompactButton = () => {
            compactBtn.textContent = window.compactMode ? T('📋 Compact') : T('📄 Normal');
            compactBtn.title = window.compactMode
                ? T('Tool view: compact. Switch to normal view')
                : T('Tool view: normal. Switch to compact view');
            compactBtn.setAttribute('aria-pressed', String(window.compactMode));
        };
        syncCompactButton();
        compactBtn.addEventListener('click', () => {
            _captureChatReadFrontier();
            window.compactMode = !window.compactMode;
            localStorage.setItem('compactToolMode', window.compactMode);
            syncCompactButton();
            _showChatFor(selectedAgent, currentScope);  // перерисовать всё в новом режиме
        });
    }
    const openFolderBtn = $('#open-folder-btn');
    if (openFolderBtn) {
        openFolderBtn.addEventListener('click', () => {
            if (currentScope) fetch('/api/open-folder', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({path: currentScope}) });
        });
    }
    loadModels();
    loadOrchestrators();
    _initPollingVisibility();
    scheduleRefresh();
    initFilePreviewModal();
    initUsageBar();
    QuotaPanel.init();
    Connection.init();
});

let eventSource = null;

const _POLL_MAX_BACKOFF_MS = 120000;
// Ширина разведения фаз. Меньше самого частого интервала (3 с), чтобы сдвиг не
// превращался в заметную задержку обновления.
const _POLL_PHASE_SPREAD_MS = 900;
const _pollers = new Map();
const _pollTimers = new Map();
const _pollInFlight = new Map();
const _pollFailures = new Map();

function _pollCanRun() {
    return !document.hidden && navigator.onLine !== false;
}

// Фазовый сдвиг: у поллеров базы кратны друг другу (3000/5000/8000/10000/15000/60000),
// поэтому они регулярно совпадают и бьют пачкой в шесть соединений браузера, одно из
// которых навсегда держит SSE. Сдвиг детерминирован по имени ключа — он не «размазывает
// случайностью», а разводит поллеры по постоянным фазам, так что совпадение перестаёт
// быть периодическим. Замер 21.08: сам туннель прогоняет 20 параллельных запросов за
// 0.43 с, то есть узкое место — одновременность, а не канал.
function _pollPhase(key) {
    let h = 0;
    for (let i = 0; i < key.length; i++) h = (h * 31 + key.charCodeAt(i)) | 0;
    return Math.abs(h) % _POLL_PHASE_SPREAD_MS;
}

function _pollDelay(key, base) {
    const failures = _pollFailures.get(key) || 0;
    if (failures) return Math.min(base * (2 ** failures), _POLL_MAX_BACKOFF_MS);
    return base + _pollPhase(key);
}

function _pollNoteFailure(key, error) {
    if (!key || !error) return;
    const transient = navigator.onLine === false
        || ['TimeoutError', 'TypeError', 'AbortError'].includes(error.name)
        || (Number(error.status) >= 500 && Number(error.status) < 600);
    if (transient) _pollFailures.set(key, Math.min((_pollFailures.get(key) || 0) + 1, 8));
}

function _pollNoteSuccess(key) {
    if (key) _pollFailures.delete(key);
}

function _pollCoalesce(key, fn) {
    if (_pollInFlight.has(key)) return _pollInFlight.get(key);
    const request = Promise.resolve().then(fn).finally(() => _pollInFlight.delete(key));
    _pollInFlight.set(key, request);
    return request;
}

function _pollStop(key) {
    const timer = _pollTimers.get(key);
    if (timer) clearTimeout(timer);
    _pollTimers.delete(key);
    _pollers.delete(key);
}

function _pollSchedule(key, immediate = false) {
    const poller = _pollers.get(key);
    const requestKey = `poller:${key}`;
    if (!poller || !_pollCanRun() || _pollTimers.has(key) || _pollInFlight.has(requestKey)) return;
    const delay = immediate ? 0 : _pollDelay(key, poller.base);
    _pollTimers.set(key, setTimeout(async () => {
        _pollTimers.delete(key);
        if (!_pollCanRun()) return;
        try { await _pollCoalesce(requestKey, poller.fn); } catch (e) { _pollNoteFailure(key, e); }
        _pollSchedule(key);
    }, delay));
}

function _pollWake(key) {
    const timer = _pollTimers.get(key);
    if (timer) clearTimeout(timer);
    _pollTimers.delete(key);
    _pollSchedule(key, true);
}

function _pollRegister(key, fn, base, immediate = true) {
    _pollers.set(key, {fn, base});
    _pollSchedule(key, immediate);
}

function _pollWakeAll() {
    if (!_pollCanRun()) return;
    for (const key of _pollers.keys()) _pollWake(key);
    try { window._retryOfflineQueues?.(); } catch {}
    if (!currentScope && typeof loadOrchestrators === 'function') {
        void loadOrchestrators();
    } else if (selectedAgent && currentScope) {
        const showingOffline = $('#chat')?.dataset?.offlineSnapshot === '1';
        if ((!_chatSnapshotReady || showingOffline) && !_chatLoading) {
            void _showChatFor(selectedAgent, currentScope, {preserveExisting: true});
        } else if (!eventSource) {
            connectSSE();  // the tab or network came back: skip the remaining delay
        }
    }
}

window._resetPollBackoff = function _resetPollBackoff() {
    _pollFailures.clear();
    _pollWakeAll();
};

function _initPollingVisibility() {
    const pause = () => {
        for (const timer of _pollTimers.values()) clearTimeout(timer);
        _pollTimers.clear();
    };
    let resuming = false;
    const resume = () => {
        if (!_pollCanRun() || resuming) return;
        resuming = true;
        Promise.resolve().then(() => { resuming = false; });
        _pollFailures.clear();
        // A pre-sleep fetch can still own the poller until its timeout fires.
        if (currentScope && refreshInProgress) void refreshSessions({force: true});
        if (selectedAgent && currentScope && _chatLoading && $('#chat')?.dataset.offlineSnapshot === '1') {
            void _showChatFor(selectedAgent, currentScope, {preserveExisting: true});
        }
        _pollWakeAll();
        if (typeof _modelsLoaded !== 'undefined' && !_modelsLoaded) void loadModels();
        if (typeof _usageError !== 'undefined' && _usageError) void fetchUsage();
    };
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) pause();
        else resume();
    });
    window.addEventListener('offline', pause);
    window.addEventListener('online', resume);
}

function scheduleRefresh() {
    _pollRegister('sessions', refreshSessions, 3000);
    // Refresh the full tab list to discover orchestrators added or removed elsewhere.
    _pollRegister('orchestrators', loadOrchestrators, 60000, false);
    _pollRegister('stream-freshness', _checkStreamFreshness, 5000, false);
    _pollRegister('chat-snapshots', _flushChatOfflineSnapshots, _CHAT_OFFLINE_FLUSH_MS, false);
}

// Чей журнал сейчас в #chat. Сверяется с тем, что называет поток: сервер разрешает
// name+scope в session_id сам, и только он знает правду. Раньше здесь была проверка
// против _sessionIds, но она зависела от того, успел ли вернуться фоновый опрос
// (при TTFB до 4 с он в полёте почти всегда) — гонку выиграть нельзя, можно только
// перестать от неё зависеть.
let _chatSessionId = null;

// Поток говорит, что показываем чужую сессию: агента убили и подняли заново, или наша
// карта устарела. Стираем чат и грузим историю правильной сессии — молчать тут нельзя,
// иначе к старой истории допишется чужой хвост.
function _onForeignSession(agent, realId) {
    console.warn(`[chat] поток отдаёт сессию ${realId}, а показана ${_chatSessionId} — перезагружаю ${agent}`);
    if (eventSource) { eventSource.close(); eventSource = null; }
    _forgetChatSession(currentScope, agent);
    _saveChatOfflineSnapshot(currentScope, agent, []);
    _sessionIds[_chatPositionKey(currentScope, agent)] = realId;
    _chatSessionId = realId;
    _showChatFor(agent, currentScope, {restoreUnread: false});
}

// Пока история едет, eventSource намеренно null. Восстановительные вызовы connectSSE
// (фоновый опрос в refreshSessions, переподключение по ошибке) в этот момент открыли бы
// поток с after_id=0 — сервер выслал бы всю историю ещё раз, вторым несжатым потоком.
// Ловилось не всегда: зависит от того, попал ли трёхсекундный опрос в эту паузу.
let _chatLoading = false;

// SSE reconnects on error — server may restart mid-session, don't lose the log stream.
// _scheduleChatReconnect is the only delayed reconnect. The count drops only after the
// stream itself delivers something beyond the handshake: an opened socket or a healthy
// REST endpoint proves nothing about this stream.
let _sseErrorCount = 0;
// The server sends a frame at least every 15 s, or a __heartbeat when idle. Two missed
// intervals mean the socket is dead even if the browser still reports it as open.
const _SSE_STALE_MS = 30000;
let _sseHeartbeats = false;  // older servers stay silent when idle, so arm only after one

function _closeEventSource({reconnect = false} = {}) {
    clearTimeout(_notifyArmTimer);
    _notifyLiveArmed = false;
    clearTimeout(_chatReconnectTimer);
    _chatReconnectTimer = null;
    if (eventSource) {
        eventSource._intentionalClose = true;
        eventSource.close();
        eventSource = null;
    }
    if (!reconnect) _sseErrorCount = 0;
    return _sseErrorCount;
}

function _scheduleChatReconnect() {
    clearTimeout(_chatReconnectTimer);
    // A hidden or offline tab retries at the slowest pace. Returning to it reconnects at once.
    const attempt = _pollCanRun() ? _sseErrorCount : Infinity;
    _chatReconnectTimer = setTimeout(() => {
        _chatReconnectTimer = null;
        connectSSE();
    }, Connection.retryDelay(attempt));
}

function _dropChatStream(source) {
    source._intentionalClose = true;
    source.close();
    eventSource = null;
    // Одиночный обрыв потока (сон вкладки, прокси) — тихий переподключ; баннер только после серии.
    _sseErrorCount += 1;
    // A stream that opened and then closed still slows the retries, but it is not an outage.
    if (_sseErrorCount >= 3 && !source._opened && !document.hidden) {
        Connection.failPoll(source._path, new TypeError('SSE disconnected'));
    }
    _scheduleChatReconnect();
}

function _checkStreamFreshness() {
    const source = eventSource;
    if (!source || !(Date.now() - source._frameAt > _SSE_STALE_MS)) return;
    // Without heartbeats only a stream that never answered is suspect.
    if (source._answered && !_sseHeartbeats) return;
    _sseHeartbeats = false;  // re-armed by the next one, in case the server was rolled back
    console.warn('[chat] stream went silent, reconnecting');
    _dropChatStream(source);
}

function connectSSE(fromHistoryLoad) {
    if (_chatLoading && !fromHistoryLoad) return;
    const ready = selectedAgent && currentScope && _chatSnapshotReady;
    const reconnectErrors = _closeEventSource({reconnect: true});
    if (!ready) return;
    const targetAgent = selectedAgent;
    const targetScope = currentScope;
    const targetGeneration = _chatLoadGeneration;
    const lastId = chatLogs[selectedAgent]?.lastId || 0;
    // Пустая подтверждённая история — валидный snapshot. limit остаётся страховкой от
    // сообщения, вставленного между SELECT snapshot и подключением потока.
    const limitParam = lastId === 0 ? `&limit=${_CHAT_PAGE}` : '';
    _armCallNotifications(lastId);
    const path = `/api/sessions/${encodeURIComponent(selectedAgent)}/stream`;
    const url = `${path}?scope=${encodeURIComponent(currentScope)}&after_id=${lastId}${limitParam}`;
    const source = new EventSource(url);
    source._path = path;
    source._frameAt = Date.now();
    eventSource = source;
    source.onmessage = (event) => {
        if (eventSource !== source
            || selectedAgent !== targetAgent
            || currentScope !== targetScope
            || targetGeneration !== _chatLoadGeneration) return;
        try {
            source._frameAt = Date.now();
            source._answered = true;
            const l = JSON.parse(event.data);
            // The handshake precedes any proof that the stream can deliver.
            if (l.type !== '__session') _sseErrorCount = 0;
            if (l.type === '__heartbeat') _sseHeartbeats = true;
            // Живые куски стрима идут без session_id — их пропускаем, их финал придёт
            // строкой журнала, и вот она уже будет подписана.
            if (l.session_id) {
                if (_chatSessionId && l.session_id !== _chatSessionId) return _onForeignSession(targetAgent, l.session_id);
                if (!_chatSessionId) _chatSessionId = l.session_id;
            }
            if (l.agent_status) {
                _applyLiveAgentStatus(targetAgent, l.agent_status);
                liveAgentStatus(l.agent_status);
                // No field: the session is not loaded, so nothing can be compacting.
                if (typeof applyCompactionState === 'function') applyCompactionState(targetAgent, l.compaction || null);
            }
            else if (Number.isFinite(l.id)) _wakeStatusRefreshFromStream();
            _refreshContextAfterCompact(targetAgent, l);
            if (l.type === '__session') {  // рукопожатие: сессию уже сверили выше
                source._sessionReceived = true;
                if (typeof applyPendingToolWait === 'function') applyPendingToolWait(targetAgent, l.pending_tool_wait, l.server_time);
                return;
            }
            if (l.type === '__heartbeat') return;
            // Keep the row before the replay cursor passes it. If rendering fails, the
            // next opening of this chat still has it.
            if (Number.isFinite(l.id)) {
                _cacheChatLiveRow(l);
                _appendChatOfflineSnapshot(targetScope, targetAgent, l);
            }
            try {
                if (l.type !== 'user_message' || !_reconcileLocalMessage(l)) {
                    if (l.type === 'user_message') _reconcilePendingSendOnEcho(targetScope, targetAgent, l);
                    addChatEntry(l.type, l.content, l.ts, null, l);
                }
            } catch (e) {
                $('#chat')._trimmed = true;  // an incomplete frame is rebuilt, never reused
                console.warn(`SSE render ${l.type} ${l.id ?? ''}:`, e);
            }
            if (!chatLogs[selectedAgent]) chatLogs[selectedAgent] = _newChatLogState();
            // Live stream partials carry no id — skip id bookkeeping for them
            if (Number.isFinite(l.id)) {
                if (l.id > chatLogs[selectedAgent].lastId) {
                    chatLogs[selectedAgent].lastId = l.id;
                }
                if (chatLogs[selectedAgent].firstId === null || l.id < chatLogs[selectedAgent].firstId) {
                    chatLogs[selectedAgent].firstId = l.id;
                }
            }
            // Advance the reconnect cursor without affecting read receipts or the jump button.
            if (l.type === 'cache_bust_detected') return;
            _maybeNotifyCall(l, targetAgent);
            if (Number.isFinite(l.id)) {
                const isVisibleReply = typeof _isVisibleReplyLogRow === 'function' && _isVisibleReplyLogRow(l);
                const activeOrch = orchData.find(o => o.scope === currentScope && o.name === selectedAgent);
                if (activeOrch && (_chatFollow && _chatIsDocumentVisible() && _chatAtBottom())) {
                    _recordScopeSeen(currentScope, activeOrch, l.id, _coveredReplyLogId(activeOrch, isVisibleReply ? l.id : null));
                } else if (activeOrch && !isVisibleReply && l.id >= chatLogs[selectedAgent].lastId) {
                    _recordScopeSeen(currentScope, activeOrch, l.id, null);
                }
            }
            _atBottomCache = null;
            // Следуем за новыми сообщениями ТОЛЬКО если юзер внизу, вкладка видима и
            // автоследование включено. Иначе не утаскиваем скролл и обновляем счётчик непрочитанных.
            if (_chatFollow && _chatIsDocumentVisible() && _chatAtBottom()) {
                $('#chat').scrollTop = $('#chat').scrollHeight;
                _scheduleChatReadCapture();
            } else {
                const isReminder = typeof _isPostCompactReminder === 'function'
                    && _isPostCompactReminder(l.type, l.content);
                if (Number.isFinite(l.id) && !isReminder) _markChatHasNewBelow(l.type);
                else _syncChatJumpButton();
            }
            if (scrollAfterLoad) _scheduleChatInitialSettle();
        } catch (e) { console.warn('SSE parse:', e); }
    };
    source.onopen = () => {
        if (eventSource !== source) return;
        source._frameAt = Date.now();
        source._opened = true;
        if (typeof Connection?.ok === 'function') Connection.ok(url);
        // Healthy streams can reconnect frequently behind a proxy. Only
        // supersede the normal poll schedule if session data actually stalled.
        if (reconnectErrors && _pollCanRun() && Connection.state?.phase !== 'recovering'
            && (_pollFailures.has('sessions') || Connection.state?.stale?.has('sessions')
                || Connection.state?.failures?.has('/api/sessions') || Connection.state?.failures?.has('/api/stats'))) {
            void refreshSessions({force: true});
        }
        if (window._hasActiveRestartPendingBanner?.()) void checkPendingRestart();
    };
    source.onerror = () => {
        source.close();
        // Закрытый старый EventSource иногда успевает прислать onerror уже после A→B.
        // Он не имеет права закрыть новый поток через глобальную переменную.
        if (source._intentionalClose || eventSource !== source) return;
        _dropChatStream(source);
    };
}

function _addLoadMoreBtn() {
    if ($('#load-more-btn')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'load-more-btn';
    btn.className = 'chat-load-more w-full text-xs text-slate-500 hover:text-indigo-300 py-2 text-center cursor-pointer select-none';
    btn.textContent = T('▲ Load previous 100');
    btn.addEventListener('click', loadMoreLogs);
    $('#chat').prepend(btn);
}
function updateLoadMoreBtn() {
    const meta = chatLogs[selectedAgent];
    const canLoadOlder = meta?.canLoadOlder ?? Boolean(meta?.firstId);
    if (!meta?.firstId || !canLoadOlder || meta.olderPageLoaded) {
        const existing = $('#load-more-btn');
        if (existing) existing.remove();
        return;
    }
    _addLoadMoreBtn();
}

const _OLDER_PAGE_SIZE = 100;
function loadMoreLogs() {
    // A link and the history button can request the same page concurrently.
    const meta = _chatLogView();
    if (!meta) return;
    return meta.olderRequest ??= _loadOlderChatPage().finally(() => { delete meta.olderRequest; });
}

async function _loadOlderChatPage() {
    if (!selectedAgent || !currentScope) return;
    const targetAgent = selectedAgent;
    const targetScope = currentScope;
    const targetGeneration = _chatLoadGeneration;
    const firstId = chatLogs[targetAgent]?.firstId;
    if (!firstId) return;
    const btn = $('#load-more-btn');
    if (btn?.disabled || $('#chat')?.inert || $('#chat')?.dataset.offlineSnapshot === '1') return;
    if (btn) { btn.textContent = T('⏳ Loading previous messages…'); btn.disabled = true; }
    try {
        const q = new URLSearchParams({
            scope: targetScope,
            before_id: String(firstId),
            limit: String(_OLDER_PAGE_SIZE),
            compact_tools: '1',
            cap: String(_CHAT_ROW_CAP),
        });
        const logs = await api(
            `/api/sessions/${encodeURIComponent(targetAgent)}/logs?${q}`,
            {
                signal: _chatLoadController?.signal,
                priority: 'critical',
                optional: true,
                cache: 'no-store',
            },
        );
        if (!_chatLoadIsCurrent(targetGeneration, targetAgent, targetScope)) return;
        if (!Array.isArray(logs)) throw new TypeError('older chat history response is not an array');
        if (_chatSessionId && logs.some(row => row.session_id && row.session_id !== _chatSessionId)) {
            _saveChatOfflineSnapshot(targetScope, targetAgent, []);
            _forgetChatSession(targetScope, targetAgent);
            return _showChatFor(targetAgent, targetScope, {restoreUnread: false});
        }
        if (chatLogs[targetAgent].unreadGap && !_isChatHistoryPage(logs, _chatSessionId, firstId)) {
            throw new TypeError('Invalid older chat page');
        }
        // A full page means older rows may remain: the button comes back for the next page.
        const exhausted = logs.length < _OLDER_PAGE_SIZE;
        const meta = chatLogs[targetAgent];
        meta.olderPageLoaded = exhausted;
        const chat = $('#chat');
        const top = chat.getBoundingClientRect().top;
        const visible = [...chat.children].find(node => node !== btn && node.getBoundingClientRect().bottom > top);
        const offset = visible?.getBoundingClientRect().top;
        if (btn) btn.remove();
        // Пока юзер читает загруженный архив, нельзя возвращать обычный потолок: ветка
        // detached режет lastChild, то есть именно текущий хвост и новые SSE-сообщения.
        // Держим архив + прежний хвост + запас на 200 живых карточек. Когда юзер вернётся
        // вниз, _collapseLoadedArchiveAtBottom срежет старое СВЕРХУ до обычного лимита.
        _chatTrimLimit = Math.max(
            _chatTrimLimit,
            chat.children.length + logs.length + MAX_CHAT_NODES,
        );
        // prepend в правильном порядке (logs уже ASC из db)
        // фиксируем anchor = текущий firstChild, вставляем все перед ним по порядку
        const anchor = chat.firstChild;
        const hadGap = meta.unreadGap;
        _replayingHistory = true;
        try {
            for (const raw of logs) {
                const l = _chatProjection(chat._snapshot, raw);
                addChatEntry(l.type, l.content, l.ts, anchor, l);
            }
        } finally {
            _replayingHistory = false;
        }
        meta.firstId = Math.min(firstId, _minFiniteRowId(logs) ?? firstId);
        meta.canLoadOlder = !exhausted && meta.firstId > 1;
        updateLoadMoreBtn();
        if (hadGap) {
            meta.unreadGap = meta.canLoadOlder && meta.firstId > meta.unreadAfter;
            _chatFollow = false;
            if (!meta.unreadGap) {
                _pendingChatRestore = {key: _chatPositionKey(), afterId: meta.unreadAfter};
                _restoreChatAnchor(_chatPositionKey());
                return;
            }
            _placeUnreadDivider(chat, meta.unreadAfter);
        }
        if (visible?.isConnected) chat.scrollTop += visible.getBoundingClientRect().top - offset;
        _atBottomCache = null;
        _syncChatJumpButton();
    } catch (e) {
        if (!_chatLoadIsCurrent(targetGeneration, targetAgent, targetScope)) return;
        if (_chatAccessDenied(e)) return _denyChatHistory(targetScope, targetAgent, e);
        if (btn) { btn.textContent = T('▲ Load previous 100'); btn.disabled = false; }
        console.warn('loadMoreLogs error:', e);
    }
}


// === Models ===
function _renderModels(data) {
    _disabledProviders = data.disabled_providers || [];
    _SCOPE_POLICIES = data.scope_policies || {};
    _modelsPayload = data;
    const models = data.models || [];
    _MODELS = models.map(m => ({ ...m, label: m.name }));
    _modelsLoaded = true;
    const select = $('#orch-model');
    if (select) {
        if (!select.dataset.modelSelectionBound) {
            select.addEventListener('change', () => {
                select.dataset.userSelectedModel = select.value;
                _renderOrchEffort(select.value);
            });
            select.dataset.modelSelectionBound = 'true';
        }
        // The new orchestrator's scope is its project path.
        const scope = $('#orch-cwd')?.value || '';
        const choices = models.filter(model => !_isModelChoiceHidden(model) && _modelAllowedInScope(model, scope));
        const selected = select.dataset.userSelectedModel;
        const explicit = choices.some(model => model.id === selected);
        if (!explicit) delete select.dataset.userSelectedModel;
        select.innerHTML = '';
        const accountGroups = new Map();
        for (const m of choices) {
            const opt = document.createElement('option');
            opt.value = m.id;
            opt.textContent = `${m.name} (${m.id})`;
            const account = _modelAccountKey(m);
            if (!account) {
                select.appendChild(opt);
                continue;
            }
            if (!accountGroups.has(account)) {
                const group = document.createElement('optgroup');
                group.label = _modelAccountTitle(m);
                accountGroups.set(account, group);
                select.appendChild(group);
            }
            accountGroups.get(account).appendChild(opt);
        }
        const preferred = explicit ? selected : data.default_orchestrator_model;
        if (choices.some(model => model.id === preferred)) select.value = preferred;
        _renderOrchEffort(select.value);
    }
    _updateProxyStatus(data.proxy_connected);
}

function _renderOrchEffort(model) {
    const input = $('#orch-effort');
    if (!input || input.type !== 'checkbox') return;
    const level = _MODELS.find(item => item.id === model)?.orchestrator_effort || '';
    if (input.dataset.model !== model || input.value !== level) input.checked = false;
    input.dataset.model = model;
    input.value = level;
    $('#orch-effort-level').textContent = level;
    $('#orch-effort-row').hidden = !level;
}

async function _loadModelsNow() {
    try {
        const data = await api('/api/models', {pollKey: 'models'});
        _renderModels(data);
        snapshotSave('models', data);
    } catch (e) {
        // Каталог моделей почти статичен — снимок тут не «может пригодиться», а закрывает
        // дыру целиком: без него пустой селектор не даёт создать оркестратора вовсе.
        console.warn(`models: ${e.name}: ${e.message}`);
        if (_modelsLoaded) return;
        const snapshot = snapshotLoad('models');
        if (snapshot) _renderModels(snapshot.data);
    }
}

function loadModels() {
    return _pollCoalesce('models-request', _loadModelsNow);
}

// === Profile / Pipeline / Role dropdowns (модалка создания корня) ===
let _pipelineRoles = {};  // карта pipeline-name → [roles]

async function loadProfilesDropdown() {
    try {
        const profiles = await api('/api/profiles');
        const select = $('#orch-profile');
        select.innerHTML = '';
        for (const p of profiles) {
            const opt = document.createElement('option');
            opt.value = p.name;
            opt.textContent = `${p.name} (${p.config_dir || T('process env')})`;
            select.appendChild(opt);
        }
        // API sorts by name (ORDER BY name), so first entry ≠ 'personal'.
        // Prefer 'personal' explicitly; fall back to whatever comes first.
        const def = profiles.find(p => p.name === 'personal') || profiles[0];
        if (def) select.value = def.name;
    } catch {}
}

async function loadPipelinesDropdown() {
    try {
        const pipelines = await api('/api/pipelines');
        const select = $('#orch-pipeline');
        select.innerHTML = '';
        _pipelineRoles = {};
        for (const p of pipelines) {
            _pipelineRoles[p.name] = p.roles || [];
            const opt = document.createElement('option');
            opt.value = p.name;
            opt.textContent = p.name;
            select.appendChild(opt);
        }
        populateRoleDropdown();
    } catch {}
}

function populateRoleDropdown() {
    const select = $('#orch-role');
    select.innerHTML = '';
    const roles = _pipelineRoles[$('#orch-pipeline').value] || [];
    for (const r of roles) {
        const opt = document.createElement('option');
        opt.value = r;
        opt.textContent = r;
        select.appendChild(opt);
    }
}

// === Modal ===
function closeModal() {
    $('#orch-effort').checked = false;
    $('#new-orch-modal').classList.add('hidden');
    $('#new-orch-modal').classList.remove('flex');
    $('#orch-error').classList.add('hidden');
}

function closePromptModal() {
    $('#prompt-modal').classList.add('hidden');
    $('#prompt-modal').classList.remove('flex');
}

async function compactAgent() {
    if (!selectedAgent || !currentScope) return;
    const scope = currentScope;
    const name = selectedAgent;
    const btn = $('#compact-btn');
    btn.disabled = true;
    btn.textContent = '⏳';
    try {
        const res = await api(`/api/sessions/${encodeURIComponent(name)}/compact`, {
            method: 'POST',
            // Native compact has a 600s backend budget; allow the response to drain.
            timeoutMs: 660000,
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({scope}),
        });
        if (res.error) throw new Error(res.error);
        _forgetChatSession(scope, name);
        delete contextCache[`${scope}:${name}`];
        if (scope === currentScope && name === selectedAgent) await fetchAgentContext(name);
        btn.textContent = '✅';
        setTimeout(() => { btn.textContent = '🗜'; btn.disabled = false; }, 1500);
    } catch (e) {
        btn.textContent = '❌';
        setTimeout(() => { btn.textContent = '🗜'; btn.disabled = false; }, 2000);
    }
}

async function restartCli() {
    if (!selectedAgent || !currentScope) return;
    if (typeof confirmStopWhileCompacting === 'function' && !confirmStopWhileCompacting()) return;
    const targetName = selectedAgent;
    const targetScope = currentScope;
    const btn = $('#restart-cli-btn');
    btn.disabled = true;
    btn.textContent = '⏳';
    try {
        const result = await api(`/api/sessions/${encodeURIComponent(targetName)}/restart-cli`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({scope: targetScope}),
        });
        if (result.unreconciled_deliveries) {
            alert(T('{name}: queue cleared. Deliveries with unknown outcome: {count}. They were NOT resent; check history before resending.', {name: targetName, count: result.unreconciled_deliveries}));
        }
        btn.textContent = '✅';
        setTimeout(() => { btn.textContent = '♻️'; btn.disabled = false; }, 1500);
    } catch (e) {
        btn.textContent = '❌';
        alert(T('{name}: CLI restart failed — {error}', {name: targetName, error: e.message || String(e)}));
        setTimeout(() => { btn.textContent = '♻️'; btn.disabled = false; }, 2000);
    }
}

async function clearSession() {
    if (!selectedAgent || !currentScope) return;
    const target = [currentScope, selectedAgent];
    if (!confirm(T('Clear session "{name}"?\n\nAgent will forget the entire conversation and start fresh.\nWorktree, branch, and prompt remain intact.', {name: selectedAgent}))) return;
    const btn = $('#clear-session-btn');
    btn.disabled = true;
    btn.textContent = '⏳';
    try {
        await api(`/api/sessions/${encodeURIComponent(selectedAgent)}/clear-session`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({scope: currentScope}),
        });
        _forgetChatSession(...target);
        btn.textContent = '✅';
        setTimeout(() => { btn.textContent = '🧹'; btn.disabled = false; }, 1500);
    } catch (e) {
        btn.textContent = '❌';
        setTimeout(() => { btn.textContent = '🧹'; btn.disabled = false; }, 2000);
    }
}

async function openPromptModal() {
    if (!selectedAgent || !currentScope) return;
    const modal = $('#prompt-modal');
    const body = $('#prompt-modal-body');
    $('#prompt-modal-name').textContent = selectedAgent;
    body.innerHTML = `<span class="text-slate-500 text-xs">${T('Loading...')}</span>`;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    try {
        const blocks = await api(`/api/sessions/${selectedAgent}/prompt-blocks?scope=${encodeURIComponent(currentScope)}`);
        if (!Array.isArray(blocks) || blocks.length === 0) {
            body.innerHTML = `<span class="text-slate-500 italic text-xs">${T('No system prompt')}</span>`;
            return;
        }
        _renderPromptBlocks(body, blocks, true);
    } catch (e) {
        body.innerHTML = `<span class="text-red-400 text-xs">${escHtml(e.message)}</span>`;
    }
}

function _renderPromptBlocks(container, blocks) {
    const TYPE_COLORS = { file: '#3b82f6', module: '#a78bfa', dynamic: '#f59e0b', skill: '#22c55e' };
    const counts = {};
    for (const b of blocks) counts[b.type] = (counts[b.type] || 0) + 1;
    const totalChars = blocks.reduce((s, b) => s + (b.size || 0), 0);
    const totalTokens = Math.round(totalChars / 4);

    let html = `<div class="pb-summary">
        <span class="pb-stat"><b>${blocks.length}</b> ${T('blocks')}</span>
        ${counts.file ? `<span class="pb-stat" style="color:#3b82f6"><b>${counts.file}</b> ${T('files')}</span>` : ''}
        ${counts.module ? `<span class="pb-stat" style="color:var(--accent-violet)"><b>${counts.module}</b> ${T('modules')}</span>` : ''}
        ${counts.dynamic ? `<span class="pb-stat" style="color:var(--warn-strong)"><b>${counts.dynamic}</b> ${T('dynamic')}</span>` : ''}
        ${counts.skill ? `<span class="pb-stat" style="color:var(--ok)"><b>${counts.skill}</b> ${T('skills')}</span>` : ''}
        <span class="pb-stat"><b>~${totalTokens >= 1000 ? (totalTokens/1000).toFixed(1)+'k' : totalTokens}</b> ${T('tokens')}</span>
    </div>`;

    blocks.forEach((b, i) => {
        const color = TYPE_COLORS[b.type] || '#64748b';
        const tokens = Math.round((b.size || 0) / 4);
        const tokStr = tokens >= 1000 ? (tokens/1000).toFixed(1)+'k' : tokens;
        html += `<div class="pb-block pb-open" style="border-left-color:${color}" data-pb-idx="${i}">
            <div class="pb-header" onclick="this.parentElement.classList.toggle('pb-open')">
                <span class="pb-chevron">▸</span>
                <span class="pb-tag" style="background:${color}22;color:${color}">${b.type}</span>
                <span class="pb-title">${escHtml(b.title)}</span>
                <span class="pb-meta">${tokStr} tok</span>
                ${b.source ? `<span class="pb-source">${escHtml(b.source)}</span>` : ''}
            </div>
            <div class="pb-body"></div>
        </div>`;
    });
    container.innerHTML = html;

    container.querySelectorAll('.pb-block').forEach((el, i) => {
        const b = blocks[i];
        const bodyEl = el.querySelector('.pb-body');
        if (b.content) {
            bodyEl.innerHTML = `<div class="markdown-body text-xs">${DOMPurify.sanitize(marked.parse(_stripXmlTags(b.content)))}</div>`;
            bodyEl.dataset.loaded = '1';
        }
        el.querySelector('.pb-header').addEventListener('click', () => {
            if (!bodyEl.dataset.loaded && b.content) {
                bodyEl.innerHTML = `<div class="markdown-body text-xs">${DOMPurify.sanitize(marked.parse(_stripXmlTags(b.content)))}</div>`;
                bodyEl.dataset.loaded = '1';
            }
        });
    });
}

function isVideoMedia(src) {
    try {
        const url = new URL(src, window.location.href);
        const path = url.searchParams.get('path') || url.pathname;
        return _isFilePreviewVideoPath(path);
    } catch {
        return false;
    }
}

function _localImageRoute(src) {
    if (typeof src !== 'string' || !src) return null;
    try {
        const url = new URL(src, window.location.href);
        if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) return null;
        if (url.pathname === '/api/files/raw' || url.pathname.startsWith('/uploads/')) return url;
    } catch {
        // The native image loader owns invalid and non-local URLs.
    }
    return null;
}

function _localMediaPath(url) {
    if (url.pathname === '/api/files/raw') return url.searchParams.get('path') || '';
    const path = url.pathname.slice('/uploads/'.length);
    try { return decodeURIComponent(path); } catch { return path; }
}

function _mediaRouteHref(url) {
    return `${url.pathname}${url.search}${url.hash}`;
}

function _fullQualityMediaUrl(src) {
    const url = _localImageRoute(src);
    if (!url?.searchParams.has('preview')) return src;
    url.searchParams.delete('preview');
    return _mediaRouteHref(url);
}

function _imageCardUrl(src) {
    const url = _localImageRoute(src);
    if (!url || url.searchParams.has('download')) return src;
    if (!/\.(png|jpe?g|gif|bmp|webp)$/i.test(_localMediaPath(url))) return src;
    url.searchParams.set('preview', '640');
    return _mediaRouteHref(url);
}

function _imageScreenUrl(src) {
    const url = _localImageRoute(src);
    if (!url || url.searchParams.has('download')) return '';
    if (!/\.(png|jpe?g|bmp|webp)$/i.test(_localMediaPath(url))) return '';
    url.searchParams.set('preview', '2560');
    return _mediaRouteHref(url);
}

function _imageOriginalDownloadUrl(src) {
    const url = _localImageRoute(src);
    if (!url || url.pathname !== '/api/files/raw') return src;
    url.searchParams.set('download', '1');
    return _mediaRouteHref(url);
}

function _loadedImagePlaceholder(sourceEl) {
    if (!sourceEl?.naturalWidth || !sourceEl.naturalHeight) return null;
    const scale = Math.min(1, 640 / Math.max(sourceEl.naturalWidth, sourceEl.naturalHeight));
    const canvas = document.createElement('canvas');
    canvas.className = 'image-preview-placeholder';
    canvas.setAttribute('aria-hidden', 'true');
    canvas.width = Math.max(1, Math.round(sourceEl.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(sourceEl.naturalHeight * scale));
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    try {
        ctx.drawImage(sourceEl, 0, 0, canvas.width, canvas.height);
    } catch {
        return null;
    }
    return canvas;
}

const _VIEWER_IMAGE_REUSE_MS = 30_000;
const _VIEWER_IMAGE_REUSE_BYTES = 8 * 1024 * 1024;
let _viewerImageCache = null;
let _viewerImageSession = null;

function _releaseViewerImageBlob(resource) {
    if (!resource.users && resource !== _viewerImageCache) URL.revokeObjectURL(resource.url);
}

function _clearViewerImageCache() {
    const resource = _viewerImageCache;
    if (!resource) return;
    _viewerImageCache = null;
    clearTimeout(resource.timer);
    resource.keeper.removeAttribute('src');
    resource.keeper = null;
    _releaseViewerImageBlob(resource);
}

function _resetViewerImageCache() {
    _viewerImageSession?.abort();
    _viewerImageSession = null;
    _clearViewerImageCache();
}

window.addEventListener?.('pagehide', _resetViewerImageCache);

function _viewerOriginalSize(response) {
    if (response.redirected || response.headers.get('X-Preview-Downscaled') !== '1') return null;
    const width = Number(response.headers.get('X-Original-Width'));
    const height = Number(response.headers.get('X-Original-Height'));
    if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width <= 0 || height <= 0) return null;
    return {width, height};
}

function _loadViewerImage(img, src, {sourceEl, zoomCtrl, onLoad, onError} = {}) {
    const screen = _imageScreenUrl(src);
    const placeholder = _loadedImagePlaceholder(sourceEl);
    const events = new AbortController();
    const {signal} = events;
    let originalSrc = src;
    try { originalSrc = new URL(src, window.location.href).href; } catch {}
    _viewerImageSession ??= new AbortController();
    const session = _viewerImageSession.signal;
    const isCurrent = () => !signal.aborted && !session.aborted;
    let resource = null;
    let retainOnLoad = false;
    let expectedSrc = originalSrc;
    let originalUrl = null;
    let decoder = null;
    let badge = null;
    if (placeholder) {
        img.before(placeholder);
        img.dataset.previewPending = 'true';
    }

    const finishPending = () => {
        badge?.remove();
        badge = null;
        decoder?.removeAttribute('src');
        decoder = null;
    };
    const releaseOriginal = () => {
        finishPending();
        if (originalUrl) URL.revokeObjectURL(originalUrl);
        originalUrl = null;
    };
    const loadOriginal = async () => {
        if (!isCurrent()) return;
        badge = document.createElement('span');
        badge.className = 'img-original-pending';
        badge.setAttribute('role', 'status');
        badge.textContent = T('Loading original…');
        img.after(badge);
        try {
            const response = await fetch(src, {cache: 'no-store', mode: 'same-origin', redirect: 'error', signal});
            if (!isCurrent()) return;
            if (!response.ok) throw new Error('Original image unavailable');
            const blob = await response.blob();
            if (!isCurrent()) return;
            originalUrl = URL.createObjectURL(blob);
            decoder = new Image();
            decoder.src = originalUrl;
            await decoder.decode();
            if (!isCurrent()) return;
            // Replace only the selected source. The live element owns the latest
            // zoom and pan, animation, pointer handlers and responsive fit geometry.
            expectedSrc = originalUrl;
            img.srcset = `${originalUrl} 1x`;
        } catch {
            releaseOriginal();
        }
    };

    img.addEventListener('load', () => {
        if (!isCurrent() || img.currentSrc !== expectedSrc) return;
        if (expectedSrc === originalUrl) {
            finishPending();
            return;
        }
        if (retainOnLoad && img.naturalWidth && img.naturalHeight
            && Math.max(img.naturalWidth, img.naturalHeight) <= 2560) {
            retainOnLoad = false;
            _clearViewerImageCache();
            // Hold the loaded image resource in the browser across viewer cleanups.
            resource.keeper = new Image();
            resource.keeper.src = resource.url;
            resource.expires = Date.now() + _VIEWER_IMAGE_REUSE_MS;
            resource.timer = setTimeout(_clearViewerImageCache, _VIEWER_IMAGE_REUSE_MS);
            _viewerImageCache = resource;
        }
        placeholder?.remove();
        delete img.dataset.previewPending;
        const size = resource?.original;
        if (size) {
            // Preserve fit even on wide screens and when the preview rounded
            // its short edge to the nearest pixel.
            img.style.aspectRatio = `${size.width} / ${size.height}`;
            img.style.maxWidth = `min(${img.style.maxWidth || '100%'}, ${img.naturalWidth}px)`;
        }
        onLoad?.(size);
        zoomCtrl?.imageReady(size, size ? loadOriginal : null);
    }, {signal});
    const releaseScreen = () => {
        if (!resource) return;
        --resource.users;
        _releaseViewerImageBlob(resource);
        resource = null;
        retainOnLoad = false;
    };
    const showOriginal = () => {
        expectedSrc = originalSrc;
        img.removeAttribute('srcset');
    };
    img.addEventListener('error', () => {
        if (!isCurrent() || img.currentSrc !== expectedSrc) return;
        if (expectedSrc === originalUrl) {
            expectedSrc = resource.url;
            img.srcset = `${expectedSrc} 1x`;
            releaseOriginal();
        } else if (resource && expectedSrc === resource.url) {
            if (resource === _viewerImageCache) _clearViewerImageCache();
            showOriginal();
            releaseScreen();
        } else onError?.();
    }, {signal});

    if (screen) {
        // Select an inert candidate while fetch revalidates the screen image.
        // Setting srcset first prevents speculative requests for the original.
        img.srcset = 'data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20width=%220%22%20height=%220%22/%3E 1x';
        if (_viewerImageCache?.expires <= Date.now()) _clearViewerImageCache();
        const cached = _viewerImageCache?.screen === screen ? _viewerImageCache : null;
        const canStore = response => !response.redirected
            && !/(?:^|,)\s*no-store\s*(?:[=,]|$)/i.test(response.headers.get('Cache-Control') || '');
        const showScreen = next => {
            resource = next;
            ++resource.users;
            expectedSrc = resource.url;
            img.srcset = `${resource.url} 1x`;
        };
        const loadScreen = async () => {
            const options = {cache: 'no-cache', mode: 'same-origin', signal};
            // Bypass the HTTP cache on this request so fetch exposes the actual 304.
            let response = await fetch(screen, cached ? {
                ...options, cache: 'no-store', headers: {'If-None-Match': cached.etag},
            } : options);
            if (!isCurrent()) return;
            if (cached) {
                if (response.status === 304 && cached === _viewerImageCache && Date.now() < cached.expires
                    && canStore(response) && response.headers.get('ETag') === cached.etag) {
                    showScreen(cached);
                    return;
                }
                if (cached === _viewerImageCache) _clearViewerImageCache();
                // The slot may expire or change while validation is in flight.
                if (response.status === 304) {
                    response = await fetch(screen, {...options, cache: 'no-store'});
                    if (!isCurrent()) return;
                }
            }
            if (!response.ok) throw new Error('Image preview unavailable');
            const blob = await response.blob();
            if (!isCurrent()) return;
            const etag = response.headers.get('ETag');
            retainOnLoad = response.status === 200 && canStore(response)
                && /^"[\x21\x23-\x7e\x80-\xff]*"$/.test(etag) && blob.size <= _VIEWER_IMAGE_REUSE_BYTES;
            showScreen({screen, etag, original: _viewerOriginalSize(response), url: URL.createObjectURL(blob), users: 0});
        };
        loadScreen().catch(() => {
            if (!isCurrent()) return;
            if (cached && cached === _viewerImageCache) _clearViewerImageCache();
            showOriginal();
        });
    }
    img.src = src;
    const release = () => {
        events.abort();
        placeholder?.remove();
        delete img.dataset.previewPending;
        img.removeAttribute('src');
        // A session ending before the first response can leave the inert
        // candidate selected. No URL from the previous session survives.
        if (!session.aborted || resource) img.removeAttribute('srcset');
        releaseOriginal();
        releaseScreen();
    };
    session.addEventListener('abort', release, {signal});
    return release;
}

const _videoPreviewResume = (() => {
    const storageKey = 'orchestra.videoPreviewResume.v1';
    const limit = 32;
    const isDigest = (key) => /^[\da-f]{64}$/.test(key);
    const entries = new Map();
    let loaded = false;

    function load() {
        if (loaded) return;
        loaded = true;
        try {
            const stored = JSON.parse(sessionStorage.getItem(storageKey));
            if (!Array.isArray(stored)) return;
            for (const entry of stored.slice(-limit)) {
                if (!Array.isArray(entry)) continue;
                const [key, time, rate] = entry;
                if (typeof key === 'string' && isDigest(key) && Number.isFinite(time) && time >= 0
                    && Number.isFinite(rate) && rate > 0) entries.set(key, {time, rate});
            }
        } catch { /* Storage can be blocked or unavailable. */ }
    }

    async function keyFor(src) {
        const url = new URL(src, window.location.href);
        url.hash = '';
        if (url.origin === window.location.origin && url.pathname === '/api/files/raw') {
            for (const hint of ['preview', 'download', 't']) url.searchParams.delete(hint);
        }
        const canonical = url.href;
        try {
            const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(canonical));
            return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
        } catch {
            // In an insecure context only the private, bounded in-memory cache is available.
            return canonical;
        }
    }

    function read(key) {
        load();
        return entries.get(key);
    }

    function save(key, time, rate) {
        entries.delete(key);
        entries.set(key, {time, rate});
        if (entries.size > limit) entries.delete(entries.keys().next().value);
        if (!isDigest(key)) return;
        try {
            const stored = Array.from(entries, ([id, state]) => [id, state.time, state.rate]);
            sessionStorage.setItem(storageKey, JSON.stringify(stored.filter(([id]) => isDigest(id))));
        } catch { /* Keep the in-memory entry. */ }
    }

    return {keyFor, read, save};
})();
const _videoPreviewCleanups = new WeakMap();

function _videoPreviewAtEnd(video, time) {
    return Number.isFinite(video.duration) && video.duration > 0 && video.duration - time <= 1;
}

function _prepareVideoPreview(video, src) {
    const events = new AbortController();
    const {signal} = events;
    let key;
    let restoreFinished = false;
    let restored = false;
    let resumeSeekStart;

    const reveal = (success) => {
        events.abort();
        clearTimeout(deadline);
        restoreFinished = true;
        restored = success;
        if (!success && resumeSeekStart !== undefined && video.seeking) {
            // Cancel a stalled resume seek before handing control back to the user.
            try { video.currentTime = resumeSeekStart; } catch {}
        }
        video.style.removeProperty('visibility');
    };
    const pauseAndSave = () => {
        video.pause();
        // An interrupted restore must leave the previous checkpoint intact.
        if (!key || !restoreFinished || video.readyState < 1 || (!restored && !video.played.length)) return;
        const position = video.currentTime;
        const time = video.ended || _videoPreviewAtEnd(video, position) ? 0 : position;
        const rate = video.playbackRate;
        if (Number.isFinite(time) && time >= 0 && Number.isFinite(rate) && rate > 0) {
            _videoPreviewResume.save(key, time, rate);
        }
    };

    video.controls = true;
    video.playsInline = true;
    video.preload = 'metadata';
    video.style.visibility = 'hidden';
    // Some browsers ignore metadata preload, and a seek can stall on a slow source.
    const deadline = setTimeout(() => reveal(false), 5000);
    video.addEventListener('error', () => reveal(false), {once: true, signal});
    window.addEventListener('pagehide', pauseAndSave);
    _videoPreviewCleanups.set(video, () => {
        events.abort();
        clearTimeout(deadline);
        window.removeEventListener('pagehide', pauseAndSave);
        pauseAndSave();
    });

    _videoPreviewResume.keyFor(src).then((id) => {
        if (signal.aborted) return;
        key = id;
        const saved = _videoPreviewResume.read(key);
        if (!saved) { reveal(true); return; }
        const restore = () => {
            try { video.playbackRate = saved.rate; } catch { /* Unsupported rate. */ }
            if (saved.time > 0 && saved.time !== video.currentTime && !_videoPreviewAtEnd(video, saved.time)) {
                resumeSeekStart = video.currentTime;
                try {
                    video.currentTime = saved.time;
                    if (video.seeking) {
                        video.addEventListener('seeked', () => reveal(true), {once: true, signal});
                        return;
                    }
                } catch {
                    reveal(false);
                    return;
                }
                if (video.currentTime === resumeSeekStart) {
                    reveal(false);
                    return;
                }
            }
            reveal(true);
        };
        if (video.readyState >= 1) restore();
        else video.addEventListener('loadedmetadata', restore, {once: true, signal});
    }, () => { if (!signal.aborted) reveal(false); });
    video.src = src;
}

function _releaseVideoPreview(video) {
    const cleanup = _videoPreviewCleanups.get(video);
    if (cleanup) {
        _videoPreviewCleanups.delete(video);
        cleanup();
    } else {
        video.pause();
    }
    video.removeAttribute('src');
    video.load();
}

function createMediaPreview(src, {className = '', alt = '', style = '', openOnClick = true, fullSrc = ''} = {}) {
    const video = isVideoMedia(src);
    const media = document.createElement(video ? 'video' : 'img');
    media.className = className;
    if (video) {
        media.muted = true;
        media.playsInline = true;
        media.preload = 'metadata';
        media.addEventListener('loadedmetadata', () => {
            if (media.duration > 0) media.currentTime = Math.min(0.1, media.duration / 2);
        }, {once: true});
    } else {
        media.alt = alt;
        media.loading = 'lazy';
        media.decoding = 'async';
    }
    if (style) media.style.cssText = style;
    if (openOnClick) {
        const targetSrc = fullSrc || _fullQualityMediaUrl(src);
        if (!video) {
            media.dataset.lightbox = '1';
            media.dataset.lightboxSrc = targetSrc;
            media.addEventListener('click', () => openImageLightbox(targetSrc, { sourceEl: media }));
        } else {
            media.addEventListener('click', () => openImageLightbox(targetSrc));
        }
    }
    media.src = video ? src : _imageCardUrl(src);
    return media;
}

function _mobileCloseButton() {
    const button = document.createElement('button');
    button.className = 'mobile-close';
    button.type = 'button';
    button.setAttribute('aria-label', T('Close'));
    button.textContent = '✕';
    return button;
}

let _closeActiveLightbox = null;

function openImageLightbox(src, opts = {}) {
    const fullSrc = _fullQualityMediaUrl(src);
    _closeActiveLightbox?.();
    if (_isFilePreviewVideoPath(_filePreviewState.path)) closeFilePreview();
    const overlay = document.createElement('div');
    overlay.className = 'img-lightbox';
    const video = isVideoMedia(fullSrc);
    const closeBtn = _mobileCloseButton();
    let media = null;
    let hud = null;
    let zoomCtrl = null;
    let releaseImage = null;
    let galleryItems = [];
    let currentIndex = 0;
    let prevBtn = null;
    let nextBtn = null;

    if (video) {
        media = document.createElement('video');
        media.style.cssText = 'max-width:92vw;max-height:92vh;width:auto;height:auto;border-radius:8px;box-shadow:0 8px 32px rgba(0,0,0,0.6);object-fit:contain';
        _prepareVideoPreview(media, fullSrc);
        overlay.append(media, closeBtn);
    } else {
        const resolved = _resolveLightboxGallery(fullSrc, opts);
        galleryItems = resolved.items;
        currentIndex = resolved.index;
        if (galleryItems.length > 1) {
            prevBtn = document.createElement('button');
            prevBtn.type = 'button';
            prevBtn.className = 'img-lightbox-nav img-lightbox-prev';
            prevBtn.textContent = '‹';
            prevBtn.setAttribute('aria-label', T('Previous image'));
            prevBtn.title = T('Previous image');

            nextBtn = document.createElement('button');
            nextBtn.type = 'button';
            nextBtn.className = 'img-lightbox-nav img-lightbox-next';
            nextBtn.textContent = '›';
            nextBtn.setAttribute('aria-label', T('Next image'));
            nextBtn.title = T('Next image');

            overlay.append(prevBtn, nextBtn);
        }
        overlay.append(closeBtn);
    }

    const syncGallery = () => {
        const {src: activeSrc, sourceEl} = galleryItems[currentIndex];
        releaseImage?.();
        zoomCtrl?.destroy();
        media?.remove();
        hud?.remove();
        media = document.createElement('img');
        media.style.cssText = 'max-width:92vw;max-height:92vh;width:auto;height:auto;border-radius:8px;box-shadow:0 8px 32px rgba(0,0,0,0.6);object-fit:contain';
        media.decoding = 'async';
        media.alt = sourceEl?.alt || '';
        zoomCtrl = attachImageZoomPan(overlay, media, { keyboard: true });
        const local = _localImageRoute(activeSrc);
        hud = zoomCtrl.createControls({
            variant: 'hud',
            actualLabel: '1:1',
            openHref: activeSrc,
            downloadHref: local ? _imageOriginalDownloadUrl(activeSrc) : '',
        });
        if (galleryItems.length > 1) {
            const counter = document.createElement('span');
            counter.className = 'img-lightbox-counter';
            counter.textContent = `${currentIndex + 1} / ${galleryItems.length}`;
            const sep = document.createElement('span');
            sep.className = 'img-zoom-sep';
            sep.setAttribute('aria-hidden', 'true');
            hud.prepend(counter, sep);
        }
        if (prevBtn) prevBtn.disabled = currentIndex <= 0;
        if (nextBtn) nextBtn.disabled = currentIndex >= galleryItems.length - 1;
        overlay.insertBefore(media, closeBtn);
        overlay.insertBefore(hud, closeBtn);
        const image = media;
        releaseImage = _loadViewerImage(image, activeSrc, {
            sourceEl,
            zoomCtrl,
            onError: () => { image.alt = T('Image unavailable'); },
        });
    };

    const goToIndex = (nextIdx) => {
        if (video || galleryItems.length <= 1) return;
        if (nextIdx < 0 || nextIdx >= galleryItems.length || nextIdx === currentIndex) return;
        currentIndex = nextIdx;
        syncGallery();
    };

    if (prevBtn) {
        prevBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            goToIndex(currentIndex - 1);
        });
    }
    if (nextBtn) {
        nextBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            goToIndex(currentIndex + 1);
        });
    }
    if (!video) syncGallery();

    document.body.appendChild(overlay);
    let closed = false;
    const close = () => {
        if (closed) return;
        closed = true;
        _closeActiveLightbox = null;
        releaseImage?.();
        if (zoomCtrl) zoomCtrl.destroy();
        if (video) _releaseVideoPreview(media);
        overlay.remove();
        document.removeEventListener('keydown', onKey);
    };
    closeBtn.addEventListener('click', (e) => { e.stopPropagation(); close(); });
    overlay.addEventListener('click', (e) => {
        if (zoomCtrl && zoomCtrl.consumeSuppressClick()) return;
        if (e.target === overlay) close();
    });
    const onKey = (e) => {
        if (e.key === 'Escape') {
            close();
            return;
        }
        if (video || galleryItems.length <= 1) return;
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        const active = document.activeElement;
        if (active && (
            active.tagName === 'INPUT' ||
            active.tagName === 'TEXTAREA' ||
            active.tagName === 'SELECT' ||
            active.isContentEditable
        )) return;
        if (e.key === 'ArrowLeft') {
            e.preventDefault();
            goToIndex(currentIndex - 1);
        } else if (e.key === 'ArrowRight') {
            e.preventDefault();
            goToIndex(currentIndex + 1);
        }
    };
    document.addEventListener('keydown', onKey);
    _closeActiveLightbox = close;
}

function _resolveLightboxGallery(fullSrc, opts = {}) {
    const sourceEl = opts?.sourceEl instanceof Element ? opts.sourceEl : null;
    if (opts && Array.isArray(opts.items) && opts.items.length > 0) {
        const urls = opts.items
            .map((item) => _fullQualityMediaUrl(String(item || '')))
            .filter((u) => u && !isVideoMedia(u));
        if (urls.length > 0) {
            let index = Number.isInteger(opts.index) ? opts.index : urls.indexOf(fullSrc);
            if (index < 0 || index >= urls.length) index = 0;
            const items = urls.map((src, i) => ({src, sourceEl: i === index ? sourceEl : null}));
            return { items, index };
        }
    }
    const chatRoot = sourceEl ? (sourceEl.closest('#chat') || sourceEl.closest('.chat-scroller')) : null;
    if (chatRoot) {
        const nodes = Array.from(chatRoot.querySelectorAll(
            'img[data-lightbox="1"], img[data-lightbox-src], img[data-markdown-image-preview="1"]',
        ));
        const items = [];
        let index = -1;
        for (const el of nodes) {
            if (!el.isConnected || el.hidden || el.style.display === 'none') continue;
            if (el.closest('[hidden], .hidden')) continue;
            const cs = getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden') continue;
            const raw = el.dataset.lightboxSrc || el.getAttribute('src') || el.src || '';
            if (!raw || isVideoMedia(raw)) continue;
            const normalized = _fullQualityMediaUrl(raw);
            if (el === sourceEl) index = items.length;
            items.push({src: normalized, sourceEl: el});
        }
        if (items.length > 0) {
            if (index < 0) index = items.findIndex(item => item.src === fullSrc);
            if (index < 0) {
                items.push({src: fullSrc, sourceEl});
                index = items.length - 1;
            }
            return { items, index };
        }
    }
    return { items: [{src: fullSrc, sourceEl}], index: 0 };
}

function attachImageZoomPan(viewportEl, imgEl, options = {}) {
    const minScale = Number.isFinite(options.minScale) ? options.minScale : 1;
    let maxScale = Number.isFinite(options.maxScale) ? options.maxScale : 8;
    const stepFactor = Number.isFinite(options.stepFactor) ? options.stepFactor : 1.35;
    const dblClickScale = Number.isFinite(options.dblClickScale) ? options.dblClickScale : 2.5;
    const dblClickToggle = options.dblClickToggle !== false;
    const keyboard = options.keyboard !== false;
    const onScaleChange = typeof options.onScaleChange === 'function' ? options.onScaleChange : null;

    let scale = minScale;
    let tx = 0;
    let ty = 0;
    let destroyed = false;
    let imageSize = null;
    let pendingActual = null;
    let wantsOriginal = false;
    let loadOriginal = null;

    const activePointers = new Map();
    let isDragging = false;
    let dragPointerId = null;
    let dragStartX = 0;
    let dragStartY = 0;
    let dragOriginTx = 0;
    let dragOriginTy = 0;
    let dragMoved = false;
    let pinchState = null;
    let windowListenersAttached = false;
    let pendingSuppressClick = false;
    let suppressClickUntil = 0;
    const controlSets = [];

    imgEl.draggable = false;
    imgEl.setAttribute('draggable', 'false');

    function _t(key) {
        if (typeof options.t === 'function') return options.t(key);
        return typeof T === 'function' ? T(key) : key;
    }

    function _isInteractiveTarget(target) {
        return Boolean(
            target && target.closest && target.closest(
                '.img-zoom-hud, .img-zoom-inline, .img-lightbox-nav, .mobile-close, button, a, input, select, textarea'
            )
        );
    }

    function _getBaseMetrics() {
        delete imgEl.dataset.animating;
        const vpRect = viewportEl.getBoundingClientRect();
        const imgRect = imgEl.getBoundingClientRect();
        const vpW = vpRect.width || window.innerWidth || 1;
        const vpH = vpRect.height || window.innerHeight || 1;
        const baseCenterX = imgRect.width > 0
            ? (imgRect.left + imgRect.width / 2 - tx)
            : (vpRect.left + vpW / 2);
        const baseCenterY = imgRect.height > 0
            ? (imgRect.top + imgRect.height / 2 - ty)
            : (vpRect.top + vpH / 2);
        const baseW = imgEl.offsetWidth || (scale > 0 ? imgRect.width / scale : 0) || vpW;
        const baseH = imgEl.offsetHeight || (scale > 0 ? imgRect.height / scale : 0) || vpH;
        return { vpW, vpH, baseCenterX, baseCenterY, baseW, baseH };
    }

    function _clampPan(nextTx, nextTy, nextScale, metrics) {
        if (nextScale <= minScale + 0.001) return { tx: 0, ty: 0 };
        const m = metrics || _getBaseMetrics();
        const scaledW = m.baseW * nextScale;
        const scaledH = m.baseH * nextScale;
        const padX = scaledW > m.vpW ? Math.min(48, m.vpW * 0.08) : 0;
        const padY = scaledH > m.vpH ? Math.min(48, m.vpH * 0.08) : 0;
        const maxTx = Math.max(Math.abs(scaledW - m.vpW) / 2 + padX, Math.min(m.vpW * 0.25, scaledW * 0.35));
        const maxTy = Math.max(Math.abs(scaledH - m.vpH) / 2 + padY, Math.min(m.vpH * 0.25, scaledH * 0.35));
        return {
            tx: Math.max(-maxTx, Math.min(maxTx, nextTx)),
            ty: Math.max(-maxTy, Math.min(maxTy, nextTy)),
        };
    }

    function _syncControls() {
        const pct = `${Math.round(scale * 100)}%`;
        const atMin = scale <= minScale + 0.001;
        const atMax = scale >= maxScale - 0.001;
        const atHome = atMin && Math.abs(tx) < 0.5 && Math.abs(ty) < 0.5;
        for (const refs of controlSets) {
            if (refs.pctBtn) refs.pctBtn.textContent = pct;
            if (refs.outBtn) refs.outBtn.disabled = atMin;
            if (refs.inBtn) refs.inBtn.disabled = atMax;
            if (refs.resetBtn) refs.resetBtn.disabled = atHome;
        }
    }

    function _requestOriginal() {
        wantsOriginal = true;
        const start = loadOriginal;
        loadOriginal = null;
        start?.();
    }

    function imageReady(size, load) {
        if (destroyed || imageSize) return;
        imageSize = size || {width: imgEl.naturalWidth, height: imgEl.naturalHeight};
        loadOriginal = load;
        if (pendingActual) showActualSize(pendingActual);
        else if (wantsOriginal) _requestOriginal();
    }

    function showActualSize(opts = {}) {
        if (destroyed) return;
        _requestOriginal();
        if (!imageSize) {
            pendingActual = opts;
            return;
        }
        // The fit box can have fractional CSS pixels. object-fit:contain uses
        // the limiting axis, including on an EXIF-oriented portrait.
        const style = getComputedStyle(imgEl);
        const width = parseFloat(style.width) || imgEl.offsetWidth;
        const height = parseFloat(style.height) || imgEl.offsetHeight;
        if (!width || !height) return;
        const ratio = Math.max(imageSize.width / width, imageSize.height / height);
        const target = opts.toggle && ratio <= 1.05 ? 2 : ratio;
        maxScale = Math.max(maxScale, target);
        setScale(target, {animate: true, ...opts, actual: true});
    }

    function _applyTransform(animate = false) {
        if (scale <= minScale) {
            scale = minScale;
            tx = 0;
            ty = 0;
        } else {
            scale = Math.max(minScale, Math.min(maxScale, scale));
        }
        const isZoomed = scale > minScale + 0.001;
        if (animate) imgEl.dataset.animating = 'true';
        else delete imgEl.dataset.animating;
        if (!isZoomed && Math.abs(tx) < 0.01 && Math.abs(ty) < 0.01) {
            imgEl.style.removeProperty('--iz-tx');
            imgEl.style.removeProperty('--iz-ty');
            imgEl.style.removeProperty('--iz-scale');
            delete viewportEl.dataset.zoomed;
            delete imgEl.dataset.zoomed;
        } else {
            imgEl.style.setProperty('--iz-tx', `${tx}px`);
            imgEl.style.setProperty('--iz-ty', `${ty}px`);
            imgEl.style.setProperty('--iz-scale', String(scale));
            viewportEl.dataset.zoomed = 'true';
            imgEl.dataset.zoomed = 'true';
        }
        imgEl.dataset.zoomScale = scale.toFixed(2);
        imgEl.dataset.zoomTx = String(Math.round(tx * 100) / 100);
        imgEl.dataset.zoomTy = String(Math.round(ty * 100) / 100);
        _syncControls();
        if (onScaleChange) onScaleChange(scale, { tx, ty, isZoomed });
        if (scale > minScale * 1.05 && !wantsOriginal) _requestOriginal();
    }

    function setScale(targetScale, { clientX = null, clientY = null, animate = false, actual = false } = {}) {
        if (destroyed) return;
        pendingActual = null;
        const metrics = _getBaseMetrics();
        const oldScale = scale;
        const nextScale = Math.max(minScale, Math.min(maxScale, targetScale));
        if (!actual && nextScale <= minScale + 0.01) {
            scale = minScale;
            tx = 0;
            ty = 0;
            _applyTransform(animate);
            return;
        }
        const ratio = nextScale / oldScale;
        let nextTx = tx;
        let nextTy = ty;
        if (typeof clientX === 'number' && typeof clientY === 'number' && Number.isFinite(clientX) && Number.isFinite(clientY)) {
            const cx = clientX - metrics.baseCenterX;
            const cy = clientY - metrics.baseCenterY;
            nextTx = cx - (cx - tx) * ratio;
            nextTy = cy - (cy - ty) * ratio;
        } else {
            nextTx = tx * ratio;
            nextTy = ty * ratio;
        }
        const clamped = _clampPan(nextTx, nextTy, nextScale, metrics);
        scale = nextScale;
        tx = clamped.tx;
        ty = clamped.ty;
        _applyTransform(animate);
    }

    function zoomBy(factor, opts = {}) {
        setScale(scale * factor, opts);
    }

    function zoomIn(opts = {}) {
        zoomBy(stepFactor, { animate: true, ...opts });
    }

    function zoomOut(opts = {}) {
        zoomBy(1 / stepFactor, { animate: true, ...opts });
    }

    function reset({ animate = true } = {}) {
        if (destroyed) return;
        pendingActual = null;
        scale = minScale;
        tx = 0;
        ty = 0;
        _applyTransform(animate);
    }

    function setPan(nextTx, nextTy, { animate = false } = {}) {
        if (destroyed) return;
        const clamped = _clampPan(nextTx, nextTy, scale);
        tx = clamped.tx;
        ty = clamped.ty;
        _applyTransform(animate);
    }

    function _attachWindowPointerListeners() {
        if (windowListenersAttached) return;
        windowListenersAttached = true;
        window.addEventListener('pointermove', onPointerMove);
        window.addEventListener('pointerup', onPointerEnd);
        window.addEventListener('pointercancel', onPointerEnd);
    }

    function _detachWindowPointerListeners() {
        if (!windowListenersAttached) return;
        windowListenersAttached = false;
        window.removeEventListener('pointermove', onPointerMove);
        window.removeEventListener('pointerup', onPointerEnd);
        window.removeEventListener('pointercancel', onPointerEnd);
    }

    function _startPinch() {
        const pts = Array.from(activePointers.values());
        if (pts.length < 2) return;
        const [a, b] = pts;
        const dist = Math.hypot(b.x - a.x, b.y - a.y);
        if (dist < 1) return;
        const metrics = _getBaseMetrics();
        pinchState = {
            startDist: dist,
            startScale: scale,
            startTx: tx,
            startTy: ty,
            startMidX: (a.x + b.x) / 2,
            startMidY: (a.y + b.y) / 2,
            metrics,
        };
        isDragging = false;
        dragPointerId = null;
        dragMoved = true;
        viewportEl.dataset.dragging = 'true';
        imgEl.dataset.dragging = 'true';
    }

    const onDragStart = (e) => {
        e.preventDefault();
    };

    const onWheel = (e) => {
        if (destroyed) return;
        e.preventDefault();
        e.stopPropagation();
        let dy = e.deltaY;
        if (e.deltaMode === 1) dy *= 16;
        else if (e.deltaMode === 2) dy *= 400;
        dy = Math.max(-240, Math.min(240, dy));
        if (dy === 0) return;
        const factor = Math.exp(-dy * 0.0022);
        setScale(scale * factor, { clientX: e.clientX, clientY: e.clientY, animate: false });
    };

    const onWindowPointerDownCapture = () => {
        pendingSuppressClick = false;
    };

    const onWindowClickCapture = (e) => {
        if (pendingSuppressClick && Date.now() <= suppressClickUntil) {
            pendingSuppressClick = false;
            e.preventDefault();
            e.stopPropagation();
            if (typeof e.stopImmediatePropagation === 'function') e.stopImmediatePropagation();
        }
    };

    const onPointerDown = (e) => {
        if (destroyed || _isInteractiveTarget(e.target)) return;
        if (e.pointerType === 'mouse' && e.button !== 0) return;
        const isTouch = e.pointerType === 'touch';
        if (!isTouch && scale <= minScale + 0.001) return;

        activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        _attachWindowPointerListeners();

        if (activePointers.size === 2) {
            _startPinch();
            return;
        }
        if (activePointers.size === 1 && scale > minScale + 0.001) {
            isDragging = true;
            dragPointerId = e.pointerId;
            dragStartX = e.clientX;
            dragStartY = e.clientY;
            dragOriginTx = tx;
            dragOriginTy = ty;
            dragMoved = false;
        }
    };

    const onPointerMove = (e) => {
        if (destroyed) return;
        if (activePointers.has(e.pointerId)) {
            activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        }
        if (pinchState && activePointers.size >= 2) {
            pendingActual = null;
            const pts = Array.from(activePointers.values());
            const [a, b] = pts;
            const dist = Math.hypot(b.x - a.x, b.y - a.y);
            if (dist < 1) return;
            const midX = (a.x + b.x) / 2;
            const midY = (a.y + b.y) / 2;
            const nextScale = Math.max(minScale, Math.min(maxScale, pinchState.startScale * (dist / pinchState.startDist)));
            const m = pinchState.metrics;
            if (nextScale <= minScale + 0.01) {
                scale = minScale;
                tx = 0;
                ty = 0;
                _applyTransform(false);
                return;
            }
            const startCx = pinchState.startMidX - m.baseCenterX;
            const startCy = pinchState.startMidY - m.baseCenterY;
            const curCx = midX - m.baseCenterX;
            const curCy = midY - m.baseCenterY;
            const ratio = nextScale / pinchState.startScale;
            const nextTx = curCx - (startCx - pinchState.startTx) * ratio;
            const nextTy = curCy - (startCy - pinchState.startTy) * ratio;
            const clamped = _clampPan(nextTx, nextTy, nextScale, m);
            scale = nextScale;
            tx = clamped.tx;
            ty = clamped.ty;
            _applyTransform(false);
            return;
        }
        if (!isDragging || e.pointerId !== dragPointerId) return;
        const dx = e.clientX - dragStartX;
        const dy = e.clientY - dragStartY;
        if (!dragMoved && Math.hypot(dx, dy) > 4) {
            dragMoved = true;
            viewportEl.dataset.dragging = 'true';
            imgEl.dataset.dragging = 'true';
            try { viewportEl.setPointerCapture(e.pointerId); } catch {}
        }
        if (dragMoved) {
            const clamped = _clampPan(dragOriginTx + dx, dragOriginTy + dy, scale);
            tx = clamped.tx;
            ty = clamped.ty;
            _applyTransform(false);
        }
    };

    const onPointerEnd = (e) => {
        activePointers.delete(e.pointerId);
        if (e.pointerId === dragPointerId || pinchState) {
            try { viewportEl.releasePointerCapture(e.pointerId); } catch {}
            if (dragMoved || pinchState) {
                pendingSuppressClick = true;
                suppressClickUntil = Date.now() + 400;
            }
            if (e.pointerId === dragPointerId) {
                isDragging = false;
                dragPointerId = null;
                dragMoved = false;
            }
            if (activePointers.size < 2) {
                pinchState = null;
            }
            delete viewportEl.dataset.dragging;
            delete imgEl.dataset.dragging;
        }
        if (activePointers.size === 0) {
            _detachWindowPointerListeners();
        }
    };

    const onDblClick = (e) => {
        if (destroyed || !dblClickToggle) return;
        if (e.target !== imgEl && !e.target.classList.contains('image-preview-placeholder')) return;
        e.preventDefault();
        e.stopPropagation();
        if (scale > minScale + 0.05) {
            reset({ animate: true });
        } else {
            setScale(dblClickScale, { clientX: e.clientX, clientY: e.clientY, animate: true });
        }
    };

    const onKeyDown = (e) => {
        if (destroyed || !keyboard) return;
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        if (!viewportEl.isConnected) return;
        // If a top-level lightbox is open, defer keyboard shortcuts to it rather than an underlying modal.
        if (!viewportEl.closest('.img-lightbox') && document.querySelector('.img-lightbox')) return;
        const active = document.activeElement;
        if (active && (
            active.tagName === 'INPUT' ||
            active.tagName === 'TEXTAREA' ||
            active.tagName === 'SELECT' ||
            active.isContentEditable
        )) return;
        if (e.key === '+' || e.key === '=') {
            e.preventDefault();
            zoomIn();
        } else if (e.key === '-' || e.key === '_') {
            e.preventDefault();
            zoomOut();
        } else if (e.key === '0') {
            e.preventDefault();
            reset();
        }
    };

    const onResize = () => {
        if (destroyed || scale <= minScale + 0.001) return;
        const clamped = _clampPan(tx, ty, scale);
        tx = clamped.tx;
        ty = clamped.ty;
        _applyTransform(false);
    };

    function createControls({ variant = 'hud', openHref = '', downloadHref = '', actualLabel = '' } = {}) {
        const wrap = document.createElement('div');
        wrap.className = variant === 'inline' ? 'img-zoom-inline' : 'img-zoom-hud';
        wrap.setAttribute('role', 'toolbar');
        wrap.setAttribute('aria-label', _t('Image zoom controls'));
        wrap.addEventListener('click', (e) => e.stopPropagation());

        const outBtn = document.createElement('button');
        outBtn.type = 'button';
        outBtn.className = 'img-zoom-btn img-zoom-out';
        outBtn.textContent = '−';
        outBtn.title = _t('Zoom out');
        outBtn.setAttribute('aria-label', _t('Zoom out'));
        outBtn.addEventListener('click', (e) => { e.stopPropagation(); zoomOut(); });

        const pctBtn = document.createElement('button');
        pctBtn.type = 'button';
        pctBtn.className = 'img-zoom-btn img-zoom-pct';
        pctBtn.textContent = `${Math.round(scale * 100)}%`;
        pctBtn.title = _t('Reset zoom');
        pctBtn.setAttribute('aria-label', _t('Reset zoom'));
        pctBtn.addEventListener('click', (e) => { e.stopPropagation(); reset(); });

        const inBtn = document.createElement('button');
        inBtn.type = 'button';
        inBtn.className = 'img-zoom-btn img-zoom-in';
        inBtn.textContent = '+';
        inBtn.title = _t('Zoom in');
        inBtn.setAttribute('aria-label', _t('Zoom in'));
        inBtn.addEventListener('click', (e) => { e.stopPropagation(); zoomIn(); });

        const resetBtn = document.createElement('button');
        resetBtn.type = 'button';
        resetBtn.className = 'img-zoom-btn img-zoom-reset';
        resetBtn.textContent = _t('Reset');
        resetBtn.title = _t('Reset zoom');
        resetBtn.addEventListener('click', (e) => { e.stopPropagation(); reset(); });

        wrap.append(outBtn, pctBtn, inBtn);
        if (actualLabel) {
            const actualBtn = document.createElement('button');
            actualBtn.type = 'button';
            actualBtn.className = 'img-zoom-btn img-zoom-actual';
            actualBtn.textContent = actualLabel;
            actualBtn.title = _t('Actual size (1:1)');
            actualBtn.setAttribute('aria-label', actualBtn.title);
            actualBtn.addEventListener('click', () => showActualSize());
            wrap.appendChild(actualBtn);
        }
        wrap.appendChild(resetBtn);

        if (openHref) {
            const sep = document.createElement('span');
            sep.className = 'img-zoom-sep';
            sep.setAttribute('aria-hidden', 'true');
            const openLink = document.createElement('a');
            openLink.className = 'img-zoom-btn img-zoom-open';
            openLink.href = openHref;
            openLink.target = '_blank';
            openLink.rel = 'noopener';
            openLink.textContent = downloadHref ? _t('Original') : '↗';
            openLink.title = _t('Open in new tab');
            if (!downloadHref) openLink.setAttribute('aria-label', _t('Open in new tab'));
            openLink.addEventListener('click', (e) => e.stopPropagation());
            wrap.append(sep, openLink);
        }
        if (downloadHref) {
            const download = document.createElement('a');
            download.className = 'img-zoom-btn img-zoom-download';
            download.href = downloadHref;
            download.download = '';
            download.textContent = _t('⬇ Download');
            wrap.appendChild(download);
        }

        controlSets.push({ outBtn, pctBtn, inBtn, resetBtn });
        _syncControls();
        return wrap;
    }

    function consumeSuppressClick() {
        if (pendingSuppressClick && Date.now() <= suppressClickUntil) {
            pendingSuppressClick = false;
            return true;
        }
        return false;
    }

    function wasRecentlyDragged() {
        return pendingSuppressClick && Date.now() <= suppressClickUntil;
    }

    function getState() {
        return { scale, tx, ty, isZoomed: scale > minScale + 0.001 };
    }

    function destroy() {
        if (destroyed) return;
        destroyed = true;
        _detachWindowPointerListeners();
        viewportEl.removeEventListener('wheel', onWheel);
        viewportEl.removeEventListener('pointerdown', onPointerDown);
        imgEl.removeEventListener('dragstart', onDragStart);
        viewportEl.removeEventListener('dblclick', onDblClick);
        window.removeEventListener('pointerdown', onWindowPointerDownCapture, true);
        window.removeEventListener('click', onWindowClickCapture, true);
        window.removeEventListener('resize', onResize);
        if (keyboard) document.removeEventListener('keydown', onKeyDown);
        activePointers.clear();
        controlSets.length = 0;
        imgEl.style.removeProperty('--iz-tx');
        imgEl.style.removeProperty('--iz-ty');
        imgEl.style.removeProperty('--iz-scale');
        delete viewportEl.dataset.zoomed;
        delete viewportEl.dataset.dragging;
        delete imgEl.dataset.zoomed;
        delete imgEl.dataset.dragging;
        delete imgEl.dataset.animating;
    }

    viewportEl.addEventListener('wheel', onWheel, { passive: false });
    viewportEl.addEventListener('pointerdown', onPointerDown);
    imgEl.addEventListener('dragstart', onDragStart);
    viewportEl.addEventListener('dblclick', onDblClick);
    window.addEventListener('pointerdown', onWindowPointerDownCapture, true);
    window.addEventListener('click', onWindowClickCapture, true);
    window.addEventListener('resize', onResize);
    if (keyboard) document.addEventListener('keydown', onKeyDown);

    _applyTransform(false);

    return {
        setScale,
        imageReady,
        showActualSize,
        zoomBy,
        zoomIn,
        zoomOut,
        reset,
        setPan,
        getState,
        createControls,
        consumeSuppressClick,
        wasRecentlyDragged,
        destroy,
    };
}
window.attachImageZoomPan = attachImageZoomPan;

const _filePreviewState = {
    path: '',
    lineRange: null,
    isMarkdown: false,
    rawMode: false,
    rawContent: '',
    reqSeq: 0,
    blobUrls: [],
    cleanups: [],
    toggleConfig: null,
};
let _filePreviewInitialized = false;
let _filePreviewCopyTimer = null;
let _filePreviewRenderersPromise = null;
let _ambientThemesPromise = null;

function _loadAmbientThemes() {
    if (window.OrchestraAmbientThemes) return Promise.resolve(window.OrchestraAmbientThemes);
    if (_ambientThemesPromise) return _ambientThemesPromise;
    _ambientThemesPromise = new Promise((resolve, reject) => {
        const appScript = document.querySelector('script[src*="/static/js/app.js"]');
        let appVer = '';
        if (appScript && appScript.src) {
            try { appVer = new URL(appScript.src, window.location.origin).searchParams.get('v') || ''; } catch {}
        }
        const buildTag = document.body?.dataset?.build || '';
        const ver = [appVer, buildTag].filter(Boolean).join('-');
        const script = document.createElement('script');
        script.src = ver
            ? `/static/js/ambient-themes.js?v=${encodeURIComponent(ver)}`
            : '/static/js/ambient-themes.js';
        script.async = true;
        script.onload = () => {
            if (window.OrchestraAmbientThemes) {
                resolve(window.OrchestraAmbientThemes);
            } else {
                _ambientThemesPromise = null;
                reject(new Error('OrchestraAmbientThemes did not initialize'));
            }
        };
        script.onerror = () => {
            _ambientThemesPromise = null;
            reject(new Error('Failed to load ambient-themes.js'));
        };
        document.head.appendChild(script);
    });
    return _ambientThemesPromise;
}

const _FILE_PREVIEW_WIDE_RE = /\.(xlsx|xlsm|csv|tsv|pptx|docx|pdf|html?|ipynb|zip|aab|apk|whl|jar|epub)$/i;
const _FILE_PREVIEW_RENDERER_RE = /\.(xlsx|xlsm|docx|pptx|zip|aab|apk|whl|jar|epub|pdf|mp4|webm|mov|m4v|ogg|oga|mp3|wav|m4a|opus|flac|png|jpe?g|webp|gif|bmp|ico|svg|html?|csv|tsv|ipynb|jsonl|ndjson)$/i;
const _FILE_PREVIEW_IMAGE_RE = /\.(png|jpe?g|webp|gif|bmp|ico|svg)$/i;

function _revokeFilePreviewBlobs() {
    if (!_filePreviewState.blobUrls.length) return;
    for (const url of _filePreviewState.blobUrls) {
        try { URL.revokeObjectURL(url); } catch {}
    }
    _filePreviewState.blobUrls = [];
}

function _runFilePreviewCleanups() {
    if (!_filePreviewState.cleanups.length) return;
    const fns = _filePreviewState.cleanups.splice(0);
    for (const fn of fns) {
        try { fn(); } catch {}
    }
}

function _renderFallbackPreviewImage(contentEl, rawUrl, altText, sourceEl) {
    contentEl.className = 'flex-1 text-xs fp-container-rich';
    contentEl.style.cssText = 'overflow:hidden;display:flex;flex-direction:column;max-height:calc(86vh - 54px)';
    const shell = document.createElement('div');
    shell.className = 'fp-img-shell';
    const bar = document.createElement('div');
    bar.className = 'fp-img-bar';
    const stage = document.createElement('div');
    stage.className = 'fp-img-stage';
    const img = document.createElement('img');
    img.className = 'fp-preview-img';
    img.decoding = 'async';
    img.alt = altText || '';
    stage.appendChild(img);
    const ctrl = attachImageZoomPan(stage, img, { keyboard: true });
    const actions = document.createElement('div');
    actions.className = 'fp-img-bar-actions';
    actions.appendChild(ctrl.createControls({ variant: 'inline', actualLabel: '1:1' }));
    bar.appendChild(actions);
    shell.append(bar, stage);
    contentEl.replaceChildren(shell);
    const release = _loadViewerImage(img, rawUrl, {
        sourceEl,
        zoomCtrl: ctrl,
        onError: () => { img.alt = T('Image unavailable'); },
    });
    _filePreviewState.cleanups.push(release, () => ctrl.destroy());
}

function _loadFilePreviewRenderers() {
    if (window.FilePreviewRenderers) return Promise.resolve(window.FilePreviewRenderers);
    if (_filePreviewRenderersPromise) return _filePreviewRenderersPromise;
    _filePreviewRenderersPromise = new Promise((resolve, reject) => {
        const appScript = document.querySelector('script[src*="/static/js/app.js"]');
        let appVer = '';
        if (appScript && appScript.src) {
            try { appVer = new URL(appScript.src, window.location.origin).searchParams.get('v') || ''; } catch {}
        }
        const buildTag = document.body?.dataset?.build || '';
        const ver = [appVer, buildTag].filter(Boolean).join('-');
        const script = document.createElement('script');
        script.src = ver
            ? `/static/js/file-preview-renderers.js?v=${encodeURIComponent(ver)}`
            : '/static/js/file-preview-renderers.js';
        script.async = true;
        script.onload = () => {
            if (window.FilePreviewRenderers) {
                resolve(window.FilePreviewRenderers);
            } else {
                _filePreviewRenderersPromise = null;
                reject(new Error('FilePreviewRenderers did not initialize'));
            }
        };
        script.onerror = () => {
            _filePreviewRenderersPromise = null;
            reject(new Error('Failed to load file-preview-renderers.js'));
        };
        document.head.appendChild(script);
    });
    return _filePreviewRenderersPromise;
}

function _resolvePosixPath(baseDir, relPath) {
    const combined = relPath.startsWith('/') ? relPath : `${baseDir}/${relPath}`;
    const parts = combined.split('/');
    const stack = [];
    for (const part of parts) {
        if (!part || part === '.') continue;
        if (part === '..') {
            if (stack.length) stack.pop();
        } else {
            stack.push(part);
        }
    }
    return '/' + stack.join('/');
}

function _splitFilePathAndLines(rawPath, opts = {}) {
    let cleanPath = String(rawPath || '').trim();
    let linesSpec = opts && opts.lines ? String(opts.lines).trim() : '';
    if (/^file:\/\/\//i.test(cleanPath) && typeof parseFileUri === 'function') {
        const parsed = parseFileUri(cleanPath);
        if (parsed) {
            cleanPath = parsed.path;
            if (!linesSpec && parsed.linesLabel) linesSpec = parsed.linesLabel;
        }
    } else {
        const hashIdx = cleanPath.indexOf('#');
        if (hashIdx >= 0) {
            const frag = cleanPath.slice(hashIdx + 1);
            const parsedFrag = typeof parseFileLineRange === 'function' ? parseFileLineRange(frag) : null;
            if (parsedFrag) {
                cleanPath = cleanPath.slice(0, hashIdx);
                if (!linesSpec) linesSpec = parsedFrag.linesLabel;
            }
        }
    }
    const lineRange = typeof parseFileLineRange === 'function' ? parseFileLineRange(linesSpec) : null;
    return { cleanPath, lineRange };
}

function _copyTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        return navigator.clipboard.writeText(text).catch(() => _copyTextFallback(text));
    }
    return Promise.resolve(_copyTextFallback(text));
}

function _copyTextFallback(text) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch {}
    document.body.removeChild(ta);
}

function _splitHighlightedLines(highlightedHtml) {
    const rawLines = highlightedHtml.split('\n');
    const result = [];
    const openTags = [];
    for (const line of rawLines) {
        const prefix = openTags.join('');
        const tagRe = /<\/?span\b[^>]*>/gi;
        let m;
        while ((m = tagRe.exec(line)) !== null) {
            if (m[0].startsWith('</')) openTags.pop();
            else openTags.push(m[0]);
        }
        result.push(prefix + line + '</span>'.repeat(openTags.length));
    }
    return result;
}

function _rewriteRelativeMarkdownImages(md, dir) {
    if (!dir) return md;
    const lines = String(md || '').split('\n');
    let fence = null;
    return lines.map((line) => {
        const fm = /^\s*(`{3,}|~{3,})/.exec(line);
        if (fm) {
            if (!fence) fence = fm[1][0];
            else if (fm[1][0] === fence) fence = null;
            return line;
        }
        if (fence) return line;
        return line.replace(/!\[([^\]]*)\]\(([^)\s]+)([^)]*)\)/g, (full, alt, href, tail) => {
            if (/^(?:https?:|data:|blob:|file:|\/)/i.test(href)) return full;
            const resolved = _resolvePosixPath(dir, href);
            return `![${alt}](${_imageCardUrl(_sendFileRawUrl(resolved))}${tail})`;
        });
    }).join('\n');
}

function _renderCodeWithLines(contentEl, rawText, lang, lineRange, opts = {}) {
    if (!opts.embedded) {
        contentEl.className = 'flex-1 text-xs text-slate-300 file-preview-code';
        contentEl.style.cssText = 'overflow-y:auto;overflow-x:hidden;max-height:calc(86vh - 54px)';
    } else {
        contentEl.className = 'file-preview-code fp-code-embedded';
        contentEl.style.cssText = '';
    }
    const normalized = String(rawText ?? '').replace(/\r\n/g, '\n');
    let htmlLines = null;
    if (lang && window.hljs) {
        try {
            const highlighted = hljs.highlight(normalized, { language: lang, ignoreIllegals: true }).value;
            htmlLines = _splitHighlightedLines(highlighted);
        } catch {
            htmlLines = null;
        }
    }
    const plainLines = normalized.split('\n');
    const count = htmlLines ? htmlLines.length : plainLines.length;
    const wrap = document.createElement('div');
    wrap.className = 'fp-code-lines';
    const start = lineRange ? lineRange.startLine : null;
    const end = lineRange ? lineRange.endLine : null;
    let firstHl = null;
    for (let i = 0; i < count; i++) {
        const lineNo = i + 1;
        const row = document.createElement('div');
        const isHl = start !== null && lineNo >= start && lineNo <= end;
        row.className = isHl ? 'fp-line fp-line-hl' : 'fp-line';
        row.dataset.line = String(lineNo);
        const numEl = document.createElement('span');
        numEl.className = 'fp-line-num';
        numEl.textContent = String(lineNo);
        const codeEl = document.createElement('span');
        codeEl.className = 'fp-line-code';
        if (htmlLines) {
            codeEl.innerHTML = htmlLines[i] || ' ';
        } else {
            codeEl.textContent = plainLines[i] || ' ';
        }
        row.append(numEl, codeEl);
        wrap.appendChild(row);
        if (isHl && !firstHl) firstHl = row;
    }
    contentEl.replaceChildren(wrap);
    if (firstHl) {
        requestAnimationFrame(() => {
            if (firstHl.isConnected) firstHl.scrollIntoView({ block: 'center' });
        });
    }
}

function _renderMarkdownPreview(contentEl, rawMd, cleanPath) {
    contentEl.className = 'flex-1 text-xs text-slate-300 markdown-body file-preview-md';
    contentEl.style.cssText = 'overflow-y:auto;overflow-x:hidden;overflow-wrap:anywhere;word-break:break-word;white-space:normal;max-height:calc(86vh - 54px)';
    const dir = cleanPath.includes('/') ? cleanPath.slice(0, cleanPath.lastIndexOf('/')) || '/' : '/';
    // Strip prompt-style XML tags (<platform>, <rules>) — they make marked treat
    // wrapped markdown as raw HTML, so ## headings / - lists never render.
    const cleanMd = _rewriteRelativeMarkdownImages(_stripXmlTags(rawMd), dir);
    const rendered = typeof renderRichMarkdown === 'function'
        ? renderRichMarkdown(cleanMd)
        : (typeof _sanitizeHtmlForMarkdown === 'function'
            ? _sanitizeHtmlForMarkdown(marked.parse(cleanMd))
            : DOMPurify.sanitize(marked.parse(cleanMd), { ADD_ATTR: ['loading', 'data-file-path', 'data-file-lines', 'target', 'rel'] }));
    contentEl.innerHTML = rendered;
    contentEl.querySelectorAll('img').forEach((img) => {
        img.loading = 'lazy';
        img.style.cursor = 'pointer';
        const route = _localImageRoute(img.getAttribute('src'));
        if (route) img.dataset.previewPath = _localMediaPath(route);
    });
    contentEl.querySelectorAll('a[href]').forEach((a) => {
        if (a.classList.contains('file-ref-link')) return;
        const href = (a.getAttribute('href') || '').trim();
        if (/^https?:\/\//i.test(href)) {
            a.setAttribute('target', '_blank');
            a.setAttribute('rel', 'noopener');
        }
    });
}

function _syncFilePreviewRawToggle() {
    const toggleBtn = $('#file-preview-toggle-raw');
    if (!toggleBtn) return;
    const cfg = _filePreviewState.toggleConfig;
    if (cfg) {
        toggleBtn.classList.remove('hidden');
        const pressed = Boolean(cfg.pressed);
        toggleBtn.setAttribute('aria-pressed', pressed ? 'true' : 'false');
        toggleBtn.textContent = pressed ? cfg.activeLabel : cfg.label;
        toggleBtn.title = pressed ? (cfg.activeTitle || cfg.activeLabel) : (cfg.title || cfg.label);
        return;
    }
    if (!_filePreviewState.isMarkdown) {
        toggleBtn.classList.add('hidden');
        toggleBtn.setAttribute('aria-pressed', 'false');
        return;
    }
    toggleBtn.classList.remove('hidden');
    toggleBtn.setAttribute('aria-pressed', _filePreviewState.rawMode ? 'true' : 'false');
    toggleBtn.textContent = _filePreviewState.rawMode ? T('Rendered') : T('Raw');
    toggleBtn.title = _filePreviewState.rawMode ? T('Show formatted Markdown') : T('Show raw source');
}

function _setFilePreviewModeToggle(cfg) {
    _filePreviewState.toggleConfig = cfg ? { ...cfg, pressed: Boolean(cfg.pressed) } : null;
    _syncFilePreviewRawToggle();
}

function _ensureFilePreviewControls() {
    const modal = $('#file-preview-modal');
    if (!modal) return null;
    modal.classList.add('file-preview-backdrop');
    modal.style.pointerEvents = 'auto';
    const card = modal.firstElementChild;
    if (card) card.classList.add('file-preview-card');

    const pathEl = $('#file-preview-path');
    if (pathEl && !pathEl.parentElement?.classList.contains('fp-header-path')) {
        const wrap = document.createElement('div');
        wrap.className = 'fp-header-path';
        pathEl.parentNode.insertBefore(wrap, pathEl);
        wrap.appendChild(pathEl);
        const linesBadge = document.createElement('span');
        linesBadge.id = 'file-preview-lines';
        linesBadge.className = 'fp-lines-badge hidden';
        wrap.appendChild(linesBadge);
    }

    const dlBtn = $('#file-preview-download');
    const actionsBar = dlBtn?.parentElement;
    if (actionsBar) {
        if (!$('#file-preview-toggle-raw')) {
            const toggleBtn = document.createElement('button');
            toggleBtn.type = 'button';
            toggleBtn.id = 'file-preview-toggle-raw';
            toggleBtn.className = 'fp-header-btn hidden';
            toggleBtn.setAttribute('aria-pressed', 'false');
            toggleBtn.textContent = T('Raw');
            toggleBtn.addEventListener('click', () => {
                if (_filePreviewState.toggleConfig) {
                    const cfg = _filePreviewState.toggleConfig;
                    cfg.pressed = !cfg.pressed;
                    _syncFilePreviewRawToggle();
                    if (typeof cfg.onToggle === 'function') cfg.onToggle(cfg.pressed);
                    return;
                }
                if (!_filePreviewState.isMarkdown) return;
                _filePreviewState.rawMode = !_filePreviewState.rawMode;
                _syncFilePreviewRawToggle();
                const contentEl = $('#file-preview-content');
                if (!contentEl) return;
                if (_filePreviewState.rawMode) {
                    _renderCodeWithLines(contentEl, _filePreviewState.rawContent, 'markdown', _filePreviewState.lineRange);
                } else {
                    _renderMarkdownPreview(contentEl, _filePreviewState.rawContent, _filePreviewState.path);
                }
            });
            actionsBar.insertBefore(toggleBtn, dlBtn);
        }
        if (!$('#file-preview-copy-path')) {
            const copyBtn = document.createElement('button');
            copyBtn.type = 'button';
            copyBtn.id = 'file-preview-copy-path';
            copyBtn.className = 'fp-header-btn hidden';
            copyBtn.textContent = `📋 ${T('Copy path')}`;
            copyBtn.title = T('Copy path');
            copyBtn.addEventListener('click', () => {
                const targetPath = _filePreviewState.path;
                if (!targetPath) return;
                _copyTextToClipboard(targetPath).then(() => {
                    if (_filePreviewCopyTimer) clearTimeout(_filePreviewCopyTimer);
                    copyBtn.classList.add('fp-copied');
                    copyBtn.textContent = `✓ ${T('Copied')}`;
                    const toast = document.createElement('div');
                    toast.className = 'copy-toast';
                    toast.textContent = `${T('Copied')}: ${targetPath.length > 60 ? '…' + targetPath.slice(-59) : targetPath}`;
                    document.body.appendChild(toast);
                    _filePreviewCopyTimer = setTimeout(() => {
                        copyBtn.classList.remove('fp-copied');
                        copyBtn.textContent = `📋 ${T('Copy path')}`;
                        toast.remove();
                    }, 1400);
                });
            });
            actionsBar.insertBefore(copyBtn, dlBtn);
        }
    }
    return {
        modal,
        pathEl,
        linesBadge: $('#file-preview-lines'),
        contentEl: $('#file-preview-content'),
        openBtn: $('#file-preview-open'),
        dlBtn,
        copyBtn: $('#file-preview-copy-path'),
        toggleBtn: $('#file-preview-toggle-raw'),
    };
}

function _isFilePreviewVideoPath(path) {
    return /\.(mp4|webm|mov|m4v)$/i.test(path);
}

function _createFilePreviewVideo(rawUrl) {
    const video = document.createElement('video');
    _filePreviewState.cleanups.push(_autoHideVideoControls(video));
    _prepareVideoPreview(video, rawUrl);
    return video;
}

function _stopFilePreviewMedia(contentEl) {
    const video = contentEl?.querySelector('video');
    if (video) _releaseVideoPreview(video);
    const audio = contentEl?.querySelector('audio');
    if (audio) { audio.pause(); audio.removeAttribute('src'); audio.load(); }
}

async function openFilePreview(path, opts = {}) {
    const ui = _ensureFilePreviewControls();
    if (!ui) return;
    const { modal, pathEl, linesBadge, contentEl, openBtn, dlBtn, copyBtn } = ui;
    const {cleanPath: reference, lineRange} = _splitFilePathAndLines(path, opts);
    if (!reference) return;
    const directRoute = /^(?:\/uploads\/|https?:\/\/)/i.test(reference)
        ? _localImageRoute(reference)
        : null;
    const directUpload = directRoute?.pathname.startsWith('/uploads/');
    const cleanPath = directUpload ? `/uploads/${_localMediaPath(directRoute)}` : reference;

    _closeActiveLightbox?.();
    const reqSeq = ++_filePreviewState.reqSeq;
    _runFilePreviewCleanups();
    _stopFilePreviewMedia(contentEl);
    _revokeFilePreviewBlobs();

    _filePreviewState.path = cleanPath;
    _filePreviewState.lineRange = lineRange;
    _filePreviewState.isMarkdown = false;
    _filePreviewState.rawMode = false;
    _filePreviewState.rawContent = '';
    _filePreviewState.toggleConfig = null;
    _syncFilePreviewRawToggle();

    const cardEl = modal.firstElementChild;
    if (cardEl) {
        cardEl.classList.toggle('fp-card-wide', _FILE_PREVIEW_WIDE_RE.test(cleanPath));
    }

    pathEl.textContent = cleanPath;
    pathEl.title = lineRange ? `${cleanPath} (${lineRange.linesLabel})` : cleanPath;
    if (linesBadge) {
        if (lineRange) {
            linesBadge.textContent = lineRange.linesLabel;
            linesBadge.classList.remove('hidden');
        } else {
            linesBadge.textContent = '';
            linesBadge.classList.add('hidden');
        }
    }
    if (copyBtn) {
        copyBtn.classList.remove('hidden', 'fp-copied');
        copyBtn.textContent = `📋 ${T('Copy path')}`;
    }

    contentEl.className = 'flex-1 overflow-auto text-xs p-4 whitespace-pre-wrap break-all text-slate-300';
    contentEl.style.cssText = 'overflow-x:hidden;word-wrap:break-word';
    contentEl.textContent = T('Loading…');
    modal.classList.remove('hidden');
    modal.classList.add('flex');

    const isImage = _FILE_PREVIEW_IMAGE_RE.test(cleanPath);
    const imageSrc = opts.imageSrc || (directUpload ? reference : '');
    const rawUrl = isImage && _localImageRoute(imageSrc)
        ? _fullQualityMediaUrl(imageSrc)
        : _sendFileRawUrl(cleanPath);
    const contentUrl = `/api/files/content?path=${encodeURIComponent(cleanPath)}`;
    const fileName = cleanPath.split('/').pop() || 'file';
    const ext = (fileName.includes('.') ? fileName.slice(fileName.lastIndexOf('.') + 1) : '').toLowerCase();
    dlBtn.href = rawUrl;
    dlBtn.download = fileName;
    dlBtn.classList.remove('hidden');
    // Anything the browser renders natively gets "open in a new tab", not only HTML.
    openBtn.href = rawUrl;
    openBtn.textContent = isImage ? T('Original') : T('🌐 Open');
    openBtn.classList.toggle('hidden', !(_SEND_FILE_OPENABLE.test(cleanPath) || _FILE_MEDIA_OPENABLE.test(cleanPath)));

    if (_FILE_PREVIEW_RENDERER_RE.test(cleanPath)) {
        try {
            const renderers = await _loadFilePreviewRenderers();
            if (reqSeq !== _filePreviewState.reqSeq) return;
            if (renderers && renderers.canHandle(ext)) {
                const handled = await renderers.render({
                    path: cleanPath,
                    ext,
                    rawUrl,
                    contentUrl,
                    lineRange,
                    contentEl,
                    cardEl,
                    isStale: () => reqSeq !== _filePreviewState.reqSeq,
                    trackBlobUrl: (url) => { _filePreviewState.blobUrls.push(url); return url; },
                    registerCleanup: (fn) => { if (typeof fn === 'function') _filePreviewState.cleanups.push(fn); },
                    setModeToggle: _setFilePreviewModeToggle,
                    renderCode: (rawText, lang, lr) => _renderCodeWithLines(contentEl, rawText, lang, lr),
                    renderCodeInto: (el, rawText, lang, lr) => _renderCodeWithLines(el, rawText, lang, lr, { embedded: true }),
                    renderMarkdown: (mdText) => _renderMarkdownPreview(contentEl, mdText, cleanPath),
                    renderRichMarkdownHtml: (mdText) => {
                        if (typeof renderRichMarkdown === 'function') return renderRichMarkdown(mdText);
                        if (typeof _sanitizeHtmlForMarkdown === 'function') return _sanitizeHtmlForMarkdown(marked.parse(mdText));
                        return DOMPurify.sanitize(marked.parse(mdText), { ADD_ATTR: ['loading', 'data-file-path', 'data-file-lines', 'target', 'rel'] });
                    },
                    sanitizeHtml: (html) => {
                        if (typeof _sanitizeHtmlForMarkdown === 'function') return _sanitizeHtmlForMarkdown(html);
                        return DOMPurify.sanitize(html, { ADD_ATTR: ['loading', 'data-file-path', 'data-file-lines', 'target', 'rel'] });
                    },
                    prettyJsonText: (raw) => (typeof _prettyJsonText === 'function' ? _prettyJsonText(raw) : raw),
                    createVideo: _createFilePreviewVideo,
                    loadImage: (img, handlers) => {
                        _filePreviewState.cleanups.push(_loadViewerImage(img, rawUrl, {
                            sourceEl: opts.sourceEl,
                            ...handlers,
                        }));
                    },
                    T: (key) => (typeof T === 'function' ? T(key) : key),
                });
                if (handled) return;
            }
        } catch (err) {
            if (reqSeq !== _filePreviewState.reqSeq) return;
            // If a binary/office/archive format failed to parse (not just script load fallback),
            // surface the error directly instead of falling through to /api/files/content ("binary file").
            if (window.FilePreviewRenderers && /\.(xlsx|xlsm|docx|pptx|zip|aab|apk|whl|jar|epub)$/i.test(cleanPath)) {
                contentEl.className = 'flex-1 overflow-auto text-xs p-4 text-slate-300';
                contentEl.style.cssText = '';
                contentEl.textContent = `⚠ ${err.message}`;
                return;
            }
            // Otherwise fall through gracefully to built-in fallback below.
        }
    }

    if (isImage) {
        _renderFallbackPreviewImage(contentEl, rawUrl, fileName, opts.sourceEl);
        return;
    }

    if (_isFilePreviewVideoPath(cleanPath)) {
        contentEl.className = 'flex-1 p-4';
        contentEl.style.cssText = 'display:flex;align-items:center;justify-content:center;max-height:calc(86vh - 54px)';
        const video = _createFilePreviewVideo(rawUrl);
        video.style.maxWidth = '100%';
        video.style.maxHeight = '70vh';
        video.style.borderRadius = '8px';
        contentEl.replaceChildren(video);
        return;
    }
    if (/\.html?$/i.test(cleanPath)) {
        contentEl.className = 'flex-1 p-0';
        contentEl.style.cssText = 'overflow:hidden;max-height:calc(86vh - 54px)';
        contentEl.innerHTML = `<iframe src="${rawUrl}" style="width:100%;height:100%;border:none;border-radius:0 0 12px 12px;min-height:60vh" sandbox="allow-scripts"></iframe>`;
        return;
    }
    if (/\.pdf$/i.test(cleanPath)) {
        // No sandbox: Chromium refuses to run its PDF viewer inside a sandboxed frame.
        contentEl.className = 'flex-1 p-0';
        contentEl.style.cssText = 'overflow:hidden;max-height:calc(86vh - 54px)';
        const frame = document.createElement('iframe');
        frame.src = rawUrl;
        frame.style.cssText = 'width:100%;height:100%;border:none;border-radius:0 0 12px 12px;min-height:60vh';
        contentEl.replaceChildren(frame);
        return;
    }
    try {
        const res = await fetch(contentUrl);
        const data = await res.json();
        if (reqSeq !== _filePreviewState.reqSeq) return;
        if (data.error) {
            const sizeStr = data.size ? ` (${(data.size / 1024).toFixed(1)} KB)` : '';
            contentEl.textContent = `⚠ ${data.error}${sizeStr}`;
        } else if (/\.(md|markdown)$/i.test(cleanPath)) {
            _filePreviewState.isMarkdown = true;
            _filePreviewState.rawContent = String(data.content ?? '');
            _filePreviewState.rawMode = Boolean(lineRange);
            _syncFilePreviewRawToggle();
            if (_filePreviewState.rawMode) {
                _renderCodeWithLines(contentEl, _filePreviewState.rawContent, 'markdown', lineRange);
            } else {
                _renderMarkdownPreview(contentEl, _filePreviewState.rawContent, cleanPath);
            }
        } else {
            const LANG_MAP = {
                py:'python',js:'javascript',mjs:'javascript',cjs:'javascript',
                ts:'typescript',jsx:'javascript',tsx:'typescript',
                html:'xml',htm:'xml',css:'css',scss:'scss',less:'less',
                json:'json',jsonl:'json',ndjson:'json',xml:'xml',yaml:'yaml',yml:'yaml',
                sh:'bash',bash:'bash',zsh:'bash',sql:'sql',go:'go',rs:'rust',php:'php',
                rb:'ruby',java:'java',kt:'kotlin',swift:'swift',c:'c',h:'c',cpp:'cpp',hpp:'cpp',
                toml:'ini',ini:'ini',cfg:'ini',conf:'ini',dockerfile:'dockerfile',
                makefile:'makefile',diff:'diff',patch:'diff',md:'markdown',markdown:'markdown',
            };
            const raw = String(data.content ?? '').replace(/^\s*\d+\t/gm, '');

            if (ext === 'json') {
                let pretty = raw;
                if (!lineRange) {
                    try { JSON.parse(raw); pretty = _prettyJsonText(raw); } catch {}
                }
                _renderCodeWithLines(contentEl, pretty, 'json', lineRange);
            } else {
                _renderCodeWithLines(contentEl, raw, LANG_MAP[ext] || null, lineRange);
            }
        }
    } catch (e) {
        if (reqSeq !== _filePreviewState.reqSeq) return;
        contentEl.textContent = `Error: ${e.message}`;
    }
}

function closeFilePreview() {
    const modal = $('#file-preview-modal');
    if (!modal) return;
    _filePreviewState.reqSeq += 1;
    _runFilePreviewCleanups();
    const contentEl = $('#file-preview-content');
    _stopFilePreviewMedia(contentEl);
    _revokeFilePreviewBlobs();
    _filePreviewState.path = '';
    _filePreviewState.lineRange = null;
    _filePreviewState.isMarkdown = false;
    _filePreviewState.rawMode = false;
    _filePreviewState.rawContent = '';
    _filePreviewState.toggleConfig = null;
    if (_filePreviewCopyTimer) {
        clearTimeout(_filePreviewCopyTimer);
        _filePreviewCopyTimer = null;
    }
    const card = modal.firstElementChild;
    if (card) card.classList.remove('fp-card-wide');
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    const openBtn = $('#file-preview-open');
    if (openBtn) openBtn.classList.add('hidden');
    const dlBtn = $('#file-preview-download');
    if (dlBtn) dlBtn.classList.add('hidden');
    const copyBtn = $('#file-preview-copy-path');
    if (copyBtn) {
        copyBtn.classList.add('hidden');
        copyBtn.classList.remove('fp-copied');
    }
    const toggleBtn = $('#file-preview-toggle-raw');
    if (toggleBtn) {
        toggleBtn.classList.add('hidden');
        toggleBtn.setAttribute('aria-pressed', 'false');
    }
    const linesBadge = $('#file-preview-lines');
    if (linesBadge) {
        linesBadge.textContent = '';
        linesBadge.classList.add('hidden');
    }
    if (contentEl) contentEl.innerHTML = '';
}

function initFilePreviewModal() {
    if (_filePreviewInitialized) return;
    const ui = _ensureFilePreviewControls();
    if (!ui) return;
    _filePreviewInitialized = true;
    const { modal, contentEl } = ui;

    $('#file-preview-close')?.addEventListener('click', closeFilePreview);
    modal.addEventListener('click', (e) => {
        if (e.target === modal) closeFilePreview();
    });

    // Delegated click handler for all file:/// reference links across the dashboard.
    document.addEventListener('click', (e) => {
        const link = e.target?.closest?.('.file-ref-link[data-file-path]');
        if (!link) return;
        e.preventDefault();
        e.stopPropagation();
        const filePath = link.dataset.filePath;
        if (!filePath) return;
        openFilePreview(filePath, { lines: link.dataset.fileLines || '' });
    });

    document.addEventListener('click', (e) => {
        const img = e.target?.closest?.('#chat img[data-markdown-image-preview="1"]');
        if (!img || img.closest('a')) return;
        const src = img.getAttribute('src');
        const route = _localImageRoute(src);
        if (route && _FILE_PREVIEW_IMAGE_RE.test(_localMediaPath(route))) {
            openImageLightbox(src, {sourceEl: img});
        }
    });

    // Handle relative file links and inline preview images inside #file-preview-content.
    contentEl?.addEventListener('click', (e) => {
        const img = e.target?.closest?.('img[data-preview-path]');
        if (img && !e.target.closest('a')) {
            e.preventDefault();
            e.stopPropagation();
            openFilePreview(img.dataset.previewPath, { imageSrc: img.getAttribute('src'), sourceEl: img });
            return;
        }
        const a = e.target?.closest?.('a[href]');
        if (!a || a.classList.contains('file-ref-link')) return;
        const rawHref = (a.getAttribute('href') || '').trim();
        if (!rawHref || rawHref.startsWith('#')) return;
        if (/^(?:https?:|mailto:|tel:|ftp:)/i.test(rawHref)) {
            a.setAttribute('target', '_blank');
            a.setAttribute('rel', 'noopener');
            return;
        }
        if (/^[a-z][a-z0-9+.-]*:/i.test(rawHref)) {
            e.preventDefault();
            return;
        }
        if (/^\/(?:api|static|uploads|charts)\//i.test(rawHref)) return;
        const curPath = _filePreviewState.path;
        if (!curPath) return;
        e.preventDefault();
        e.stopPropagation();
        const baseDir = curPath.includes('/') ? curPath.slice(0, curPath.lastIndexOf('/')) || '/' : '/';
        let relPart = rawHref;
        let linesSpec = '';
        const hashIdx = relPart.indexOf('#');
        if (hashIdx >= 0) {
            const frag = relPart.slice(hashIdx + 1);
            relPart = relPart.slice(0, hashIdx);
            const parsedLines = typeof parseFileLineRange === 'function' ? parseFileLineRange(frag) : null;
            if (parsedLines) linesSpec = parsedLines.linesLabel;
        }
        if (!relPart) return;
        let decodedRel = relPart;
        try { decodedRel = decodeURIComponent(relPart); } catch {}
        if (/[\x00-\x1f\x7f]/.test(decodedRel)) return;
        const resolved = _resolvePosixPath(baseDir, decodedRel);
        openFilePreview(resolved, { lines: linesSpec });
    });
}

async function showProjectPicker() {
    const picker = $('#project-picker');
    picker.innerHTML = `<div class="p-2 text-xs text-slate-500">${T('Loading...')}</div>`;
    picker.classList.remove('hidden');
    try {
        const projects = await api('/api/projects');
        picker.innerHTML = '';
        for (const p of projects) {
            const item = document.createElement('div');
            item.className = 'px-3 py-2 text-sm cursor-pointer hover:bg-slate-800 border-b border-slate-800/50';
            const nameSpan = document.createElement('span');
            nameSpan.className = 'text-white font-medium';
            nameSpan.textContent = p.name;
            const pathSpan = document.createElement('span');
            pathSpan.className = 'text-slate-500 text-xs';
            pathSpan.textContent = ' ' + p.path;
            item.append(nameSpan, pathSpan);
            item.addEventListener('click', () => {
                $('#orch-cwd').value = p.path;
                $('#orch-name').value = p.name + '-orchestrator';
                picker.classList.add('hidden');
                _refreshOrchModelChoices();
            });
            picker.appendChild(item);
        }
    } catch { picker.innerHTML = `<div class="p-2 text-xs text-red-400">${T('Failed to load')}</div>`; }
}

function autoNameFromPath(path) {
    const parts = path.replace(/\/+$/, '').split('/');
    const folder = parts[parts.length - 1] || '';
    return folder + '-orchestrator';
}

async function createOrchestrator() {
    const name = $('#orch-name').value.trim();
    const cwd = $('#orch-cwd').value.trim();
    const model = $('#orch-model').value;
    const profile = 'personal';
    const pipeline = 'default';
    const role = 'orchestrator';
    const errEl = $('#orch-error');
    if (!name || !cwd) { errEl.textContent = T('Name and project path required'); errEl.classList.remove('hidden'); return; }
    const modelReason = _modelReasonForSelection(model);
    if (modelReason === null) return;
    const btn = $('#create-orch-btn');
    btn.disabled = true; btn.textContent = T('Creating...'); errEl.classList.add('hidden');
    try {
        const body = { name, cwd, model, profile, pipeline, role, is_orchestrator: true, model_reason: modelReason };
        const input = $('#orch-effort');
        if (input?.checked && input.dataset.model === model && input.value) body.effort = input.value;
        await api('/api/sessions', { method: 'POST', body: JSON.stringify(body) });
        closeModal(); $('#orch-name').value = ''; $('#orch-cwd').value = '';
        currentScope = null;
        await loadOrchestrators();
        selectOrchestrator(name, cwd.replace(/\/+$/, ''));
    } catch (e) { errEl.textContent = e.message; errEl.classList.remove('hidden'); }
    finally { btn.disabled = false; btn.textContent = T('Create Orchestrator'); }
}

async function restartServer() {
    const btn = $('#restart-btn');
    btn.disabled = true; btn.textContent = '⏳';
    try {
        const result = await api('/api/restart', { method: 'POST', timeoutMs: 200000 });
        if (result.journal_loss) {
            Connection.restartAttempt(
                T('Restart will proceed but journal lost: {reason}', {reason: result.journal_loss.reason || T('reason not specified')}),
                true,
            );
        } else {
            const waited = Number(result.waited_s || 0).toFixed(1);
            Connection.restartAttempt(T('Restart prepared in {waited}s', {waited}), false);
        }
    } catch (error) {
        Connection.restartAttempt(T('Restart failed: {error}', {error: error.message || error}), true);
        btn.disabled = false;
        btn.textContent = '⟳';
    }
    // Перезагрузки здесь больше нет: она стояла на 3 с, а старт сервиса занимает 4.3-13.9 с
    // (замер по journalctl, .orchestra/tasks/15/research.md) — то есть страница почти всегда
    // перезагружалась в мёртвый сервер и юзер получал 502 от nginx вместо дашборда.
    // Возврат ловит heartbeat и восстанавливает состояние на месте.
}

// === Orchestrator Picker ===
let orchData = [];
// Full and incremental list requests can overlap.
let _orchListRequest = 0;
let _orchListApplied = 0;
const _SEEN_ACTIVITY_KEY = 'orchestra_seen_activity_v1';
const _UNREAD_SCOPES_KEY = 'orchestra_unread_scopes_v1';

function _loadSeenActivity() {
    try {
        const raw = localStorage.getItem(_SEEN_ACTIVITY_KEY);
        const parsed = raw ? JSON.parse(raw) : null;
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch {
        return {};
    }
}

function _saveSeenActivity(map) {
    try {
        localStorage.setItem(_SEEN_ACTIVITY_KEY, JSON.stringify(map || {}));
    } catch {}
}

function _loadUnreadScopes() {
    try {
        const raw = localStorage.getItem(_UNREAD_SCOPES_KEY);
        const parsed = raw ? JSON.parse(raw) : [];
        return Array.isArray(parsed) ? parsed.filter(s => typeof s === 'string' && s) : [];
    } catch {
        return [];
    }
}

function _saveUnreadScopes() {
    try {
        localStorage.setItem(_UNREAD_SCOPES_KEY, JSON.stringify([..._unreadTabs]));
    } catch {}
}

function _isNewerTurnTs(freshTs, seenTs) {
    if (!freshTs) return false;
    if (!seenTs) return true;
    if (freshTs === seenTs) return false;
    const freshMs = Date.parse(freshTs);
    const seenMs = Date.parse(seenTs);
    if (Number.isFinite(freshMs) && Number.isFinite(seenMs)) return freshMs > seenMs;
    return String(freshTs) > String(seenTs);
}

const _VISIBLE_REPLY_LOG_TYPES = new Set(['text', 'assistant', 'error']);

function _isVisibleReplyLogRow(row) {
    if (!row || typeof row !== 'object') return false;
    const type = String(row.type || '');
    if (!_VISIBLE_REPLY_LOG_TYPES.has(type)) return false;
    const content = String(row.content || '');
    if (!content.trim()) return false;
    if (type === 'error' && /^compact attempt \d+\/\d+ failed:/.test(content)) return false;
    if (typeof _t3IsHiddenGuardNotice === 'function' && _t3IsHiddenGuardNotice(type, content, row)) return false;
    if (typeof _t3ParseGuardNotice === 'function' && _t3ParseGuardNotice(type, content, row)) return false;
    return true;
}

function _maxAssistantLogIdFromRows(rows) {
    if (!Array.isArray(rows)) return null;
    let maxId = null;
    for (const row of rows) {
        const id = Number(row?.id);
        if (!Number.isFinite(id) || id <= 0) continue;
        if (_isVisibleReplyLogRow(row)) {
            maxId = maxId === null ? id : Math.max(maxId, id);
        }
    }
    return maxId;
}

function _isAssistantChatNode(node) {
    const timelineType = node.dataset?.chatTimelineType || '';
    return timelineType === 'text'
        || timelineType === 'assistant'
        || timelineType === 'error'
        || (node.classList?.contains('chat-bot') && !node.dataset?.from);
}

function _maxVisibleAssistantLogIdInChat(chat = $('#chat')) {
    if (!chat) return null;
    let maxId = null;
    for (const node of chat.children) {
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        if (!_isAssistantChatNode(node)) continue;
        const id = _chatNodeLogId(node);
        if (id && id > 0) maxId = maxId === null ? id : Math.max(maxId, id);
    }
    return maxId;
}

// The server can report a reply that has no bubble: folded into a service group, trimmed or
// older than the loaded tail. At the end of a confirmed window, its cursor covers those too.
function _coveredReplyLogId(orch, renderedId) {
    const latest = orch?.last_assistant_log_id;
    return latest > 0 && latest <= (_chatLogView()?.lastId || 0) ? Math.max(latest, renderedId || 0) : renderedId;
}

function _hasExplicitVisibleWatermark(orch) {
    return Boolean(orch && Object.prototype.hasOwnProperty.call(orch, 'last_assistant_log_id'));
}

function _seenMaxLogId(seenEntry) {
    if (!seenEntry) return null;
    const vals = [seenEntry.lastAssistantLogId, seenEntry.lastLogId]
        .filter(v => Number.isFinite(v) && v > 0);
    return vals.length ? Math.max(...vals) : null;
}

function _seenReplyLogId(seenEntry) {
    if (!seenEntry) return null;
    // Older entries may have only a general log frontier.
    if (!Object.hasOwn(seenEntry, 'lastAssistantLogId')) return _seenMaxLogId(seenEntry);
    const id = seenEntry.lastAssistantLogId;
    return Number.isFinite(id) && id > 0 ? id : 0;
}

function _isNewerActivity(orch, seenEntry) {
    if (!orch || !seenEntry) return false;
    // When the server explicitly reports `last_assistant_log_id` (real /api/orchestrators),
    // treat it as the authoritative visible-reply watermark so silent/background turns
    // (`status`, `tool`, `tool_result`, `thinking`, `turn_end`, `total_turns`, `last_log_id`)
    // never falsely mark a tab unread when no new visible message arrived.
    if (_hasExplicitVisibleWatermark(orch)) {
        if (!Number.isFinite(orch.last_assistant_log_id) || orch.last_assistant_log_id <= 0) {
            return false;
        }
        const seenMax = _seenReplyLogId(seenEntry);
        if (seenMax !== null) {
            return orch.last_assistant_log_id > seenMax;
        }
        if (seenEntry.lastTurnTs) {
            return Boolean(orch.last_turn_ts && _isNewerTurnTs(orch.last_turn_ts, seenEntry.lastTurnTs));
        }
        return true;
    }
    if (
        Number.isFinite(orch.total_turns) && orch.total_turns > 0
        && Number.isFinite(seenEntry.totalTurns)
        && orch.total_turns > seenEntry.totalTurns
    ) {
        return true;
    }
    if (orch.last_turn_ts && _isNewerTurnTs(orch.last_turn_ts, seenEntry.lastTurnTs)) return true;
    if (Number.isFinite(orch.last_log_id) && (!Number.isFinite(seenEntry.lastLogId) || orch.last_log_id > seenEntry.lastLogId)) {
        return true;
    }
    return false;
}

function _buildSeenEntry(orch, prev = null, explicitLastLogId = null, explicitAssistantLogId = null) {
    const p = prev || {};
    let nextTurnTs = p.lastTurnTs || null;
    if (orch?.last_turn_ts && (!nextTurnTs || _isNewerTurnTs(orch.last_turn_ts, nextTurnTs))) {
        nextTurnTs = orch.last_turn_ts;
    }
    const logIdCandidates = [
        p.lastLogId,
        orch?.last_log_id,
        orch?.last_assistant_log_id,
        explicitLastLogId,
        explicitAssistantLogId,
    ].filter(v => Number.isFinite(v) && v > 0);
    const nextLogId = logIdCandidates.length
        ? Math.max(...logIdCandidates)
        : (Number.isFinite(p.lastLogId) ? p.lastLogId : null);
    const assistantIdCandidates = [
        p.lastAssistantLogId,
        orch?.last_assistant_log_id,
        explicitAssistantLogId,
    ].filter(v => Number.isFinite(v) && v > 0);
    const nextAssistantId = assistantIdCandidates.length
        ? Math.max(...assistantIdCandidates)
        : (Number.isFinite(p.lastAssistantLogId) ? p.lastAssistantLogId : null);
    const candidateTurns = Number.isFinite(orch?.total_turns) ? orch.total_turns : null;
    const nextTurns = candidateTurns !== null
        ? (Number.isFinite(p.totalTurns) ? Math.max(p.totalTurns, candidateTurns) : candidateTurns)
        : (Number.isFinite(p.totalTurns) ? p.totalTurns : null);
    return {
        lastTurnTs: nextTurnTs,
        lastLogId: nextLogId,
        lastAssistantLogId: nextAssistantId,
        totalTurns: nextTurns,
        seenAt: Date.now(),
    };
}

function _recordScopeSeen(scope, orch = null, lastLogId = null, lastAssistantLogId = null) {
    if (!scope || (scope === currentScope && $('#chat')?.inert)) return;
    if (scope === currentScope && _pendingChatRestore && !_chatSnapshotReady) return;
    const meta = _chatLogView();
    if (scope === currentScope && meta?.unreadAfter) {
        const chat = $('#chat');
        if (meta.unreadGap || chat?._deferredTail || !_chatSnapshotReady || !_chatIsDocumentVisible() || !chat?.clientHeight
            || chat.dataset.offlineSnapshot === '1' || chat.scrollHeight - chat.scrollTop - chat.clientHeight > 2
            || (orch?.last_log_id || 0) > meta.lastId) return;
    }
    const seenMap = _loadSeenActivity();
    const prev = seenMap[scope] || {};
    const liveOrch = orch || orchData.find(o => o.scope === scope) || null;
    const hasReplyWatermark = _hasExplicitVisibleWatermark(liveOrch);
    const latestReplyId = liveOrch?.last_assistant_log_id || 0;
    const hasCurrentReply = lastAssistantLogId > 0 && scope === currentScope
        && liveOrch?.name === selectedAgent && _chatSessionId
        && liveOrch.id === _chatSessionId && _chatIsDocumentVisible();
    if (hasReplyWatermark) {
        // A list poll can advertise a reply ahead of the history or SSE we've rendered.
        if (lastAssistantLogId > 0 && !hasCurrentReply) return;
        if (latestReplyId > Math.max(prev.lastAssistantLogId || 0, lastAssistantLogId || 0)) return;
    }
    if (liveOrch) {
        if (
            Number.isFinite(lastAssistantLogId) && lastAssistantLogId > 0
            && Object.prototype.hasOwnProperty.call(liveOrch, 'last_assistant_log_id')
            && (!Number.isFinite(liveOrch.last_assistant_log_id) || lastAssistantLogId > liveOrch.last_assistant_log_id)
        ) {
            liveOrch.last_assistant_log_id = lastAssistantLogId;
        }
        if (
            Number.isFinite(lastLogId) && lastLogId > 0
            && Object.prototype.hasOwnProperty.call(liveOrch, 'last_log_id')
            && (!Number.isFinite(liveOrch.last_log_id) || lastLogId > liveOrch.last_log_id)
        ) {
            liveOrch.last_log_id = lastLogId;
        }
    }
    seenMap[scope] = _buildSeenEntry(liveOrch, prev, lastLogId, lastAssistantLogId);
    _saveSeenActivity(seenMap);
    if (hasReplyWatermark && hasCurrentReply && lastAssistantLogId >= latestReplyId) {
        _clearCurrentScopeUnread(scope);
    }
}

// Advances only the tab badge. The divider and the Telegram ack keep their own frontier.
function _recordReplySeen(orch, replyId) {
    if (!_hasExplicitVisibleWatermark(orch) || !(replyId > 0) || replyId < (orch.last_assistant_log_id || 0)
        || !_chatSessionId || orch.id !== _chatSessionId || !_chatIsDocumentVisible()) return;
    const seenMap = _loadSeenActivity();
    const prev = seenMap[orch.scope];
    if (replyId > (_seenReplyLogId(prev) || 0)) {
        seenMap[orch.scope] = {...(prev || _buildSeenEntry(null)), lastAssistantLogId: replyId, seenAt: Date.now()};
        _saveSeenActivity(seenMap);
    }
    _clearCurrentScopeUnread(orch.scope);
}

let _unreadTabs = new Set(_loadUnreadScopes());

// Every window rewrites the whole badge list. Adopt changes from the others, or a stale copy
// here would bring back a badge that was already read there.
if (typeof window !== 'undefined') window.addEventListener?.('storage', event => {
    if (event.key !== _UNREAD_SCOPES_KEY && event.key !== null) return;
    _unreadTabs = new Set(_loadUnreadScopes());
    updateOrchTabDots();
});

function _clearCurrentScopeUnread(scope) {
    if (scope !== currentScope || !_unreadTabs.has(currentScope)) return;
    _unreadTabs.delete(currentScope);
    _saveUnreadScopes();
    updateOrchTabDots();
}

function _hasAnyActivityWatermark(orch) {
    return Boolean(
        orch && (
            orch.last_turn_ts
            || Number.isFinite(orch.last_assistant_log_id)
            || Number.isFinite(orch.last_log_id)
            || (Number.isFinite(orch.total_turns) && orch.total_turns > 0)
        )
    );
}

// A foreign tab becomes unread (bright white + emerald check SVG) when its orchestrator
// produced a genuinely new visible reply while not currently viewed: when the server provides
// `last_assistant_log_id`, ONLY an advance of `last_assistant_log_id` beyond seen/previous
// watermarks can mark the tab unread (never trailing service/status/tool/thinking/turn_end logs).
function _markUnreadTurns(previous, current) {
    const seenMap = typeof _loadSeenActivity === 'function' ? _loadSeenActivity() : null;
    const isNewerTs = typeof _isNewerTurnTs === 'function'
        ? _isNewerTurnTs
        : ((a, b) => Boolean(a && (!b || String(a) > String(b))));
    let unreadDirty = false;
    let seenDirty = false;
    for (const fresh of current) {
        if (!fresh || fresh.parent_name) continue;
        const old = previous.find(o => o.name === fresh.name && o.scope === fresh.scope);
        const remote = fresh.tg_read_log_id;
        const latest = fresh.last_assistant_log_id;
        // A saved badge must not survive a reload once its reply has been read.
        if (!old && latest > 0 && _seenReplyLogId(seenMap?.[fresh.scope]) >= latest
            && _unreadTabs.delete(fresh.scope)) unreadDirty = true;
        if (seenMap && fresh.id && fresh.scope && Number.isSafeInteger(remote) && remote > 0
            && Number.isSafeInteger(latest) && latest > 0) {
            // Suppress echoes even on an already-seen tab or a partial advance.
            const key = JSON.stringify([fresh.scope, fresh.name, fresh.id]);
            const through = Math.min(remote, latest);
            _tgReadInbound.set(key, Math.max(through, _tgReadInbound.get(key) || 0));
            if (_tgReadPending?.key === key && _tgReadPending.frontier <= through) _cancelTgReadAck();
            if (remote >= latest) {
                const seen = seenMap[fresh.scope];
                const seenReply = _seenReplyLogId(seen) || 0;
                const sameCurrentSession = old?.id === fresh.id && !(old.last_assistant_log_id > latest);
                if (latest > seenReply && (!old || sameCurrentSession)) {
                    // A trailing service log is outside the proof. Leave local scroll anchors alone.
                    seenMap[fresh.scope] = _buildSeenEntry(null, seen, latest, latest);
                    seenDirty = true;
                    if (_unreadTabs.delete(fresh.scope)) unreadDirty = true;
                } else if (remote === latest && latest === seenReply && sameCurrentSession) {
                    // The persisted badge can outlive an already recorded seen watermark.
                    if (_unreadTabs.delete(fresh.scope)) unreadDirty = true;
                }
                continue;
            }
        }
        const hasAssistantIdField = Object.hasOwn(fresh, 'last_assistant_log_id');
        if (fresh.scope === currentScope && !hasAssistantIdField) {
            if ($('#chat')?.inert || (typeof _chatLogView === 'function' && (_pendingChatRestore || _chatLogView()?.unreadAfter))) continue;
            if (seenMap && typeof _hasAnyActivityWatermark === 'function' && _hasAnyActivityWatermark(fresh)) {
                const prevSeen = seenMap[fresh.scope];
                const nextEntry = _buildSeenEntry(fresh, prevSeen);
                if (
                    !prevSeen
                    || prevSeen.lastTurnTs !== nextEntry.lastTurnTs
                    || prevSeen.lastAssistantLogId !== nextEntry.lastAssistantLogId
                    || prevSeen.totalTurns !== nextEntry.totalTurns
                    || prevSeen.lastLogId !== nextEntry.lastLogId
                ) {
                    seenMap[fresh.scope] = nextEntry;
                    seenDirty = true;
                }
            }
            continue;
        }
        const orchIsRunning = fresh.status === 'running';
        const seen = seenMap ? seenMap[fresh.scope] : null;
        const receipt = seenMap && !old && !seen ? _chatReadReceipt(_chatPositionKey(fresh.scope, fresh.name)) : null;
        let shouldMark = false;
        if (hasAssistantIdField) {
            const seenMaxId = _seenReplyLogId(seen);
            const hasFreshReply = Number.isFinite(fresh.last_assistant_log_id) && fresh.last_assistant_log_id > 0;
            const alreadySeen = Boolean(hasFreshReply && seenMaxId !== null && fresh.last_assistant_log_id <= seenMaxId);
            if (old) {
                if (hasFreshReply && !alreadySeen) {
                    const newAssistantLog = !Number.isFinite(old.last_assistant_log_id)
                        || fresh.last_assistant_log_id > old.last_assistant_log_id;
                    const newerThanSeen = Boolean(
                        !orchIsRunning && seen && (
                            seenMaxId !== null
                                ? fresh.last_assistant_log_id > seenMaxId
                                : (old.status === 'running' && typeof _isNewerActivity === 'function' && _isNewerActivity(fresh, seen))
                        )
                    );
                    shouldMark = newAssistantLog || newerThanSeen;
                }
            } else if (seenMap) {
                if (seen) {
                    if (!orchIsRunning && hasFreshReply && !alreadySeen && typeof _isNewerActivity === 'function' && _isNewerActivity(fresh, seen)) {
                        shouldMark = true;
                    }
                } else if (receipt && latest > receipt) {
                    shouldMark = true;
                } else if (!_unreadTabs.has(fresh.scope) && typeof _hasAnyActivityWatermark === 'function' && _hasAnyActivityWatermark(fresh)) {
                    seenMap[fresh.scope] = _buildSeenEntry(fresh, null);
                    seenDirty = true;
                }
            }
            if (!shouldMark && !orchIsRunning && seenMap && seen && !_unreadTabs.has(fresh.scope)) {
                const nextEntry = _buildSeenEntry(fresh, seen);
                if (
                    seen.lastTurnTs !== nextEntry.lastTurnTs
                    || seen.lastAssistantLogId !== nextEntry.lastAssistantLogId
                    || seen.totalTurns !== nextEntry.totalTurns
                    || seen.lastLogId !== nextEntry.lastLogId
                ) {
                    seenMap[fresh.scope] = nextEntry;
                    seenDirty = true;
                }
            }
        } else if (old) {
            const seenMaxId = seen ? _seenMaxLogId(seen) : null;
            const newTurnTs = Boolean(
                fresh.last_turn_ts
                && isNewerTs(fresh.last_turn_ts, old.last_turn_ts)
                && (!seen?.lastTurnTs || isNewerTs(fresh.last_turn_ts, seen.lastTurnTs))
            );
            const newTotalTurns = Number.isFinite(fresh.total_turns)
                && Number.isFinite(old.total_turns)
                && fresh.total_turns > old.total_turns
                && (!Number.isFinite(seen?.totalTurns) || fresh.total_turns > seen.totalTurns);
            const newLogId = Number.isFinite(fresh.last_log_id)
                && (!Number.isFinite(old.last_log_id) || fresh.last_log_id > old.last_log_id)
                && (seenMaxId === null || fresh.last_log_id > seenMaxId);
            const newerThanSeen = Boolean(!orchIsRunning && seen && typeof _isNewerActivity === 'function' && _isNewerActivity(fresh, seen));
            shouldMark = _orchestratorTurnFinished(old, fresh)
                || newTurnTs
                || newTotalTurns
                || newLogId
                || newerThanSeen;
        } else if (seenMap) {
            if (seen) {
                if (!orchIsRunning && typeof _isNewerActivity === 'function' && _isNewerActivity(fresh, seen)) {
                    shouldMark = true;
                }
            } else if ((!receipt || !(fresh.last_log_id > receipt)) && !_unreadTabs.has(fresh.scope)
                && typeof _hasAnyActivityWatermark === 'function' && _hasAnyActivityWatermark(fresh)) {
                seenMap[fresh.scope] = _buildSeenEntry(fresh, null);
                seenDirty = true;
            }
        }
        if (shouldMark && !orchIsRunning && fresh.status !== 'broken') {
            if (!_unreadTabs.has(fresh.scope)) {
                _unreadTabs.add(fresh.scope);
                unreadDirty = true;
            }
            // The list can overtake the open chat. Recheck what is already on screen.
            if (fresh.scope === currentScope) _scheduleChatReadCapture();
        }
    }
    if (unreadDirty && typeof _saveUnreadScopes === 'function') _saveUnreadScopes();
    if (seenDirty && typeof _saveSeenActivity === 'function') _saveSeenActivity(seenMap);
}

function _renderOrchestrators(allOrchs, fromNetwork = false) {
    // Sub-orchestrators (have parent) get TG topics but don't show in top tab bar
    const fresh = allOrchs.filter(o => !o.parent_name);
    // The 60 s poll replaces orchData wholesale; compare first, or the transition is lost.
    _markUnreadTurns(orchData, fresh);
    orchData = fresh;
    const picker = $('#orch-picker');
    picker.innerHTML = '';
    for (const o of orchData) {
        _noteChatSession(o.scope, o.name, o.id);
        const opt = document.createElement('option');
        opt.value = o.scope;
        opt.dataset.id = o.id;
        opt.dataset.name = o.name;
        opt.textContent = o.name;
        picker.appendChild(opt);
    }

    const lastScope = localStorage.getItem('lastOrchScope');
    const lastName = localStorage.getItem('lastOrchName');
    const recentRaw = localStorage.getItem('recentOrchs');
    const recent = recentRaw ? JSON.parse(recentRaw) : [];

    // Порядок вкладок принадлежит ТОЛЬКО пользователю (`tabOrder`, перетаскивание внутри
    // renderOrchTabs). Раньше список сначала сортировался по недавно открытым, и вкладки
    // переставлялись сами: каждый клик менял `recentOrchs`, а после перезагрузки порядок
    // оказывался другим. Список сервера берём как есть; `recent` остаётся только памятью
    // о том, кого открыть по умолчанию.
    renderOrchTabs(orchData);

    if (orchData.length > 0 && !currentScope) {
        const match = orchData.find(o => o.scope === lastScope && o.name === lastName)
            || recent.map(name => orchData.find(o => o.name === name)).find(Boolean)
            || orchData[0];
        if (!window.OrchestraLogLocate?.initial?.(match)) selectOrchestrator(match.name, match.scope);
    }
    if (fromNetwork) void refreshPulse(currentScope);
}

async function _loadOrchestratorsNow() {
    const request = ++_orchListRequest;
    const auth = _chatAuthEpoch;
    try {
        const allOrchs = await api('/api/orchestrators', {
            pollKey: 'orchestrators',
            priority: 'critical',
        });
        if (request <= _orchListApplied || auth !== _chatAuthEpoch) return;
        _orchListApplied = request;
        // Данные только что получены. Без этой отметки дроссель в refreshSessions считает
        // их протухшими и через полсекунды тянет тот же список второй раз (#71).
        _orchFreshAt = Date.now();
        _renderOrchestrators(allOrchs, true);
        snapshotSave('orchestrators', allOrchs.map(({tg_read_log_id, ...row}) => row));
        Connection.clear('orchestrators');
    } catch (e) {
        if (auth !== _chatAuthEpoch) return;
        // Пустые вкладки без причины — это то, на что юзер и жалуется. Молчать нельзя:
        // без вкладок дашборд не выбирает scope, и не работает ВООБЩЕ ничего.
        console.warn(`orchestrators: ${e.name}: ${e.message}`);
        const snapshot = orchData.length ? null : snapshotLoad('orchestrators');
        if (snapshot) {
            _renderOrchestrators(snapshot.data);
            Connection.stale('orchestrators', snapshot.ts);
        } else if (!orchData.length) {
            Connection.fail('/api/orchestrators', e);
        }
    }
}

function loadOrchestrators() {
    return _pollCoalesce('orchestrators-request', _loadOrchestratorsNow);
}

function _applyTabOrder(list) {
    const saved = JSON.parse(localStorage.getItem('tabOrder') || '[]');
    if (!saved.length) return list;
    return [...list].sort((a, b) => {
        const ai = saved.indexOf(a.name);
        const bi = saved.indexOf(b.name);
        if (ai >= 0 && bi >= 0) return ai - bi;
        if (ai >= 0) return -1;
        if (bi >= 0) return 1;
        return 0;
    });
}

function _saveTabOrder() {
    const tabs = $('#orch-tabs');
    const order = [...tabs.querySelectorAll('.orch-tab')].map(t => t.dataset.orchName);
    localStorage.setItem('tabOrder', JSON.stringify(order));
}

function _getHiddenTabs() {
    try { return new Set(JSON.parse(localStorage.getItem('orchestra_hidden_tabs') || '[]')); } catch { return new Set(); }
}
function _setHiddenTabs(set) {
    localStorage.setItem('orchestra_hidden_tabs', JSON.stringify([...set]));
}

// Словарь статусов (_STATUS_ICON/_COLOR/_BG/_TITLE) — в theme.js, цвета — токены --status-*.

function _orchState(o) {
    // broken важнее занятости: у сломанного worktree «running» не значит ничего.
    if (o.status === 'broken') return 'broken';
    if (o.status === 'running' || o.any_running) return 'running';
    if (o.any_waiting) return 'waiting';
    return 'idle';
}

function _paintStatusDot(dot, o, opts = {}) {
    const state = _orchState(o);
    const isUnread = Boolean(opts.unread);
    const orchOwnIdle = o.status !== 'running' && o.status !== 'broken';
    const visualState = orchOwnIdle && isUnread ? 'ready' : state;
    dot.dataset.status = visualState;
    dot.style.color = typeof statusColor === 'function' ? statusColor(visualState) : '';
    dot.style.backgroundColor = '';
    if (typeof statusIconElement === 'function') {
        dot.replaceChildren(statusIconElement(visualState, {size: opts.size || 16}));
    } else {
        dot.textContent = _STATUS_ICON[state] || '';
    }
    dot.title = _STATUS_TITLE[visualState] || _STATUS_TITLE[state] || '';
}

function _orchestratorTurnFinished(previous, current) {
    return previous.status === 'running' && current.status !== 'running';
}

function _syncUnreadDot(tab, scope, orch = null) {
    // Eliminate legacy red teardrop dots completely (V-1402 T3 Code sidebar).
    tab.querySelectorAll('.tab-unread').forEach(node => node.remove());
    const o = orch || (typeof orchData !== 'undefined' && Array.isArray(orchData)
        ? orchData.find(x => x.scope === scope) : null);
    const baseState = o && typeof _orchState === 'function' ? _orchState(o) : null;
    const orchOwnRunning = Boolean(o && o.status === 'running');
    const isActive = tab.classList.contains('active');
    const isUnread = !isActive && !orchOwnRunning && baseState !== 'broken' && _unreadTabs.has(scope);
    tab.classList.toggle('is-unread', isUnread);
    tab.dataset.unread = isUnread ? '1' : '0';
    if (baseState) tab.dataset.orchState = baseState;
    const dot = tab.querySelector('.tab-dot');
    if (dot && o && typeof _paintStatusDot === 'function') {
        _paintStatusDot(dot, o, {unread: isUnread});
    }
}

function renderOrchTabs(sorted) {
    const tabs = $('#orch-tabs');
    tabs.innerHTML = '';
    const ordered = _applyTabOrder(sorted);
    const hidden = _getHiddenTabs();
    let dragTab = null;
    _updateHiddenBtn();
    for (const o of ordered) {
        if (hidden.has(o.name)) continue;
        const tab = document.createElement('button');
        const isActive = o.name === selectedAgent && o.scope === currentScope;
        const baseState = _orchState(o);
        tab.className = `orch-tab${isActive ? ' active' : ''}`;
        tab.dataset.orchName = o.name;
        tab.dataset.scope = o.scope;
        tab.dataset.orchState = baseState;
        tab.draggable = true;

        const label = document.createElement('span');
        label.className = 'orch-tab-label';
        const shortName = o.name.replace(/-orchestrator$/, '');
        label.textContent = shortName;
        label.dataset.i18nSkip = '1';  // имя оркестратора — данные, не надпись
        tab.appendChild(label);

        const rightCluster = document.createElement('span');
        rightCluster.className = 'orch-tab-right';
        if (o.model) {
            // Subtle model dot aligned cleanly on the right before status icon.
            const modelDot = document.createElement('span');
            modelDot.className = 'ds-model-dot orch-tab-model';
            modelDot.style.setProperty('--ds-c', modelColorVar(o.model));
            modelDot.title = _shortModel(o.model);
            rightCluster.appendChild(modelDot);
        }
        const dot = document.createElement('span');
        dot.className = 'tab-dot';
        _paintStatusDot(dot, o);
        rightCluster.appendChild(dot);
        tab.appendChild(rightCluster);

        tab.title = o.scope;
        _syncUnreadDot(tab, o.scope, o);
        tab.addEventListener('click', () => selectOrchestrator(o.name, o.scope));
        tab.addEventListener('dragstart', (e) => {
            dragTab = tab;
            tab.style.opacity = '0.4';
            e.dataTransfer.effectAllowed = 'move';
        });
        tab.addEventListener('dragend', () => {
            tab.style.opacity = '';
            dragTab = null;
            tabs.querySelectorAll('.orch-tab').forEach(t => { t.style.borderTop = ''; t.style.borderLeft = ''; });
        });
        tab.addEventListener('dragover', (e) => {
            e.preventDefault();
            e.dataTransfer.dropEffect = 'move';
            if (!dragTab || dragTab === tab) return;
            const rect = tab.getBoundingClientRect();
            const mid = rect.top + rect.height / 2;
            tabs.querySelectorAll('.orch-tab').forEach(t => { t.style.borderTop = ''; t.style.borderLeft = ''; });
            if (e.clientY < mid) {
                tab.style.borderTop = '2px solid var(--accent)';
            } else {
                const next = tab.nextElementSibling;
                if (next) next.style.borderTop = '2px solid var(--accent)';
            }
        });
        tab.addEventListener('drop', (e) => {
            e.preventDefault();
            if (!dragTab || dragTab === tab) return;
            const rect = tab.getBoundingClientRect();
            const mid = rect.top + rect.height / 2;
            if (e.clientY < mid) {
                tabs.insertBefore(dragTab, tab);
            } else {
                tabs.insertBefore(dragTab, tab.nextSibling);
            }
            tabs.querySelectorAll('.orch-tab').forEach(t => { t.style.borderTop = ''; t.style.borderLeft = ''; });
            _saveTabOrder();
        });
        tabs.appendChild(tab);
    }
}

let _dropDragCounter = 0;
function _hideDropHint() {
    _dropDragCounter = 0;
    const input = $('#chat-input');
    if (!input) return;
    if ('origPlaceholder' in input.dataset) {
        input.placeholder = input.dataset.origPlaceholder;
        delete input.dataset.origPlaceholder;
    }
    input.classList.remove('border-indigo-400');
}

function _showDropHint(input) {
    if (!('origPlaceholder' in input.dataset)) input.dataset.origPlaceholder = input.placeholder;
    input.placeholder = T('📎 Drop files here');
    input.classList.add('border-indigo-400');
}

function _insertPathAtCaret(input, path, url, showPreview = true) {
    // Путь встаёт туда, где каретка (заменяя выделение): юзер в этот момент печатает,
    // и дописывание в конец уводило бы его текст ЗА путь
    const start = input.selectionStart ?? input.value.length;
    const end = input.selectionEnd ?? start;
    const before = input.value.slice(0, start);
    const after = input.value.slice(end);
    const prefix = before && !before.endsWith('\n') ? '\n' : '';
    // В конце строки за путём ставим пробел: без него следующий символ прилипает
    // к пути и ломает его. Когда дальше уже есть текст, разделителем служит перевод строки.
    const suffix = after ? (after.startsWith('\n') ? '' : '\n') : ' ';
    input.value = before + prefix + path + suffix + after;
    const caret = before.length + prefix.length + path.length + (after ? 0 : suffix.length);
    input.focus();
    input.setSelectionRange(caret, caret);
    pastedImages.push(url);
    if (showPreview) showImagePreview(url, path);
}

async function _handleChatDrop(input, dataTransfer) {
    _syncChatDropError();
    const files = [...(dataTransfer?.files || [])];
    if (files.length) {
        const batch = files.length > 1 ? {} : null;
        files.forEach(file => { void _trackUpload(_uploadToChat(file, file.name, null, batch)); });
        input.focus();
        return;
    }
    const path = dataTransfer?.getData('text/plain');
    if (!path) return;
    const url = /\.(png|jpg|jpeg|gif|webp|svg)$/i.test(path)
        ? `/api/files/raw?path=${encodeURIComponent(path)}` : path;
    _insertPathAtCaret(input, path, url);
}

function _hasDropType(dataTransfer, type) {
    return [...(dataTransfer?.types || [])].includes(type);
}

function _isChatDrop(dataTransfer) {
    return _hasDropType(dataTransfer, 'Files') || _hasDropType(dataTransfer, 'text/plain');
}

function initChatDrop() {
    document.addEventListener('dragenter', (e) => {
        const input = e.target.closest?.('#chat-input');
        if (!input || !_isChatDrop(e.dataTransfer)) return;
        _dropDragCounter++;
        _showDropHint(input);
    });
    document.addEventListener('dragleave', (e) => {
        if (!e.target.closest?.('#chat-input')) return;
        _dropDragCounter--;
        if (_dropDragCounter <= 0) _hideDropHint();
    });
    document.addEventListener('dragover', (e) => {
        const input = e.target.closest?.('#chat-input');
        if (input && _isChatDrop(e.dataTransfer)) {
            e.preventDefault();
            e.dataTransfer.dropEffect = 'copy';
        } else if (_hasDropType(e.dataTransfer, 'Files')) {
            e.preventDefault();
        }
    });
    document.addEventListener('drop', (e) => {
        const input = e.target.closest?.('#chat-input');
        if (_hasDropType(e.dataTransfer, 'Files')) e.preventDefault();
        _hideDropHint();
        if (!input || !_isChatDrop(e.dataTransfer)) return;
        e.preventDefault();
        _handleChatDrop(input, e.dataTransfer)
            .catch(error => _showChatDropError(`Drop failed — ${error.message}`));
    });
}

function initTabContextMenu() {
    let menu = null;
    const close = () => { if (menu) { menu.remove(); menu = null; } };
    document.addEventListener('click', close);
    document.addEventListener('contextmenu', (e) => {
        const tab = e.target.closest('.orch-tab');
        if (!tab) { close(); return; }
        e.preventDefault();
        close();
        const name = tab.dataset.orchName;
        const scope = tab.title;
        menu = document.createElement('div');
        menu.style.cssText = `position:fixed;left:${e.clientX}px;top:${e.clientY}px;z-index:9999;background:rgba(15,23,42,0.95);border:1px solid rgba(71,85,105,0.5);border-radius:8px;padding:4px 0;backdrop-filter:blur(12px);min-width:120px;box-shadow:0 8px 24px rgba(0,0,0,0.4)`;
        const mkItem = (label, color, fn) => {
            const item = document.createElement('div');
            item.style.cssText = `padding:6px 14px;font-size:12px;color:${color};cursor:pointer;white-space:nowrap`;
            item.textContent = label;
            item.addEventListener('mouseenter', () => item.style.background = 'rgba(51,65,85,0.5)');
            item.addEventListener('mouseleave', () => item.style.background = '');
            item.addEventListener('click', (ev) => { ev.stopPropagation(); close(); fn(); });
            return item;
        };
        menu.appendChild(mkItem(T('👁 Hide'), '#94a3b8', () => {
            const h = _getHiddenTabs(); h.add(name); _setHiddenTabs(h);
            renderOrchTabs(orchData);
        }));
        menu.appendChild(mkItem(T('📁 Change folder'), '#60a5fa', () => {
            changeOrchScope(name, scope);
        }));
        menu.appendChild(mkItem(T('🗑 Delete'), '#ef4444', () => confirmOrchestratorDelete(name, scope)));
        document.body.appendChild(menu);
        const rect = menu.getBoundingClientRect();
        if (rect.right > window.innerWidth) menu.style.left = (window.innerWidth - rect.width - 8) + 'px';
        if (rect.bottom > window.innerHeight) menu.style.top = (window.innerHeight - rect.height - 8) + 'px';
    });
}

function changeOrchScope(name, oldScope) {
    const modal = $('#change-scope-modal');
    if (!modal) return;
    const pathInput = $('#change-scope-path');
    const errorEl = $('#change-scope-error');
    const picker = $('#change-scope-picker');
    $('#change-scope-name').textContent = name;
    pathInput.value = oldScope;
    errorEl.classList.add('hidden');
    picker.classList.add('hidden');
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    pathInput.focus();
    pathInput.select();

    const close = () => { modal.classList.remove('flex'); modal.classList.add('hidden'); };

    const doMove = async () => {
        const ns = pathInput.value.trim().replace(/\/+$/, '');
        if (!ns || ns === oldScope) { close(); return; }
        errorEl.classList.add('hidden');
        try {
            const res = await api(`/api/orchestrators/${name}/change-scope`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ old_scope: oldScope, new_scope: ns }),
            });
            close();
            await loadOrchestrators();
            selectOrchestrator(name, res.scope || ns);
        } catch (e) {
            errorEl.textContent = e.message;
            errorEl.classList.remove('hidden');
        }
    };

    const browseBtn = $('#change-scope-browse');
    const onBrowse = async () => {
        picker.innerHTML = `<div class="p-2 text-xs text-slate-500">${T('Loading...')}</div>`;
        picker.classList.remove('hidden');
        try {
            const projects = await api('/api/projects');
            picker.innerHTML = '';
            for (const p of projects) {
                const item = document.createElement('div');
                item.className = 'px-3 py-2 text-sm cursor-pointer hover:bg-slate-800 border-b border-slate-800/50';
                item.innerHTML = `<span class="text-white font-medium">${escHtml(p.name)}</span> <span class="text-slate-500 text-xs">${escHtml(p.path)}</span>`;
                item.addEventListener('click', () => { pathInput.value = p.path; picker.classList.add('hidden'); });
                picker.appendChild(item);
            }
        } catch { picker.innerHTML = `<div class="p-2 text-xs text-red-400">${T('Failed to load')}</div>`; }
    };

    const cleanup = () => {
        document.removeEventListener('keydown', onKey);
        $('#change-scope-close').removeEventListener('click', closeHandler);
        $('#change-scope-cancel').removeEventListener('click', closeHandler);
        $('#change-scope-confirm').removeEventListener('click', confirmHandler);
        browseBtn.removeEventListener('click', onBrowse);
    };
    const closeHandler = () => { close(); cleanup(); };
    // doMove is async — cleanup only after successful close, not on error
    const confirmHandler = async () => { await doMove(); if (modal.classList.contains('hidden')) cleanup(); };
    const onKey = (e) => { if (e.key === 'Escape') { closeHandler(); } else if (e.key === 'Enter') { confirmHandler(); } };

    document.addEventListener('keydown', onKey);
    $('#change-scope-close').addEventListener('click', closeHandler);
    $('#change-scope-cancel').addEventListener('click', closeHandler);
    $('#change-scope-confirm').addEventListener('click', confirmHandler);
    browseBtn.addEventListener('click', onBrowse);
    modal.addEventListener('click', (e) => { if (e.target === modal) { close(); cleanup(); } }, { once: true });
}

// Диалог подтверждения собирается на время одного ответа и удаляется целиком:
// галочка TG-топиков каждый раз начинается снятой, а обработчики не копятся.
function confirmOrchestratorDelete(name, scope) {
    const overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 bg-black/60 backdrop-filter backdrop-blur-sm z-50 flex items-center justify-center';
    overlay.innerHTML = `
        <div class="glass glow rounded-xl p-6 w-[380px]">
            <div class="flex items-center justify-between mb-4">
                <h2 class="text-sm font-bold">${escHtml(T('Delete Orchestrator'))}</h2>
                <button data-act="cancel" class="text-slate-500 hover:text-white text-lg">✕</button>
            </div>
            <p class="text-xs text-slate-300 mb-4">${escHtml(T('Delete "{name}" and all its workers?', {name}))}</p>
            <label class="flex items-center gap-2 mb-4 cursor-pointer text-xs text-slate-400">
                <input data-role="tg-topics" type="checkbox" class="accent-indigo-500">
                ${escHtml(T('Also delete associated TG topics'))}
            </label>
            <div class="flex gap-2">
                <button data-act="cancel" class="flex-1 px-3 py-2 bg-slate-800 hover:bg-slate-700 rounded-lg text-xs transition-colors">${escHtml(T('Cancel'))}</button>
                <button data-act="delete" class="flex-1 px-3 py-2 bg-red-900 hover:bg-red-800 rounded-lg text-xs font-medium transition-colors">${escHtml(T('Delete'))}</button>
            </div>
        </div>`;
    overlay.addEventListener('click', (e) => {
        const act = e.target === overlay ? 'cancel' : e.target.closest('[data-act]')?.dataset.act;
        if (!act) return;
        const withTopics = overlay.querySelector('[data-role="tg-topics"]').checked;
        overlay.remove();
        if (act !== 'delete') return;
        const query = new URLSearchParams({ scope, delete_tg_topics: String(withTopics) });
        api(`/api/orchestrators/${name}?${query}`, { method: 'DELETE' })
            .then(() => loadOrchestrators(), (err) => alert(`Delete failed: ${err.message}`));
    });
    document.body.appendChild(overlay);
}

function _updateHiddenBtn() {
    const btn = $('#hidden-tabs-btn');
    if (!btn) return;
    const hidden = _getHiddenTabs();
    const hasHidden = [...hidden].some(n => orchData.find(o => o.name === n));
    btn.classList.toggle('hidden', !hasHidden);
    if (!hasHidden) {
        document.getElementById('hidden-tabs-dropdown')?.remove();
        return;
    }
    btn.textContent = `👁 ${[...hidden].filter(n => orchData.find(o => o.name === n)).length}`;
    _renderHiddenTabsDropdown(document.getElementById('hidden-tabs-dropdown'));
}

function _renderHiddenTabsDropdown(dd) {
    if (!dd) return;
    const items = [..._getHiddenTabs()]
        .map(name => orchData.find(o => o.name === name))
        .filter(Boolean);
    if (!items.length) {
        dd.remove();
        return;
    }
    dd.replaceChildren();
    for (const o of items) {
        const item = document.createElement('div');
        item.dataset.orchName = o.name;
        item.style.cssText = 'display:flex;align-items:center;gap:7px;padding:6px 10px;font-size:12px;color:var(--ink-muted);cursor:pointer;white-space:nowrap';

        const restore = document.createElement('span');
        restore.textContent = '👁';
        restore.setAttribute('aria-hidden', 'true');

        const status = document.createElement('span');
        status.className = 'tab-dot hidden-tab-status';
        status.style.cssText = 'display:inline-flex;align-items:center;justify-content:center;width:17px;height:17px;flex:0 0 17px;border-radius:50%;font-size:10px;line-height:1';
        _paintStatusDot(status, o);

        const label = document.createElement('span');
        label.className = 'hidden-tab-name';
        label.style.cssText = 'overflow:hidden;text-overflow:ellipsis';
        label.textContent = o.name.replace(/-orchestrator$/, '');
        label.dataset.i18nSkip = '1';

        item.append(restore, status, label);
        item.addEventListener('mouseenter', () => item.style.background = 'rgba(51,65,85,0.5)');
        item.addEventListener('mouseleave', () => item.style.background = '');
        item.addEventListener('click', () => {
            const hidden = _getHiddenTabs();
            hidden.delete(o.name);
            _setHiddenTabs(hidden);
            dd.remove();
            renderOrchTabs(orchData);
        });
        dd.appendChild(item);
    }
}

function initHiddenTabsBtn() {
    const btn = $('#hidden-tabs-btn');
    if (!btn) return;
    btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const existing = document.getElementById('hidden-tabs-dropdown');
        if (existing) { existing.remove(); return; }
        const hidden = _getHiddenTabs();
        const items = [...hidden].filter(n => orchData.find(o => o.name === n));
        if (!items.length) return;
        const dd = document.createElement('div');
        dd.id = 'hidden-tabs-dropdown';
        const rect = btn.getBoundingClientRect();
        const spaceAbove = Math.max(120, rect.top - 12);
        const bottomPx = Math.max(8, window.innerHeight - rect.top + 4);
        const leftPx = Math.max(8, Math.min(rect.left, window.innerWidth - 220));
        dd.style.cssText = `position:fixed;left:${leftPx}px;bottom:${bottomPx}px;max-height:${spaceAbove}px;overflow-y:auto;z-index:9999;background:rgba(15,23,42,0.95);border:1px solid rgba(71,85,105,0.5);border-radius:8px;padding:4px 0;backdrop-filter:blur(12px);min-width:160px;box-shadow:0 8px 24px rgba(0,0,0,0.4)`;
        document.body.appendChild(dd);
        _renderHiddenTabsDropdown(dd);
        const closeDd = (ev) => { if (!dd.contains(ev.target) && ev.target !== btn) { dd.remove(); document.removeEventListener('click', closeDd); } };
        setTimeout(() => document.addEventListener('click', closeDd), 0);
    });
    const tabsEl = $('#orch-tabs');
    if (tabsEl) {
        tabsEl.addEventListener('wheel', (e) => {
            e.preventDefault();
            tabsEl.scrollLeft += e.deltaY;
        }, { passive: false });
    }
}

function updateOrchTabDots() {
    const tabs = document.querySelectorAll('#orch-tabs .orch-tab');
    tabs.forEach(tab => {
        const scope = tab.dataset.scope || tab.title;
        const o = orchData.find(x => x.scope === scope);
        if (!o) return;
        const dot = tab.querySelector('.tab-dot');
        if (dot) _paintStatusDot(dot, o);
        _syncUnreadDot(tab, scope, o);
    });
    _updateHiddenBtn();
}

function _syncActiveOrchTab(name, scope) {
    const tabsEl = $('#orch-tabs');
    if (!tabsEl) return false;
    const tabs = tabsEl.querySelectorAll('.orch-tab');
    let matched = false;
    tabs.forEach(tab => {
        const isActive = tab.dataset.orchName === name && tab.dataset.scope === scope;
        const changed = tab.classList.contains('active') !== isActive;
        tab.classList.toggle('active', isActive);
        if (isActive) matched = true;
        if (changed) {
            const o = orchData.find(x => x.scope === tab.dataset.scope && x.name === tab.dataset.orchName);
            if (o) _syncUnreadDot(tab, o.scope, o);
        }
    });
    return matched;
}

function selectOrchestrator(name, scope, agent = null) {
    const picker = $('#orch-picker');
    picker.value = scope;
    const opt = [...picker.options].find(o => o.dataset.name === name && o.value === scope);
    if (opt) picker.selectedIndex = opt.index;

    // Последние 10 открытых: нужны, только чтобы выбрать, кого открыть при следующем
    // запуске без сохранённого выбора. Порядок вкладок отсюда НЕ берётся.
    try {
        const recent = JSON.parse(localStorage.getItem('recentOrchs') || '[]');
        const filtered = recent.filter(n => n !== name);
        filtered.unshift(name);
        localStorage.setItem('recentOrchs', JSON.stringify(filtered.slice(0, 10)));
    } catch {}  // a full or blocked storage must not stop navigation

    onOrchestratorChange(null, agent);
    if (!_syncActiveOrchTab(name, scope)) renderOrchTabs(orchData);
}

// Отрисовать готовые строки журнала и выставить отметки, от которых пляшет connectSSE.
// Отличает проигрывание истории от живой строки: часть отрисовки имеет побочные эффекты
// (обновить панель задач), и в прошлом они не нужны. Флаг, а не параметр, потому что
// addChatEntry зовут из десятка мест и протаскивать признак через все — шум.
// NB: объявлен выше, рядом с _chatFollow — _trimChatNodes читает его раньше этой строки,
// а `let` не поднимается: обращение до инициализации бросило бы ReferenceError.

function _renderHistory(agent, rows, options = {}) {
    _resetChatFrameState();
    _chatTrimLimit = MAX_CHAT_NODES;
    const meta = chatLogs[agent] = _newChatLogState();
    meta.unreadAfter = options.unreadAfter ?? null;
    meta.unreadGap = Boolean(options.unreadGap);
    meta.expandedUnread = Boolean(meta.unreadAfter && rows.length > _CHAT_PAGE);
    const chat = $('#chat');
    if (chat) chat._deferredTail = null;
    // Batch all history nodes into a DocumentFragment so the entire snapshot mounts in
    // one layout/MutationObserver pass without per-message reflows.
    const frag = document.createDocumentFragment();
    _replayingHistory = true;
    _historyRenderRoot = frag;
    let markUnread = Boolean(meta.unreadAfter && !meta.unreadGap);
    try {
        for (const raw of rows) {
            if (markUnread && raw.id > meta.unreadAfter && raw.type !== 'cache_bust_detected') {
                frag.appendChild(_createUnreadDivider());
                markUnread = false;
            }
            const l = _chatProjection(chat?._snapshot, raw);
            addChatEntry(l.type, l.content, l.ts, null, l);
            if (!Number.isFinite(l.id)) continue;
            if (l.id > meta.lastId) meta.lastId = l.id;
            if (meta.firstId === null || l.id < meta.firstId) meta.firstId = l.id;
        }
    } finally {
        _historyRenderRoot = null;
        _replayingHistory = false;
        if (chat) {
            for (const group of frag.querySelectorAll('.t3-activity-group')) _t3UpdateGroupHeader(group);
            chat.appendChild(frag);
            window.rebindVisualObserver?.(chat);
        }
    }
    if (chat && meta.expandedUnread) {
        _chatTrimLimit = Math.max(_chatTrimLimit, chat.children.length + MAX_CHAT_NODES);
    } else if (chat && chat.children.length > _chatTrimLimit) {
        _chatTrimLimit = chat.children.length + 50;
    }
    const explicitHasMore = typeof options?.hasMore === 'boolean' ? options.hasMore : null;
    meta.canLoadOlder = explicitHasMore !== null ? explicitHasMore : rows.length > 0;
    if (options.preview) {
        updateLoadMoreBtn();
        return;
    }
    if (currentScope && !meta.unreadAfter) {
        const activeOrch = orchData.find(o => o.scope === currentScope && o.name === agent);
        if (activeOrch) {
            const maxAssistantId = _maxAssistantLogIdFromRows(rows);
            _recordScopeSeen(
                currentScope,
                activeOrch,
                Number.isFinite(meta.lastId) && meta.lastId > 0 ? meta.lastId : null,
                _coveredReplyLogId(activeOrch, maxAssistantId),
            );
        }
    }
    updateLoadMoreBtn();
    const posKey = _chatPositionKey();
    const restoredUnread = posKey ? _restoreChatAnchor(posKey) : false;
    if (!restoredUnread) {
        _chatFollow = true;
        _chatHasNewBelow = false;
        if (chat) chat.scrollTop = chat.scrollHeight;
        _atBottomCache = null;
        scrollAfterLoad = false;
        if (_chatIsDocumentVisible()) _scheduleChatReadCapture();
        _syncChatJumpButton();
    }
    _scheduleChatInitialSettle();
}

function _afterPaint(fn) {
    if (typeof requestAnimationFrame !== 'function') return setTimeout(fn, 0);
    requestAnimationFrame(() => requestAnimationFrame(fn));
}

const _CHAT_BACKFILL_MIN_VISIBLE = 3;
const _CHAT_BACKFILL_PAGE_SIZE = 200;
const _CHAT_BACKFILL_MAX_PAGES = 5;
const _CHAT_BACKFILL_BUDGET_MS = 1500;
const _CHAT_VISIBLE_CONVERSATION_TYPES = new Set([
    'user',
    'user_message',
    'text',
    'assistant',
    'error',
]);
const _historyFetchMeta = new WeakMap();
const _CHAT_UNREAD_CONTEXT = 15;
const _CHAT_UNREAD_MAX_ROWS = 200;
const _CHAT_UNREAD_PAGE = 100;
const _CHAT_UNREAD_MAX_BYTES = 8 * 1024 * 1024;
const _CHAT_UNREAD_BUDGET_MS = 1500;

// Tool, reasoning and status rows after the receipt are not unread messages. A window of
// nothing else cannot rule out a message above it, so there the receipt stays.
function _chatUnreadReceipt(rows, afterId, hasMore) {
    if (!afterId || !(rows.at(-1)?.id > afterId)) return null;
    const messages = rows.filter(_isVisibleConversationRow);
    const unknown = !messages.length && hasMore && rows[0].id > afterId;
    return unknown || messages.at(-1)?.id > afterId ? afterId : null;
}

// Tool and reasoning steps fold into one card per run; every other row mounts its own node,
// and so do calls the chat always shows, like messages to other agents.
function _chatRowFolds(row) {
    return row.type === 'thinking'
        || (row.type === 'tool' && _t3IsNoiseCategory(_t3ExtractToolMeta(row.content, row).category));
}

// Index of the oldest row that still fits a bounded window of mounted nodes.
function _chatWindowStart(rows) {
    let nodes = 0, folded = false;
    for (let index = rows.length - 1; index >= 0; index--) {
        if (rows[index].type === 'tool_result') continue;  // It joins the card of its call.
        const step = _chatRowFolds(rows[index]);
        if (!(step && folded) && ++nodes > _CHAT_UNREAD_MAX_ROWS) return index + 1;
        folded = step;
    }
    return 0;
}

function _chatUnreadOlderLimit(rows, afterId, hasMore) {
    if (!hasMore || !afterId || !(rows.at(-1)?.id > afterId)) return 0;
    if (rows[0].id > afterId) return _CHAT_UNREAD_PAGE;
    return Math.max(0, _CHAT_UNREAD_CONTEXT - rows.slice(0, _CHAT_UNREAD_CONTEXT).filter(row => row.id <= afterId).length);
}

function _isChatHistoryPage(rows, sessionId, beforeId) {
    return Array.isArray(rows) && rows.every((row, index) => row?.session_id === sessionId
        && Number.isSafeInteger(row?.id) && row.id > 0 && row.id < beforeId
        && (!index || row.id > rows[index - 1].id));
}

async function _expandChatUnreadHistory(name, scope, rows, hasMore, afterId, signal) {
    if (!_chatUnreadOlderLimit(rows, afterId, hasMore)) return {rows, hasMore, failedSoft: false};
    const tail = rows;
    const sessionId = rows.at(-1).session_id;
    let bytes = _chatEncoder.encode(JSON.stringify(rows)).length;
    const deadline = performance.now() + _CHAT_UNREAD_BUDGET_MS;
    let failedSoft = false;
    for (let wanted; (wanted = _chatUnreadOlderLimit(rows, afterId, hasMore));) {
        signal?.throwIfAborted();
        const limit = Math.min(wanted, _CHAT_UNREAD_MAX_ROWS - rows.length);
        const remainingBytes = _CHAT_UNREAD_MAX_BYTES - bytes;
        const remainingMs = Math.floor(deadline - performance.now());
        if (limit <= 0 || remainingBytes <= 0 || remainingMs <= 0) break;
        const firstId = rows[0].id;
        const q = new URLSearchParams({scope, before_id: String(firstId), limit: String(limit),
            compact_tools: '1', cap: String(_CHAT_ROW_CAP), max_bytes: String(Math.min(1048576, remainingBytes))});
        let older;
        try {
            older = await api(`/api/sessions/${encodeURIComponent(name)}/logs?${q}`, {
                signal, priority: 'critical', cache: 'no-store', timeoutMs: remainingMs, optional: true,
            });
            signal?.throwIfAborted();
            if (!_isChatHistoryPage(older, sessionId, firstId) || older.length > limit) {
                throw new TypeError('Invalid older chat page');
            }
        } catch (error) {
            if (signal?.aborted || error.name === 'AbortError' || _chatAccessDenied(error)) throw error;
            failedSoft = true;
            break;
        }
        if (!older.length) {
            hasMore = false;
            break;
        }
        bytes += _chatEncoder.encode(JSON.stringify(older)).length;
        if (bytes > _CHAT_UNREAD_MAX_BYTES) break;
        rows = older.concat(rows);
        // max_bytes can shorten a page even when many rows remain.
        hasMore = rows[0].id > 1;
    }
    // Keep the entire original page and only the nearest read context from the older pages.
    const firstUnread = rows.findIndex(row => row.id > afterId);
    const extraContext = Math.min(rows.length - tail.length, Math.max(0, firstUnread - _CHAT_UNREAD_CONTEXT));
    return {rows: extraContext ? rows.slice(extraContext) : rows, hasMore: hasMore || extraContext > 0, failedSoft};
}

function _isVisibleConversationRow(row) {
    if (!row || typeof row !== 'object') return false;
    const type = String(row.type || '');
    if (!_CHAT_VISIBLE_CONVERSATION_TYPES.has(type)) return false;
    const rawContent = (type === 'user_message' && typeof row.display_content === 'string' && row.display_content.trim())
        ? row.display_content
        : String(row.content || '');
    if (!rawContent.trim()) return false;
    if (type === 'error' && /^compact attempt \d+\/\d+ failed:/.test(rawContent)) return false;
    if (typeof _t3IsHiddenGuardNotice === 'function' && _t3IsHiddenGuardNotice(type, rawContent, row)) return false;
    if (typeof _t3ParseGuardNotice === 'function' && _t3ParseGuardNotice(type, rawContent, row)) return false;
    return true;
}

function _minFiniteRowId(rows) {
    let minId = Infinity;
    for (const row of rows) {
        const id = Number(row?.id);
        if (Number.isFinite(id) && id > 0 && id < minId) minId = id;
    }
    return Number.isFinite(minId) ? minId : null;
}

// #V-1471: When the newest 100 raw rows are all tool/tool_result/thinking (which collapse into
// a single .t3-activity-group), auto-backfill older pages within strict count & time bounds so
// opening a busy running session immediately shows real conversation bubbles instead of an empty chat.
async function _backfillEmptyHistory(name, scope, initialRows, signal) {
    const seenIds = new Set();
    let visibleCount = 0;
    for (const row of initialRows) {
        const id = Number(row?.id);
        if (Number.isFinite(id) && id > 0) seenIds.add(id);
        if (_isVisibleConversationRow(row)) visibleCount += 1;
    }
    let oldestId = _minFiniteRowId(initialRows);
    if (initialRows.length < _CHAT_PAGE) {
        return { rows: initialRows, hasMore: false, backfilled: false, failedSoft: false };
    }
    if (visibleCount >= _CHAT_BACKFILL_MIN_VISIBLE || !oldestId || oldestId <= 1) {
        return { rows: initialRows, hasMore: Boolean(oldestId && oldestId > 1), backfilled: false, failedSoft: false };
    }

    let combined = initialRows;
    let hasMore = oldestId > 1;
    let pagesFetched = 0;
    let backfilled = false;
    let failedSoft = false;
    const nowMs = () => (typeof performance !== 'undefined' && typeof performance.now === 'function'
        ? performance.now()
        : Date.now());
    const startedAt = nowMs();

    while (
        visibleCount < _CHAT_BACKFILL_MIN_VISIBLE
        && pagesFetched < _CHAT_BACKFILL_MAX_PAGES
        && oldestId > 1
        && !_chatWindowStart(combined)
        && !signal?.aborted
    ) {
        const elapsed = nowMs() - startedAt;
        if (elapsed >= _CHAT_BACKFILL_BUDGET_MS) break;
        const remainingMs = _CHAT_BACKFILL_BUDGET_MS - elapsed;
        const q = new URLSearchParams({
            scope,
            before_id: String(oldestId),
            limit: String(_CHAT_BACKFILL_PAGE_SIZE),
            compact_tools: '1',
            cap: String(_CHAT_ROW_CAP),
        });
        let older;
        try {
            older = await api(`/api/sessions/${encodeURIComponent(name)}/logs?${q}`, {
                signal,
                priority: 'critical',
                optional: true,
                cache: 'no-store',
                timeoutMs: Math.max(150, Math.ceil(remainingMs)),
            });
        } catch (err) {
            if (signal?.aborted || err?.name === 'AbortError' || _chatAccessDenied(err)) throw err;
            console.warn(`[chat] backfill ${name} before_id=${oldestId} failed — ${err?.name || 'Error'}: ${err?.message || ''}`);
            failedSoft = true;
            hasMore = oldestId > 1;
            break;
        }
        if (signal?.aborted) break;
        if (!Array.isArray(older)) {
            failedSoft = true;
            hasMore = oldestId > 1;
            break;
        }
        pagesFetched += 1;
        if (older.length === 0) {
            hasMore = false;
            break;
        }
        const olderMinId = _minFiniteRowId(older);
        if (!olderMinId || olderMinId >= oldestId) {
            hasMore = false;
            break;
        }
        const freshOlder = [];
        for (const row of older) {
            const id = Number(row?.id);
            if (Number.isFinite(id) && id > 0) {
                if (seenIds.has(id)) continue;
                seenIds.add(id);
            }
            freshOlder.push(row);
            if (_isVisibleConversationRow(row)) visibleCount += 1;
        }
        if (freshOlder.length > 0) {
            combined = freshOlder.concat(combined);
            backfilled = true;
        }
        oldestId = olderMinId;
        if (older.length < _CHAT_BACKFILL_PAGE_SIZE || oldestId <= 1) {
            hasMore = false;
            break;
        }
        hasMore = true;
    }

    return { rows: combined, hasMore, backfilled, failedSoft };
}

const _chatHistorySnapshots = new Map();
const _chatEncoder = new TextEncoder();
const _chatEntryBudget = 2 * 1024 * 1024;
const _chatInactiveMs = 300000;
let _chatCacheBytes = 0;
let _chatAuthEpoch = 0;
let _chatExpiryTimer = null;
let _parkedChat = null;

function _chatCacheKey(scope, agent, sessionId) {
    return JSON.stringify([_chatAuthEpoch, scope, agent, sessionId,
        [1, window.compactMode, window.orchLang?.(), HIDE_THINKING, _chatAnswersOnly, _CHAT_ROW_CAP]]);
}

function _chatAccessDenied(error) {
    return [401, 403, 404].includes(Number(error?.status));
}

function _dropChatSnapshot(entry) {
    if (!entry || _chatHistorySnapshots.get(entry.key) !== entry) return;
    _chatHistorySnapshots.delete(entry.key);
    _chatCacheBytes -= entry.bytes;
    if (_parkedChat?.entry === entry) _disposeParkedChat();
    const chat = $('#chat');
    if (chat?._snapshot === entry) chat._snapshot = null;
    entry.fullById.clear();
    entry.rows = entry.wireTail = [];
    entry.etag = '';
}

function _forgetChatSession(scope, agent) {
    for (const entry of _chatHistorySnapshots.values()) {
        if (entry.scope === scope && entry.agent === agent) _dropChatSnapshot(entry);
    }
    delete _sessionIds[_chatPositionKey(scope, agent)];
}

function _noteChatSession(scope, agent, sessionId) {
    const key = _chatPositionKey(scope, agent);
    if (!key) return;
    if (_sessionIds[key] && sessionId !== _sessionIds[key]) {
        const preview = $('#chat')?._preview;
        _forgetChatSession(scope, agent);
        if (sessionId) _saveChatOfflineSnapshot(scope, agent, []);
        if (scope === currentScope && agent === selectedAgent && (preview || _chatLoading)) {
            if (preview) _clearChatPreview(preview.chat);
            initChatPositionMemory();
            initChatTimeline();
            if (sessionId) _sessionIds[key] = sessionId;
            void _showChatFor(agent, scope, {restoreUnread: false});
            return;
        }
    }
    if (sessionId) _sessionIds[key] = sessionId;
}

function _expireChatSnapshots() {
    clearTimeout(_chatExpiryTimer);
    const now = Date.now();
    let next = Infinity;
    for (const entry of _chatHistorySnapshots.values()) {
        if (!entry.inactiveAt) continue;
        const remaining = entry.inactiveAt + _chatInactiveMs - now;
        if (remaining <= 0) _dropChatSnapshot(entry);
        else next = Math.min(next, remaining);
    }
    if (Number.isFinite(next)) _chatExpiryTimer = setTimeout(_expireChatSnapshots, next);
}

function _lookupChatSnapshot(scope, agent) {
    _expireChatSnapshots();
    const sessionId = _sessionIds[_chatPositionKey(scope, agent)];
    if (!sessionId) return null;
    return _chatHistorySnapshots.get(_chatCacheKey(scope, agent, sessionId));
}

function _sizeChatSnapshot(entry, bytes) {
    if (bytes > _chatEntryBudget) {
        _dropChatSnapshot(entry);
        return false;
    }
    _chatCacheBytes += bytes - entry.bytes;
    entry.bytes = bytes;
    _chatHistorySnapshots.delete(entry.key);
    _chatHistorySnapshots.set(entry.key, entry);
    while (_chatHistorySnapshots.size > 8 || _chatCacheBytes > 8 * 1024 * 1024) {
        _dropChatSnapshot(_chatHistorySnapshots.values().next().value);
    }
    return true;
}

function _chatPayloadBytes(value) {
    const wire = JSON.stringify(value);
    if (wire.length > _chatEntryBudget || /<iframe\b|data:[^,\s]{1,128};base64,|["'](?:data|base64)\\?["']\s*:\s*\\?["'][A-Za-z0-9+/=]{500}/i.test(wire)) return Infinity;
    return _chatEncoder.encode(wire).length;
}

function _chatBodyKey(row) {
    return JSON.stringify([row.session_id, row.id, row.type]);
}

function _chatMatchesPrefix(row, content) {
    if (row.type !== 'text' || row.history_deferred || row.projection || !row.content
        || !content.startsWith(row.content) || row.trunc !== _chatEncoder.encode(content).length) return false;
    const prefixBytes = _chatEncoder.encode(row.content).length;
    const next = content.codePointAt(row.content.length);
    return prefixBytes === _CHAT_ROW_CAP || (prefixBytes < _CHAT_ROW_CAP && next !== undefined
        && prefixBytes + _chatEncoder.encode(String.fromCodePoint(next)).length > _CHAT_ROW_CAP);
}

function _rememberChatBody(entry, row) {
    if (!entry || row.session_id !== entry.sessionId || row.type !== 'text' || !row.id
        || row.trunc || row.history_deferred || typeof row.content !== 'string') return;
    const key = _chatBodyKey(row);
    if (entry.fullById.has(key)) return;
    const bytes = _chatPayloadBytes([key, row.content]);
    if (!Number.isFinite(bytes) || entry.bytes + bytes > _chatEntryBudget) {
        _dropChatSnapshot(entry);
        return;
    }
    entry.fullById.set(key, row.content);
    entry.bodyBytes += bytes;
    _sizeChatSnapshot(entry, entry.bytes + bytes);
}

function _chatProjection(entry, row) {
    if (!entry || row.session_id !== entry.sessionId || row.type !== 'text' || !row.trunc) return row;
    const full = entry.fullById.get(_chatBodyKey(row));
    return full && _chatMatchesPrefix(row, full) ? {...row, content: full, trunc: 0} : row;
}

function _cacheChatLiveRow(row) {
    const chat = $('#chat');
    if (!chat._snapshot && !chatLogs[selectedAgent]?.lastId && _chatSessionId) {
        const first = row.session_id ? row : {...row, session_id: _chatSessionId};
        chat._snapshot = _commitChatSnapshot(currentScope, selectedAgent, [first], {wireTail: [], etag: '', hasMore: false});
        return;
    }
    const entry = chat._snapshot;
    if (!entry || row.id <= entry.rows.at(-1)?.id) return;
    if (!row.session_id) row = {...row, session_id: _chatSessionId};
    if (row.session_id !== entry.sessionId || !_sizeChatSnapshot(entry, entry.bytes + _chatPayloadBytes(row) + 1)) return;
    entry.rows.push(row);
    _rememberChatBody(entry, row);
}

function _chatSameRow(old, row) {
    if (old.id !== row.id || old.session_id !== row.session_id || old.type !== row.type
        || (old.item_id || old.event_id || null) !== (row.item_id || row.event_id || null)
        || ['tool_use_id', 'tool_name', 'display_content', 'ts', 'origin', 'status_hidden', 'projection', 'tool_is_error']
            .some(key => (old[key] ?? null) !== (row[key] ?? null))) return false;
    if (old.content === row.content) return (old.trunc || 0) === (row.trunc || 0)
        && Boolean(old.history_deferred) === Boolean(row.history_deferred);
    return !old.trunc && _chatMatchesPrefix(row, old.content);
}

function _chatOverlap(entry, tail) {
    if (!entry || !tail.length) return -1;
    const start = entry.rows.findIndex(row => row.id === tail[0].id);
    if (start < 0 || (start && tail.length < _CHAT_PAGE)) return -1;
    const count = entry.rows.length - start;
    if (count > tail.length) return -1;
    for (let index = 0; index < count; index++) {
        if (!_chatSameRow(entry.rows[start + index], tail[index])) return -1;
    }
    return count;
}

function _chatCoverage(rows, hasMore) {
    return !hasMore || rows.filter(_isVisibleConversationRow).length >= _CHAT_BACKFILL_MIN_VISIBLE;
}

function _commitChatSnapshot(scope, agent, rows, meta) {
    const sessionId = rows.at(-1)?.session_id;
    const previous = _lookupChatSnapshot(scope, agent);
    if (!meta || !sessionId || !rows.every(row => row.session_id === sessionId)) {
        _forgetChatSession(scope, agent);
        return null;
    }
    const key = _chatCacheKey(scope, agent, sessionId);
    const reuse = meta.reuse && previous?.key === key;
    if (!reuse) _forgetChatSession(scope, agent);
    _sessionIds[_chatPositionKey(scope, agent)] = sessionId;
    const entry = reuse ? previous : {key, scope, agent, sessionId, bytes: 0, bodyBytes: 0, fullById: new Map()};
    entry.inactiveAt = 0;
    if (meta.unchanged) return reuse && _sizeChatSnapshot(entry, entry.bytes) ? entry : null;
    const bytes = _chatPayloadBytes(rows) + _chatPayloadBytes([key, meta.etag]) + entry.bodyBytes;
    if (!_sizeChatSnapshot(entry, bytes)) return null;
    entry.rows = rows.slice();
    entry.wireTail = meta.wireTail;
    entry.etag = meta.etag;
    entry.hasMore = meta.hasMore;
    entry.unreadExpanded = Boolean(meta.unreadExpanded);
    for (const row of rows) {
        _rememberChatBody(entry, row);
        if (!_chatHistorySnapshots.has(key)) return null;
    }
    return entry;
}

async function _fetchHistory(name, scope, signal, afterId = null, receiptSession = null) {
    const previous = _lookupChatSnapshot(scope, name);
    const covered = previous && _chatCoverage(previous.rows, previous.hasMore);
    const validated = covered && previous.wireTail.at(-1)?.id === previous.rows.at(-1)?.id;
    let etag = '';
    const fetchTail = conditional => api(_chatTailUrl(name, scope), {
        signal,
        priority: 'critical',
        pollKey: 'chat',
        cache: 'no-store',
        headers: conditional && previous?.etag ? {'If-None-Match': previous.etag} : {},
        onResponse: resp => { etag = resp.headers.get('ETag') || ''; },
    });
    let initialRows = await fetchTail(true);
    signal?.throwIfAborted();
    if (initialRows === null && (!validated || previous !== _lookupChatSnapshot(scope, name))) {
        initialRows = await fetchTail(false);
        signal?.throwIfAborted();
    }
    const unchanged = initialRows === null;
    if (unchanged) {
        if (!validated || !previous?.etag || previous !== _lookupChatSnapshot(scope, name)) throw new TypeError('chat history returned 304 without a validated snapshot');
        initialRows = previous.wireTail;
    }
    const sessionId = initialRows?.at?.(-1)?.session_id;
    if (!_isChatHistoryPage(initialRows, sessionId, Infinity)) throw new TypeError('Invalid chat tail');
    if (receiptSession && receiptSession !== sessionId) afterId = null;
    const overlap = !unchanged && covered && previous === _lookupChatSnapshot(scope, name)
        ? _chatOverlap(previous, initialRows) : -1;
    if (unchanged || overlap >= 0) {
        const append = unchanged ? [] : initialRows.slice(overlap);
        const rows = unchanged ? previous.rows.slice()
            : previous.rows.slice(0, previous.rows.length - overlap).concat(initialRows);
        const unreadAfter = _chatUnreadReceipt(rows, afterId, previous.hasMore);
        if ((!previous.unreadExpanded || unreadAfter) && !_chatUnreadOlderLimit(rows, unreadAfter, previous.hasMore)) {
            _historyFetchMeta.set(rows, {reuse: true, unchanged, append, etag, wireTail: initialRows,
                unreadExpanded: previous.unreadExpanded,
                hasMore: previous.hasMore, lastId: previous.rows.at(-1).id, unreadAfter, unreadGap: false});
            return rows;
        }
    }
    const tailHasMore = initialRows.length >= _CHAT_PAGE && initialRows[0].id > 1;
    const result = afterId && initialRows.some(_isVisibleConversationRow)
        ? await _expandChatUnreadHistory(name, scope, initialRows, tailHasMore,
            _chatUnreadReceipt(initialRows, afterId, tailHasMore), signal)
        : await _backfillEmptyHistory(name, scope, initialRows, signal);
    signal?.throwIfAborted();
    if (result.rows.some(row => row.session_id !== sessionId)) throw new TypeError('Mixed chat sessions');
    const unreadAfter = _chatUnreadReceipt(result.rows, afterId, result.hasMore);
    const receiptBeforeShortTail = Boolean(unreadAfter && !tailHasMore && result.rows[0].id > unreadAfter);
    const start = _chatWindowStart(result.rows);
    const rows = start ? result.rows.slice(start) : result.rows;
    const hasMore = result.hasMore || receiptBeforeShortTail || start > 0;
    _historyFetchMeta.set(rows, {
        hasMore,
        backfilled: result.backfilled,
        unreadExpanded: Boolean(unreadAfter && result.rows.length > initialRows.length),
        unreadAfter,
        unreadGap: Boolean(unreadAfter && hasMore && rows[0].id > unreadAfter),
        etag: result.failedSoft ? '' : (unchanged ? previous.etag : etag),
        wireTail: initialRows,
    });
    return rows;
}

function _chatTailUrl(name, scope) {
    const q = new URLSearchParams({
        scope,
        before_id: String(2 ** 31 - 1),
        limit: String(_CHAT_PAGE),
        compact_tools: '1',
        cap: String(_CHAT_ROW_CAP),
    });
    return `/api/sessions/${encodeURIComponent(name)}/logs?${q}`;
}

let _chatLoadController = null;
let _chatReconnectTimer = null;
let _chatLoadGeneration = 0;
let _chatSnapshotReady = false;

function _chatLoadIsCurrent(generation, name, scope) {
    return generation === _chatLoadGeneration
        && name === selectedAgent
        && scope === currentScope;
}

function _renderChatLoadState(name, error = null) {
    const chat = $('#chat');
    if (!chat) return;
    const connectionOwns = Boolean(
        error && Connection.ownsErrors()
    );
    const localError = error && !connectionOwns;
    window.disposeVisuals?.(chat);
    chat.replaceChildren();
    chat.setAttribute('aria-busy', String(!localError));
    chat.dataset.agent = name || '';
    const state = document.createElement('div');
    state.className = `chat-load-state${localError ? ' chat-load-error' : ''}`;
    const marker = document.createElement('span');
    marker.className = 'chat-load-marker';
    marker.textContent = localError ? '!' : '';
    const copy = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = localError
        ? T('Actual messages failed to load')
        : connectionOwns ? T('Waiting for Orchestra recovery') : T('Loading actual messages');
    const detail = document.createElement('span');
    detail.textContent = localError
        ? `${error.name || 'Error'}: ${error.message || T('no message')}`
        : connectionOwns ? T('Cause and recovery shown in the top banner')
        : T('{name} — showing history in one frame', {name});
    copy.append(title, detail);
    state.append(marker, copy);
    if (localError) {
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.textContent = T('Retry');
        retry.addEventListener('click', () => _showChatFor(name, currentScope));
        state.appendChild(retry);
    }
    chat.appendChild(state);
}

// === Lightweight bounded read-only offline chat fallback snapshot (#V-1470) ===
    // Keep persisted previews for offline, failed or stalled requests.
// Bounded LRU in localStorage (0 IndexedDB history mirrors).
const _CHAT_OFFLINE_SNAPSHOTS_KEY = 'orchestraChatOfflineSnapshots';
const _CHAT_OFFLINE_MAX_SESSIONS = 20;
const _CHAT_OFFLINE_MAX_MESSAGES = 30;
const _CHAT_OFFLINE_MAX_CONTENT_CHARS = 1500;
const _CHAT_OFFLINE_MAX_TOTAL_BYTES = 450 * 1024;
const _CHAT_OFFLINE_FALLBACK_DELAY_MS = 8000;
const _CHAT_OFFLINE_ALLOWED_TYPES = new Set(['user_message', 'text', 'status', 'notification', 'error']);

function _utf8ByteLength(str) {
    const text = String(str || '');
    if (typeof TextEncoder !== 'undefined') {
        try { return new TextEncoder().encode(text).length; } catch {}
    }
    return text.length * 2;
}

function _scrubOfflineSnapshotText(raw) {
    let text = String(raw || '');
    if (!text) return '';
    text = text.replace(/-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----/g, '[REDACTED_PRIVATE_KEY]');
    text = text.replace(/\b(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|AKIA[0-9A-Z]{16})\b/g, '[REDACTED]');
    text = text.replace(/\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b/g, 'Bearer [REDACTED]');
    if (text.length > _CHAT_OFFLINE_MAX_CONTENT_CHARS) {
        text = `${text.slice(0, _CHAT_OFFLINE_MAX_CONTENT_CHARS - 1)}…`;
    }
    return text;
}

function _compactOfflineSnapshotRow(row) {
    if (!row || typeof row !== 'object') return null;
    const type = String(row.type || '');
    if (!_CHAT_OFFLINE_ALLOWED_TYPES.has(type)) return null;
    if (row.status_hidden === true) return null;
    const rawContent = String(row.content || '');
    if (!rawContent.trim()) return null;
    if (type === 'status' && /^EVENT_RAW\b/.test(rawContent)) return null;
    const content = _scrubOfflineSnapshotText(rawContent);
    if (!content.trim()) return null;
    const compact = {
        type,
        content,
        ts: typeof row.ts === 'string' ? row.ts : '',
    };
    const numId = Number(row.id);
    if (Number.isFinite(numId) && numId > 0) compact.id = numId;
    if (typeof row.origin === 'string' && row.origin) compact.origin = row.origin;
    const senders = Array.isArray(row.origin_detail?.senders)
        ? row.origin_detail.senders.filter(s => typeof s === 'string' && s).slice(0, 3)
        : (Array.isArray(row.senders) ? row.senders.filter(s => typeof s === 'string' && s).slice(0, 3) : []);
    if (senders.length) compact.origin_detail = {senders};
    return compact;
}

// Live rows collect here and reach localStorage in one write: parsing and serializing
// the whole store per row blocks the main thread. A poller flushes them, as do hiding
// or leaving the page and switching projects.
const _CHAT_OFFLINE_FLUSH_MS = 2000;
const _chatOfflineDirty = new Map();

function _readStoredChatOfflineSnapshots() {
    try {
        if (typeof localStorage === 'undefined') return {};
        const raw = localStorage.getItem(_CHAT_OFFLINE_SNAPSHOTS_KEY);
        if (!raw) return {};
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
        return parsed;
    } catch {
        return {};
    }
}

function _readChatOfflineSnapshots() {
    return {..._readStoredChatOfflineSnapshots(), ...Object.fromEntries(_chatOfflineDirty)};
}

function _flushChatOfflineSnapshots() {
    if (!_chatOfflineDirty.size) return;
    try {
        const latest = [..._chatOfflineDirty.keys()].at(-1);
        const store = _readChatOfflineSnapshots();
        _chatOfflineDirty.clear();
        _writeChatOfflineSnapshots(store, latest);
    } catch (e) {
        console.warn('chat snapshot flush:', e);
    }
}

function _sortedOfflineSnapshotKeys(store) {
    return Object.keys(store).sort((a, b) => (Number(store[a]?.updatedAt) || 0) - (Number(store[b]?.updatedAt) || 0));
}

function _writeChatOfflineSnapshots(store, priorityKey = '') {
    if (typeof localStorage === 'undefined') return false;
    const next = {...(store || {})};
    let keys = _sortedOfflineSnapshotKeys(next);
    while (keys.length > _CHAT_OFFLINE_MAX_SESSIONS) {
        const victim = keys.find(k => k !== priorityKey) || keys[0];
        delete next[victim];
        keys = keys.filter(k => k !== victim);
    }
    let serialized = JSON.stringify(next);
    while (_utf8ByteLength(serialized) > _CHAT_OFFLINE_MAX_TOTAL_BYTES && keys.length > 0) {
        if (keys.length > 1) {
            const victim = keys.find(k => k !== priorityKey) || keys[0];
            delete next[victim];
            keys = keys.filter(k => k !== victim);
        } else {
            const onlyKey = keys[0];
            const rows = Array.isArray(next[onlyKey]?.rows) ? next[onlyKey].rows : [];
            if (rows.length > 1) {
                next[onlyKey] = {...next[onlyKey], rows: rows.slice(Math.ceil(rows.length / 2))};
            } else {
                delete next[onlyKey];
                keys = [];
            }
        }
        serialized = JSON.stringify(next);
    }
    while (true) {
        try {
            if (!Object.keys(next).length) {
                localStorage.removeItem(_CHAT_OFFLINE_SNAPSHOTS_KEY);
            } else {
                localStorage.setItem(_CHAT_OFFLINE_SNAPSHOTS_KEY, serialized);
            }
            return true;
        } catch {
            // Graceful QuotaExceededError eviction: drop oldest session and retry.
            const remaining = _sortedOfflineSnapshotKeys(next);
            if (!remaining.length) return false;
            const victim = remaining.find(k => k !== priorityKey) || remaining[0];
            delete next[victim];
            serialized = JSON.stringify(next);
        }
    }
}

function _saveChatOfflineSnapshot(scope, agent, rows, sessionId = null) {
    const key = _chatPositionKey(scope, agent);
    if (!key || !Array.isArray(rows)) return;
    const store = _readChatOfflineSnapshots();
    const compacted = [];
    for (const row of rows) {
        const item = _compactOfflineSnapshotRow(row);
        if (item) compacted.push(item);
    }
    const tail = compacted.slice(-_CHAT_OFFLINE_MAX_MESSAGES);
    if (!tail.length) {
        if (rows.length === 0 && Object.prototype.hasOwnProperty.call(store, key)) {
            delete store[key];
            _chatOfflineDirty.clear();
            _writeChatOfflineSnapshots(store);
        }
        return;
    }
    delete store[key];
    store[key] = {
        scope,
        agent,
        sessionId: sessionId || null,
        updatedAt: Date.now(),
        rows: tail,
    };
    _chatOfflineDirty.clear();
    _writeChatOfflineSnapshots(store, key);
}

function _appendChatOfflineSnapshot(scope, agent, row) {
    const key = _chatPositionKey(scope, agent);
    if (!key) return;
    const item = _compactOfflineSnapshotRow(row);
    if (!item) return;
    const existing = _chatOfflineDirty.get(key) || _readStoredChatOfflineSnapshots()[key];
    const rows = Array.isArray(existing?.rows) ? [...existing.rows] : [];
    if (item.id != null) {
        const idx = rows.findIndex(r => r && r.id === item.id);
        if (idx !== -1) rows[idx] = item;
        else rows.push(item);
    } else {
        rows.push(item);
    }
    _chatOfflineDirty.delete(key);
    _chatOfflineDirty.set(key, {
        scope,
        agent,
        sessionId: row.session_id || existing?.sessionId || null,
        updatedAt: Date.now(),
        rows: rows.slice(-_CHAT_OFFLINE_MAX_MESSAGES),
    });
}

document.addEventListener('visibilitychange', () => {
    if (document.hidden) _flushChatOfflineSnapshots();
});
window.addEventListener?.('pagehide', _flushChatOfflineSnapshots);

function _loadChatOfflineSnapshot(scope, agent) {
    const key = _chatPositionKey(scope, agent);
    if (!key) return null;
    const store = _readChatOfflineSnapshots();
    const entry = store[key];
    if (!entry || !Array.isArray(entry.rows) || !entry.rows.length) return null;
    return entry;
}

window.ChatOfflineSnapshot = {
    KEY: _CHAT_OFFLINE_SNAPSHOTS_KEY,
    MAX_SESSIONS: _CHAT_OFFLINE_MAX_SESSIONS,
    MAX_MESSAGES: _CHAT_OFFLINE_MAX_MESSAGES,
    MAX_CONTENT_CHARS: _CHAT_OFFLINE_MAX_CONTENT_CHARS,
    MAX_TOTAL_BYTES: _CHAT_OFFLINE_MAX_TOTAL_BYTES,
    save: _saveChatOfflineSnapshot,
    append: _appendChatOfflineSnapshot,
    load: _loadChatOfflineSnapshot,
    readStore: _readChatOfflineSnapshots,
    flush: _flushChatOfflineSnapshots,
    clear() {
        _chatOfflineDirty.clear();
        try { localStorage.removeItem(_CHAT_OFFLINE_SNAPSHOTS_KEY); } catch {}
    },
};

function _ensureChatOfflineBanner() {
    let banner = document.getElementById('chat-offline-banner');
    if (banner) return banner;
    const chat = $('#chat');
    const chatFrame = chat?.parentElement;
    const chatColumn = chatFrame?.parentElement;
    if (!chatColumn || !chatFrame) return null;
    banner = document.createElement('div');
    banner.id = 'chat-offline-banner';
    banner.className = 'chat-offline-banner hidden';
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-live', 'polite');
    chatColumn.insertBefore(banner, chatFrame);
    return banner;
}

// stale: the history request is still within its retry budget, or the server answered
// with an error. Only a lost connection is presented as offline.
function _showChatOfflineBanner(visible, stale = false) {
    const banner = visible ? _ensureChatOfflineBanner() : document.getElementById('chat-offline-banner');
    if (!banner) return;
    if (!visible) {
        banner.classList.add('hidden');
        banner.replaceChildren();
        return;
    }
    banner.replaceChildren();
    const pill = document.createElement('span');
    pill.className = 'chat-offline-banner-pill';
    const dot = document.createElement('span');
    dot.className = 'chat-offline-banner-dot';
    if (stale) dot.style.background = 'var(--ink-dim)';
    dot.setAttribute('aria-hidden', 'true');
    const text = document.createElement('span');
    banner.dataset.state = stale ? 'stale' : 'offline';
    text.textContent = stale
        ? T('Saved copy · updates when the server replies')
        : T('Offline snapshot · will refresh when connected');
    pill.append(dot, text);
    banner.appendChild(pill);
    banner.classList.remove('hidden');
}

function _renderChatOfflineSnapshot(name, scope, snapshot, stale = false) {
    const chat = $('#chat');
    if (!chat || !snapshot || !Array.isArray(snapshot.rows) || !snapshot.rows.length) return false;
    _resetChatFrameState();
    window.disposeVisuals?.(chat);
    chat.replaceChildren();
    chat._deferredTail = null;
    chat.dataset.offlineSnapshot = '1';
    chat.dataset.agent = name || '';
    chat.dataset.scope = scope || '';
    chat.setAttribute('aria-busy', 'false');
    const frag = document.createDocumentFragment();
    _replayingHistory = true;
    _historyRenderRoot = frag;
    try {
        for (const row of snapshot.rows) {
            addChatEntry(row.type, row.content, row.ts, null, row);
        }
    } finally {
        _historyRenderRoot = null;
        _replayingHistory = false;
        chat.appendChild(frag);
        window.rebindVisualObserver?.(chat);
    }
    if (typeof _reconcileAndMountPendingSendsForChat === 'function') {
        _reconcileAndMountPendingSendsForChat(scope, name, []);
    }
    chat.scrollTop = chat.scrollHeight;
    _atBottomCache = null;
    _showChatOfflineBanner(true, stale);
    return true;
}

function _disposeParkedChat() {
    if (!_parkedChat) return;
    window.disposeVisuals?.(_parkedChat.chat);
    _parkedChat.chat.remove();
    _parkedChat.chat._snapshot = null;
    _parkedChat = null;
}

function _resetChatAuth(error = null) {
    ++_chatAuthEpoch;
    _resetViewerImageCache();
    _chatLoadController?.abort();
    ++_chatLoadGeneration;
    _closeEventSource();
    _chatDetailReads.clear();
    _chatLoading = _chatSnapshotReady = false;
    for (const entry of _chatHistorySnapshots.values()) _dropChatSnapshot(entry);
    _expireChatSnapshots();
    for (const key of Object.keys(_sessionIds)) delete _sessionIds[key];
    window.ChatOfflineSnapshot.clear();
    const chat = $('#chat');
    _suspendChatBindings(chat);
    _clearChatPreview(chat);
    resetChatTransientState();
    _showChatOfflineBanner(false);
    delete chat.dataset.offlineSnapshot;
    window.disposeVisuals?.(chat);
    chat.replaceChildren();
    chat._nodeCount = 1;
    chat.setAttribute('aria-busy', 'false');
    if (error) _renderChatLoadState(selectedAgent, error);
    initChatPositionMemory();
    initChatTimeline();
    _chatSessionId = null;
}

function _denyChatHistory(scope, agent, error) {
    if (error.status === 401) return _resetChatAuth(error);
    _chatLoadController?.abort();
    ++_chatLoadGeneration;
    _closeEventSource();
    _chatLoading = _chatSnapshotReady = false;
    _chatSessionId = null;
    _forgetChatSession(scope, agent);
    _saveChatOfflineSnapshot(scope, agent, []);
    const chat = $('#chat');
    delete chat.dataset.offlineSnapshot;
    _clearChatPreview(chat);
    _resetChatFrameState();
    _showChatOfflineBanner(false);
    _renderChatLoadState(agent, error);
    initChatPositionMemory();
    initChatTimeline();
}

// Element budgets for keeping a second chat frame mounted. They are measured when a
// frame is mounted or parked, never on live mutations. The live chat is bounded by
// _trimChatNodes in between.
const _CHAT_PARK_MAX_ELEMENTS = 8000;
const _CHAT_FRAMES_MAX_ELEMENTS = 15000;

function _chatTreeSize(node) {
    return 1 + node.querySelectorAll('*').length;
}

function _measureChatFrame(chat) {
    chat._nodeCount = _chatTreeSize(chat);
    if (_parkedChat && chat._nodeCount + _parkedChat.chat._nodeCount > _CHAT_FRAMES_MAX_ELEMENTS) _disposeParkedChat();
}

function _suspendChatBindings(chat) {
    clearTimeout(window._scrollResetTimer);
    _cancelFastScrollChat();
    cancelAnimationFrame(_chatTimelineHeightRaf);
    cancelAnimationFrame(_followPinRaf);
    cancelAnimationFrame(_chatReadCaptureRaf);
    _chatTimelineHeightRaf = 0;
    _followPinRaf = _chatReadCaptureRaf = _atBottomCache = null;
    _userScrolled = false;
    _chatTimelineController?.abort();
    _chatTimelineObserver?.disconnect();
    _chatTimelineSizeObserver?.disconnect();
    _chatTimelineObserver = _chatTimelineSizeObserver = null;
    _chatTimelineController = null;
    chat._positionController?.abort();
    delete chat.dataset.positionReady;
    for (const node of chat.children) _removeChatTimelineMarker(node);
    $('#chat-timeline-track')?.replaceChildren();
    for (const card of chat.querySelectorAll('.tool-running')) liveStopToolClock(card);
    for (const clock of chat.querySelectorAll('.sa-clock')) _stopSubagentClock(clock._clockOwner);
}

function _canParkChat(chat, entry) {
    const preview = chat._preview;
    const meta = preview?.meta || chatLogs[selectedAgent];
    return entry && entry === _lookupChatSnapshot(currentScope, selectedAgent)
        && (preview ? preview.entry === entry : _chatSnapshotReady && entry.sessionId === _chatSessionId)
        && entry.rows.at(-1)?.id === meta?.lastId && entry.rows[0]?.id === meta?.firstId
        && _chatCoverage(entry.rows, entry.hasMore) && !chat.dataset.offlineSnapshot
        && !chat._trimmed && chat._nodeCount <= _CHAT_PARK_MAX_ELEMENTS && !streamBubble && !_streamDeferredFinal
        && !(typeof _sealedStreamFragments !== 'undefined' && _sealedStreamFragments.length)
        && !_codexLiveThoughts.size && !_pendingCodexToolUpdates.size && !_pendingAcpToolInputs.size
        && !localMessages.size && !chat.querySelector(
            '[id]:not(#load-more-btn), iframe:not(.viz-widget-frame), video, audio, img, [data-live-tool-input], .streaming, '
            + '[data-acp-segment-live="1"], .native-request-card, .tool-running, .sa-clock, '
            + '[data-workflow-run-id], [data-image-restore], button:disabled:not(.trunc-load)');
}

function _clearChatPreview(chat) {
    chat.inert = false;
    delete chat.dataset.preview;
    chat._preview = null;
    $('#chat-sync-hint')?.remove();
    const timeline = $('#chat-timeline');
    if (timeline) timeline.inert = false;
}

function _showChatFramePreview(frame) {
    const {chat, entry} = frame;
    entry.inactiveAt = 0;
    _sizeChatSnapshot(entry, entry.bytes);
    chat._preview = frame;
    chat.inert = true;
    chat.dataset.preview = '1';
    const hint = document.createElement('span');
    hint.className = 'chat-sync-hint';
    hint.id = 'chat-sync-hint';
    hint.textContent = T('Checking for new messages…');
    chat.after(hint);
    $('#chat-timeline').inert = true;
}

function _switchChatPanel(scope, agent) {
    if (scope !== currentScope || agent !== selectedAgent) _dismissFailedComposerUploads();
    const chat = $('#chat');
    _captureChatReadFrontier();
    _closeEventSource();
    _chatLoadController?.abort();
    // Managed frames must come out before counting nodes and testing parking.
    // Other frames still veto parking.
    window.suspendVisuals?.(chat);
    _measureChatFrame(chat);
    const target = _lookupChatSnapshot(scope, agent);
    const incoming = target && _parkedChat?.entry === target && _parkedChat.chat.isConnected ? _parkedChat : null;
    const entry = chat._snapshot;
    const staged = chat._preview;
    const park = entry !== target && _canParkChat(chat, entry)
        && (!incoming || chat._nodeCount + incoming.chat._nodeCount <= _CHAT_FRAMES_MAX_ELEMENTS);
    if (entry) entry.inactiveAt = Date.now();
    if (incoming) _parkedChat = null;
    else if (park) _disposeParkedChat();
    const next = incoming?.chat || (park ? document.createElement('div') : chat);
    const frame = park ? staged || {
        chat, entry, indices: _suspendChatIndices(), meta: chatLogs[selectedAgent],
        follow: _chatFollow && chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 4,
        trimLimit: _chatTrimLimit, top: chat.scrollTop, width: chat.clientWidth,
    } : null;
    if (frame && !staged && !frame.follow) {
        const top = chat.getBoundingClientRect().top;
        frame.anchor = [...chat.children].find(node => node.getBoundingClientRect().bottom > top);
        frame.offset = frame.anchor?.getBoundingClientRect().top - top;
    }
    _suspendChatBindings(chat);
    _clearChatPreview(chat);
    resetChatTransientState();
    _chatSnapshotReady = false;
    for (const bubble of chat.querySelectorAll('.chat-pending-queued')) bubble.remove();
    if (park) {
        const more = chat.querySelector('#load-more-btn');
        if (more) more.removeAttribute('id');
        chat.removeAttribute('id');
        chat.inert = true;
        chat.setAttribute('aria-hidden', 'true');
        _parkedChat = frame;
    } else {
        chat._snapshot = null;
        window.disposeVisuals?.(chat);
        if (next !== chat) chat.remove();
    }
    if (!next.isConnected) {
        next.className = 'chat-scroller h-full overflow-y-auto overflow-x-hidden p-4 space-y-2';
        chat.after(next);
    }
    next.id = 'chat';
    next.classList.toggle('chat-answers-only', _chatAnswersOnly);
    next.removeAttribute('aria-hidden');
    if (incoming) {
        const more = next.querySelector('.chat-load-more');
        if (more) more.id = 'load-more-btn';
        _showChatFramePreview(incoming);
        window.rebindVisualObserver?.(next);
    } else {
        next._nodeCount ??= 1;
        initChatPositionMemory();
        initChatTimeline();
    }
    _expireChatSnapshots();
}

function _appendChatFrame(frame, append) {
    const {chat, meta} = frame;
    _replayingHistory = true;
    try {
        for (const raw of append) {
            const row = _chatProjection(chat._snapshot, raw);
            addChatEntry(row.type, row.content, row.ts, null, row);
            meta.lastId = row.id;
        }
    } finally {
        _replayingHistory = false;
    }
}

function _scrollChatFrame(frame) {
    const {chat} = frame;
    if (frame.follow) chat.scrollTop = chat.scrollHeight;
    else if (frame.width !== chat.clientWidth && frame.anchor?.isConnected) {
        chat.scrollTop += frame.anchor.getBoundingClientRect().top - chat.getBoundingClientRect().top - frame.offset;
    } else chat.scrollTop = frame.top;
}

function _mountChatMemoryPreview(chat, entry, receipt, receiptSession) {
    _suspendChatBindings(chat);
    window.disposeVisuals?.(chat);
    chat.replaceChildren();
    chat._snapshot = entry;
    chat._trimmed = false;
    chat.dataset.agent = entry.agent;
    chat.dataset.scope = entry.scope;
    delete chat.dataset.offlineSnapshot;
    const unreadAfter = receiptSession === entry.sessionId
        ? _chatUnreadReceipt(entry.rows, receipt?.afterId, entry.hasMore) : null;
    // A long live session grows the cached rows far beyond what a reopened chat should render.
    let start = entry.rows.length - _CHAT_UNREAD_MAX_ROWS;
    while (start > 0 && !_chatCoverage(entry.rows.slice(start), true)) start -= _CHAT_PAGE;
    start = Math.max(start, _chatWindowStart(entry.rows));
    if (start > 0) {
        entry.rows = entry.rows.slice(start);
        entry.hasMore = true;
    }
    const unreadGap = Boolean(unreadAfter && entry.hasMore && entry.rows[0].id > unreadAfter);
    _renderHistory(entry.agent, entry.rows, {hasMore: entry.hasMore, preview: true, unreadAfter, unreadGap});
    const divider = unreadAfter ? _placeUnreadDivider(chat, unreadAfter) : null;
    if (divider) _scrollToUnreadDivider(chat, divider, _prevVisibleChatNode(divider), unreadGap);
    else chat.scrollTop = chat.scrollHeight;
    const frame = {
        chat, entry, indices: _suspendChatIndices(), meta: chatLogs[entry.agent],
        follow: !divider, trimLimit: _chatTrimLimit, top: chat.scrollTop, width: chat.clientWidth,
    };
    _measureChatFrame(chat);
    _showChatFramePreview(frame);
    return frame;
}

function _updateParkedChatPreview(frame) {
    const append = frame.entry.rows.filter(row => row.id > frame.meta.lastId);
    if (append.length) {
        _resumeChatIndices(frame.indices);
        _chatTrimLimit = frame.trimLimit;
        _appendChatFrame(frame, append);
        frame.indices = _suspendChatIndices();
        _measureChatFrame(frame.chat);
    }
    _scrollChatFrame(frame);
}

function _promoteChatFrame(frame, {append, unreadAfter, unreadGap}) {
    const {chat, meta} = frame;
    _resumeChatIndices(frame.indices);
    chatLogs[selectedAgent] = meta;
    meta.unreadAfter = unreadAfter;
    meta.unreadGap = unreadGap;
    _chatTrimLimit = frame.trimLimit;
    _chatFollow = frame.follow;
    _appendChatFrame(frame, append);
    scrollAfterLoad = false;
    if (frame.follow) {
        if (unreadAfter && _pendingChatRestore) _restoreChatAnchor(_chatPositionKey());
        else {
            chat.querySelector(':scope > .chat-unread-divider')?.remove();
            chat.scrollTop = chat.scrollHeight;
        }
    } else {
        _chatUserScrolledSinceLoad = true;
        _scrollChatFrame(frame);
        _chatHasNewBelow = _countUnreadBelowViewport(chat) > 0;
    }
    _pendingChatRestore = null;
    _atBottomCache = null;
    _syncChatJumpButton();
    _scheduleChatReadCapture();
}

let _activeChatLoad = null;
function _showChatFor(name, scope, options = {}) {
    _activeChatLoad = _loadChatFor(name, scope, options);
    return _activeChatLoad;
}

async function _loadChatFor(name, scope, options) {
    if (!name || !scope) return false;
    if (_TG_READ_ACK_ENABLED) _leaveTgReadView();
    const preserveExisting = Boolean(options && options.preserveExisting);
    _closeEventSource({reconnect: true});
    if (_chatLoadController) _chatLoadController.abort();
    const controller = new AbortController();
    const generation = ++_chatLoadGeneration;
    _chatLoadController = controller;
    _prepareChatAnchorRestore(true);
    if (options.restoreUnread === false) _pendingChatRestore = null;
    const receipt = _pendingChatRestore;
    const knownSession = _sessionIds[_chatPositionKey(scope, name)];
    const receiptSession = receipt && (_loadChatOfflineSnapshot(scope, name)?.sessionId || knownSession);
    const chatEl = $('#chat');
    let preview = chatEl?._preview;
    const switching = chatEl.dataset.agent !== name || chatEl.dataset.scope !== scope;
    const memory = !preview && switching && _lookupChatSnapshot(scope, name);
    const warm = memory && orchData.some(orch => orch.scope === scope && orch.name === name && orch.id === memory.sessionId);
    const hasRenderedSameSession = Boolean(warm ||
        (preview || preserveExisting)
        && chatEl
        && chatEl.dataset.agent === name
        && chatEl.dataset.scope === scope
        && (preview || chatEl.querySelector('[data-chat-log-id], .chat-user, .chat-bot, .chat-pending-queued')),
    );
    _chatSnapshotReady = false;
    _chatSessionId = null;
    chatLogs[name] = _newChatLogState();
    scrollAfterLoad = true;
    _chatLoading = true;
    if (warm) preview = _mountChatMemoryPreview(chatEl, memory, receipt, receiptSession);
    else if (preview) _updateParkedChatPreview(preview);
    if (!hasRenderedSameSession) {
        if (preview || chatEl.inert) _clearChatPreview(chatEl);
        chatEl._snapshot = null;
        chatEl._trimmed = false;
        chatEl._deferredTail = null;
    }

    let slowFallbackTimer = null;
    const clearSlowFallback = () => {
        if (slowFallbackTimer) {
            clearTimeout(slowFallbackTimer);
            slowFallbackTimer = null;
        }
    };
    controller.signal.addEventListener('abort', clearSlowFallback, {once: true});
    const showOfflineFallbackIfAvailable = (stale = false) => {
        stale = stale && navigator.onLine !== false;
        if (!_chatLoadIsCurrent(generation, name, scope) || _chatSnapshotReady) return false;
        const curChat = $('#chat');
        if (hasRenderedSameSession && (!preview || preview === curChat?._preview)) {
            $('#chat-sync-hint')?.remove();
            curChat.dataset.offlineSnapshot = '1';
            curChat.setAttribute('aria-busy', 'false');
            _showChatOfflineBanner(true, stale);
            return true;
        }
        if (curChat
            && curChat.dataset.agent === name
            && curChat.dataset.scope === scope
            && curChat.dataset.offlineSnapshot === '1'
            && curChat.querySelector('[data-chat-log-id], .chat-user, .chat-bot')) {
            _showChatOfflineBanner(true, stale);
            return true;
        }
        const saved = _loadChatOfflineSnapshot(scope, name);
        const expected = _sessionIds[_chatPositionKey(scope, name)] || knownSession;
        if (!saved || (expected && saved.sessionId !== expected)) return false;
        return _renderChatOfflineSnapshot(name, scope, saved, stale);
    };

    _showChatOfflineBanner(false);
    if (navigator.onLine === false) {
        if (!showOfflineFallbackIfAvailable()) {
            _showChatOfflineBanner(false);
            _renderChatLoadState(name);
            if (typeof _reconcileAndMountPendingSendsForChat === 'function') {
                _reconcileAndMountPendingSendsForChat(scope, name, []);
            }
        }
    } else {
        if (hasRenderedSameSession) {
            delete chatEl.dataset.offlineSnapshot;
            chatEl.setAttribute('aria-busy', 'true');
        } else _renderChatLoadState(name);
        slowFallbackTimer = setTimeout(() => {
            slowFallbackTimer = null;
            if (!_chatLoadIsCurrent(generation, name, scope) || _chatSnapshotReady) return;
            const curChat = $('#chat');
            const stillLoadingEmpty = Boolean(
                curChat
                && (!curChat.children.length || curChat.querySelector(':scope > .chat-load-state')),
            );
            if (hasRenderedSameSession || stillLoadingEmpty) {
                showOfflineFallbackIfAvailable(true);
            }
        }, _CHAT_OFFLINE_FALLBACK_DELAY_MS);
    }

    try {
        const rows = await _fetchHistory(name, scope, controller.signal, receipt?.afterId, receiptSession);
        clearSlowFallback();
        if (!_chatLoadIsCurrent(generation, name, scope)) return false;
        const fetchMeta = _historyFetchMeta.get(rows);
        if (!fetchMeta?.unreadAfter) _pendingChatRestore = null;
        if (preview && fetchMeta?.reuse) {
            await new Promise(resolve => setTimeout(resolve, 0));
            if (!_chatLoadIsCurrent(generation, name, scope) || controller.signal.aborted) return false;
        }
        _chatSessionId = rows.length ? (rows[rows.length - 1].session_id || rows[0].session_id || null) : null;
        const freshChat = $('#chat');
        const snapshot = _commitChatSnapshot(scope, name, rows, fetchMeta);
        const promote = preview && preview === freshChat._preview && fetchMeta?.reuse && snapshot && preview.entry === snapshot
            && preview.meta.lastId === fetchMeta.lastId;
        _clearChatPreview(freshChat);
        if (freshChat) {
            freshChat._snapshot = snapshot;
            delete freshChat.dataset.offlineSnapshot;
            freshChat.dataset.agent = name;
            freshChat.dataset.scope = scope;
            if (!promote) {
                freshChat._trimmed = false;
                window.disposeVisuals?.(freshChat);
                freshChat.replaceChildren();
            }
        }
        _showChatOfflineBanner(false);
        if (promote) _promoteChatFrame(preview, fetchMeta);
        else _renderHistory(name, rows, fetchMeta || {});
        if (!freshChat.dataset.positionReady) {
            _measureChatFrame(freshChat);
            initChatPositionMemory();
            initChatTimeline();
        }
        const orch = orchData.find(item => item.scope === scope && item.name === name);
        if (orch && !fetchMeta?.unreadAfter && (promote || !rows.length)) {
            const maxAssistantId = _maxAssistantLogIdFromRows(rows);
            const lastLogId = Number.isFinite(chatLogs[name]?.lastId) && chatLogs[name].lastId > 0
                ? chatLogs[name].lastId
                : null;
            _recordScopeSeen(scope, orch, lastLogId, _coveredReplyLogId(orch, maxAssistantId));
        }
        if (orch && !fetchMeta?.unreadAfter && !_hasExplicitVisibleWatermark(orch)) {
            _clearCurrentScopeUnread(scope);
        }
        _saveChatOfflineSnapshot(scope, name, rows, _chatSessionId);
        if (typeof _reconcileAndMountPendingSendsForChat === 'function') {
            _reconcileAndMountPendingSendsForChat(scope, name, rows);
        }
        if (freshChat) freshChat.setAttribute('aria-busy', 'false');
        _chatSnapshotReady = true;
        _chatLoading = false;
        connectSSE(true);
        if (promote) return true;
        _afterPaint(() => {
            if (!_chatLoadIsCurrent(generation, name, scope)) return;
            const chatNode = $('#chat');
            const divider = chatNode?.querySelector(':scope > .chat-unread-divider');
            if (divider && !_chatFollow) {
                if (!_chatUserScrolledSinceLoad) {
                    _scrollToUnreadDivider(
                        chatNode,
                        divider,
                        _prevVisibleChatNode(divider),
                        divider.dataset.olderThanWindow === '1',
                    );
                    _atBottomCache = null;
                }
                if (_chatIsDocumentVisible()) _captureChatReadFrontier();
                _syncChatJumpButton();
            } else if (_chatFollow && _chatIsDocumentVisible() && _chatAtBottom(chatNode)) {
                chatNode.scrollTop = chatNode.scrollHeight;
                _atBottomCache = null;
                _captureChatReadFrontier();
                _syncChatJumpButton();
            }
        });
        return true;
    } catch (error) {
        clearSlowFallback();
        if (controller.signal.aborted || !_chatLoadIsCurrent(generation, name, scope)) return false;
        console.warn(`[chat] история ${name} не пришла — ${error.name}: ${error.message}`);
        _pollNoteFailure('chat', error);
        if (_chatAccessDenied(error)) {
            _denyChatHistory(scope, name, error);
            return false;
        }
        if (showOfflineFallbackIfAvailable(Boolean(error.status))) {
            return false;
        }
        _showChatOfflineBanner(false);
        _renderChatLoadState(name, error);
        if (typeof _reconcileAndMountPendingSendsForChat === 'function') {
            _reconcileAndMountPendingSendsForChat(scope, name, []);
        }
        return false;
    } finally {
        clearSlowFallback();
        if (_chatLoadIsCurrent(generation, name, scope)) _chatLoading = false;
    }
}

let pulseRequest = 0;
let pulseRefreshAt = 0;

async function refreshPulse(scope, force = false) {
    const card = document.getElementById('pulse-card');
    if (!card) return;
    if (document.body?.dataset?.authEnabled !== 'true') {
        card.hidden = true;
        return;
    }
    if (!force && Date.now() < pulseRefreshAt) return;
    const request = ++pulseRequest;
    pulseRefreshAt = Date.now() + 60000;
    if (force) card.hidden = true;
    if (!scope) return;
    try {
        const data = await api('/api/pulse/current?scope=' + encodeURIComponent(scope), {
            cache: 'no-store', timeoutMs: 5000,
        });
        if (scope !== currentScope || request !== pulseRequest) return;
        card.hidden = !data || data.state === 'disabled';
        if (card.hidden) return;
        const next = data.next_probe_at ? new Date(data.next_probe_at).toLocaleString(orchLocale()) : '—';
        card.querySelector('span').textContent = data.state + ' · ' + data.mode;
        const detail = card.querySelector('div');
        detail.textContent = ['Next probe ' + next, data.would_wakes_24h + ' would wake in 24h',
            data.pause_reason].filter(Boolean).join(' · ');
        const button = card.querySelector('button');
        const paused = data.state === 'paused';
        button.disabled = data.pause_reason === 'binding_mismatch';
        button.textContent = button.disabled ? 'Reauthorize project' : paused ? 'Resume' : 'Pause';
        button.onclick = async () => {
            button.disabled = true;
            try {
                const {token} = await api('/api/native-requests/csrf', {cache: 'no-store'});
                if (scope !== currentScope || request !== pulseRequest) return;
                await api('/api/pulse/' + encodeURIComponent(data.project_id) + (paused ? '/resume' : '/pause'),
                    {method: 'POST', headers: {'X-CSRF-Token': token}});
                if (scope === currentScope) await refreshPulse(scope, true);
            } catch {
                if (scope === currentScope && request === pulseRequest) {
                    detail.textContent = 'Pulse update failed. Refresh and retry.';
                    button.disabled = false;
                }
            }
        };
    } catch {
        if (request === pulseRequest) card.hidden = true;
    }
}

// The card belongs to one project. Hide it on a scope change and reject its late
// replies. The ordinary list poll loads the next project's card.
function _invalidatePulse() {
    ++pulseRequest;
    pulseRefreshAt = 0;
    const card = document.getElementById('pulse-card');
    if (card) card.hidden = true;
}

async function onOrchestratorChange(event, agent = null) {
    saveDraft();
    if (currentScope && selectedAgent && _chatSnapshotReady && _chatFollow && _chatAtBottom()) {
        const leavingOrch = orchData.find(o => o.scope === currentScope && o.name === selectedAgent);
        if (leavingOrch) {
            const lastId = Number(chatLogs[selectedAgent]?.lastId) || null;
            const maxAssistantId = _maxVisibleAssistantLogIdInChat($('#chat'));
            _recordScopeSeen(currentScope, leavingOrch, lastId, _coveredReplyLogId(leavingOrch, maxAssistantId));
        }
    }
    if (typeof Connection?.beginSwitch === 'function') Connection.beginSwitch(2000);
    const picker = $('#orch-picker');
    const opt = picker.selectedOptions[0];
    const nextAgent = agent || opt?.dataset?.name || null;
    _invalidatePulse();
    _switchChatPanel(picker.value, nextAgent);
    currentScope = picker.value || null;
    // V-621: чипы тегов другого оркестратора не должны пережить переключение scope.
    _taskTagFilter.clear();
    chatLogs = {};
    currentSessions = [];
    selectedAgent = nextAgent;
    if (currentScope && selectedAgent) {
        try {
            localStorage.setItem('lastOrchScope', currentScope);
            localStorage.setItem('lastOrchName', opt.dataset.name);
        } catch {}  // a full or blocked storage must not stop navigation
    }
    // Dispatch the primary GET before presence, sidebar work and optional panels.
    _showChatFor(selectedAgent, currentScope);
    $('#agent-list')?.replaceChildren();
    _flushChatOfflineSnapshots();
    window.OrchestraOwnerActivity?.setScope(currentScope);
    window.OrchestraOwnerActivity?.noteActivity('dashboard_nav');
    updateAgentInfo(null);
    updateInputState();
    restoreDraft();
    refreshSessions({force: true});
    if (_infoTabActive) loadInfoPanel();
    else if (_filesTabActive) initFilePanel();
    if (_tasksTabActive) loadTasks();
    if (_jobsTabActive) loadJobs();
}

// === Agent Selection ===
async function selectAgent(name) {
    if (name === selectedAgent && (_chatSnapshotReady || _chatLoading)) return;
    saveDraft();
    if (typeof Connection?.beginSwitch === 'function') Connection.beginSwitch(2000);
    _switchChatPanel(currentScope, name);
    const previousAgent = selectedAgent;
    selectedAgent = name;
    _hideRateLimitBanner();
    const history = _showChatFor(name, currentScope);
    window.OrchestraOwnerActivity?.noteActivity('dashboard_nav');
    updateInputState();
    restoreDraft();
    const selected = currentSessions.find(session => session.name === name);
    const agentItem = agent => $('#agent-list')?.querySelector(`[data-agent-name="${CSS.escape(agent)}"]`);
    const selectedItem = agentItem(name);
    if (selected && selectedItem) {
        const previous = currentSessions.find(session => session.name === previousAgent);
        const previousItem = previous && agentItem(previousAgent);
        if (previousItem) _styleAgentItem(previousItem, previous);
        _styleAgentItem(selectedItem, selected);
        updateAgentInfo(selected);
        renderCodexSpeed();
    } else {
        renderAgentList(currentSessions);
    }
    if (_infoTabActive) loadInfoPanel();
    await history;
}

const codexSpeedPending = new Map();

function selectedCodexSpeedSession() {
    return currentSessions.find(s => s.name === selectedAgent && s.scope === currentScope);
}

function isCodexSpeedPending() {
    return codexSpeedPending.has(selectedCodexSpeedSession()?.id);
}

function placeAgentModel(media) {
    const model = $('#agent-model');
    const target = $(media.matches ? '#mobile-agent-model' : '#agent-model-home');
    if (model && target && model.parentElement !== target) target.appendChild(model);
}

function renderCodexSpeed() {
    const button = $('#codex-speed-toggle');
    if (!button) return;
    const session = selectedCodexSpeedSession();
    const factor = session?.codex_fast_allowance_multiplier;
    button.hidden = !factor || session.status === 'archived' || session.status === 'quarantined';
    if (button.hidden) return;

    const speed = codexSpeedPending.get(session.id) || session.codex_speed;
    button.disabled = isCodexSpeedPending();
    button.setAttribute('aria-pressed', String(speed === 'fast'));
    const multiplier = new Intl.NumberFormat(orchLocale()).format(factor);
    button.title = T('From next turn · Fast uses {factor}× allowance', {factor: multiplier});
}

async function changeCodexSpeed() {
    const session = selectedCodexSpeedSession();
    if (!session?.codex_fast_allowance_multiplier || isCodexSpeedPending()) return;
    const speed = session.codex_speed === 'fast' ? 'standard' : 'fast';
    const {id, name, scope} = session;
    const stillSelected = () => selectedCodexSpeedSession()?.id === id;
    codexSpeedPending.set(id, speed);
    updateInputState();
    try {
        const result = await api(`/api/sessions/${encodeURIComponent(name)}/codex-speed`, {
            method: 'POST', body: JSON.stringify({scope, speed}),
        });
        const current = currentSessions.find(s => s.id === id);
        if (current) current.codex_speed = result.codex_speed;
    } catch (error) {
        if (stillSelected()) addChatEntry('error', error.message);
    } finally {
        codexSpeedPending.delete(id);
        if (stillSelected()) updateInputState();
        _pollWake('sessions');
    }
}

function updateInputState() {
    renderCodexSpeed();
    const input = $('#chat-input');
    const btn = $('#send-btn');
    const afterTurnBtn = $('#send-after-turn-btn');
    if (!selectedAgent) {
        input.placeholder = 'Message...';
        input.disabled = false;
        btn.disabled = false;
        if (afterTurnBtn) afterTurnBtn.disabled = false;
        return;
    }
    const sessions = [...document.querySelectorAll('.agent-item')];
    const agentEl = sessions.find(el => {
        const nameEl = el.querySelector('.text-xs.font-medium');
        return nameEl && nameEl.textContent === selectedAgent;
    });
    const isDead = agentEl && (agentEl.classList.contains('opacity-50'));
    if (isDead) {
        input.placeholder = `${selectedAgent} — archived (read-only)`;
        input.disabled = true;
        btn.disabled = true;
        if (afterTurnBtn) afterTurnBtn.disabled = true;
    } else {
        input.placeholder = T('Message {agent}...', {agent: selectedAgent});
        input.disabled = false;
        btn.disabled = isCodexSpeedPending();
        if (afterTurnBtn) afterTurnBtn.disabled = isCodexSpeedPending();
    }
}

let contextCache = {};
const _agentLiveStatuses = new Map();
let agentColors = {};

// Единственный владелец соответствия «агент → цвет». Серый = цвет ещё не приехал.
function _senderColor(sender) {
    return agentColors[sender] || Object.entries(agentColors).find(([k]) => k.startsWith(sender))?.[1] || '#64748b';
}

// Список агентов приходит позже истории чата → подписи, нарисованные серым фолбэком, перекрасить.
function _repaintSenderColors() {
    for (const div of $('#chat').querySelectorAll('[data-from]')) {
        const color = _senderColor(div.dataset.from);
        div.style.borderLeft = `3px solid ${color}`;
        const label = div.querySelector('.chat-from-label');
        if (label) label.style.color = color;
    }
}

let _MODELS = [];
let _disabledProviders = [];
let _modelsLoaded = false;
async function _ensureModels() {
    if (_modelsLoaded) return;
    try {
        const data = await api('/api/models');
        _disabledProviders = data.disabled_providers || [];
        _SCOPE_POLICIES = data.scope_policies || {};
        const models = data.models || [];
        _MODELS = models.map(m => ({ ...m, label: m.name }));
        _modelsLoaded = true;
    } catch {}
}
function _updateProxyStatus(connected) {
    const el = document.getElementById('proxy-status');
    if (!el) return;
    if (connected) {
        el.textContent = '🟢';
        el.title = T('Proxy connected');
    } else {
        el.textContent = '🔴';
        el.title = T('Proxy offline — no models available');
    }
}

function _historyTransferMessage(transfer) {
    if (!transfer || !transfer.mode) return null;
    if (transfer.mode === 'blocked') {
        return {
            type: 'error',
            text: `dialog switch blocked; source retained: ${transfer.error_code || transfer.reason || 'unknown error'}`,
        };
    }
    if (transfer.mode === 'packet' || transfer.mode === 'fallback_packet') {
        const omitted = transfer.omissions || {};
        const omittedLabels = Object.entries(omitted)
            .filter(([, value]) => Boolean(value))
            .map(([key]) => key.replaceAll('_', ' '));
        return {
            type: transfer.mode === 'fallback_packet' ? 'warning' : 'status',
            text: `${transfer.mode === 'fallback_packet' ? 'bounded fallback packet' : 'server state packet'} validated` +
                `${transfer.handoff_id ? ` (${transfer.handoff_id})` : ''}; ` +
                `raw snapshot remains operator-only and untrusted; ` +
                `omitted: ${omittedLabels.length ? omittedLabels.join(', ') : 'none declared'}`,
        };
    }
    if (transfer.mode === 'native_resume') {
        return {
            type: 'status',
            text: 'native provider thread resumed after total-context preflight',
        };
    }
    if (transfer.mode === 'native_in_place') {
        return {
            type: 'status',
            text: 'native session preserved',
        };
    }
    if (transfer.mode === 'chat_history_v1') {
        return {
            type: 'status',
            text: `chat_history_v1 transferred ${transfer.chars || 0} chars`,
        };
    }
    if (transfer.mode === 'summary') {
        return {
            type: 'warning',
            text: `native history import unavailable: ${transfer.reason || 'unknown reason'}; summary fallback active`,
        };
    }
    if (transfer.mode !== 'native') return null;
    return {
        type: 'status',
        text: `history imported to ${transfer.runtime} ${transfer.version}: ` +
            `users=${transfer.users}, assistants=${transfer.assistants}, ` +
            `tools=${transfer.tool_calls}/${transfer.tool_results}, ` +
            `tool chars detailed=${transfer.tool_detailed_chars}, truncated=${transfer.truncated}, ` +
            `secrets redacted=${transfer.secrets_redacted}, reasoning omitted=${transfer.reasoning_omitted}`,
    };
}

function _showHistoryTransfer(transfer) {
    const rendered = _historyTransferMessage(transfer);
    if (!rendered) return;
    const chat = $('#chat');
    if (chat && Array.from(chat.children).some(node => node.textContent.includes(rendered.text))) return;
    addChatEntry(rendered.type, rendered.text);
}

function _modelReasonForSelection(model) {
    const allowedHubModels = new Set([
        "hub-claude-haiku-5-5", "hub-claude-opus-5-5",
        "hub-claude-sonnet-5-6", "hub-claude-opus-5-6",
        "hub-gpt-6.2-sol", "hub-gpt-6.2-astra", "hub-gpt-6.3-astra",
        "hub-gemini-4-neon", "hub-gemini-4-argon", "hub-gemini-4-carbon", "hub-gemini-4-hydrogen",
        "hub-gemini-4-helium",
    ]);
    if (model.startsWith("hub-") && !allowedHubModels.has(model)) {
        window.alert(T("Hub workers require hubsol (GPT-6.1 Sol). If Sol is unavailable, wait or report the blocker; no fallback."));
        return null;
    }
    return "";
}

function _modelReasonBadge(reason) {
    if (!reason) return null;
    const span = document.createElement('span');
    span.className = 'model-reason';
    span.dataset.i18nSkip = '1';
    span.style.cssText = 'font-size:10px;color:var(--ink-dim);max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
    span.textContent = reason;
    span.title = `${T('Model reason')}: ${reason}`;
    return span;
}

// GigaChat stays in the catalog, backends and stored sessions (labels and colors resolve
// through _MODELS); it is only withheld from the places where a model is chosen.
function _isModelChoiceHidden(m) {
    return m.provider === 'gigachat' || /^gigachat/i.test(String(m.id || ''));
}

// Isolated provider accounts (server: data/provider_accounts.json) arrive with sanitized
// metadata only: id, display name, badge, provider and allowed scopes. Choices are
// grouped per account and filtered by the account's allowed_scopes and the project's
// scope_policies; the server re-checks both on every create/change-model request.
let _SCOPE_POLICIES = {};
let _modelsPayload = null;

function _modelAccountKey(m) {
    return String(m?.account_id || m?.claude_profile || '');
}

function _modelAccountTitle(m) {
    const name = String(m?.account_display_name || _modelAccountKey(m));
    const badge = String(m?.account_badge || '').trim();
    return badge && badge !== name ? `${name} · ${badge}` : name;
}

function _normalizeScopePath(scope) {
    const value = String(scope || '').trim();
    return value.replace(/\/+$/, '') || value;
}

function _scopePolicyForPath(scope) {
    const path = _normalizeScopePath(scope);
    if (!path) return null;
    let best = null;
    let bestKey = '';
    for (const [key, policy] of Object.entries(_SCOPE_POLICIES || {})) {
        if ((path === key || path.startsWith(key + '/')) && key.length > bestKey.length) {
            best = policy;
            bestKey = key;
        }
    }
    return best;
}

function _modelAllowedInScope(m, scope) {
    const account = _modelAccountKey(m);
    const path = _normalizeScopePath(scope);
    if (account && Array.isArray(m.allowed_scopes) && m.allowed_scopes.length
        && !m.allowed_scopes.includes(path)) return false;
    const policy = _scopePolicyForPath(path);
    if (!policy) return true;
    if (policy.locked) return false;
    if (account) {
        const allowed = policy.allowed_accounts || [];
        return !allowed.length || allowed.includes(account);
    }
    const hub = (m.runtime || m.backend) === 'hub' || /^hub-/i.test(String(m.id || ''));
    return hub ? !policy.deny_hub : !policy.deny_personal;
}

function _modelAccountGroups(choices) {
    const groups = new Map();
    for (const m of choices) {
        const key = _modelAccountKey(m);
        if (!key) continue;
        if (!groups.has(key)) groups.set(key, [_modelAccountTitle(m), [], key]);
        groups.get(key)[1].push(m);
    }
    return Array.from(groups.values());
}

function _refreshOrchModelChoices() {
    if (_modelsPayload) _renderModels(_modelsPayload);
}

const _MODEL_PICKER_GROUPS = [['claude', 'Claude'], ['codex', 'Codex'], ['grok', 'Grok'], ['antigravity', 'Antigravity'], ['hub', 'Hub']];
let _closeModelPicker = null;

function _modelContextHint(m) {
    const n = Number(m.context_length) || 0;
    if (!n) return '';
    return n >= 1000000 ? `${+(n / 1000000).toFixed(1)}M` : `${Math.round(n / 1000)}K`;
}

function _placeModelPicker(dd, anchor) {
    const vv = window.visualViewport;
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const vh = Math.min(window.innerHeight, vv ? vv.height + vv.offsetTop : window.innerHeight);
    const rect = anchor.getBoundingClientRect();
    const margin = 8;
    const width = Math.min(320, vw - margin * 2);
    const below = vh - rect.bottom - margin - 4;
    const above = rect.top - margin - 4;
    const placeBelow = below >= 260 || below >= above;
    const room = Math.max(120, Math.min(480, placeBelow ? below : above));
    dd.style.width = `${width}px`;
    dd.style.maxHeight = `${room}px`;
    dd.style.left = `${Math.max(margin, Math.min(rect.left, vw - width - margin))}px`;
    if (placeBelow) { dd.style.top = `${rect.bottom + 4}px`; dd.style.bottom = ''; }
    else { dd.style.top = ''; dd.style.bottom = `${window.innerHeight - rect.top + 4}px`; }
}

async function _showModelPicker(agentName, currentModel, anchor) {
    if (_closeModelPicker) { _closeModelPicker(); return; }
    await _ensureModels();
    if (!_MODELS.length) { console.warn('No models available for picker'); return; }
    const dd = document.createElement('div');
    dd.id = 'model-picker-dd';
    dd.className = 'model-picker';
    dd.setAttribute('role', 'dialog');
    dd.setAttribute('aria-label', T('Change model'));
    dd.dataset.i18nSkip = '1';

    const close = (restoreFocus) => {
        dd.remove();
        document.removeEventListener('pointerdown', onOutside, true);
        document.removeEventListener('keydown', onKey, true);
        window.removeEventListener('resize', reposition);
        window.visualViewport?.removeEventListener('resize', reposition);
        anchor.setAttribute('aria-expanded', 'false');
        _closeModelPicker = null;
        if (restoreFocus && anchor.focus) anchor.focus();
    };
    const reposition = () => _placeModelPicker(dd, anchor);
    const onOutside = (e) => { if (!dd.contains(e.target) && !anchor.contains(e.target)) close(false); };
    const rows = () => Array.from(dd.querySelectorAll('button.model-picker-row'));
    const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); return; }
        if (e.key === 'Tab') { close(false); return; }
        const keys = {ArrowDown: 1, ArrowUp: -1, Home: 'first', End: 'last'};
        if (!(e.key in keys) || !dd.contains(document.activeElement) && document.activeElement !== anchor) return;
        const list = rows();
        if (!list.length) return;
        e.preventDefault();
        const at = list.indexOf(document.activeElement);
        const step = keys[e.key];
        const next = step === 'first' ? 0 : step === 'last' ? list.length - 1
            : (at < 0 ? (step > 0 ? 0 : list.length - 1) : (at + step + list.length) % list.length);
        list[next].focus();
    };

    const meta = _MODELS.find(m => m.id === currentModel);
    const head = document.createElement('div');
    head.className = 'model-picker-current';
    const eyebrow = document.createElement('div');
    eyebrow.className = 'model-picker-eyebrow';
    eyebrow.textContent = T('Current model');
    const cur = document.createElement('div');
    cur.className = 'model-picker-row';
    cur.style.cssText = `cursor:default;padding:0;min-height:0;color:${modelColorVar(currentModel, meta?.provider)}`;
    const curDot = document.createElement('span');
    curDot.className = 'model-picker-dot';
    const curName = document.createElement('span');
    curName.className = 'model-picker-name';
    curName.style.color = 'var(--ink-strong)';
    curName.textContent = meta?.label || currentModel || '-';
    curName.title = currentModel || '';
    cur.append(curDot, curName);
    const dismiss = _mobileCloseButton();
    dismiss.addEventListener('click', () => close(true));
    head.append(dismiss, eyebrow, cur);
    dd.appendChild(head);

    const list = document.createElement('div');
    list.className = 'model-picker-list';
    list.setAttribute('role', 'group');
    const choices = _MODELS.filter(m => m.id !== currentModel && !_isModelChoiceHidden(m)
        && _modelAllowedInScope(m, currentScope));
    const known = new Set(_MODEL_PICKER_GROUPS.map(g => g[0]));
    // Personal/Hub models group by runtime; isolated accounts get one group each.
    const personal = choices.filter(m => !_modelAccountKey(m));
    const groups = _MODEL_PICKER_GROUPS.map(([key, title]) => [title, personal.filter(m => (m.runtime || m.backend) === key)]);
    groups.push(..._modelAccountGroups(choices));
    groups.push([T('Other'), personal.filter(m => !known.has(m.runtime || m.backend))]);
    const choose = async (m) => {
        close(false);
        try {
            const body = { model: m.id, scope: currentScope };
            const reason = _modelReasonForSelection(m.id);
            if (reason === null) return;
            if (reason) body.model_reason = reason;
            const resp = await api(`/api/sessions/${agentName}/change-model`, { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
            if (resp && !resp.error) {
                $('#ai-model').textContent = m.id;
                _showHistoryTransfer(resp.history_transfer);
                loadSessions();
            }
        } catch (e) {
            const match = String(e.message || '').match(/^\d+:\s*(\{.*\})$/s);
            if (match) {
                try {
                    const body = JSON.parse(match[1]);
                    _showHistoryTransfer({
                        ...(body.history_transfer || {mode: 'blocked'}),
                        error_code: body.error_code,
                        reason: body.error,
                    });
                } catch {}
            }
            console.warn('Change model failed:', e);
        }
    };
    for (const [title, items, account] of groups) {
        if (!items.length) continue;
        if (account || groups.filter(g => g[1].length).length > 1) {
            const h = document.createElement('div');
            h.className = account ? 'model-picker-group model-picker-account-group' : 'model-picker-group';
            h.textContent = title;
            list.appendChild(h);
        }
        for (const m of items) {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'model-picker-row';
            row.title = m.id;
            const dot = document.createElement('span');
            dot.className = 'model-picker-dot';
            dot.style.color = modelColorVar(m.id, m.provider);
            const name = document.createElement('span');
            name.className = 'model-picker-name';
            name.textContent = m.label;
            row.append(dot, name);
            if (account) {
                const badge = document.createElement('span');
                badge.className = 'model-picker-badge';
                badge.textContent = String(m.account_badge || m.account_display_name || account);
                badge.title = `${T('Isolated account')}: ${_modelAccountTitle(m)}`;
                row.appendChild(badge);
            }
            const hint = _modelContextHint(m);
            if (hint) {
                const ctx = document.createElement('span');
                ctx.className = 'model-picker-meta';
                ctx.textContent = hint;
                row.appendChild(ctx);
            }
            row.addEventListener('click', (e) => { e.stopPropagation(); choose(m); });
            list.appendChild(row);
        }
    }
    if (!list.children.length) {
        const empty = document.createElement('div');
        empty.className = 'model-picker-empty';
        empty.textContent = T('No other models available');
        list.appendChild(empty);
    }
    dd.appendChild(list);
    document.body.appendChild(dd);
    anchor.setAttribute('aria-expanded', 'true');
    _closeModelPicker = close;
    reposition();
    document.addEventListener('pointerdown', onOutside, true);
    document.addEventListener('keydown', onKey, true);
    window.addEventListener('resize', reposition);
    window.visualViewport?.addEventListener('resize', reposition);
    rows()[0]?.focus({preventScroll: true});
}

function updateAgentInfo(session) {
    const mobileName = $('#mobile-session-name');
    if (mobileName) mobileName.textContent = session?.name || 'Orchestra';
    if (!session) {
        $('#ai-model-change')?.setAttribute('hidden', '');
        $('#ai-name').textContent = '-';
        $('#ai-status').textContent = '';
        $('#mobile-session-status')?.replaceChildren();
        $('#mobile-session-status')?.removeAttribute('aria-label');
        $('#ai-model').textContent = '-';
        $('#ai-role').textContent = '-';
        $('#ai-cost').textContent = '-';
        $('#ai-branch').textContent = '-';
        $('#ai-scope').textContent = '-';
        setContextDisplay('-');
        $('#view-prompt-btn').classList.add('hidden');
        $('#subagents-btn')?.classList.add('hidden');
        $('#compact-btn').classList.add('hidden');
        $('#restart-cli-btn').classList.add('hidden');
        $('#clear-session-btn')?.classList.add('hidden');
        return;
    }
    $('#view-prompt-btn').classList.remove('hidden');
    $('#subagents-btn')?.classList.remove('hidden');
    $('#compact-btn').classList.remove('hidden');
    $('#restart-cli-btn').classList.remove('hidden');
    $('#clear-session-btn')?.classList.remove('hidden');
    const isRunning = session.status === 'running';
    const clearBtn = $('#clear-session-btn');
    if (clearBtn) {
        clearBtn.disabled = isRunning;
        clearBtn.title = isRunning
            ? T('Wait for idle')
            : T('Clear session — start conversation from scratch (history forgotten, worktree and branch untouched)');
    }
    $('#compact-btn').disabled = isRunning;
    $('#compact-btn').title = isRunning ? T('Wait for idle') : T('Compact context');
    $('#ai-name').textContent = session.name;
    _paintAiStatus(session.status, _runtimeStatusDetail(session));
    const modelEl = $('#ai-model');
    modelEl.textContent = session.model || '-';
    modelEl.style.color = session.model ? modelColorVar(session.model) : '';
    document.getElementById('ai-model-reason')?.remove();
    const modelReason = _modelReasonBadge(session.model_reason);
    if (modelReason) {
        modelReason.id = 'ai-model-reason';
        modelEl.after(modelReason);
    }
    let changeBtn = $('#ai-model-change');
    if (!changeBtn) {
        changeBtn = document.createElement('button');
        changeBtn.id = 'ai-model-change';
        changeBtn.type = 'button';
        changeBtn.textContent = '⇄';
        changeBtn.title = T('Change model');
        changeBtn.setAttribute('aria-label', changeBtn.title);
        changeBtn.setAttribute('aria-haspopup', 'dialog');
        $('#codex-speed-toggle').before(changeBtn);
    }
    // Model can only be changed when the CLI is not actively processing — changing mid-turn would be ignored by the SDK
    const isIdle = session.status === 'idle' || session.status === 'stopped' || session.status === 'waiting';
    changeBtn.hidden = ['archived', 'quarantined'].includes(session.status);
    changeBtn.disabled = !isIdle;
    changeBtn.title = isIdle ? T('Change model') : T('Wait for idle');
    changeBtn.onclick = () => _showModelPicker(session.name, session.model, changeBtn);
    $('#ai-role').textContent = T(session.role || 'worker');
    // Cost is virtual (API-equivalent), not real spend — subscription model
    $('#ai-cost').textContent = fmtCost(session.cost_usd);
    $('#ai-cost').title = `${MODEL_COST_CURRENCY}${(session.cost_usd || 0).toLocaleString(orchLocale(), {minimumFractionDigits: 4, maximumFractionDigits: 4})}`
        + T(' (CLI cost, includes cache)');
    $('#ai-branch').textContent = session.branch || '-';
    $('#ai-scope').textContent = session.scope || '-';
    const descEl = $('#ai-desc'); const descLabel = $('#ai-desc-label');
    if (descEl && descLabel) {
        if (session.description) { descEl.textContent = session.description; descEl.title = session.description; descEl.classList.remove('hidden'); descLabel.classList.remove('hidden'); }
        else { descEl.classList.add('hidden'); descLabel.classList.add('hidden'); }
    }
    const entry = _agentContextEntry(session.name, currentScope, session);
    setContextDisplay(entry.text ?? '...', entry.hint);
    if (!entry.text || entry.generation !== _chatLoadGeneration) fetchAgentContext(session.name);
}

function _antigravityCompactHint(ctx, session) {
    const antigravity = session?.backend_type === 'antigravity'
        || /^(?:antigravity\/|hub-gemini-)/i.test(session?.model || '');
    if (antigravity && ctx && ctx.known !== false && Number(ctx.percentage) >= 38) {
        return {
            label: T('~auto-compact soon'),
            title: T('Antigravity may auto-compact around 45–50% context. You can run manual compact early to preserve key context.'),
        };
    }
    return null;
}

function setContextDisplay(text, hint = null) {
    let ctxEl = $('#ai-context');
    if (!ctxEl) {
        const grid = $('#agent-info .grid');
        const label = document.createElement('span');
        label.className = 'text-slate-500';
        label.textContent = T('Context');
        ctxEl = document.createElement('span');
        ctxEl.id = 'ai-context';
        ctxEl.className = 'text-amber-400';
        const value = document.createElement('span');
        value.append(ctxEl);
        grid.append(label, value);
    }
    ctxEl.textContent = text;
    let badge = $('#ai-context-hint');
    if (!hint) {
        badge?.remove();
        return;
    }
    if (!badge) {
        badge = document.createElement('span');
        badge.id = 'ai-context-hint';
        badge.className = 'ai-context-compact-hint';
        ctxEl.after(badge);
    }
    badge.textContent = hint.label;
    badge.title = hint.title;
}

function formatContext(ctx) {
    if (ctx.known === false) return T('Context usage unknown');
    const pct = Math.round(ctx.percentage || 0);
    const total = ctx.total_tokens || 0;
    const max = ctx.max_tokens || 0;
    const totalK = total > 1000 ? `${(total/1000).toFixed(0)}k` : total;
    const maxK = max > 1000 ? `${(max/1000).toFixed(0)}k` : max;
    const usage = `${pct}% (${totalK}/${maxK})`;
    if (ctx.cache_hit === null || ctx.cache_hit_accuracy === 'unknown') {
        return `${usage} · ${T('cache')} —`;
    }
    if (!Number.isFinite(ctx.cache_hit)) return usage;
    if (ctx.cache_hit_accuracy === 'estimated') {
        return `${usage} · ${T('cache')} ≈${Math.round(ctx.cache_hit)}% ${T('est')}`;
    }
    return `${usage} · ${T('cache')} ${ctx.cache_hit.toFixed(2)}%`;
}

// A session poll can recover a missed reset. Compare successive list snapshots,
// never substitute their rounded percentage for the detailed /context response.
function _agentContextEntry(name, scope, session = currentSessions.find(s => s.name === name && s.scope === scope)) {
    const key = `${scope}:${name}`;
    const cached = contextCache[key];
    if (cached && typeof cached !== 'string' && cached.sessionId === session?.id && cached.model === session?.model
        && cached.backend_type === session?.backend_type && cached.pct === session?.context_pct
        && cached.known === session?.context_known) return cached;
    return contextCache[key] = {
        sessionId: session?.id, model: session?.model, backend_type: session?.backend_type,
        pct: session?.context_pct, known: session?.context_known, generation: _chatLoadGeneration,
        text: typeof cached === 'string' ? cached : undefined,
    };
}

async function _fetchAgentContextNow(name, scope, entry = _agentContextEntry(name, scope)) {
    const key = `${scope}:${name}`;
    const current = () => contextCache[key] === entry && entry.generation === _chatLoadGeneration;
    if (!scope || !current()) return;
    try {
        const ctx = await api(`/api/sessions/${name}/context?scope=${encodeURIComponent(scope)}`, {pollKey: 'context'});
        if (!current()) return;
        const text = formatContext(ctx);
        const hint = _antigravityCompactHint(ctx, entry);
        Object.assign(entry, {text, hint});
        if (scope === currentScope && name === selectedAgent) setContextDisplay(text, hint);
    } catch (e) {
        if (!current()) return;
        console.warn(`context ${name}: ${e.name}: ${e.message}`);
        // Прошлое значение показать честнее, чем прочерк: контекст растёт медленно, и
        // цифра минутной давности осмысленна, а «-» неотличим от «агент только что создан».
        if (entry.text && scope === currentScope && name === selectedAgent) {
            setContextDisplay(`${entry.text} ${T('(not updated)')}`, entry.hint);
        }
    }
}

function fetchAgentContext(name) {
    const scope = currentScope;
    let entry = _agentContextEntry(name, scope);
    // Coalesce only within this selection and cache lifetime. A reset must
    // supersede even a request already in flight for the same name.
    if (entry.generation !== _chatLoadGeneration) {
        entry = contextCache[`${scope}:${name}`] = {...entry, generation: _chatLoadGeneration};
    }
    if (!entry.text && name === selectedAgent) setContextDisplay('...');
    return _pollCoalesce(entry, () => _fetchAgentContextNow(name, scope, entry));
}

// === Agent List ===
function renderAgentList(sessions) {
    if (!sessions) return;
    currentSessions = sessions;
    renderCodexSpeed();
    const list = $('#agent-list');
    list.innerHTML = '';

    let colorsChanged = false;
    for (const s of sessions) {
        if (s.color && agentColors[s.name] !== s.color) {
            agentColors[s.name] = s.color;
            colorsChanged = true;
        }
        _noteChatSession(currentScope, s.name, s.id);
    }
    if (colorsChanged) _repaintSenderColors();

    const byName = new Map();
    for (const s of sessions) byName.set(s.name, s);

    const childrenMap = new Map();
    const roots = [];
    for (const s of sessions) {
        const pn = s.parent_name || '';
        if (pn && byName.has(pn)) {
            if (!childrenMap.has(pn)) childrenMap.set(pn, []);
            childrenMap.get(pn).push(s);
        } else {
            roots.push(s);
        }
    }

    // Guard against cycles in the parent/child graph — shouldn't happen but the data comes from DB
    const seen = new Set();
    const buildNode = (session, isChild, isLast) => {
        if (seen.has(session.name)) return null;
        seen.add(session.name);
        const wrapper = document.createElement('div');
        wrapper.className = 'tree-node' + (isChild ? ' tree-child' : '') + (isLast ? ' tree-last' : '');
        wrapper.appendChild(createAgentItem(session));
        const kids = childrenMap.get(session.name) || [];
        if (kids.length > 0) {
            const childContainer = document.createElement('div');
            childContainer.className = 'tree-children';
            for (let i = 0; i < kids.length; i++) {
                const childNode = buildNode(kids[i], true, i === kids.length - 1);
                if (childNode) childContainer.appendChild(childNode);
            }
            wrapper.appendChild(childContainer);
        }
        return wrapper;
    };
    for (const r of roots) {
        const node = buildNode(r, false, false);
        if (node) list.appendChild(node);
    }
    for (const s of sessions) {
        if (!seen.has(s.name)) {
            seen.add(s.name);
            const node = buildNode(s, false, false);
            if (node) list.appendChild(node);
        }
    }
}

// Static defaults — server may extend these with custom pipeline roles at startup
let _roleIcons = {'orchestrator':'👑','worker':'⚙️','full-cycle':'🔄','sub-orchestrator':'🎯','reviewer':'🔍','watcher':'👁️'};
fetch('/api/role-icons').then(r=>r.json()).then(d=>{_roleIcons={..._roleIcons,...d}}).catch(()=>{});

function _shortModel(m) {
    return modelShortLabel(m);
}

// Native player chrome covers burned-in subtitles: hide it (and the cursor) 2 s after the last
// pointer/touch/key activity while playing; paused/ended keeps it visible.
function _autoHideVideoControls(video, delayMs = 2000) {
    const events = new AbortController();
    let timer = null;
    const show = () => {
        clearTimeout(timer);
        video.controls = true;
        video.style.cursor = '';
        if (!video.paused && !video.ended) timer = setTimeout(hide, delayMs);
    };
    const hide = () => {
        if (video.paused || video.ended) return;
        video.controls = false;
        video.style.cursor = 'none';
    };
    ['mousemove', 'pointerdown', 'touchstart', 'click', 'keydown', 'focus', 'play', 'pause', 'ended', 'seeked']
        .forEach(ev => video.addEventListener(ev, show, {signal: events.signal}));
    video.tabIndex = 0;
    return () => {
        events.abort();
        clearTimeout(timer);
    };
}

function _styleAgentItem(item, session) {
    const active = session.name === selectedAgent;
    const dead = session.status === 'stopped' || session.status === 'error';
    for (const cls of ['bg-indigo-900/30', 'border', 'border-indigo-500/30']) item.classList.toggle(cls, active);
    item.classList.toggle('opacity-50', !active && dead);
    item.classList.toggle('hover:opacity-70', !active && dead);
    item.classList.toggle('hover:bg-slate-800/50', !active && !dead);
}

function createAgentItem(s) {
    const isSelected = s.name === selectedAgent;
    const isDead = s.status === 'stopped' || s.status === 'error';
    const item = document.createElement('div');
    item.className = 'agent-item flex items-center gap-3 px-3 py-2 rounded-lg cursor-pointer transition-colors';
    _styleAgentItem(item, s);
    item.addEventListener('click', () => selectAgent(s.name));
    if (s.id) item.dataset.sessionId = s.id;
    item.dataset.agentName = s.name;

    if (s.color) item.style.borderLeft = `3px solid ${s.color}`;

    const icon = document.createElement('span');
    const roleKey = s.role || (s.is_orchestrator ? 'orchestrator' : 'worker');
    icon.textContent = isDead ? '🪦' : (_roleIcons[roleKey] || '⚙️');
    icon.className = 'text-sm';

    const info = document.createElement('div');
    info.className = 'flex-1 min-w-0';
    const nameRow = document.createElement('div');
    nameRow.className = 'flex items-center justify-between';
    const nameEl = document.createElement('span');
    nameEl.className = 'text-xs font-medium truncate';
    nameEl.textContent = s.name;
    nameEl.dataset.i18nSkip = '1';  // имя агента — данные, не надпись
    const statusEl = document.createElement('span');
    statusEl.className = 'agent-status ds-status';
    statusEl.dataset.status = s.status || '';
    if (typeof setStatusBadgeContent === 'function') {
        setStatusBadgeContent(statusEl, s.status, T(s.status), {size: 13});
    } else {
        statusEl.textContent = `${_STATUS_ICON[s.status] || '●'} ${T(s.status)}`;
    }
    statusEl.title = [_STATUS_TITLE[s.status], _runtimeStatusDetail(s)].filter(Boolean).join(' · ');
    nameRow.append(nameEl, statusEl);

    const meta = document.createElement('div');
    meta.className = 'text-xs text-slate-600 mt-0.5 flex items-center gap-1';
    meta.appendChild(modelBadge(s.model || ''));
    if (isHubModel(s.model)) meta.appendChild(hubBadge());
    if (s.cost_usd > 0) {
        const costSpan = document.createElement('span');
        costSpan.className = 'text-green-400';
        costSpan.style.marginLeft = 'auto';
        costSpan.textContent = fmtCost(s.cost_usd);
        costSpan.title = fmtCost(s.cost_usd);
        meta.appendChild(costSpan);
    }

    info.append(nameRow, meta);
    if (s.report_quota_hold) {
        const held = document.createElement('div');
        held.className = 'agent-report-hold text-xs mt-0.5 text-amber-400';
        held.textContent = _reportHoldLabel(s.report_quota_hold);
        held.title = `${s.report_quota_hold.reason} ${s.report_quota_hold.hint}`;
        info.appendChild(held);
    }
    if (s.limit_wake) {
        const mark = document.createElement('div');
        mark.className = 'agent-limit-wake text-xs mt-0.5';
        mark.style.color = '#f59e0b';
        const at = s.limit_wake.wake_at ? new Date(s.limit_wake.wake_at) : null;
        mark.textContent = at && !Number.isNaN(at.getTime())
            ? T('⏳ limit, wakes ~{time}', {time: at.toLocaleTimeString(orchLocale(), {hour: '2-digit', minute: '2-digit', hour12: false})})
            : s.limit_wake.label;
        mark.title = s.limit_wake.label;
        mark.dataset.i18nSkip = '1';
        info.appendChild(mark);
    }

    const pct = s.context_pct || 0;
    if (s.context_known !== false && pct > 0) {
        const bar = document.createElement('div');
        bar.className = 'w-full h-1 bg-slate-800 rounded-full mt-1';
        const fill = document.createElement('div');
        fill.className = 'h-1 rounded-full transition-all';
        fill.style.width = `${Math.min(pct, 100)}%`;
        fill.style.backgroundColor = pct > 80 ? '#ef4444' : pct > 50 ? '#f59e0b' : '#22c55e';
        fill.title = T('{pct}% context', {pct});
        bar.appendChild(fill);
        info.appendChild(bar);
    }
    const checklist = s.checklist_progress;
    if (checklist && checklist.total > 0) {
        const row = document.createElement('div');
        row.className = 'agent-checklist-summary';
        const label = document.createElement('span');
        label.textContent = `${checklist.completed} ${T('of')} ${checklist.total}`;
        label.title = checklist.current || T('Checklist');
        const track = document.createElement('span');
        track.className = 'info-check-track';
        const fill = document.createElement('span');
        fill.style.width = `${Math.round(checklist.completed * 100 / checklist.total)}%`;
        track.appendChild(fill);
        row.append(label, track);
        info.appendChild(row);
    }
    item.append(icon, info);

    item.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        _showAgentContextMenu(e, s);
    });

    if (isSelected) updateAgentInfo(s);
    return item;
}

function _applyLiveAgentStatus(name, status) {
    if (!Object.hasOwn(_STATUS_ICON, status)) return;
    const runtimeDetail = _runtimeStatusDetail(currentSessions.find(s => s.name === name) || {});
    _refreshContextAfterTurn(name, status);
    const item = document.querySelector(
        `.agent-item[data-agent-name="${CSS.escape(name)}"]`
    );
    const badge = item?.querySelector('.agent-status');
    if (badge) {
        badge.dataset.status = status;
        if (typeof setStatusBadgeContent === 'function') {
            setStatusBadgeContent(badge, status, T(status), {size: 13});
        } else {
            badge.textContent = `${_STATUS_ICON[status]} ${T(status)}`;
        }
        badge.title = [_STATUS_TITLE[status], runtimeDetail].filter(Boolean).join(' · ');
    }
    if (currentScope) {
        const orch = orchData.find(o => o.scope === currentScope && o.name === name);
        if (orch) {
            const wasRunning = orch.status === 'running';
            orch.status = status;
            if (status === 'running') orch.any_running = true;
            else orch.any_running = currentSessions.some(s => s.name !== name && s.status === 'running');
            if (status === 'waiting') orch.any_waiting = true;
            else orch.any_waiting = currentSessions.some(s => s.name !== name && s.status === 'waiting');
            if (wasRunning && status !== 'running') {
                orch.last_turn_ts = new Date().toISOString();
                const lastId = Number(chatLogs[name]?.lastId) || null;
                _recordScopeSeen(currentScope, orch, lastId);
            }
            updateOrchTabDots();
        }
    }
    if (name !== selectedAgent) return;
    _paintAiStatus(status, runtimeDetail);
    updateStopButton(status);
}

// Статус в шапке «Инфо» — тот же словарь (иконка + перевод), что у бейджа в списке агентов.
function _paintAiStatus(status, runtimeDetail) {
    const mobile = $('#mobile-session-status');
    if (mobile) {
        mobile.textContent = '●';
        mobile.className = `status-${status}`;
        mobile.setAttribute('aria-label', T(status));
    }
    const el = $('#ai-status');
    if (!el) return;
    const label = `${T(status)}${runtimeDetail ? ' · ' + runtimeDetail : ''}`;
    if (typeof setStatusBadgeContent === 'function') {
        setStatusBadgeContent(el, status, label, {size: 13});
    } else {
        el.textContent = `${_STATUS_ICON[status] || '●'} ${label}`;
    }
    el.title = runtimeDetail;
    el.dataset.status = status || '';
    el.className = `ai-status-badge text-xs font-mono status-${status}`;
}

function _refreshContextAfterTurn(name, status) {
    if (!currentScope) return;
    const key = `${currentScope}:${name}`;
    const wasRunning = _agentLiveStatuses.get(key) === 'running';
    _agentLiveStatuses.set(key, status);
    if (!wasRunning || status === 'running') return;
    delete contextCache[key];
    if (name === selectedAgent) fetchAgentContext(name);
}

function _refreshContextAfterCompact(name, entry) {
    if (!currentScope || entry.type !== 'status') return;
    const reset = entry.context_reset;
    const hiddenCompact = entry.origin_detail?.subtype === 'hidden_autocompact'
        || reset?.detected || reset?.kind === 'hidden_autocompact' || entry.kind === 'hidden_autocompact'
        || /^🗜[\uFE0E\uFE0F]?\s*Antigravity\b/i.test(entry.content || '');
    if (!hiddenCompact && !/^compact done(?: \(native Codex\))?:/i.test(entry.content || '')) return;
    if (hiddenCompact && Number.isFinite(entry.id) && entry.id <= chatLogs[name]?.lastId) return;
    delete contextCache[`${currentScope}:${name}`];
    if (name === selectedAgent) fetchAgentContext(name);
}

let _streamStatusRefreshAt = 0;
function _wakeStatusRefreshFromStream() {
    const now = Date.now();
    if (now - _streamStatusRefreshAt < 3000) return;
    _streamStatusRefreshAt = now;
    _pollWake('sessions');
}

let _agentCtxMenu = null;
function _showAgentContextMenu(e, s) {
    if (_agentCtxMenu) _agentCtxMenu.remove();
    const menu = document.createElement('div');
    _agentCtxMenu = menu;
    menu.style.cssText = `position:fixed;left:${e.clientX}px;top:${e.clientY}px;z-index:9999;background:rgba(15,23,42,0.95);border:1px solid rgba(71,85,105,0.5);border-radius:8px;padding:4px 0;backdrop-filter:blur(12px);min-width:160px;box-shadow:0 8px 24px rgba(0,0,0,0.4)`;
    const close = () => { if (_agentCtxMenu) { _agentCtxMenu.remove(); _agentCtxMenu = null; } };
    document.addEventListener('click', close, { once: true });

    const mkItem = (label, color, fn) => {
        const item = document.createElement('div');
        item.style.cssText = `padding:6px 14px;font-size:12px;color:${color};cursor:pointer;white-space:nowrap`;
        item.textContent = label;
        item.addEventListener('mouseenter', () => item.style.background = 'rgba(51,65,85,0.5)');
        item.addEventListener('mouseleave', () => item.style.background = '');
        item.addEventListener('click', (ev) => { ev.stopPropagation(); close(); fn(); });
        return item;
    };

    const tgEnabled = s.tg_topic;
    menu.appendChild(mkItem(
        tgEnabled ? '📌 TG Topic: ON → OFF' : '📌 TG Topic: OFF → ON',
        tgEnabled ? '#f59e0b' : '#94a3b8',
        async () => {
            try {
                await api(`/api/sessions/${s.name}/tg_topic`, {
                    method: 'POST',
                    body: JSON.stringify({ scope: currentScope, enabled: !tgEnabled }),
                });
                await refreshSessions();
            } catch (e) { console.error('TG topic toggle failed:', e); }
        }
    ));

    document.body.appendChild(menu);
    const rect = menu.getBoundingClientRect();
    if (rect.right > window.innerWidth) menu.style.left = (window.innerWidth - rect.width - 8) + 'px';
    if (rect.bottom > window.innerHeight) menu.style.top = (window.innerHeight - rect.height - 8) + 'px';
}

const FILE_ICONS = {
    py: '🐍', js: '📜', ts: '📜', json: '📋', md: '📝', html: '🌐', css: '🎨',
    txt: '📄', yml: '⚙️', yaml: '⚙️', toml: '⚙️', sh: '🖥', sql: '🗃',
    png: '🖼', jpg: '🖼', svg: '🖼', gif: '🖼',
};

function getFileIcon(name, isDir) {
    if (isDir) return '📁';
    const ext = name.split('.').pop().toLowerCase();
    return FILE_ICONS[ext] || '📄';
}

// Keyed by scope so each project remembers its own expanded folders independently
function _getExpandedFolders() {
    try { return new Set(JSON.parse(localStorage.getItem('expandedFolders_' + currentScope) || '[]')); } catch { return new Set(); }
}
function _saveExpandedFolder(path, expanded) {
    const set = _getExpandedFolders();
    if (expanded) set.add(path); else set.delete(path);
    localStorage.setItem('expandedFolders_' + currentScope, JSON.stringify([...set]));
}

async function loadFileTree(path, container) {
    container.innerHTML = `<div class="text-slate-600 px-2">${T('Loading...')}</div>`;
    try {
        const files = await api(`/api/files?path=${encodeURIComponent(path)}`);
        container.innerHTML = '';
        for (const f of files) container.appendChild(_createFileItem(f, container));
        if (files.length === 0) {
            container.innerHTML = `<div class="text-slate-600 px-2 italic">${T('empty')}</div>`;
        }
    } catch (e) {
        const errDiv = document.createElement('div');
        errDiv.className = 'text-red-400 px-2';
        errDiv.textContent = e.message;
        container.innerHTML = '';
        container.appendChild(errDiv);
    }
}

function _createFileItem(f, container) {
    const item = document.createElement('div');
    item.className = `file-item ${f.is_dir ? 'file-dir' : 'file-file'}`;
    item.draggable = true;
    item.dataset.path = f.path;
    item.dataset.isDir = f.is_dir;
    item.title = f.path;

    item.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData('text/plain', f.path);
        e.dataTransfer.effectAllowed = 'copy';
    });

    if (f.is_dir) {
        const savedExpanded = _getExpandedFolders();
        let expanded = savedExpanded.has(f.path);
        const children = document.createElement('div');
        children.className = 'file-children' + (expanded ? '' : ' hidden');
        item.textContent = `${expanded ? '📂' : '📁'} ${f.name}`;
        if (expanded) loadFileTree(f.path, children);
        item.addEventListener('click', async () => {
            expanded = !expanded;
            if (expanded && children.children.length === 0) {
                await loadFileTree(f.path, children);
            }
            children.classList.toggle('hidden', !expanded);
            item.textContent = `${expanded ? '📂' : '📁'} ${f.name}`;
            _saveExpandedFolder(f.path, expanded);
        });
        const wrapper = document.createElement('div');
        wrapper.appendChild(item);
        wrapper.appendChild(children);
        return wrapper;
    } else {
        item.textContent = `${getFileIcon(f.name, false)} ${f.name}`;
        item.style.position = 'relative';
        const sendBtn = document.createElement('span');
        sendBtn.textContent = '➜';
        sendBtn.title = T('Send path to chat');
        sendBtn.style.cssText = 'position:absolute;right:4px;top:1px;opacity:0;cursor:pointer;font-size:11px;color:var(--accent);transition:opacity 0.15s';
        sendBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            const url = /\.(png|jpg|jpeg|gif|webp|svg)$/i.test(f.path)
                ? `/api/files/raw?path=${encodeURIComponent(f.path)}` : f.path;
            _insertPathAtCaret($('#chat-input'), f.path, url);
        });
        item.appendChild(sendBtn);
        item.addEventListener('mouseenter', () => sendBtn.style.opacity = '1');
        item.addEventListener('mouseleave', () => sendBtn.style.opacity = '0');
        item.addEventListener('click', () => openFilePreview(f.path));
        return item;
    }
}

async function _refreshContainer(container, dirPath) {
    try {
        const files = await api(`/api/files?path=${encodeURIComponent(dirPath)}`, {pollKey: 'files'});
        const newPaths = new Set(files.map(f => f.path));
        const existing = new Map();
        for (const child of [...container.children]) {
            const p = child.dataset?.path || child.querySelector?.('[data-path]')?.dataset?.path;
            if (p) existing.set(p, child); else child.remove();
        }
        for (const [p, el] of existing) {
            if (!newPaths.has(p)) el.remove();
        }
        let insertBefore = container.firstChild;
        for (const f of files) {
            if (existing.has(f.path)) {
                insertBefore = existing.get(f.path).nextSibling;
                continue;
            }
            const el = _createFileItem(f, container);
            container.insertBefore(el, insertBefore);
        }
    } catch {}
}

async function refreshOpenFolders() {
    const tree = $('#file-tree');
    if (!tree || !currentScope) return;
    // Панель файлов свёрнута — опрашивать нечего. Запрос всё равно уходил каждые 10 с и
    // занимал одно из ШЕСТИ соединений браузера, из которых одно навсегда держит SSE.
    // Замер 21.08: сам туннель прогоняет 20 параллельных запросов за 0.43 с — узкое место
    // не канал, а число одновременных запросов от вкладки.
    if (tree.offsetParent === null) return;
    await _refreshContainer(tree, currentScope);
    const containers = tree.querySelectorAll('.file-children:not(.hidden)');
    for (const container of containers) {
        const dirItem = container.previousElementSibling;
        if (!dirItem?.dataset?.path) continue;
        await _refreshContainer(container, dirItem.dataset.path);
    }
}

function initFilePanel() {
    const tree = $('#file-tree');

    if (currentScope) {
        loadFileTree(currentScope, tree);
        if (!_tasksTabActive && !_jobsTabActive) {
            _pollRegister('files', refreshOpenFolders, 10000);
            _pollWake('files');
        } else _pollStop('files');
    } else {
        _pollStop('files');
    }
}

// === Refresh Loop ===
// Отдельный ритм для списка оркестраторов (55 КБ): метки непрочитанного по чужим
// вкладкам не требуют трёхсекундной свежести. Отметка ставится ДО запроса, иначе
// параллельные заходы успеют войти все.
let _orchFreshAt = 0;
const _ORCH_REFRESH_MS = 15000;
let refreshInProgress = false; // single-flight guard — skips if previous refresh is still in flight
let _refreshGeneration = 0;
async function refreshSessions(opts = {}) {
    const force = Boolean(opts && opts.force);
    if (refreshInProgress && !force) return;
    // Capture scope at call time — guard below checks it didn't change while we were fetching
    const capturedScope = currentScope;
    // Join the same scope's running refresh. One older than a request timeout may sit on
    // a socket that died while the machine slept, so that one is replaced.
    const running = () => refreshInProgress && refreshController?.scope === capturedScope
        && Date.now() - refreshController.startedAt < _API_TIMEOUT_MS && refreshController.flight;
    if (running()) {
        // It may have started before a recovery and failed with the outage. Then the callers
        // that joined it share one more attempt.
        if (await running() || currentScope !== capturedScope) return;
        if (running()) return void await running();
    }
    const gen = ++_refreshGeneration;
    refreshInProgress = true;
    // Abort previous in-flight refresh so stale responses don't overwrite newer data
    if (refreshController) refreshController.abort();
    const controller = new AbortController();
    refreshController = controller;
    const signal = controller.signal;
    let settle;
    controller.flight = new Promise(resolve => { settle = resolve; });
    controller.scope = capturedScope;
    controller.startedAt = Date.now();
    let refreshed = false;

    try {
        if (!capturedScope) return;

        const [sessions, stats] = await Promise.all([
            api(`/api/sessions?scope=${encodeURIComponent(capturedScope)}`, { signal, pollKey: 'sessions' }),
            api(`/api/stats?scope=${encodeURIComponent(capturedScope)}`, { signal, pollKey: 'sessions' }),
        ]);

        if (capturedScope !== currentScope || gen !== _refreshGeneration) return;
        _renderSessionsAndStats(sessions, stats);
        renderRestartPendingBanner(
            stats && Object.hasOwn(stats, 'restart_pending')
                ? stats.restart_pending
                : { pending: false, state: 'open' },
        );
        snapshotSave(`sessions:${capturedScope}`, {sessions, stats});
        Connection.clear('sessions');
        Connection.clear('stats');
        refreshed = true;

        // Список оркестраторов нужен для меток непрочитанного по ЧУЖИМ вкладкам, но он
        // весит 55 КБ и раньше тянулся каждые 3 с вместе с сессиями — 1.1 МБ в минуту на
        // канале 15–80 КБ/с. Метка, опоздавшая на десяток секунд, никому не мешает.
        if (Date.now() - _orchFreshAt >= _ORCH_REFRESH_MS) try {
            _orchFreshAt = Date.now();
            const request = ++_orchListRequest;
            const auth = _chatAuthEpoch;
            const allFreshOrchs = await api('/api/orchestrators', { signal });
            if (capturedScope !== currentScope || gen !== _refreshGeneration || signal.aborted || auth !== _chatAuthEpoch) return;
            if (request > _orchListApplied) {
                _orchListApplied = request;
                const freshOrchs = allFreshOrchs.filter(o => !o.parent_name);
                _markUnreadTurns(orchData, freshOrchs);
                for (const fo of freshOrchs) {
                    _noteChatSession(fo.scope, fo.name, fo.id);
                    const existing = orchData.find(o => o.name === fo.name && o.scope === fo.scope);
                    if (existing) {
                        if (existing.scope === fo.scope && fo.id) existing.id = fo.id;
                        existing.status = fo.status;
                        existing.cost_usd = fo.cost_usd;
                        existing.any_running = fo.any_running;
                        existing.any_waiting = fo.any_waiting;
                        existing.last_turn_ts = fo.last_turn_ts;
                        if ('last_log_id' in fo) existing.last_log_id = fo.last_log_id;
                        if ('last_assistant_log_id' in fo) existing.last_assistant_log_id = fo.last_assistant_log_id;
                        if ('total_turns' in fo) existing.total_turns = fo.total_turns;
                    }
                }
                updateOrchTabDots();
            }
        } catch (e) {
            // Метки непрочитанного — украшение, но их пропажа не должна быть немой:
            // юзер иначе решит, что чужие вкладки молчат, а они просто не доехали.
            console.warn(`orchestrator dots: ${e.name}: ${e.message}`);
        }

        if (selectedAgent) {
            const agentSession = sessions.find(s => s.name === selectedAgent);
            if (agentSession) {
                updateStopButton(agentSession.status);
                // Once connected, the stream supersedes possibly older poll responses.
                if (typeof applyPendingToolWait === 'function' && !eventSource?._sessionReceived
                    && (!_chatSessionId || agentSession.id === _chatSessionId) && agentSession.scope === currentScope) {
                    applyPendingToolWait(selectedAgent, agentSession.pending_tool_wait, agentSession.server_time);
                }
                if ('compaction' in agentSession && typeof applyCompactionState === 'function') {
                    applyCompactionState(selectedAgent, agentSession.compaction);
                }
                if (agentSession.status !== 'running') {
                    removeWaitingIndicator();
                }
            }
            if (!eventSource && !_chatReconnectTimer) connectSSE();
        }
    } catch (e) {
        if (e.name !== 'AbortError' && !signal.aborted && gen === _refreshGeneration) {
            console.warn('refresh error:', e);
            _restoreSessionsSnapshot(capturedScope, e);
        }
    } finally {
        if (gen === _refreshGeneration) refreshInProgress = false;
        controller.flight = null;
        settle(refreshed);
    }
}

// === P1-6 + PR-1E: Pending Soft-Drain / Restart Banner ===
let _lastRestartPendingKey = '';
let _cancelRestartInFlight = false;
let _restartPendingInfo = null;
let _restartCountdownDeadlineMs = 0;
let _restartCountdownDrainId = '';
let _restartCountdownTimer = null;
let _restartHeaderFetchAt = 0;
let _restartPendingConfirmedAt = 0;
let _restartZeroCheckAt = 0;
const _RESTART_ZERO_RECHECK_MS = 2500;
const _RESTART_ZERO_STALE_CLEAR_MS = 8000;

window._hasActiveRestartPendingBanner = function _hasActiveRestartPendingBanner() {
    if (_restartPendingInfo && _resolveDrainState(_restartPendingInfo) !== 'open') return true;
    const banner = document.getElementById('restart-pending-banner');
    return Boolean(banner && !banner.classList.contains('hidden'));
};

function _locUi(en, ru, params = null) {
    const isRu = typeof orchLang === 'function'
        ? orchLang() === 'ru'
        : String(document.documentElement?.lang || '').toLowerCase().startsWith('ru');
    const dict = window.orchDict;
    const hasDict = dict && Object.prototype.hasOwnProperty.call(dict, en);
    if (typeof T === 'function' && (!isRu || hasDict)) {
        return T(en, params || undefined);
    }
    let text = isRu ? ru : en;
    if (params) {
        for (const [key, val] of Object.entries(params)) {
            text = text.replaceAll(`{${key}}`, String(val));
        }
    }
    return text;
}

function _sumParkedCount(parked) {
    if (typeof parked === 'number' && Number.isFinite(parked)) return Math.max(0, Math.floor(parked));
    if (!parked || typeof parked !== 'object') return 0;
    let total = 0;
    for (const val of Object.values(parked)) {
        const n = Number(val);
        if (Number.isFinite(n) && n > 0) total += Math.floor(n);
    }
    return total;
}

function _formatDrainRemaining(secs) {
    const s = Math.max(0, Math.ceil(Number(secs) || 0));
    return _locUi('~{s}s left', 'осталось ~{s}с', {s});
}

function _stopRestartCountdownTimer() {
    if (_restartCountdownTimer) {
        clearInterval(_restartCountdownTimer);
        _restartCountdownTimer = null;
    }
}

function _updateRestartCountdownBadge() {
    const badge = document.getElementById('restart-countdown-badge');
    if (!badge || !_restartCountdownDeadlineMs) return;
    const now = Date.now();
    const remaining = Math.max(0, Math.ceil((_restartCountdownDeadlineMs - now) / 1000));
    const nextText = _formatDrainRemaining(remaining);
    if (badge.textContent !== nextText) badge.textContent = nextText;
    if (remaining === 0) {
        if (now - _restartZeroCheckAt >= _RESTART_ZERO_RECHECK_MS) {
            _restartZeroCheckAt = now;
            void checkPendingRestart();
        }
        const stalePastZero = now - _restartCountdownDeadlineMs >= _RESTART_ZERO_STALE_CLEAR_MS
            && now - _restartPendingConfirmedAt >= _RESTART_ZERO_STALE_CLEAR_MS;
        const phase = typeof Connection !== 'undefined' ? Connection.state?.phase : 'online';
        if (stalePastZero && phase === 'online') {
            renderRestartPendingBanner({ pending: false, state: 'open' });
        }
    }
}

function _ensureRestartCountdownTimer() {
    if (_restartCountdownTimer) return;
    _restartCountdownTimer = setInterval(_updateRestartCountdownBadge, 500);
}

function _resolveDrainState(info) {
    if (!info || typeof info !== 'object') return 'open';
    const raw = String(info.state || '').toLowerCase();
    if (raw === 'committing' || info.committing) return 'committing';
    if (raw === 'soft_drain' || raw === 'soft' || info.pending) return 'soft_drain';
    return 'open';
}

function renderRestartPendingBanner(info, opts = {}) {
    const banner = document.getElementById('restart-pending-banner');
    if (!banner) return;
    const fromHeader = Boolean(opts.fromHeader);
    const drainState = _resolveDrainState(info);
    const isPending = drainState === 'soft_drain' || drainState === 'committing';
    if (isPending) {
        _restartPendingConfirmedAt = Date.now();
    } else {
        _restartPendingConfirmedAt = 0;
        _restartZeroCheckAt = 0;
    }
    if (!fromHeader) {
        _restartPendingInfo = isPending ? { ...info, state: drainState, _headerOnly: false } : null;
    }
    const hideForActiveRestart = typeof Connection !== 'undefined' && Connection.state?.phase === 'restarting';
    if (!isPending || hideForActiveRestart) {
        _stopRestartCountdownTimer();
        if (!isPending) {
            _restartCountdownDeadlineMs = 0;
            _restartCountdownDrainId = '';
        }
        if (_lastRestartPendingKey !== 'hidden') {
            _lastRestartPendingKey = 'hidden';
            banner.classList.add('hidden');
            banner.replaceChildren();
            delete banner.dataset.drainState;
        }
        return;
    }

    const waiting = Array.isArray(info.waiting_on) ? info.waiting_on : [];
    const requestedBy = info.requested_by || '';
    const committing = drainState === 'committing';
    const mode = info.mode || '';
    const parkedTotal = _sumParkedCount(info.parked);
    const busyCount = Number.isFinite(Number(info.busy_count)) ? Math.max(0, Math.floor(Number(info.busy_count))) : 0;
    const headerOnly = Boolean(info._headerOnly);
    const incomingDrainId = typeof info.drain_id === 'string' ? info.drain_id : '';
    const drainChanged = Boolean(incomingDrainId && _restartCountdownDrainId && incomingDrainId !== _restartCountdownDrainId);
    if (incomingDrainId) _restartCountdownDrainId = incomingDrainId;

    let hasCountdown = false;
    if (committing) {
        _restartCountdownDeadlineMs = 0;
        _stopRestartCountdownTimer();
    } else {
        let candidateDeadlineMs = 0;
        if (info.remaining_s !== null && info.remaining_s !== undefined && info.remaining_s !== '' && Number.isFinite(Number(info.remaining_s))) {
            candidateDeadlineMs = Date.now() + Math.max(0, Number(info.remaining_s)) * 1000;
        } else if (info.deadline_at) {
            const parsedDeadline = Date.parse(info.deadline_at);
            if (Number.isFinite(parsedDeadline)) candidateDeadlineMs = parsedDeadline;
        }
        if (candidateDeadlineMs > 0) {
            // Avoid backwards 1s jitter when quantized integer `remaining_s` headers repeat within the same second.
            if (
                !_restartCountdownDeadlineMs
                || drainChanged
                || candidateDeadlineMs < _restartCountdownDeadlineMs - 250
                || candidateDeadlineMs > _restartCountdownDeadlineMs + 1500
            ) {
                _restartCountdownDeadlineMs = candidateDeadlineMs;
            }
            hasCountdown = true;
        } else {
            _restartCountdownDeadlineMs = 0;
            _stopRestartCountdownTimer();
        }
    }

    const key = JSON.stringify([drainState, requestedBy, waiting, mode, parkedTotal, hasCountdown, headerOnly, busyCount]);
    if (key === _lastRestartPendingKey && !banner.classList.contains('hidden')) {
        if (hasCountdown) {
            _updateRestartCountdownBadge();
            _ensureRestartCountdownTimer();
        }
        return;
    }
    _lastRestartPendingKey = key;

    banner.dataset.drainState = drainState;
    banner.replaceChildren();
    const icon = document.createElement('span');
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = committing ? '🔄' : '⏳';

    const title = document.createElement('b');
    title.textContent = committing
        ? _locUi('Restarting…', 'Перезапуск…')
        : T('Restart waiting for idle agents');

    banner.append(icon, title);

    if (hasCountdown) {
        const countdown = document.createElement('span');
        countdown.id = 'restart-countdown-badge';
        countdown.className = 'restart-countdown-badge';
        const rem = Math.max(0, Math.ceil((_restartCountdownDeadlineMs - Date.now()) / 1000));
        countdown.textContent = _formatDrainRemaining(rem);
        banner.appendChild(countdown);
        _ensureRestartCountdownTimer();
    }

    if (parkedTotal > 0) {
        const parkedBadge = document.createElement('span');
        parkedBadge.id = 'restart-parked-badge';
        parkedBadge.className = 'restart-parked-badge';
        parkedBadge.textContent = _locUi('{n} queued', 'в очереди: {n}', {n: parkedTotal});
        banner.appendChild(parkedBadge);
    }

    const detail = document.createElement('span');
    detail.className = 'restart-pending-detail';
    const detailParts = [];
    if (waiting.length) {
        detailParts.push(T('Waiting on: {agents}', {agents: waiting.join(', ')}));
    } else if (!committing) {
        if (headerOnly && busyCount > 0) {
            detailParts.push(_locUi('{n} busy', 'активных агентов: {n}', {n: busyCount}));
        } else if (!headerOnly) {
            detailParts.push(T('All agents idle — restarting shortly'));
        }
    }
    if (requestedBy) {
        detailParts.push(T('requested by {agent}', {agent: requestedBy}));
    }
    detail.textContent = detailParts.join(' · ');

    if (detail.textContent) banner.appendChild(detail);

    if (!committing) {
        const cancelBtn = document.createElement('button');
        cancelBtn.id = 'cancel-restart-btn';
        cancelBtn.type = 'button';
        cancelBtn.className = 'restart-pending-cancel-btn';
        cancelBtn.textContent = T('Cancel restart');
        cancelBtn.disabled = _cancelRestartInFlight;
        cancelBtn.addEventListener('click', () => { void cancelPendingRestart(); });
        banner.appendChild(cancelBtn);
    }

    const errSpan = document.createElement('span');
    errSpan.id = 'restart-pending-error';
    errSpan.className = 'restart-pending-error hidden';
    banner.appendChild(errSpan);

    banner.classList.remove('hidden');
}

window.onOrchestraDrainHeader = function onOrchestraDrainHeader(parsed) {
    if (!parsed || typeof parsed !== 'object') return;
    if (parsed.state === 'open') {
        _restartPendingInfo = null;
        renderRestartPendingBanner({ pending: false, state: 'open' }, { fromHeader: true });
        return;
    }
    if (parsed.state !== 'soft_drain' && parsed.state !== 'committing') return;
    const prev = (_restartPendingInfo && _resolveDrainState(_restartPendingInfo) !== 'open')
        ? _restartPendingInfo
        : {};
    const hasDetails = Boolean(prev.drain_id || (Array.isArray(prev.waiting_on) && prev.waiting_on.length) || prev.requested_by);
    const merged = {
        ...prev,
        pending: true,
        state: parsed.state,
        committing: parsed.state === 'committing',
        remaining_s: parsed.state === 'committing'
            ? 0
            : (parsed.remainingS !== null && parsed.remainingS !== undefined ? parsed.remainingS : (prev.remaining_s ?? null)),
        _headerOnly: !hasDetails,
    };
    if (parsed.busyCount !== null && parsed.busyCount !== undefined) merged.busy_count = parsed.busyCount;
    if (parsed.parkedCount !== null && parsed.parkedCount !== undefined && !prev.parked) merged.parked = parsed.parkedCount;
    _restartPendingInfo = merged;
    renderRestartPendingBanner(merged, { fromHeader: true });
    if (parsed.state === 'soft_drain' && !hasDetails && Date.now() - _restartHeaderFetchAt > 2000) {
        _restartHeaderFetchAt = Date.now();
        void checkPendingRestart();
    }
};

window.onOrchestraConnectionPhaseChange = function onOrchestraConnectionPhaseChange(phase) {
    if (phase === 'restarting') {
        renderRestartPendingBanner(_restartPendingInfo || { pending: false }, { fromHeader: true });
    } else if ((phase === 'online' || phase === 'recovering') && window._hasActiveRestartPendingBanner?.()) {
        void checkPendingRestart();
    }
};

async function checkPendingRestart() {
    try {
        const info = await api('/api/restart/pending', {timeoutMs: 5000});
        if (info && typeof info === 'object') renderRestartPendingBanner(info);
    } catch {
        // Optional status check on initial page load; 3s /api/stats poll keeps it fresh.
    }
}

async function cancelPendingRestart() {
    if (_cancelRestartInFlight) return;
    _cancelRestartInFlight = true;
    const btn = document.getElementById('cancel-restart-btn');
    const errEl = document.getElementById('restart-pending-error');
    if (btn) {
        btn.disabled = true;
        btn.textContent = T('Cancelling…');
    }
    if (errEl) {
        errEl.classList.add('hidden');
        errEl.textContent = '';
    }
    try {
        const res = await api('/api/restart/cancel', {method: 'POST', timeoutMs: 8000});
        if (res && res.status === 'committing') {
            if (errEl) {
                errEl.textContent = T('Restart is already committing');
                errEl.classList.remove('hidden');
            }
            return;
        }
        renderRestartPendingBanner({pending: false});
    } catch (e) {
        if (errEl) {
            errEl.textContent = T('Failed to cancel restart: {error}', {error: e?.message || e?.name || T('unknown error')});
            errEl.classList.remove('hidden');
        }
        if (btn) {
            btn.disabled = false;
            btn.textContent = T('Cancel restart');
        }
    } finally {
        _cancelRestartInFlight = false;
    }
}

function _renderSessionsAndStats(sessions, stats) {
    $('#stats-line').innerHTML = T('{active} active · {total} total', {active: stats.active, total: stats.total_sessions})
        + `<br><span style="color:var(--ink-dim);font-size:10px">${MODEL_COST_CURRENCY}${Number(stats.total_cost_usd).toLocaleString(orchLocale(), {maximumFractionDigits: 20})}${T(' (w/o cache)')}</span>`;
    renderAgentList(sessions);
}

// Список агентов — то, из чего заполняются Model/Role/Cost/Branch/Scope. Пока он пуст,
// пуста и панель, и юзер видит прочерки вместо интерфейса. Снимок закрывает окно между
// загрузкой страницы и первым дошедшим ответом; когда список уже нарисован, не трогаем
// его вовсе — свежее в памяти всегда лучше снимка с диска.
function _restoreSessionsSnapshot(scope, error) {
    if (!scope || scope !== currentScope) return;
    if ($('#agent-list')?.children.length) return;
    const snapshot = snapshotLoad(`sessions:${scope}`);
    if (!snapshot?.data?.sessions || !snapshot.data.stats) {
        Connection.fail('/api/sessions', error);
        return;
    }
    _renderSessionsAndStats(snapshot.data.sessions, snapshot.data.stats);
    Connection.stale('sessions', snapshot.ts);
}

// === API ===
// Таймаут и число попыток — из замеров perf через канал юзера. Сломанный ответ не приходит
// НИКОГДА: между сервером и юзером сидит посредник, который подтверждает нам 165 КБ, а до
// браузера доносит 19–23 КБ. Каждая попытка падает с вероятностью ~0.48, три попытки
// опускают «сломано навсегда» с 48% до ~5%.
// Величина таймаута — цена ожидания перед повтором, и она снижена с 3.5 с до 2 с: замер с
// ноутбука юзера показал, что даже `app.js` 382 КБ приезжает за 0.75–0.98 с, а обычный
// API — за 0.2–0.7 с. Двойка
// накрывает виденный максимум с запасом 1.5×, а «аномалия 3.5 с на холодном заходе»,
// которую искали полдня, была этим самым таймаутом: первая попытка `wire=0 Б dur=3500`,
// вторая `wire=2009 Б dur=228`. Повтор отработал штатно — дорого стоило ожидание.
// 21.08: пробовали 4 с — юзер сообщил, что стало ХУЖЕ, и это сходится с механикой:
// когда узкое место — ОЧЕРЕДЬ за шестью соединениями, больший бюджет заставляет
// повисший запрос дольше удерживать слот. Откачено. Двойка выбиралась под сценарий #197 — «канал рвёт УСТАНОВКУ
// соединения, ждать дольше бесполезно». Замер с ноутбука в тот же день показал, что этот
// сценарий сейчас не действует: установка занимает 0.0001 с через туннель и 0.13 с через
// домен, обрывов 0 из 24, шесть параллельных запросов проходят за 0.42 с. Зато действует
// другое: дашборд опрашивает 7 живых scope, за 8 секунд уходит 19 запросов, и при шести
// соединениях HTTP/1.1 запрос ждёт СЛОТА, а не ответа. Замер самого юзера в его браузере:
// самый долгий ответ 526 мс при десятке TimeoutError — бюджет сгорал в очереди. Отвалившись,
// запрос ретраится и снова занимает слот, то есть очередь разгоняла сама себя. Успешные
// ответы приходят за 0.2–0.5 с, поэтому больший бюджет не удлиняет обычную работу — он
// выключает ложные срабатывания. Вернётся сценарий #197 (conn=0.000000s, code=000) — это
// первый кандидат на откат.
const _API_TIMEOUT_MS = 5000;
const _API_ATTEMPTS = 3;
// Secondary reads get one jittered retry. Reserve room for session polling
// even when all three panels are waiting for responses.
const _PANEL_TIMEOUTS = new Map([
    ['/api/models', 4000], ['/api/projects', 3500], ['/api/usage', 7000], ['/api/usage/quota-map', 5000],
]);
// #197: канал юзера рвёт не передачу, а УСТАНОВКУ соединения — `conn=0.000000s`, `code=000`,
// висит 8-12 с. Замер: 12 попыток, 10 прошли, 2 умерли наглухо (~17%). Отсюда два следствия,
// оба противоположные тому, что подсказывает слово «медленный канал»:
// 1) ждать дольше бесполезно. Соединение либо встаёт быстро, либо не встаёт вовсе, поэтому
//    2 с остаются — растить бюджет значит просто дольше сидеть на заведомо мёртвой попытке;
// 2) а вот подряд повторять вредно. ТСПУ режет пачками, и три попытки вплотную попадают в
//    одно окно потерь. Джиттер разносит их: пауза случайна в [0, _API_RETRY_JITTER_MS],
//    и одна дешёвая пауза меняет три коррелированные попытки на три независимые.
// Верхняя граница выбрана так, чтобы худший случай (2 попытки × 2 с + 2 паузы) укладывался
// в ~5.6 с — меньше, чем те 6 с, что юзер и так ждал раньше без всякого джиттера.
const _API_RETRY_JITTER_MS = 800;
// Мутации остаются на прежних 5 с: повтора у них нет (не идемпотентны), и работу на сервере
// они делают ДО ответа — оборвать спавн воркера раньше значит соврать юзеру про неудачу.
const _API_MUTATION_TIMEOUT_MS = 5000;
// Every /send path shares this one deadline. A timeout does not prove rejection:
// the server may have accepted the message before its reply was lost.
const _API_SEND_TIMEOUT_MS = 15000;
const _API_SEND_PATH = /^\/api\/sessions\/([^/?#]+)\/send(?:[?#]|$)/;
const _API_MAX_CONCURRENT_GETS = 4;
const _API_MAX_BACKGROUND_GETS = 3;

let _apiActiveGets = 0;
const _apiGetQueue = [];

function _apiPermitAvailable(priority) {
    return _apiActiveGets < (
        priority === 'critical' ? _API_MAX_CONCURRENT_GETS
            : priority === 'panel' ? _API_MAX_BACKGROUND_GETS - 1 : _API_MAX_BACKGROUND_GETS
    );
}

function _apiTakeGetPermit() {
    _apiActiveGets++;
    let released = false;
    return () => {
        if (released) return;
        released = true;
        _apiReleaseGetPermit();
    };
}

function _apiAcquireGetPermit(signal, priority = 'normal') {
    return new Promise((resolve, reject) => {
        const waiter = {signal, priority, resolve, reject, cancelled: false, onAbort: null};
        waiter.grant = () => {
            if (waiter.cancelled) return;
            waiter.onAbort && signal.removeEventListener('abort', waiter.onAbort);
            resolve(_apiTakeGetPermit());
        };
        if (signal?.aborted) {
            reject(signal.reason);
            return;
        }
        if (signal) {
            waiter.onAbort = () => {
                waiter.cancelled = true;
                reject(signal.reason);
            };
            signal.addEventListener('abort', waiter.onAbort, {once: true});
        }
        if (_apiPermitAvailable(priority)) waiter.grant();
        else _apiGetQueue.push(waiter);
    });
}

function _apiReleaseGetPermit() {
    _apiActiveGets--;
    for (let i = _apiGetQueue.length - 1; i >= 0; i--) {
        const waiter = _apiGetQueue[i];
        if (!waiter.cancelled && !waiter.signal?.aborted) continue;
        waiter.cancelled = true;
        waiter.onAbort && waiter.signal.removeEventListener('abort', waiter.onAbort);
        _apiGetQueue.splice(i, 1);
    }
    while (_apiGetQueue.length) {
        // У чата и первого списка оркестраторов есть зарезервированный четвёртый слот.
        // Фоновые poll-запросы используют максимум три и не могут поставить клик за собой.
        let index = _apiGetQueue.findIndex(waiter =>
            !waiter.cancelled && !waiter.signal?.aborted
            && waiter.priority === 'critical' && _apiPermitAvailable('critical'));
        if (index < 0) index = _apiGetQueue.findIndex(waiter =>
            !waiter.cancelled && !waiter.signal?.aborted && _apiPermitAvailable(waiter.priority));
        if (index < 0) break;
        const [waiter] = _apiGetQueue.splice(index, 1);
        waiter.grant();
    }
}

let _quotaMapFetchPromise = null;

function _fetchQuotaMapShared() {
    if (_quotaMapFetchPromise) return _quotaMapFetchPromise;
    const request = api('/api/usage/quota-map', {pollKey: 'quota-map'});
    const flight = request.finally(() => {
        if (_quotaMapFetchPromise === flight) _quotaMapFetchPromise = null;
    });
    _quotaMapFetchPromise = flight;
    return flight;
}

// Таймаут ставится ВСЕГДА, даже когда вызывающий передал свой signal. Раньше здесь было
// `opts.signal || AbortSignal.timeout(5000)`: свой signal (у нас это AbortController для
// single-flight) молча отменял таймаут, и зависший ответ висел вечно. В refreshSessions
// это фатально — `refreshInProgress` снимается в finally, который при зависании не
// наступает никогда, и список сессий больше не обновляется до перезагрузки страницы.
// Свой бюджет — параметром timeoutMs, а не собственным signal: одна ручка вместо двух.
// Retry interrupted reads only. Secondary panels also retry transient gateway
// errors within their own budget. Mutations never enter this retry path.
async function api(url, opts = {}) {
    const isHead = opts.method?.toUpperCase() === 'HEAD';
    const isGet = !opts.method || opts.method.toUpperCase() === 'GET';
    const panelTimeout = (isGet || isHead) && _PANEL_TIMEOUTS.get(String(url).split('?')[0]);
    const priority = opts.priority === 'critical' ? 'critical' : panelTimeout ? 'panel' : 'normal';
    const attempts = panelTimeout ? 2 : (isGet && opts.timeoutMs === undefined) ? _API_ATTEMPTS : 1;
    const sendMatch = opts.method?.toUpperCase() === 'POST' && _API_SEND_PATH.exec(String(url || ''));
    const timeoutMs = panelTimeout ? Math.min(panelTimeout, opts.timeoutMs ?? Infinity)
        : opts.timeoutMs ?? (isGet ? _API_TIMEOUT_MS : sendMatch ? _API_SEND_TIMEOUT_MS : _API_MUTATION_TIMEOUT_MS);
    const pollKey = opts.pollKey;
    const onResponse = opts.onResponse;
    const requestOpts = {...opts};
    delete requestOpts.pollKey;
    if (priority === 'critical') requestOpts.priority = 'high';
    else delete requestOpts.priority;
    delete requestOpts.timeoutMs;
    delete requestOpts.optional;
    delete requestOpts.onResponse;
    for (let attempt = 1; ; attempt++) {
        let releaseGetPermit = null;
        if (isGet) {
            // Start fetch in this click handler when its reserved slot is free.
            // Awaiting an already-granted permit puts it behind synchronous panel work.
            if (priority === 'critical' && !opts.signal?.aborted && _apiPermitAvailable(priority)) {
                releaseGetPermit = _apiTakeGetPermit();
            } else {
                releaseGetPermit = await _apiAcquireGetPermit(opts.signal, priority);
            }
        }
        let data;
        let error;
        let observation;
        try {
            try {
                const timeout = AbortSignal.timeout(timeoutMs);
                const signal = opts.signal ? AbortSignal.any([opts.signal, timeout]) : timeout;
                const headers = { 'Content-Type': 'application/json' };
                // Check after GET admission on each attempt, including both list refresh paths.
                if (url === '/api/orchestrators' && _TG_READ_POLL_ENABLED) {
                    requestOpts.cache = 'no-store';
                    if (document.visibilityState === 'visible' && document.hasFocus() && navigator.onLine) {
                        headers['X-Dashboard-Active'] = '1';
                    }
                }
                const resp = await fetch(url, { headers, ...requestOpts, signal });
                observation = Connection.observe(resp, url);
                onResponse?.(resp);
                if (resp.status === 304 || (isHead && resp.ok)) {
                    data = null;
                } else if (!resp.ok) {
                    const text = await resp.text();
                    // Отказ на время перезапуска — штатный и повторяемый: вызов отклонён ДО
                    // побочного эффекта. Юзер до этого получал в чат сырой служебный JSON.
                    if (Connection.restartFromBody(resp.status, text)) {
                        if (!observation?.stale) Connection.setRestarting(true);
                        const refused = new Error(T('Orchestra is restarting — call rejected before changes. Retry in a few seconds.'));
                        refused.name = 'RestartPendingError';
                        throw refused;
                    }
                    const serverError = new Error(`${resp.status}: ${text}`);
                    serverError.status = resp.status;
                    throw serverError;
                } else {
                    data = await resp.json();
                }
                if (!observation?.stale) {
                    _pollNoteSuccess(pollKey);
                    Connection.ok(url);
                }
            } catch (e) {
                error = e;
            }
        } finally {
            releaseGetPermit?.();
        }
        if (!error) {
            if (sendMatch) {
                let targetName = '';
                try { targetName = decodeURIComponent(sendMatch[1]); } catch { targetName = sendMatch[1]; }
                let targetScope = currentScope || '';
                if (typeof opts.body === 'string') {
                    try {
                        const parsedBody = JSON.parse(opts.body);
                        if (parsedBody && typeof parsedBody.scope === 'string') targetScope = parsedBody.scope;
                    } catch {}
                }
                setTimeout(() => _syncDraftAfterSend(targetScope, targetName), 0);
            }
            return data;
        }
        // Отмена вызывающим (смена scope, single-flight) — намеренная, повтор воскресил бы
        // запрос, который уже никому не нужен.
        if (opts.signal?.aborted) throw error;
        const broken = error.name === 'TimeoutError' || error.name === 'TypeError';
        const transient = broken || (Number(error.status) >= 500 && Number(error.status) < 600);
        const retryable = broken || (panelTimeout && [502, 503, 504].includes(error.status));
        if (!retryable || attempt >= attempts) {
            if (observation?.stale) throw error;
            if (transient) _pollNoteFailure(pollKey, error);
            // The panel renders its own error. Auth, generation and restart
            // signals were already handled by observe()/restartFromBody().
            if (panelTimeout) throw error;
            if (broken && attempts > 1) {
                // Background polls report 1 logical slow failure so Connection's SLOW_FAILS_TO_WARN
                // suppresses single-poll hiccups instead of flashing the top banner every time.
                const reportedAttempts = priority === 'critical' && !opts.optional ? attempts : 1;
                Connection.fail(url, new DOMException('signal timed out', 'TimeoutError'), reportedAttempts);
            } else if (transient) {
                // One failed background read stays with its own panel until something confirms the loss.
                // So does an optional one, such as an older page of a chat that is already shown.
                if (isGet && (opts.optional || priority !== 'critical')) Connection.failPoll(url, error);
                else Connection.fail(url, error, attempt);
            }
            throw error;
        }
        const pause = Math.round(Math.random() * _API_RETRY_JITTER_MS);
        console.warn(`api ${url}: попытка ${attempt}/${attempts} — ${error.name}, пауза ${pause} мс`);
        await new Promise(resolve => setTimeout(resolve, pause));
    }
}

// === Rate Limit Banner (Anthropic server-side rate_limit, not subscription) ===
let _rateLimitTimer = null;
let _rateLimitAgent = null;

function _showRateLimitBanner(agentName, retryNum, maxRetries, delaySec) {
    const banner = document.getElementById('rate-limit-banner');
    if (!banner) return;
    _rateLimitAgent = agentName;
    let remaining = delaySec;
    banner.classList.remove('hidden');
    banner.classList.add('flex');
    const render = () => {
        banner.innerHTML = `⏳ <b>${T('Rate limit (Anthropic server)')}</b> — ${escHtml(agentName)}: ${T('retry {current}/{max} in {remaining}s', {current: retryNum, max: maxRetries, remaining: remaining})} <span class="text-amber-400/70">${T('· this is NOT your subscription limit')}</span>`;
    };
    render();
    if (_rateLimitTimer) clearInterval(_rateLimitTimer);
    _rateLimitTimer = setInterval(() => {
        remaining--;
        if (remaining <= 0) { render(); _hideRateLimitBanner(); return; }
        render();
    }, 1000);
}

function _hideRateLimitBanner() {
    const banner = document.getElementById('rate-limit-banner');
    if (_rateLimitTimer) { clearInterval(_rateLimitTimer); _rateLimitTimer = null; }
    _rateLimitAgent = null;
    if (banner) { banner.classList.add('hidden'); banner.classList.remove('flex'); banner.innerHTML = ''; }
}

// Parse "rate limited — retry N/M in Xs" from status log content
function _parseRateLimitStatus(content) {
    const m = content.match(/rate limited\s*—\s*retry\s*(\d+)\/(\d+)\s*in\s*(\d+)s/i);
    if (!m) return null;
    return { retry: +m[1], max: +m[2], delay: +m[3] };
}

// === Tasks Panel ===
let _tasksTabActive = false;
let _filesTabActive = false;
let _jobsTabActive = false;
let _infoTabActive = false;
const _LEFT_PANEL_WIDTH_KEY = 'orchestra.filePanelWidth.v1';

function initResizableFilePanel() {
    const panel = $('#file-panel');
    const handle = $('#file-panel-resize');
    if (!panel || !handle || handle._resizeBound) return;
    handle._resizeBound = true;
    const mobile = () => window.matchMedia('(max-width: 768px)').matches;
    const bounds = () => mobile()
        ? [Math.min(window.innerWidth * 0.72, 300), window.innerWidth * 0.9]
        : [220, Math.min(700, window.innerWidth - 320)];
    let preferredWidth = 380;
    const setWidth = (value, save = false) => {
        const [min, max] = bounds();
        const width = Math.round(Math.max(min, Math.min(max, value)));
        panel.style.setProperty('--file-panel-width', `${width}px`);
        handle.setAttribute('aria-valuemin', String(Math.round(min)));
        handle.setAttribute('aria-valuemax', String(Math.round(max)));
        handle.setAttribute('aria-valuenow', String(width));
        if (save) {
            preferredWidth = width;
            try { localStorage.setItem(_LEFT_PANEL_WIDTH_KEY, String(width)); } catch {}
        }
        return width;
    };
    let stored = 380;
    try {
        const raw = Number(localStorage.getItem(_LEFT_PANEL_WIDTH_KEY));
        if (Number.isFinite(raw) && raw > 0) stored = raw;
    } catch {}
    preferredWidth = stored;
    setWidth(stored);

    let startX = 0;
    let startWidth = 0;
    handle.addEventListener('pointerdown', event => {
        event.preventDefault();
        handle.setPointerCapture(event.pointerId);
        startX = event.clientX;
        startWidth = panel.getBoundingClientRect().width;
        panel.classList.add('is-resizing');
        handle.classList.add('is-dragging');
        document.body.classList.add('panel-resizing');
    });
    handle.addEventListener('pointermove', event => {
        if (handle.hasPointerCapture(event.pointerId)) setWidth(startWidth + event.clientX - startX);
    });
    const finish = event => {
        if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
        panel.classList.remove('is-resizing');
        handle.classList.remove('is-dragging');
        document.body.classList.remove('panel-resizing');
        setWidth(panel.getBoundingClientRect().width, true);
        window.getSelection()?.removeAllRanges();
    };
    handle.addEventListener('pointerup', finish);
    handle.addEventListener('pointercancel', finish);
    handle.addEventListener('keydown', event => {
        if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
        event.preventDefault();
        setWidth(panel.getBoundingClientRect().width + (event.key === 'ArrowRight' ? 20 : -20), true);
    });
    window.addEventListener('resize', () => {
        setWidth(preferredWidth);
    });
}

// One transient choice, independent of the two persisted desktop preferences.
function toggleMobileInfoPanel(open, panel = 'right-panel') {
    if (open) document.body.dataset.mobilePanel = panel;
    else delete document.body.dataset.mobilePanel;
    for (const button of document.querySelectorAll('#top-strip [aria-controls]')) {
        button.setAttribute('aria-expanded', String(open && button.getAttribute('aria-controls') === panel));
    }
}

function _infoTime(value) {
    if (!value) return '';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString(orchLocale(), {hour: '2-digit', minute: '2-digit', hour12: false});
}

let _infoChecklistTimer = null;

function _formatChecklistElapsed(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const rest = total % 60;
    return hours
        ? `${hours}:${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`
        : `${minutes}:${String(rest).padStart(2, '0')}`;
}

function _updateChecklistElapsed(panel) {
    if (!panel) return;
    const now = Date.now() / 1000;
    panel.querySelectorAll('[data-checklist-elapsed]').forEach(node => {
        const base = Number(node.dataset.actualSeconds) || 0;
        const activeSince = node.dataset.activeSince === undefined
            ? NaN : Number(node.dataset.activeSince);
        node.textContent = _formatChecklistElapsed(
            base + (Number.isFinite(activeSince) ? Math.max(0, now - activeSince) : 0),
        );
    });
}

function _checklistCardHtml(session) {
    const checklist = session.checklist;
    const name = escHtml(session.name || '');
    // Тот же бейдж модели, что в списке агентов справа: цвет из токена --model-*.
    const model = modelBadgeHtml(session.model || '');
    const state = Object.hasOwn(_STATUS_COLOR, session.status) ? session.status : 'stopped';
    const stateColor = statusColor(state);
    if (!checklist || !checklist.total) {
        return `<article class="info-worker-card"><div class="info-worker-head"><span style="color:${stateColor}">●</span><span class="info-worker-name">${name}</span><span class="info-worker-model">${model}</span></div><div class="text-[10px] text-slate-500 mt-1">${escHtml(T(session.status || 'idle'))} · ${T('No checklist yet')}</div></article>`;
    }
    const percent = Math.round(checklist.completed * 100 / checklist.total);
    const items = checklist.items.map(item => {
        const state = item.done ? 'done' : item.current ? 'current' : '';
        const label = item.done ? T('Done') : item.current ? T('Current step') : T('Remaining');
        const estimate = item.estimate_minutes == null
            ? T('No estimate')
            : `<span class="info-check-estimate" data-estimate-minutes="${Number(item.estimate_minutes)}">${T('Estimate')}: ${new Intl.NumberFormat(orchLocale(), {maximumFractionDigits: 1}).format(item.estimate_minutes)} ${T('min')}</span>`;
        const activeSince = Number.isFinite(Number(item.active_since)) && item.active_since != null
            ? ` data-active-since="${Number(item.active_since)}"` : '';
        const actual = item.actual_seconds == null
            ? '—'
            : `<span class="info-check-elapsed" data-checklist-elapsed data-actual-seconds="${Number(item.actual_seconds)}"${activeSince}>0:00</span>`;
        return `<div class="info-check-item ${state}"><span class="mark">${item.done ? '✓' : item.current ? '●' : '·'}</span><span>${escHtml(item.text)}<small>${label} · ${estimate} · ${T('Actual')}: ${actual}</small></span></div>`;
    }).join('');
    const reminder = checklist.reminded_at && session.status === 'running'
        ? `<div class="checklist-reminder"><strong>⏱ ${T('Reminder sent')} · ${escHtml(_infoTime(checklist.reminded_at))}</strong>${T('No checklist update for five minutes.')}</div>` : '';
    return `<article class="info-worker-card"><div class="info-worker-head"><span style="color:${stateColor}">●</span><span class="info-worker-name">${name}</span><span class="info-worker-model">${model}</span></div><div class="text-[9px] text-slate-500 mt-1">${escHtml(T(session.status || 'running'))}${checklist.updated_at ? ` · ${T('Updated')} ${escHtml(_infoTime(checklist.updated_at))}` : ''}</div><div class="info-check-progress"><div class="info-check-progress-head"><span>${T('Checklist')}</span><strong>${checklist.completed} ${T('of')} ${checklist.total}</strong></div><div class="info-check-track"><span style="width:${percent}%"></span></div>${checklist.current ? `<div class="info-check-current">${T('Current step')}: ${escHtml(checklist.current)}</div>` : ''}</div><div class="info-checklist">${items}</div>${reminder}</article>`;
}

function renderInfoPanel(data) {
    const panel = $('#info-panel');
    if (!panel) return;
    if (!data) {
        panel.innerHTML = `<div class="p-4 text-center text-slate-500">${T('Select a session')}</div>`;
        return;
    }
    const session = currentSessions.find(s => s.name === data.session?.name) || {name: data.session?.name || selectedAgent};
    let html = '';
    if (data.session?.is_orchestrator) {
        const workers = (data.children || []).filter(child => child.checklist?.total > 0);
        html += `<div class="info-panel-heading">${T('Workers this session')}</div>`;
        html += workers.length
            ? workers.map(child => _checklistCardHtml(child)).join('')
            : `<div class="p-3 text-center text-slate-500">${T('No worker checklists yet')}</div>`;
    } else {
        html += data.checklist?.total
            ? `<div class="info-panel-heading">${T('Task progress')}</div>${_checklistCardHtml({...data.session, ...session, checklist: data.checklist})}`
            : `<div class="p-3 text-center text-slate-500">${T('No worker checklists yet')}</div>`;
    }
    panel.innerHTML = html;
    _updateChecklistElapsed(panel);
    if (!_infoChecklistTimer) {
        _infoChecklistTimer = setInterval(() => _updateChecklistElapsed($('#info-panel')), 1000);
    }
}

async function loadInfoPanel() {
    if (!_infoTabActive || !selectedAgent || !currentScope) return;
    try {
        const data = await api(`/api/sessions/${encodeURIComponent(selectedAgent)}/info-panel?scope=${encodeURIComponent(currentScope)}`, {pollKey: 'info-panel'});
        if (selectedAgent === data.session?.name) renderInfoPanel(data);
    } catch (error) {
        const panel = $('#info-panel');
        if (panel && _infoTabActive) panel.innerHTML = `<div class="p-3 text-center text-slate-500">${T('Could not load information panel')}: ${escHtml(error.message)}</div>`;
    }
}

function switchLeftTab(tab) {
    const fileTree = document.getElementById('file-tree');
    const infoPanel = document.getElementById('info-panel');
    const tasksPanel = document.getElementById('tasks-panel');
    const jobsPanel = document.getElementById('jobs-panel');
    const projectsPanel = document.getElementById('projects-panel');
    document.querySelectorAll('.left-tab').forEach(btn => {
        const isActive = btn.dataset.leftTab === tab;
        btn.classList.toggle('text-white', isActive);
        btn.classList.toggle('border-indigo-500', isActive);
        btn.classList.toggle('text-slate-500', !isActive);
        btn.classList.toggle('border-transparent', !isActive);
    });
    if (projectsPanel) projectsPanel.classList.toggle('hidden', tab !== 'projects');
    if (infoPanel) infoPanel.classList.toggle('hidden', tab !== 'info');
    if (fileTree) fileTree.classList.toggle('hidden', tab !== 'files');
    if (tasksPanel) tasksPanel.classList.toggle('hidden', tab !== 'tasks');
    if (jobsPanel) jobsPanel.classList.toggle('hidden', tab !== 'jobs');
    _tasksTabActive = tab === 'tasks';
    _filesTabActive = tab === 'files';
    _jobsTabActive = tab === 'jobs';
    _infoTabActive = tab === 'info';
    if (_filesTabActive) initFilePanel();
    else _pollStop('files');
    if (_tasksTabActive) {
        _pollRegister('tasks', loadTasks, 5000);
        _pollWake('tasks');
    } else _pollStop('tasks');
    if (_jobsTabActive) {
        _pollRegister('jobs', loadJobs, 5000);
        _pollWake('jobs');
    } else _pollStop('jobs');
    if (_infoTabActive) {
        _pollRegister('info-panel', loadInfoPanel, 5000);
        _pollWake('info-panel');
    } else _pollStop('info-panel');
}

function openClientModal() {
    const modal = document.getElementById('client-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    _renderClientModal();
}
function closeClientModal() {
    const modal = document.getElementById('client-modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.classList.remove('flex');
}
async function _renderClientModal() {
    const body = document.getElementById('client-modal-body');
    if (!body) return;
    body.innerHTML = `<span class="text-slate-500">${T('Loading...')}</span>`;
    try {
        const data = await api('/api/models');
        _disabledProviders = data.disabled_providers || [];
        const models = data.models || [];
        const connected = data.proxy_connected;
        let html = `<div class="flex items-center justify-between p-2.5 bg-slate-800/60 rounded-xl border border-slate-700/40 mb-3">
            <div class="flex items-center gap-2">
                <span class="text-xs font-medium ${connected ? 'text-emerald-400' : 'text-red-400'}">${connected ? T('🟢 Connected') : T('🔴 Offline')}</span>
            </div>
            <button id="client-refresh-btn" onclick="_refreshModels(this)" class="text-[10px] px-2.5 py-1 bg-indigo-600/40 hover:bg-indigo-600/60 rounded-lg text-indigo-300 transition-colors">${T('🔄 Refresh')}</button>
        </div>`;
        if (!models.length) {
            html += `<div class="text-slate-500 italic py-6 text-center">${T('No models available.')}<br>${T('Models will appear after proxy connects.')}<br><span class="text-[10px] text-slate-600 mt-1 block">${T('Auto-retry every 60s')}</span></div>`;
        } else {
            html += `<div class="text-[10px] text-slate-500 mb-2 uppercase tracking-wider font-bold">${T('Models ({n})', {n: models.length})}</div>`;
            for (const m of models) {
                const ctx = m.context_length ? `${Math.round(m.context_length / 1000)}k` : '';
                const priceIn = m.price_input != null ? `${MODEL_COST_CURRENCY}${Number(m.price_input).toLocaleString(orchLocale(), {maximumFractionDigits: 20})}/M` : '';
                const priceOut = m.price_output != null ? `${MODEL_COST_CURRENCY}${Number(m.price_output).toLocaleString(orchLocale(), {maximumFractionDigits: 20})}/M` : '';
                html += `<div class="p-2.5 bg-slate-800/60 rounded-xl border border-slate-700/40 mb-2">
                    <div class="flex items-center justify-between">
                        <span class="font-medium text-slate-200 text-xs">${escHtml(m.name)}</span>
                        ${ctx ? `<span class="text-[10px] text-indigo-400 font-mono">${ctx}</span>` : ''}
                    </div>
                    <div class="text-[10px] text-slate-500 font-mono mt-0.5">${escHtml(m.id)}</div>
                    ${priceIn || priceOut ? `<div class="text-[10px] text-slate-400 mt-1">↓ ${priceIn} &nbsp; ↑ ${priceOut}</div>` : ''}
                </div>`;
            }
        }
        html += `<div class="mt-3 p-2.5 bg-slate-800/40 rounded-xl border border-slate-700/30">
            <div class="text-[10px] text-slate-500 uppercase tracking-wider font-bold mb-1">${T('Usage & Limits')}</div>
            <div class="text-[10px] text-slate-500 italic">${T('Available in proxy admin panel')}</div>
        </div>`;
        body.innerHTML = html;
    } catch (e) {
        body.innerHTML = `<span class="text-red-400 text-xs">${escHtml(e.message)}</span>`;
    }
}
async function _refreshModels(btn) {
    const origText = btn.textContent;
    btn.textContent = T('⏳ Loading...');
    btn.disabled = true;
    try {
        const result = await api('/api/models/refresh', { method: 'POST' });
        _modelsLoaded = false;
        await _renderClientModal();
        await loadModels();
    } catch {
        btn.textContent = T('❌ Failed');
        setTimeout(() => { btn.textContent = origText; btn.disabled = false; }, 2000);
    }
}

const STATUS_ORDER = ['in_progress', 'done', 'new', 'backlog', 'paid', 'cancelled'];
const STATUS_COLORS = {
    in_progress: 'bg-blue-400', done: 'bg-amber-400', new: 'bg-white',
    backlog: 'bg-slate-500', paid: 'bg-emerald-400', cancelled: 'bg-red-400',
};
const STATUS_LABELS = {
    in_progress: 'IN PROGRESS', done: 'DONE', new: 'NEW',
    backlog: 'BACKLOG', paid: 'PAID', cancelled: 'CANCELLED',
};
// These statuses are collapsed by default — they're historical/archive, not actionable
const COLLAPSED_DEFAULT = new Set(['backlog', 'paid', 'cancelled']);
let _taskCollapsed = {};

// Выбранные теги проектов. Пусто — задачи текущего scope, как было до V-576.
const _taskTagFilter = new Set();
let _taskCatalog = null;
let _taskCatalogScope = undefined;

// V-621: каталог теперь свой у каждого scope — чужие теги не должны попасть в чипы.
async function _taskProjectCatalog() {
    if (_taskCatalog && _taskCatalogScope === currentScope) return _taskCatalog;
    try {
        const payload = await api(`/api/tm/projects?scope=${encodeURIComponent(currentScope || '')}`);
        _taskCatalog = (payload.projects || []).filter(p => !p.archived);
    } catch (e) {
        _taskCatalog = [];
    }
    _taskCatalogScope = currentScope;
    return _taskCatalog;
}

async function _loadTasksNow() {
    const panel = document.getElementById('tasks-panel');
    if (!panel) return;
    try {
        const catalog = await _taskProjectCatalog();
        const tags = [..._taskTagFilter];
        const scopeParam = `scope=${encodeURIComponent(currentScope || '')}`;
        const query = tags.length
            ? `tags=${encodeURIComponent(tags.join(','))}&${scopeParam}`
            : scopeParam;
        const data = await api(`/api/tm/tasks?${query}`, {pollKey: 'tasks'});
        renderTasksPanel(panel, data, catalog);
    } catch (e) {
        panel.innerHTML = `<div class="p-2 text-slate-500">${T('Failed to load tasks')}</div>`;
    }
}

function toggleTaskTag(tag) {
    if (_taskTagFilter.has(tag)) _taskTagFilter.delete(tag);
    else _taskTagFilter.add(tag);
    loadTasks();
}

function loadTasks() {
    return _pollCoalesce('tasks-request', _loadTasksNow);
}

// === Sub-agents Modal (post-hoc telemetry + transcripts) ===
function _fmtTokens(n) {
    n = n || 0;
    if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
    if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
    return String(n);
}
function _fmtDuration(ms) {
    ms = ms || 0;
    if (ms < 1000) return ms + 'ms';
    const s = ms / 1000;
    if (s < 60) return s.toFixed(1) + 's';
    const m = Math.floor(s / 60);
    const rem = Math.round(s % 60);
    if (m < 60) return `${m}m ${rem}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
}

function openSubagentsModal() {
    if (!selectedAgent || !currentScope) return;
    const modal = document.getElementById('subagents-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    document.getElementById('subagents-modal-agent').textContent = selectedAgent;
    document.addEventListener('keydown', _subagentsEscHandler);
    _loadSubagents();
}
function closeSubagentsModal() {
    const modal = document.getElementById('subagents-modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    document.removeEventListener('keydown', _subagentsEscHandler);
}
function _subagentsEscHandler(e) { if (e.key === 'Escape') closeSubagentsModal(); }

async function _loadSubagents() {
    const body = document.getElementById('subagents-body');
    if (!body) return;
    body.innerHTML = `<div class="text-center text-slate-500 py-8">${T('Loading...')}</div>`;
    try {
        const sid = manager_session_id_for(selectedAgent);
        const data = await api(`/api/subagents/${encodeURIComponent(sid)}`);
        const subs = (data && data.subagents) || [];
        if (!subs.length) {
            body.innerHTML = `<div class="text-center text-slate-500 py-8 italic">${T('No SDK agents or background jobs yet.')}</div>`;
            return;
        }
        const byNewest = (a, b) => String(b.started_at || '').localeCompare(String(a.started_at || ''));
        const agents = subs.filter(s => s.kind !== 'background').sort(byNewest);
        const jobs = subs.filter(s => s.kind === 'background').sort(byNewest);
        const activeCount = subs.filter(s => s.status === 'running').length;

        const sections = [
            `<div class="mb-4 flex flex-wrap items-center gap-2 text-[10px] text-slate-400">
                <span class="rounded-full bg-purple-500/10 px-2 py-1 text-purple-300">${T('🤖 SDK agents: {count}', {count: agents.length})}</span>
                <span class="rounded-full bg-sky-500/10 px-2 py-1 text-sky-300">${T('⚙️ Background jobs: {count}', {count: jobs.length})}</span>
                ${activeCount ? `<span class="rounded-full bg-amber-500/10 px-2 py-1 text-amber-300">${T('⏳ Active: {count}', {count: activeCount})}</span>` : ''}
            </div>`,
        ];
        if (agents.length) {
            sections.push(`<section class="mb-5">
                <h3 class="mb-2 text-[10px] font-bold uppercase tracking-[0.16em] text-purple-300">${T('SDK agents')}</h3>
                ${agents.map((s, i) => _renderSubagentCard(s, i)).join('')}
            </section>`);
        }
        if (jobs.length) sections.push(_renderBackgroundJobs(jobs));
        body.innerHTML = sections.join('');

        // Wire transcript toggles
        body.querySelectorAll('.sa-transcript-btn').forEach(btn => {
            btn.addEventListener('click', () => _toggleTranscript(btn, sid));
        });
        body.querySelectorAll('.sa-summary-toggle').forEach(btn => {
            btn.addEventListener('click', () => {
                const full = btn.nextElementSibling;
                if (full) full.classList.toggle('hidden');
                btn.textContent = full && !full.classList.contains('hidden') ? T('▼ Collapse summary') : T('▶ Show summary');
            });
        });
    } catch (e) {
        body.innerHTML = `<div class="text-center text-red-400 py-8">${T('Error: {message}', {message: _escHtml(e.message)})}</div>`;
    }
}

// session_id lookup — orchData/agent items carry the DB session id
function manager_session_id_for(name) {
    const el = [...document.querySelectorAll('.agent-item')].find(el => {
        const nameEl = el.querySelector('.text-xs.font-medium');
        return nameEl && nameEl.textContent === name;
    });
    return (el && el.dataset.sessionId) || name;
}

// Short, readable card title: prefer description; else first meaningful slice of a
// (possibly huge multiline bash) command — stop at first ; << newline, cap length.
function _subagentTitle(s) {
    let t = (s.description || '').trim();
    if (!t) {
        const rawTool = s.last_tool_name || '';
        t = rawTool ? (typeof toolShortName === 'function' ? toolShortName(rawTool) : rawTool) : 'Sub-agent';
    }
    // If it's a long command dump, take up to the first structural boundary
    const boundary = t.search(/[;\n]|<</);
    if (boundary > 0 && boundary < 80) t = t.slice(0, boundary);
    t = t.replace(/\s+/g, ' ').trim();
    return t.length > 80 ? t.slice(0, 80) + '…' : t;
}

function _subagentStatus(s) {
    const statusMap = {
        completed: ['🟢', '#22c55e', T('completed')],
        failed: ['🔴', '#ef4444', T('failed')],
        running: ['⏳', '#eab308', T('running')],
        stopped: ['⏹️', '#94a3b8', T('stopped')],
    };
    return statusMap[s.status] || ['⚪', '#64748b', T(s.status) || '?'];
}

function _subagentDuration(s) {
    if (s.duration_ms) return _fmtDuration(s.duration_ms);
    if (s.status === 'running' && s.started_at) {
        const elapsed = Date.now() - new Date(s.started_at).getTime();
        if (Number.isFinite(elapsed) && elapsed >= 0) return _fmtDuration(elapsed);
    }
    return '';
}

function _meaningfulSummary(s) {
    const summary = String(s.summary || '').trim();
    if (!summary) return '';
    const normalize = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
    return normalize(summary) === normalize(s.description) ? '' : summary;
}

function _renderSubagentCard(s, idx) {
    const [icon, color, label] = _subagentStatus(s);
    const desc = _escHtml(_subagentTitle(s));
    const metrics = [];
    if (s.total_tokens) metrics.push(`🔢 ${_fmtTokens(s.total_tokens)}`);
    if (s.tool_uses) metrics.push(`🔧 ${s.tool_uses}`);
    const duration = _subagentDuration(s);
    if (duration) metrics.push(`⏱️ ${duration}`);
    if (s.last_tool_name) {
        const cleanTool = typeof toolShortName === 'function' ? toolShortName(s.last_tool_name) : s.last_tool_name;
        metrics.push(`⚙️ ${_escHtml(cleanTool)}`);
    }

    let summaryBlock = '';
    const summary = _meaningfulSummary(s);
    if (summary) {
        summaryBlock = `<div class="mt-2">
            <button class="sa-summary-toggle text-[10px] text-indigo-300 hover:text-indigo-200">${T('▶ Show summary')}</button>
            <div class="hidden mt-1 p-2 bg-slate-900/60 rounded-lg text-[11px] text-slate-300 whitespace-pre-wrap break-words">${_escHtml(summary)}</div>
        </div>`;
    }
    let fileBlock = '';
    if (s.output_file) {
        fileBlock = `<div class="mt-1 text-[10px] text-slate-500">📄 <span class="text-emerald-400 break-all">${_escHtml(s.output_file)}</span></div>`;
    }
    const agentId = s.transcript_id || '';
    const transcriptBtn = agentId
        ? `<button class="sa-transcript-btn text-[10px] px-2 py-1 bg-purple-600/30 hover:bg-purple-600/50 rounded-lg text-purple-200 transition-colors" data-agent-id="${_escHtml(agentId)}" data-idx="${idx}">${T('📜 Transcript')}</button>
           <div class="sa-transcript-panel hidden mt-2"></div>`
        : `<span class="text-[10px] text-slate-600 italic">${T('transcript not recorded yet')}</span>`;

    return `<div class="bg-slate-900/50 rounded-xl border border-slate-800 p-3 mb-3" style="border-left:3px solid ${color}">
        <div class="flex items-start justify-between gap-2 mb-2">
            <div class="flex-1 min-w-0">
                <div class="flex items-center gap-2 flex-wrap">
                    <span class="text-sm">🤖</span>
                    <span class="text-xs font-semibold text-white break-words">${desc}</span>
                    <span class="px-1.5 py-0.5 rounded text-[9px] font-semibold uppercase" style="background:rgba(167,139,250,0.15);color:#c4b5fd">${T('agent')}</span>
                </div>
            </div>
            <span class="text-[10px] font-mono shrink-0" style="color:${color}">${icon} ${label}</span>
        </div>
        ${metrics.length ? `<div class="flex items-center gap-3 flex-wrap text-[11px] text-slate-400">${metrics.map(m => `<span>${m}</span>`).join('')}</div>` : ''}
        ${fileBlock}
        ${summaryBlock}
        <div class="mt-2">${transcriptBtn}</div>
    </div>`;
}

function _renderBackgroundJob(s) {
    const [icon, color, label] = _subagentStatus(s);
    const duration = _subagentDuration(s);
    const summary = _meaningfulSummary(s);
    const details = summary
        ? `<div class="mt-1 text-[10px] text-slate-400">${_saCollapsible(summary, 180)}</div>`
        : '';
    const output = s.output_file
        ? `<div class="mt-1 text-[10px] text-emerald-400 break-all">📄 ${_escHtml(s.output_file)}</div>`
        : '';
    return `<div class="rounded-lg border border-slate-800/80 bg-slate-950/30 px-3 py-2" style="border-left:2px solid ${color}">
        <div class="flex items-start justify-between gap-3">
            <div class="min-w-0 flex-1">
                <div class="text-[11px] font-medium text-slate-200 break-words">${_escHtml(_subagentTitle(s))}</div>
                ${details}${output}
            </div>
            <div class="shrink-0 text-right">
                <div class="text-[10px] font-mono" style="color:${color}">${icon} ${label}</div>
                ${duration ? `<div class="mt-1 text-[10px] text-slate-500">⏱️ ${duration}</div>` : ''}
            </div>
        </div>
    </div>`;
}

function _renderBackgroundJobs(jobs) {
    const pinned = jobs.filter(s => s.status === 'running' || s.status === 'failed');
    const completed = jobs.filter(s => s.status !== 'running' && s.status !== 'failed');
    const recent = completed.slice(0, 12);
    const visibleIds = new Set([...pinned, ...recent].map(s => s.task_id));
    const visible = jobs.filter(s => visibleIds.has(s.task_id));
    const older = completed.slice(12);
    return `<section>
        <h3 class="mb-2 text-[10px] font-bold uppercase tracking-[0.16em] text-sky-300">${T('Background jobs')}</h3>
        <div class="space-y-2">${visible.map(_renderBackgroundJob).join('')}</div>
        ${older.length ? `<details class="mt-3 rounded-lg border border-slate-800/70 bg-slate-950/20 p-2">
            <summary class="cursor-pointer select-none text-[10px] text-slate-400 hover:text-slate-200">${T('Show older tasks ({count})', {count: older.length})}</summary>
            <div class="mt-2 space-y-2">${older.map(_renderBackgroundJob).join('')}</div>
        </details>` : ''}
    </section>`;
}

async function _toggleTranscript(btn, sid) {
    const panel = btn.parentElement.querySelector('.sa-transcript-panel');
    if (!panel) return;
    if (!panel.classList.contains('hidden')) {
        panel.classList.add('hidden');
        btn.textContent = T('📜 Transcript');
        return;
    }
    const agentId = btn.dataset.agentId;
    if (!agentId) { panel.innerHTML = `<div class="text-slate-500 italic text-[10px] p-2">${T('No transcript id')}</div>`; panel.classList.remove('hidden'); return; }
    panel.classList.remove('hidden');
    btn.textContent = T('📜 Hide transcript');
    if (panel.dataset.loaded === '1') return;  // cache — don't refetch
    panel.innerHTML = `<div class="text-slate-500 text-[10px] p-2">${T('Loading transcript...')}</div>`;
    try {
        const data = await api(`/api/subagent-transcript/${encodeURIComponent(sid)}/${encodeURIComponent(agentId)}?limit=200`);
        const msgs = (data && data.messages) || [];
        if (!msgs.length) {
            panel.innerHTML = `<div class="text-slate-500 italic text-[10px] p-2">${T('Transcript empty or unavailable.')}</div>`;
            return;
        }
        panel.innerHTML = `<div class="bg-slate-950/60 rounded-lg border border-slate-800 p-2 max-h-[300px] overflow-y-auto space-y-1.5">${msgs.map(_renderTranscriptMsg).join('')}</div>`;
        panel.dataset.loaded = '1';
    } catch (e) {
        panel.innerHTML = `<div class="text-red-400 text-[10px] p-2">${T('Error: {message}', {message: _escHtml(e.message)})}</div>`;
    }
}

// Collapsible block for long text (bash commands, prompts, result dumps).
// Short text shows inline; long text collapses behind a <details> toggle.
function _saCollapsible(text, threshold) {
    threshold = threshold || 200;
    const clean = _escHtml(text);
    if (text.length <= threshold) {
        return `<div class="text-slate-300 whitespace-pre-wrap break-words">${clean}</div>`;
    }
    const preview = _escHtml(text.slice(0, threshold));
    return `<details class="sa-details">
        <summary class="cursor-pointer text-slate-500 hover:text-slate-300 select-none">${preview}<span class="text-purple-400"> ${T('… show all ({count} chars)', {count: text.length})}</span></summary>
        <div class="text-slate-300 whitespace-pre-wrap break-words mt-1">${clean}</div>
    </details>`;
}

function _renderTranscriptMsg(m) {
    const role = m.type === 'user' ? 'user' : m.type === 'assistant' ? 'assistant' : m.type;
    const c = m.content;
    // A tool_use block naming Task/Agent means this line spawned a nested sub-agent
    const rows = [];
    const push = (label, labelColor, bodyHtml, nested) => {
        rows.push(`<div class="text-[10px] leading-relaxed ${nested ? 'ml-3 pl-2 border-l-2 border-purple-800/60' : ''}">
            <span style="color:${labelColor};font-weight:600">${label}</span>
            <div class="pl-2 border-l border-slate-800 mt-0.5">${bodyHtml}</div>
        </div>`);
    };

    if (typeof c === 'string') {
        if (!c.trim()) return '';
        push(role === 'user' ? T('🔧 tool result') : T('🤖 sub-agent'),
             role === 'user' ? '#38bdf8' : '#a78bfa', _saCollapsible(c));
    } else if (Array.isArray(c)) {
        for (const block of c) {
            if (!block || typeof block !== 'object') {
                const t = String(block); if (t.trim()) push('•', '#64748b', _saCollapsible(t));
                continue;
            }
            if (block.type === 'text') {
                if ((block.text || '').trim()) {
                    push(T('🤖 sub-agent'), '#a78bfa', _saCollapsible(block.text));
                }
            } else if (block.type === 'tool_use') {
                const rawName = block.name || 'tool';
                const norm = typeof normalizeToolCall === 'function'
                    ? normalizeToolCall(rawName, block.input || {})
                    : {name: rawName, input: block.input || {}, body: JSON.stringify(block.input || {})};
                const name = typeof toolShortName === 'function' ? toolShortName(norm.name) : norm.name;
                const isNested = /^(Task|Agent)$/i.test(name);
                const args = norm.body || JSON.stringify(norm.input || {});
                const bodyHtml = _saCollapsible(args, 120);
                const icon = isNested ? '🤖' : (typeof toolIcon === 'function' ? toolIcon(norm.name) : '🔧');
                push(`${icon} ${_escHtml(name)}`, isNested ? '#c4b5fd' : '#eab308', bodyHtml, isNested);
            } else if (block.type === 'tool_result') {
                const rc = block.content;
                const txt = typeof rc === 'string' ? rc : JSON.stringify(rc);
                push(T('📎 result'), '#64748b', _saCollapsible(txt, 200));
            } else {
                push('•', '#64748b', _saCollapsible(JSON.stringify(block), 200));
            }
        }
    } else if (c) {
        push('•', '#64748b', _saCollapsible(JSON.stringify(c)));
    }
    return rows.join('');
}

function _taskTagChipsHtml(catalog) {
    if (!catalog || !catalog.length) return '';
    const chips = catalog.map(project => {
        const on = _taskTagFilter.has(project.tag);
        return `<button type="button" class="task-tag-chip${on ? ' is-on' : ''}"
            onclick="toggleTaskTag('${escHtml(project.tag)}')"
            title="${escHtml(project.name)}">${escHtml(project.tag)}</button>`;
    }).join('');
    return `<div class="task-tag-filter">${chips}</div>`;
}

function renderTasksPanel(panel, data, catalog) {
    const tasks = data.tasks || [];
    const grouped = {};
    for (const t of tasks) { (grouped[t.status] ||= []).push(t); }

    let html = _taskTagChipsHtml(catalog);
    if (tasks.length === 0) {
        html += `<div class="p-4 text-center text-slate-600 italic">${T('No tasks yet')}</div>`;
        panel.innerHTML = html;
        return;
    }

    const _PRI_COLOR = {0:'#ef4444',1:'#f97316',2:'#eab308',3:'#22c55e'};
    for (const status of STATUS_ORDER) {
        const group = grouped[status];
        if (!group || group.length === 0) continue;
        const isCollapsed = _taskCollapsed[status] ?? COLLAPSED_DEFAULT.has(status);
        const dot = STATUS_COLORS[status] || 'bg-slate-400';
        const label = T(STATUS_LABELS[status] || status.toUpperCase());
        const arrow = isCollapsed ? '▸' : '▾';
        let suffix = '';
        if (status === 'done') {
            const debt = group.reduce((s, t) => s + (parseInt(t.debt) || 0), 0);
            if (debt > 0) suffix = ` → ${debt}k`;
        }
        html += '<div class="mt-1">';
        html += `<div class="px-2 py-1 flex items-center gap-1.5 cursor-pointer hover:bg-slate-800/30 rounded select-none" onclick="toggleTaskGroup('${status}')">`;
        html += `<span class="text-[10px]">${arrow}</span>`;
        html += `<span class="w-1.5 h-1.5 rounded-full ${dot} shrink-0"></span>`;
        html += `<span class="text-slate-400 font-bold flex-1">${label} (${group.length})</span>`;
        if (suffix) html += `<span class="text-amber-400 font-mono">${suffix}</span>`;
        html += '</div>';
        if (!isCollapsed) {
            for (const t of group) {
                const par = t.par;
                const priceInfo = t.price !== '0' ? t.price : '';
                const priColor = _PRI_COLOR[t.priority];
                html += `<div class="task-item flex items-center gap-1.5 px-2 py-0.5 hover:bg-slate-800/50 rounded cursor-pointer" style="position:relative" data-par="${par}" onclick="showTaskDetail('${par}')">`;
                if (priColor) html += `<span style="width:8px;height:8px;border-radius:50%;background:${priColor};flex-shrink:0"></span>`;
                html += `<span class="text-slate-600 font-mono shrink-0 text-right">${par}</span>`;
                if (t.source) html += `<span class="task-source" title="${T('Task number issued elsewhere')}">${escHtml(t.source)}</span>`;
                html += `<span class="truncate flex-1 ${t.status === 'paid' ? 'text-slate-500' : ''}">${escHtml(t.title)}</span>`;
                if (priceInfo) html += `<span class="text-amber-400/70 shrink-0 font-mono">${priceInfo}</span>`;
                html += `<span class="task-inject-btn" onclick="event.stopPropagation();injectTask('${par}')" title="${T('Insert #{par} into chat', {par})}">📩</span>`;
                html += '</div>';
            }
        }
        html += '</div>';
    }
    panel.innerHTML = html;
}

function toggleTaskGroup(status) {
    const current = _taskCollapsed[status] ?? COLLAPSED_DEFAULT.has(status);
    _taskCollapsed[status] = !current;
    loadTasks();
}

function injectTask(par) {
    const input = document.getElementById('chat-input');
    if (!input) return;
    const ref = `[#${par}]`;
    if (!input.value.includes(`#${par}`)) {
        input.value = (input.value ? input.value + ' ' : '') + ref;
        input.focus();
    }
}

async function showTaskDetail(par, projectSelector = '') {
    try {
        const selector = projectSelector
            ? `?project=${encodeURIComponent(projectSelector)}`
            : (currentScope ? `?scope=${encodeURIComponent(currentScope)}` : '');
        const t = await api(`/api/tm/tasks/${encodeURIComponent(par)}${selector}`);
        if (t.error) return;
        const modal = document.getElementById('prompt-modal');
        const nameEl = document.getElementById('prompt-modal-name');
        const bodyEl = document.getElementById('prompt-modal-body');
        if (!modal || !nameEl || !bodyEl) return;
        nameEl.textContent = '#' + t.par + ' ' + t.title;
        let html = '<div class="space-y-3">';
        html += _taskCardBodyHtml(t);
        const commits = t.commits || t.git_commits || [];
        if (commits.length > 0) {
            html += `<div class="border-t border-slate-800 pt-2"><div class="text-slate-500 text-[10px] mb-1">${T('COMMITS')}</div>`;
            for (const c of commits) {
                if (typeof c === 'string') { html += `<div class="text-xs font-mono">${escHtml(c.slice(0,60))}</div>`; continue; }
                const hash = (c.hash || '').slice(0, 7);
                const msg = (c.message || '').length > 50 ? c.message.slice(0, 50) + '…' : (c.message || '');
                const date = (c.date || '').slice(0, 10);
                const ins = c.insertions || 0; const del = c.deletions || 0; const files = c.files || 0;
                html += `<div style="display:flex;align-items:center;gap:6px;font-size:11px;line-height:1.6"><span style="color:var(--accent-violet);font-family:monospace;flex-shrink:0">${escHtml(hash)}</span><span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink)">${escHtml(msg)}</span><span style="color:var(--ink-dim);flex-shrink:0">${escHtml(date)}</span><span style="flex-shrink:0"><span style="color:var(--ok)">+${ins}</span>/<span style="color:var(--danger)">-${del}</span></span><span style="color:var(--ink-dim);flex-shrink:0">${files}f</span></div>`;
            }
            html += '</div>';
        }
        const sys = [];
        if (t.sync_revision) sys.push(`sync rev: ${t.sync_revision}`);
        if (t.worker_session_id) sys.push(`worker: ${t.worker_session_id}`);
        if (sys.length > 0) {
            html += `<div class="border-t border-slate-800 pt-2"><div class="text-slate-500 text-[10px] mb-1">${T('SYSTEM')}</div>`;
            html += `<div class="text-[10px] text-slate-600 font-mono">${sys.join(' · ')}</div></div>`;
        }
        html += '</div>';
        bodyEl.innerHTML = html;
        modal.classList.remove('hidden');
        modal.classList.add('flex');
    } catch (e) { console.error('Task detail error:', e); }
}

// === Jobs Panel ===
const _JOB_ICONS = { timer: '⏰', cron: '🔁', cron_command: '🔎', idle: '💤', file: '📄', command: '🖥️', ssh: '🔗', run: '▶️', merge: '🔀' };
const _JOB_STATUS = { active: '🟢', triggered: '✅', expired: '⏰', cancelled: '❌', failed: '❌' };

async function _loadJobsNow() {
    const panel = document.getElementById('jobs-panel');
    if (!panel) return;
    try {
        const scope = currentScope || '';
        const jobs = await api(`/api/bg/jobs?scope=${encodeURIComponent(scope)}`, {pollKey: 'jobs'});
        renderJobsPanel(panel, Array.isArray(jobs) ? jobs : (jobs.jobs || []));
    } catch (e) {
        panel.innerHTML = `<div class="p-2 text-slate-500">${T('Failed to load jobs')}</div>`;
    }
}

function loadJobs() {
    return _pollCoalesce('jobs-request', _loadJobsNow);
}

// ── Profiles Manager (редактор реестра профилей Claude) ──

let _profilesDropdownOpen = false;

function initProfilesManager() {
    const btn = $('#profiles-btn');
    const dropdown = $('#profiles-dropdown');
    if (!btn || !dropdown) return;
    btn.addEventListener('click', (e) => {
        e.stopPropagation();
        _profilesDropdownOpen = !_profilesDropdownOpen;
        dropdown.classList.toggle('hidden', !_profilesDropdownOpen);
        if (_profilesDropdownOpen) loadProfilesList();
    });
    document.addEventListener('click', (e) => {
        if (_profilesDropdownOpen && !dropdown.contains(e.target) && e.target !== btn) {
            _profilesDropdownOpen = false;
            dropdown.classList.add('hidden');
        }
    });
    $('#profile-add-btn')?.addEventListener('click', async (e) => {
        e.stopPropagation();
        const name = $('#profile-new-name').value.trim();
        const config_dir = $('#profile-new-dir').value.trim();
        const errEl = $('#profile-error');
        errEl.classList.add('hidden');
        if (!name) { errEl.textContent = T('name required'); errEl.classList.remove('hidden'); return; }
        try {
            const res = await api('/api/profiles', { method: 'POST', body: JSON.stringify({ name, config_dir }) });
            $('#profile-new-name').value = '';
            $('#profile-new-dir').value = '';
            await loadProfilesList();
            // Мягкое предупреждение: профиль сохранён, но config_dir не существует.
            if (res && res.warning) {
                errEl.textContent = res.warning;
                errEl.classList.remove('hidden');
            }
        } catch (err) {
            errEl.textContent = err.message;
            errEl.classList.remove('hidden');
        }
    });
}

async function loadProfilesList() {
    try {
        const profiles = await api('/api/profiles');
        const list = $('#profiles-list');
        if (!list) return;
        list.innerHTML = '';
        if (!profiles.length) {
            list.innerHTML = `<div class="text-[10px] text-slate-500 text-center py-2">${T('No profiles.')}</div>`;
            return;
        }
        for (const p of profiles) {
            const el = document.createElement('div');
            el.className = 'flex items-center gap-2 px-2.5 py-2 rounded-lg bg-slate-800/50 border border-slate-700/50';
            const isPersonal = p.name === 'personal';
            el.innerHTML = `
                <div class="flex-1 min-w-0">
                    <div class="text-xs font-medium text-white truncate" data-i18n-skip>${escHtml(p.name)}</div>
                    <div class="text-[10px] text-slate-500 truncate">${escHtml(p.config_dir || T('process env'))}</div>
                </div>
                ${isPersonal ? '' : `<button class="profile-del-btn text-[10px] px-1.5 py-0.5 bg-slate-700 hover:bg-red-900/60 rounded text-slate-400 hover:text-red-400 shrink-0" data-name="${escHtml(p.name)}" title="${T('Delete')}">✕</button>`}
            `;
            list.appendChild(el);
        }
        list.querySelectorAll('.profile-del-btn').forEach(b => {
            b.addEventListener('click', async (e) => {
                e.stopPropagation();
                const errEl = $('#profile-error');
                errEl.classList.add('hidden');
                b.textContent = '⏳';
                try {
                    await api(`/api/profiles/${encodeURIComponent(b.dataset.name)}`, { method: 'DELETE' });
                    await loadProfilesList();
                } catch (err) {
                    b.textContent = '✕';
                    errEl.textContent = err.message;
                    errEl.classList.remove('hidden');
                }
            });
        });
    } catch (e) { console.warn('loadProfilesList failed:', e); }
}

// ── #366: model catalog screen ──────────────────────────────────────────────
let _CATALOG = [];

function openCatalogModal() {
  const modal = $('#catalog-modal');
  modal.classList.remove('hidden');
  modal.classList.add('flex');
  loadCatalog();
}

function closeCatalogModal() {
  const modal = $('#catalog-modal');
  modal.classList.add('hidden');
  modal.classList.remove('flex');
}

async function loadCatalog() {
  try {
    const data = await api('/api/models/catalog');
    _disabledProviders = data.disabled_providers || [];
    _CATALOG = data.catalog || [];
    renderCatalogList();
  } catch (e) { console.warn('catalog load failed:', e); }
}

async function refreshCatalog() {
  const btn = $('#catalog-refresh-btn');
  btn.disabled = true; btn.textContent = '…';
  try { await api('/api/models/catalog/refresh', { method: 'POST' }); } catch {}
  btn.disabled = false; btn.textContent = T('↻ refresh');
  await loadCatalog();
}

function _catalogMatches(m) {
  const q = ($('#catalog-search')?.value || '').trim().toLowerCase();
  if (q && !(`${m.id} ${m.name}`.toLowerCase().includes(q))) return false;
  if ($('#catalog-free')?.checked && !_catalogIsFree(m)) return false;
  if ($('#catalog-tools')?.checked && !m.supports_tools) return false;
  if ($('#catalog-image')?.checked && !(m.input_modalities || []).includes('image')) return false;
  return true;
}

function _fmtPrice(p) { return p == null ? '—' : (p === 0 ? T('free') : `${Number(p).toLocaleString(orchLocale(), {maximumFractionDigits: 20})}/M`); }
function _catalogIsFree(m) {
  return typeof m.is_free === 'boolean' ? m.is_free : String(m.id || '').endsWith(':free');
}
function _catalogHarnessEligible(m) {
  if (m.runtime !== 'harness') return true;
  if (typeof m.harness_eligible === 'boolean') return m.harness_eligible;
  return _catalogIsFree(m) && !!m.supports_tools;
}
function _catalogAvailable(m) { return m.available !== false; }

function _catalogToggle(flag, m) {
  const label = document.createElement('label');
  label.className = 'text-[10px] text-slate-400 flex items-center gap-1 cursor-pointer';
  const box = document.createElement('input');
  box.type = 'checkbox';
  box.setAttribute('data-flag', flag);
  box.dataset.id = m.id;
  box.checked = !!m.flags[flag];
  if (m.provider_disabled || (m.runtime === 'harness' && (!_catalogHarnessEligible(m) || !_catalogAvailable(m)))) {
    box.disabled = true;
    label.classList.add('opacity-40', 'cursor-not-allowed');
    label.title = m.provider_disabled ? 'Провайдер заблокирован локально' : _catalogAvailable(m)
      ? T('Harness allows only exact :free routes with tool calling')
      : T('Route no longer available on OpenRouter');
  }
  label.appendChild(box);
  label.appendChild(document.createTextNode(flag === 'dashboard' ? T('dashboard') : T('agents')));
  return label;
}

function _catalogRow(m) {
  const row = document.createElement('div');
  row.className = 'flex items-center gap-2 px-2 py-1 rounded-lg hover:bg-slate-800/60';
  const info = document.createElement('div');
  info.className = 'flex-1 min-w-0';
  const nameEl = document.createElement('div');
  nameEl.className = 'text-slate-300 truncate';
  nameEl.textContent = m.name;
  nameEl.dataset.i18nSkip = '1';  // название модели приходит от провайдера
  const metaEl = document.createElement('div');
  metaEl.className = 'text-[10px] text-slate-500 truncate';
  const admission = m.runtime === 'harness' && (!_catalogHarnessEligible(m) || !_catalogAvailable(m)) ? ` · ${T('blocked')}` : '';
  const idEl = document.createElement('span');
  idEl.dataset.i18nSkip = '1';  // идентификатор модели у провайдера — не надпись
  idEl.textContent = m.id;
  metaEl.append(idEl, document.createTextNode(
    ` · ${Math.round(m.context_length / 1000)}k · `
    + `${_fmtPrice(m.price_prompt)} ${T('in')} / ${_fmtPrice(m.price_completion)} ${T('out')} · ${m.runtime}${admission}`,
  ));
  info.append(nameEl, metaEl);
  row.append(info, _catalogToggle('dashboard', m), _catalogToggle('agents', m));
  return row;
}

function renderCatalogList() {
  const list = $('#catalog-list');
  list.innerHTML = '';
  const providers = document.createElement('div');
  providers.className = 'flex flex-wrap gap-2 px-2 py-2 mb-2';
  for (const [key, name] of [
    ['claude', 'Claude'], ['codex', 'Codex'], ['grok', 'Grok'],
    ['harness', 'OpenRouter (Harness)'], ['hub', 'Hub'],
  ]) {
    const isBlocked = _disabledProviders.includes(key);
    const pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'text-xs px-3 py-1 rounded-full border '
      + (isBlocked ? 'border-red-700 text-red-400' : 'border-emerald-700 text-emerald-400');
    pill.textContent = `${name} · ${isBlocked ? 'заблокирован локально' : 'включён'}`;
    pill.setAttribute('aria-pressed', String(!isBlocked));
    pill.onclick = async () => {
      pill.disabled = true;
      try {
        const result = await api('/api/models/catalog/flags', {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider: key, disabled: !isBlocked }),
        });
        _disabledProviders = result.disabled_providers || [];
        await Promise.all([loadModels(), fetchUsage(), loadCatalog()]);
      } catch (err) {
        console.warn('provider toggle failed:', err);
      } finally {
        renderCatalogList();
      }
    };
    providers.appendChild(pill);
  }
  list.appendChild(providers);
  const matches = _CATALOG.filter(_catalogMatches);
  for (const m of matches) list.appendChild(_catalogRow(m));
  if (!matches.length) {
    const empty = document.createElement('div');
    empty.className = 'text-slate-500 text-center py-6';
    empty.textContent = T('Nothing found');
    list.appendChild(empty);
  }
}

document.addEventListener('change', async (e) => {
  const t = e.target;
  if (t instanceof HTMLInputElement && t.dataset.flag && t.dataset.id) {
    try {
      await api('/api/models/catalog/flags', { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: t.dataset.id, [t.dataset.flag]: t.checked }) });
      const m = _CATALOG.find((x) => x.id === t.dataset.id);
      if (m) m.flags[t.dataset.flag] = t.checked;
    } catch (err) { t.checked = !t.checked; console.warn('flag set failed:', err); }
    return;
  }
  if (['catalog-free', 'catalog-tools', 'catalog-image'].includes(e.target.id)) renderCatalogList();
});

document.addEventListener('input', (e) => {
  if (e.target.id === 'catalog-search') renderCatalogList();
});
