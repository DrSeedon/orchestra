// === Chat ===
// Auto-inject dedicated T3-style chat collapse stylesheet once when not already in <head>.
(function _ensureChatT3Stylesheet() {
    if (typeof document === 'undefined' || !document.head || typeof document.querySelector !== 'function') return;
    if (document.querySelector('link[href*="/static/css/chat-t3.css"]')) return;
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = '/static/css/chat-t3.css';
    document.head.appendChild(link);
})();

// Only after-turn sends retain the submitted text in the composer until acceptance.
let _chatAfterTurnDraft = null;

// === Telegram-style offline upload & pending send queues (#V-1470) ===
const _OFFLINE_RETRY_BACKOFF_MS = [1500, 3000, 6000, 12000, 20000];
const _uploadItems = [];
const _pendingSendQueue = [];
let _uploadItemSeq = 0;
let _pendingSendSeq = 0;

function _offlineBackoffDelay(attempt) {
    const idx = Math.max(0, Math.min(_OFFLINE_RETRY_BACKOFF_MS.length - 1, Number(attempt) || 0));
    return _OFFLINE_RETRY_BACKOFF_MS[idx];
}

function _isBrowserOffline() {
    return typeof navigator !== 'undefined' && navigator.onLine === false;
}

function _isTransientUploadError(error) {
    if (!error) return true;
    const status = Number(error.status);
    if (Number.isFinite(status) && status > 0) {
        return status === 408 || status === 429 || (status >= 500 && status <= 599);
    }
    if (_isBrowserOffline()) return true;
    if (error.transient === true) return true;
    const name = String(error.name || '');
    const msg = String(error.message || '').toLowerCase();
    return name === 'TypeError'
        || name === 'TimeoutError'
        || msg.includes('network error')
        || msg.includes('failed to fetch')
        || msg.includes('timed out')
        || msg.includes('offline');
}

function _isTransientSendError(error) {
    if (_isBrowserOffline()) return true;
    if (!error) return false;
    if (error.name === 'RestartPendingError') return true;
    const status = Number(error.status);
    if (Number.isFinite(status) && status > 0) {
        return status === 502 || status === 503 || status === 504;
    }
    const name = String(error.name || '');
    const msg = String(error.message || '').toLowerCase();
    return name === 'TypeError'
        || msg.includes('failed to fetch')
        || msg.includes('networkerror')
        || msg.includes('network error');
}

// No HTTP status means the server may have accepted the message before its reply was lost.
function _isUnconfirmedSendError(error) {
    return !Number(error?.status) && ['TimeoutError', 'TypeError'].includes(error?.name);
}

function _composeQueuedMessage(text, paths) {
    const cleanText = String(text || '').trim();
    const extraPaths = [...new Set(paths || [])].filter(p => p && !cleanText.includes(p));
    if (!extraPaths.length) return cleanText;
    if (!cleanText) return extraPaths.join('\n');
    return `${cleanText}\n${extraPaths.join('\n')}`;
}

function _activeComposerUploadsFor(scope, agent) {
    const s = scope || '';
    const a = agent || '';
    return _uploadItems.filter(item =>
        !item.cancelled
        && !item.claimedBySendId
        && item.scope === s
        && item.agent === a
        && item.status !== 'error',
    );
}

function _hasQueuedSendsForSession(scope, agent) {
    const s = scope || '';
    const a = agent || '';
    return _pendingSendQueue.some(q => !q.cancelled && !q.reconciled && !q.sent && q.status !== 'unconfirmed'
        && q.scope === s && q.agent === a);
}

function _appendUploadedPathToDraft(scope, agent, path, url) {
    if (!agent || !path) return;
    try {
        const key = typeof _draftStorageKey === 'function' ? _draftStorageKey(scope, agent) : '';
        const store = typeof _readDraftStore === 'function' ? _readDraftStore() : {};
        const ownsCachedDraft = typeof _draftScopeByAgent === 'undefined' || _draftScopeByAgent.get(agent) === scope;
        const prev = (key && store[key]) || (ownsCachedDraft && drafts[agent]) || {text: '', images: []};
        const prevText = String(prev.text || '');
        const nextText = prevText.includes(path)
            ? prevText
            : (prevText.trim() ? `${prevText.trimEnd()}\n${path} ` : `${path} `);
        const nextImages = Array.isArray(prev.images) ? [...prev.images] : [];
        if (url && !nextImages.includes(url)) nextImages.push(url);
        const entry = {text: nextText, images: nextImages};
        if (ownsCachedDraft) drafts[agent] = entry;
        if (typeof _setStoredDraft === 'function') _setStoredDraft(scope, agent, entry);
    } catch {}
}

function _releasePendingSendResources(item) {
    if (!item) return;
    if (item.retryTimer) {
        clearTimeout(item.retryTimer);
        item.retryTimer = null;
    }
    for (const att of item.attachments || []) {
        if (att.retryTimer) {
            clearTimeout(att.retryTimer);
            att.retryTimer = null;
        }
        if (att.xhr && !att.path) {
            try { att.xhr.abort(); } catch {}
            att.xhr = null;
        }
        att.card?.revokeObjectUrl?.();
        _removeUploadItem(att);
    }
}

function _finalizeAndRemovePendingSend(item) {
    if (!item) return;
    item.reconciled = true;
    if (item.node && item.node.parentNode) {
        item.node.remove();
    }
    item.node = null;
    _releasePendingSendResources(item);
    const idx = _pendingSendQueue.indexOf(item);
    if (idx !== -1) _pendingSendQueue.splice(idx, 1);
}

function _cancelPendingSend(clientMsgId) {
    const item = _pendingSendQueue.find(q => q.id === clientMsgId);
    if (!item || item.sent) return;
    item.cancelled = true;
    item.status = 'cancelled';
    for (const att of item.attachments || []) {
        att.cancelled = true;
        att.status = 'cancelled';
        if (att.retryTimer) {
            clearTimeout(att.retryTimer);
            att.retryTimer = null;
        }
        if (att.xhr) {
            try { att.xhr.abort(); } catch {}
            att.xhr = null;
        }
        att._resolveSettled?.(null);
    }
    _finalizeAndRemovePendingSend(item);
    _processPendingSendQueue(item.scope, item.agent);
}

function _retryPendingSend(clientMsgId) {
    const item = _pendingSendQueue.find(q => q.id === clientMsgId);
    if (!item || item.cancelled || item.sent || item.sending) return;
    if (item.attachments.some(att => !att.cancelled && att.tooLarge)) return;
    item.attempt = 0;
    item.errorMessage = '';
    if (item.status === 'unconfirmed') item.status = 'waiting_network';
    if (item.retryTimer) {
        clearTimeout(item.retryTimer);
        item.retryTimer = null;
    }
    for (const att of item.attachments || []) {
        if (att.cancelled || att.status === 'uploaded') continue;
        att.attempt = 0;
        att.errorMessage = '';
        if (att.retryTimer) {
            clearTimeout(att.retryTimer);
            att.retryTimer = null;
        }
        if (att.status === 'waiting_network' || att.status === 'error') {
            _startUploadAttempt(att);
        }
    }
    _processPendingSendQueue(item.scope, item.agent);
}

function _pendingBadgeText(item) {
    if (item.status === 'sending') return T('⏳ Sending…');
    if (item.status === 'uploading') return T('⏳ Uploading…');
    if (item.status === 'sent') return T('✅ Sent');
    if (item.status === 'error') return T('Send failed: {message}', {message: item.errorMessage || T('unknown error')});
    if (item.status === 'unconfirmed') return T('Acceptance unconfirmed');
    if (item.unconfirmed && !_isBrowserOffline()) return T('Acceptance unconfirmed · retrying');
    return T('⏳ Waiting for network');
}

function _buildPendingSendBubble(item) {
    const el = document.createElement('div');
    el.className = 'chat-user chat-pending-queued ml-16 px-3 py-2 rounded-lg text-sm break-words';
    el.dataset.clientMsgId = item.id;
    el.dataset.chatAnswer = '1';
    el.dataset.pendingStatus = item.status;

    const textEl = document.createElement('div');
    textEl.className = 'chat-pending-text';
    if (item.text) textEl.textContent = item.text;
    else textEl.hidden = true;
    el.appendChild(textEl);

    const attWrap = document.createElement('div');
    attWrap.className = 'chat-pending-attachments';
    el.appendChild(attWrap);

    const footer = document.createElement('div');
    footer.className = 'chat-pending-footer';

    const badge = document.createElement('span');
    badge.className = 'chat-pending-badge';
    badge.textContent = _pendingBadgeText(item);

    const retryBtn = document.createElement('button');
    retryBtn.type = 'button';
    retryBtn.className = 'chat-pending-retry';
    retryBtn.textContent = '↻';
    retryBtn.title = T('Retry sending');
    retryBtn.setAttribute('aria-label', T('Retry sending'));
    retryBtn.addEventListener('click', () => _retryPendingSend(item.id));

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'chat-pending-cancel';
    cancelBtn.textContent = '×';
    cancelBtn.title = T('Cancel queued message');
    cancelBtn.setAttribute('aria-label', T('Cancel queued message'));
    cancelBtn.addEventListener('click', () => _cancelPendingSend(item.id));

    footer.append(badge, retryBtn, cancelBtn);
    el.appendChild(footer);
    item.node = el;
    _updatePendingSendBubble(item);
    return el;
}

function _updatePendingSendBubble(item) {
    if (!item || !item.node) return;
    const el = item.node;
    el.dataset.pendingStatus = item.status;

    const attWrap = el.querySelector('.chat-pending-attachments');
    if (attWrap) {
        attWrap.replaceChildren();
        for (const att of item.attachments || []) {
            if (att.cancelled) continue;
            let attachment;
            if (att.isImage && (att.objectUrl || att.url)) {
                const thumb = document.createElement('div');
                thumb.className = 'chat-pending-thumb';
                thumb.dataset.uploadId = att.id;
                const img = document.createElement('img');
                img.src = _imageCardUrl(att.url || att.objectUrl);
                img.alt = att.filename;
                if (att.url) {
                    img.style.cursor = 'pointer';
                    img.addEventListener('click', () => _openAttachmentImage(att.url, att.path, img));
                }
                thumb.appendChild(img);
                if (att.status !== 'uploaded') {
                    const st = document.createElement('span');
                    st.className = 'chat-pending-thumb-state';
                    st.textContent = att.status === 'waiting_network'
                        ? T('⏳ Waiting for network')
                        : att.status === 'error'
                            ? T('Error')
                            : (att.progress > 1 ? `${Math.round(att.progress)}%` : T('⏳ Uploading…'));
                    thumb.appendChild(st);
                }
                attachment = thumb;
            } else {
                const chip = document.createElement('div');
                chip.className = 'chat-pending-file';
                chip.dataset.uploadId = att.id;
                const ic = document.createElement('span');
                ic.textContent = _uploadFileIcon(att.filename);
                const nm = document.createElement('span');
                nm.className = 'chat-pending-file-name';
                nm.textContent = att.filename;
                chip.append(ic, nm);
                attachment = chip;
            }
            if (att.batch && att.status === 'error') {
                // A failed file must not strand the other files in a claimed batch.
                if (attachment.classList.contains('chat-pending-thumb')) {
                    const group = document.createElement('div');
                    group.className = 'chat-pending-file';
                    group.appendChild(attachment);
                    attachment = group;
                }
                const remove = document.createElement('button');
                remove.type = 'button';
                remove.className = 'chat-pending-cancel';
                remove.textContent = '×';
                remove.title = `${T('Cancel upload')}: ${att.filename}`;
                remove.setAttribute('aria-label', remove.title);
                remove.addEventListener('click', () => {
                    att.cancelled = true;
                    att.status = 'cancelled';
                    if (typeof att.card === 'function') att.card();
                    _onQueuedAttachmentChanged(item.id);
                });
                attachment.appendChild(remove);
            }
            attWrap.appendChild(attachment);
        }
    }

    const badge = el.querySelector('.chat-pending-badge');
    if (badge) {
        badge.textContent = _pendingBadgeText(item);
        badge.title = item.status === 'unconfirmed'
            ? T('No reply arrived in time. The message may already be accepted. Check the chat before sending it again.') : '';
    }
    const retryBtn = el.querySelector('.chat-pending-retry');
    if (retryBtn) retryBtn.hidden = item.attachments.some(att => !att.cancelled && att.tooLarge)
        || !['waiting_network', 'error', 'unconfirmed'].includes(item.status);
    const cancelBtn = el.querySelector('.chat-pending-footer .chat-pending-cancel');
    if (cancelBtn) cancelBtn.hidden = item.sent || item.sending;
}

function _mountPendingSendBubble(item) {
    if (!item || item.cancelled || item.reconciled) return;
    if (item.scope !== (currentScope || '') || item.agent !== (selectedAgent || '')) return;
    const chat = $('#chat');
    if (!chat) return;
    const wasAtBottom = _chatIsCurrentlyAtBottom(chat);
    const el = item.node || _buildPendingSendBubble(item);
    if (el.parentNode !== chat) {
        _sealLiveStreamForChronologicalEntry(chat);
        chat.appendChild(el);
    } else {
        _updatePendingSendBubble(item);
    }
    if (wasAtBottom) {
        chat.scrollTop = chat.scrollHeight;
    } else if (typeof _markChatHasNewBelow === 'function') {
        _markChatHasNewBelow();
    }
}

function _enqueuePendingSend({scope, agent, afterTurn = false, text = '', attachments = [], initialStatus = ''}) {
    const id = `qmsg-${Date.now()}-${++_pendingSendSeq}`;
    const attList = [...attachments];
    for (const att of attList) {
        att.claimedBySendId = id;
        att.card?.detachFromComposer?.();
    }
    const anyWaiting = attList.some(a => a.status === 'waiting_network');
    const anyActive = attList.some(a => a.status === 'preparing' || a.status === 'uploading');
    const computedStatus = initialStatus
        || ((anyWaiting || _isBrowserOffline()) ? 'waiting_network'
            : anyActive ? 'uploading' : 'waiting_network');
    const item = {
        id,
        scope: scope || '',
        agent: agent || '',
        afterTurn: Boolean(afterTurn),
        text: String(text || '').trim(),
        attachments: attList,
        status: computedStatus,
        sending: false,
        sent: false,
        reconciled: false,
        cancelled: false,
        finalMessage: '',
        unconfirmed: false,
        afterLogId: 0,
        attempt: 0,
        retryTimer: null,
        errorMessage: '',
        createdAt: Date.now(),
        sentAt: 0,
        node: null,
    };
    _pendingSendQueue.push(item);
    _mountPendingSendBubble(item);
    return item;
}

function _onQueuedAttachmentChanged(sendId) {
    if (!sendId) return;
    const item = _pendingSendQueue.find(q => q.id === sendId);
    if (!item || item.cancelled || item.reconciled) return;
    const active = item.attachments.filter(a => !a.cancelled);
    const errAtt = active.find(a => a.status === 'error');
    if (errAtt) {
        item.status = 'error';
        item.errorMessage = errAtt.errorMessage || T('unknown error');
        _updatePendingSendBubble(item);
        return;
    }
    const waiting = active.some(a => a.status === 'waiting_network');
    const uploading = active.some(a => a.status === 'preparing' || a.status === 'uploading');
    if (waiting) {
        item.status = 'waiting_network';
        _updatePendingSendBubble(item);
        return;
    }
    if (uploading) {
        item.status = 'uploading';
        _updatePendingSendBubble(item);
        return;
    }
    _updatePendingSendBubble(item);
    _processPendingSendQueue(item.scope, item.agent);
}

function _schedulePendingSendRetry(item) {
    if (!item || item.cancelled || item.sent || item.sending) return;
    if (item.retryTimer) clearTimeout(item.retryTimer);
    const delay = _offlineBackoffDelay(item.attempt);
    item.attempt += 1;
    item.retryTimer = setTimeout(() => {
        item.retryTimer = null;
        if (!item.cancelled && !item.sent && !item.sending) {
            _processPendingSendQueue(item.scope, item.agent);
        }
    }, delay);
}

// An unconfirmed send may be in the log already. Only a newer row with exactly this
// text settles it: an older identical message proves nothing.
function _confirmsPendingSend(item, row) {
    if (!item.unconfirmed || (row.origin && !['user', 'unknown'].includes(row.origin))
        || !(Number(row.id) > item.afterLogId)) return false;
    const text = String(row.display_content ?? row.content ?? '');
    return text === item.finalMessage || text.endsWith(`] ${item.finalMessage}`);
}

// Infinity when unknown: keeping a delivered message visible is safer than hiding a lost one.
function _lastSeenLogId(scope, agent) {
    if (scope === (currentScope || '') && agent === selectedAgent
        && typeof _chatSnapshotReady !== 'undefined' && _chatSnapshotReady) return chatLogs[agent]?.lastId || 0;
    const orch = typeof orchData !== 'undefined' && orchData.find(o => o.scope === scope && o.name === agent);
    return orch?.last_log_id ?? Infinity;
}

function _markSendUnconfirmed(item, afterLogId) {
    if (!item.unconfirmed) item.afterLogId = afterLogId;  // the first attempt may be the accepted one
    item.unconfirmed = true;
    if (item.scope !== (currentScope || '') || item.agent !== (selectedAgent || '')) return;
    const rows = $('#chat')?._snapshot?.rows || [];
    if (rows.some(row => row.type === 'user_message' && _confirmsPendingSend(item, row))) _finalizeAndRemovePendingSend(item);
}

async function _dispatchQueuedSendItem(item) {
    const afterLogId = _lastSeenLogId(item.scope, item.agent);
    try {
        window.OrchestraOwnerActivity?.noteActivity('dashboard_send', {immediate: true});
        const result = await api(`/api/sessions/${encodeURIComponent(item.agent)}/send`, {
            method: 'POST',
            body: JSON.stringify({
                message: item.finalMessage,
                scope: item.scope,
                channel: 'dashboard',
                after_turn: item.afterTurn,
            }),
        });
        item.sending = false;
        item.sent = true;
        item.sentAt = Date.now();
        item.status = 'sent';
        if (item.reconciled || item.cancelled || result?.queued) {
            _finalizeAndRemovePendingSend(item);
        } else {
            _updatePendingSendBubble(item);
            if (item.scope === (currentScope || '') && item.agent === (selectedAgent || '') && !item.afterTurn) {
                showWaitingIndicator();
            }
        }
        _processPendingSendQueue(item.scope, item.agent);
    } catch (error) {
        item.sending = false;
        if (item.cancelled || item.reconciled) {
            _finalizeAndRemovePendingSend(item);
            return;
        }
        if (_isUnconfirmedSendError(error)) {
            _markSendUnconfirmed(item, afterLogId);
            if (item.reconciled) {
                _processPendingSendQueue(item.scope, item.agent);
                return;
            }
        }
        if (error?.name === 'TimeoutError' && !_isBrowserOffline()) {
            item.status = 'unconfirmed';
            _updatePendingSendBubble(item);
            _processPendingSendQueue(item.scope, item.agent);
        } else if (_isTransientSendError(error)) {
            item.status = 'waiting_network';
            _updatePendingSendBubble(item);
            if (!_isBrowserOffline()) {
                _schedulePendingSendRetry(item);
            }
        } else {
            item.status = 'error';
            item.errorMessage = error?.message || String(error || 'error');
            _updatePendingSendBubble(item);
        }
    }
}

function _processPendingSendQueue(targetScope = null, targetAgent = null) {
    const pairs = new Map();
    for (const item of _pendingSendQueue) {
        // Resending an unconfirmed message could duplicate it. That is the user's decision.
        if (item.cancelled || item.reconciled || item.sent || item.status === 'unconfirmed') continue;
        if (targetScope !== null && item.scope !== (targetScope || '')) continue;
        if (targetAgent !== null && item.agent !== (targetAgent || '')) continue;
        const key = `${item.scope}\u0000${item.agent}`;
        if (!pairs.has(key)) pairs.set(key, item);
    }
    for (const item of pairs.values()) {
        if (item.sending || item.sent || item.cancelled) continue;
        const active = item.attachments.filter(a => !a.cancelled);
        const errAtt = active.find(a => a.status === 'error');
        if (errAtt) {
            item.status = 'error';
            item.errorMessage = errAtt.errorMessage || T('unknown error');
            _updatePendingSendBubble(item);
            continue;
        }
        const pendingAtt = active.filter(a => a.status !== 'uploaded');
        if (pendingAtt.length > 0) {
            item.status = pendingAtt.some(a => a.status === 'waiting_network') || _isBrowserOffline()
                ? 'waiting_network'
                : 'uploading';
            _updatePendingSendBubble(item);
            continue;
        }
        if (_isBrowserOffline()) {
            item.status = 'waiting_network';
            _updatePendingSendBubble(item);
            continue;
        }
        const paths = active.map(a => a.path).filter(Boolean);
        const finalMessage = _composeQueuedMessage(item.text, paths);
        if (!finalMessage) {
            _finalizeAndRemovePendingSend(item);
            continue;
        }
        // Synchronous in-flight lock: reconnect + online + backoff can never double-send.
        item.sending = true;
        item.status = 'sending';
        item.finalMessage = finalMessage;
        if (item.retryTimer) {
            clearTimeout(item.retryTimer);
            item.retryTimer = null;
        }
        _updatePendingSendBubble(item);
        void _dispatchQueuedSendItem(item);
    }
}

const _KESHA_LEGACY_REPLY_HINT_RE = /\[Инструкция ответа Кеше:[^\]]*\]$/;

function _isKeshaIncomingMessage(origin, detail, senders, displayContent, dashboardMessage) {
    const subtype = detail && typeof detail === 'object' && typeof detail.subtype === 'string'
        ? detail.subtype
        : '';
    const normalizedSenders = Array.isArray(senders)
        ? senders.map(sender => String(sender || '').trim()).filter(Boolean)
        : [];
    if (origin === 'user') {
        if (subtype === 'kesha_handoff' || subtype === 'kesha_worker') return true;
        return normalizedSenders.length === 1 && normalizedSenders[0].toLowerCase() === 'kesha';
    }
    if (origin === 'unknown' && !dashboardMessage) {
        return _KESHA_LEGACY_REPLY_HINT_RE.test(String(displayContent || '').trimEnd());
    }
    return false;
}

function _isKeshaIncomingLogRow(row) {
    if (!row || row.type !== 'user_message') return false;
    const origin = typeof row.origin === 'string' ? row.origin : 'unknown';
    const detail = row.origin_detail && typeof row.origin_detail === 'object' && !Array.isArray(row.origin_detail)
        ? row.origin_detail
        : null;
    const senders = detail && Array.isArray(detail.senders)
        ? detail.senders.filter(sender => typeof sender === 'string' && sender.trim()).map(sender => sender.trim())
        : [];
    const displayContent = typeof row.display_content === 'string' ? row.display_content : row.content;
    const dashboardMessage = origin === 'unknown' && Boolean(detail && detail.subtype === 'dashboard');
    return _isKeshaIncomingMessage(origin, detail, senders, displayContent, dashboardMessage);
}

function _pendingSendMatchesLogContent(item, logContent) {
    const msg = String(item?.finalMessage || '').trim();
    const content = String(logContent || '');
    if (!msg || !content) return false;
    return content === msg || content.endsWith(msg) || content.includes(msg);
}

function _reconcilePendingSendOnEcho(scope, agent, logRow) {
    if (!logRow || logRow.type !== 'user_message') return false;
    if (_isKeshaIncomingLogRow(logRow)) return false;
    const s = scope || '';
    const a = agent || '';
    const match = _pendingSendQueue.find(item =>
        !item.cancelled
        && !item.reconciled
        && item.scope === s
        && item.agent === a
        && (((item.sent || item.sending) && _pendingSendMatchesLogContent(item, logRow.content))
            || _confirmsPendingSend(item, logRow)),
    );
    if (!match) return false;
    match.sent = true;
    match.sending = false;
    _finalizeAndRemovePendingSend(match);
    return true;
}

function _reconcileAndMountPendingSendsForChat(scope, agent, serverRows = []) {
    const s = scope || '';
    const a = agent || '';
    const recentUserRows = Array.isArray(serverRows)
        ? serverRows.filter(r => r && r.type === 'user_message' && !_isKeshaIncomingLogRow(r)).slice(-20)
        : [];
    for (const item of [..._pendingSendQueue]) {
        if (item.cancelled || item.reconciled) continue;
        if (item.scope !== s || item.agent !== a) continue;
        if (recentUserRows.some(r => ((item.sent || item.sending) && _pendingSendMatchesLogContent(item, r.content))
            || _confirmsPendingSend(item, r))) {
            item.sent = true;
            item.sending = false;
            _finalizeAndRemovePendingSend(item);
            continue;
        }
        _mountPendingSendBubble(item);
    }
}

function _syncComposerUploadsForSession(scope, agent) {
    const s = scope || '';
    const a = agent || '';
    for (const item of _uploadItems) {
        if (item.cancelled || item.claimedBySendId) continue;
        if (item.scope === s && item.agent === a) {
            item.card?.attachToComposer?.();
        } else {
            item.card?.detachFromComposer?.();
        }
    }
    _syncChatDropError();
}

window._retryOfflineQueues = function _retryOfflineQueues() {
    if (_isBrowserOffline()) return;
    for (const item of [..._uploadItems]) {
        if (item.cancelled || item.status !== 'waiting_network') continue;
        item.attempt = 0;
        if (item.retryTimer) {
            clearTimeout(item.retryTimer);
            item.retryTimer = null;
        }
        _startUploadAttempt(item);
    }
    for (const q of [..._pendingSendQueue]) {
        if (q.cancelled || q.reconciled || q.sent || q.sending) continue;
        if (q.status === 'waiting_network') {
            q.attempt = 0;
            if (q.retryTimer) {
                clearTimeout(q.retryTimer);
                q.retryTimer = null;
            }
        }
    }
    _processPendingSendQueue();
};

window._offlineQueuesSnapshot = function _offlineQueuesSnapshot() {
    return {
        uploads: _uploadItems.map(u => ({
            id: u.id, scope: u.scope, agent: u.agent, filename: u.filename,
            status: u.status, attempt: u.attempt, claimedBySendId: u.claimedBySendId, path: u.path,
        })),
        sends: _pendingSendQueue.map(q => ({
            id: q.id, scope: q.scope, agent: q.agent, status: q.status,
            sending: q.sending, sent: q.sent, reconciled: q.reconciled,
            text: q.text, attachmentCount: q.attachments.length,
        })),
    };
};

async function sendChat(options = {}) {
    const speedPending = typeof isCodexSpeedPending === 'function' && isCodexSpeedPending();
    if (!currentScope || !selectedAgent || speedPending) return;
    const afterTurn = Boolean(options.afterTurn);
    const targetName = selectedAgent;
    const targetScope = currentScope;
    const generation = _chatViewGeneration;
    const isCurrent = () => generation === _chatViewGeneration
        && targetName === selectedAgent && targetScope === currentScope;
    const input = $('#chat-input');
    const actionButton = afterTurn ? $('#send-after-turn-btn') : null;
    const activeUploads = _activeComposerUploadsFor(targetScope, targetName);
    const inputText = input.value;
    // Do not resubmit a retained after-turn draft. Independent live sends stay available.
    if (_chatAfterTurnDraft && (afterTurn || (_chatAfterTurnDraft.targetName === targetName
        && _chatAfterTurnDraft.targetScope === targetScope && inputText.startsWith(_chatAfterTurnDraft.inputText)))) return;
    const msg = inputText.trim();
    if (!msg && activeUploads.length === 0) return;

    const isOfflineNow = _isBrowserOffline()
        || (typeof Connection !== 'undefined' && Connection.state?.phase === 'offline');
    const mustQueue = activeUploads.length > 0
        || isOfflineNow
        || _hasQueuedSendsForSession(targetScope, targetName);
    if (mustQueue) {
        const queuedItem = _enqueuePendingSend({
            scope: targetScope,
            agent: targetName,
            afterTurn,
            text: msg,
            attachments: activeUploads,
        });
        input.value = '';
        clearPastePreview();
        if (typeof _syncDraftAfterSend === 'function') _syncDraftAfterSend(targetScope, targetName);
        if (queuedItem.status === 'waiting_network' && !queuedItem.attachments.length && !_isBrowserOffline()) {
            _schedulePendingSendRetry(queuedItem);
        } else {
            _processPendingSendQueue(targetScope, targetName);
        }
        return;
    }

    let local = null;
    const afterLogId = _lastSeenLogId(targetScope, targetName);
    if (actionButton) actionButton.disabled = true;
    let afterTurnDraft = null;
    try {
        if (!isCurrent()) return;
        if (afterTurn) {
            afterTurnDraft = {targetName, targetScope, generation, inputText, savedDraft: null, restoredGeneration: null};
            _chatAfterTurnDraft = afterTurnDraft;
        }
        // After-turn input stays recoverable until the server accepts it. It is
        // not an ordinary sent bubble and must not suppress the later SSE echo.
        if (!afterTurn) {
            input.value = '';
            clearPastePreview();
            local = _showLocalMessage(msg);
        }
        window.OrchestraOwnerActivity?.noteActivity('dashboard_send', {immediate: true});
        const result = await api(`/api/sessions/${encodeURIComponent(targetName)}/send`, {
            method: 'POST',
            body: JSON.stringify({ message: msg, scope: targetScope, channel: "dashboard", after_turn: afterTurn }),
        });
        // saveDraft runs before selection resets. A late acceptance also owns
        // that exact saved draft, but never another scope's or a newer draft.
        if (afterTurnDraft?.savedDraft) {
            const saved = afterTurnDraft.savedDraft;
            saved.text = _voiceRemoveSentPrefix(saved.text, inputText);
            if (!saved.text) saved.images = [];
        }
        const restoredDraft = afterTurnDraft
            && afterTurnDraft.restoredGeneration === _chatViewGeneration
            && targetName === selectedAgent && targetScope === currentScope;
        if (!isCurrent() && !restoredDraft) return;
        if (afterTurn) {
            input.value = _voiceRemoveSentPrefix(input.value, inputText);
            if (!input.value) clearPastePreview();
        }
        if (result?.queued) _discardLocalMessage(local);
    } catch (e) {
        // The stream can confirm delivery before the HTTP request fails.
        if (local?.confirmed) return;
        const timedOut = e.name === 'TimeoutError' && !_isBrowserOffline();
        if (timedOut || _isTransientSendError(e)) {
            if (!afterTurn) {
                _discardLocalMessage(local);
            } else if (isCurrent()) {
                input.value = _voiceRemoveSentPrefix(input.value, inputText);
                if (!input.value) clearPastePreview();
            }
            const queuedItem = _enqueuePendingSend({
                scope: targetScope,
                agent: targetName,
                afterTurn,
                text: msg,
                attachments: [],
                initialStatus: timedOut ? 'unconfirmed' : 'waiting_network',
            });
            queuedItem.finalMessage = msg;
            if (_isUnconfirmedSendError(e)) _markSendUnconfirmed(queuedItem, afterLogId);
            _updatePendingSendBubble(queuedItem);
            if (!timedOut && !queuedItem.reconciled && !_isBrowserOffline()) _schedulePendingSendRetry(queuedItem);
            return;
        }
        if (!isCurrent()) return;
        if (localMessages.delete(local) && !localMessages.size) removeWaitingIndicator();
        addChatEntry(e.name === 'RestartPendingError' ? 'notification' : 'error', e.message);
    } finally {
        if (_chatAfterTurnDraft === afterTurnDraft) _chatAfterTurnDraft = null;
        if (actionButton && isCurrent()) actionButton.disabled = typeof isCodexSpeedPending === 'function' && isCodexSpeedPending();
    }
}

let _chatViewGeneration = 0;

function _resetChatView() {
    const sending = _chatAfterTurnDraft;
    if (sending && selectedAgent === sending.targetName
        && (sending.generation === _chatViewGeneration || sending.restoredGeneration === _chatViewGeneration)) {
        const saved = drafts[selectedAgent];
        if (saved?.text.startsWith(sending.inputText)) sending.savedDraft = saved;
    }
    ++_chatViewGeneration;
}

// Called after restoreDraft(): a pending after-turn send owns its exact saved
// draft again once the user returns to the same agent and scope.
function _noteDraftRestored() {
    const sending = _chatAfterTurnDraft;
    if (sending && sending.savedDraft && selectedAgent === sending.targetName && currentScope === sending.targetScope
        && drafts[selectedAgent] === sending.savedDraft && $('#chat-input')?.value === sending.savedDraft.text) {
        sending.restoredGeneration = _chatViewGeneration;
    }
}

function _chatIsCurrentlyAtBottom(chat) {
    if (!chat) return false;
    const gap = typeof _CHAT_BOTTOM_GAP === 'number' ? _CHAT_BOTTOM_GAP : 80;
    return chat.scrollHeight - chat.scrollTop - chat.clientHeight < gap;
}

function _showLocalMessage(text) {
    const chat = $('#chat');
    if (!chat) return null;
    const wasAtBottom = _chatIsCurrentlyAtBottom(chat);
    _sealLiveStreamForChronologicalEntry(chat);
    const node = document.createElement('div');
    node.className = 'chat-user ml-16 px-3 py-2 rounded-lg text-sm break-words';
    node.textContent = text;
    chat.appendChild(node);
    const local = {text, node, confirmed: false};
    localMessages.add(local);
    if (wasAtBottom) {
        chat.scrollTop = chat.scrollHeight;
    } else if (typeof _markChatHasNewBelow === 'function') {
        _markChatHasNewBelow();
    }
    showWaitingIndicator();
    return local;
}

function _discardLocalMessage(local) {
    if (!localMessages.delete(local)) return;
    local.node.remove();
    if (!localMessages.size) removeWaitingIndicator();
}

function _reconcileLocalMessage(row) {
    // A replay must not consume another optimistic bubble with the same text.
    if (row.id != null && _renderedLogIds.has(row.id)) return true;
    if (!localMessages.size || (row.origin && !['user', 'unknown'].includes(row.origin))
        || (row.origin_detail?.subtype && row.origin_detail.subtype !== 'dashboard')
        || _isKeshaIncomingLogRow(row)) return false;
    // Dashboard logs keep a timestamp in content and expose the submitted body separately.
    const text = row.display_content ?? row.content;
    for (const local of localMessages) {
        if (local.text !== text) continue;
        localMessages.delete(local);
        local.confirmed = true;
        if (local.node.parentNode !== $('#chat')) return false;
        _stampChatLogNode(local.node, row);
        if (row.id != null) _renderedLogIds.add(row.id);
        return true;
    }
    return false;
}

let _voiceRecorder = null;
let _voiceStream = null;
let _voiceAudioContext = null;
let _voiceAnalyser = null;
let _voiceFrame = 0;
let _voiceLastFrame = 0;
let _voiceSamples = null;
let _voiceStartedAt = 0;
let _voiceCancelled = false;
let _voiceStarting = false;
let _voiceStopping = false;
let _voiceDraftId = null;
let _voiceTarget = null;
let _voiceChunkIndex = 0;
let _voicePersistChain = Promise.resolve();
let _voiceDraftBlob = null;
let _voiceXhr = null;
let _voiceDbPromise = null;
let _voicePageHiding = false;
let _voiceStorageError = null;
let _voiceStorageAvailable = true;
let _voiceSessionActive = false;
let _voiceRestorePending = true;
let _voiceDeleteRequested = false;
let _voicePendingMessage = null;

function _voiceDb() {
    if (_voiceDbPromise) return _voiceDbPromise;
    _voiceDbPromise = new Promise((resolve, reject) => {
        const request = indexedDB.open('orchestra-voice-draft', 1);
        request.onupgradeneeded = () => {
            const db = request.result;
            if (!db.objectStoreNames.contains('drafts')) db.createObjectStore('drafts', {keyPath: 'id'});
            if (!db.objectStoreNames.contains('chunks')) db.createObjectStore('chunks', {keyPath: 'key'});
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error('voice storage unavailable'));
    });
    return _voiceDbPromise;
}

async function _voiceStore(storeName, operation) {
    const db = await _voiceDb();
    return new Promise((resolve, reject) => {
        const tx = db.transaction(storeName, 'readwrite');
        const result = operation(tx.objectStore(storeName));
        tx.oncomplete = () => resolve(result?.result);
        tx.onerror = () => reject(tx.error || new Error('voice storage failed'));
        tx.onabort = () => reject(tx.error || new Error('voice storage failed'));
    });
}

function _voiceStorageFailed(error) {
    _voiceStorageAvailable = false;
    _voiceStorageError = error;
    if (_voiceSessionActive) _showVoiceError(T('Voice recording is not being saved. Keep this page open until transcription finishes.'));
}

async function _voiceLoadDraft() {
    const db = await _voiceDb();
    const draft = await new Promise((resolve, reject) => {
        const request = db.transaction('drafts').objectStore('drafts').get('pending');
        request.onsuccess = () => resolve(request.result || null);
        request.onerror = () => reject(request.error);
    });
    if (!draft) return null;
    const chunks = await new Promise((resolve, reject) => {
        const request = db.transaction('chunks').objectStore('chunks').getAll();
        request.onsuccess = () => resolve(request.result.filter(chunk => chunk.id === draft.voiceId).sort((a, b) => a.index - b.index));
        request.onerror = () => reject(request.error);
    });
    const blob = new Blob(chunks.map(chunk => chunk.data), {type: draft.type || chunks[0]?.data?.type || 'audio/webm'});
    return blob.size ? {...draft, id: draft.voiceId, blob} : null;
}

async function _voiceDeleteDraft(id = _voiceDraftId) {
    if (!id) return;
    const db = await _voiceDb();
    await new Promise((resolve, reject) => {
        const tx = db.transaction(['drafts', 'chunks'], 'readwrite');
        tx.objectStore('drafts').delete('pending');
        const store = tx.objectStore('chunks');
        const request = store.getAll();
        request.onsuccess = () => request.result.filter(chunk => chunk.id === id).forEach(chunk => store.delete(chunk.key));
        tx.oncomplete = resolve;
        tx.onerror = () => reject(tx.error);
    });
    _voiceDraftId = null;
    _voiceTarget = null;
    _voiceDraftBlob = null;
}

function _isNativeAudioTarget(target = _voiceTarget) {
    const sessionName = target?.sessionName || (typeof selectedAgent !== 'undefined' ? selectedAgent : '') || '';
    const scope = target?.scope || (typeof currentScope !== 'undefined' ? currentScope : '') || '';
    let model = '';
    if (typeof currentSessions !== 'undefined' && Array.isArray(currentSessions) && sessionName) {
        const match = currentSessions.find(s => s && s.name === sessionName && (!scope || !s.scope || s.scope === scope))
            || currentSessions.find(s => s && s.name === sessionName);
        model = match?.model || '';
    }
    if (!model && (!sessionName || (typeof selectedAgent !== 'undefined' && sessionName === selectedAgent))) {
        model = (typeof document !== 'undefined' ? document.querySelector?.('#ai-model')?.textContent : '') || '';
    }
    const normalized = String(model || '').trim().toLowerCase();
    if (/^antigravity\/gemini-(?:4-)?helium/.test(normalized)) {
        return /^antigravity\/gemini-helium-(?:high|medium|low)$/.test(normalized);
    }
    return (
        normalized.startsWith('antigravity/gemini-')
        || /^agy-helium(?:-(?:high|medium|low))?$/.test(normalized)
        || /^(?:hub-gemini-4-helium|hubhelium|hub:\s*gemini\s+4\s+helium)$/.test(normalized)
        || /^agy-(?:neon|hydrogen|argon|flash)\b/.test(normalized)
        || /^(?:hub-gemini-4-(?:neon|hydrogen)|hubneon|hubhydrogen)\b/.test(normalized)
        || /^hub:\s*gemini\s+4\s+(?:neon|hydrogen)\b/.test(normalized)
    );
}

function _voiceDraftPanel(state = 'idle', detail = '') {
    const panel = $('#voice-draft');
    if (!panel) return;
    panel.dataset.state = state;
    panel.hidden = state === 'idle';
    $('#voice-draft-label').textContent = detail;
    $('#voice-retry-btn').hidden = state !== 'ready' && state !== 'error';
    $('#voice-retry-btn').textContent = T((_voicePendingMessage || _isNativeAudioTarget()) ? 'Send again' : 'Transcribe again');
    $('#voice-delete-btn').hidden = state === 'idle';
    $('#voice-delete-btn').disabled = state === 'sending';
}

function _voiceSetProgress(percent) {
    const progress = $('.voice-progress');
    const value = Math.max(0, Math.min(100, Number(percent) || 0));
    $('#voice-progress-bar')?.style.setProperty('width', `${value}%`);
    progress?.setAttribute('aria-valuenow', String(value));
}

async function _voiceRestoreDraft() {
    try {
        const draft = await _voiceLoadDraft();
        if (!draft) return;
        _voiceDraftId = draft.id;
        _voiceTarget = {
            sessionName: draft.sessionName || selectedAgent || '',
            scope: draft.scope || currentScope || '',
        };
        _voiceDraftBlob = draft.blob;
        const nativeAudio = _isNativeAudioTarget(_voiceTarget);
        _voiceDraftPanel('ready', T(nativeAudio ? 'Voice recording recovered. Ready to send.' : 'Voice recording recovered. Ready to transcribe.'));
    } catch (error) {
        _voiceStorageFailed(error);
    } finally {
        _voiceRestorePending = false;
    }
}

function _voiceMimeType() {
    const choices = [
        'audio/ogg;codecs=opus',
        'audio/webm;codecs=opus',
        'audio/mp4;codecs=mp4a.40.2',
        'audio/mp4',
        'audio/webm',
    ];
    return choices.find(type => MediaRecorder.isTypeSupported(type)) || '';
}

function _voiceSetState(state, target = _voiceTarget) {
    const controls = $('#voice-controls');
    if (!controls) return;
    controls.dataset.state = state;
    $('#voice-btn').disabled = state === 'requesting' || state === 'stopping' || state === 'uploading' || state === 'transcribing' || state === 'sending';
    const sendLabel = _isNativeAudioTarget(target) ? T('Sending native audio…') : T('Sending voice message…');
    $('#voice-state-label').textContent = ({requesting: T('Microphone…'), stopping: T('Finishing…'), recording: T('Recording'), uploading: T('Uploading… 0%'), transcribing: T('Transcribing…'), sending: sendLabel})[state] || T('Recording');
    $('#voice-cancel-btn').disabled = state !== 'recording';
}

function _showVoiceError(message) {
    const error = $('#voice-error');
    if (!error) return;
    error.textContent = message;
    error.classList.toggle('is-visible', Boolean(message));
}

function _voiceCaptureError(error) {
    if (!window.isSecureContext) return T('Microphone only available via HTTPS.');
    if (error?.name === 'NotAllowedError') return T('Microphone access denied. Allow it in browser settings.');
    if (error?.name === 'NotFoundError') return T('Microphone not found.');
    if (error?.name === 'NotReadableError') return T('Microphone busy with another application.');
    return T('Failed to start microphone: {name}: {message}', {name: error?.name || 'Error', message: error?.message || error});
}

function _stopVoiceCapture() {
    cancelAnimationFrame(_voiceFrame);
    _voiceFrame = 0;
    _voiceAnalyser = null;
    _voiceSamples = null;
    if (_voiceAudioContext) _voiceAudioContext.close().catch(() => {});
    _voiceAudioContext = null;
    if (_voiceStream) _voiceStream.getTracks().forEach(track => track.stop());
    _voiceStream = null;
    $('#voice-level')?.style.setProperty('--voice-level', '1');
}

function _formatVoiceTimer(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hours > 0) {
        return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    }
    return `${mins}:${String(secs).padStart(2, '0')}`;
}

function _drawVoiceLevel(now) {
    if (!_voiceAnalyser || !_voiceRecorder || _voiceRecorder.state !== 'recording') return;
    if (now - _voiceLastFrame < 33) {
        _voiceFrame = requestAnimationFrame(_drawVoiceLevel);
        return;
    }
    _voiceLastFrame = now;
    _voiceAnalyser.getByteTimeDomainData(_voiceSamples);
    let energy = 0;
    for (const sample of _voiceSamples) {
        const centered = (sample - 128) / 128;
        energy += centered * centered;
    }
    const level = Math.min(1, Math.sqrt(energy / _voiceSamples.length) * 4);
    $('#voice-level')?.style.setProperty('--voice-level', (1 + level * 1.25).toFixed(2));
    const elapsed = Math.max(0, now - _voiceStartedAt);
    const seconds = Math.floor(elapsed / 1000);
    $('#voice-timer').textContent = _formatVoiceTimer(seconds);
    _voiceFrame = requestAnimationFrame(_drawVoiceLevel);
}

function _voiceExtension(mimeType) {
    if (mimeType.startsWith('audio/mp4')) return 'm4a';
    if (mimeType.startsWith('audio/ogg')) return 'ogg';
    return 'webm';
}

function _appendVoiceTranscript(text) {
    const target = _voiceTarget || {sessionName: selectedAgent || '', scope: currentScope || ''};
    const isSelected = selectedAgent === target.sessionName && currentScope === target.scope;
    const saved = drafts[target.sessionName] || {text: '', images: []};
    const input = isSelected ? $('#chat-input') : null;
    const existing = input ? input.value : saved.text || '';
    const message = `${existing.trim() ? `${existing.trimEnd()}\n\n` : ''}🎙 ${T('Voice transcription')}:\n${text.trim()}`;
    drafts[target.sessionName] = {
        ...saved,
        text: message,
        images: input ? [...pastedImages] : [...(saved.images || [])],
    };
    if (input) {
        input.value = message;
        input.dispatchEvent(new Event('input', {bubbles: true}));
    }
    return {target, message};
}

function _voiceRemoveSentPrefix(value, message) {
    if (value === message) return '';
    return value.startsWith(message) ? value.slice(message.length).replace(/^\n+/, '') : value;
}

async function _sendVoiceMessage(message, target) {
    _voicePendingMessage = message;
    _voiceDraftPanel('sending', T('Sending voice message…'));
    _voiceSetState('sending');
    const input = selectedAgent === target.sessionName && currentScope === target.scope
        ? $('#chat-input') : null;
    const sendButton = input ? $('#send-btn') : null;
    if (input) input.disabled = true;
    if (sendButton) sendButton.disabled = true;
    try {
        await api(`/api/sessions/${encodeURIComponent(target.sessionName)}/send`, {
            method: 'POST',
            body: JSON.stringify({
                message,
                scope: target.scope,
                channel: 'dashboard',
                after_turn: false,
            }),
        });
        _voicePendingMessage = null;
        const draft = drafts[target.sessionName] || {text: '', images: []};
        const originalDraftText = draft.text || '';
        draft.text = _voiceRemoveSentPrefix(originalDraftText, message);
        if (!draft.text) draft.images = [];
        drafts[target.sessionName] = draft;
        if (input) {
            input.value = _voiceRemoveSentPrefix(input.value, message);
            input.dispatchEvent(new Event('input', {bubbles: true}));
            if (!input.value && selectedAgent === target.sessionName && currentScope === target.scope) clearPastePreview();
        }
        if (_voiceStorageAvailable) {
            try {
                await _voiceDeleteDraft();
            } catch (error) {
                _voiceDraftPanel('cleanup', T('Message sent, but the saved voice recording could not be deleted: {error}', {error: error.message}));
                _showVoiceError(`${T('Voice input')}: ${error.message}`);
                return;
            }
        } else {
            _voiceDraftId = null;
            _voiceTarget = null;
            _voiceDraftBlob = null;
        }
        _voiceDraftPanel('idle');
        _showVoiceError('');
        _voiceSessionActive = false;
    } catch (error) {
        _voiceDraftPanel('error', _isUnconfirmedSendError(error)
            ? T('Acceptance unconfirmed. Check the chat before sending again.')
            : T('Voice message send failed: {error}', {error: error.message}));
        _voiceSessionActive = true;
    } finally {
        if (sendButton && selectedAgent === target.sessionName && currentScope === target.scope) updateInputState();
        _voiceSetState('idle');
    }
}

async function _sendVoiceBlob(blob, mimeType) {
    _voiceDraftBlob = blob;
    _voiceDeleteRequested = false;
    const target = _voiceTarget || {sessionName: selectedAgent || '', scope: currentScope || ''};
    const nativeAudio = _isNativeAudioTarget(target);
    _voiceDraftPanel('uploading', T('Uploading… 0%'));
    _voiceSetProgress(0);
    _voiceSetState('uploading', target);
    const body = new FormData();
    body.append('audio', blob, `voice.${_voiceExtension(mimeType)}`);
    body.append('session_name', target.sessionName);
    body.append('scope', target.scope);
    try {
        const result = await new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            _voiceXhr = xhr;
            xhr.open('POST', '/api/transcribe');
            xhr.timeout = 10 * 60 * 1000;
            xhr.upload.addEventListener('progress', event => {
                if (event.lengthComputable && event.total > 0) {
                    const percent = Math.round(event.loaded / event.total * 100);
                    _voiceDraftPanel('uploading', T('Uploading… {percent}%', {percent}));
                    _voiceSetProgress(percent);
                    $('#voice-state-label').textContent = T('Uploading… {percent}%', {percent});
                }
            });
            xhr.upload.addEventListener('load', () => {
                if (nativeAudio) {
                    _voiceSetState('sending', target);
                    _voiceDraftPanel('sending', T('Sending native audio…'));
                } else {
                    _voiceSetState('transcribing', target);
                    _voiceDraftPanel('transcribing', T('Transcribing…'));
                }
                _voiceSetProgress(100);
            });
            xhr.addEventListener('load', () => {
                let data = {};
                try { data = JSON.parse(xhr.responseText || '{}'); } catch {}
                if (xhr.status < 200 || xhr.status >= 300) return reject(new Error(data.error || data.detail || `HTTP ${xhr.status}`));
                resolve(data);
            });
            xhr.addEventListener('error', () => reject(new Error(T('Network error.'))));
            xhr.addEventListener('timeout', () => reject(new Error(T(nativeAudio ? 'Audio send timed out.' : 'Transcription timed out.'))));
            xhr.send(body);
        });
        _voiceXhr = null;
        if (result.native_audio || nativeAudio) {
            _voiceSetState('sending', target);
            _voiceDraftPanel('sending', T('Sending native audio…'));
        } else {
            _voiceSetState('transcribing', target);
            _voiceDraftPanel('transcribing', T('Transcribing…'));
        }
        _voiceSetProgress(100);
        if (!result.text?.trim()) throw new Error(T('Speech was not recognized.'));
        const appended = _appendVoiceTranscript(result.text);
        await _sendVoiceMessage(appended.message, appended.target);
    } catch (error) {
        if (_voiceDeleteRequested) return;
        _voiceDraftPanel('error', `${T(nativeAudio ? 'Audio send failed' : 'Transcription failed')}: ${error.message}`);
        _voiceDraftBlob = blob;
        _voiceSessionActive = true;
        _voiceSetState('idle', target);
    } finally {
        _voiceXhr = null;
        _voiceSetState('idle', target);
    }
}

async function startVoiceInput() {
    if (_voiceRestorePending) await _voiceRestoreDraft();
    if ((_voiceDraftId || _voiceDraftBlob || _voicePendingMessage) && !_voiceRecorder) {
        _showVoiceError(T('Resolve the existing voice message first.'));
        return;
    }
    if (_voiceRecorder?.state === 'recording') {
        stopVoiceInput();
        return;
    }
    if (_voiceStarting || _voiceStopping) return;
    _voicePageHiding = false;
    _showVoiceError('');
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
        _showVoiceError(window.isSecureContext
            ? T('This browser does not support microphone recording.')
            : T('Microphone only available via HTTPS.'));
        return;
    }
    _voiceStarting = true;
    _voiceSetState('requesting');
    try {
        _voiceStream = await navigator.mediaDevices.getUserMedia({audio: true});
        const mimeType = _voiceMimeType();
        let recorder;
        try {
            recorder = new MediaRecorder(
                _voiceStream,
                mimeType ? {mimeType, audioBitsPerSecond: 32000} : {audioBitsPerSecond: 32000},
            );
        } catch {
            recorder = mimeType
                ? new MediaRecorder(_voiceStream, {mimeType})
                : new MediaRecorder(_voiceStream);
        }
        const chunks = [];
        _voiceRecorder = recorder;
        _voiceCancelled = false;
        _voiceDraftId = `${Date.now()}-${crypto.randomUUID()}`;
        _voiceTarget = {sessionName: selectedAgent || '', scope: currentScope || ''};
        _voiceChunkIndex = 0;
        _voiceSessionActive = true;
        if (_voiceStorageAvailable) {
            try {
                await _voiceStore('drafts', store => store.put({id: 'pending', voiceId: _voiceDraftId, type: recorder.mimeType || mimeType || 'audio/webm', sessionName: _voiceTarget.sessionName, scope: _voiceTarget.scope, status: 'recording', createdAt: Date.now()}));
            } catch (error) {
                _voiceStorageFailed(error);
            }
        } else {
            _voiceStorageFailed(_voiceStorageError);
        }
        recorder.addEventListener('dataavailable', event => {
            if (event.data.size) {
                chunks.push(event.data);
                const id = _voiceDraftId;
                const index = _voiceChunkIndex++;
                _voicePersistChain = _voicePersistChain.then(() => {
                    if (_voiceStorageAvailable) return _voiceStore('chunks', store => store.put({key: `${id}:${index}`, id, index, data: event.data}));
                }).catch(_voiceStorageFailed);
            }
        });
        recorder.addEventListener('error', event => {
            _showVoiceError(_voiceCaptureError(event.error));
            _voiceCancelled = true;
            _voiceStopping = true;
            if (recorder.state === 'recording') recorder.stop();
        });
        recorder.addEventListener('stop', () => {
            const cancelled = _voiceCancelled;
            const actualType = recorder.mimeType || mimeType || chunks[0]?.type || 'audio/webm';
            const blob = new Blob(chunks, {type: actualType});
            if (_voiceRecorder === recorder) _voiceRecorder = null;
            _voiceStopping = false;
            _stopVoiceCapture();
            if (cancelled) {
                _voicePersistChain.then(() => _voiceDeleteDraft()).catch(() => {});
                _voiceSessionActive = false;
                _voiceDraftPanel('idle');
                _voiceSetState('idle');
                return;
            }
            if (!blob.size) {
                _showVoiceError(T('Voice input: browser returned empty recording.'));
                _voicePersistChain.then(() => _voiceDeleteDraft()).catch(() => {});
                _voiceDraftPanel('idle');
                _voiceSetState('idle');
                return;
            }
            _voiceDraftBlob = blob;
            _voicePersistChain.then(async () => {
                if (_voiceStorageAvailable) {
                    try {
                        await _voiceStore('drafts', store => store.put({id: 'pending', voiceId: _voiceDraftId, type: actualType, sessionName: _voiceTarget.sessionName, scope: _voiceTarget.scope, status: 'ready', createdAt: Date.now()}));
                    } catch (error) {
                        _voiceStorageFailed(error);
                    }
                }
                _voiceDraftPanel('ready', T('Voice recording ready.'));
                if (!_voicePageHiding) _sendVoiceBlob(blob, actualType);
            }).catch(error => {
                _voiceDraftPanel('error', `${T('Could not save recording')}: ${error.message}`);
                _voiceSetState('idle');
            });
        }, {once: true});

        const AudioContextClass = window.AudioContext || window.webkitAudioContext;
        _voiceAudioContext = new AudioContextClass();
        const source = _voiceAudioContext.createMediaStreamSource(_voiceStream);
        _voiceAnalyser = _voiceAudioContext.createAnalyser();
        _voiceAnalyser.fftSize = 256;
        _voiceSamples = new Uint8Array(_voiceAnalyser.fftSize);
        source.connect(_voiceAnalyser);
        _voiceStartedAt = performance.now();
        _voiceLastFrame = 0;
        $('#voice-timer').textContent = '0:00';
        _voiceStarting = false;
        _voiceSetState('recording');
        recorder.start(1000);
        _voiceFrame = requestAnimationFrame(_drawVoiceLevel);
    } catch (error) {
        _voiceStarting = false;
        _stopVoiceCapture();
        _voiceRecorder = null;
        _voiceSetState('idle');
        _showVoiceError(_voiceCaptureError(error));
    }
}

function stopVoiceInput(cancel = false) {
    if (!_voiceRecorder || _voiceRecorder.state !== 'recording') return;
    _voiceCancelled = cancel;
    _voiceStopping = true;
    _voiceSetState('stopping');
    _voiceRecorder.stop();
}

function initVoiceInput() {
    const input = $('#chat-input');
    // Опорный узел ищется подъёмом до ПРЯМОГО потомка контейнера ввода. Брать
    // `#send-btn.parentElement` напрямую нельзя: кнопки могут быть обёрнуты ещё одним
    // div (так и случилось, когда рядом появилась «After turn»), и тогда insertBefore
    // падает `NotFoundError: the node before which the new node is to be inserted is
    // not a child of this node` — на живом дашборде это убивало весь голосовой ввод.
    let actions = $('#send-btn')?.parentElement;
    while (actions && actions.parentElement && actions.parentElement !== input?.parentElement) {
        actions = actions.parentElement;
    }
    if (!input || !actions || actions.parentElement !== input.parentElement || $('#voice-controls')) return;
    const controls = document.createElement('div');
    controls.id = 'voice-controls';
    controls.className = 'voice-controls';
    controls.dataset.state = 'idle';
    controls.innerHTML = `
        <button id="voice-btn" type="button" class="voice-button" title="${T('Voice input')}" aria-label="${T('Start or stop voice input')}">
            <span id="voice-level" class="voice-level"></span><span class="voice-icon">🎤</span>
        </button>
        <div class="voice-recording" aria-live="polite">
            <span id="voice-timer" class="voice-timer">0:00</span>
            <span id="voice-state-label">${T('Recording')}</span>
            <button id="voice-cancel-btn" type="button" class="voice-cancel" title="${T('Cancel recording')}" aria-label="${T('Cancel recording')}">×</button>
        </div>`;
    input.parentElement.insertBefore(controls, actions);
    const error = document.createElement('div');
    error.id = 'voice-error';
    error.className = 'voice-error';
    error.setAttribute('role', 'alert');
    const inputRow = input.parentElement;
    const draft = document.createElement('div');
    draft.id = 'voice-draft';
    draft.className = 'voice-draft';
    draft.hidden = true;
    draft.innerHTML = `<span class="voice-draft-icon" aria-hidden="true">🎙</span><span id="voice-draft-label" aria-live="polite"></span><div id="voice-progress" class="voice-progress" role="progressbar" aria-label="${T('Voice input progress')}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><span id="voice-progress-bar"></span></div><button id="voice-retry-btn" type="button">${T('Transcribe again')}</button><button id="voice-delete-btn" type="button">${T('Delete recording')}</button>`;
    inputRow.parentElement.insertBefore(error, inputRow);
    inputRow.parentElement.insertBefore(draft, inputRow);
    $('#voice-btn').addEventListener('click', startVoiceInput);
    $('#voice-cancel-btn').addEventListener('click', () => stopVoiceInput(true));
    $('#voice-retry-btn').addEventListener('click', async () => {
        if (_voicePendingMessage && _voiceTarget) {
            await _sendVoiceMessage(_voicePendingMessage, _voiceTarget);
            return;
        }
        if (!_voiceDraftBlob) await _voiceRestoreDraft();
        if (_voiceDraftBlob) _sendVoiceBlob(_voiceDraftBlob, _voiceDraftBlob.type || 'audio/webm');
    });
    $('#voice-delete-btn').addEventListener('click', async () => {
        _voiceDeleteRequested = true;
        _voicePendingMessage = null;
        _voiceXhr?.abort();
        if (!_voiceStorageAvailable) {
            _voiceDraftId = null;
            _voiceTarget = null;
            _voiceDraftBlob = null;
            _voiceDraftPanel('idle');
            _voiceSessionActive = false;
            _showVoiceError('');
            return;
        }
        try {
            await _voiceDeleteDraft();
            _voiceDraftPanel('idle');
            _voiceSetState('idle');
            _showVoiceError('');
        } catch (error) {
            _voiceDeleteRequested = false;
            _voiceDraftPanel('error', `${T('Could not delete recording')}: ${error.message}`);
        }
    });
    window.addEventListener('pagehide', () => {
        _voicePageHiding = true;
        if (_voiceRecorder?.state === 'recording') stopVoiceInput(false);
        _voiceXhr?.abort();
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && _voiceRecorder?.state === 'recording') stopVoiceInput(true);
    });
    _voiceRestoreDraft();
}

function showWaitingIndicator() {
    removeWaitingIndicator();
    const chat = $('#chat');
    if (!chat) return;
    const wasAtBottom = _chatIsCurrentlyAtBottom(chat);
    const div = document.createElement('div');
    div.id = 'waiting-indicator';
    div.className = 'flex items-center gap-2 text-xs text-slate-500 py-2 px-3';
    div.innerHTML = '<span class="waiting-dots"><span>.</span><span>.</span><span>.</span></span> waiting for response';
    chat.appendChild(div);
    if (wasAtBottom) chat.scrollTop = chat.scrollHeight;
}

let pastedImages = [];
// Работа с файлом, которую sendChat обязан дождаться — вся, от сжатия до ответа
// сервера. Иначе сообщение уйдёт без картинки, а её путь допишется в уже пустое
// поле осиротевшей строкой. Регистрируем на верхнем уровне, по разу на файл.
const _pendingUploads = new Set();
function _trackUpload(promise) {
    _pendingUploads.add(promise);
    promise.finally(() => _pendingUploads.delete(promise));
    return promise;
}

function _showChatDropError(message) {
    const existing = $('#chat-drop-error');
    if (!message) {
        existing?.remove();
        return;
    }
    const error = existing || document.createElement('div');
    if (!existing) {
        error.id = 'chat-drop-error';
        error.className = 'text-xs text-red-400 px-1 pb-1';
        error.setAttribute('role', 'alert');
        const inputRow = $('#chat-input').parentElement;
        inputRow.parentElement.insertBefore(error, inputRow);
    }
    error.textContent = message;
}

function _failedComposerUploads() {
    return _uploadItems.filter(item => item.status === 'error' && !item.cancelled
        && !item.claimedBySendId && item.scope === (currentScope || '') && item.agent === (selectedAgent || ''));
}

function _syncChatDropError() {
    const details = _failedComposerUploads().map(item => `${item.filename}: ${item.errorMessage}`);
    _showChatDropError(details.length ? T('Upload failed: {message}', {message: details.join('; ')}) : '');
}

function _removeUploadItem(item) {
    const idx = _uploadItems.indexOf(item);
    if (idx !== -1) _uploadItems.splice(idx, 1);
}

function _publishComposerUpload(item) {
    const curScope = (typeof currentScope === 'string' && currentScope) ? currentScope : '';
    const curAgent = (typeof selectedAgent === 'string' && selectedAgent) ? selectedAgent : '';
    const isSameTarget = (!item.agent && !curAgent) || (item.agent === curAgent && item.scope === curScope);
    if (isSameTarget) {
        item.card.complete?.(item.path, item.url);
        _insertPathAtCaret($('#chat-input'), item.path, item.url, false);
    } else {
        _appendUploadedPathToDraft(item.scope, item.agent, item.path, item.url);
        if (typeof item.card === 'function') item.card();
    }
    _removeUploadItem(item);
}

function _flushComposerUploadBatch(batch) {
    const items = _uploadItems.filter(item => item.batch === batch && !item.cancelled && !item.claimedBySendId);
    // Keep successful uploads claimable until the whole batch can use the current caret.
    if (items.some(item => item.status !== 'uploaded' && item.status !== 'error')) return;
    const paths = new Set();
    for (const item of items) {
        if (item.status !== 'uploaded') continue;
        if (paths.has(item.path)) {
            if (typeof item.card === 'function') item.card();
            _removeUploadItem(item);
        } else {
            paths.add(item.path);
            _publishComposerUpload(item);
        }
    }
}

function _dismissFailedComposerUploads() {
    for (const item of _failedComposerUploads()) {
        _removeUploadItem(item);
        if (typeof item.card === 'function') item.card();
    }
    _syncChatDropError();
}

// Одна дорога для paste и drop: на транзиентных сбоях (offline / network error / 502-504 / timeout)
// файл НЕ теряется и НЕ падает красной ошибкой — ждёт сеть в очереди с экспоненциальным backoff,
// авто-повтором на online/recover и кнопками ↻ / ×.
function _createUploadQueueItem(file, filename, uploadCard = null, initialStatus = 'uploading', batch = null) {
    const card = uploadCard || (typeof _showUploadingChip === 'function'
        ? _showUploadingChip(file, filename)
        : {
            updateProgress() {}, complete() {}, fail() {}, setUploading() {},
            setWaitingNetwork() {}, setRetryHandler() {}, setCancelHandler() {},
            detachFromComposer() {}, attachToComposer() {}, revokeObjectUrl() {},
        });
    card.setFilename?.(filename);
    const isImage = /\.(png|jpe?g|gif|webp|svg)$/i.test(filename) || Boolean(file?.type?.startsWith('image/'));
    let resolveSettled = null;
    const settledPromise = new Promise(resolve => { resolveSettled = resolve; });
    const item = {
        id: `up-${Date.now()}-${++_uploadItemSeq}`,
        scope: (typeof currentScope === 'string' && currentScope) ? currentScope : '',
        agent: (typeof selectedAgent === 'string' && selectedAgent) ? selectedAgent : '',
        batch,
        file,
        filename,
        isImage,
        objectUrl: card.objectUrl || '',
        status: initialStatus,
        progress: 0,
        attempt: 0,
        retryTimer: null,
        xhr: null,
        path: '',
        url: '',
        errorMessage: '',
        claimedBySendId: null,
        cancelled: false,
        card,
        settledPromise,
        _resolveSettled(val) {
            if (resolveSettled) {
                const fn = resolveSettled;
                resolveSettled = null;
                fn(val);
            }
        },
    };
    _uploadItems.push(item);
    card.setRetryHandler?.(() => {
        if (item.cancelled || item.status !== 'waiting_network') return;
        item.attempt = 0;
        item.errorMessage = '';
        if (item.retryTimer) {
            clearTimeout(item.retryTimer);
            item.retryTimer = null;
        }
        _startUploadAttempt(item);
    });
    card.setCancelHandler?.(() => {
        item.cancelled = true;
        item.status = 'cancelled';
        if (item.retryTimer) {
            clearTimeout(item.retryTimer);
            item.retryTimer = null;
        }
        if (item.xhr) {
            try { item.xhr.abort(); } catch {}
            item.xhr = null;
        }
        _removeUploadItem(item);
        item._resolveSettled(null);
        if (item.batch) _flushComposerUploadBatch(item.batch);
        _syncChatDropError();
    });
    return item;
}

function _handleUploadAttemptFailure(item, error) {
    if (item.cancelled || item.card?.cancelled) {
        item.cancelled = true;
        item._resolveSettled(null);
        return;
    }
    if (_isTransientUploadError(error)) {
        item.status = 'waiting_network';
        item.errorMessage = '';
        item.card.setWaitingNetwork?.();
        if (item.claimedBySendId) _onQueuedAttachmentChanged(item.claimedBySendId);
        if (!_isBrowserOffline()) {
            const delay = _offlineBackoffDelay(item.attempt);
            item.attempt += 1;
            if (item.retryTimer) clearTimeout(item.retryTimer);
            item.retryTimer = setTimeout(() => {
                item.retryTimer = null;
                if (!item.cancelled && item.status === 'waiting_network') {
                    _startUploadAttempt(item);
                }
            }, delay);
        }
        return;
    }
    // Hard client error (4xx such as 413/400/415): show clear error with cancel ×, no infinite loop.
    item.status = 'error';
    item.tooLarge = error?.status === 413;
    item.errorMessage = error?.message || String(error || 'error');
    item.card.fail?.(error);
    if (item.claimedBySendId) {
        _onQueuedAttachmentChanged(item.claimedBySendId);
    } else {
        if (item.batch) _flushComposerUploadBatch(item.batch);
        _syncChatDropError();
    }
    item._resolveSettled(null);
}

function _startUploadAttempt(item) {
    if (!item || item.cancelled || item.card?.cancelled) {
        item && (item.cancelled = true);
        item?._resolveSettled(null);
        return;
    }
    if (item.status === 'uploaded' || item.status === 'preparing' || item.xhr) return;
    if (item.retryTimer) {
        clearTimeout(item.retryTimer);
        item.retryTimer = null;
    }
    if (_isBrowserOffline()) {
        item.status = 'waiting_network';
        item.card.setWaitingNetwork?.();
        if (item.claimedBySendId) _onQueuedAttachmentChanged(item.claimedBySendId);
        return;
    }
    item.status = 'uploading';
    item.progress = 1;
    item.card.setUploading?.(1);
    item.card.updateProgress?.(1);
    if (item.claimedBySendId) _onQueuedAttachmentChanged(item.claimedBySendId);

    const formData = new FormData();
    formData.append('file', item.file, item.filename);
    // fetch does not expose upload progress; XHR does, and its timeout keeps the
    // existing 60-second bound for a stalled connection.
    const xhr = new XMLHttpRequest();
    item.xhr = xhr;
    item.card.abort = () => xhr.abort();
    xhr.open('POST', '/api/upload');
    xhr.timeout = 60000;
    xhr.upload.addEventListener('progress', event => {
        if (event.lengthComputable && event.total > 0) {
            const pct = (event.loaded / event.total) * 100;
            item.progress = pct;
            item.card.updateProgress?.(pct);
            if (item.claimedBySendId) _onQueuedAttachmentChanged(item.claimedBySendId);
        }
    });
    xhr.addEventListener('load', () => {
        if (item.xhr === xhr) item.xhr = null;
        if (item.cancelled || item.card?.cancelled) {
            item._resolveSettled(null);
            return;
        }
        let data = {};
        try { data = JSON.parse(xhr.responseText || '{}') || {}; } catch {}
        if (xhr.status < 200 || xhr.status >= 300) {
            let message = data.error || data.detail || `HTTP ${xhr.status}`;
            if (xhr.status === 413) {
                // nginx may return HTML or no body at its 500 MB proxy limit.
                const limit = String(message).match(/\b(\d+)\s*(?:MB|МБ)/i)?.[1] || 500;
                message = T('File is too large — limit {limit} MB', {limit});
            }
            const err = new Error(message);
            err.status = xhr.status;
            _handleUploadAttemptFailure(item, err);
            return;
        }
        if (!data.path) {
            const err = new Error('server returned no file path');
            err.transient = true;
            _handleUploadAttemptFailure(item, err);
            return;
        }
        item.status = 'uploaded';
        item.progress = 100;
        item.path = data.path;
        item.url = data.url || data.path;
        if (item.claimedBySendId) {
            _onQueuedAttachmentChanged(item.claimedBySendId);
        } else if (item.batch) {
            _flushComposerUploadBatch(item.batch);
        } else {
            _publishComposerUpload(item);
        }
        item._resolveSettled(data);
    });
    xhr.addEventListener('error', () => {
        if (item.xhr === xhr) item.xhr = null;
        const err = new Error('network error');
        err.transient = true;
        _handleUploadAttemptFailure(item, err);
    });
    xhr.addEventListener('abort', () => {
        if (item.xhr === xhr) item.xhr = null;
        if (item.cancelled || item.card?.cancelled) {
            item._resolveSettled(null);
        }
    });
    xhr.addEventListener('timeout', () => {
        if (item.xhr === xhr) item.xhr = null;
        const err = new Error('upload timed out');
        err.name = 'TimeoutError';
        err.transient = true;
        _handleUploadAttemptFailure(item, err);
    });
    try {
        xhr.send(formData);
    } catch (e) {
        if (item.xhr === xhr) item.xhr = null;
        e.transient = true;
        _handleUploadAttemptFailure(item, e);
    }
}

async function _uploadToChat(file, filename, uploadCard = null, batch = null) {
    const item = _createUploadQueueItem(file, filename, uploadCard, 'uploading', batch);
    _startUploadAttempt(item);
    return await item.settledPromise;
}

// Аплоад с машины юзера идёт на 53-82 КБ/с (замер оттуда же): типичный retina-скриншот
// 667 КБ ползёт 12 с, и это упирается в канал, а не в сервер — единственный способ
// ускорить — отправить меньше байтов. WebP q=0.9 даёт 354 КБ (1.9×) при PSNR 38.6 дБ:
// на кропе 1:1 текст неотличим от оригинала. Цифры — .orchestra/tasks/5/report.md.
// Только для вставки из буфера: дропнутый файл юзер выбрал сам, его формат не наш.
const _COMPRESS_MIN_BYTES = 100 * 1024;  // мельче — экономия секунды не стоит работы CPU

async function _compressScreenshot(file) {
    if (file.size < _COMPRESS_MIN_BYTES) return {blob: file, ext: 'png'};
    try {
        const bitmap = await createImageBitmap(file);
        const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
        canvas.getContext('2d').drawImage(bitmap, 0, 0);
        bitmap.close();
        const blob = await canvas.convertToBlob({type: 'image/webp', quality: 0.9});
        // Фото и мелкие картинки от WebP не выигрывают — тогда шлём как есть
        if (blob.size < file.size) return {blob, ext: 'webp'};
    } catch (error) {
        // Не ошибка юзера: файл всё равно уйдёт оригиналом, поэтому в консоль, не в UI
        console.warn('Screenshot compression skipped:', error.name, error.message);
    }
    return {blob: file, ext: 'png'};
}

async function handlePaste(e) {
    const items = e.clipboardData?.items;
    if (!items) return;
    for (const item of items) {
        if (!item.type.startsWith('image/')) continue;
        e.preventDefault();
        const file = item.getAsFile();
        if (!file) continue;
        _syncChatDropError();
        const pasteName = `paste-${Date.now()}`;
        const uploadCard = _showUploadingChip(file, `${pasteName}.png`);
        const queueItem = _createUploadQueueItem(file, `${pasteName}.png`, uploadCard, 'preparing');
        uploadCard.setUploading?.(0);
        void _trackUpload((async () => {
            const {blob, ext} = await _compressScreenshot(file);
            if (queueItem.cancelled || uploadCard.cancelled) {
                queueItem._resolveSettled(null);
                return null;
            }
            queueItem.file = blob;
            queueItem.filename = `${pasteName}.${ext}`;
            uploadCard.setFilename?.(queueItem.filename);
            queueItem.status = 'uploading';
            _startUploadAttempt(queueItem);
            return await queueItem.settledPromise;
        })());
        break;
    }
}

// Пока файл летит, показываем его же из памяти браузера — сеть для этого не нужна.
// Возвращает функцию снятия: сам узел + освобождение objectURL, чтобы не текла память.
function _showUploadingChip(file, filename = file.name || 'file') {
    let cardFilename = filename;
    const objectUrl = URL.createObjectURL(file);
    let objectUrlRevoked = false;
    const revokeObjectUrl = () => {
        if (objectUrlRevoked) return;
        objectUrlRevoked = true;
        URL.revokeObjectURL(objectUrl);
    };
    const container = _pastePreviewContainer();
    const wrap = document.createElement('div');
    wrap.className = 'upload-file-card is-uploading relative';
    wrap.dataset.fileName = cardFilename;
    wrap.dataset.uploadStatus = 'uploading';
    wrap.title = cardFilename;
    const isImage = /\.(png|jpe?g|gif|webp|svg)$/i.test(cardFilename) || file.type.startsWith('image/');
    let preview = null;
    if (isImage) {
        const img = document.createElement('img');
        img.src = objectUrl;
        img.className = 'paste-preview-image rounded border border-slate-700';
        img.width = 64;
        img.height = 64;
        img.alt = cardFilename;
        img.title = cardFilename;
        img.addEventListener('click', () => {
            if (wrap.dataset.fileUrl) _openAttachmentImage(wrap.dataset.fileUrl, wrap.dataset.filePath, img);
        });
        wrap.appendChild(img);
        preview = img;
    } else {
        const icon = document.createElement('span');
        icon.className = 'upload-file-icon';
        icon.textContent = _uploadFileIcon(cardFilename);
        icon.setAttribute('aria-hidden', 'true');
        wrap.appendChild(icon);
    }
    const body = document.createElement('div');
    body.className = 'upload-file-body';
    const name = document.createElement('span');
    name.className = 'upload-file-name';
    const nameStart = document.createElement('span');
    nameStart.className = 'upload-file-name-start';
    const nameEnd = document.createElement('span');
    nameEnd.className = 'upload-file-name-end';
    name.append(nameStart, nameEnd);
    name.title = cardFilename;
    const size = document.createElement('span');
    size.textContent = _fmtKb(file.size);
    size.className = 'upload-file-size';
    const download = document.createElement('a');
    download.href = objectUrl;
    download.download = cardFilename;
    download.textContent = '↓';
    download.className = 'upload-file-download';
    download.title = T('📥 download');
    download.setAttribute('aria-label', T('📥 download'));
    const progress = document.createElement('progress');
    progress.className = 'upload-progress';
    progress.max = 100;
    progress.value = 0;
    progress.setAttribute('aria-label', T('Uploading…'));
    const progressText = document.createElement('span');
    progressText.textContent = T('⏳ Uploading…');
    progressText.className = 'upload-progress-text';
    body.append(name, size, progress, progressText);
    wrap.appendChild(body);
    wrap.appendChild(download);
    // Keep cancel × as the FIRST <button> in .upload-file-card for DOM/test contract stability.
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '×';
    remove.title = T('Cancel upload');
    remove.setAttribute('aria-label', T('Cancel upload'));
    remove.className = 'upload-file-remove';
    wrap.appendChild(remove);
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.textContent = '↻';
    retry.title = T('Retry upload');
    retry.setAttribute('aria-label', T('Retry upload'));
    retry.className = 'upload-file-retry';
    retry.hidden = true;
    wrap.appendChild(retry);
    const updateName = () => {
        const dot = cardFilename.lastIndexOf('.');
        const ext = dot > 0 ? cardFilename.slice(dot) : '';
        const stem = ext ? cardFilename.slice(0, dot) : cardFilename;
        const charsPerLine = Math.max(10, Math.floor((body.clientWidth || 150) / 7.5));
        if (cardFilename.length <= charsPerLine) {
            name.classList.remove('is-long');
            nameStart.textContent = cardFilename;
            nameEnd.textContent = '';
        } else if (cardFilename.length <= charsPerLine * 2) {
            name.classList.remove('is-long');
            const firstLineLength = stem.length <= charsPerLine
                ? stem.length
                : stem.length - (charsPerLine - ext.length);
            nameStart.textContent = stem.slice(0, firstLineLength);
            nameEnd.textContent = `${stem.slice(firstLineLength)}${ext}`;
        } else {
            name.classList.add('is-long');
            nameStart.textContent = `${stem.slice(0, charsPerLine - 1)}…`;
            const suffixLength = Math.max(1, charsPerLine - ext.length - 1);
            nameEnd.textContent = `…${stem.slice(-suffixLength)}${ext}`;
        }
    };
    const nameObserver = new ResizeObserver(updateName);
    nameObserver.observe(body);
    updateName();
    container.appendChild(wrap);
    _updateUploadScrollHint(container);
    const cleanup = () => {
        const parent = wrap.parentElement;
        wrap.remove();
        nameObserver.disconnect();
        revokeObjectUrl();
        if (parent && parent.id === 'paste-preview') {
            if (!parent.children.length) parent.remove();
            else _updateUploadScrollHint(parent);
        }
    };
    cleanup.cancelled = false;
    cleanup.el = wrap;
    cleanup.objectUrl = objectUrl;
    cleanup.revokeObjectUrl = revokeObjectUrl;
    cleanup.detachFromComposer = () => {
        const parent = wrap.parentElement;
        if (parent) {
            wrap.remove();
            if (parent.id === 'paste-preview') {
                if (!parent.children.length) parent.remove();
                else _updateUploadScrollHint(parent);
            }
        }
    };
    cleanup.attachToComposer = () => {
        if (cleanup.cancelled) return;
        const host = _pastePreviewContainer();
        if (wrap.parentElement !== host) {
            host.appendChild(wrap);
            _updateUploadScrollHint(host);
        }
    };
    let retryHandler = null;
    let cancelHandler = null;
    cleanup.setRetryHandler = fn => { retryHandler = fn; };
    cleanup.setCancelHandler = fn => { cancelHandler = fn; };
    retry.addEventListener('click', () => { retryHandler?.(); });
    const removePath = () => {
        const path = wrap.dataset.filePath;
        if (!path) return;
        const input = $('#chat-input');
        input.value = input.value.split('\n').filter(line => line.trim() !== path.trim()).join('\n').trim();
        pastedImages = pastedImages.filter(url => url !== (wrap.dataset.fileUrl || path));
    };
    remove.addEventListener('click', () => {
        cleanup.cancelled = true;
        cleanup.abort?.();
        cancelHandler?.();
        removePath();
        cleanup();
    });
    cleanup.setUploading = (percent = 0) => {
        wrap.classList.remove('is-waiting-network', 'is-error', 'is-uploaded');
        wrap.classList.add('is-uploading');
        wrap.dataset.uploadStatus = 'uploading';
        progress.hidden = false;
        progressText.hidden = false;
        retry.hidden = true;
        const value = Math.max(0, Math.min(100, Number(percent) || 0));
        progress.value = value;
        progressText.textContent = value > 1
            ? T('⏳ Uploading… {percent}%', {percent: Math.round(value)})
            : T('⏳ Uploading…');
    };
    cleanup.setWaitingNetwork = () => {
        wrap.classList.remove('is-uploading', 'is-error', 'is-uploaded');
        wrap.classList.add('is-waiting-network');
        wrap.dataset.uploadStatus = 'waiting_network';
        progress.hidden = true;
        progressText.hidden = false;
        progressText.textContent = T('⏳ Waiting for network…');
        retry.hidden = false;
        wrap.title = `${cardFilename} — ${T('⏳ Waiting for network…')}`;
    };
    cleanup.updateProgress = percent => {
        const value = Math.max(0, Math.min(100, Number(percent) || 0));
        progress.value = value;
        progressText.textContent = value > 1
            ? T('⏳ Uploading… {percent}%', {percent: Math.round(value)})
            : T('⏳ Uploading…');
    };
    cleanup.setFilename = nextFilename => {
        cardFilename = String(nextFilename || cardFilename);
        wrap.dataset.fileName = cardFilename;
        name.title = cardFilename;
        wrap.title = cardFilename;
        updateName();
        iconIfNeeded();
        download.download = cardFilename;
    };
    cleanup.complete = (path, url) => {
        wrap.dataset.filePath = path;
        wrap.dataset.fileUrl = url;
        wrap.dataset.uploadStatus = 'uploaded';
        download.href = url;
        download.download = cardFilename;
        if (preview) preview.src = _imageCardUrl(url);
        wrap.classList.remove('is-uploading', 'is-waiting-network', 'is-error');
        wrap.classList.add('is-uploaded');
        progress.value = 100;
        progress.hidden = true;
        progressText.hidden = true;
        retry.hidden = true;
        remove.title = T('Delete file');
        revokeObjectUrl();
    };
    cleanup.fail = error => {
        wrap.classList.remove('is-uploading', 'is-waiting-network', 'is-uploaded');
        wrap.classList.add('is-error');
        wrap.dataset.uploadStatus = 'error';
        progress.hidden = true;
        progressText.textContent = T('Error: {message}', {message: error.message || error});
        progressText.hidden = false;
        retry.hidden = true;
        wrap.title = `${cardFilename}: ${error.message || error}`;
    };
    function iconIfNeeded() {
        const icon = wrap.querySelector('.upload-file-icon');
        if (icon) icon.textContent = _uploadFileIcon(cardFilename);
    }
    return cleanup;
}

function _uploadFileIcon(filename) {
    const ext = String(filename).split('.').pop().toLowerCase();
    if (ext === 'pdf') return '📕';
    if (['doc', 'docx', 'odt', 'rtf'].includes(ext)) return '📝';
    if (['xls', 'xlsx', 'csv', 'ods'].includes(ext)) return '📊';
    if (['ppt', 'pptx', 'odp'].includes(ext)) return '📽️';
    if (['ipynb'].includes(ext)) return '📓';
    if (['zip', '7z', 'rar', 'tar', 'gz', 'bz2'].includes(ext)) return '🗜️';
    if (['mp3', 'wav', 'ogg', 'm4a', 'flac', 'aac'].includes(ext)) return '🎵';
    if (['mp4', 'webm', 'mov', 'mkv'].includes(ext)) return '🎬';
    if (['js', 'ts', 'py', 'json', 'html', 'css', 'sh'].includes(ext)) return '💻';
    return '📄';
}

function _pastePreviewContainer() {
    let container = $('#paste-preview');
    if (!container) {
        container = document.createElement('div');
        container.id = 'paste-preview';
        container.className = 'upload-file-list';
        container.addEventListener('scroll', () => _updateUploadScrollHint(container));
        const inputRow = $('#chat-input').parentElement;
        inputRow.parentElement.insertBefore(container, inputRow);
    }
    return container;
}

function _updateUploadScrollHint(container) {
    container.classList.toggle(
        'has-more-below',
        container.scrollTop + container.clientHeight < container.scrollHeight - 2,
    );
}

function _openAttachmentImage(url, filePath, img) {
    const route = _localImageRoute(url);
    if (route) {
        openFilePreview(filePath || _localMediaPath(route), {imageSrc: url, sourceEl: img});
    } else if (filePath && !/^(?:data|blob):/i.test(url)) {
        openFilePreview(filePath, {sourceEl: img});
    } else {
        openImageLightbox(url, {sourceEl: img});
    }
}

function showImagePreview(url, filePath) {
    const container = _pastePreviewContainer();
    const wrap = document.createElement('div');
    wrap.className = 'relative';
    wrap.dataset.url = url;
    wrap.dataset.filePath = filePath || url;
    const route = _localImageRoute(url);
    const isImage = /^data:image\/|^blob:/i.test(url)
        || _FILE_PREVIEW_IMAGE_RE.test(route ? _localMediaPath(route) : (filePath || url).split(/[?#]/)[0]);
    if (isImage) {
        const img = document.createElement('img');
        img.className = 'paste-preview-image rounded border border-slate-700';
        img.width = 64;
        img.height = 64;
        img.alt = (filePath || url).split('/').pop() || T('Image preview');
        img.loading = 'lazy';
        img.style.cursor = 'pointer';
        img.addEventListener('click', () => _openAttachmentImage(url, filePath, img));
        img.src = _imageCardUrl(url);
        wrap.appendChild(img);
    } else {
        const name = (filePath || url).split('/').pop();
        const chip = document.createElement('div');
        chip.className = 'flex items-center gap-1 px-2 py-1 rounded border border-slate-700 text-xs text-slate-400 cursor-pointer hover:border-indigo-500';
        chip.style.maxWidth = '180px';
        chip.innerHTML = `<span>📄</span><span class="truncate">${DOMPurify.sanitize(name)}</span>`;
        chip.addEventListener('click', () => openFilePreview(filePath || url));
        wrap.appendChild(chip);
    }
    const rm = document.createElement('button');
    rm.className = 'absolute -top-1 -right-1 bg-red-600 text-white rounded-full w-4 h-4 text-xs leading-none';
    rm.textContent = '×';
    rm.addEventListener('click', () => {
        wrap.remove();
        pastedImages = pastedImages.filter(u => u !== url);
        const input = $('#chat-input');
        const removePath = filePath || url;
        input.value = input.value.split('\n').filter(line => line.trim() !== removePath.trim()).join('\n').trim();
        if (!container.children.length) container.remove();
        else _updateUploadScrollHint(container);
    });
    wrap.appendChild(rm);
    container.appendChild(wrap);
    _updateUploadScrollHint(container);
}

function clearPastePreview(options = {}) {
    pastedImages = [];
    if (options && options.preserveActiveUploads) {
        for (const item of _uploadItems) {
            if (!item.cancelled && !item.claimedBySendId) {
                item.card?.detachFromComposer?.();
            }
        }
    } else {
        _dismissFailedComposerUploads();
    }
    const el = $('#paste-preview');
    if (el) el.remove();
}



function _nativeVoiceAudioSrc(absPath) {
    if (!absPath) return '';
    const uploadsMatch = absPath.match(/\/data\/uploads\/([^\s/?#]+)/);
    if (uploadsMatch) return `/uploads/${encodeURIComponent(uploadsMatch[1])}`;
    return `/api/files/raw?path=${encodeURIComponent(absPath)}`;
}

function _extractNativeVoiceBadges(text) {
    if (!text || (text.indexOf('[voice:') === -1 && text.indexOf('[video_note:') === -1 && text.indexOf('[audio:') === -1)) {
        return {cleanText: text, items: []};
    }
    const items = [];
    let cleanText = text;
    const tagRe = /\[(voice|video_note|audio):\s*([^\]\n]+?)\]/g;
    cleanText = cleanText.replace(tagRe, (full, kind, inner) => {
        const isNative = inner.indexOf('(без Deepgram)') !== -1 || inner.indexOf('прослушай аудиофайл сам') !== -1;
        if (!isNative) return full;
        let audioPath = '';
        let label = '';
        if (kind === 'video_note') {
            const am = inner.match(/\|\s*audio:\s*(\/[^\s|]+\.ogg)/i);
            if (am) audioPath = am[1];
            const dm = inner.match(/\((\d+s)\)/);
            label = `🎬🎤 ${T('Video note')}${dm ? ` (${dm[1]})` : ''}`;
        } else if (kind === 'audio') {
            const pm = inner.match(/^(\/[^\s|]+)/);
            if (pm) audioPath = pm[1];
            const nm = inner.match(/\|\s*([^\s—]+(?:\s+[^\s—]+)*?)\s*(?:\(\d+s\))?\s*—/);
            const fname = nm ? nm[1].trim() : (audioPath ? audioPath.split('/').pop() : 'Audio');
            const dm = inner.match(/\((\d+s)\)/);
            label = `🎵 ${fname}${dm ? ` (${dm[1]})` : ''}`;
        } else {
            const pm = inner.match(/^(\/[^\s]+)/);
            if (pm) audioPath = pm[1];
            const dm = inner.match(/\((\d+s)\)/);
            label = `🎤 ${T('Voice message')}${dm ? ` (${dm[1]})` : ''}`;
        }
        items.push({kind, audioPath, label});
        return '';
    }).replace(/\n{3,}/g, '\n\n').trim();
    return {cleanText, items};
}

function _renderNativeVoiceBadges(container, items) {
    if (!items || !items.length) return;
    for (const item of items) {
        const card = document.createElement('div');
        card.className = 'chat-native-voice';
        const badge = document.createElement('div');
        badge.className = 'chat-native-voice-badge';
        badge.textContent = item.label;
        card.appendChild(badge);
        if (item.audioPath) {
            const audio = document.createElement('audio');
            audio.className = 'chat-native-voice-audio';
            audio.controls = true;
            audio.preload = 'none';
            audio.src = _nativeVoiceAudioSrc(item.audioPath);
            card.appendChild(audio);
        }
        container.appendChild(card);
    }
}

function renderImages(el, content) {
    const re = /(?:^|[\s:=\[("'`])(?:file:\/\/)?(\/(?!\/)[^\s<>"'`]+?\.(?:png|jpe?g|gif|webp|bmp|ico|svg|mp4|webm|mov|m4v))(?=$|[\s<>"'`,.;:!?)}\]])/gi;
    const paths = Array.from(content.matchAll(re), match => match[1]);
    if (!paths.length) return;

    const mediaUrl = (path) => path.startsWith('/uploads/') ? path : _sendFileRawUrl(path);
    const inlineImages = new Set(
        [...el.querySelectorAll('img[src]')].map(img => _fullQualityMediaUrl(img.getAttribute('src'))),
    );
    const matches = paths.filter(path => !inlineImages.has(mediaUrl(path)));
    if (!matches.length) return;

    const makeImage = (path, className = '', openOnClick = true) => {
        const previewClass = isVideoMedia(path) && className === 'chat-inline-image' ? 'chat-inline-video' : className;
        const media = createMediaPreview(mediaUrl(path), {className: previewClass, alt: path.split('/').pop() || '', openOnClick});
        media.fetchPriority = 'low';
        return media;
    };

    if (matches.length === 1) {
        const img = makeImage(matches[0], 'chat-inline-image');
        img.onerror = () => img.remove();
        el.appendChild(img);
        return;
    }

    const previewCount = 4;
    const gallery = document.createElement('section');
    gallery.className = 'chat-image-gallery';
    gallery.dataset.imageCount = String(matches.length);
    gallery.setAttribute('aria-label', T('Gallery: {n} photos', {n: matches.length}));

    const header = document.createElement('div');
    header.className = 'chat-image-gallery-header';
    const count = document.createElement('span');
    count.className = 'chat-image-gallery-count';
    count.textContent = T('📷 {n} photos', {n: matches.length});
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'chat-image-gallery-toggle';
    toggle.hidden = matches.length <= previewCount;
    header.append(count, toggle);

    const grid = document.createElement('div');
    grid.className = 'chat-image-gallery-grid';

    const renderGallery = (expanded) => {
        gallery.classList.toggle('is-expanded', expanded);
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.textContent = expanded ? T('Collapse') : T('Show all {n}', {n: matches.length});
        grid.replaceChildren();
        const shown = expanded ? matches : matches.slice(0, previewCount);
        shown.forEach((path, index) => {
            const thumb = document.createElement('button');
            thumb.type = 'button';
            thumb.className = 'chat-image-gallery-thumb';
            thumb.setAttribute('aria-label', T('Open photo {current} of {total}', {current: index + 1, total: matches.length}));
            const img = makeImage(path, '', false);
            img.alt = T('Photo {current} of {total}', {current: index + 1, total: matches.length});
            img.dataset.lightbox = '1';
            img.dataset.lightboxSrc = mediaUrl(path);
            img.onerror = () => thumb.remove();
            thumb.appendChild(img);

            const hiddenCount = matches.length - previewCount;
            const expandsGallery = !expanded && index === previewCount - 1 && hiddenCount > 0;
            if (expandsGallery) {
                const more = document.createElement('span');
                more.className = 'chat-image-gallery-more';
                more.textContent = `+${hiddenCount}`;
                thumb.appendChild(more);
                thumb.setAttribute('aria-label', T('Show remaining {n} photos', {n: hiddenCount}));
            }
            thumb.addEventListener('click', () => {
                if (expandsGallery) renderGallery(true);
                else openImageLightbox(mediaUrl(path), { sourceEl: img });
            });
            grid.appendChild(thumb);
        });
    };

    toggle.addEventListener('click', () => {
        renderGallery(!gallery.classList.contains('is-expanded'));
    });
    gallery.append(header, grid);
    renderGallery(false);
    el.appendChild(gallery);
}

function removeWaitingIndicator() {
    const el = $('#waiting-indicator');
    if (el) el.remove();
}

// Codex compaction (02.11): a compacting turn stays "running" for 1-4 minutes. The
// server attaches `compaction` ({kind, started_at} or null) to every stream event.
let _compactionState = null;
let _compactionClock = null;

function compactionIndicatorText(state, nowMs = Date.now()) {
    const started = Number(state?.started_at);
    const seconds = Number.isFinite(started) && started > 0
        ? Math.max(0, Math.floor(nowMs / 1000 - started)) : 0;
    return `🗜 ${T('Codex is compacting context · {seconds} s elapsed · usually 1–4 min', {seconds})}`;
}

function applyCompactionState(name, state) {
    if (name !== selectedAgent) return;
    _compactionState = state && typeof state === 'object' ? state : null;
    if (_compactionClock) clearInterval(_compactionClock);
    _compactionClock = null;
    const el = $('#compaction-indicator');
    if (!el) return;
    if (!_compactionState) {
        el.classList.add('hidden');
        el.textContent = '';
        return;
    }
    const paint = () => { el.textContent = compactionIndicatorText(_compactionState); };
    paint();
    el.classList.remove('hidden');
    _compactionClock = setInterval(paint, 1000);
}

// A sent message can wait behind an open tool, or before the turn produces anything.
// The server owns the start time, so the clock survives a reconnect or reload.
function applyPendingToolWait(name, state, serverTime) {
    if (name !== selectedAgent) return;
    let el = $('#tool-wait-indicator');
    if (!el) {
        const anchor = state && $('#compaction-indicator');
        if (!anchor) return;
        el = anchor.cloneNode(false);
        el.id = 'tool-wait-indicator';
        el.setAttribute('role', 'timer');
        el.removeAttribute('aria-live');
        anchor.after(el);
    }
    if (el._waitClock != null) clearInterval(el._waitClock);
    el._waitClock = null;
    if (!Number.isFinite(state?.waiting_since)) {
        el.classList.add('hidden');
        el.textContent = '';
        return;
    }
    const tool = state.tool_name && state.tool_name + (state.tool_count > 1 ? ` +${state.tool_count - 1}` : '');
    const offset = Number.isFinite(serverTime) ? serverTime - Date.now() / 1000 : 0;
    const paint = () => {
        const seconds = Math.max(0, Math.floor(Date.now() / 1000 + offset - state.waiting_since));
        const elapsed = [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, '0')).join(':');
        el.textContent = tool ? T('Waiting for {tool} to finish · {elapsed}', {tool, elapsed})
            : T('Message queued, waiting for the agent · {elapsed}', {elapsed});
    };
    paint();
    el.classList.remove('hidden');
    el._waitClock = setInterval(paint, 1000);
}

// Asks, never blocks: stopping restarts the compaction from scratch.
function confirmStopWhileCompacting() {
    return !_compactionState || confirm(T('Codex is compacting context now (usually 1–4 minutes). If you stop it, compaction starts over. Stop anyway?'));
}

let _stopAgentInFlight = false;
let _stopErrorToastTimer = null;

function _dismissStopErrorToast() {
    if (_stopErrorToastTimer) {
        clearTimeout(_stopErrorToastTimer);
        _stopErrorToastTimer = null;
    }
    const existing = document.getElementById('stop-error-toast');
    if (existing) existing.remove();
}

function _showStopErrorToast(message, onRetry) {
    _dismissStopErrorToast();
    const toast = document.createElement('div');
    toast.id = 'stop-error-toast';
    toast.className = 'stop-error-toast';
    toast.setAttribute('role', 'alert');

    const text = document.createElement('span');
    text.className = 'stop-error-toast-text';
    text.textContent = message;

    const actions = document.createElement('span');
    actions.className = 'stop-error-toast-actions';

    if (typeof onRetry === 'function') {
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'stop-error-toast-retry';
        retryBtn.textContent = T('Retry');
        retryBtn.addEventListener('click', () => {
            _dismissStopErrorToast();
            onRetry();
        });
        actions.appendChild(retryBtn);
    }

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'stop-error-toast-close';
    closeBtn.setAttribute('aria-label', T('Dismiss'));
    closeBtn.textContent = '✕';
    closeBtn.addEventListener('click', _dismissStopErrorToast);
    actions.appendChild(closeBtn);

    toast.append(text, actions);
    document.body.appendChild(toast);
    _stopErrorToastTimer = setTimeout(_dismissStopErrorToast, 12000);
}

function _syncStopButtonFromSessions(agentName = selectedAgent) {
    const btn = $('#stop-btn');
    if (!btn) return;
    btn.disabled = false;
    btn.textContent = T('Stop');
    if (!agentName) {
        btn.classList.add('hidden');
        return;
    }
    const sessions = typeof currentSessions !== 'undefined' && Array.isArray(currentSessions) ? currentSessions : [];
    const sess = sessions.find(s => s && s.name === agentName && (!currentScope || !s.scope || s.scope === currentScope));
    if (sess && sess.status) {
        updateStopButton(sess.status);
    }
}

async function stopAgent() {
    if (!selectedAgent || !currentScope || _stopAgentInFlight) return;
    if (!confirmStopWhileCompacting()) return;
    const targetAgent = selectedAgent;
    const targetScope = currentScope;
    const btn = $('#stop-btn');
    _stopAgentInFlight = true;
    _dismissStopErrorToast();
    if (btn) {
        btn.disabled = true;
        btn.textContent = T('Stopping…');
    }
    const url = `/api/sessions/${encodeURIComponent(targetAgent)}/interrupt`;
    let lastError = null;
    try {
        for (let attempt = 1; attempt <= 2; attempt++) {
            try {
                await api(url, {
                    method: 'POST',
                    body: JSON.stringify({ scope: targetScope }),
                    timeoutMs: 8000,
                });
                lastError = null;
                break;
            } catch (e) {
                if (Number(e?.status) === 404) {
                    // Agent already stopped/idle — not an error.
                    lastError = null;
                    break;
                }
                lastError = e;
                const transient = e?.name === 'TimeoutError'
                    || e?.name === 'TypeError'
                    || (Number(e?.status) >= 500 && Number(e?.status) < 600);
                if (!transient || attempt >= 2) break;
                await new Promise(resolve => setTimeout(resolve, 400));
            }
        }
        if (lastError) {
            console.warn(`stopAgent(${targetAgent}) failed:`, lastError);
            const detail = lastError?.message || lastError?.name || T('unknown error');
            _showStopErrorToast(
                T('Failed to stop {agent}: {error}', {agent: targetAgent, error: detail}),
                () => {
                    if (selectedAgent === targetAgent && currentScope === targetScope) {
                        void stopAgent();
                    }
                },
            );
        }
    } finally {
        _stopAgentInFlight = false;
        _syncStopButtonFromSessions(selectedAgent);
        if (typeof refreshSessions === 'function') {
            void refreshSessions({force: true});
        }
    }
}

function updateStopButton(status) {
    const btn = $('#stop-btn');
    if (!btn) return;
    if (!_stopAgentInFlight) {
        btn.disabled = false;
        btn.textContent = T('Stop');
    }
    if (status === 'running') {
        btn.classList.remove('hidden');
    } else {
        btn.classList.add('hidden');
    }
}

function _showImageOverlay(src, sourceEl = null) {
    if (typeof openImageLightbox === 'function') {
        openImageLightbox(src, sourceEl ? { sourceEl } : undefined);
        return;
    }
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.9);display:flex;align-items:center;justify-content:center;z-index:9999;cursor:pointer';
    const bigImg = document.createElement('img');
    bigImg.src = src;
    bigImg.style.cssText = 'max-width:90vw;max-height:90vh;object-fit:contain';
    overlay.appendChild(bigImg);
    overlay.addEventListener('click', () => overlay.remove());
    document.addEventListener('keydown', function esc(e) { if (e.key === 'Escape') { overlay.remove(); document.removeEventListener('keydown', esc); } });
    document.body.appendChild(overlay);
}

const _chatTimeFormats = new Map();
function _formatChatTime(date, seconds = false) {
    if (Number.isNaN(date.getTime())) return date.toString();
    const getLocale = typeof orchLocale === 'function' ? orchLocale : () => 'ru-RU';
    const key = getLocale() + (seconds ? ':seconds' : ':minutes');
    let format = _chatTimeFormats.get(key);
    if (!format) {
        const orchLocale = getLocale;
        format = new Intl.DateTimeFormat(orchLocale(), {
            hour: '2-digit', minute: '2-digit', hour12: false,
            ...(seconds ? {second: '2-digit'} : {}),
        });
        _chatTimeFormats.set(key, format);
    }
    return format.format(date);
}

function addTimestamp(el, ts) {
    if (!el || !ts || el.querySelector('.chat-time')) return;
    const d = new Date(ts);
    const local = _formatChatTime(d, true);
    const time = document.createElement('span');
    time.className = 'chat-time';
    time.textContent = local;
    el.appendChild(time);
}

function addCopyBtn(el, text) {
    if (!el || el.querySelector('.copy-btn')) return;
    el.style.position = 'relative';
    const btn = document.createElement('button');
    btn.className = 'copy-btn';
    btn.textContent = '📋';
    btn.addEventListener('click', (e) => {
        e.stopPropagation();
        // navigator.clipboard requires HTTPS — fallback for HTTP
        if (navigator.clipboard && window.isSecureContext) {
            navigator.clipboard.writeText(text);
        } else {
            const ta = document.createElement('textarea');
            ta.value = text; ta.style.cssText = 'position:fixed;left:-9999px';
            document.body.appendChild(ta); ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
        }
        btn.textContent = '✅';
        setTimeout(() => btn.textContent = '📋', 1500);
    });
    el.appendChild(btn);
}

let streamBubble = null;
let streamContent = '';
let streamPending = '';
let _streamRafId = null;
let _streamLastParse = 0;
let _streamDeferredFinal = null;
// Last text that closed a live stream bubble. Grok (and any async log writer) can deliver
// `turn ended` status before the matching `text` row; if we already finalized the stream,
// a second identical `text` must not paint a second bubble.
let _lastFinalizedStreamText = '';
let _lastFinalizedStreamHasLogId = false;
let _sealedStreamFragments = [];
let _renderedLogIds = new Set();
let _streamPacer = new LivePacer();  // paces bursty upstream text (live-activity.js)
const _RICH_BADGES = {
    ok: 'ok', green: 'ok', good: 'ok', success: 'ok', pass: 'ok',
    err: 'err', red: 'err', bad: 'err', fail: 'err', error: 'err', danger: 'err', crit: 'err',
    warn: 'warn', amber: 'warn', warning: 'warn', yellow: 'warn',
    info: 'info', blue: 'info',
    violet: 'violet', accent: 'violet', purple: 'violet',
    muted: 'muted', gray: 'muted', grey: 'muted',
    grad: 'grad',
};
const _RICH_CALLOUTS = {
    ok: ['ok', '✓', 'Success'],
    err: ['err', '×', 'Error'],
    warn: ['warn', '!', 'Warning'],
    info: ['info', 'ℹ', 'Info'],
    tip: ['ok', '✦', 'Tip'],
    note: ['info', 'ℹ', 'Note'],
    warning: ['warn', '!', 'Warning'],
    important: ['violet', '!', 'Important'],
    violet: ['violet', '!', 'Important'],
    muted: ['muted', '○', 'Muted'],
    caution: ['err', '!', 'Caution'],
};
const _RICH_INLINE_START = new RegExp(':(?:' + [...Object.keys(_RICH_BADGES), 'bar'].join('|') + ')\\[');
const _RICH_INLINE_LABEL = /(?:`[^`\r\n]+`|\[[^\[\]\r\n]+\]\((?:[^\s()<>]|\([^\s()<>]*\))+\)|[^\[\]\r\n`])+/;
const _RICH_INLINE = new RegExp(String.raw`^:([a-z]+)\[(${_RICH_INLINE_LABEL.source})\]`);
// At the live edge the last code span may still be open. Never synthesize a
// closing bracket in the source, which would also change escapes and code blocks.
const _RICH_INLINE_PREVIEW = new RegExp(String.raw`^:([a-z]+)\[((?:${_RICH_INLINE_LABEL.source})?(?:\x60[^\x60\r\n]*)?)$`);
const _RICH_TABLE_INLINE = new RegExp(String.raw`:[A-Za-z][\w-]*\[${_RICH_INLINE_LABEL.source}\]`, 'g');
const _RICH_TABLE_INLINE_START = /:[A-Za-z][\w-]*\[/;
const _RICH_INLINE_IN_LABEL = /(\\*):([a-z]+)\[((?:\[[^\[\]\r\n]+\]\((?:[^\s()\r\n<>]+|\([^\s()\r\n<>]*\))+\)|[^\[\]\r\n`])+)\]/g;
const _RICH_BAR = /^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*%?(?:\s*\|\s*(.*))?$/;
const _RICH_CALLOUT = new RegExp(
    String.raw`^( {0,3}>)[ \t]*\[!(${Object.keys(_RICH_CALLOUTS).join('|')})\](?:[ \t]+([^\n]*))?(?=\n|$)`,
    'i',
);
const _RICH_MD_LINK = /\[([^\[\]\r\n]+)\]\(((?:[^\s()\r\n<>]+|\([^\s()\r\n<>]*\))+)\)/g;
const _RICH_BARE_FILE_URI = /(?<!\w)(file:\/\/\/[^\s<>\]\)]+)/gi;
let _richMarkdownParser;

function _escRichAttr(s) {
    if (typeof _escAttrValue === 'function') return _escAttrValue(s);
    return String(s)
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

function _parseRichFileUri(rawUri) {
    if (typeof parseFileUri === 'function') return parseFileUri(rawUri);
    if (typeof rawUri !== 'string' || !/^file:\/\/\//i.test(rawUri.trim())) return null;
    let rest = rawUri.trim().replace(/^file:\/\//i, '');
    let startLine = null, endLine = null, linesLabel = '';
    const hashIdx = rest.indexOf('#');
    if (hashIdx >= 0) {
        const frag = rest.slice(hashIdx + 1);
        rest = rest.slice(0, hashIdx);
        const lm = /^L(\d+)(?:-L?(\d+))?$/i.exec(frag);
        if (lm) {
            startLine = Number(lm[1]);
            endLine = lm[2] && Number(lm[2]) >= startLine ? Number(lm[2]) : startLine;
            if (startLine >= 1) linesLabel = endLine > startLine ? `L${startLine}-L${endLine}` : `L${startLine}`;
        }
    }
    let decoded = rest;
    try { decoded = decodeURIComponent(rest); } catch {}
    if (!decoded.startsWith('/') || decoded.length < 2 || /[\x00-\x1f\x7f]/.test(decoded)) return null;
    return { path: decoded, startLine, endLine, linesLabel, title: linesLabel ? `${decoded} (${linesLabel})` : decoded };
}

function _formatRichFileAnchor(labelHtml, parsed, plainLabelText) {
    if (typeof formatFileRefAnchorHtml === 'function') {
        return formatFileRefAnchorHtml(labelHtml, parsed, plainLabelText);
    }
    const linesAttr = parsed.linesLabel ? ` data-file-lines="${_escRichAttr(parsed.linesLabel)}"` : '';
    const linesSuffix = (parsed.linesLabel && !new RegExp(`(?:#L|:L?|\\(\\s*L|\\bL)${parsed.startLine}(?:\\b|[-–])`, 'i').test(plainLabelText || ''))
        ? `<span class="file-ref-lines">${_escRichAttr(parsed.linesLabel)}</span>`
        : '';
    return `<a href="#" class="file-ref-link" data-file-path="${_escRichAttr(parsed.path)}"${linesAttr} title="${_escRichAttr(parsed.title)}">${labelHtml}${linesSuffix}</a>`;
}

function _formatRichEmphasis(text) {
    let escaped = _escHtml(text);
    escaped = escaped.replace(/\*\*([^\r\n*]+?)\*\*/g, '<strong>$1</strong>');
    escaped = escaped.replace(/(^|[^\w])\*([^\r\n*]+?)\*(?=[^\w]|$)/g, '$1<em>$2</em>');
    escaped = escaped.replace(/(^|[^\w])_([^\r\n_]+?)_(?=[^\w]|$)/g, '$1<em>$2</em>');
    return escaped;
}

function _normalizeCodeSpanInner(inner) {
    if (inner.length >= 2 && inner.startsWith(' ') && inner.endsWith(' ') && /[^ ]/.test(inner)) {
        return inner.slice(1, -1);
    }
    return inner;
}

function _matchSingleRichSemantic(text, raw = '') {
    if (typeof text !== 'string' || /[\r\n]/.test(text) || /[\r\n]/.test(raw)) {
        return null;
    }
    const candidate = text.trim();
    if (!candidate.startsWith(':') || !_RICH_INLINE_START.test(candidate)) {
        return null;
    }
    const match = _RICH_INLINE.exec(candidate);
    if (!match || match[0].length !== candidate.length) {
        return null;
    }
    const [, kind, rawLabel] = match;
    const label = rawLabel.trim();
    if (!label) return null;
    if (kind === 'bar') {
        return _RICH_BAR.test(label) ? {kind, label} : null;
    }
    return Object.hasOwn(_RICH_BADGES, kind) ? {kind, label} : null;
}

function _renderRichSemanticSpan(kind, label) {
    if (kind !== 'bar') {
        return `<span class="rich-badge rich-${_RICH_BADGES[kind]}">${_renderRichLabel(label, false)}</span>`;
    }
    const bar = _RICH_BAR.exec(label);
    if (!bar) return _escHtml(label);
    const pct = Math.max(0, Math.min(100, Number(bar[1])));
    const tone = pct >= 85 ? 'err' : pct >= 60 ? 'warn' : 'ok';
    const caption = bar[2] ? ` · ${_escHtml(bar[2])}` : '';
    return `<span class="rich-bar rich-${tone}"><progress max="100" value="${pct}" aria-hidden="true"></progress><span>${pct}%${caption}</span></span>`;
}

function _renderRichLabel(label, allowBadges = true) {
    const codes = [];
    const rawCodes = [];
    const rawCodeSpans = [];
    let work = label.replace(/(?<!`)(`+)(?!`)([^\r\n]+?)(?<!`)\1(?!`)/g, (full, _, rawInner) => {
        const inner = _normalizeCodeSpanInner(rawInner);
        const semantic = allowBadges ? _matchSingleRichSemantic(inner, full) : null;
        const rendered = semantic
            ? _renderRichSemanticSpan(semantic.kind, semantic.label)
            : `<code>${_escHtml(inner)}</code>`;
        const idx = codes.push(rendered) - 1;
        rawCodes.push(inner);
        rawCodeSpans.push(full);
        return `\u0000CODE${idx}\u0000`;
    });
    const badges = [];
    if (allowBadges && _RICH_INLINE_START.test(work)) {
        work = work.replace(_RICH_INLINE_IN_LABEL, (full, slashes, kind, rawInner) => {
            if (kind !== 'bar' && !Object.hasOwn(_RICH_BADGES, kind)) {
                return full;
            }
            if (slashes.length % 2 === 1) {
                return slashes.slice(0, -1) + full.slice(slashes.length);
            }
            const restored = rawInner.replace(/\u0000CODE(\d+)\u0000/g, (__, i) => rawCodeSpans[Number(i)]);
            const idx = badges.push(_renderRichSemanticSpan(kind, restored.trim())) - 1;
            return `${slashes}\u0000BADGE${idx}\u0000`;
        });
    }
    const links = [];
    work = work.replace(_RICH_MD_LINK, (_, rawText, rawUrl) => {
        const labelHtml = _formatRichEmphasis(rawText).replace(/\u0000CODE(\d+)\u0000/g, (__, i) => codes[Number(i)]);
        const plainLabel = rawText.replace(/\u0000CODE(\d+)\u0000/g, (__, i) => rawCodes[Number(i)]);
        const trimmedUrl = rawUrl.trim();
        let anchorHtml = null;
        if (/^file:\/\/\//i.test(trimmedUrl)) {
            const parsed = _parseRichFileUri(trimmedUrl);
            anchorHtml = parsed ? _formatRichFileAnchor(labelHtml, parsed, plainLabel) : labelHtml;
        } else if (/^https?:\/\/[^\s<>]+$/i.test(trimmedUrl) && !/[\x00-\x1f\x7f]/.test(trimmedUrl)) {
            anchorHtml = `<a href="${_escRichAttr(trimmedUrl)}" target="_blank" rel="noopener">${labelHtml}</a>`;
        } else {
            anchorHtml = labelHtml;
        }
        const idx = links.push(anchorHtml) - 1;
        return `\u0000LINK${idx}\u0000`;
    });
    work = work.replace(_RICH_BARE_FILE_URI, (rawMatch) => {
        let cleanMatch = rawMatch;
        let trailing = '';
        const punctM = /[.,;:!?'")\]}]+$/.exec(cleanMatch);
        if (punctM) {
            trailing = punctM[0];
            cleanMatch = cleanMatch.slice(0, -trailing.length);
        }
        const parsed = _parseRichFileUri(cleanMatch);
        if (!parsed) return rawMatch;
        const idx = links.push(_formatRichFileAnchor(_escHtml(parsed.path), parsed, parsed.path)) - 1;
        return `\u0000LINK${idx}\u0000${trailing}`;
    });
    let escaped = _formatRichEmphasis(work);
    escaped = escaped.replace(/\u0000BADGE(\d+)\u0000/g, (_, i) => badges[Number(i)]);
    escaped = escaped.replace(/\u0000LINK(\d+)\u0000/g, (_, i) => links[Number(i)]);
    return escaped.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codes[Number(i)]);
}

function _tokenizeRichTable(src) {
    const tableMatch = this.rules.block.table.exec(src);
    if (!tableMatch || !this.rules.other.tableDelimiter.test(tableMatch[2])) return;

    // Marked splits cells before inline parsing and strips one backslash from
    // escaped pipes. Add that escape only where the inline label needs it.
    const escaped = tableMatch[0].replace(_RICH_TABLE_INLINE, span => span.replace(/\\+\|?|\|/g, match => (
        match.endsWith('|') && match.length % 2 === 1 ? '\\' + match : match
    )));
    const token = marked.Tokenizer.prototype.table.call(this, escaped);
    if (token) token.raw = tableMatch[0];
    return token;
}

function renderRichMarkdown(text, live = false) {
    if (!_RICH_INLINE_START.test(text) && !text.includes('[!')) {
        const options = text.includes('|') && _RICH_TABLE_INLINE_START.test(text)
            ? {tokenizer: Object.assign(new marked.Tokenizer(), {table: _tokenizeRichTable})}
            : undefined;
        const parsed = marked.parse(text, options);
        return typeof _sanitizeHtmlForMarkdown === 'function'
            ? _sanitizeHtmlForMarkdown(parsed)
            : DOMPurify.sanitize(parsed);
    }

    // Keep the extension local to chat. Marked's lexer owns code, escapes and nesting.
    _richMarkdownParser ??= new marked.Marked({
        extensions: [{
            name: 'chatSemantic',
            level: 'inline',
            start(src) { return src.search(_RICH_INLINE_START); },
            tokenizer(src) {
                let match = _RICH_INLINE.exec(src);
                if (!match && src.startsWith(':') && this.lexer.options.liveSource?.endsWith(src)) {
                    match = _RICH_INLINE_PREVIEW.exec(src);
                    if (match?.[1] === 'bar') return;
                }
                if (!match) return;
                const [, kind, label] = match;
                if (kind === 'bar' || Object.hasOwn(_RICH_BADGES, kind)) {
                    return {type: 'chatSemantic', raw: match[0], kind, label: label.trim()};
                }
            },
            renderer({kind, label}) {
                return _renderRichSemanticSpan(kind, label);
            },
        }],
        tokenizer: {
            table: _tokenizeRichTable,
            blockquote(src) {
                const header = _RICH_CALLOUT.exec(src);
                if (!header) return false;
                const [rawHeader, prefix, kind, title] = header;
                // Feed a blank first line to Marked's quote lexer so it parses the
                // body normally. Restore the consumed source for the outer lexer.
                const quote = marked.Tokenizer.prototype.blockquote.call(
                    this, prefix + src.slice(rawHeader.length),
                );
                quote.raw = rawHeader + quote.raw.slice(prefix.length);
                quote.callout = _RICH_CALLOUTS[kind.toLowerCase()];
                quote.title = title?.trim();
                return quote;
            },
        },
        renderer: {
            blockquote({tokens, callout, title}) {
                if (!callout) return false;
                const [tone, icon, defaultTitle] = callout;
                return `<div class="rich-callout rich-${tone}"><div class="rich-callout-title"><span aria-hidden="true">${icon}</span> ${_renderRichLabel(title || T(defaultTitle))}</div><div class="rich-callout-body">${this.parser.parse(tokens)}</div></div>\n`;
            },
            codespan({text, raw}) {
                const semantic = _matchSingleRichSemantic(text, raw);
                if (semantic) {
                    return _renderRichSemanticSpan(semantic.kind, semantic.label);
                }
                return false;
            },
        },
    });
    const html = _richMarkdownParser.parse(text, {
        liveSource: live ? text : null,
        breaks: marked.defaults.breaks,
        gfm: marked.defaults.gfm,
    });
    if (typeof autolinkText === 'function') {
        return autolinkText(_sanitizeHtmlForMarkdown(html));
    }
    return DOMPurify.sanitize(html);
}

// Only generated answers use this path. Reports, prompts and file previews
// always use renderRichMarkdown directly. Return prose for image discovery.
function _setAssistantMarkdown(el, text, live = false, truncated = false) {
    if (typeof window.setRichMarkdown === 'function') {
        return window.setRichMarkdown(el, text, {allowVisuals: true, live, truncated}) ?? text;
    }
    el.innerHTML = renderRichMarkdown(text, live);
    return text;
}

const _STREAM_PARSE_INTERVAL = 50;  // ms between Markdown renders

function _selectionTouchesStream() {
    if (!streamBubble?.isConnected) return false;
    const selection = window.getSelection();
    return !!selection && !selection.isCollapsed && selection.rangeCount > 0
        && selection.getRangeAt(0).intersectsNode(streamBubble);
}

function _finalizeStreamBubble(finalText, ts, payload) {
    streamBubble.classList.remove('streaming');
    _setAssistantMarkdown(streamBubble, finalText, false, Boolean(payload?.trunc));
    if (payload?.trunc) _attachTruncNotice(streamBubble, payload, 'text', ts);
    addCopyBtn(streamBubble, finalText);
    addTimestamp(streamBubble, ts);
    streamBubble.dataset.chatTimelineType = 'text';
    if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
    if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
    _lastFinalizedStreamText = _lastFinalizedStreamHasLogId ? '' : (finalText || '');
    _lastFinalizedStreamHasLogId = false;
    streamBubble = null;
    streamContent = '';
    streamPending = '';
    _streamDeferredFinal = null;
}

function _completeStreamBubble(content, ts, payload) {
    _streamFlush();
    const finalText = content || streamContent;
    if (_selectionTouchesStream()) {
        _streamDeferredFinal = { finalText, ts, payload };
        return;
    }
    _finalizeStreamBubble(finalText, ts, payload);
}

function _resumeStreamAfterSelection() {
    if (_selectionTouchesStream()) return;
    if (_streamDeferredFinal) {
        const deferred = _streamDeferredFinal;
        _streamDeferredFinal = null;
        _finalizeStreamBubble(deferred.finalText, deferred.ts, deferred.payload);
    } else if (streamPending && !_streamRafId) {
        _streamRafId = requestAnimationFrame(_streamRenderTick);
    }
}

document.addEventListener('selectionchange', _resumeStreamAfterSelection);

function _streamRenderTick() {
    _streamRafId = null;
    if (!streamBubble || !streamPending) return;
    if (_selectionTouchesStream()) return;
    const chat = $('#chat');
    const wasAtBottom = _chatAtBottom(chat);
    // Resync the pacer when streamPending was filled without a push (a reset or a direct
    // assignment); otherwise its target stays below the backlog and the RAF loop never drains it.
    const total = streamContent.length + streamPending.length;
    if (_streamPacer.target < total) _streamPacer.push(total, performance.now());
    const chunkSize = Math.max(0, _streamPacer.step(performance.now()) - streamContent.length);
    const chunk = streamPending.slice(0, chunkSize);
    streamPending = streamPending.slice(chunkSize);
    streamContent += chunk;
    const now = performance.now();
    const sinceLastParse = now - _streamLastParse;
    if (sinceLastParse >= _STREAM_PARSE_INTERVAL || !streamPending) {
        _streamLastParse = now;
        _setAssistantMarkdown(streamBubble, streamContent, true, streamBubble._streamTruncated);
    }
    // Typing cursor — remove stale one before adding
    const oldCur = streamBubble.querySelector('.typing-cursor');
    if (oldCur) oldCur.remove();
    const lastEl = streamBubble.querySelector(':scope > :last-child') || streamBubble;
    const cur = document.createElement('span');
    cur.className = 'typing-cursor';
    cur.textContent = '▍';
    // A card can survive the final parse, so keep the transient cursor outside it.
    (lastEl.classList?.contains('viz-card') ? streamBubble : lastEl).appendChild(cur);
    const canFollow = wasAtBottom
        && (typeof _chatFollow === 'undefined' || _chatFollow)
        && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible());
    if (canFollow) chat.scrollTo({ top: chat.scrollHeight, behavior: 'smooth' });
    else _markChatHasNewBelow();
    if (streamPending) _streamRafId = requestAnimationFrame(_streamRenderTick);
}

function _streamFlush() {
    if (_streamRafId) { cancelAnimationFrame(_streamRafId); _streamRafId = null; }
    if (streamPending) {
        streamContent += streamPending;
        streamPending = '';
    }
    _streamPacer.flush();
}

function _sealLiveStreamForChronologicalEntry(chat) {
    const targetChat = chat || (typeof _chatRoot === 'function' ? _chatRoot() : $('#chat'));
    if (targetChat && typeof _sealPrecedingLiveAcpSegments === 'function') {
        _sealPrecedingLiveAcpSegments(targetChat, '');
    }
    if (!streamBubble) return;
    if (targetChat && streamBubble.parentNode !== targetChat) return;
    if (_streamDeferredFinal) {
        _finalizeStreamBubble(_streamDeferredFinal.finalText, _streamDeferredFinal.ts, _streamDeferredFinal.payload);
        return;
    }
    _streamFlush();
    const text = streamContent || '';
    const hasContent = Boolean(text.trim()) || Boolean(
        streamBubble.textContent && streamBubble.textContent.replace(/▍/g, '').trim()
    );
    const bubble = streamBubble;
    streamBubble = null;
    streamContent = '';
    streamPending = '';
    _streamDeferredFinal = null;
    if (!hasContent) {
        window.disposeVisuals?.(bubble);
        bubble.remove();
        return;
    }
    bubble.classList.remove('streaming');
    const oldCur = bubble.querySelector('.typing-cursor');
    if (oldCur) oldCur.remove();
    const id = bubble.dataset.segmentId;
    // The durable row can still replace either kind of sealed draft.
    _setAssistantMarkdown(bubble, text, true, bubble._streamTruncated);
    bubble.dataset.chatTimelineType = 'text';
    // A runtime segment can still receive deltas and its authoritative row.
    // Only anonymous streams need the cumulative-prefix heuristic.
    if (id) _acpSegments.set(id, {node: bubble, content: text, final: false});
    else _sealedStreamFragments.push({ node: bubble, text });
    if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
    if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
}

function _renderJsonGrid(obj, container, maxDepth, options) {
    if (maxDepth === undefined) maxDepth = 2;
    const headerDesc = options?.headerDesc || '';
    const grid = document.createElement('div');
    grid.style.cssText = 'display:grid;grid-template-columns:auto 1fr;gap:1px 10px;font-size:10px;align-items:baseline';
    const entries = Object.entries(obj);
    for (const [key, val] of entries) {
        if (key === 'system_prompt' || key === 'error_trace' || key === '_codex_item_id') continue;
        if (options && key === 'toolSummary' && (_sameToolText(val, headerDesc) || _sameToolText(val, obj.description))) continue;
        if (options && key === 'description' && _sameToolText(val, headerDesc)) continue;
        const keyEl = document.createElement('span');
        keyEl.style.cssText = 'color:var(--ink-dim);white-space:nowrap;font-family:monospace';
        keyEl.textContent = key;
        grid.appendChild(keyEl);
        const valEl = document.createElement('span');
        valEl.style.cssText = 'overflow:hidden;text-overflow:ellipsis;overflow-wrap:anywhere;min-width:0';
        if (val === null || val === undefined) {
            valEl.textContent = 'null';
            valEl.style.color = '#6b7280';
        } else if (typeof val === 'boolean') {
            valEl.textContent = String(val);
            valEl.style.color = val ? '#22c55e' : '#ef4444';
        } else if (typeof val === 'number') {
            valEl.textContent = String(val);
            valEl.style.color = '#eab308';
        } else if (typeof val === 'string') {
            const MAX_STR = 150;
            const short = val.length > MAX_STR ? val.slice(0, MAX_STR) + '…' : val;
            valEl.textContent = short;
            valEl.style.color = '#cbd5e1';
            if (val.length > MAX_STR) {
                valEl.style.cursor = 'pointer';
                valEl.title = T('Click to expand');
                let _strExp = false;
                valEl.addEventListener('click', (e) => {
                    e.stopPropagation();
                    _strExp = !_strExp;
                    valEl.textContent = _strExp ? val : short;
                });
            }
        } else if (Array.isArray(val)) {
            if (val.length === 0) {
                valEl.textContent = '[]';
                valEl.style.color = '#6b7280';
            } else if (val.every(v => typeof v === 'string' || typeof v === 'number')) {
                const arrStr = val.join(', ');
                valEl.textContent = arrStr.length > 120 ? arrStr.slice(0, 120) + '…' : arrStr;
                valEl.style.color = '#cbd5e1';
            } else {
                valEl.textContent = `[${val.length} items]`;
                valEl.style.color = '#38bdf8';
                valEl.style.cursor = 'pointer';
                let _arrExp = false;
                valEl.addEventListener('click', (e) => {
                    e.stopPropagation();
                    _arrExp = !_arrExp;
                    if (_arrExp) {
                        valEl.textContent = '';
                        const pre = document.createElement('pre');
                        pre.style.cssText = 'font-size:10px;color:var(--ink-muted);margin:0;white-space:pre-wrap;overflow-wrap:anywhere;max-height:200px;overflow-y:auto';
                        pre.textContent = JSON.stringify(val, null, 2);
                        valEl.appendChild(pre);
                    } else {
                        valEl.textContent = `[${val.length} items]`;
                    }
                });
            }
        } else if (typeof val === 'object' && maxDepth > 0) {
            const subKeys = Object.keys(val);
            if (subKeys.length <= 4) {
                const sub = document.createElement('div');
                _renderJsonGrid(val, sub, maxDepth - 1);
                valEl.textContent = '';
                valEl.appendChild(sub);
            } else {
                valEl.textContent = `{${subKeys.length} keys}`;
                valEl.style.color = '#38bdf8';
                valEl.style.cursor = 'pointer';
                let _objExp = false;
                valEl.addEventListener('click', (e) => {
                    e.stopPropagation();
                    _objExp = !_objExp;
                    if (_objExp) {
                        valEl.textContent = '';
                        const pre = document.createElement('pre');
                        pre.style.cssText = 'font-size:10px;color:var(--ink-muted);margin:0;white-space:pre-wrap;overflow-wrap:anywhere;max-height:200px;overflow-y:auto';
                        pre.textContent = JSON.stringify(val, null, 2);
                        valEl.appendChild(pre);
                    } else {
                        valEl.textContent = `{${subKeys.length} keys}`;
                    }
                });
            }
        } else {
            valEl.textContent = JSON.stringify(val);
            valEl.style.color = '#94a3b8';
        }
        grid.appendChild(valEl);
    }
    container.appendChild(grid);
    return grid;
}

function buildCompactToolLine(type, content, ts, payload) {
    const pendingInput = _pendingAcpToolInputs.get(payload?.tool_use_id);
    if (type === 'tool' && pendingInput) {
        _pendingAcpToolInputs.delete(payload.tool_use_id);
        content = pendingInput.content; payload = {...payload, ...pendingInput.payload};
    }
    const line = document.createElement('div');
    line.className = 'flex items-center gap-2 text-xs py-0.5 px-2 cursor-pointer rounded group';
    line.style.color = '#64748b';

    if (type === 'tool') {
        const split = splitToolCallContent(content);
        const rawArgSource = (payload?.raw_input && typeof payload.raw_input === 'object' && !Array.isArray(payload.raw_input) && (payload?.trunc || payload?.projection))
            ? payload.raw_input
            : split.body;
        const {name: rawName, body, summary} = normalizeToolCall(
            payload?.tool_name || split.name,
            rawArgSource);
        let icon = toolIcon(rawName);
        const short = toolShortName(rawName);
        let desc = summary || '';
        if (!desc) {
            try { desc = JSON.parse(body).description || ''; } catch {}
        }

        let preview = body;
        const _safeTaskFilter = (value) => typeof value === 'string' && value.length <= 32 && !/[<>\"'`]/.test(value);
        const _taskListFilter = (parsedObj) => {
            const parts = [parsedObj.status, parsedObj.project, parsedObj.assignee]
                .map((value) => (typeof value === 'string' ? value.trim() : ''))
                .filter((value) => value && _safeTaskFilter(value));
            return parts.length > 0 ? parts.join(', ') : '';
        };
        try {
            const parsed = JSON.parse(body);
            if (rawName === NOTIFY_USER_TOOL) preview = `🔔 ${parsed.reason || T('calling')}`;
            else if (rawName === 'mcp__orchestra__spawn_worker') {
                icon = '👶';
                const role = parsed.role ? ` · ${T(parsed.role)}` : '';
                const task = parsed.task_id ? ` · #${taskNum(parsed.task_id)}` : '';
                preview = `→ ${parsed.name || '?'} · ${_modelLabel(parsed.model || 'claude-sonnet-5-6[1m]')}${role}${task}`;
            }
            else if (rawName === 'mcp__orchestra__send_message') {
                icon = '✉️';
                const message = typeof parsed.message === 'string' ? parsed.message : '';
                preview = `→ ${parsed.to || '?'} · ${message.length} ${T('chars')}`;
            }
            else if (rawName === 'mcp__orchestra__task_create') {
                icon = '📋';
                const priority = parsed.priority != null ? ` · ${T('priority')} ${parsed.priority}` : '';
                preview = `${T('creates task')} «${typeof parsed.title === 'string' ? parsed.title : '?'}»${priority}`;
            }
            else if (rawName === 'mcp__orchestra__task_update') {
                icon = '✏️';
                const status = typeof parsed.status === 'string' && parsed.status ? ` · ${T('status')} ${parsed.status}` : '';
                preview = `${T('updates task')} #${taskNum(parsed.par) || '?'}${status}`;
            }
            else if (rawName === 'mcp__websearch__search' || rawName === 'mcp__websearch__search_web' || rawName === 'WebSearch') preview = codexWebSearchCompactLabel(codexWebSearchSpec(parsed));
            else if (rawName === 'ToolSearch') preview = `🔍 ${parsed.query || ''}`;
            else if (rawName === 'mcp__orchestra__report_bug') preview = `🐛 ${parsed.title || '?'}`;
            else if (rawName === 'mcp__orchestra__send_file') preview = `📎 ${(parsed.path || '').split('/').pop() || '?'}`;
            else if (rawName === 'mcp__orchestra__send_files') {
                const paths = Array.isArray(parsed.paths) ? parsed.paths : [];
                preview = T('📎 {n} files', {n: paths.length});
            }
            else if (rawName === 'mcp__orchestra__kill_worker') preview = `💀 ${T('Kill')}: ${parsed.name || '?'}`;
            else if (rawName === 'mcp__orchestra__stop_worker') preview = `⏸️ ${T('Stop')}: ${parsed.name || '?'}`;
            else if (rawName === 'mcp__orchestra__get_worker_logs') preview = `📋 ${T('Logs')}: ${parsed.name || '?'} (${parsed.limit || 20})`;
            else if (rawName === 'mcp__orchestra__get_worker_info') preview = `🤖 ${T('Info')}: ${parsed.name || '?'}`;
            else if (rawName === 'mcp__orchestra__list_agents') preview = `🎼 ${T('Agents')}`;
            else if (rawName === 'mcp__orchestra__list_orchestrators') preview = `🎯 ${T('Orchestrators')}`;
            else if (rawName === 'mcp__orchestra__compact_worker') preview = `🗜 ${T('Compact')}: ${parsed.name || '?'}`;
            else if (rawName === 'mcp__orchestra__rename_worker') preview = `✏️ ${parsed.old_name || '?'} → ${parsed.new_name || '?'}`;
            else if (rawName === 'mcp__orchestra__change_worker_model') preview = `🔄 ${parsed.name || '?'} → ${parsed.model || '?'}`;
            else if (rawName === 'mcp__orchestra__update_worker_description') preview = `✏️ ${parsed.name || '?'} — ${T('description')}`;
            else if (rawName === 'mcp__orchestra__merge_worker') preview = `🔀 ${T('Merge')}: ${parsed.name || '?'}`;
            else if (rawName === 'Glob') preview = `🔎 ${parsed.pattern || '?'}`;
            else if (rawName === 'TodoWrite') {
                const _tds = Array.isArray(parsed.todos) ? parsed.todos : [];
                const _dn = _tds.filter(t => t.status === 'completed').length;
                const _cur = _tds.find(t => t.status === 'in_progress');
                preview = `📝 ${_dn}/${_tds.length} ${T('todos')}${_cur ? ' · ' + String(_cur.content || '').slice(0, 40) : ''}`;
            }
            else if (rawName === 'Review') preview = `🧠 ${(parsed.focus || 'review').slice(0, 60)}`;
            else if (rawName === 'Skill') preview = `⚡ ${parsed.skill || '?'}`;
            else if (rawName === 'FileChange') {
                const changes = parsed.changes || [];
                preview = T('📝 {n} files', {n: changes.length});
            }
            else if (rawName === 'ViewImage') preview = `🖼 ${(parsed.file_path || '').split('/').pop() || T('image')}`;
            else if (rawName === 'ImageGeneration') preview = T('🎨 generating image');
            else if (rawName === 'Sleep') preview = `⏱ ${Math.round((parsed.duration_ms || 0) / 1000)}s`;
            else if (rawName === 'mcp__orchestra__task_list') {
                const _fl = _taskListFilter(parsed);
                preview = `${T('reads task list')}${_fl ? ` (${_fl})` : ''}`;
            } else if (rawName === 'mcp__orchestra__task_get') preview = `${T('reads task')} #${taskNum(parsed.par) || '?'}`;
            else if (rawName === 'mcp__orchestra__bg_create') { const _bi = _JOB_ICONS[parsed.type]||'⚙️'; preview = `${_bi} ${T('BG')}: ${parsed.type||'?'} ${parsed.message ? '"'+parsed.message.slice(0,30)+'"' : ''}`; }
            else if (rawName === 'mcp__orchestra__bg_list') preview = `📊 ${T('BG Jobs')}`;
            else if (rawName === 'mcp__orchestra__bg_cancel') preview = `⏹ ${T('Cancel job')} ${(parsed.job_id||'').slice(0,8)}`;
            else if (rawName === 'WebFetch' || rawName === 'mcp__websearch__web_fetch') { let _d = '?'; try { _d = new URL(parsed.url).hostname; } catch {} preview = `🌐 ${_d}`; }
            else if (parsed.file_path) preview = displayRepoPath(parsed.file_path) + (parsed.offset ? ` :${parsed.offset}` : '') + (parsed.limit ? T(' ({n} lines)', {n: parsed.limit}) : '');
            else if (parsed.command) preview = parsed.command;
            else if (parsed.pattern) preview = parsed.pattern;
            else if (parsed.path) preview = parsed.path;
            else if (parsed.message) preview = parsed.message;
            else if (parsed.content) preview = parsed.content.slice(0, 80);
            else {
                const rest = {};
                for (const [k, v] of Object.entries(parsed)) {
                    if (k === 'toolSummary' && (_sameToolText(v, desc) || _sameToolText(v, parsed.description))) continue;
                    if (k === 'description' && _sameToolText(v, desc)) continue;
                    rest[k] = v;
                }
                preview = Object.keys(rest).length ? JSON.stringify(rest).slice(0, 80) : '';
            }
        } catch {
            preview = rawName === 'WebSearch'
                ? `🌐 "${body.slice(0, 120)}"`
                : body.slice(0, 120);
        }

        const isOrch = rawName.startsWith('mcp__orchestra__');
        if (payload?.trunc && payload?.id) {
        const fullBtn = document.createElement('button');
        fullBtn.type = 'button';
        fullBtn.className = 'text-xs mt-1';
        fullBtn.style.cssText = 'color:var(--accent-alt);background:transparent;border:0;padding:0;cursor:pointer';
        fullBtn.textContent = T('▼ Load full call');
        fullBtn.addEventListener('click', async (e) => {
            e.stopPropagation();
            try {
                const r = await fetch(`/api/logs/${encodeURIComponent(payload.id)}`);
                if (!r.ok) return;
                const fullRow = await r.json();
                const rep = document.createElement('div');
                rep.className = div.className;
                _renderFullToolCall(fullRow.content || content, {...payload, ...fullRow, trunc: 0, projection: null}, rep);
                div.replaceWith(rep);
            } catch {}
        });
        div.appendChild(fullBtn);
    }
    if (isOrch) {
            icon = '🎼';
            try { preview = _orchestraCompactPreview(rawName, JSON.parse(body), desc); }
            catch { preview = _orchestraToolTitle(rawName); }
        }
        const nameColor = isOrch ? '#a78bfa' : '#38bdf8';

        const iconSpan = document.createElement('span');
        iconSpan.textContent = icon;
        iconSpan.style.minWidth = '1.2em';

        const nameSpan = document.createElement('span');
        nameSpan.textContent = isOrch ? T('Orchestra') : short;
        nameSpan.style.color = nameColor;
        nameSpan.style.minWidth = 'max-content';

        const descSpan = document.createElement('span');
        descSpan.className = 'shrink-0';
        descSpan.dataset.i18nSkip = '1';  // описание вызова пишет модель
        descSpan.style.color = '#64748b';
        descSpan.textContent = desc ? `— ${desc}` : '';

        const previewSpan = document.createElement('span');
        previewSpan.className = 'truncate flex-1 opacity-60 compact-preview';
        previewSpan.textContent = preview;

        const resultSpan = document.createElement('span');
        resultSpan.className = 'compact-result shrink-0';
        resultSpan.style.color = '#475569';

        line.append(iconSpan, nameSpan, descSpan, previewSpan, resultSpan);
        line.dataset.compactTool = '1';
        line.dataset.toolContent = content;
        line.dataset.toolRaw = rawName;
        if (rawName === NOTIFY_USER_TOOL) {
            line.classList.add('chat-notify-user');
            line.style.color = '#fca5a5';
        }
        if (payload?.tool_use_id) line.dataset.toolUseId = payload.tool_use_id;
        try {
            const parsed = JSON.parse(body);
            if (parsed._codex_item_id && !line.dataset.toolUseId) {
                line.dataset.toolUseId = parsed._codex_item_id;
                _flushCodexToolUpdates(line, parsed._codex_item_id);
            }
        } catch {}

        line.addEventListener('mouseenter', () => line.style.backgroundColor = 'rgba(30,41,59,0.5)');
        line.addEventListener('mouseleave', () => line.style.backgroundColor = '');

        let fullBubble = null;
        line.addEventListener('click', () => {
            if (fullBubble) {
                fullBubble.remove();
                fullBubble = null;
                return;
            }
            fullBubble = document.createElement('div');
            fullBubble.className = 'ml-4 mb-1';
            const tempContent = line.dataset.toolContent;
            const tempResult = line.dataset.resultContent || '';
            const savedCompact = window.compactMode;
            const savedBypass = _t3BypassCollapse;
            window.compactMode = false;
            _t3BypassCollapse = true;
            const chat = $('#chat');
            const sentinel = document.createElement('span');
            sentinel.style.display = 'none';
            const lineInChat = line.parentNode === chat;
            const anchor = lineInChat ? line.nextSibling : null;
            if (anchor) chat.insertBefore(sentinel, anchor);
            else chat.appendChild(sentinel);
            const toolPayload = line.dataset.toolUseId
                ? {tool_use_id: line.dataset.toolUseId}
                : {};
            toolPayload.tool_is_error = line.dataset.resultIsError === '1';
            const prevNode = sentinel.previousSibling;
            try {
                addChatEntry('tool', tempContent, null, sentinel, toolPayload);
                if (line.dataset.resultContent !== undefined) {
                    addChatEntry('tool_result', tempResult, null, sentinel, toolPayload);
                }
            } finally {
                window.compactMode = savedCompact;
                _t3BypassCollapse = savedBypass;
            }
            const rendered = [];
            let node = prevNode ? prevNode.nextSibling : chat.firstChild;
            while (node && node !== sentinel) {
                rendered.push(node);
                node = node.nextSibling;
            }
            sentinel.remove();
            for (const el of rendered) {
                el.remove();
                fullBubble.appendChild(el);
            }
            line.after(fullBubble);
        });
    } else {
        const toolUseId = payload?.tool_use_id;
        _rememberOrphanResult(line, content, ts, payload, true);
        if (_isAcpToolId(toolUseId)) {
            _renderAcpOrphanResult(line, content, payload);
        } else {
            line.style.color = '#f59e0b';
            line.textContent = T('⚠️ Result without call{toolUseId} — {content}', {toolUseId: toolUseId ? ` · ${toolUseId}` : '', content: content.slice(0, 100)});
        }
    }

    return line;
}

function _nodesBefore(chat, selector, anchor) {
    if (!chat) return [];
    const all = [...chat.querySelectorAll(selector)];
    if (!anchor) return all;
    return all.filter(node => {
        if (node === anchor) return false;
        if (typeof node.compareDocumentPosition === 'function' && typeof Node !== 'undefined') {
            return Boolean(node.compareDocumentPosition(anchor) & Node.DOCUMENT_POSITION_FOLLOWING);
        }
        const top = (el) => {
            let cur = el;
            while (cur && cur.parentNode && cur.parentNode !== chat) cur = cur.parentNode;
            return cur;
        };
        const children = [...chat.children];
        const ai = children.indexOf(top(anchor));
        const ni = children.indexOf(top(node));
        return ai < 0 || (ni >= 0 && ni < ai);
    });
}

function _findLastBefore(parent, selector, anchor) {
    let node = anchor ? anchor.previousElementSibling : parent.lastElementChild;
    while (node) {
        if (node.matches(selector)) return node;
        node = node.previousElementSibling;
    }
    return null;
}

function _isAcpToolId(id) {
    return typeof id === 'string' && id.startsWith('acp:');
}

function _acpCallIdentity(id) {
    const match = /^(?:acp:([^:]+:[^:]+):(?:.*:)?)?(call_[\w-]+)$/.exec(id);
    return match && {scope: match[1], suffix: match[2]};
}

function _sameAcpCall(a, b) {
    return Boolean(a && b && a.suffix === b.suffix && (a.scope || b.scope)
        && (!a.scope || !b.scope || a.scope === b.scope));
}

// У результата без tool_use_id связать его с вызовом можно только соседством: поле
// появилось недавно, и 63.7% строк журнала (все до него) идентификатора не несут.
// Точный поиск для них означал бы «Результат без вызова» на КАЖДОЙ старой строке.
let _historyRenderRoot = null;
function _chatRoot() {
    return _historyRenderRoot || $('#chat');
}

let _t3ToolTargetOverride = null;

function _toolForResult(chat, payload, anchor, compact) {
    if (_t3ToolTargetOverride) return _t3ToolTargetOverride;
    const toolUseId = payload?.tool_use_id;
    if (!toolUseId) {
        const sel = compact ? '[data-compact-tool]' : '[data-last-tool]';
        const candidates = _nodesBefore(chat, sel, anchor)
            .filter(node => !compact || node.dataset.resultContent === undefined);
        if (candidates.length > 1) return null;
        return candidates[candidates.length - 1] || null;
    }
    // Идентификатор уникален, поэтому ищем по всему чату, а не назад от якоря: страница
    // истории разрезает параллельный блок, и вызов приезжает ПОЗЖЕ своего результата;
    // у Codex вызов и вовсе попадает в журнал после него.
    const idSelector = `[data-tool-use-id="${CSS.escape(String(toolUseId))}"]`;
    const modeSelector = compact ? '[data-compact-tool]' : ':not([data-compact-tool])';
    const exact = chat.querySelector(idSelector + modeSelector);
    if (exact) return exact;

    // A native call_<id> may appear bare or with an extra ACP prefix. Keep the
    // session/turn boundary when both sides carry it and reject ambiguous aliases.
    const identity = _acpCallIdentity(toolUseId);
    if (!identity) return null;
    const matches = [...chat.querySelectorAll('[data-tool-use-id]' + modeSelector)]
        .filter(node => _sameAcpCall(identity, _acpCallIdentity(node.dataset.toolUseId)));
    return matches.length === 1 ? matches[0] : null;
}

function _rememberOrphanResult(node, content, ts, payload, compact = false) {
    node.dataset.unmatchedToolResult = '1';
    if (!payload?.tool_use_id) return;
    node.dataset.orphanResultFor = payload.tool_use_id;
    node._orphanResult = {content, ts, payload, compact};
}

function _renderAcpOrphanResult(node, content, payload) {
    const text = content.trim().replace(/^<tool_use_error>([\s\S]*)<\/tool_use_error>$/, '$1').trim();
    const placeholder = /^(?:📎|null|""|\{\s*\}|\[\s*\]|\{\s*"output"\s*:\s*""\s*\}|Tool execution was cancel(?:l)?ed[.!]?)?$/i;
    if (!payload?.trunc && placeholder.test(text)) {
        // Keep a hidden log node so a later call can still consume the result.
        node.hidden = true;
        node.style.display = 'none';
        delete node.dataset.unmatchedToolResult;
        return;
    }
    node.className = 'text-xs py-0.5 px-2 break-words';
    node.style.color = 'var(--ink-dim)';
    const singleLine = text.replace(/\s+/g, ' ');
    const preview = singleLine.length > 100 ? `${singleLine.slice(0, 100)}…` : singleLine;
    const label = preview ? T('Tool result — {content}', {content: preview}) : T('Tool result');
    if (preview === text) {
        node.textContent = label;
        return;
    }
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.className = 'cursor-pointer';
    summary.textContent = label;
    const body = document.createElement('div');
    body.className = 'whitespace-pre-wrap';
    body.textContent = text;
    details.append(summary, body);
    node.appendChild(details);
}

// Вызова ещё не было в DOM, когда рисовался результат — он стал сиротой. Как только
// вызов появился, забираем сироту к нему: перерисовываем результат на прежнем месте.
function _adoptOrphanResults(chat, card) {
    const toolUseId = card.dataset.toolUseId;
    if (!toolUseId) return;
    const isInterAgent = card.dataset.chatInterAgent === 'out' || card.dataset.chatInterAgent === 'spawn';
    const compact = Boolean(card.dataset.compactTool);
    const identity = _acpCallIdentity(toolUseId);
    const selector = identity ? '[data-orphan-result-for]' : `[data-orphan-result-for="${CSS.escape(toolUseId)}"]`;
    for (const node of chat.querySelectorAll(selector)) {
        const saved = node._orphanResult;
        // Expanding a compact card temporarily draws a second, full-mode card.
        if (!saved || (!isInterAgent && saved.compact !== compact)) continue;
        const orphanId = node.dataset.orphanResultFor;
        if (orphanId !== toolUseId && !_sameAcpCall(identity, _acpCallIdentity(orphanId))) continue;
        if (!isInterAgent && _toolForResult(chat, saved.payload, node, compact) !== card) continue;
        if (isInterAgent && _findInterAgentToolForResult(chat, saved.payload, node) !== card) continue;
        // Узел НЕ удаляем: он может быть якорем текущей пачки истории или load-more;
        // удаление роняет вставку следующей строки
        // с NotFoundError. Гасим его и перерисовываем результат ровно на его месте.
        delete node.dataset.orphanResultFor;
        delete node.dataset.unmatchedToolResult;
        node._orphanResult = null;
        node.textContent = '';
        node.style.display = 'none';
        if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(node);
        // The orphan already claimed its log ID. Allow the same row to render
        // against the call once and keep deduplicating future history/SSE copies.
        if (saved.payload.id != null) _renderedLogIds.delete(saved.payload.id);
        addChatEntry('tool_result', saved.content, saved.ts, node, saved.payload);
    }
}

const HIDE_THINKING = document.body.dataset.hideThinking === 'true';

// SDK stream events can beat TaskStarted by a few milliseconds. Buffer those
// lines by parent tool id, then move them into the task-id card once it exists.
let _pendingSubagentLogs = new Map();
function appendSubagentLog(subId, evType, content, payload) {
    if (HIDE_THINKING && (evType === 'thinking' || evType === 'thinking_stream')) return;
    const chat = $('#chat');
    const host = chat.querySelector(`[data-subagent-id="${CSS.escape(subId)}"]`);
    if (!host) {
        if (!_pendingSubagentLogs.has(subId) && _pendingSubagentLogs.size >= 50) {
            _pendingSubagentLogs.delete(_pendingSubagentLogs.keys().next().value);
        }
        const pending = _pendingSubagentLogs.get(subId) || [];
        pending.push([evType, content, payload]);
        if (pending.length > 100) pending.shift();
        _pendingSubagentLogs.set(subId, pending);
        return;
    }
    const body = host.querySelector('.sa-body');
    if (!body) return;
    const itemId = (payload && (payload.item_id || payload.tool_use_id)) || '';
    if (evType === 'thinking_stream' || evType === 'tool_input_stream') {
        const key = `${evType}:${itemId}`;
        let live = [...body.querySelectorAll('.sa-live')].find(el => el.dataset.liveKey === key);
        if (!live) {
            live = document.createElement('div');
            live.className = 'sa-live';
            live.dataset.liveKey = key;
            live.dataset.liveType = evType;
            if (itemId) live.dataset.itemId = itemId;
            live._decoder = evType === 'tool_input_stream' ? new LiveArgsDecoder() : null;
            live._text = '';
            body.appendChild(live);
        }
        if (live._decoder) live._decoder.feed(content);
        else if (payload && payload.replace) live._text = content;
        else live._text += content;
        const rawName = (payload && payload.tool_name) || '';
        const name = rawName ? toolShortName(rawName) : '';
        const text = live._decoder ? live._decoder.text : live._text;
        live.textContent = `${live._decoder ? `✍ ${name}` : '💭'} ${text.slice(-600)}`;
    } else if (evType === 'stream') {
        let last = body.lastElementChild;
        if (last && last.classList.contains('sa-stream')) {
            last.textContent += content;
        } else {
            last = document.createElement('div');
            last.className = 'sa-stream';
            last.textContent = content;
            body.appendChild(last);
        }
    } else {
        const settled = evType === 'tool_use' ? 'tool_input_stream' : evType === 'thinking' ? 'thinking_stream' : '';
        if (settled) {
            const scopeSel = itemId
                ? `.sa-live[data-live-type="${settled}"][data-item-id="${CSS.escape(itemId)}"]`
                : `.sa-live[data-live-type="${settled}"]`;
            body.querySelectorAll(scopeSel).forEach(el => el.remove());
        }
        if (evType === 'text') {
            body.querySelectorAll('.sa-stream').forEach(el => el.remove());
        }
        const line = document.createElement('div');
        let icon = evType === 'tool_use' ? '🔧' : evType === 'tool_result' ? '↳' : evType === 'thinking' ? '💭' : '';
        let displayContent = content;
        if (evType === 'tool_use') {
            const split = splitToolCallContent(content);
            const norm = normalizeToolCall(payload?.tool_name || split.name, split.body);
            icon = toolIcon(norm.name);
            const shortName = toolShortName(norm.name);
            const detail = norm.summary || norm.body || '';
            displayContent = detail ? `${shortName}: ${detail}` : shortName;
        }
        line.style.cssText = 'margin-top:2px;color:' + (evType === 'tool_use' ? '#c4b5fd' : '#94a3b8');
        const short = displayContent.length > 300 ? displayContent.slice(0, 300) + '…' : displayContent;
        line.textContent = `${icon} ${short}`;
        body.appendChild(line);
    }
    body.scrollTop = body.scrollHeight;
}

function _flushPendingSubagentLogs(sourceId, targetId) {
    if (!sourceId || !targetId) return;
    const pending = _pendingSubagentLogs.get(sourceId);
    if (!pending) return;
    _pendingSubagentLogs.delete(sourceId);
    for (const [evType, content, payload] of pending) {
        appendSubagentLog(targetId, evType, content, payload);
    }
}

let _codexThinkingLive = null;
let _codexThinkingKey = '';
const _codexLiveThoughts = new Map();
let _codexTurnDiffBubble = null;
const _pendingCodexToolUpdates = new Map();

function _resetCodexActivityState() {
    _removeCodexThinkingLive();
    _codexTurnDiffBubble = null;
    _pendingCodexToolUpdates.clear();
}

function resetChatTransientState() {
    _resetChatView();
    liveResetActivity();
    _resetChatFrameState();
    // The previous agent's compaction must not paint the next chat or make its Stop ask.
    applyCompactionState(selectedAgent, null);
    if (typeof applyPendingToolWait === 'function') applyPendingToolWait(selectedAgent, null);
}

// A fresh snapshot replaces the DOM even on same-agent retry, 304 or tool-view
// change. Deduplication IDs and result targets belong to that particular frame.
function _resetChatFrameState() {
    localMessages.clear();
    if (_streamRafId) cancelAnimationFrame(_streamRafId);
    _streamRafId = null;
    streamBubble = null;
    streamContent = '';
    streamPending = '';
    _streamDeferredFinal = null;
    _lastFinalizedStreamText = '';
    _lastFinalizedStreamHasLogId = false;
    _sealedStreamFragments = [];
    if (typeof _renderedLogIds !== 'undefined') _renderedLogIds.clear();
    if (typeof _acpSegments !== 'undefined') _acpSegments.clear();
    if (typeof _pendingAcpToolInputs !== 'undefined') _pendingAcpToolInputs.clear();
    if (typeof _pendingSubagentLogs !== 'undefined') _pendingSubagentLogs.clear();
    if (typeof _t3LazyToolsById !== 'undefined') _t3LazyToolsById.clear();
    if (typeof _t3LazyToolList !== 'undefined') _t3LazyToolList.length = 0;
    _t3ToolTargetOverride = null;
    _resetCodexActivityState();
    resetCompactEventCards();
}

function _suspendChatIndices() {
    const indices = {
        logIds: _renderedLogIds, segments: _acpSegments, tools: _t3LazyToolsById,
        lazy: _t3LazyToolList, compact: _compactEventCards, subagents: _pendingSubagentLogs,
        diff: _codexTurnDiffBubble,
    };
    _renderedLogIds = new Set();
    _acpSegments = new Map();
    _t3LazyToolsById = new Map();
    _t3LazyToolList = [];
    _compactEventCards = new Map();
    _pendingSubagentLogs = new Map();
    return indices;
}

function _resumeChatIndices(indices) {
    _renderedLogIds = indices.logIds;
    _acpSegments = indices.segments;
    _t3LazyToolsById = indices.tools;
    _t3LazyToolList = indices.lazy;
    _compactEventCards = indices.compact;
    _pendingSubagentLogs = indices.subagents;
    _codexTurnDiffBubble = indices.diff;
}

function _removeCodexThinkingLive(activity, itemId = '', beforeNode = null) {
    if (itemId) {
        for (const [k, node] of [..._codexLiveThoughts.entries()]) {
            if ((!activity || node.dataset.activity === activity) && (node.dataset.baseItemId === itemId || k.includes(itemId))) {
                if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(node);
                node.remove();
                _codexLiveThoughts.delete(k);
                if (_codexThinkingLive === node) { _codexThinkingLive = null; _codexThinkingKey = ''; }
            }
        }
        return;
    }
    if (!activity) {
        for (const node of _codexLiveThoughts.values()) {
            if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(node);
            node.remove();
        }
        _codexLiveThoughts.clear();
        if (_codexThinkingLive) {
            if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(_codexThinkingLive);
            _codexThinkingLive.remove();
            _codexThinkingLive = null;
            _codexThinkingKey = '';
        }
        return;
    }
    for (const [k, node] of [..._codexLiveThoughts.entries()]) {
        if (node.dataset.activity === activity) {
            if (beforeNode && typeof beforeNode.compareDocumentPosition === 'function' && typeof Node !== 'undefined') {
                const target = node._t3Group || node;
                if (target.isConnected && (beforeNode.compareDocumentPosition(target) & Node.DOCUMENT_POSITION_FOLLOWING)) {
                    continue;
                }
            }
            if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(node);
            node.remove();
            _codexLiveThoughts.delete(k);
            if (_codexThinkingLive === node) { _codexThinkingLive = null; _codexThinkingKey = ''; }
        }
    }
}

function _codexToolHost(chat, payload, anchor) {
    const itemId = payload && payload.tool_use_id;
    if (itemId) {
        const exact = chat.querySelector(`[data-tool-use-id="${CSS.escape(itemId)}"]`);
        if (exact) return exact;
    }
    const nodes = _nodesBefore(chat, '[data-last-tool], [data-compact-tool]', anchor);
    return nodes[nodes.length - 1] || null;
}

function _applyCodexToolUpdate(host, type, content, payload = {}) {
    if (!host) return;
    if (type === 'tool_patch') {
        const patch = renderCodexFileChange(content);
        if (!patch) return;
        const old = host.querySelector('.codex-file-change');
        if (old) old.replaceWith(patch);
        else host.appendChild(patch);
        return;
    }
    if (host.dataset.compactTool) {
        const result = host.querySelector('.compact-result');
        if (result) {
            const lastLine = String(content).trim().split('\n').pop() || 'working';
            result.textContent = `⚡ ${lastLine.slice(0, 42)}`;
            result.style.color = '#38bdf8';
        }
        return;
    }
    let pre = host.querySelector('.codex-live-output');
    if (!pre) {
        pre = document.createElement('pre');
        pre.className = 'codex-live-output';
        host.appendChild(pre);
    }
    const prefix = type === 'tool_stream' && host.dataset.toolStream === 'stdin' ? '› ' : '';
    pre.textContent = ((payload.replace ? '' : pre.textContent) + prefix + content).slice(-20_000);
    pre.scrollTop = pre.scrollHeight;
}

function _queueOrApplyCodexToolUpdate(chat, type, content, payload, anchor) {
    const host = _codexToolHost(chat, payload, anchor);
    const itemId = payload && payload.tool_use_id;
    if (host) {
        if (itemId) host.dataset.toolUseId = itemId;
        if (payload && payload.stream) host.dataset.toolStream = payload.stream;
        _applyCodexToolUpdate(host, type, content, payload);
        return;
    }
    if (!itemId) return;
    const pending = _pendingCodexToolUpdates.get(itemId) || [];
    pending.push([type, content, payload || {}]);
    if (pending.length > 100) pending.shift();
    _pendingCodexToolUpdates.set(itemId, pending);
}

function _flushCodexToolUpdates(host, itemId) {
    if (!host || !itemId) return;
    const pending = _pendingCodexToolUpdates.get(itemId);
    if (!pending) return;
    _pendingCodexToolUpdates.delete(itemId);
    for (const [type, content, payload] of pending) {
        if (payload.stream) host.dataset.toolStream = payload.stream;
        _applyCodexToolUpdate(host, type, content, payload);
    }
}

function _imageGenerationProjection(data) {
    return {
        status: String(data?.status || ''),
        saved_path: String(data?.saved_path || ''),
        revised_prompt: String(data?.revised_prompt || ''),
    };
}

function _completeImageGenerationTool(host, data) {
    const projected = _imageGenerationProjection(data);
    const header = host.querySelector('.flex.items-center');
    const failed = projected.status === 'failed';
    if (header) {
        header.textContent = failed ? T('❌ Image generation failed') : T('✅ Image generated');
        header.style.color = failed ? '#f87171' : '#f472b6';
    }
    host.querySelectorAll('.codex-tool-image, .codex-image-prompt').forEach(el => el.remove());
    if (projected.saved_path) {
        const raw = _sendFileRawUrl(projected.saved_path);
        const img = createMediaPreview(`${raw}&t=${Date.now()}`, {
            className: 'codex-tool-image',
            alt: _sendFileName(projected.saved_path),
            fullSrc: raw,
        });
        host.appendChild(img);
    }
    if (projected.revised_prompt) {
        const prompt = document.createElement('div');
        prompt.className = 'codex-image-prompt';
        prompt.textContent = projected.revised_prompt;
        host.appendChild(prompt);
    }
    return projected;
}

async function _restoreImageGenerationResult(host, payload) {
    const logId = Number(payload?.id);
    if (!host || !Number.isFinite(logId) || host.dataset.imageRestore === 'loading') return;
    host.dataset.imageRestore = 'loading';
    const header = host.querySelector('.flex.items-center');
    if (header) header.textContent = T('↻ Restoring generated image');
    try {
        const row = await api(`/api/logs/${logId}`);
        const data = JSON.parse(row.content || '{}');
        const projected = _imageGenerationProjection(data);
        if (host.isConnected) _completeImageGenerationTool(host, projected);
    } catch (error) {
        if (host.isConnected && header) {
            header.textContent = T('❌ Image unavailable · {error}', {error: error.name});
            header.style.color = '#f87171';
        }
    } finally {
        delete host.dataset.imageRestore;
    }
}

function _reasoningPreview(content) {
    const clean = String(content || '')
        .replace(/```[\s\S]*?```/g, ' ')
        .replace(/[#>*_`~\[\]()]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    if (!clean) return '';
    return clean.length > 92 ? clean.slice(0, 92) + '…' : clean;
}

function _syncThinkingCard(card, content, label, {live = false} = {}) {
    const expanded = card.dataset.expanded === '1';
    card.className = 'codex-activity-card codex-thinking-card' + (live ? ' codex-thinking-live' : '');
    let header = card.querySelector('.codex-activity-header');
    let body = card.querySelector('.codex-activity-body');
    if (!header || !body) {
        header = document.createElement('button');
        header.className = 'codex-activity-header';
        const caret = document.createElement('span');
        caret.className = 'codex-activity-caret';
        const titleEl = document.createElement('span');
        titleEl.className = 'codex-thinking-title';
        const previewEl = document.createElement('span');
        previewEl.className = 'codex-thinking-preview';
        header.append(caret, titleEl, previewEl);
        body = document.createElement('div');
        body.className = 'codex-activity-body markdown-body';
        header.addEventListener('click', () => {
            const nextExpanded = card.dataset.expanded !== '1';
            card.dataset.expanded = nextExpanded ? '1' : '0';
            body.style.display = nextExpanded ? 'block' : 'none';
            caret.textContent = nextExpanded ? '▼' : '▶';
        });
        card.replaceChildren(header, body);
    }
    const caret = header.querySelector('.codex-activity-caret');
    const titleEl = header.querySelector('.codex-thinking-title');
    const previewEl = header.querySelector('.codex-thinking-preview');
    if (caret) caret.textContent = expanded ? '▼' : '▶';
    if (titleEl) titleEl.textContent = label || T('Reasoning');
    const preview = _reasoningPreview(content);
    if (previewEl) previewEl.textContent = preview ? `· ${preview}` : '';
    body.innerHTML = DOMPurify.sanitize(marked.parse(content || ''));
    body.style.display = expanded ? 'block' : 'none';
    return card;
}

function _renderCodexThinking(content, label, opts = {}) {
    const card = document.createElement('div');
    card.dataset.expanded = '0';
    return _syncThinkingCard(card, content, label, opts);
}

function _renderCodexPlan(content) {
    let data;
    try { data = JSON.parse(content); } catch { data = {explanation: '', plan: []}; }
    const card = document.createElement('div');
    card.className = 'codex-activity-card codex-plan-card';
    const title = document.createElement('div');
    title.className = 'codex-plan-title';
    title.textContent = T('▦ Plan');
    card.appendChild(title);
    if (data.explanation) {
        const explanation = document.createElement('div');
        explanation.className = 'codex-plan-explanation';
        explanation.textContent = data.explanation;
        card.appendChild(explanation);
    }
    const steps = document.createElement('div');
    steps.className = 'codex-plan-steps';
    for (const step of data.plan || []) {
        const row = document.createElement('div');
        const status = String(step.status || 'pending');
        row.className = `codex-plan-step codex-plan-${status.toLowerCase()}`;
        const icon = status === 'completed' ? '✓' : status === 'inProgress' ? '●' : '○';
        row.innerHTML = `<span class="codex-plan-icon">${icon}</span><span></span>`;
        row.lastChild.textContent = step.step || '';
        steps.appendChild(row);
    }
    card.appendChild(steps);
    return card;
}

const _TASK_PRIORITY_META = {
    0: ['🔴', 'Critical'],
    1: ['🟠', 'High'],
    2: ['🟡', 'Medium'],
    3: ['🟢', 'Low'],
};

function _taskMoney(value) {
    if (value == null || value === '') return '';
    if (typeof value === 'number') {
        return Math.abs(value).toLocaleString(orchLocale(), {maximumFractionDigits: 20});
    }
    return DOMPurify.sanitize(String(value));
}

function _taskDescriptionHtml(description) {
    const text = String(description || '');
    if (!text) return '';
    const collapsible = text.length > 180 || text.split('\n').length > 3;
    const bodyStyle = collapsible ? 'max-height:64px;overflow:hidden' : '';
    const button = collapsible
        ? '<button type="button" data-task-description-toggle onclick="event.stopPropagation();_toggleTaskDescription(this)" style="margin-top:3px;padding:0;border:0;background:none;color:var(--accent);font-size:10px;cursor:pointer">' + T('▼ Expand') + '</button>'
        : '';
    return `<div data-task-description style="margin-top:6px;border-top:1px solid rgba(51,65,85,0.55);padding-top:5px">
        <div style="font-size:9px;color:var(--ink-dim);margin-bottom:2px">${T('DESCRIPTION')}</div>
        <div data-task-description-body class="markdown-body text-xs" style="${bodyStyle};overflow-wrap:anywhere;line-height:1.4;color:var(--ink-muted)">${DOMPurify.sanitize(marked.parse(text))}</div>
        ${button}
    </div>`;
}

function _toggleTaskDescription(button) {
    const body = button.parentElement.querySelector('[data-task-description-body]');
    if (!body) return;
    const expanded = button.dataset.expanded === '1';
    button.dataset.expanded = expanded ? '0' : '1';
    body.style.maxHeight = expanded ? '64px' : 'none';
    body.style.overflow = expanded ? 'hidden' : 'visible';
    button.textContent = expanded ? T('▼ Expand') : T('▲ Collapse');
}

function _taskCardBodyHtml(task) {
    const rows = [];
    const safe = (value) => DOMPurify.sanitize(String(value));
    const statusColor = {'done':'#22c55e','paid':'#22c55e','in_progress':'#38bdf8','new':'#e2e8f0','cancelled':'#ef4444'}[task.status] || '#e2e8f0';
    if (task.status) rows.push(`<div><span style="color:var(--ink-dim)">${T('Status:')}</span> <b style="color:${statusColor}">${T(safe(task.status))}</b></div>`);
    if (task.project) rows.push(`<div><span style="color:var(--ink-dim)">${T('Project:')}</span> <span style="color:var(--ink-muted)">${safe(String(task.project).replace(/^scope:/, ''))}</span></div>`);
    const price = task.price_rub ?? task.price;
    if (Number(price) > 0) rows.push(`<div><span style="color:var(--ink-dim)">${T('Price:')}</span> <b style="color:var(--warn)">${_taskMoney(price)} ${CUR}</b></div>`);
    if (task.assignee) rows.push(`<div><span style="color:var(--ink-dim)">${T('Assignee:')}</span> ${safe(task.assignee)}</div>`);
    if (task.priority != null && _TASK_PRIORITY_META[task.priority]) {
        const [icon, label] = _TASK_PRIORITY_META[task.priority];
        rows.push(`<div><span style="color:var(--ink-dim)">${T('Priority:')}</span> ${icon} ${T(label)}</div>`);
    }
    const taskId = task.task_id ?? task.id;
    if (taskId != null && taskId !== '') rows.push(`<div><span style="color:var(--ink-dim)">${T('Task ID:')}</span> <span style="font-family:monospace">${safe(taskId)}</span></div>`);
    if (task.created_at) rows.push(`<div><span style="color:var(--ink-dim)">${T('Created:')}</span> ${safe(String(task.created_at).slice(0, 10))}</div>`);
    if (task.updated_at) rows.push(`<div><span style="color:var(--ink-dim)">${T('Updated:')}</span> ${safe(String(task.updated_at).slice(0, 10))}</div>`);
    if (task.completed_at) rows.push(`<div><span style="color:var(--ink-dim)">${T('Done:')}</span> ${safe(String(task.completed_at).slice(0, 10))}</div>`);
    if (task.paid_at) rows.push(`<div><span style="color:var(--ink-dim)">${T('Paid at:')}</span> ${safe(String(task.paid_at).slice(0, 10))}</div>`);
    const fields = rows.length
        ? `<div data-task-fields style="display:grid;grid-template-columns:1fr 1fr;gap:2px 8px;font-size:10px;color:var(--ink-muted)">${rows.join('')}</div>`
        : '';
    return fields + _taskDescriptionHtml(task.description);
}

function _attachTaskRows(host, container, total, preview, expandedDisplay) {
    host.appendChild(container);
    if (total <= preview) return;
    const hint = document.createElement('div');
    hint.className = 'text-xs mt-1';
    hint.style.cssText = 'color:var(--accent-violet);cursor:pointer;text-align:center';
    let expanded = false;
    const render = () => {
        container.querySelectorAll('[data-task-row]').forEach((row, index) => {
            if (index >= preview) row.style.display = expanded ? expandedDisplay : 'none';
        });
        hint.textContent = expanded ? T('▲ collapse') : T('▼ {n} more', {n: total - preview});
    };
    host.style.cursor = 'pointer';
    host.addEventListener('click', event => {
        if (event.target.tagName === 'A') return;
        expanded = !expanded;
        render();
    });
    render();
    host.appendChild(hint);
}

function _appendCaption(host, caption) {
    if (!caption) return;
    const element = document.createElement('div');
    element.className = 'text-xs';
    element.style.cssText = 'margin-top:2px;color:var(--ink-body)';
    element.textContent = caption;
    host.appendChild(element);
}

function _diffContextLine(line) {
    const row = document.createElement('div');
    row.className = 'diff-line diff-line-ctx';
    const gutter = document.createElement('span');
    gutter.className = 'diff-gutter';
    gutter.textContent = ' ';
    const code = document.createElement('span');
    code.className = 'diff-code';
    code.textContent = line;
    row.append(gutter, code);
    return row;
}

function _appendToolTechnicalDetails(card, content) {
    const details = document.createElement('details');
    details.dataset.toolTechnicalDetails = '1';
    details.style.cssText = 'margin-top:6px;border-top:1px solid rgba(51,65,85,0.55);padding-top:4px';
    const summary = document.createElement('summary');
    summary.style.cssText = 'font-size:10px;color:var(--ink-dim);cursor:pointer;user-select:none';
    summary.textContent = T('Technical details');
    details.addEventListener('click', event => event.stopPropagation());
    const raw = document.createElement('pre');
    raw.style.cssText = 'margin:5px 0 0;padding:6px 8px;border-radius:6px;background:#0d1117;color:var(--ink-dim);font-size:10px;white-space:pre-wrap;overflow-wrap:anywhere;max-height:220px;overflow:auto';
    try { raw.textContent = JSON.stringify(JSON.parse(content), null, 2); }
    catch { raw.textContent = content; }
    details.append(summary, raw);
    card.appendChild(details);
}

function _appendArgumentField(host, key, value) {
    const field = document.createElement('div');
    field.className = 'tool-argument-field';
    const label = document.createElement('div');
    label.className = 'tool-argument-label';
    label.textContent = key;
    const text = document.createElement('pre');
    text.className = 'tool-argument-value';
    text.textContent = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
    field.append(label, text);
    host.appendChild(field);
}

function _appendFullToolArguments(card, rawName, data) {
    const details = document.createElement('details');
    details.dataset.toolFullArguments = '1';
    details.className = 'tool-full-details';
    const summary = document.createElement('summary');
    summary.textContent = T('Full arguments');
    details.appendChild(summary);
    details.addEventListener('click', event => event.stopPropagation());

    const settings = document.createElement('div');
    settings.className = 'tool-argument-settings';
    for (const [key, value] of Object.entries(data || {})) {
        _appendArgumentField(settings, key, value);
    }
    details.appendChild(settings);
    card.appendChild(details);
}

const ORCHESTRA_TOOL_TITLES = {
    spawn_worker: 'Spawn worker', retry_initial_delivery: 'Retry message delivery',
    send_message: 'Send message', cancel_message_delivery: 'Cancel message delivery',
    open_fan: 'Start parallel workers', list_agents: 'Agents', list_orchestrators: 'Orchestrators',
    get_worker_logs: 'Worker logs', compact_worker: 'Compact worker context',
    temp_rule_set: 'Set temporary rule', temp_rule_list: 'List temporary rules',
    temp_rule_update: 'Update temporary rule', temp_rule_remove: 'Remove temporary rule',
    kill_worker: 'End worker', stop_worker: 'Stop worker', rename_worker: 'Rename worker',
    send_file: 'Send file', send_files: 'Send files', publish_artifact: 'Publish artifact',
    send_chart: 'Send chart', notify_user: 'Notify owner', update_progress: 'Update progress',
    update_checklist: 'Checklist', change_worker_model: 'Change worker model', merge_worker: 'Merge worker branch',
    resolve_merge_operation: 'Resolve merge operation', switch_worker_branch: 'Switch worker branch',
    check_conflict: 'Check branch conflict', worker_wip: 'Worker changes',
    acquire_test_lock: 'Acquire test lock', release_test_lock: 'Release test lock',
    test_lock_status: 'Test lock status', report_bug: 'Report a bug',
    update_worker_description: 'Update worker description', set_worker_owned_dirs: 'Set worker work areas',
    update_worker_prompt: 'Update worker instructions', get_worker_info: 'Worker information',
    task_create: 'Create task', task_update: 'Update task', task_list: 'List tasks', task_get: 'Read task',
    dynamic_workflow: 'Start workflow', bg_create: 'Schedule background job',
    bg_list: 'List background jobs', bg_cancel: 'Cancel background job',
    hub_run: 'Hub command', list_pending_deliveries: 'Pending deliveries',
    search_logs: 'Search logs', get_log_context: 'Log context',
    bind_worker_task: 'Bind worker task', eval_grant_issue: 'Issue eval grant',
    codex_review: 'Codex review', set_timer: 'Set timer',
    list_timers: 'List timers', cancel_timer: 'Cancel timer',
    request_approval: 'Request approval', list_approvals: 'List approvals',
    cancel_approval: 'Cancel approval', outbox_enqueue: 'Enqueue outbox message',
    outbox_list: 'Outbox queue', kb_search: 'Knowledge search',
    restart_orchestra: 'Restart Orchestra',
    orchestra_tool_call: 'Orchestra tool call',
    orchestra_tool_describe: 'Describe Orchestra tool',
    skill_search: 'Search skills',
    skill_get: 'Read skill',
    skill_papercut: 'Report skill issue',
    capsule_run: 'Run capsule',
    read_log_result_page: 'Read log result page',
};

const ORCHESTRA_FIELD_LABELS = {
    name: 'Name', to: 'Recipient', task: 'Task', repo_path: 'Repository path', model: 'Model',
    description: 'Description', system_prompt: 'System prompt', task_id: 'Task ID',
    base_branch: 'Base branch', role: 'Role', mcp_servers: 'MCP servers', owned_dirs: 'Work areas',
    tg_topic: 'Telegram topic', delivery_id: 'Delivery ID', message: 'Message', file_path: 'File path',
    children: 'Workers', deadline_seconds: 'Deadline in seconds', reducer: 'Reducer', text: 'Text',
    reason: 'Reason', targets: 'Targets', mode: 'Mode', expires_at: 'Expiry', project: 'Project',
    include_inactive: 'Include inactive', rule_id: 'Rule ID', keep: 'Keep', force: 'Force',
    old_name: 'Previous name', new_name: 'New name', path: 'Path', caption: 'Caption',
    as_document: 'Send as document', event_id: 'Event ID', ttl_seconds: 'Time to live in seconds',
    kind: 'Kind', data: 'Data', percent: 'Percent', status: 'Status', items: 'Items',
    completed: 'Completed steps', current: 'Current step number', estimates_minutes: 'Estimates in minutes',
    target: 'Target', operation_id: 'Operation ID', waive_diff_budget: 'Waive diff budget',
    task_outcome: 'Task outcome', expected_head: 'Expected commit', acceptance_note: 'Acceptance note',
    from_ref: 'Source branch', promote_current: 'Promote current branch', complete_previous: 'Complete previous task',
    worker_a: 'First worker', worker_b: 'Second worker', base_ref: 'Base branch', purpose: 'Purpose',
    title: 'Title', worker: 'Worker', host: 'Host', type: 'Type', delay_seconds: 'Delay in seconds',
    pattern: 'Pattern', command: 'Command', cron_expr: 'Cron schedule', interval_seconds: 'Interval in seconds',
    timeout_seconds: 'Timeout in seconds', job_id: 'Job ID', par: 'Task number', price: 'Price',
    assignee: 'Assignee', priority: 'Priority', acceptance_command: 'Acceptance command',
    acceptance_manifest: 'Acceptance checks', acceptance_required: 'Acceptance required', request_key: 'Request key',
    clear_acceptance_command: 'Clear acceptance command', clear_acceptance_oracle: 'Clear acceptance oracle',
    tags: 'Tags', budget_usd: 'Budget in dollars', max_calls: 'Call limit', max_concurrency: 'Concurrency limit',
    repo: 'Repository', tasks: 'Tasks', stages: 'Stages', steps: 'Steps',
    tool: 'Tool', query: 'Query', skill: 'Skill', result_id: 'Result ID',
    cursor: 'Cursor', limit: 'Limit', request: 'Request', body: 'Message',
    action: 'Action', summary: 'Summary', timer_id: 'Timer ID',
    approval_id: 'Approval ID', risk_level: 'Risk level', context_note: 'Context note',
    log_id: 'Log ID', date_from: 'From date', date_to: 'To date',
    agent: 'Agent', all_projects: 'All projects', cancel: 'Cancel',
};

function _orchestraToolTitle(rawName) {
    const action = String(rawName || '').split('__').pop() || 'tool';
    const words = action.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ')
        .replace(/\b\w/g, letter => letter.toUpperCase());
    const label = ORCHESTRA_TOOL_TITLES[action];
    return label ? T(label) : T('Orchestra tool: {name}', {name: words});
}

function _orchestraFieldLabel(key) {
    const words = String(key || '').replace(/_/g, ' ');
    return T(ORCHESTRA_FIELD_LABELS[key] || 'Argument: {name}', {name: words});
}

function _orchestraItemText(item, index) {
    if (item == null) return '';
    if (typeof item !== 'object' || Array.isArray(item)) return String(item);
    return String(item.text ?? item.title ?? item.label ?? item.content ?? item.name ?? item.task ?? item.message ?? item.worker ?? item.path ?? item.id ?? `${T('Step')} ${index + 1}`);
}

function _orchestraItemState(item, index, data) {
    const itemStatus = typeof item === 'object' && item && !Array.isArray(item) ? String(item.status || '').toLowerCase() : '';
    const completed = Array.isArray(data?.completed) && data.completed.includes(index);
    const current = data?.current === index;
    if (completed || ['done', 'completed', 'complete'].includes(itemStatus)) return {icon: '✓', label: T('Done')};
    if (current || ['current', 'in_progress', 'active'].includes(itemStatus)) return {icon: '●', label: T('Current step')};
    if (Array.isArray(data?.completed) || Number.isInteger(data?.current)) return {icon: '·', label: T('Remaining')};
    return null;
}

function _orchestraItemEstimate(item, data, index) {
    const estimate = Array.isArray(data?.estimates_minutes) ? data.estimates_minutes[index]
        : item && typeof item === 'object' ? item.estimate_minutes ?? item.estimated_minutes ?? item.minutes ?? item.estimate
            : null;
    return Number.isFinite(Number(estimate)) && estimate != null && estimate !== ''
        ? `${Number(estimate)} ${T('min')}` : '';
}

function _appendOrchestraChecklist(card, data) {
    if (!Array.isArray(data.items)) return;
    const section = document.createElement('div');
    section.className = 'orchestra-checklist';
    const title = document.createElement('div');
    title.className = 'tool-argument-label';
    title.textContent = T('Steps');
    section.appendChild(title);
    data.items.forEach((item, index) => {
        const row = document.createElement('div');
        row.className = 'orchestra-checklist-item';
        const state = _orchestraItemState(item, index, data) || {icon: '·', label: T('Remaining')};
        const marker = document.createElement('span');
        marker.className = 'orchestra-checklist-state';
        marker.textContent = state.icon;
        marker.title = state.label;
        const stateLabel = document.createElement('span');
        stateLabel.className = 'orchestra-checklist-status';
        stateLabel.textContent = state.label;
        const label = document.createElement('span');
        label.className = 'orchestra-checklist-text';
        label.textContent = _orchestraItemText(item, index);
        const estimate = _orchestraItemEstimate(item, data, index);
        const meta = document.createElement('span');
        meta.className = 'orchestra-checklist-meta';
        meta.textContent = estimate;
        row.append(marker, stateLabel, label, meta);
        section.appendChild(row);
    });
    card.appendChild(section);
}

function _appendOrchestraObjectList(host, items, data) {
    const list = document.createElement('div');
    list.className = 'orchestra-object-list';
    items.forEach((item, index) => {
        const row = document.createElement('div');
        row.className = 'orchestra-object-row';
        const state = _orchestraItemState(item, index, data);
        if (state) {
            const marker = document.createElement('span');
            marker.className = 'orchestra-checklist-state';
            marker.textContent = state.icon;
            const stateLabel = document.createElement('span');
            stateLabel.className = 'orchestra-checklist-status';
            stateLabel.textContent = state.label;
            row.append(marker, stateLabel);
        }
        const title = document.createElement('span');
        title.className = 'orchestra-checklist-text';
        title.textContent = _orchestraItemText(item, index);
        row.appendChild(title);
        const estimate = _orchestraItemEstimate(item, data, index);
        if (estimate) {
            const estimateTag = document.createElement('span');
            estimateTag.className = 'orchestra-object-meta';
            estimateTag.textContent = `${T('Estimate')}: ${estimate}`;
            row.appendChild(estimateTag);
        }
        if (item && typeof item === 'object' && !Array.isArray(item)) {
            for (const [key, value] of Object.entries(item)) {
                if (['text', 'title', 'label', 'content', 'name', 'task', 'message', 'worker', 'path', 'id', 'status', 'estimate', 'estimate_minutes', 'estimated_minutes', 'minutes'].includes(key) || value == null || value === '') continue;
                const meta = document.createElement('span');
                meta.className = 'orchestra-object-meta';
                const label = document.createElement('span');
                label.textContent = _orchestraFieldLabel(key);
                const detail = document.createElement('span');
                detail.textContent = Array.isArray(value) ? `${value.length} ${T('items')}`
                    : typeof value === 'object' ? `${Object.keys(value).length} ${T('fields')}`
                        : String(value);
                meta.append(label, detail);
                row.appendChild(meta);
            }
            if (item.status && !state) {
                const status = document.createElement('span');
                status.className = 'orchestra-object-meta';
                status.textContent = `${T('Status')}: ${T(String(item.status).toLowerCase())}`;
                row.appendChild(status);
            }
        }
        list.appendChild(row);
    });
    host.appendChild(list);
}

function _orchestraCompactPreview(rawName, data, headerDesc = '') {
    const important = ['to', 'name', 'worker', 'project', 'task_id', 'operation_id', 'branch', 'model', 'par', 'title', 'type', 'status', 'delivery_id', 'reason', 'path'];
    const previewValue = value => {
        let text = typeof value === 'string' ? value : String(value);
        if (/^\s*[\[{]/.test(text)) {
            try {
                const parsed = JSON.parse(text);
                if (parsed && typeof parsed === 'object') text = Array.isArray(parsed) ? `${parsed.length} items` : `${Object.keys(parsed).length} fields`;
            } catch {}
        }
        text = text.replace(/\s+/g, ' ').trim();
        return text.length > 48 ? text.slice(0, 48) + '…' : text;
    };
    const fields = [];
    for (const key of important) {
        const value = data?.[key];
        if (value == null || value === '') continue;
        if (_sameToolText(value, headerDesc)) continue;
        fields.push(`${_orchestraFieldLabel(key)}: ${previewValue(value)}`);
        if (fields.length === 2) break;
    }
    if (!fields.length && data && typeof data === 'object') {
        const entry = Object.entries(data).find(([key, value]) =>
            !key.startsWith('_')
            && key !== 'toolSummary'
            && !_sameToolText(value, headerDesc)
            && typeof value === 'string' && value.trim());
        if (entry) fields.push(`${_orchestraFieldLabel(entry[0])}: ${previewValue(entry[1])}`);
    }
    const action = String(rawName || '').split('__').pop() || 'tool';
    const title = ORCHESTRA_TOOL_TITLES[action]
        ? T(ORCHESTRA_TOOL_TITLES[action])
        : T('Tool: {name}', {name: action.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ')
            .replace(/\b\w/g, letter => letter.toUpperCase())});
    return `${title}${fields.length ? ` · ${fields.join(' · ')}` : ''}`;
}

function _appendOrchestraCallDetails(card, rawName, data, {includeFields = false, headerDesc = ''} = {}) {
    if (!data || typeof data !== 'object' || Array.isArray(data)) return;
    if (includeFields) {
        const longKeys = new Set(['message', 'task', 'task_description', 'system_prompt', 'prompt', 'description', 'reason', 'purpose', 'text', 'caption', 'comment', 'acceptance_note', 'owned_dirs']);
        const fields = document.createElement('div');
        fields.className = 'tool-argument-settings orchestra-tool-fields';
        if (rawName === 'mcp__orchestra__update_checklist') _appendOrchestraChecklist(fields, data);
        const checklistKeys = new Set(['items', 'completed', 'current', 'estimates_minutes']);
        for (const [key, value] of Object.entries(data)) {
            if (key.startsWith('_') || value == null || value === '') continue;
            if (key === 'toolSummary' && (_sameToolText(value, headerDesc) || _sameToolText(value, data.description))) continue;
            if (key === 'description' && _sameToolText(value, headerDesc)) continue;
            if (rawName === 'mcp__orchestra__update_checklist' && checklistKeys.has(key)) continue;
            const field = document.createElement('div');
            field.className = 'tool-argument-field';
            const label = document.createElement('div');
            label.className = 'tool-argument-label';
            label.textContent = _orchestraFieldLabel(key);
            let text = document.createElement('pre');
            text.className = 'tool-argument-value';
            if (longKeys.has(key) && typeof value === 'string') {
                text.classList.add('orchestra-tool-long-text');
                text.textContent = value;
            } else if (Array.isArray(value)) {
                if (value.some(item => item && typeof item === 'object' && !Array.isArray(item))) {
                    text = document.createElement('div');
                    _appendOrchestraObjectList(text, value, data);
                } else {
                    text.textContent = value.map((item, index) => `${index + 1}. ${typeof item === 'string' ? item : JSON.stringify(item)}`).join('\n');
                }
            } else {
                text.textContent = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
            }
            field.append(label, text);
            fields.appendChild(field);
        }
        if (fields.childElementCount) card.appendChild(fields);
    }
    if (!card.querySelector('[data-tool-full-arguments]')) _appendFullToolArguments(card, rawName, data);
}

function _orchestraResultSummary(content, isError = false) {
    if (!String(content || '').trim() || (typeof isAcpToolPlaceholderResult === 'function' && isAcpToolPlaceholderResult(content))) {
        return isError
            ? {icon: '❌', text: T('Error (no details)')}
            : {icon: '✅', text: T('Completed without output')};
    }
    let result;
    try { result = JSON.parse(content); } catch { result = null; }
    const status = result?.operation_state || result?.status || result?.state || '';
    const statusCode = String(status).toUpperCase();
    const failed = isError || result?.success === false || result?.ok === false
        || result?.error || result?.isError === true
        || ['ERROR', 'FAILED', 'UNKNOWN', 'REFUSED'].includes(statusCode);
    if (failed) {
        const message = result?.error?.message || result?.message || (typeof result?.error === 'string' ? result.error : '');
        const id = result?.operation_id || result?.delivery_id || result?.job_id || result?.task_id || result?.id || result?.par;
        return {icon: '❌', text: message || [status ? T(String(status).toLowerCase()) : '', id ? `#${String(id).slice(0, 18)}` : ''].filter(Boolean).join(' · ') || T('Call failed')};
    }
    if (result && typeof result === 'object') {
        const id = result.operation_id || result.delivery_id || result.job_id || result.task_id || result.id || result.par;
        const detail = [status ? T(String(status).toLowerCase()) : '', id ? `#${String(id).slice(0, 18)}` : ''].filter(Boolean).join(' · ');
        const partial = ['PARTIAL', 'PENDING', 'RUNNING'].includes(statusCode);
        return {icon: partial ? '⏳' : '✅', text: detail || (Array.isArray(result) ? T('{count} items', {count: result.length}) : T('Done'))};
    }
    const text = String(content || '').trim().replace(/\s+/g, ' ');
    if (!isError && typeof isAcpToolPlaceholderResult === 'function' && isAcpToolPlaceholderResult(text)) {
        return {icon: '✅', text: T('Done')};
    }
    return {icon: /\b(error|failed|refused)\b/i.test(text) ? '❌' : '✅', text: text.slice(0, 110) || T('Done')};
}

function _agentResultSummary(content) {
    const lines = content.split('\n').filter(line => line.includes('|'));
    if (!lines.length) return null;
    const agents = lines.map(line => {
        const parts = line.split('|').map(part => part.trim());
        return {
            line,
            name: (parts[0] || '').replace(/\*\*/g, '').replace(/^[^\p{L}\p{N}_-]*/u, '').trim(),
            status: parts[1] || 'unknown',
        };
    });
    const counts = {running: 0, waiting: 0, broken: 0};
    for (const agent of agents) {
        if (Object.hasOwn(counts, agent.status)) counts[agent.status] += 1;
    }
    return {lines, agents, counts};
}

function _agentCountText(counts) {
    return [
        T('Running: {count}', {count: counts.running}),
        T('Waiting: {count}', {count: counts.waiting}),
        T('Broken: {count}', {count: counts.broken}),
    ];
}

// Platform notices (`system`) and Codex `warning` share one look: otherwise `system`
// falls through to `.chat-bot` and a delivery failure reads as an agent reply (#51).
function renderSystemChatEntry(type, content, ts) {
    if (type !== 'system' && type !== 'warning') return null;
    const el = document.createElement('div');
    el.className = 'codex-warning';
    if (type === 'system') el.dataset.chatSystem = '1';
    const icon = document.createElement('span');
    icon.className = 'codex-warning-icon';
    icon.textContent = '⚠';
    const body = document.createElement('span');
    body.textContent = content;
    el.append(icon, body);
    addTimestamp(el, ts);
    return el;
}

const COMPACT_EDIT_TOOLS = new Set(['Edit', 'MultiEdit', 'Write']);
const COMPACT_TASK_TOOLS = new Set([
    'mcp__orchestra__task_create',
    'mcp__orchestra__task_get',
    'mcp__orchestra__task_update',
    'mcp__orchestra__task_list',
]);
const COMPACT_AGENT_LIST_TOOLS = new Set([
    'mcp__orchestra__list_agents',
    'mcp__orchestra__list_orchestrators',
]);
const COMPACT_ORCHESTRA_ACK_TOOLS = new Set([
    'mcp__orchestra__kill_worker',
    'mcp__orchestra__stop_worker',
    'mcp__orchestra__rename_worker',
    'mcp__orchestra__change_worker_model',
    'mcp__orchestra__update_worker_description',
    'mcp__orchestra__merge_worker',
    'mcp__orchestra__bg_create',
]);
const COMPACT_ORCHESTRA_SIMPLE_TOOLS = new Set([
    ...COMPACT_ORCHESTRA_ACK_TOOLS,
    'mcp__orchestra__compact_worker',
    'mcp__orchestra__send_message',
    'mcp__orchestra__get_worker_logs',
    'mcp__orchestra__get_worker_info',
    'mcp__orchestra__bg_cancel',
]);
const ORCHESTRA_SPECIFIC_RESULT_TOOLS = new Set([
    'mcp__orchestra__task_create', 'mcp__orchestra__task_get', 'mcp__orchestra__task_update', 'mcp__orchestra__task_list',
    'mcp__orchestra__list_agents', 'mcp__orchestra__list_orchestrators', 'mcp__orchestra__bg_list',
    'mcp__orchestra__get_worker_info', 'mcp__orchestra__get_worker_logs', 'mcp__orchestra__compact_worker',
    'mcp__orchestra__kill_worker', 'mcp__orchestra__stop_worker', 'mcp__orchestra__rename_worker',
    'mcp__orchestra__change_worker_model', 'mcp__orchestra__update_worker_description',
    'mcp__orchestra__merge_worker', 'mcp__orchestra__send_message', 'mcp__orchestra__bg_create',
    'mcp__orchestra__bg_cancel', 'mcp__orchestra__send_file', 'mcp__orchestra__send_files',
    'mcp__orchestra__send_chart', 'mcp__orchestra__report_bug', 'mcp__orchestra__spawn_worker',
    'mcp__orchestra__dynamic_workflow',
]);

function _renderSendChartResult(card, content, ts) {
    const chartResultMatch = content.match(/\s*\|\s*chart:\s*(\/[^\s]+)\s*$/);
    if (!chartResultMatch) return false;
    const receipt = content.slice(0, chartResultMatch.index).trimEnd();
    if (receipt) {
        const receiptEl = document.createElement('div');
        receiptEl.className = 'text-xs';
        receiptEl.style.cssText = 'margin-top:6px;color:var(--ink-body);white-space:pre-wrap;overflow-wrap:anywhere';
        receiptEl.textContent = receipt;
        card.appendChild(receiptEl);
    }
    const chartPath = chartResultMatch[1];
    const filename = chartPath.split('/').pop() || '';
    const chartStatus = document.createElement('div');
    chartStatus.className = 'text-xs';
    chartStatus.dataset.role = 'chart-status';
    chartStatus.style.cssText = 'margin-top:4px;color:var(--ink-dim)';
    if (!/^\S+\.png$/i.test(filename)) {
        chartStatus.textContent = T('⚠️ Chart unavailable: invalid file — {path}', {path: chartPath});
        card.appendChild(chartStatus);
    } else {
        const image = document.createElement('img');
        image.src = `/charts/${encodeURIComponent(filename)}`;
        image.alt = 'Chart';
        image.loading = 'lazy';
        image.decoding = 'async';
        image.style.cssText = 'display:block;margin-top:6px;max-width:100%;max-height:360px;border-radius:8px;border:1px solid rgba(99,102,241,0.2);cursor:pointer';
        image.dataset.lightbox = '1';
        image.addEventListener('click', () => openImageLightbox(image.src, { sourceEl: image }));
        image.addEventListener('error', () => {
            image.remove();
            chartStatus.textContent = T('⚠️ Chart unavailable: file not found — {path}', {path: chartPath});
            chartStatus.style.color = '#fbbf24';
            card.appendChild(chartStatus);
        }, {once: true});
        card.appendChild(image);
    }
    addTimestamp(card, ts);
    return true;
}

function _stripAntigravityTimestamps(text) {
    let clean = String(text || '').replace(/\r\n/g, '\n');
    let truncated = false;
    const truncProlog = clean.match(/^The tool's output was truncated[^\n]*(?:\n|$)(?:You can find[^\n]*(?:\n|$))?\n?/i);
    if (truncProlog) {
        truncated = true;
        clean = clean.slice(truncProlog[0].length);
    }
    clean = clean.replace(/^(?:(?:Created At|Completed At):[^\n]*(?:\n|$)){1,2}\n?/, '');
    return Object.assign(clean, {truncated});
}

function _parseBashResult(content) {
    let clean = String(content || '').replace(/\r\n/g, '\n');
    let truncated = false;
    const truncProlog = clean.match(/^The tool's output was truncated[^\n]*(?:\n|$)(?:You can find[^\n]*(?:\n|$))?\n?/i);
    if (truncProlog) {
        truncated = true;
        clean = clean.slice(truncProlog[0].length);
    }
    clean = clean.replace(/^(?:(?:Created At|Completed At):[^\n]*(?:\n|$)){1,2}\n?/, '');
    const match = clean.match(/^exit_code=(-?\d+)[ \t]*\n?/) ||
        clean.match(/^Command exited with code (-?\d+)\.\n+(?:Command output:[ \t]*\n?)?/);
    const body = match ? clean.slice(match[0].length) : clean;
    return {text: body, exitCode: match ? Number(match[1]) : null, truncated};
}

function _parseReadResult(content) {
    let text = String(content || '').replace(/\r\n/g, '\n');
    const truncProlog = text.match(/^The tool's output was truncated[^\n]*(?:\n|$)(?:You can find[^\n]*(?:\n|$))?\n?/i);
    const truncated = Boolean(truncProlog);
    if (truncProlog) text = text.slice(truncProlog[0].length);
    text = text.replace(/^(?:(?:Created At|Completed At):[^\n]*(?:\n|$)){1,2}\n?/, '');
    if (typeof isAcpToolPlaceholderResult === 'function' && isAcpToolPlaceholderResult(text, 'Read')) {
        return {text: '', stat: T('Completed without output'), truncated};
    }
    const stat = /^\d+ lines?, \d+ bytes?$/.test(text.trim()) ? text.trim() : '';
    const showing = text.match(/^Showing lines \d+[-–]\d+ of \d+\n/);
    if (showing) text = text.slice(showing[0].length).replace(/^\s*\d+: ?/gm, '');
    return {text, stat, truncated};
}

function _updateCompactToolResult(card, content, isBase64Image, isError = false) {
    liveStopToolClock(card);
    const resultSpan = card.querySelector('.compact-result');
    card.dataset.resultContent = content;
    card.dataset.resultIsError = isError ? '1' : '0';
    if (isError || /<tool_use_error>/.test(content)) {
        if (resultSpan) { resultSpan.textContent = '❌'; resultSpan.style.color = '#ef4444'; }
        return;
    }
    if (isBase64Image) {
        if (resultSpan) resultSpan.textContent = T('🖼 image');
        card.dataset.resultContent = '[image]';
        return;
    }

    const clean = content.replace(/^\{?"?result"?:\s*"?|"?\}?$/g, '').replace(/\\n/g, '\n');
    const rawName = card.dataset.toolRaw || '';
    const isSendChart = rawName === 'mcp__orchestra__send_chart' || rawName === 'send_chart';
    if (isSendChart && _renderSendChartResult(card, content, null)) {
        card.dataset.resultContent = content;
        return;
    }
    const isTask = COMPACT_TASK_TOOLS.has(rawName);
    const isAgentList = COMPACT_AGENT_LIST_TOOLS.has(rawName);
    if (!resultSpan) {
        card.dataset.resultContent = (isTask || isAgentList) ? content : clean;
        return;
    }

    if (typeof isAcpToolPlaceholderResult === 'function' && isAcpToolPlaceholderResult(content, rawName)) {
        resultSpan.textContent = isError ? '❌' : '✅';
        resultSpan.style.color = isError ? '#ef4444' : '#22c55e';
        return;
    }
    if (rawName === 'Bash') {
        const result = _parseBashResult(content);
        resultSpan.textContent = result.exitCode === null ? '📎 ' + result.text.slice(0, 40)
            : result.exitCode === 0 ? '✓ 0' : `✗ exit ${result.exitCode}`;
        resultSpan.style.color = result.exitCode === null ? '#64748b' : result.exitCode === 0 ? '#4ade80' : '#f87171';
    } else if (isTask) {
        let parsed = null;
        try { parsed = JSON.parse(content); } catch {}
        if (parsed?.error || (!parsed && /^\s*(?:error|failed|exception)[:\s]/i.test(clean))) {
            resultSpan.textContent = '❌';
        } else if (!parsed) {
            resultSpan.textContent = clean.trim() ? `✅ ${clean.trim().slice(0, 40)}` : '✅';
        } else if (rawName === 'mcp__orchestra__task_create') {
            const number = taskNum(parsed.par ?? parsed.task_id ?? parsed.id) || '?';
            resultSpan.textContent = T('✅ task #{number} created', {number});
        } else if (rawName === 'mcp__orchestra__task_get') {
            const number = taskNum(parsed.par ?? parsed.task_id ?? parsed.id) || '?';
            resultSpan.textContent = T('📋 reads task #{number}', {number});
        } else if (rawName === 'mcp__orchestra__task_list') {
            resultSpan.textContent = T('📋 reads task list ({count})', {count: (parsed.tasks || []).length});
        } else {
            const number = taskNum(parsed.par ?? parsed.task_id ?? parsed.id) || '?';
            const status = parsed.new_status || parsed.status;
            resultSpan.textContent = T('✏️ updates task #{number}{status}', {number, status: typeof status === 'string' && status ? ` · ${status}` : ''});
        }
    } else if (isAgentList) {
        const summary = _agentResultSummary(clean);
        if (summary) {
            resultSpan.textContent = T('{total} total · {counts}', {total: summary.agents.length, counts: _agentCountText(summary.counts).join(' · ')});
            resultSpan.style.color = summary.counts.broken ? '#ef4444' : summary.counts.waiting ? '#f59e0b' : '#64748b';
        } else {
            resultSpan.textContent = T('❌ no list');
        }
    } else if (rawName === 'mcp__orchestra__send_file') {
        resultSpan.textContent = clean.includes('error') ? '❌' : T('✅ sent');
    } else if (rawName === 'mcp__orchestra__send_files') {
        const info = _sendFilesResultInfo(content);
        resultSpan.textContent = info.hasError ? '❌' : T('✅ {n} sent', {n: info.count});
    } else if (COMPACT_ORCHESTRA_SIMPLE_TOOLS.has(rawName)) {
        const hasError = /error|fail/i.test(clean);
        if (COMPACT_ORCHESTRA_ACK_TOOLS.has(rawName)) resultSpan.textContent = hasError ? '❌' : '✅';
        else if (rawName === 'mcp__orchestra__send_message') {
            const recipient = clean.match(/sent to '(.+?)'/i);
            resultSpan.textContent = hasError ? '❌' : recipient ? `✅ → ${recipient[1]}` : '✅';
        } else if (rawName === 'mcp__orchestra__bg_cancel') {
            resultSpan.textContent = hasError ? '❌' : '⏹';
        } else if (rawName === 'mcp__orchestra__compact_worker') {
            const percentage = clean.match(/(\d+)%/);
            resultSpan.textContent = percentage ? `✅ ${percentage[1]}%` : '✅';
        } else if (rawName === 'mcp__orchestra__get_worker_info') {
            try {
                const worker = JSON.parse(clean);
                const status = worker.status === 'running' ? '🟢' : worker.status === 'idle' ? '🟡' : '⚪';
                resultSpan.textContent = `${status} ${worker.name || '?'}`;
            } catch {
                resultSpan.textContent = '✅';
            }
        } else {
            resultSpan.textContent = T('📎 {n} items', {n: clean.split('\n').filter(line => line.trim()).length});
        }
    } else if (rawName === 'Glob') {
        resultSpan.textContent = T('📎 {n} files', {n: clean.split('\n').filter(line => line.trim()).length});
    } else if (rawName === 'Skill') {
        resultSpan.textContent = clean.includes('error') ? '❌' : '✅';
    } else if (rawName === 'WebFetch' || rawName === 'mcp__websearch__web_fetch') {
        const singleLine = clean.replace(/\n/g, ' ');
        resultSpan.textContent = '📎 ' + (singleLine.length > 40 ? singleLine.slice(0, 40) + '…' : singleLine);
    } else if (rawName === 'mcp__orchestra__report_bug') {
        resultSpan.textContent = T('✅ reported');
    } else if (rawName === 'ToolSearch') {
        let toolName = '';
        try { toolName = JSON.parse(content).tool_name || ''; } catch {}
        if (!toolName) toolName = clean.match(/tool_name['":\s]+(\w+)/)?.[1] || '';
        resultSpan.textContent = toolName ? `✅ ${toolShortName(toolName)}` : T('✅ loaded');
    } else if (['mcp__websearch__search', 'mcp__websearch__search_web', 'WebSearch'].includes(rawName)) {
        const spec = codexWebSearchSpec(content);
        const preview = card.querySelector('.compact-preview');
        if (preview && spec) preview.textContent = codexWebSearchCompactLabel(spec);
        resultSpan.textContent = spec?.queries.length ? T('✅ {n} queries', {n: spec.queries.length}) : '✅';
    } else if (rawName === 'mcp__orchestra__spawn_worker') {
        resultSpan.textContent = clean.toLowerCase().includes('error') ? '❌' : T('✅ spawned');
    } else if (rawName.startsWith('mcp__orchestra__')) {
        const summary = _orchestraResultSummary(content, isError);
        resultSpan.textContent = `${summary.icon} ${summary.text}`;
        resultSpan.style.color = summary.icon === '❌' ? '#ef4444' : '#64748b';
    } else if (COMPACT_EDIT_TOOLS.has(rawName)) {
        resultSpan.textContent = T('📎 updated');
    } else if (rawName === 'Read') {
        let readShort = 'OK';
        try {
            const split = splitToolCallContent(card.dataset.toolContent);
            const filePath = normalizeToolCall(rawName, split.body).input?.file_path;
            if (filePath) readShort = displayRepoPath(filePath) || filePath;
        } catch {}
        resultSpan.textContent = '📖 ' + (_parseReadResult(content).stat || readShort);
    } else {
        const singleLine = clean.replace(/\n/g, ' ');
        resultSpan.textContent = '📎 ' + (singleLine.length > 40 ? singleLine.slice(0, 40) + '…' : singleLine);
    }
    card.dataset.resultContent = content;
}

function _renderCompactToolEntry(type, content, ts, payload, chat, anchor, insertAndFollow, isBase64Image, toolMeta, insertOptions) {
    if (!window.compactMode || (type !== 'tool' && type !== 'tool_result')) return false;
    if (type === 'tool_result') {
        const lazyMatch = _t3FindLazyToolForResult(chat, payload, anchor, true);
        if (lazyMatch) {
            const isError = payload?.tool_is_error === true || payload?.tool_is_error === 1 || /<tool_use_error>/.test(content);
            _t3RecordLazyToolResult(lazyMatch, content, ts, payload, isBase64Image, isError);
            return true;
        }
        const card = _toolForResult(chat, payload, anchor, true);
        if (card) {
            const isError = payload?.tool_is_error === true || payload?.tool_is_error === 1 || /<tool_use_error>/.test(content);
            _updateCompactToolResult(card, content, isBase64Image, isError);
            if (typeof _t3NotifyToolResult === 'function') _t3NotifyToolResult(card, content, ts, isError);
            return true;
        }
    }

    if (type === 'tool' && !_t3BypassCollapse) {
        const meta = toolMeta || _t3ExtractToolMeta(content, payload);
        if (_t3IsNoiseCategory(meta.category)) {
            const group = _t3GetOrCreateGroup(chat, anchor, ts, insertOptions);
            const toolUseId = payload?.tool_use_id || meta.parsed?._codex_item_id || '';
            if (toolUseId) liveRemoveToolInput(toolUseId);
            if (group.dataset.expanded !== '1') {
                const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
                const item = {
                    key: toolUseId || (payload?.id != null ? `log:${payload.id}` : `t3:${++_t3StepSeq}`),
                    kind: 'tool',
                    category: meta.category,
                    rawName: meta.rawName,
                    title: meta.title,
                    preview: meta.preview,
                    liveSummary: meta.liveSummary,
                    status: replaying ? 'done' : 'live',
                    node: null,
                    lazy: true,
                    compact: true,
                    rawContent: content,
                    rawPayload: payload,
                    toolUseId,
                    results: [],
                    tsMs: _t3ParseTs(ts, !replaying),
                    ts,
                };
                _t3AddStep(group, item);
                _t3RegisterLazyTool(group, item);
                _t3AdoptOrphanResultsForLazy(chat, group, item);
                _trimChatNodes(chat);
                return true;
            }
            const line = buildCompactToolLine(type, content, ts, payload);
            if (typeof _stampChatLogNode === 'function') _stampChatLogNode(line, payload);
            _t3AddStep(group, {
                key: toolUseId || (payload?.id != null ? `log:${payload.id}` : `t3:${++_t3StepSeq}`),
                kind: 'tool',
                category: meta.category,
                rawName: meta.rawName,
                title: meta.title,
                preview: meta.preview,
                liveSummary: meta.liveSummary,
                status: _replayingHistory ? 'done' : 'live',
                node: line,
                tsMs: _t3ParseTs(ts, !_replayingHistory),
                ts,
            });
            _trimChatNodes(chat);
            if (line.dataset.compactTool) liveStartToolClock(line, line.dataset.toolRaw, content, ts);
            _adoptOrphanResults(chat, line);
            return true;
        }
        _t3SealPrecedingGroup(chat, anchor, ts, insertOptions);
    }

    const line = buildCompactToolLine(type, content, ts, payload);
    if (type === 'tool' && line.dataset.toolUseId) liveRemoveToolInput(line.dataset.toolUseId);
    if (type === 'tool_result' && !_t3BypassCollapse && !isBase64Image) {
        if (line.hidden && line.style.display === 'none') {
            insertAndFollow(line, null, insertOptions);
            return true;
        }
        const cleanPrev = _t3SingleLinePreview(
            String(content || '').replace(/^<tool_use_error>([\s\S]*?)<\/tool_use_error>$/, '$1'),
            84,
        );
        const isError = payload?.tool_is_error === true || payload?.tool_is_error === 1 || /<tool_use_error>/.test(content);
        if (typeof _stampChatLogNode === 'function') _stampChatLogNode(line, payload);
        const group = _t3GetOrCreateGroup(chat, anchor, ts, insertOptions);
        _t3AddStep(group, {
            key: payload?.id != null ? `orphan-res:${payload.id}` : `orphan-res:${++_t3StepSeq}`,
            kind: 'tool_result',
            category: 'tool',
            rawName: 'tool_result',
            title: _t3IsRu() ? 'Результат инструмента' : 'Tool result',
            preview: cleanPrev,
            liveSummary: _t3IsRu() ? 'результат инструмента' : 'tool result',
            status: isError ? 'error' : 'ok',
            node: line,
            tsMs: _t3ParseTs(ts, !_replayingHistory),
            ts,
        });
        _trimChatNodes(chat);
        return true;
    }
    insertAndFollow(line, () => {
        _trimChatNodes(chat);
        if (type === 'tool' && line.dataset.compactTool) liveStartToolClock(line, line.dataset.toolRaw, content, ts);
        if (type === 'tool') _adoptOrphanResults(chat, line);
    }, insertOptions);
    return true;
}

function _findAdjacentStatusBadge(chat, anchor, dedupeKey) {
    if (!chat || !dedupeKey) return null;
    const isMatch = (el) => Boolean(el && el.dataset && el.dataset.statusKey === dedupeKey);
    if (anchor) {
        if (isMatch(anchor.previousElementSibling)) return { el: anchor.previousElementSibling, isPrependJoin: false };
        if (isMatch(anchor)) return { el: anchor, isPrependJoin: true };
        return null;
    }
    const last = chat.lastElementChild;
    return isMatch(last) ? { el: last, isPrependJoin: false } : null;
}

function _bumpStatusBadgeCount(badge, ts, isPrependJoin) {
    const nextCount = (Number(badge.dataset.statusCount) || 1) + 1;
    badge.dataset.statusCount = String(nextCount);
    const body = badge.querySelector('.chat-hidden-compact-capsule') || badge;
    const timeEl = body.querySelector('.chat-time');
    let pill = body.querySelector('.status-repeat-count');
    if (!pill) {
        pill = document.createElement('span');
        pill.className = 'status-repeat-count';
        if (body === badge) pill.style.cssText = 'margin-left:6px;padding:0 5px;border-radius:999px;font-size:10px;font-style:normal;background:rgba(148,163,184,0.16);color:#94a3b8;font-variant-numeric:tabular-nums';
        body.insertBefore(pill, timeEl);
    }
    pill.textContent = `×${nextCount}`;
    if (!isPrependJoin && ts) {
        if (timeEl) {
            timeEl.textContent = _formatChatTime(new Date(ts), true);
        } else {
            addTimestamp(body, ts);
        }
    }
}

function _emitStatusBadge(badge, ts, anchor, insertAndFollow, chat, insertOptions) {
    const capsule = badge.querySelector('.chat-hidden-compact-capsule');
    const dedupeKey = `${badge.className}|${capsule?.title ?? badge.textContent}`;
    const targetChat = chat || (typeof document !== 'undefined' ? document.getElementById('chat') : null);
    const adjacent = _findAdjacentStatusBadge(targetChat, anchor, dedupeKey);
    if (adjacent) {
        _bumpStatusBadgeCount(adjacent.el, ts, adjacent.isPrependJoin);
        return;
    }
    badge.dataset.statusKey = dedupeKey;
    badge.dataset.statusCount = '1';
    addTimestamp(capsule || badge, ts);
    insertAndFollow(badge, null, insertOptions);
}

function _renderStatusEntry(type, content, ts, anchor, insertAndFollow, payload, chat) {
    if (type !== 'status') return false;
    if (payload?.status_hidden === true) return true;
    if (/^(?:compact started \(context |compact done:|agentic compact )/i.test(content || '')) return true;
    // A status row may beat the authoritative `text` row through async logging.
    // Never finalize streamBubble on turn-end status or the later text becomes a duplicate answer.
    if (content?.startsWith('precompact timer')) return true;
    if (/^codex hook .+: (?:running|started|completed)(?: · \d+ms)?$/i.test(content || '')) return true;
    if (/^codex mcp .+: (?:starting|ready)$/i.test(content || '')) return true;
    if (/^compact started \(native Codex,/i.test(content || '')) return true;
    const liveStatus = !anchor && !(typeof _replayingHistory !== 'undefined' && _replayingHistory);
    if (liveStatus && /message accepted|queued until|steered into/i.test(content || '')) {
        _sealLiveStreamForChronologicalEntry(chat);
    }
    const statusInsertOpts = liveStatus ? { live: true } : null;

    const reset = payload?.context_reset;
    if (reset?.detected || reset?.kind === 'hidden_autocompact' || payload?.kind === 'hidden_autocompact'
        || /^🗜[\uFE0E\uFE0F]?\s*Antigravity\b/i.test(content || '')) {
        const [prev, next] = Number.isFinite(reset?.prev_pct) && Number.isFinite(reset?.new_pct)
            ? [reset.prev_pct, reset.new_pct]
            : (content || '').match(/(\d+(?:\.\d+)?)%\s*→\s*(\d+(?:\.\d+)?)%/)?.slice(1) || [];
        const badge = document.createElement('div');
        badge.className = 'chat-hidden-compact-banner';
        const capsule = document.createElement('span');
        capsule.className = 'chat-hidden-compact-capsule';
        capsule.setAttribute('role', 'group');
        capsule.innerHTML = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8h10M8 1.75v4m-2.25-2.25L8 5.75l2.25-2.25M8 14.25v-4m-2.25 2.25L8 10.25l2.25 2.25"/></svg>';
        const label = document.createElement('span');
        label.className = 'chat-hidden-compact-label';
        label.setAttribute('aria-hidden', 'true');
        const detail = (content || '').replace(/🗜[\uFE0E\uFE0F]?/gu, '').trim();
        const localizedLabel = T('Antigravity compacted context');
        label.textContent = prev !== undefined || !detail || /^(?:Antigravity compacted context|Antigravity сжал контекст)$/i.test(detail)
            ? localizedLabel : detail;
        capsule.appendChild(label);
        capsule.title = label.textContent;
        if (prev !== undefined) {
            const values = document.createElement('span');
            values.className = 'chat-hidden-compact-values';
            values.setAttribute('aria-hidden', 'true');
            values.textContent = ` · ${prev}% → ${next}%`;
            capsule.appendChild(values);
            capsule.title += values.textContent;
            const shortLabel = document.createElement('span');
            shortLabel.className = 'chat-hidden-compact-short-label';
            shortLabel.setAttribute('aria-hidden', 'true');
            shortLabel.textContent = T('Compacted');
            capsule.insertBefore(shortLabel, label);
        }
        badge.appendChild(capsule);
        _emitStatusBadge(badge, ts, anchor, insertAndFollow, chat, statusInsertOpts);
        return true;
    }

    if (/^grok mcp ready\b/i.test(content || '')) {
        const badge = document.createElement('div');
        badge.className = 'text-center text-xs py-1 text-emerald-400 italic';
        badge.dataset.i18nSkip = '1';  // строка приходит готовой с сервера
        badge.textContent = `🔌 ${content}`;
        _emitStatusBadge(badge, ts, anchor, insertAndFollow, chat, statusInsertOpts);
        return true;
    }

    const nativeCodexCompact = (content || '').match(
        /^compact done \(native Codex\):\s*(\d+)%\s*→\s*(\d+)%/i
    );
    const rateLimit = _parseRateLimitStatus(content);
    const codexReconnect = content.startsWith('codex reconnecting:');
    const codexSteer = content === 'message steered into active Codex turn';
    const queuedSteer = content.match(/^message accepted and queued(?: — waiting for (.+))?$/);
    const codexReroute = content.startsWith('model rerouted:');
    const codexHook = content.startsWith('codex hook ');
    const codexMcp = content.startsWith('codex mcp ');
    const codexCompaction = content.includes('codex context compact');
    const badge = document.createElement('div');
    if (rateLimit) {
        if (!anchor && !scrollAfterLoad && !_replayingHistory) {
            _showRateLimitBanner(selectedAgent, rateLimit.retry, rateLimit.max, rateLimit.delay);
        }
        badge.className = 'text-center text-xs py-1 text-amber-400 italic';
        badge.textContent = T('⏳ Rate limit — Anthropic temporarily limited requests, retry {retry}/{max} in {delay}s (this is NOT your subscription limit)', {retry: rateLimit.retry, max: rateLimit.max, delay: rateLimit.delay});
    } else if (codexReconnect) {
        badge.className = 'text-center text-xs py-1 text-amber-400 italic';
        badge.textContent = `🔌 ${T('Codex reconnecting')} — ${content.slice('codex reconnecting:'.length).trim()}`;
    } else if (queuedSteer) {
        badge.className = 'text-center text-xs py-1 text-amber-400 italic';
        badge.textContent = queuedSteer[1]
            ? T('⏳ Message queued. Waiting for {tools} to finish.', {tools: queuedSteer[1]})
            : T('⏳ Message queued while the tool batch settles');
    } else if (codexSteer) {
        badge.className = 'text-center text-xs py-1 text-cyan-400 italic';
        badge.textContent = T('↪ Message steered into the current Codex turn');
    } else if (codexReroute) {
        badge.className = 'text-center text-xs py-1 text-fuchsia-400 italic';
        badge.textContent = `⇄ ${T('Codex model rerouted')} — ${content.slice('model rerouted:'.length).trim()}`;
    } else if (codexHook) {
        badge.className = 'text-center text-xs py-1 text-sky-400 italic';
        badge.dataset.i18nSkip = '1';  // строка приходит готовой с сервера
        badge.textContent = `⌁ ${content}`;
    } else if (codexMcp) {
        badge.className = 'text-center text-xs py-1 text-emerald-400 italic';
        badge.dataset.i18nSkip = '1';  // строка приходит готовой с сервера
        badge.textContent = `🔌 ${content}`;
    } else if (nativeCodexCompact) {
        badge.className = 'text-center text-xs py-1 text-amber-300 italic';
        badge.textContent = `🗜 ${T('Codex context compacted natively')} · ${nativeCodexCompact[1]}% → ${nativeCodexCompact[2]}% · ${T('same thread')}`;
    } else if (codexCompaction) {
        badge.className = 'text-center text-xs py-1 text-amber-300 italic';
        badge.textContent = T('🗜 Codex context compacted');
    } else {
        badge.className = 'text-center text-xs py-1 text-slate-500 italic';
        badge.dataset.i18nSkip = '1';  // строка приходит готовой с сервера
        badge.textContent = `⚡ ${content}`;
    }
    _emitStatusBadge(badge, ts, anchor, insertAndFollow, chat, statusInsertOpts);
    return true;
}

const SUBAGENT_LIFECYCLE_TYPES = new Set([
    'subagent_start',
    'subagent_end',
    'subagent_progress',
]);

// Часы живой фоновой задачи. Единственный владелец интервала — сам узел: таймер
// снимается и при финише (`_stopSubagentClock`), и при исчезновении узла из DOM, иначе
// обрезка чата по MAX_CHAT_NODES оставила бы вечно тикающие таймеры на удалённых баблах.
const _SA_CLOCK_TICK_MS = 1000;
const _SA_CLOCK_MAX_AGE_MS = 6 * 3600 * 1000;

function _formatSubagentElapsed(seconds) {
    const total = Math.max(0, Math.floor(seconds));
    const mins = Math.floor(total / 60);
    return mins ? `${mins}:${String(total % 60).padStart(2, '0')}` : `${total}s`;
}

function _startSubagentClock(element, ts) {
    const started = ts ? new Date(ts).getTime() : Date.now();
    const base = Number.isFinite(started) ? started : Date.now();
    // A start row from a session that died without its end row must not tick forever.
    if (Date.now() - base > _SA_CLOCK_MAX_AGE_MS) return;
    const clock = document.createElement('span');
    clock.className = 'sa-clock';
    clock._clockOwner = element;
    clock.style.cssText = 'margin-left:6px;color:var(--accent-violet);font-size:10px;font-variant-numeric:tabular-nums';
    (element.firstElementChild || element).appendChild(clock);
    const tick = () => {
        // The first tick runs before the card is inserted: only a card that WAS in the
        // DOM and left it (chat trimming) stops its clock. Checking isConnected alone
        // removed every clock at birth, so background tasks never showed one.
        if (!element.isConnected) {
            if (element._saClockSeen) return _stopSubagentClock(element);
        } else {
            element._saClockSeen = true;
        }
        // A foreground Bash call runs as a task too: its own timeout bounds the task.
        const callId = element.dataset.saToolUseId;
        const call = callId ? $('#chat')?.querySelector(`[data-tool-use-id="${CSS.escape(callId)}"]`) : null;
        const timeoutMs = Number(call?.dataset.toolTimeoutMs || 0);
        clock.textContent = timeoutMs
            ? liveRunLabel(Date.now() - base, timeoutMs)
            : T('⏳ running {elapsed}', {elapsed: _formatSubagentElapsed((Date.now() - base) / 1000)});
    };
    tick();
    element._saClockId = setInterval(tick, _SA_CLOCK_TICK_MS);
}

function _stopSubagentClock(element) {
    if (element?._saClockId) {
        clearInterval(element._saClockId);
        element._saClockId = null;
    }
    element?.querySelector?.('.sa-clock')?.remove();
}

function _renderSubagentLifecycleEntry(type, content, ts, payload, chat, insertAndFollow) {
    if (!SUBAGENT_LIFECYCLE_TYPES.has(type)) return false;
    const parts = content.split('|').map(part => part.trim());
    const meta = {};
    const textParts = [];
    for (const part of parts) {
        const separator = part.indexOf('=');
        if (separator > 0 && /^\w+$/.test(part.slice(0, separator))) {
            meta[part.slice(0, separator)] = part.slice(separator + 1);
        } else if (part) {
            textParts.push(part);
        }
    }
    const description = textParts[0] || textParts[1] || '';
    const subagentId = payload?.subagent_id || meta.id || '';
    const isBackground = meta.type === 'local_bash';
    const element = document.createElement('div');
    element.style.cssText = 'font-size:11px;padding:4px 10px;margin:2px 0;border-radius:6px;overflow-wrap:anywhere';

    if (type === 'subagent_start') {
        element.style.cssText += ';border-left:3px solid var(--accent-violet);background:rgba(99,102,241,0.06);color:#c4b5fd';
        if (subagentId) element.dataset.subagentId = subagentId;
        if (meta.tool_use_id) element.dataset.saToolUseId = meta.tool_use_id;
        element.dataset.subagentKind = isBackground ? 'background' : 'agent';
        const header = document.createElement('div');
        header.style.cssText = 'cursor:pointer;user-select:none';
        const noun = isBackground ? T('Background task') : T('Sub-agent');
        header.innerHTML = `<span class="sa-caret">▶</span> ${isBackground ? '⚙️' : '🤖'} <span style="color:var(--ink)">${noun}: "${DOMPurify.sanitize(description)}"</span>${meta.type ? ` <span style="color:var(--ink-dim);font-size:10px">(${DOMPurify.sanitize(meta.type)})</span>` : ''}`;
        // Между `subagent_start` и `subagent_end` НЕТ ни одного события (замер 28.08:
        // 239 задач, только два события на задачу). Поэтому единственный честный признак
        // жизни — часы, которые идут у клиента. Медиана задачи 3.5 с, но p90 = 34 с и
        // максимум 598 с: без тикающего счётчика долгая задача неотличима от повисшей.
        const body = document.createElement('div');
        body.className = 'sa-body';
        body.style.cssText = 'margin-top:4px;padding-left:14px;border-left:1px dashed #4c1d95;display:none;font-size:10px;color:var(--ink-muted);white-space:pre-wrap;max-height:300px;overflow-y:auto';
        let expanded = false;
        header.addEventListener('click', () => {
            expanded = !expanded;
            body.style.display = expanded ? 'block' : 'none';
            header.querySelector('.sa-caret').textContent = expanded ? '▼' : '▶';
        });
        element.append(header, body);
        _startSubagentClock(element, ts);
    } else if (type === 'subagent_progress') {
        const tokenCount = parseInt(meta.tokens || '0');
        const tokens = meta.tokens ? (tokenCount >= 1000 ? (tokenCount / 1000).toFixed(1) + 'k' : meta.tokens) : '';
        const line = `⏳ ${meta.tool ? T('using {tool}', {tool: toolShortName(meta.tool)}) : T('working')}`
            + (tokens ? ` | ${T('{n} tokens', {n: tokens})}` : '');
        const host = subagentId ? chat.querySelector(`[data-subagent-id="${CSS.escape(subagentId)}"]`) : null;
        if (host) {
            let progress = host.querySelector('.sa-progress');
            if (!progress) {
                progress = document.createElement('div');
                progress.className = 'sa-progress';
                progress.style.cssText = 'font-size:10px;color:var(--ink-dim);padding-left:14px;margin-top:2px';
                host.appendChild(progress);
            }
            progress.textContent = line;
            return true;
        }
        element.style.cssText += ';color:var(--ink-dim)';
        element.textContent = `⏳ ${isBackground ? T('Background task') : T('Sub-agent')} "${description}" — ${line}`;
    } else {
        const succeeded = !meta.status || ['completed', 'shutdown'].includes(meta.status);
        const host = subagentId ? chat.querySelector(`[data-subagent-id="${CSS.escape(subagentId)}"]`) : null;
        const summary = textParts.slice(1).join(' | ').trim();
        if (host) {
            const header = host.querySelector('div');
            const noun = host.dataset.subagentKind === 'background' ? T('Background task') : T('Sub-agent');
            if (header) header.innerHTML = `<span class="sa-caret">▶</span> ${succeeded ? '✅' : '❌'} <span style="color:var(--ink)">${noun} ${succeeded ? T('done') : T('failed')}: "${DOMPurify.sanitize(description)}"</span>`;
            host.querySelector('.sa-progress')?.remove();
            _stopSubagentClock(host);
            host.dataset.subagentDone = '1';
            if (summary) {
                const summaryElement = document.createElement('div');
                summaryElement.style.cssText = 'font-size:10px;color:var(--ink-muted);margin-top:2px;padding-left:14px;white-space:pre-wrap';
                summaryElement.textContent = summary;
                host.appendChild(summaryElement);
            }
            host.style.borderLeftColor = succeeded ? '#22c55e' : '#ef4444';
            return true;
        }
        element.style.cssText += `;border-left:3px solid ${succeeded ? '#22c55e' : '#ef4444'};background:rgba(${succeeded ? '34,197,94' : '239,68,68'},0.06);color:${succeeded ? '#86efac' : '#fca5a5'}`;
        const noun = isBackground ? 'Background task' : 'Sub-agent';
        element.innerHTML = `${succeeded ? '✅' : '❌'} <span style="color:var(--ink)">${noun} ${succeeded ? 'completed' : 'failed'}${description ? ': "'+DOMPurify.sanitize(description)+'"' : ''}</span>`;
        if (summary) {
            const summaryElement = document.createElement('div');
            summaryElement.style.cssText = 'font-size:10px;color:var(--ink-muted);margin-top:2px;padding-left:20px;white-space:pre-wrap';
            summaryElement.textContent = summary.length > 300 ? summary.slice(0, 300) + '…' : summary;
            element.appendChild(summaryElement);
        }
    }

    addTimestamp(element, ts);
    insertAndFollow(element, () => {
        if (type !== 'subagent_start' || !subagentId) return;
        _flushPendingSubagentLogs(subagentId, subagentId);
        _flushPendingSubagentLogs(meta.tool_use_id, subagentId);
    });
    return true;
}

function _workflowInputGroups(data) {
    if (Array.isArray(data.tasks)) return [{title: '', tasks: data.tasks}];
    if (!Array.isArray(data.stages)) return [];
    return data.stages.map((stage, stageIndex) => {
        let tasks = Array.isArray(stage.tasks) ? stage.tasks : [];
        let template = '';
        let items = [];
        if (!tasks.length && typeof stage.prompt === 'string' && Array.isArray(stage.items)) {
            template = stage.prompt;
            items = stage.items;
            tasks = stage.items.map(item => ({
                prompt: stage.prompt.replaceAll('{item}', typeof item === 'string' ? item : JSON.stringify(item)),
                model: stage.model,
            }));
        }
        return {title: T('Stage {n}', {n: stageIndex + 1}), tasks, template, items};
    });
}

function _workflowModeLabel(mode) {
    return ({parallel: T('Parallel'), chain: T('Chain'), stages: T('Stages')})[mode] || mode || T('Parallel');
}

function _workflowModelLabel(model) {
    const label = _modelLabel(model || 'luna');
    return label && label === label.toLowerCase()
        ? label[0].toUpperCase() + label.slice(1)
        : label;
}

function _workflowShortText(value, limit = 120) {
    const text = String(value || '').replace(/\s+/g, ' ').trim();
    return text.length > limit ? text.slice(0, limit - 1) + '…' : text;
}

function _compactWorkflowPrompts(tasks) {
    const prompts = tasks.map(task => String(task.prompt || ''));
    if (!prompts.length || prompts.some(prompt => !prompt)) return null;
    if (prompts.every(prompt => prompt === prompts[0])) {
        return {template: prompts[0], variants: prompts.map(() => '')};
    }
    let prefixLength = Math.min(...prompts.map(prompt => prompt.length));
    for (let i = 0; i < prefixLength; i++) {
        if (!prompts.every(prompt => prompt[i] === prompts[0][i])) { prefixLength = i; break; }
    }
    let suffixLength = Math.min(...prompts.map(prompt => prompt.length)) - prefixLength;
    for (let i = 1; i <= suffixLength; i++) {
        const character = prompts[0][prompts[0].length - i];
        if (!prompts.every(prompt => prompt[prompt.length - i] === character)) { suffixLength = i - 1; break; }
    }
    let variantStart = prefixLength;
    let variantEnd = prompts[0].length - suffixLength;
    const wordCharacter = character => /[\p{L}\p{N}_-]/u.test(character);
    while (variantStart > 0 && wordCharacter(prompts[0][variantStart - 1])) variantStart--;
    while (variantEnd < prompts[0].length && wordCharacter(prompts[0][variantEnd])) variantEnd++;
    const suffixExpansion = variantEnd - (prompts[0].length - suffixLength);
    const variants = prompts.map(prompt => prompt.slice(
        variantStart, prompt.length - suffixLength + suffixExpansion,
    ));
    const sharedLength = prompts[0].length - variants[0].length;
    const longestVariant = Math.max(...variants.map(value => value.length));
    if (sharedLength < 40 || sharedLength < longestVariant * 2) return null;
    return {
        template: prompts[0].slice(0, variantStart) + (longestVariant ? '{item}' : '')
            + prompts[0].slice(variantEnd),
        variants,
        sharedLength,
    };
}

function _workflowInputCard(div, data, header) {
    const groups = _workflowInputGroups(data);
    const count = groups.reduce((n, group) => n + group.tasks.length, 0);
    const mode = data.mode || (groups.length > 1 ? 'stages' : 'parallel');
    const taskCount = count === 1 ? T('1 task') : T('{n} tasks', {n: count});
    header.textContent = T('🧩 Workflow · {mode} · {tasks}', {
        mode: _workflowModeLabel(mode), tasks: taskCount,
    });
    header.style.color = '#a78bfa';
    div.dataset.isWorkflowCard = '1';
    div.dataset.workflowMode = mode;
    const summary = document.createElement('div');
    summary.className = 'workflow-card-summary';
    summary.style.cssText = 'display:grid;grid-template-columns:auto 1fr;gap:2px 10px;margin-top:5px;font-size:10px;color:var(--ink-body)';
    const row = (label, value) => {
        if (value == null || value === '') return;
        const key = document.createElement('span'); key.style.color = '#64748b'; key.textContent = label;
        const val = document.createElement('span'); val.style.cssText = 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap'; val.textContent = String(value);
        summary.append(key, val);
    };
    const models = [...new Set(groups.flatMap(group => group.tasks.map(task => _workflowModelLabel(task.model))))];
    row(T('Mode'), _workflowModeLabel(mode));
    row(T('Tasks / stages'), `${count}${mode === 'stages' ? ` / ${groups.length}` : ''}`);
    row(T('Models'), models.join(', ') || _modelLabel('luna'));
    row(T('Budget'), data.budget_usd != null ? `${MODEL_COST_CURRENCY}${data.budget_usd}` : '');
    row(T('Call limit'), data.max_calls);
    row(T('Concurrency'), data.max_concurrency);
    row(T('Task'), data.task_id);
    row(T('Repository'), data.repo);
    div.appendChild(summary);

    const list = document.createElement('div');
    list.style.cssText = 'display:flex;flex-direction:column;gap:4px;margin-top:7px';
    groups.forEach((group, stageIndex) => {
        if (group.title) {
            const title = document.createElement('div');
            title.style.cssText = 'font-size:10px;color:var(--accent-violet);font-weight:600;margin-top:3px';
            title.textContent = group.title;
            list.appendChild(title);
        }
        const templateItems = group.items || [];
        const compact = group.template
            ? {template: group.template, variants: templateItems.map(item => typeof item === 'string' ? item : JSON.stringify(item))}
            : group.tasks.length > 1 ? _compactWorkflowPrompts(group.tasks) : null;
        if (compact) {
            const item = document.createElement('div');
            item.style.cssText = 'padding:5px 7px;border-radius:6px;background:rgba(30,41,59,.38);font-size:10px;color:var(--ink-body)';
            const promptDetails = document.createElement('details');
            const summary = document.createElement('summary');
            summary.style.cssText = 'cursor:pointer;display:flex;gap:7px;align-items:center';
            const label = document.createElement('span'); label.style.cssText = 'color:var(--ink-dim);flex:none';
            label.textContent = `×${group.tasks.length}`;
            const preview = document.createElement('span'); preview.style.cssText = 'min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1';
            preview.textContent = _workflowShortText(compact.template, 110);
            const models = [...new Set(group.tasks.map(task => _workflowModelLabel(task.model)))];
            const model = document.createElement('span'); model.style.cssText = 'color:var(--accent-violet);flex:none';
            model.textContent = models.join(', ');
            summary.append(label, preview, model);
            const full = document.createElement('div');
            full.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-muted);margin:5px 0 0 20px';
            full.textContent = compact.template;
            promptDetails.append(summary, full);
            item.appendChild(promptDetails);
            if (templateItems.length) {
                const values = document.createElement('div');
                values.style.cssText = 'margin:4px 0 0 20px;color:var(--ink-body);white-space:pre-wrap;overflow-wrap:anywhere';
                values.textContent = T('Items: {values}', {
                    values: templateItems.map(value => _workflowShortText(typeof value === 'string' ? value : JSON.stringify(value), 80)).join(' · '),
                });
                item.appendChild(values);
            } else if (compact.variants.length && compact.variants.some(value => value !== compact.variants[0])) {
                const differences = document.createElement('div');
                differences.style.cssText = 'margin:4px 0 0 20px;color:var(--ink-body);white-space:pre-wrap;overflow-wrap:anywhere';
                differences.textContent = T('Differs: {values}', {
                    values: compact.variants.map(value => _workflowShortText(value, 80)).join(' · '),
                });
                item.appendChild(differences);
            } else if (compact.variants.every(value => value === compact.variants[0])) {
                const identical = document.createElement('div');
                identical.style.cssText = 'margin:4px 0 0 20px;color:var(--ink-dim)';
                identical.textContent = T('{n} identical prompts', {n: compact.variants.length});
                item.appendChild(identical);
            }
            list.appendChild(item);
        } else group.tasks.forEach((task, taskIndex) => {
            const item = document.createElement('details');
            item.style.cssText = 'padding:5px 7px;border-radius:6px;background:rgba(30,41,59,.38);font-size:10px;color:var(--ink-body)';
            const prompt = String(task.prompt || '');
            const summary = document.createElement('summary');
            summary.style.cssText = 'cursor:pointer;display:flex;gap:7px;align-items:center';
            const label = document.createElement('span'); label.style.cssText = 'color:var(--ink-dim);flex:none';
            label.textContent = mode === 'stages' ? `${stageIndex + 1}.${taskIndex + 1}` : `${taskIndex + 1}.`;
            const preview = document.createElement('span'); preview.style.cssText = 'min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1';
            preview.textContent = _workflowShortText(prompt, 110) || T('No prompt');
            const model = document.createElement('span'); model.className = 'ds-model-text'; model.style.cssText = 'flex:none';
            model.style.setProperty('--ds-c', modelColorVar(task.model || 'luna'));
            model.textContent = _workflowModelLabel(task.model);
            summary.append(label, preview, model);
            const full = document.createElement('div'); full.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-muted);margin:5px 0 0 20px';
            full.textContent = prompt;
            item.append(summary, full);
            list.appendChild(item);
        });
    });
    div.appendChild(list);
    const status = document.createElement('div');
    status.dataset.role = 'workflow-status';
    status.style.cssText = 'margin-top:7px;font-size:10px;color:var(--ink-dim)';
    status.textContent = T('Loading run status…');
    div.appendChild(status);
    const detail = document.createElement('div');
    detail.dataset.role = 'workflow-detail';
    div.appendChild(detail);
    div.dataset.isEdit = '1';
}

function _workflowElapsed(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    const hours = Math.floor(value / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    const secs = value % 60;
    return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${secs}s` : `${secs}s`;
}

function _renderWorkflowStatus(card, data) {
    const status = card.querySelector('[data-role="workflow-status"]');
    const detail = card.querySelector('[data-role="workflow-detail"]');
    if (!status || !detail) return;
    const counts = data.counts || {};
    const total = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0);
    const isComplete = Boolean(data.complete && data.finished);
    const isPartial = Boolean(data.finished && !data.complete);
    const tone = counts.failed ? '#f87171' : isComplete ? '#4ade80' : '#38bdf8';
    status.style.color = tone;
    status.textContent = `${isComplete ? T('✅ Complete') : isPartial ? T('⚠️ Partial') : T('⏳ In progress')} · ${T('{completed}/{total} ready', {completed: counts.completed || 0, total})} · ${T('{running} running', {running: counts.running || 0})} · ${T('{waiting} waiting', {waiting: counts.waiting || 0})} · ${T('{failed} failed', {failed: counts.failed || 0})} · ${MODEL_COST_CURRENCY}${Number(data.spent_usd || 0).toLocaleString(orchLocale(), {minimumFractionDigits: 2, maximumFractionDigits: 2})} / ${MODEL_COST_CURRENCY}${Number(data.budget_usd || 0).toLocaleString(orchLocale(), {minimumFractionDigits: 2, maximumFractionDigits: 2})} · ${_workflowElapsed(data.elapsed_seconds)}`;
    detail.replaceChildren();
    const scheduler = data.scheduler || {};
    if (scheduler.limit != null) {
        const line = document.createElement('div');
        line.style.cssText = 'margin-top:5px;color:var(--ink-muted);font-size:10px';
        line.textContent = T('Shared slots {active}/{limit} · queued {queued} · {reason}', {
            active: Number(scheduler.active || 0), limit: Number(scheduler.limit),
            queued: Number(scheduler.queued || 0),
            reason: String(scheduler.reason || ''),
        });
        detail.appendChild(line);
    }
    for (const stage of data.stages || []) {
        const section = document.createElement('div');
        section.style.cssText = 'display:flex;flex-direction:column;gap:3px;margin-top:5px';
        if (card.dataset.workflowMode === 'stages') {
            const heading = document.createElement('div');
            heading.style.cssText = 'font-size:10px;color:var(--accent-violet);font-weight:600';
            heading.textContent = T('Stage {n}', {n: Number(stage.index) + 1});
            section.appendChild(heading);
        }
        for (const task of stage.tasks || []) {
            const row = document.createElement('div');
            row.style.cssText = 'padding:5px 7px;border-radius:6px;background:rgba(30,41,59,.38);font-size:10px;color:var(--ink-body)';
            const state = {running: '🔵', waiting: '⏳', completed: '✅', failed: '❌', pending: '◯'}[task.status] || '◯';
            const line = document.createElement('div');
            line.style.cssText = 'display:flex;gap:7px;align-items:center';
            const label = document.createElement('span'); label.style.cssText = 'color:var(--ink-dim);flex:1'; label.textContent = task.label || '';
            const model = document.createElement('span'); model.className = 'ds-model-text'; model.style.cssText = 'flex:none'; model.style.setProperty('--ds-c', modelColorVar(task.model || 'luna')); model.textContent = _workflowModelLabel(task.model);
            const badge = document.createElement('span'); badge.textContent = task.status === 'waiting' ? T('⏳ queue {position}', {position: task.position || '?'}) : state; badge.title = task.status === 'waiting' ? T('Waiting in shared queue · position {position}', {position: task.position || '?'}) : task.status || '';
            line.append(label, model, badge);
            row.appendChild(line);
            if (task.error) {
                const error = document.createElement('div'); error.style.cssText = 'margin:4px 0 0 22px;color:var(--danger-ink);white-space:pre-wrap;overflow-wrap:anywhere'; error.textContent = task.error;
                row.appendChild(error);
            }
            const answerPreview = task.answer_preview ?? task.answer;
            if (answerPreview != null) {
                const answer = document.createElement('details'); answer.style.margin = '4px 0 0 22px';
                const answerSummary = document.createElement('summary'); answerSummary.style.cssText = 'cursor:pointer;color:var(--ok-soft)';
                answerSummary.textContent = T('Answer: {preview}', {preview: _workflowShortText(typeof answerPreview === 'string' ? answerPreview : JSON.stringify(answerPreview), 100)});
                const answerBody = document.createElement('pre'); answerBody.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-body);font:inherit;margin:4px 0';
                answerBody.textContent = task.answer != null ? (typeof task.answer === 'string' ? task.answer : JSON.stringify(task.answer, null, 2)) : T('Loading…');
                answer.append(answerSummary, answerBody); row.appendChild(answer);
                if (task.result_url) {
                    answer.addEventListener('toggle', async () => {
                        if (!answer.open || answer.dataset.loaded === '1') return;
                        answer.dataset.loaded = '1';
                        try {
                            const result = await api(task.result_url);
                            const full = result && Object.hasOwn(result, 'data') ? result.data : result;
                            answerBody.textContent = typeof full === 'string' ? full : JSON.stringify(full, null, 2);
                        } catch {
                            answer.dataset.loaded = '0';
                            answerBody.textContent = T('Result is temporarily unavailable.');
                        }
                    });
                    const link = document.createElement('a'); link.href = task.result_url; link.target = '_blank'; link.rel = 'noopener noreferrer';
                    link.style.cssText = 'display:inline-block;margin:3px 0 0 22px;color:var(--accent);text-decoration:underline';
                    link.textContent = T('📎 Open result file'); row.appendChild(link);
                }
            }
            section.appendChild(row);
        }
        detail.appendChild(section);
    }
}

async function _refreshWorkflowCard(card, runId) {
    if (!card.isConnected) return false;
    try {
        const data = await api(`/api/bg/workflows/${encodeURIComponent(runId)}`);
        if (!card.isConnected) return false;
        if (data.available) _renderWorkflowStatus(card, data);
        else {
            const status = card.querySelector('[data-role="workflow-status"]');
            if (status) status.textContent = T('Run files unavailable; call details are shown above.');
        }
        return !data.finished;
    } catch (error) {
        const status = card.querySelector('[data-role="workflow-status"]');
        if (status) status.textContent = String(error.message || '').startsWith('404')
            ? T('Run files unavailable; call details are shown above.')
            : T('Run status is temporarily unavailable.');
        return false;
    }
}

function _watchWorkflowCard(card, runId) {
    if (!runId || card.dataset.workflowRunId === runId) return;
    card.dataset.workflowRunId = runId;
    let timer = null;
    const poll = async () => {
        const again = await _refreshWorkflowCard(card, runId);
        if (again && card.isConnected) timer = setTimeout(poll, 5000);
    };
    poll();
    card.addEventListener('DOMNodeRemoved', () => { if (timer) clearTimeout(timer); }, {once: true});
}

const _pendingAcpToolInputs = new Map();
function _updateAcpToolInput(content, payload) {
    const id = payload?.tool_use_id;
    if (!id) return;
    const lazyEntry = _t3LazyToolsById.get(id);
    if (lazyEntry && lazyEntry.item && lazyEntry.item.lazy) {
        lazyEntry.item.rawContent = content;
        lazyEntry.item.rawPayload = {...lazyEntry.item.rawPayload, ...payload,
            history_deferred: false, trunc: payload.trunc, projection: payload.projection};
        const meta = _t3ExtractToolMeta(content, lazyEntry.item.rawPayload);
        lazyEntry.item.category = meta.category;
        lazyEntry.item.rawName = meta.rawName;
        lazyEntry.item.title = meta.title;
        lazyEntry.item.preview = meta.preview;
        lazyEntry.item.liveSummary = meta.liveSummary;
        _t3UpdateGroupHeader(lazyEntry.group);
        return;
    }
    const chat = _chatRoot();
    const compact = _toolForResult(chat, payload, null, true);
    if (compact && compact.dataset.toolContent !== content) {
        const fresh = buildCompactToolLine('tool', content, null, payload);
        compact.dataset.toolContent = content;
        compact.dataset.toolRaw = fresh.dataset.toolRaw;
        const result = compact.querySelector('.compact-result');
        compact.replaceChildren(...fresh.childNodes);
        if (result) compact.querySelector('.compact-result').replaceWith(result);
        _stampChatLogNode(compact, payload);
    }
    const host = _toolForResult(chat, payload, null, false);
    if (!host && compact) return;
    if (!host) {
        _pendingAcpToolInputs.set(id, {content, payload});
        if (_pendingAcpToolInputs.size > 256) _pendingAcpToolInputs.delete(_pendingAcpToolInputs.keys().next().value);
        return;
    }
    if (host.dataset.toolContent === content) return;
    const result = host._acpResult;
    const output = host.querySelector('.codex-live-output');
    const replacement = document.createElement('div');
    replacement.className = host.className;
    for (const [key, value] of Object.entries(host.dataset)) replacement.dataset[key] = value;
    host.replaceWith(replacement);
    _renderFullToolCall(content, {...payload, tool_use_id: host.dataset.toolUseId}, replacement);
    _stampChatLogNode(replacement, payload);
    if (result) {
        _renderFullToolResult(result.content, result.ts, result.payload, null,
            document.createElement('div'), node => $('#chat').appendChild(node), false);
    } else if (output) replacement.appendChild(output);
}

function _renderFullToolCall(content, payload, div) {
    const pendingInput = _pendingAcpToolInputs.get(payload?.tool_use_id);
    if (pendingInput) {
        _pendingAcpToolInputs.delete(payload.tool_use_id);
        content = pendingInput.content; payload = {...payload, ...pendingInput.payload};
    }
    const split = splitToolCallContent(content);
    const rawArgSource = (payload?.raw_input && typeof payload.raw_input === 'object' && !Array.isArray(payload.raw_input) && (payload?.trunc || payload?.projection))
        ? payload.raw_input
        : (split.body || content);
    const {name: rawName, body, summary} = normalizeToolCall(
        payload?.tool_name || split.name,
        rawArgSource);
    // V-636: the harness logs a file change as a pseudo-call "file: add <path>"; the Write/Edit
    // card above already shows the content, so this is one localized line, not an English card.
    if (rawName === 'file' && /^(add|update) /.test(body)) {
        const path = body.replace(/^(add|update) /, '');
        div.className += ' text-xs';
        div.style.color = '#64748b';
        div.textContent = `📄 ${body.startsWith('add ') ? T('File created: {path}', {path}) : T('File updated: {path}', {path})}`;
        return;
    }
    const icon = toolIcon(rawName);
    const short = toolShortName(rawName);
    const isOrch = rawName.startsWith('mcp__orchestra__');

    div.dataset.lastTool = '1';
    div.dataset.toolContent = content;
    div.dataset.toolRawName = rawName;
    if (isOrch) div.classList.add('codex-tool-card-orchestra');
    div.style.cursor = 'pointer';
    if (payload?.tool_use_id) div.dataset.toolUseId = payload.tool_use_id;
    let codexItemId = '';
    try {
        const parsed = JSON.parse(body);
        if (parsed._codex_item_id) {
            codexItemId = parsed._codex_item_id;
            if (!div.dataset.toolUseId) div.dataset.toolUseId = codexItemId;
        }
    } catch {}

    const header = document.createElement('div');
    header.className = 'flex items-center gap-1.5 text-xs font-medium mb-1';
    header.style.color = isOrch ? '#a78bfa' : '#38bdf8';
    let toolDesc = summary || '';
    if (!toolDesc) {
        try { toolDesc = JSON.parse(body).description || ''; } catch {}
    }
    const toolTitle = isOrch ? _orchestraToolTitle(rawName) : T(short);
    header.innerHTML = `<span class="tool-card-title-part">${icon} ${DOMPurify.sanitize(toolTitle)}</span>${toolDesc ? `<span class="tool-card-summary-part" style="color:var(--ink-dim);font-weight:normal"><span class="tool-card-summary-sep"> — </span>${DOMPurify.sanitize(toolDesc)}</span>` : ''}`;
    div.appendChild(header);

    // Единственный вызов, которым оркестратор зовёт юзера (#241). Красный и без JSON:
    // юзер ищет эти строки глазами, а `reason` объясняет, зачем дёрнули.
    const isNotify = rawName === NOTIFY_USER_TOOL;
    if (isNotify) {
        let reason = '';
        try { reason = JSON.parse(body).reason || ''; } catch {}
        div.classList.add('chat-notify-user');
        header.textContent = T('🔔 Orchestrator is calling');
        header.style.color = '#fca5a5';
        const reasonEl = document.createElement('div');
        reasonEl.className = 'chat-notify-user-reason';
        reasonEl.textContent = reason || body;
        div.appendChild(reasonEl);
    }
    const isSendMsg = rawName === 'mcp__orchestra__send_message';
    if (isSendMsg) {
        try {
            const d = JSON.parse(body);
            const to = d.to || d.message?.substring(0, 30) || '?';
            const msg = d.message || '';
            header.textContent = T('📨 → {to}', {to});
            header.style.color = '#a78bfa';
            const SEND_PREVIEW_H = 90;
            const bodyEl = document.createElement('div');
            bodyEl.className = 'text-xs opacity-80 markdown-body';
            bodyEl.style.cssText = `max-height:${SEND_PREVIEW_H}px;overflow-y:hidden;overflow-x:hidden;overflow-wrap:anywhere;word-break:break-word`;
            bodyEl.innerHTML = DOMPurify.sanitize(marked.parse(msg));
            div.appendChild(bodyEl);
            const hint = document.createElement('div');
            hint.className = 'text-xs mt-1';
            hint.style.cssText = 'color:var(--accent-violet);cursor:pointer';
            hint.textContent = T('▼ expand');
            div.appendChild(hint);
            div.style.cursor = 'pointer';
            let sendExpanded = false;
            div.addEventListener('click', (e) => {
                if (e.target.tagName === 'A') return;
                sendExpanded = !sendExpanded;
                bodyEl.style.maxHeight = sendExpanded ? 'none' : SEND_PREVIEW_H + 'px';
                bodyEl.style.overflowY = sendExpanded ? 'visible' : 'hidden';
                hint.textContent = sendExpanded ? T('▲ collapse') : T('▼ expand');
            });
            requestAnimationFrame(() => {
                if (bodyEl.scrollHeight <= SEND_PREVIEW_H + 4) { hint.style.display = 'none'; bodyEl.style.maxHeight = 'none'; bodyEl.style.overflowY = 'visible'; }
            });
            _appendFullToolArguments(div, rawName, d);
            div.dataset.isEdit = '1';
        } catch {}
    }
    const isDynamicWorkflow = rawName === 'mcp__orchestra__dynamic_workflow';
    if (isDynamicWorkflow) {
        try { _workflowInputCard(div, JSON.parse(body), header); } catch {}
    }
    const isSpawnWorker = rawName === 'mcp__orchestra__spawn_worker';
    if (isSpawnWorker) {
        try {
            const d = JSON.parse(body);
            const workerName = d.name || '?';
            const task = d.task || '';
            const model = d.model || 'claude-sonnet-5-6[1m]';
            const sysPrompt = d.system_prompt || '';
            const repoPath = d.repo_path || '';

            setCodexToolTitle(header, T('Spawning {name}', {name: workerName}), '🚀');
            header.style.color = '#a78bfa';
            div.dataset.isSpawnWorker = '1';
            div.dataset.workerName = workerName;

            if (model) {
                const badge = modelBadge(model, {label: _modelLabel(model), pill: true});
                badge.style.marginLeft = '6px';
                header.appendChild(badge);
            }
            const role = d.role || '';
            if (role && role !== 'worker') {
                const roleBadge = document.createElement('span');
                roleBadge.textContent = role;
                roleBadge.style.cssText = 'font-size:9px;padding:1px 6px;border-radius:9999px;border:1px solid;color:var(--warn-ink);border-color:var(--warn-ink);opacity:0.8;vertical-align:middle;margin-left:4px';
                header.appendChild(roleBadge);
            }

            const PREVIEW = 200;
            let cutAt = PREVIEW;
            if (task.length > PREVIEW) {
                const nl = task.lastIndexOf('\n', PREVIEW);
                if (nl > PREVIEW / 2) cutAt = nl;
            }
            const hasMoreTask = task.length > cutAt;
            const expandables = [];

            if (task) {
                const taskEl = document.createElement('div');
                taskEl.className = 'text-xs opacity-80 markdown-body';
                taskEl.innerHTML = DOMPurify.sanitize(marked.parse(hasMoreTask ? task.slice(0, cutAt) : task));
                div.appendChild(taskEl);
                if (hasMoreTask) {
                    const restEl = document.createElement('div');
                    restEl.className = 'text-xs opacity-80 markdown-body';
                    restEl.innerHTML = DOMPurify.sanitize(marked.parse(task.slice(cutAt)));
                    restEl.style.display = 'none';
                    div.appendChild(restEl);
                    expandables.push(restEl);
                }
            }

            if (sysPrompt) {
                const promptLabel = document.createElement('div');
                promptLabel.className = 'text-xs mt-2';
                promptLabel.style.cssText = 'color:var(--ink-dim);font-weight:500';
                promptLabel.textContent = T('📋 System prompt');
                promptLabel.style.display = 'none';
                div.appendChild(promptLabel);
                expandables.push(promptLabel);
                const promptEl = document.createElement('div');
                promptEl.style.cssText = 'margin-top:4px;padding:6px 8px;background:#0d1117;border:1px solid var(--border-soft);border-radius:6px;font-size:11px;white-space:pre-wrap;word-break:break-word;color:var(--ink-muted);max-height:200px;overflow-y:auto;display:none';
                promptEl.textContent = sysPrompt;
                div.appendChild(promptEl);
                expandables.push(promptEl);
            }

            if (repoPath) {
                const pathEl = document.createElement('div');
                pathEl.style.cssText = 'font-size:10px;color:var(--ink-ghost);margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
                pathEl.textContent = repoPath;
                pathEl.title = repoPath;
                div.appendChild(pathEl);
            }

            if (expandables.length) {
                const hint = document.createElement('div');
                hint.className = 'text-xs mt-1';
                hint.style.cssText = 'color:var(--accent-violet);cursor:pointer';
                hint.textContent = T('▼ expand');
                div.appendChild(hint);
                div.style.cursor = 'pointer';
                let spawnExpanded = false;
                div.addEventListener('click', (e) => {
                    if (e.target.tagName === 'A') return;
                    spawnExpanded = !spawnExpanded;
                    expandables.forEach(el => el.style.display = spawnExpanded ? 'block' : 'none');
                    hint.textContent = spawnExpanded ? T('▲ collapse') : T('▼ expand');
                });
            }

            _appendFullToolArguments(div, rawName, d);

            div.dataset.isEdit = '1';
        } catch {}
    }
    const isWebSearchCall = rawName === 'mcp__websearch__search' || rawName === 'mcp__websearch__search_web' || rawName === 'WebSearch';
    if (isWebSearchCall) {
        try {
            const d = JSON.parse(body);
            setCodexToolTitle(header, T('Web search'), '🌐');
            header.style.color = '#38bdf8';
            div.dataset.isCodexWebSearch = '1';
            updateCodexWebSearchActivity(div, codexWebSearchSpec(d));
            if (d.model) {
                const badge = modelBadge(d.model, {label: d.model, pill: true});
                badge.style.marginLeft = '6px';
                header.appendChild(badge);
            }
        } catch {}
    }
    const isToolSearchCall = rawName === 'ToolSearch';
    if (isToolSearchCall) {
        try {
            const d = JSON.parse(body);
            const q = d.query || '';
            header.textContent = T('🔍 Loading: {q}', {q});
            header.style.color = '#38bdf8';
        } catch {}
    }
    const isBugReport = rawName === 'mcp__orchestra__report_bug';
    if (isBugReport) {
        try {
            const d = JSON.parse(body);
            header.textContent = T('🐛 Bug: {title}', {title: d.title || '?'});
            header.style.color = '#f97316';
            if (d.description) {
                const descLines = d.description.split('\n');
                const PREVIEW = 5;
                const descEl = document.createElement('div');
                descEl.className = 'text-xs markdown-body';
                descEl.style.cssText = 'margin-top:4px;max-height:90px;overflow-y:hidden;overflow-x:hidden;overflow-wrap:anywhere;word-break:break-word;line-height:1.5;color:var(--ink-body)';
                descEl.innerHTML = DOMPurify.sanitize(marked.parse(d.description));
                div.appendChild(descEl);
                if (descLines.length > PREVIEW) {
                    const hint = document.createElement('div');
                    hint.className = 'text-xs mt-1';
                    hint.style.cssText = 'color:#f97316;cursor:pointer';
                    hint.textContent = T('▼ expand');
                    div.appendChild(hint);
                    let bugExpanded = false;
                    div.style.cursor = 'pointer';
                    div.addEventListener('click', (e) => {
                        if (e.target.tagName === 'A') return;
                        bugExpanded = !bugExpanded;
                        descEl.style.maxHeight = bugExpanded ? 'none' : '90px';
                        descEl.style.overflowY = bugExpanded ? 'visible' : 'hidden';
                        hint.textContent = bugExpanded ? T('▲ collapse') : T('▼ expand');
                    });
                }
            }
        } catch {}
    }
    const isWebFetch = rawName === 'WebFetch' || rawName === 'mcp__websearch__web_fetch';
    if (isWebFetch) {
        try {
            const d = JSON.parse(body);
            const url = d.url || '';
            let domain = '?';
            try { domain = new URL(url).hostname; } catch {}
            header.textContent = T('🌐 Fetching: {domain}', {domain});
            header.style.color = '#38bdf8';
            if (url) {
                const linkEl = document.createElement('a');
                linkEl.href = url;
                linkEl.target = '_blank';
                linkEl.style.cssText = 'display:block;font-size:10px;color:var(--ink-dim);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-decoration:none';
                linkEl.textContent = url;
                linkEl.onmouseenter = () => linkEl.style.color = '#94a3b8';
                linkEl.onmouseleave = () => linkEl.style.color = '#64748b';
                div.appendChild(linkEl);
            }
            if (d.prompt) {
                const promptEl = document.createElement('div');
                promptEl.className = 'text-xs';
                promptEl.style.cssText = 'margin-top:4px;color:var(--ink-muted);max-height:90px;overflow:hidden;white-space:pre-wrap';
                promptEl.textContent = d.prompt;
                div.appendChild(promptEl);
                if (d.prompt.split('\n').length > 5 || d.prompt.length > 300) {
                    const hint = document.createElement('div');
                    hint.className = 'text-xs mt-1';
                    hint.style.cssText = 'color:var(--accent-alt);cursor:pointer';
                    hint.textContent = T('▼ expand');
                    div.appendChild(hint);
                    let fetchExpanded = false;
                    div.style.cursor = 'pointer';
                    div.addEventListener('click', (e) => {
                        if (e.target.tagName === 'A') return;
                        fetchExpanded = !fetchExpanded;
                        promptEl.style.maxHeight = fetchExpanded ? 'none' : '90px';
                        promptEl.style.overflowY = fetchExpanded ? 'visible' : 'hidden';
                        hint.textContent = fetchExpanded ? T('▲ collapse') : T('▼ expand');
                    });
                }
            }
        } catch {}
    }
    const isSendFile = rawName === 'mcp__orchestra__send_file';
    if (isSendFile) {
        try {
            const d = JSON.parse(body);
            const filePath = d.path || '';
            const fileName = filePath.split('/').pop() || '?';
            header.textContent = `📎 ${T('Sending')}: ${fileName}`;
            header.style.color = '#22c55e';
            if (filePath) div.dataset.filePath = filePath;
            _appendCaption(div, d.caption);
            if (filePath) {
                const nameWrap = document.createElement('div');
                nameWrap.style.cssText = 'margin-top:3px;min-width:0;overflow:hidden';
                const nameEl = typeof _createSendFileNameEl === 'function'
                    ? _createSendFileNameEl(filePath)
                    : (() => {
                        const el = document.createElement('div');
                        el.className = 'sf-file-name';
                        el.textContent = fileName;
                        el.title = filePath;
                        return el;
                    })();
                nameWrap.appendChild(nameEl);
                const pathEl = document.createElement('div');
                pathEl.style.cssText = 'font-size:10px;color:var(--ink-ghost);margin-top:1px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
                pathEl.textContent = filePath;
                pathEl.title = filePath;
                div.append(nameWrap, pathEl);
            }
        } catch {}
    }
    const isSendChart = rawName === 'mcp__orchestra__send_chart' || rawName === 'send_chart';
    if (isSendChart) {
        try {
            const d = JSON.parse(body);
            header.textContent = `📊 ${T('Drawing')}: ${d.title || T('chart')}`;
            header.style.color = '#38bdf8';
            div.dataset.isSendChart = '1';
        } catch {}
    }
    const isSendFiles = rawName === 'mcp__orchestra__send_files';
    if (isSendFiles) {
        try {
            const d = JSON.parse(body);
            const paths = Array.isArray(d.paths) ? d.paths.filter(path => typeof path === 'string' && path) : [];
            div.dataset.filePaths = JSON.stringify(paths);
            header.textContent = T('📎 Sending {n} files', {n: paths.length});
            header.style.color = '#22c55e';
            _appendCaption(div, d.caption);
            renderSendFilesToolCard(div, paths);
        } catch {}
    }
    const _orchSimple = {
        'mcp__orchestra__kill_worker': (d) => ({ icon: '💀', label: `${T('Kill')}: ${d.name||'?'}`, color: '#ef4444' }),
        'mcp__orchestra__stop_worker': (d) => ({ icon: '⏸️', label: `${T('Stop')}: ${d.name||'?'}`, color: '#eab308' }),
        'mcp__orchestra__compact_worker': (d) => ({ icon: '🗜', label: `${T('Compact')}: ${d.name||'?'}`, color: '#eab308' }),
        'mcp__orchestra__rename_worker': (d) => ({ icon: '✏️', label: `${T('Rename')}: ${d.old_name||'?'} → ${d.new_name||'?'}`, color: '#38bdf8' }),
        'mcp__orchestra__change_worker_model': (d) => ({ icon: '🔄', label: `${T('Model')}: ${d.name||'?'} → ${d.model||'?'}`, color: '#38bdf8' }),
        'mcp__orchestra__update_worker_description': (d) => ({ icon: '✏️', label: `${d.name||'?'} — ${T('description updated')}`, color: '#38bdf8', sub: d.description ? `"${d.description}"` : '' }),
        'mcp__orchestra__merge_worker': (d) => ({ icon: '🔀', label: `${T('Merge')}: ${d.name||'?'}`, color: '#a78bfa' }),
        'mcp__orchestra__list_agents': () => ({ icon: '🎼', label: T('Agents'), color: '#a78bfa' }),
        'mcp__orchestra__list_orchestrators': () => ({ icon: '🎯', label: T('Orchestrators'), color: '#a78bfa' }),
        'mcp__orchestra__get_worker_logs': (d) => ({ icon: '📋', label: `${T('Logs')}: ${d.name||'?'}`, color: '#a78bfa', sub: d.limit ? T('{n} entries', {n: d.limit}) : '' }),
        'mcp__orchestra__get_worker_info': (d) => ({ icon: '🤖', label: `${T('Info')}: ${d.name||'?'}`, color: '#a78bfa' }),
        'mcp__orchestra__task_create': (d) => ({ icon: '📋', label: T('creates task "{title}"', {title: typeof d.title === 'string' ? d.title : '?'}), color: '#22c55e', sub: d.price ? `${d.price} ${CUR}` : '' }),
        'mcp__orchestra__task_update': (d) => {
            const status = typeof d.status === 'string' && d.status.length > 0 ? ` · ${T('status')} ${d.status}` : '';
            return { icon: '✏️', label: T('updates task #{number}{status}', {number: taskNum(d.par)||'?', status}), color: '#38bdf8' };
        },
        'mcp__orchestra__task_list': (d) => {
            const _safeTaskFilter = (value) => typeof value === 'string' && value.length <= 32 && !/[<>\"'`]/.test(value);
            const f = [d.status,d.project,d.assignee]
                .map((value) => (typeof value === 'string' ? value.trim() : ''))
                .filter((value) => value && _safeTaskFilter(value))
                .join(', ');
            return { icon: '📋', label: T('reads task list{filter}', {filter: f ? ` (${f})` : ''}), color: '#a78bfa' };
        },
        'mcp__orchestra__task_get': (d) => ({ icon: '📋', label: T('reads task #{number}', {number: taskNum(d.par)||'?'}), color: '#a78bfa' }),
        'mcp__orchestra__bg_create': (d) => { const i = _JOB_ICONS[d.type]||'⚙️'; return { icon: i, label: T('BG'), raw: `${d.type||''}${d.delay_seconds ? ' '+Math.round(d.delay_seconds/60)+'m' : ''}`, color: '#38bdf8', sub: d.message || d.target || '' }; },
        'mcp__orchestra__bg_list': () => ({ icon: '📊', label: T('BG Jobs'), color: '#a78bfa' }),
        'mcp__orchestra__bg_cancel': (d) => ({ icon: '⏹', label: `${T('Cancel')} ${(d.job_id||'').slice(0,8)}`, color: '#94a3b8' }),
    };
    const isOrchSimple = _orchSimple[rawName];
    if (isOrchSimple) {
        try {
            const d = JSON.parse(body);
            const cfg = isOrchSimple(d);
            header.textContent = `${cfg.icon} ${cfg.label}`;
            if (cfg.raw) {
                const rawEl = document.createElement('span');
                rawEl.dataset.i18nSkip = '1';  // дословное значение параметра инструмента
                rawEl.textContent = ` ${cfg.raw}`;
                header.appendChild(rawEl);
            }
            header.style.color = cfg.color;
            if (cfg.sub) {
                const subEl = document.createElement('div');
                subEl.style.cssText = 'font-size:10px;color:var(--ink-ghost);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
                subEl.textContent = cfg.sub;
                div.appendChild(subEl);
            }
        } catch {}
    }
    const isGlob = rawName === 'Glob';
    if (isGlob) {
        try {
            const d = JSON.parse(body);
            header.textContent = T('🔎 Glob: {pattern}', {pattern: d.pattern || d.path || '?'});
            header.style.color = '#38bdf8';
            if (d.path) {
                const pathEl = document.createElement('div');
                pathEl.style.cssText = 'font-size:10px;color:var(--ink-ghost);margin-top:2px';
                pathEl.textContent = d.path;
                div.appendChild(pathEl);
            }
        } catch {}
    }
    const isSkill = rawName === 'Skill';
    if (isSkill) {
        try {
            const d = JSON.parse(body);
            header.textContent = T('⚡ Skill: {skill}', {skill: d.skill || '?'});
            header.style.color = '#eab308';
        } catch {}
    }
    const isTerminalInput = rawName === 'TerminalInput';
    if (isTerminalInput) {
        try {
            const d = JSON.parse(body);
            const sid = d.session_id != null ? String(d.session_id) : '?';
            header.textContent = sid !== '?' ? T('Terminal input · session {id}', {id: sid}) : T('Terminal input');
            header.style.color = '#38bdf8';
            if (d.chars) {
                const pre = document.createElement('pre');
                pre.style.cssText = 'margin:4px 0 0;padding:6px 8px;font-size:11px;overflow-x:auto;background:#0d1117;border-radius:4px';
                pre.textContent = d.chars;
                div.appendChild(pre);
            }
        } catch {}
    }
    const isBashTool = rawName === 'Bash';
    if (isBashTool) {
        try {
            let cmd = body;
            let commandData = {};
            try {
                commandData = JSON.parse(body);
                cmd = commandData.command || body;
            } catch {}
            cmd = cmd.replace(/^\/(?:usr\/)?bin\/(?:bash|zsh) -lc /, '').replace(/^["']|["']$/g, '');
            const cmdLines = cmd.split('\n');
            const PREVIEW_LINES = 3;
            const previewCmd = cmdLines.slice(0, PREVIEW_LINES).join('\n');
            const restCmd = cmdLines.slice(PREVIEW_LINES).join('\n');
            const hasMoreCmd = cmdLines.length > PREVIEW_LINES;
            const cmdWrap = document.createElement('div');
            cmdWrap.className = 'diff-view';
            cmdWrap.style.marginTop = '4px';
            const previewPre = document.createElement('pre');
            previewPre.style.cssText = 'margin:0;padding:6px 8px;font-size:11px;overflow-x:auto;background:#0d1117;border:none';
            previewPre.textContent = previewCmd;
            cmdWrap.appendChild(previewPre);
            if (hasMoreCmd) {
                const restPre = document.createElement('pre');
                restPre.style.cssText = 'margin:0;padding:0 8px 6px;font-size:11px;overflow-x:auto;background:#0d1117;border:none;display:none';
                restPre.dataset.role = 'bash-rest';
                restPre.textContent = restCmd;
                cmdWrap.appendChild(restPre);
                const hint = document.createElement('div');
                hint.className = 'diff-file';
                hint.dataset.role = 'bash-hint';
                hint.dataset.count = cmdLines.length - PREVIEW_LINES;
                hint.style.cssText = 'cursor:pointer;text-align:center;color:var(--accent-alt);font-size:10px';
                hint.textContent = T('▼ {n} more lines', {n: cmdLines.length - PREVIEW_LINES});
                cmdWrap.appendChild(hint);
            }
            div.appendChild(cmdWrap);
            const actions = commandData.command_actions || [];
            if (actions.length) {
                const actionRow = document.createElement('div');
                actionRow.className = 'codex-command-actions';
                for (const action of actions) {
                    const pill = document.createElement('span');
                    pill.className = `codex-command-action codex-command-${action.type || 'unknown'}`;
                    const actionIcon = action.type === 'read' ? '📖' :
                        action.type === 'search' ? '🔎' :
                        action.type === 'listFiles' ? '🗂' : '⌁';
                    const detail = action.query || action.path || action.name || '';
                    pill.textContent = `${actionIcon} ${action.type || 'command'}${detail ? ': ' + detail : ''}`;
                    pill.title = action.command || '';
                    actionRow.appendChild(pill);
                }
                div.appendChild(actionRow);
            }
            div.dataset.isBash = '1';
            div.style.cursor = 'pointer';
            let bashExpanded = false;
            div.addEventListener('click', (e) => {
                if (e.target.tagName === 'A') return;
                bashExpanded = !bashExpanded;
                const restPre = cmdWrap.querySelector('[data-role="bash-rest"]');
                const hint = cmdWrap.querySelector('[data-role="bash-hint"]');
                if (restPre) restPre.style.display = bashExpanded ? 'block' : 'none';
                if (hint) hint.textContent = bashExpanded ? T('▲ collapse') : T('▼ {n} more lines', {n: hint.dataset.count});
                const resWrap = div.querySelector('[data-role="bash-result"]');
                const resHint = div.querySelector('[data-role="bash-result-hint"]');
                if (resWrap) resWrap.style.display = bashExpanded ? 'block' : 'none';
                if (resHint) resHint.textContent = bashExpanded ? T('▲ collapse result') : T('▼ {n} more lines', {n: resHint.dataset.count});
            });
        } catch {}
    }
    const isFileChangeTool = rawName === 'FileChange';
    if (isFileChangeTool) {
        const patch = renderCodexFileChange(body);
        header.textContent = T('📝 Applying file changes');
        header.style.color = '#f59e0b';
        if (patch) div.appendChild(patch);
        div.dataset.isFileChange = '1';
    }
    const isViewImageTool = rawName === 'ViewImage';
    if (isViewImageTool) {
        try {
            const data = JSON.parse(body);
            const path = data.file_path || '';
            header.textContent = `🖼 ${T('Viewing')} ${(path.split('/').pop() || T('image'))}`;
            const media = createMediaPreview(_sendFileRawUrl(path), {
                className: 'codex-tool-image', alt: path.split('/').pop() || T('Viewed image'),
            });
            media.addEventListener('error', () => {
                media.classList.add('codex-tool-image-error');
                if (!isVideoMedia(path)) media.alt = T('Image unavailable');
            });
            media.addEventListener(isVideoMedia(path) ? 'loadedmetadata' : 'load', () => {
                media.classList.remove('codex-tool-image-error');
            });
            div.appendChild(media);
        } catch {}
    }
    const isImageGenerationTool = rawName === 'ImageGeneration';
    if (isImageGenerationTool) {
        header.textContent = T('🎨 Generating image');
        header.style.color = '#f472b6';
    }
    const isSleepTool = rawName === 'Sleep';
    if (isSleepTool) {
        try {
            const data = JSON.parse(body);
            header.textContent = T('⏱ Waiting {n}s', {n: ((data.duration_ms || 0) / 1000).toFixed(1)});
            header.style.color = '#94a3b8';
        } catch {}
    }
    const isTodoWrite = rawName === 'TodoWrite';
    if (isTodoWrite) {
        try {
            const d = JSON.parse(body);
            const todos = Array.isArray(d.todos) ? d.todos : [];
            const done = todos.filter(t => t.status === 'completed').length;
            header.textContent = `📝 ${T('Todos')} ${done}/${todos.length}`;
            header.style.color = '#38bdf8';
            const listEl = document.createElement('div');
            listEl.className = 'text-xs mt-1';
            listEl.style.cssText = 'display:flex;flex-direction:column;gap:2px';
            const _todoMark = (st) => st === 'completed' ? ['✅', '#4ade80', 'line-through']
                : st === 'in_progress' ? ['◔', '#fbbf24', 'none'] : ['☐', '#64748b', 'none'];
            for (const t of todos) {
                const [mark, color, deco] = _todoMark(t.status);
                const row = document.createElement('div');
                row.style.cssText = 'display:flex;gap:6px;align-items:baseline;overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
                const m = document.createElement('span');
                m.textContent = mark;
                m.style.minWidth = '1.2em';
                const c = document.createElement('span');
                c.textContent = t.content || '';
                c.style.cssText = `color:${color};text-decoration:${deco}`;
                row.append(m, c);
                listEl.appendChild(row);
            }
            if (todos.length) div.appendChild(listEl);
            div.dataset.isEdit = '1';   // swallow the raw JSON result
        } catch {}
    }
    const isReviewTool = rawName === 'Review';
    if (isReviewTool) {
        try {
            const d = JSON.parse(body);
            const focus = String(d.focus || '').trim();
            header.textContent = T('🧠 Review{focus}', {focus: focus ? `: ${focus.slice(0, 100)}` : ''});
            header.title = focus;
            header.style.color = '#a78bfa';
        } catch {}
    }
    const isAgentTool = rawName === 'Agent';
    if (isAgentTool) {
        try {
            const d = JSON.parse(body);
            const desc = d.description || '';
            const prompt = d.prompt || '';
            header.textContent = T('🤖 Agent');
            header.style.color = '#a78bfa';
            if (desc) {
                const descEl = document.createElement('div');
                descEl.className = 'text-xs font-medium mb-1';
                descEl.style.color = '#c7d2fe';
                descEl.textContent = desc;
                div.appendChild(descEl);
            }
            if (prompt) {
                const promptLines = prompt.split('\n');
                const PREVIEW_LINES = 2;
                const previewPrompt = promptLines.slice(0, PREVIEW_LINES).join('\n');
                const restPrompt = promptLines.slice(PREVIEW_LINES).join('\n');
                const hasMorePrompt = promptLines.length > PREVIEW_LINES;
                const promptWrap = document.createElement('div');
                promptWrap.className = 'diff-view';
                promptWrap.style.marginTop = '4px';
                const previewPre = document.createElement('pre');
                previewPre.style.cssText = 'margin:0;padding:6px 8px;font-size:11px;overflow-x:auto;background:#0d1117;border:none;white-space:pre-wrap;word-break:break-word';
                previewPre.textContent = previewPrompt;
                promptWrap.appendChild(previewPre);
                if (hasMorePrompt) {
                    const restPre = document.createElement('pre');
                    restPre.style.cssText = 'margin:0;padding:0 8px 6px;font-size:11px;overflow-x:auto;background:#0d1117;border:none;white-space:pre-wrap;word-break:break-word;display:none';
                    restPre.dataset.role = 'agent-rest';
                    restPre.textContent = restPrompt;
                    promptWrap.appendChild(restPre);
                    const hint = document.createElement('div');
                    hint.className = 'diff-file';
                    hint.dataset.role = 'agent-hint';
                    hint.dataset.count = promptLines.length - PREVIEW_LINES;
                    hint.style.cssText = 'cursor:pointer;text-align:center;color:var(--accent-violet);font-size:10px';
                    hint.textContent = T('▼ {n} more lines', {n: promptLines.length - PREVIEW_LINES});
                    promptWrap.appendChild(hint);
                }
                div.appendChild(promptWrap);
                div.style.cursor = 'pointer';
                let agentExpanded = false;
                div.addEventListener('click', (e) => {
                    if (e.target.tagName === 'A') return;
                    agentExpanded = !agentExpanded;
                    const restPre = promptWrap.querySelector('[data-role="agent-rest"]');
                    const hint = promptWrap.querySelector('[data-role="agent-hint"]');
                    if (restPre) restPre.style.display = agentExpanded ? 'block' : 'none';
                    if (hint) hint.textContent = agentExpanded ? T('▲ collapse') : T('▼ {n} more lines', {n: hint.dataset.count});
                });
            }
            div.dataset.isEdit = '1';
        } catch {}
    }
    const isGrepTool = rawName === 'Grep';
    if (isGrepTool) {
        try {
            const d = JSON.parse(body);
            const grepPath = d.path || d.glob || '';
            const shortGrepPath = displayRepoPath(grepPath) || grepPath;
            header.textContent = T('🔎 Grep: {pattern}{path}', {pattern: d.pattern || '', path: shortGrepPath ? ' in ' + shortGrepPath : ''});
            header.style.color = '#38bdf8';
            div.dataset.isGrep = '1';
            div.dataset.grepPattern = d.pattern || '';
            div.dataset.grepPath = grepPath;
        } catch {}
    }
    const isEditTool = rawName === 'Edit' || rawName === 'MultiEdit' || rawName === 'Write';
    const isReadTool = rawName === 'Read';
    if (isReadTool) {
        try { const d = JSON.parse(body); if (d.file_path) div.dataset.filePath = d.file_path; } catch {}
    }
    const diffEl = isEditTool ? renderEditDiff(body) : null;
    const readEl = isReadTool ? renderReadView(body) : null;

    if (readEl) {
        div.appendChild(readEl);
        div.dataset.isRead = '1';
        div.style.cursor = 'pointer';
        div.addEventListener('click', () => {
            const restEl = readEl.querySelector('[data-role="read-rest"]');
            const moreEl = readEl.querySelector('[data-role="read-more"]');
            if (restEl && moreEl) {
                const showing = restEl.style.display !== 'none';
                restEl.style.display = showing ? 'none' : 'block';
                moreEl.textContent = showing ? T('▼ {n} more lines', {n: moreEl.dataset.count}) : T('▲ collapse');
            }
        });
    } else if (diffEl) {
        div.appendChild(diffEl);
        div.dataset.isEdit = '1';
        div.style.cursor = 'pointer';
        div.addEventListener('click', () => {
            const restEl = diffEl.querySelector('[style*="display"]');
            const moreEl = diffEl.querySelector('.diff-file[style*="cursor"]');
            if (restEl && moreEl) {
                const showing = restEl.style.display !== 'none';
                restEl.style.display = showing ? 'none' : 'block';
                const restCount = moreEl.dataset.count || '0';
                moreEl.textContent = showing ? T('▼ {n} more lines', {n: restCount}) : T('▲ collapse');
            }
        });
    } else if (!isSendMsg && !isNotify && !isGrepTool && !isBashTool && !isDynamicWorkflow &&
               !isAgentTool && !isSpawnWorker && !isWebSearchCall &&
               !isToolSearchCall && !isBugReport && !isWebFetch &&
               !isSendFile && !isSendFiles && !isSendChart && !isOrchSimple && !isGlob && !isSkill &&
               !isOrch && !isFileChangeTool && !isViewImageTool &&
               !isImageGenerationTool && !isSleepTool && !isTodoWrite && !isReviewTool && !isTerminalInput) {
        let _inputJsonRendered = false;
        if (body) {
            try {
                const _inputParsed = JSON.parse(body);
                if (_inputParsed && typeof _inputParsed === 'object' && !Array.isArray(_inputParsed)) {
                    const gridWrap = document.createElement('div');
                    gridWrap.className = 'text-xs opacity-80 tool-body';
                    gridWrap.style.cssText = 'margin-top:2px';
                    _renderJsonGrid(_inputParsed, gridWrap, undefined, {headerDesc: toolDesc});
                    if (gridWrap.firstElementChild?.childElementCount) {
                        div.appendChild(gridWrap);
                    }
                    _inputJsonRendered = true;
                }
            } catch {}
        }
        if (!_inputJsonRendered && body) {
            const toolPreview = body.length > 200 ? body.slice(0, 200) + '…' : body;
            const toolFull = body.length > 200 ? body : null;
            const bodyEl = document.createElement('div');
            bodyEl.style.whiteSpace = 'pre-wrap';
            bodyEl.className = 'text-xs opacity-70 tool-body';
            bodyEl.textContent = toolPreview;
            bodyEl.dataset.preview = toolPreview;
            if (toolFull) bodyEl.dataset.full = toolFull;
            div.appendChild(bodyEl);
            if (toolFull) {
                const remaining = body.split('\n').length - toolPreview.split('\n').length;
                const hint = document.createElement('div');
                hint.className = 'text-xs mt-1';
                hint.style.color = '#38bdf8';
                hint.textContent = T('▼ {n} more lines', {n: remaining});
                hint.dataset.role = 'expand-hint';
                div.appendChild(hint);
            }
            let expanded = false;
            div.addEventListener('click', (e) => {
                if (e.target.tagName === 'A') return;
                expanded = !expanded;
                const tb = div.querySelector('.tool-body');
                if (tb && tb.dataset.full) tb.textContent = expanded ? tb.dataset.full : tb.dataset.preview;
                const hint = div.querySelector('[data-role="expand-hint"]');
                if (hint) hint.style.display = expanded ? 'none' : 'block';
                const rb = div.querySelector('.result-body');
                if (rb && rb.dataset.full) rb.innerHTML = '📎 ' + DOMPurify.sanitize(expanded ? rb.dataset.full : rb.dataset.preview, {ADD_ATTR: ['target']});
            });
        }
    }
    if (isOrch) {
        try {
            const args = JSON.parse(body);
            const dedicated = isNotify || isSendMsg || isDynamicWorkflow || isAgentTool || isSpawnWorker || isBugReport
                || isSendFile || isSendFiles || isSendChart || isOrchSimple;
            _appendOrchestraCallDetails(div, rawName, args, {includeFields: !dedicated, headerDesc: toolDesc});
        } catch {
            const fallback = document.createElement('div');
            fallback.className = 'text-xs opacity-70';
            fallback.textContent = T('Call details unavailable');
            div.appendChild(fallback);
        }
    }
    if (codexItemId) {
        decorateCodexToolCard(div, div.querySelector('.flex.items-center'), isOrch ? 'orchestra' : 'native');
        _flushCodexToolUpdates(div, codexItemId);
    }
}

function _renderFullToolResult(content, ts, payload, anchor, div, _insertAndFollow, isBase64Image) {
    const chat = _chatRoot();
    const resultToolId = payload?.tool_use_id || '';
    const lastTool = _toolForResult(chat, payload, anchor, false);
    const toolErrorMatch = content.match(/<tool_use_error>([\s\S]*?)<\/tool_use_error>/);
    const isToolError = Boolean(toolErrorMatch) || payload?.tool_is_error === true || payload?.tool_is_error === 1;
    if (!lastTool) {
        _rememberOrphanResult(div, content, ts, payload);
        if (_isAcpToolId(resultToolId) && (!isBase64Image || isToolError)) {
            _renderAcpOrphanResult(div, content, payload);
            if (div.hidden) {
                _insertAndFollow(div);
                return;
            }
            return div;
        }
        const warning = document.createElement('div');
        if (_isAcpToolId(resultToolId)) {
            warning.className = 'text-xs';
            warning.textContent = T('Tool result');
        } else {
            warning.className = 'text-amber-400 text-xs font-medium mb-1';
            warning.textContent = T('⚠️ Result without call{toolId}', {toolId: resultToolId ? ` · ${resultToolId}` : ''});
        }
        div.appendChild(warning);
    }
    if (lastTool) {
        if (_isAcpToolId(resultToolId) || _isAcpToolId(lastTool.dataset.toolUseId)) lastTool._acpResult = {content, ts, payload};
        liveStopToolClock(lastTool);
        const liveOutput = lastTool.querySelector('.codex-live-output');
        if (liveOutput) liveOutput.remove();
        completeCodexToolCard(lastTool, !isToolError);
        if (!isToolError && lastTool.dataset.isFileChange) {
            let data = {};
            try { data = JSON.parse(content); } catch {}
            const header = lastTool.querySelector('.flex.items-center');
            const ok = !data.status || data.status === 'completed';
            if (header) {
                header.textContent = `${ok ? '✅' : '❌'} ${ok ? T('File changes applied') : T('File changes failed')}`
                    + (data.files != null ? ` · ${T('{n} files', {n: data.files})}` : '');
                header.style.color = ok ? '#4ade80' : '#f87171';
            }
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
        if (!isToolError && lastTool.dataset.toolRawName === 'ImageGeneration') {
            let data = {};
            try { data = JSON.parse(content); } catch {}
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            if (payload?.trunc && payload?.id) {
                void _restoreImageGenerationResult(lastTool, payload);
                return;
            }
            _completeImageGenerationTool(lastTool, data);
            return;
        }
        if (!isToolError && lastTool.dataset.toolRawName === 'ViewImage') {
            const header = lastTool.querySelector('.flex.items-center');
            if (header) header.style.color = '#7dd3fc';
            const img = lastTool.querySelector('.codex-tool-image');
            if (img && (!img.complete || !img.naturalWidth)) {
                img.src = img.src.replace(/([?&])t=\d+/, `$1t=${Date.now()}`);
            }
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
        if (!isToolError && lastTool.dataset.toolRawName === 'Sleep') {
            const header = lastTool.querySelector('.flex.items-center');
            if (header) {
                header.textContent = T('✓ Wait completed');
                header.style.color = '#64748b';
            }
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
    }
    if (isBase64Image && !isToolError) {
        const inlineSrc = _toolResultImageSrc(content);
        if (lastTool) {
            delete lastTool.dataset.lastTool;
            const skeleton = lastTool.querySelector('[data-role="read-skeleton"]');
            if (skeleton) skeleton.remove();
        }
        const target = lastTool || div;
        const origPath = lastTool && lastTool.dataset.filePath;
        if (inlineSrc || origPath || payload?.id) {
            const img = document.createElement('img');
            img.style.cssText = 'max-width:100%;max-height:300px;border-radius:6px;margin-top:6px;cursor:pointer';
            img.style.display = 'none';
            img.dataset.lightbox = '1';
            img.addEventListener('click', () => _showImageOverlay(img.src, img));
            target.appendChild(img);
            // Use original file via API if Read tool has file_path — SDK compresses base64
            _loadToolResultImage(img, origPath, inlineSrc, payload).then(ok => {
                if (ok) img.style.display = '';
                else img.replaceWith(Object.assign(document.createElement('div'), {textContent: T('🖼 Image unavailable')}));
            });
        } else {
            const placeholder = document.createElement('div');
            placeholder.className = 'text-xs';
            placeholder.style.cssText = 'color:var(--ink-dim);margin-top:4px';
            placeholder.textContent = T('🖼 [Image result]');
            target.appendChild(placeholder);
        }
        addTimestamp(target, ts);
        if (!lastTool) {
            _insertAndFollow(div);
        }
        return;
    }
    if (isToolError) {
        const errMsg = toolErrorMatch ? toolErrorMatch[1].trim() : content.trim();
        const errDiv = document.createElement('div');
        errDiv.className = 'px-3 py-2 rounded-lg text-xs text-red-400 bg-red-950/30 border border-red-900/50';
        errDiv.textContent = '⚠️ ' + errMsg;
        if (lastTool) {
            if (lastTool.dataset.toolRawName === 'mcp__orchestra__send_files') {
                const hdr = lastTool.querySelector('.flex.items-center');
                if (hdr) {
                    hdr.textContent = T('❌ Send failed · 0 files accepted');
                    hdr.style.color = '#ef4444';
                }
            } else if (lastTool.dataset.toolRawName === 'mcp__orchestra__send_file') {
                const hdr = lastTool.querySelector('.flex.items-center');
                if (hdr) {
                    hdr.textContent = T('❌ Send failed');
                    hdr.style.color = '#ef4444';
                }
            }
            completeCodexToolCard(lastTool, false);
            delete lastTool.dataset.lastTool;
            const skeleton = lastTool.querySelector('[data-role="read-skeleton"]');
            if (skeleton) skeleton.remove();
            lastTool.appendChild(errDiv);
            addTimestamp(lastTool, ts);
        } else {
            div.appendChild(errDiv);
            addTimestamp(div, ts);
            _insertAndFollow(div);
        }
        return;
    }
    const isSendChart = lastTool &&
        (lastTool.dataset.toolRawName === 'mcp__orchestra__send_chart' ||
         lastTool.dataset.toolRawName === 'send_chart');
    if (isSendChart && _renderSendChartResult(lastTool, content, ts)) {
        delete lastTool.dataset.lastTool;
        return;
    }
    // V-636: a harness tool refusal is agent-facing English; the chat shows one localized line
    // and keeps the original under "Technical details".
    // Reading a file that does not exist yet is how agents check before writing, not a failure.
    if (lastTool && /^\[read error\] \[Errno 2\]/.test(content)) {
        const absent = document.createElement('div');
        absent.className = 'text-xs';
        absent.style.cssText = 'margin-top:4px;color:var(--ink-dim)';
        absent.textContent = T('File does not exist yet');
        lastTool.appendChild(absent);
        completeCodexToolCard(lastTool);
        delete lastTool.dataset.lastTool;
        addTimestamp(lastTool, ts);
        return;
    }
    if (lastTool && /^\[(?:[a-z_]+ )?error\]/.test(content)) {
        const refusal = document.createElement('div');
        refusal.className = 'text-xs text-amber-400';
        refusal.style.marginTop = '4px';
        refusal.textContent = T('⚠️ The call failed — see technical details');
        lastTool.appendChild(refusal);
        _appendToolTechnicalDetails(lastTool, content);
        completeCodexToolCard(lastTool, false);
        delete lastTool.dataset.lastTool;
        addTimestamp(lastTool, ts);
        return;
    }
    const clean = content.replace(/^\{?"?result"?:\s*"?|"?\}?$/g, '').replace(/\\n/g, '\n');
    // Strip raw JSON link arrays from WebSearch results (shown as ugly JSON at top)
    const stripped = clean.replace(/^(Links:\s*\[.*?\}\]\s*\n?)+/gms, '');
    const escaped = _escHtml(stripped);
    // Render markdown links [text](url) first, then bare URLs
    const mdLinked = escaped.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank" class="text-indigo-400 hover:text-indigo-300 underline">$1</a>');
    const linked = mdLinked.replace(/((?<!href="|">)https?:\/\/[^\s\])"&<]+)/g, '<a href="$1" target="_blank" class="text-indigo-400 hover:text-indigo-300 underline">$1</a>');
    const _resultLines = linked.split('\n');
    const _RESULT_PREVIEW = 5;
    const _hasMore = _resultLines.length > _RESULT_PREVIEW;
    const preview = _hasMore ? _resultLines.slice(0, _RESULT_PREVIEW).join('\n') : linked;
    const full = _hasMore ? linked : null;

    if (lastTool) {
        const orchestraName = lastTool.dataset.toolRawName || '';
        if (orchestraName.startsWith('mcp__orchestra__') && !ORCHESTRA_SPECIFIC_RESULT_TOOLS.has(orchestraName)) {
            liveStopToolClock(lastTool);
            const summary = _orchestraResultSummary(content, payload?.tool_is_error === true || payload?.tool_is_error === 1);
            const result = document.createElement('div');
            result.className = 'orchestra-tool-result';
            result.textContent = `${summary.icon} ${summary.text}`;
            lastTool.appendChild(result);
            if (content.trim().startsWith('{') || content.trim().startsWith('[') || content.length > 110) {
                _appendToolTechnicalDetails(lastTool, content);
            }
            completeCodexToolCard(lastTool, summary.icon !== '❌');
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.isCodexWebSearch) {
            // Codex шлёт результатом ту же структуру с action/queries — ею обновляем шапку.
            // Встроенный WebSearch и MCP-поиск отдают ТЕКСТ: spec=null, и его надо
            // отрисовать обычным телом результата, а не проглотить ранним return.
            const resultSpec = codexWebSearchSpec(content);
            if (resultSpec) {
                updateCodexWebSearchActivity(lastTool, resultSpec);
                delete lastTool.dataset.lastTool;
                addTimestamp(lastTool, ts);
                return;
            }
        }
        if (lastTool.dataset.isWorkflowCard) {
            const match = content.match(/run_id=([A-Za-z0-9._-]+)/);
            const status = lastTool.querySelector('[data-role="workflow-status"]');
            if (match) {
                _watchWorkflowCard(lastTool, match[1]);
            } else if (status) {
                status.style.color = '#f87171';
                status.textContent = content.trim() || T('Workflow could not be queued.');
            }
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.isSpawnWorker) {
            const hdr = lastTool.querySelector('.flex.items-center');
            if (hdr) setCodexToolTitle(hdr, T('{name} spawned', {name: lastTool.dataset.workerName || T('Worker')}));
            delete lastTool.dataset.lastTool;
            addTimestamp(lastTool, ts);
            return;
        }
        delete lastTool.dataset.lastTool;
        if (lastTool.dataset.isEdit) {
            addTimestamp(lastTool, ts);
            return;
        }
        const isToolSearch = lastTool.dataset.toolRawName === 'ToolSearch';
        if (isToolSearch) {
            let toolName = '';
            try { const d = JSON.parse(content); toolName = d.tool_name || ''; } catch {}
            if (!toolName) { const m = content.match(/tool_name['":\s]+(\w+)/); toolName = m ? m[1] : ''; }
            const hdr = lastTool.querySelector('.flex.items-center');
            if (hdr && toolName) hdr.textContent = `✅ ${T('Loaded')}: ${toolShortName(toolName)}`;
            else if (hdr) hdr.textContent = T('✅ Tool loaded');
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.toolRawName === 'mcp__orchestra__report_bug') {
            const hdr = lastTool.querySelector('.flex.items-center');
            if (hdr) { hdr.textContent = T('✅ Bug reported'); hdr.style.color = '#22c55e'; }
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.toolRawName === 'mcp__orchestra__send_file') {
            const hdr = lastTool.querySelector('.flex.items-center');
            const hasError = content.includes('error') || content.includes('Error') || content.includes('failed');
            if (hdr) {
                hdr.textContent = hasError ? T('❌ Send failed') : T('✅ Sent to TG');
                hdr.style.color = hasError ? '#ef4444' : '#22c55e';
            }
            const fp = lastTool.dataset.filePath;
            if (!hasError && fp) {
                // Media preview above the buttons opens in the lightbox.
                if ((_FILE_PREVIEW_IMAGE_RE.test(fp) || _isFilePreviewVideoPath(fp)) && !lastTool.querySelector('.sf-thumb')) {
                    const media = createMediaPreview(_sendFileRawUrl(fp), {
                        className: 'sf-thumb', alt: fp.split('/').pop() || '',
                        style: 'display:block;margin-top:6px;max-height:200px;max-width:100%;border-radius:8px;cursor:pointer;border:1px solid rgba(99,102,241,0.2)',
                    });
                    media.onerror = () => media.remove();
                    lastTool.appendChild(media);
                }
                const btnRow = document.createElement('div');
                btnRow.style.cssText = 'margin-top:4px;display:flex;gap:6px;flex-wrap:wrap';
                const _fileBtn = (label, onClick) => {
                    const b = document.createElement('button');
                    b.type = 'button';
                    b.textContent = label;
                    b.style.cssText = 'padding:3px 10px;font-size:11px;border-radius:6px;border:1px solid rgba(99,102,241,0.3);background:rgba(15,23,42,0.95);color:var(--accent-mute);cursor:pointer;transition:all 0.15s;backdrop-filter:blur(8px)';
                    b.onmouseenter = () => { b.style.borderColor = 'rgba(99,102,241,0.6)'; b.style.color = '#c7d2fe'; };
                    b.onmouseleave = () => { b.style.borderColor = 'rgba(99,102,241,0.3)'; b.style.color = '#a5b4fc'; };
                    b.onclick = onClick;
                    return b;
                };
                btnRow.appendChild(_fileBtn(T('📥 Download'), () => {
                    window.open(`/api/files/raw?path=${encodeURIComponent(fp)}&download=1`, '_blank');
                }));
                if (typeof _isSendFilePreviewable === 'function' ? _isSendFilePreviewable(fp) : _SEND_FILE_OPENABLE.test(fp)) {
                    btnRow.appendChild(_fileBtn(T('🔗 Open'), () => _openSendFile(fp)));
                }
                lastTool.appendChild(btnRow);
            }
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.toolRawName === 'mcp__orchestra__send_files') {
            const paths = _sendFilePaths(lastTool);
            const info = _sendFilesResultInfo(content, paths.length);
            const hdr = lastTool.querySelector('.flex.items-center');
            if (hdr) {
                hdr.textContent = info.hasError
                    ? T('❌ Send failed · {n} files accepted', {n: info.count})
                    : T('✅ Sent to TG · {n} files accepted', {n: info.count});
                hdr.style.color = info.hasError ? '#ef4444' : '#22c55e';
            }
            addTimestamp(lastTool, ts);
            return;
        }
        const _tmTools = ['mcp__orchestra__task_create','mcp__orchestra__task_update','mcp__orchestra__task_list','mcp__orchestra__task_get','mcp__orchestra__bg_list','mcp__orchestra__get_worker_info'];
        if (_tmTools.includes(lastTool.dataset.toolRawName)) {
            const hdr = lastTool.querySelector('.flex.items-center');
            let parsed = null;
            try { parsed = JSON.parse(content); } catch {}
            const tn = lastTool.dataset.toolRawName;
            const flagErr = payload?.tool_is_error === true || payload?.tool_is_error === 1;
            if (typeof isAcpToolPlaceholderResult === 'function' && isAcpToolPlaceholderResult(content, tn)) {
                if (hdr) {
                    hdr.textContent = flagErr ? `❌ ${T('Error (no details)')}` : `✅ ${T('Completed without output')}`;
                    hdr.style.color = flagErr ? '#ef4444' : '#22c55e';
                }
                addTimestamp(lastTool, ts);
                return;
            }
            const textErr = !parsed && /^\s*(?:error|failed|exception)[:\s]/i.test(clean);
            if (flagErr || parsed?.error || textErr) {
                if (hdr) { hdr.textContent = `❌ ${parsed?.error || clean.slice(0, 80)}`; hdr.style.color = '#ef4444'; }
                addTimestamp(lastTool, ts);
                return;
            }
            if (!parsed) {
                if (hdr) { hdr.textContent = T('✅ Done'); hdr.style.color = '#22c55e'; }
                if (clean.trim()) {
                    const plainEl = document.createElement('div');
                    plainEl.className = 'text-xs';
                    plainEl.style.cssText = 'margin-top:4px;color:var(--ink-body);white-space:pre-wrap;overflow-wrap:anywhere';
                    plainEl.textContent = clean.slice(0, 300) + (clean.length > 300 ? '…' : '');
                    lastTool.appendChild(plainEl);
                }
                addTimestamp(lastTool, ts);
                return;
            }
            if (tn === 'mcp__orchestra__task_create' || tn === 'mcp__orchestra__task_get') {
                const taskNumber = taskNum(parsed.par ?? parsed.task_id ?? parsed.id) || '?';
                if (hdr) {
                    if (tn.includes('create')) {
                        hdr.textContent = T('✅ creates task "{title}"', {title: parsed.title || '?'});
                    } else {
                        hdr.textContent = T('📋 reads task #{number}', {number: taskNumber});
                    }
                    hdr.style.color = tn.includes('create') ? '#22c55e' : '#a78bfa';
                }
                const taskBody = document.createElement('div');
                taskBody.style.marginTop = '4px';
                taskBody.innerHTML = _taskCardBodyHtml(parsed);
                lastTool.appendChild(taskBody);
                const sys = [];
                if (parsed.yougile_id || parsed.yougile_task_id) sys.push(`yougile: ${parsed.yougile_id || parsed.yougile_task_id}`);
                if (parsed.sync_revision) sys.push(`rev: ${parsed.sync_revision}`);
                if (sys.length > 0) {
                    const sEl = document.createElement('div');
                    sEl.style.cssText = 'margin-top:4px;font-size:9px;color:var(--ink-ghost);font-family:monospace';
                    sEl.textContent = sys.join(' · ');
                    lastTool.appendChild(sEl);
                }
            } else if (tn === 'mcp__orchestra__task_update') {
                const _kr = (v) => typeof v === 'number' ? Math.abs(v).toLocaleString(orchLocale(), {maximumFractionDigits: 20}) : v;
                const changes = [];
                if (parsed.old_status && parsed.new_status && parsed.old_status !== parsed.new_status) changes.push(`status ${parsed.old_status}→${parsed.new_status}`);
                if (parsed.updated) {
                    for (const f of parsed.updated) {
                        if (f === 'status') continue;
                        if (f === 'price' && parsed.price_rub != null) changes.push(`price ${_kr(parsed.price_rub)} ${CUR}`);
                        else if (f === 'assignee' && parsed.assignee != null) changes.push(`assignee→${parsed.assignee || '—'}`);
                        else if (f === 'title') changes.push('title');
                        else if (f === 'description') changes.push('description');
                        else changes.push(f);
                    }
                }
                const parNum = (parsed.par || '?').replace(/^[A-Z]+-/, '');
                const titleStr = parsed.title ? ` "${parsed.title.slice(0,40)}"` : '';
                const status = parsed.new_status || parsed.status;
                const statusLabel = typeof status === 'string' && status ? ` · ${T('status')} ${status}` : '';
                if (hdr) {
                    hdr.textContent = T('✏️ updates task #{number}{title}{status}', {number: parNum, title: titleStr, status: statusLabel});
                    hdr.style.color = '#22c55e';
                }
                if (parsed.old_title && parsed.title && parsed.old_title !== parsed.title) {
                    const titleDiff = document.createElement('div');
                    titleDiff.style.cssText = 'margin-top:3px;font-size:10px';
                    titleDiff.innerHTML = `<span style="color:var(--ink-dim);text-decoration:line-through">${DOMPurify.sanitize(parsed.old_title.slice(0,60))}</span> → <span style="color:var(--ink)">${DOMPurify.sanitize(parsed.title.slice(0,60))}</span>`;
                    lastTool.appendChild(titleDiff);
                }
                if (parsed.description && (parsed.updated || []).includes('description')) {
                    const descWrap = document.createElement('div');
                    descWrap.style.cssText = 'margin-top:4px';
                    if (parsed.old_description) {
                        const oldEl = document.createElement('div');
                        oldEl.style.cssText = 'font-size:10px;color:var(--ink-dim);text-decoration:line-through;max-height:40px;overflow:hidden;white-space:pre-wrap;overflow-wrap:anywhere';
                        oldEl.textContent = parsed.old_description.split('\n').slice(0,3).join('\n');
                        descWrap.appendChild(oldEl);
                    }
                    const newEl = document.createElement('div');
                    newEl.style.cssText = 'font-size:10px;color:var(--ok-ink);max-height:40px;overflow-y:hidden;overflow-x:hidden;white-space:pre-wrap;overflow-wrap:anywhere;margin-top:2px';
                    newEl.textContent = parsed.description.split('\n').slice(0,3).join('\n') + (parsed.description.split('\n').length > 3 ? '…' : '');
                    descWrap.appendChild(newEl);
                    lastTool.appendChild(descWrap);
                    if (parsed.description.split('\n').length > 3) {
                        lastTool.style.cursor = 'pointer';
                        let _duExp = false;
                        lastTool.addEventListener('click', (e) => {
                            if (e.target.tagName === 'A') return;
                            _duExp = !_duExp;
                            newEl.textContent = _duExp ? parsed.description : parsed.description.split('\n').slice(0,3).join('\n') + '…';
                            newEl.style.maxHeight = _duExp ? 'none' : '40px';
                            newEl.style.overflowY = _duExp ? 'visible' : 'hidden';
                        });
                    }
                }
                const detail = document.createElement('div');
                detail.style.cssText = 'margin-top:3px;font-size:10px;color:var(--ink-dim);display:flex;gap:8px;flex-wrap:wrap';
                if (parsed.price_rub > 0) detail.innerHTML += `<span>Price: <b style="color:var(--warn)">${_kr(parsed.price_rub)} ${CUR}</b></span>`;
                if (detail.innerHTML) lastTool.appendChild(detail);
            } else if (tn === 'mcp__orchestra__task_list') {
                const tasks = parsed.tasks || [];
                const resultMeta = document.createElement('div');
                resultMeta.className = 'text-xs mt-1';
                resultMeta.style.color = '#64748b';
                resultMeta.textContent = T('Result: {count}', {count: tasks.length});
                lastTool.appendChild(resultMeta);
                if (tasks.length > 0 && parsed.detailed) {
                    const container = document.createElement('div');
                    container.style.cssText = 'margin-top:6px;display:flex;flex-direction:column;gap:6px';
                    const PREVIEW = 3;
                    for (const [i, t] of tasks.entries()) {
                        const card = document.createElement('div');
                        card.style.cssText = `padding:6px 8px;border-radius:6px;background:rgba(30,41,59,0.4);border-left:3px solid ${t.status==='done'||t.status==='paid'?'#22c55e':t.status==='in_progress'?'#38bdf8':'#334155'}${i >= PREVIEW ? ';display:none' : ''}`;
                        card.dataset.taskRow = '1';
                        let h = `<div style="font-size:11px;color:var(--ink);font-weight:600">${DOMPurify.sanitize(t.par)}: ${DOMPurify.sanitize(t.title)}</div>`;
                        h += _taskCardBodyHtml(t);
                        card.innerHTML = h;
                        container.appendChild(card);
                    }
                    _attachTaskRows(lastTool, container, tasks.length, PREVIEW, 'block');
                } else if (tasks.length > 0) {
                    const container = document.createElement('div');
                    container.style.cssText = 'margin-top:4px;display:flex;flex-direction:column;gap:2px';
                    const PREVIEW = 4;
                    for (const [i, t] of tasks.entries()) {
                        const row = document.createElement('div');
                        row.style.cssText = `font-size:10px;padding:2px 6px;border-radius:4px;background:rgba(30,41,59,0.4);color:var(--ink-body);display:flex;gap:6px;align-items:center${i >= PREVIEW ? ';display:none' : ''}`;
                        row.dataset.taskRow = '1';
                        const priceStr = t.price && t.price !== '0' ? `<span style="color:var(--warn)">${t.price}</span>` : '';
                        row.innerHTML = `<span style="color:var(--ink-dim);font-family:monospace;min-width:32px">#${t.par}</span><span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${DOMPurify.sanitize(t.title)}</span><span style="color:var(--ink-dim)">${DOMPurify.sanitize(T(t.status || ''))}</span>${priceStr}`;
                        container.appendChild(row);
                    }
                    _attachTaskRows(lastTool, container, tasks.length, PREVIEW, 'flex');
                }
            } else if (tn === 'mcp__orchestra__bg_list') {
                const jobs = Array.isArray(parsed) ? parsed : (parsed.jobs || []);
                if (hdr) hdr.textContent = T('📊 {n} jobs', {n: jobs.length});
                if (jobs.length > 0) {
                    const container = document.createElement('div');
                    container.style.cssText = 'margin-top:4px;display:flex;flex-direction:column;gap:2px';
                    for (const j of jobs.slice(0, 8)) {
                        const icon = _JOB_ICONS[j.type] || '⚙️';
                        const st = _JOB_STATUS[j.status] || '⚪';
                        const row = document.createElement('div');
                        row.style.cssText = 'font-size:10px;padding:2px 6px;border-radius:4px;background:rgba(30,41,59,0.4);color:var(--ink-body);display:flex;gap:4px;align-items:center';
                        row.innerHTML = `<span>${icon}</span><span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${DOMPurify.sanitize(j.target_name || '')} ${DOMPurify.sanitize((j.message||'').slice(0,30))}</span><span>${st}</span>`;
                        container.appendChild(row);
                    }
                    lastTool.appendChild(container);
                }
            } else if (tn === 'mcp__orchestra__get_worker_info') {
                const stColor = statusColor(parsed.status);
                const modelShort = _modelLabel(parsed.model);
                if (hdr) {
                    hdr.innerHTML = `🤖 <b>${DOMPurify.sanitize(parsed.name || '?')}</b> ${modelBadgeHtml(parsed.model || '', {label: modelShort})} — <span style="color:${stColor}">${T(parsed.status) || '?'}</span>`;
                }
                const grid = document.createElement('div');
                grid.style.cssText = 'margin-top:4px;display:grid;grid-template-columns:auto 1fr;gap:1px 10px;font-size:10px';
                const _row = (label, val, color) => { if (val != null && val !== '') grid.innerHTML += `<span style="color:var(--ink-dim)">${label}</span><span style="color:${color||'#cbd5e1'}">${DOMPurify.sanitize(String(val))}</span>`; };
                _row(T('Role'), parsed.is_orchestrator ? `🎯 ${T('orchestrator')}` : `⚙️ ${T('worker')}`);
                _row(T('Branch'), parsed.branch, '#818cf8');
                if (parsed.context_known === false) {
                    _row(T('Context'), '—', 'var(--ink-dim)');
                } else {
                    const ctxPct = parsed.context_pct || 0;
                    const ctxColor = ctxPct >= 80 ? '#ef4444' : ctxPct >= 50 ? '#eab308' : '#22c55e';
                    _row(T('Context'), `${ctxPct}%`, ctxColor);
                }
                _row(T('Cost'), `${MODEL_COST_CURRENCY}${parsed.cost_usd ?? 0}`, '#22c55e');
                if (parsed.task_id) _row(T('Task'), `#${parsed.task_id}`, '#a78bfa');
                if (parsed.total_turns) _row(T('Turns'), parsed.total_turns);
                if (parsed.total_tool_calls) _row(T('Tool calls'), parsed.total_tool_calls);
                if (parsed.total_input_tokens || parsed.total_output_tokens) _row(T('Tokens'), `${(parsed.total_input_tokens||0).toLocaleString(orchLocale())} ${T('in')} / ${(parsed.total_output_tokens||0).toLocaleString(orchLocale())} ${T('out')}`);
                lastTool.appendChild(grid);
                if (parsed.description) {
                    const descEl = document.createElement('div');
                    descEl.style.cssText = 'margin-top:4px;font-size:10px;color:var(--ink-muted);font-style:italic;max-height:40px;overflow-y:hidden;overflow-x:hidden;overflow-wrap:anywhere';
                    descEl.textContent = parsed.description;
                    lastTool.appendChild(descEl);
                    if (parsed.description.length > 120) {
                        lastTool.style.cursor = 'pointer';
                        let _wiExp = false;
                        lastTool.addEventListener('click', (e) => {
                            if (e.target.tagName === 'A') return;
                            _wiExp = !_wiExp;
                            descEl.style.maxHeight = _wiExp ? 'none' : '40px';
                            descEl.style.overflowY = _wiExp ? 'visible' : 'hidden';
                        });
                    }
                }
            }
            if (tn.startsWith('mcp__orchestra__task_')) {
                _appendToolTechnicalDetails(lastTool, content);
            }
            addTimestamp(lastTool, ts);
            // Панель задач обновляется на ЖИВОМ вызове инструмента. При отрисовке
            // истории те же строки — это прошлое, и каждая из них дёргала бы полную
            // перезагрузку панели: замер по живому дашборду — 8 пар запросов
            if (!_replayingHistory
                && ['mcp__orchestra__task_create','mcp__orchestra__task_update'].includes(tn)) loadTasks();
            return;
        }
        const _orchSimpleResults = {
            'mcp__orchestra__kill_worker': (c) => { const m = c.match(/Worker '(.+?)' stopped/); return m ? { text: `💀 ${m[1]} — ${T('killed')}`, color: '#22c55e' } : null; },
            'mcp__orchestra__stop_worker': (c) => { const m = c.match(/Worker '(.+?)' stopped|stopped.*'(.+?)'/i); const n = m?.[1]||m?.[2]; return n ? { text: `⏸️ ${n} — ${T('stopped')}`, color: '#22c55e' } : null; },
            'mcp__orchestra__rename_worker': (c) => { const m = c.match(/Worker '(.+?)' renamed to '(.+?)'/); return m ? { text: `✏️ ${m[1]} → ${m[2]}`, color: '#22c55e' } : null; },
            'mcp__orchestra__change_worker_model': (c) => { const m = c.match(/model.*changed|'(.+?)'/i); return { text: T('✅ Model changed'), color: '#22c55e' }; },
            'mcp__orchestra__update_worker_description': (c) => { const m = c.match(/Description updated for '(.+?)'/); return m ? { text: `✏️ ${m[1]} — ${T('description updated')}`, color: '#22c55e' } : { text: `✅ ${T('description updated')}`, color: '#22c55e' }; },
            'mcp__orchestra__merge_worker': (c) => {
                const textCount = c.match(/^\s*(?:Merged(?:\s+(\d+)\s+commits?)?|(\d+)\s+commits?\s+merged)\b/i);
                const structuredCount = c.match(/["']commits_merged["']\s*:\s*(\d+)/);
                const count = textCount?.[1] || textCount?.[2] || structuredCount?.[1] || '';
                const state = c.match(/["']operation_state["']\s*:\s*["'](SUCCEEDED|FAILED|PARTIAL|UNKNOWN)["']/i)?.[1]?.toUpperCase();
                return state === 'SUCCEEDED' || textCount
                    ? { text: `🔀 ${T('Merged')}${count ? ' ('+T('{n} commits', {n: count})+')' : ''}`, color: '#22c55e' }
                    : null;
            },
            'mcp__orchestra__send_message': (c) => { const m = c.match(/sent to '(.+?)'/i); return m ? { text: `✅ → ${m[1]}`, color: '#22c55e' } : { text: T('✅ Sent'), color: '#22c55e' }; },
            'mcp__orchestra__compact_worker': null,
            'mcp__orchestra__list_agents': null,
            'mcp__orchestra__list_orchestrators': null,
            'mcp__orchestra__get_worker_logs': null,
            'mcp__orchestra__bg_create': (c) => { const m = c.match(/Background job created: (\S+)/); return m ? { text: `✅ ${T('Job')} ${m[1].slice(0,12)}`, color: '#22c55e' } : c.includes('rror') ? null : { text: T('✅ Job created'), color: '#22c55e' }; },
            'mcp__orchestra__bg_cancel': (c) => { const m = c.match(/Job (\S+) cancelled/); return m ? { text: `⏹ ${m[1].slice(0,12)} — ${T('cancelled')}`, color: '#94a3b8' } : c.includes('rror') ? null : { text: T('⏹ Cancelled'), color: '#94a3b8' }; },
        };
        const _orchResultCfg = _orchSimpleResults[lastTool.dataset.toolRawName];
        if (_orchResultCfg !== undefined) {
            const hdr = lastTool.querySelector('.flex.items-center');
            if (typeof _orchResultCfg === 'function') {
                const state = content.match(/["']operation_state["']\s*:\s*["'](FAILED|PARTIAL|UNKNOWN)["']/i)?.[1];
                const hasErr = payload?.tool_is_error === true
                    || payload?.tool_is_error === 1 || Boolean(state);
                if (hasErr) {
                    const toolAction = lastTool.dataset.toolRawName.split('__').pop();
                    if (hdr) {
                        hdr.dataset.t3ResultSummary = '1';
                        hdr.dataset.t3ResultError = '1';
                        hdr.textContent = `❌ ${T('Tool failed')}: `;
                        const nameEl = document.createElement('span');
                        nameEl.dataset.i18nSkip = '1';  // имя инструмента — идентификатор
                        nameEl.textContent = toolAction;
                        hdr.appendChild(nameEl);
                        hdr.style.color = '#ef4444';
                    }
                    const errEl = document.createElement('div');
                    errEl.style.cssText = 'margin-top:4px;font-size:10px;color:var(--danger-ink);white-space:pre-wrap;overflow-wrap:anywhere;max-height:54px;overflow-y:hidden;overflow-x:hidden';
                    errEl.dataset.i18nSkip = '1';  // текст ошибки отдаёт инструмент, не интерфейс
                    errEl.textContent = clean;
                    lastTool.appendChild(errEl);
                    if (clean.split('\n').length > 3 || clean.length > 200) {
                        lastTool.style.cursor = 'pointer';
                        let _errExp = false;
                        lastTool.addEventListener('click', (e) => {
                            if (e.target.tagName === 'A') return;
                            _errExp = !_errExp;
                            errEl.style.maxHeight = _errExp ? 'none' : '54px';
                            errEl.style.overflowY = _errExp ? 'visible' : 'hidden';
                        });
                    }
                } else {
                    const result = _orchResultCfg(clean);
                    if (hdr) {
                        hdr.dataset.t3ResultSummary = '1';
                        hdr.textContent = result?.text || T('✅ Done');
                        hdr.style.color = result?.color || '#22c55e';
                    }
                }
                addTimestamp(lastTool, ts);
                return;
            }
            if (lastTool.dataset.toolRawName === 'mcp__orchestra__compact_worker') {
                let workerName = '';
                try { const sp = splitToolCallContent(lastTool.dataset.toolContent); workerName = normalizeToolCall(sp.name, sp.body).input?.name || ''; } catch {}
                const pctMatch = clean.match(/(\d+)%\s*→\s*(\d+)%/);
                const sumMatch = clean.match(/Summary \((\d+) chars?\):\s*([\s\S]*)/);
                if (hdr && pctMatch) { hdr.textContent = `🗜 ${workerName ? workerName+': ' : ''}${pctMatch[1]}% → ${pctMatch[2]}%`; hdr.style.color = '#22c55e'; }
                else if (hdr) { hdr.textContent = `✅ ${workerName ? workerName+' ' : ''}Compacted`; hdr.style.color = '#22c55e'; }
                if (sumMatch) {
                    const chars = sumMatch[1];
                    const summaryText = sumMatch[2].trim();
                    const charEl = document.createElement('div');
                    charEl.style.cssText = 'font-size:10px;color:var(--ink-dim);margin-top:2px';
                    charEl.textContent = `Summary: ${chars} chars`;
                    lastTool.appendChild(charEl);
                    if (summaryText) {
                        const sumEl = document.createElement('div');
                        sumEl.style.cssText = 'font-size:10px;color:var(--ink-muted);margin-top:2px;max-height:48px;overflow-y:hidden;overflow-x:hidden;white-space:pre-wrap;overflow-wrap:anywhere';
                        sumEl.textContent = summaryText;
                        lastTool.appendChild(sumEl);
                        if (summaryText.split('\n').length > 3 || summaryText.length > 200) {
                            lastTool.style.cursor = 'pointer';
                            let _cExp = false;
                            lastTool.addEventListener('click', (e) => {
                                if (e.target.tagName === 'A') return;
                                _cExp = !_cExp;
                                sumEl.style.maxHeight = _cExp ? 'none' : '48px';
                                sumEl.style.overflowY = _cExp ? 'visible' : 'hidden';
                            });
                        }
                    }
                }
                addTimestamp(lastTool, ts);
                return;
            }
            if (lastTool.dataset.toolRawName === 'mcp__orchestra__list_agents' || lastTool.dataset.toolRawName === 'mcp__orchestra__list_orchestrators') {
                const agentSummary = _agentResultSummary(clean);
                const agentLines = agentSummary?.lines || [];
                if (agentLines.length > 0) {
                    const PREVIEW_COUNT = 4;
                    const container = document.createElement('div');
                    container.style.cssText = 'margin-top:6px;display:flex;flex-direction:column;gap:4px';
                    for (const [i, line] of agentLines.entries()) {
                        const parts = line.split('|').map(p => p.trim());
                        const nameRaw = parts[0] || '';
                        const status = parts[1] || '';
                        const model = parts[2] || '';
                        let ctxRaw = '', taskId = '', desc = '';
                        for (let pi = 3; pi < parts.length; pi++) {
                            const p = parts[pi];
                            if (p.match(/ctx:(?:\d+%|—|unknown)/)) ctxRaw = p;
                            else if (p.startsWith('"')) desc = p.replace(/^"|"$/g, '');
                            else if (p && !p.startsWith('$')) taskId = p;
                        }
                        const nameClean = nameRaw.replace(/\*\*/g, '').replace(/^[^\w]*/, '').trim();
                        const icon = nameRaw.match(/[🎯⚙️🔧]/)?.[0] || '⚙️';
                        const ctxMatch = ctxRaw.match(/(\d+)%/);
                        const ctxUnknown = ctxRaw.includes('—') || ctxRaw.includes('unknown') || (!ctxMatch && ctxRaw === '');
                        const ctxPct = ctxMatch ? parseInt(ctxMatch[1]) : 0;
                        const ctxColor = ctxUnknown ? 'var(--ink-dim)' : (ctxPct >= 80 ? '#ef4444' : ctxPct >= 50 ? '#eab308' : '#22c55e');
                        const ctxDisplay = ctxUnknown ? '—' : `${ctxPct}%`;
                        const isRunning = status.includes('running');
                        const row = document.createElement('div');
                        row.style.cssText = `padding:4px 8px;border-radius:6px;background:rgba(30,41,59,0.4);border-left:3px solid ${isRunning ? '#22c55e' : '#334155'}`;
                        if (i >= PREVIEW_COUNT) row.style.display = 'none';
                        row.dataset.agentRow = '1';
                        let h = `<div style="display:flex;align-items:center;gap:6px"><span style="font-size:11px;color:var(--ink);font-weight:600">${icon} ${DOMPurify.sanitize(nameClean)}</span><span style="margin-left:auto;font-size:10px;color:${isRunning ? '#22c55e' : '#64748b'}">${DOMPurify.sanitize(T(status.trim()))}</span></div>`;
                        h += `<div style="display:flex;align-items:center;gap:8px;margin-top:2px;font-size:10px;color:var(--ink-dim)"><span>${DOMPurify.sanitize(model)}</span>`;
                        if (taskId) h += `<span style="color:var(--accent-violet);font-weight:600">#${DOMPurify.sanitize(taskId.replace(/^[A-Z]+-/, ''))}</span>`;
                        h += `<span style="display:inline-flex;align-items:center;gap:3px">${T('ctx:')}<span style="color:${ctxColor}">${ctxDisplay}</span></span></div>`;
                        if (desc) h += `<div style="font-size:10px;color:var(--ink-dim);font-style:italic;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${DOMPurify.sanitize(desc)}</div>`;
                        row.innerHTML = h;
                        container.appendChild(row);
                    }
                    lastTool.appendChild(container);
                    if (hdr) {
                        const counts = agentSummary.counts;
                        hdr.textContent = T('🎼 Agents · {count} total', {count: agentLines.length});
                        hdr.style.color = counts.broken ? '#ef4444' : counts.waiting ? '#f59e0b' : '#a78bfa';
                    }
                    const counts = agentSummary.counts;
                    const summary = document.createElement('div');
                    summary.dataset.agentSummary = '1';
                    summary.style.cssText = 'margin-top:4px;font-size:10px;color:var(--ink-muted);display:flex;gap:10px;flex-wrap:wrap';
                    const countText = _agentCountText(counts);
                    summary.innerHTML = `<span style="color:var(--ok-soft)">${countText[0]}</span><span style="color:${counts.waiting ? '#f59e0b' : '#64748b'}">${countText[1]}</span><span style="color:${counts.broken ? '#ef4444' : '#64748b'}">${countText[2]}</span>`;
                    lastTool.insertBefore(summary, container);
                    const attention = agentSummary.agents.filter(agent => agent.status === 'waiting' || agent.status === 'broken');
                    if (attention.length) {
                        const attentionEl = document.createElement('div');
                        attentionEl.dataset.agentAttention = '1';
                        attentionEl.style.cssText = 'margin-top:4px;font-size:10px;color:var(--warn-ink)';
                        attentionEl.textContent = T('Require attention: {list}', {list: attention.map(agent => `${agent.name} — ${agent.status}`).join(', ')});
                        lastTool.insertBefore(attentionEl, container);
                    }
                    if (agentLines.length > PREVIEW_COUNT) {
                        const hint = document.createElement('div');
                        hint.className = 'text-xs mt-1';
                        hint.style.cssText = 'color:var(--accent-violet);cursor:pointer;text-align:center';
                        hint.textContent = T('▼ {n} more', {n: agentLines.length - PREVIEW_COUNT});
                        lastTool.appendChild(hint);
                        let _alExp = false;
                        lastTool.style.cursor = 'pointer';
                        lastTool.addEventListener('click', (e) => {
                            if (e.target.tagName === 'A') return;
                            _alExp = !_alExp;
                            container.querySelectorAll('[data-agent-row]').forEach((r, i) => {
                                if (i >= PREVIEW_COUNT) r.style.display = _alExp ? 'block' : 'none';
                            });
                            hint.textContent = _alExp ? T('▲ collapse') : T('▼ {n} more', {n: agentLines.length - PREVIEW_COUNT});
                        });
                    }
                    _appendToolTechnicalDetails(lastTool, content);
                    addTimestamp(lastTool, ts);
                    return;
                }
            }
            if (lastTool.dataset.toolRawName === 'mcp__orchestra__get_worker_logs') {
                const lines = clean.split('\n').filter(l => l.trim());
                let workerName = '';
                try { const sp = splitToolCallContent(lastTool.dataset.toolContent); workerName = normalizeToolCall(sp.name, sp.body).input?.name || ''; } catch {}
                if (hdr) { hdr.textContent = T('📋 {name}{count} log entries', {name: workerName ? workerName + ': ' : '', count: lines.length}); hdr.style.color = '#a78bfa'; }
                if (lines.length > 0) {
                    const PREVIEW_LOG = 6;
                    const container = document.createElement('div');
                    container.style.cssText = 'margin-top:4px;display:flex;flex-direction:column;gap:1px';
                    for (const [i, line] of lines.entries()) {
                        const row = document.createElement('div');
                        row.style.cssText = 'font-size:10px;padding:2px 6px;border-radius:3px;color:var(--ink-body);overflow:hidden;text-overflow:ellipsis;white-space:nowrap';
                        row.dataset.logRow = '1';
                        if (i >= PREVIEW_LOG) row.style.display = 'none';
                        if (line.startsWith('❌')) row.style.color = '#f87171';
                        else if (line.startsWith('👤')) row.style.color = '#818cf8';
                        else if (line.startsWith('🔧')) row.style.color = '#38bdf8';
                        row.textContent = line;
                        row.title = line;
                        container.appendChild(row);
                    }
                    lastTool.appendChild(container);
                    if (lines.length > PREVIEW_LOG) {
                        const hint = document.createElement('div');
                        hint.className = 'text-xs mt-1';
                        hint.style.cssText = 'color:var(--accent-violet);cursor:pointer;text-align:center';
                        hint.textContent = T('▼ {n} more', {n: lines.length - PREVIEW_LOG});
                        lastTool.appendChild(hint);
                        let _logExp = false;
                        lastTool.style.cursor = 'pointer';
                        lastTool.addEventListener('click', (e) => {
                            if (e.target.tagName === 'A') return;
                            _logExp = !_logExp;
                            container.querySelectorAll('[data-log-row]').forEach((r, i) => { if (i >= PREVIEW_LOG) r.style.display = _logExp ? 'block' : 'none'; });
                            hint.textContent = _logExp ? T('▲ collapse') : T('▼ {n} more', {n: lines.length - PREVIEW_LOG});
                        });
                    }
                }
                addTimestamp(lastTool, ts);
                return;
            }
            const resultEl = document.createElement('div');
            resultEl.className = 'text-xs markdown-body';
            resultEl.style.cssText = 'margin-top:6px;max-height:90px;overflow-y:hidden;overflow-x:hidden;overflow-wrap:anywhere;word-break:break-word;line-height:1.5;color:var(--ink-body)';
            resultEl.innerHTML = DOMPurify.sanitize(marked.parse(clean));
            lastTool.appendChild(resultEl);
            const resLines = clean.split('\n');
            if (resLines.length > 5) {
                const hint = document.createElement('div');
                hint.className = 'text-xs mt-1';
                hint.style.cssText = 'color:var(--accent-alt);cursor:pointer';
                hint.textContent = T('▼ {n} more lines', {n: resLines.length - 5});
                lastTool.appendChild(hint);
                let _orchExp = false;
                lastTool.style.cursor = 'pointer';
                lastTool.addEventListener('click', (e) => {
                    if (e.target.tagName === 'A') return;
                    _orchExp = !_orchExp;
                    resultEl.style.maxHeight = _orchExp ? 'none' : '90px';
                    resultEl.style.overflowY = _orchExp ? 'visible' : 'hidden';
                    hint.textContent = _orchExp ? T('▲ collapse') : T('▼ {n} more lines', {n: resLines.length - 5});
                });
            }
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.toolRawName === 'Glob') {
            let _globPattern = '';
            try {
                const sp = splitToolCallContent(lastTool.dataset.toolContent);
                const _gp = normalizeToolCall(sp.name, sp.body).input || {};
                _globPattern = _gp.pattern || _gp.path || '';
            } catch {}
            const globEl = renderGlobView(_globPattern, clean);
            if (globEl) {
                lastTool.appendChild(globEl);
                const hdr = lastTool.querySelector('.flex.items-center');
                if (hdr) {
                    const count = clean.split('\n').filter(l => l.trim()).length;
                    hdr.textContent = T('📂 Glob: {pattern} ({count})', {pattern: _globPattern || '?', count});
                }
                lastTool.style.cursor = 'pointer';
                lastTool.addEventListener('click', (e) => {
                    if (e.target.tagName === 'A') return;
                    const rest = globEl.querySelector('[data-role="read-rest"]');
                    const more = globEl.querySelector('[data-role="read-more"]');
                    if (rest && more) {
                        const exp = rest.style.display !== 'none';
                        rest.style.display = exp ? 'none' : 'block';
                        const cnt = more.dataset.count;
                        more.textContent = exp ? T('▼ {n} more files', {n: cnt}) : T('▲ collapse');
                    }
                });
            } else {
                const noMatch = document.createElement('div');
                noMatch.className = 'text-xs';
                noMatch.style.cssText = 'margin-top:4px;color:var(--ink-dim);font-style:italic';
                noMatch.textContent = T('No files found');
                lastTool.appendChild(noMatch);
            }
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.toolRawName === 'Skill') {
            const resultEl = document.createElement('div');
            resultEl.className = 'text-xs';
            resultEl.style.cssText = 'margin-top:6px;overflow-wrap:anywhere;white-space:pre-wrap;color:var(--ink-body)';
            resultEl.textContent = clean.length > 300 ? clean.slice(0, 300) + '…' : clean;
            if (clean.length > 5) lastTool.appendChild(resultEl);
            addTimestamp(lastTool, ts);
            return;
        }
        const isWebFetchResult = lastTool.dataset.toolRawName === 'WebFetch' || lastTool.dataset.toolRawName === 'mcp__websearch__web_fetch';
        if (isWebFetchResult) {
            const bodyEl = document.createElement('div');
            bodyEl.className = 'text-xs markdown-body';
            bodyEl.style.cssText = 'margin-top:6px;line-height:1.5;color:var(--ink-body);max-height:90px;overflow-y:hidden;overflow-x:hidden;overflow-wrap:anywhere;word-break:break-word';
            bodyEl.innerHTML = DOMPurify.sanitize(marked.parse(clean));
            lastTool.appendChild(bodyEl);
            const fetchLines = clean.split('\n');
            if (fetchLines.length > 5) {
                const hint = document.createElement('div');
                hint.className = 'text-xs mt-1';
                hint.style.cssText = 'color:var(--accent-alt);cursor:pointer';
                hint.textContent = T('▼ {n} more lines', {n: fetchLines.length - 5});
                lastTool.appendChild(hint);
                let wfExpanded = false;
                lastTool.style.cursor = 'pointer';
                lastTool.addEventListener('click', (e) => {
                    if (e.target.tagName === 'A') return;
                    wfExpanded = !wfExpanded;
                    bodyEl.style.maxHeight = wfExpanded ? 'none' : '90px';
                    bodyEl.style.overflowY = wfExpanded ? 'visible' : 'hidden';
                    hint.textContent = wfExpanded ? T('▲ collapse') : T('▼ {n} more lines', {n: fetchLines.length - 5});
                });
            }
            addTimestamp(lastTool, ts);
            return;
        }
        const isWebSearch = lastTool.dataset.toolRawName === 'mcp__websearch__search' ||
                            lastTool.dataset.toolRawName === 'mcp__websearch__search_web' ||
                            lastTool.dataset.toolRawName === 'WebSearch';
        if (isWebSearch) {
            const wsEl = renderWebSearchResults(content);
            if (wsEl) {
                if (result.truncated) {
                const badge = document.createElement('div');
                badge.className = 'text-xs';
                badge.style.cssText = 'margin-top:4px;color:#f59e0b';
                badge.textContent = '⚠ ' + T('Output truncated');
                lastTool.appendChild(badge);
            }
            const sep = document.createElement('div');
                sep.className = 'border-t border-slate-700/50 mt-2 pt-2';
                sep.appendChild(wsEl);
                lastTool.appendChild(sep);
                addTimestamp(lastTool, ts);
                return;
            }
        }
        if (lastTool.dataset.isBash) {
            const result = _parseBashResult(content);
            const resText = result.text;
            if (result.exitCode !== null) {
                const rc = result.exitCode;
                completeCodexToolCard(lastTool, rc === 0);
                const hdrEl = lastTool.querySelector('.flex.items-center');
                if (hdrEl) {
                    const st = document.createElement('span');
                    st.textContent = rc === 0 ? '✓ 0' : `✗ exit ${rc}`;
                    st.style.cssText = `font-size:10px;font-weight:normal;margin-left:auto;color:${rc === 0 ? '#4ade80' : '#f87171'}`;
                    hdrEl.appendChild(st);
                }
            }
            // V-637: a silent command (cp, mkdir) left an empty black output box under its card.
            if (!resText.trim()) {
                addTimestamp(lastTool, ts);
                return;
            }
            const sep = document.createElement('div');
            sep.className = 'border-t border-slate-700/50 mt-2 pt-2';
            const resLines = resText.split('\n');
            const BASH_PREVIEW = 5;
            const resWrap = document.createElement('div');
            resWrap.className = 'diff-view';
            const previewPre = document.createElement('pre');
            previewPre.style.cssText = 'margin:0;padding:6px 8px;font-size:11px;overflow-x:auto;background:#0d1117;border:none';
            previewPre.textContent = resLines.slice(0, BASH_PREVIEW).join('\n');
            resWrap.appendChild(previewPre);
            if (resLines.length > BASH_PREVIEW) {
                const restPre = document.createElement('pre');
                restPre.style.cssText = 'margin:0;padding:0 8px 6px;font-size:11px;overflow-x:auto;background:#0d1117;border:none;display:none';
                restPre.dataset.role = 'bash-result';
                restPre.textContent = resLines.slice(BASH_PREVIEW).join('\n');
                resWrap.appendChild(restPre);
                const resHint = document.createElement('div');
                resHint.className = 'diff-file';
                resHint.dataset.role = 'bash-result-hint';
                resHint.dataset.count = resLines.length - BASH_PREVIEW;
                resHint.style.cssText = 'cursor:pointer;text-align:center;color:var(--accent-alt);font-size:10px';
                resHint.textContent = T('▼ {n} more lines', {n: resLines.length - BASH_PREVIEW});
                resWrap.appendChild(resHint);
            }
            sep.appendChild(resWrap);
            lastTool.appendChild(sep);
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.isGrep) {
            const grepEl = renderGrepResults(clean, lastTool.dataset.grepPattern);
            if (grepEl) {
                lastTool.appendChild(grepEl);
                lastTool.style.cursor = 'pointer';
                lastTool.addEventListener('click', () => {
                    const restEl = grepEl.querySelector('[data-role="read-rest"]');
                    const moreEl = grepEl.querySelector('[data-role="read-more"]');
                    if (restEl && moreEl) {
                        const showing = restEl.style.display !== 'none';
                        restEl.style.display = showing ? 'none' : 'block';
                        moreEl.textContent = showing ? T('▼ {n} more lines', {n: moreEl.dataset.count}) : T('▲ collapse');
                    }
                });
            }
            addTimestamp(lastTool, ts);
            return;
        }
        if (lastTool.dataset.isRead) {
            delete lastTool.dataset.lastTool;
            const readContainer = lastTool.querySelector('.diff-view');
            if (readContainer) {
                const skeletonEl = readContainer.querySelector('[data-role="read-skeleton"]');
                if (skeletonEl) skeletonEl.remove();
                const readResult = _parseReadResult(content);
                if (readResult.stat) {
                    const stat = document.createElement('div');
                    stat.className = 'diff-file read-stat';
                    stat.textContent = readResult.stat;
                    readContainer.appendChild(stat);
                    addTimestamp(lastTool, ts);
                    return;
                }
                const readPath = readContainer.dataset.readPath || '';
                if (/\.md$/i.test(readPath)) {
                    const mdClean = readResult.text.replace(/^\s*\d+\t/gm, '');
                    readContainer.style.overflowX = 'hidden';
                    readContainer.style.maxWidth = '100%';
                    const mdEl = document.createElement('div');
                    mdEl.className = 'markdown-body';
                    mdEl.style.cssText = 'padding:6px 8px;font-size:11px;overflow-wrap:anywhere;word-break:break-word;overflow-x:hidden;max-width:100%;max-height:90px;overflow-y:hidden';
                    mdEl.innerHTML = DOMPurify.sanitize(marked.parse(mdClean), {ADD_TAGS: ['input'], ADD_ATTR: ['checked', 'disabled', 'type']});
                    const MD_PREVIEW_H = 90;
                    readContainer.appendChild(mdEl);
                    const moreEl = document.createElement('div');
                    moreEl.className = 'diff-file';
                    moreEl.dataset.role = 'read-more';
                    moreEl.dataset.count = '0';
                    moreEl.style.cssText = 'cursor:pointer;text-align:center;color:var(--accent-alt);font-size:10px';
                    moreEl.textContent = T('▼ more');
                    readContainer.appendChild(moreEl);
                    requestAnimationFrame(() => {
                        if (mdEl.scrollHeight <= MD_PREVIEW_H + 4) {
                            moreEl.style.display = 'none';
                            mdEl.style.maxHeight = 'none';
                            mdEl.style.overflowY = 'visible';
                        }
                    });
                    let mdExpanded = false;
                    const toggleMd = () => {
                        mdExpanded = !mdExpanded;
                        mdEl.style.maxHeight = mdExpanded ? 'none' : MD_PREVIEW_H + 'px';
                        mdEl.style.overflowY = mdExpanded ? 'visible' : 'hidden';
                        moreEl.textContent = mdExpanded ? T('▲ collapse') : T('▼ more');
                    };
                    lastTool.style.cursor = 'pointer';
                    lastTool.addEventListener('click', (e) => { if (e.target.tagName !== 'A') toggleMd(); });
                    addTimestamp(lastTool, ts);
                    return;
                }
                if (typeof createMediaPreview === 'function' && /\.(png|jpe?g|gif|webp|bmp|ico|svg|mp4|webm|mov|m4v)$/i.test(readPath)) {
                    const media = createMediaPreview(_sendFileRawUrl(readPath), {
                        style: 'max-height:200px;max-width:100%;border-radius:8px;cursor:pointer;margin-top:6px;display:block',
                    });
                    readContainer.appendChild(media);
                    addTimestamp(lastTool, ts);
                    return;
                }
                const lines = readResult.text.split('\n').map(l => l.length > 200 ? l.slice(0, 200) + '…' : l);
                const PREVIEW = 5;
                const previewL = lines.slice(0, PREVIEW);
                const restL = lines.slice(PREVIEW);
                for (const line of previewL) {
                    readContainer.appendChild(_diffContextLine(line));
                }
                if (restL.length > 0) {
                    const restEl = document.createElement('div');
                    restEl.dataset.role = 'read-rest';
                    restEl.style.display = 'none';
                    for (const line of restL) {
                        restEl.appendChild(_diffContextLine(line));
                    }
                    readContainer.appendChild(restEl);
                    const moreEl = document.createElement('div');
                    moreEl.className = 'diff-file';
                    moreEl.dataset.role = 'read-more';
                    moreEl.dataset.count = restL.length;
                    moreEl.style.cssText = 'cursor:pointer;text-align:center;color:var(--accent-alt);font-size:10px';
                    moreEl.textContent = T('▼ {n} more lines', {n: restL.length});
                    readContainer.appendChild(moreEl);
                }
            }
            addTimestamp(lastTool, ts);
            return;
        }
        if (Array.isArray(payload?.raw_input?.diffs) && payload.raw_input.diffs.length && typeof renderAcpDiffList === 'function') {
            const diffList = renderAcpDiffList(payload.raw_input.diffs);
            if (diffList) lastTool.appendChild(diffList);
        }
        let _resultJsonParsed = null;
        try { _resultJsonParsed = JSON.parse(content); } catch {}
        if (_resultJsonParsed && typeof _resultJsonParsed === 'object' && !Array.isArray(_resultJsonParsed)) {
            let data = _resultJsonParsed;
            if (data.result !== undefined && Object.keys(data).length === 1) {
                if (typeof data.result === 'string') {
                    try { data = JSON.parse(data.result); } catch { data = null; }
                } else if (typeof data.result === 'object' && data.result !== null) {
                    data = data.result;
                } else { data = null; }
            }
            if (data && typeof data === 'object' && !Array.isArray(data)) {
                const hdr = lastTool.querySelector('.flex.items-center');
                const hasErr = data.error || data.Error;
                if (hdr && hasErr) {
                    hdr.textContent = `❌ ${DOMPurify.sanitize(String(data.error || data.Error)).slice(0, 80)}`;
                    hdr.style.color = '#ef4444';
                } else if (hdr && !hdr.textContent.includes('✅') && !hdr.textContent.includes('❌')) {
                    hdr.textContent = hdr.textContent.replace(/⏳.*$/, T('✅ Done'));
                }
                lastTool.dataset.toolContent += '\n\n' + content;
                const gridWrap = document.createElement('div');
                gridWrap.style.cssText = 'margin-top:4px';
                _renderJsonGrid(data, gridWrap);
                lastTool.appendChild(gridWrap);
                addTimestamp(lastTool, ts);
                return;
            }
        }
        lastTool.dataset.toolContent += '\n\n' + content;
        const oldCopy = lastTool.querySelector('.copy-btn');
        if (oldCopy) oldCopy.remove();
        addCopyBtn(lastTool, lastTool.dataset.toolContent);

        const resultEl = document.createElement('div');
        resultEl.className = 'text-xs result-body';
        resultEl.style.cssText = 'white-space:pre-wrap;margin-top:6px';
        resultEl.innerHTML = '📎 ' + DOMPurify.sanitize(preview, {ADD_ATTR: ['target']});
        lastTool.appendChild(resultEl);
        if (full) {
            const rHint = document.createElement('div');
            rHint.className = 'text-xs mt-1 result-hint';
            rHint.style.cssText = 'color:var(--accent-alt);cursor:pointer';
            rHint.textContent = T('▼ {n} more lines', {n: _resultLines.length - _RESULT_PREVIEW});
            lastTool.appendChild(rHint);
            let rExpanded = false;
            const toggleResult = () => {
                rExpanded = !rExpanded;
                resultEl.innerHTML = '📎 ' + DOMPurify.sanitize(rExpanded ? full : preview, {ADD_ATTR: ['target']});
                rHint.textContent = rExpanded ? T('▲ collapse') : T('▼ {n} more lines', {n: _resultLines.length - _RESULT_PREVIEW});
            };
            lastTool.addEventListener('click', (e) => { if (e.target.tagName !== 'A') toggleResult(); });
        }
        addTimestamp(lastTool, ts);
        return;
    }

    const wsStandalone = renderWebSearchResults(content);
    if (wsStandalone) {
        const sep = document.createElement('div');
        sep.className = 'border-t border-slate-700/50 mt-2 pt-2';
        sep.appendChild(wsStandalone);
        div.appendChild(sep);
        addTimestamp(div, ts);
        _insertAndFollow(div);
        return;
    }

    let _standaloneJson = null;
    try { _standaloneJson = JSON.parse(content); } catch {}
    if (_standaloneJson && typeof _standaloneJson === 'object' && !Array.isArray(_standaloneJson)) {
        let sData = _standaloneJson;
        if (sData.result !== undefined && Object.keys(sData).length === 1) {
            if (typeof sData.result === 'string') { try { sData = JSON.parse(sData.result); } catch { sData = null; } }
            else if (typeof sData.result === 'object' && sData.result !== null) sData = sData.result;
            else sData = null;
        }
        if (sData && typeof sData === 'object' && !Array.isArray(sData)) {
            const gridWrap = document.createElement('div');
            gridWrap.style.cssText = 'margin-top:4px';
            _renderJsonGrid(sData, gridWrap);
            div.appendChild(gridWrap);
            addTimestamp(div, ts);
            _insertAndFollow(div);
            return;
        }
    }
    const resultBody = document.createElement('div');
    resultBody.style.whiteSpace = 'pre-wrap';
    resultBody.innerHTML = '📎 ' + DOMPurify.sanitize(preview, {ADD_ATTR: ['target']});
    div.appendChild(resultBody);
    if (full) {
        const sHint = document.createElement('div');
        sHint.className = 'text-xs mt-1';
        sHint.style.cssText = 'color:var(--accent-alt);cursor:pointer';
        sHint.textContent = T('▼ {n} more lines', {n: _resultLines.length - _RESULT_PREVIEW});
        div.appendChild(sHint);
        let sExpanded = false;
        const toggleStandalone = () => {
            sExpanded = !sExpanded;
            resultBody.innerHTML = '📎 ' + DOMPurify.sanitize(sExpanded ? full : preview, {ADD_ATTR: ['target']});
            sHint.textContent = sExpanded ? T('▲ collapse') : T('▼ {n} more lines', {n: _resultLines.length - _RESULT_PREVIEW});
        };
        div.style.cursor = 'pointer';
        div.addEventListener('click', (e) => { if (e.target.tagName !== 'A') toggleStandalone(); });
    }
    return div;
}

// Central renderer for all log entry types (text, tool, tool_result, stream, user_message, etc.)
// anchor = insert before this node instead of appending — used by loadMoreLogs for prepend
// payload = full SSE log object (carries subagent_id for sub-agent nesting)
// The header already names the sender, so the agent-facing "[from:X]" prefix is dropped,
// and an auto-report's English service header and "[tool] ..." echo lines are replaced by
// one localized line (V-636: they were the only English text in the stand's chat).
function _agentMessageDisplay(text, subtype) {
    const out = text.replace(/^\[from:[^\]]+\]\s*/, '');
    if (subtype !== 'auto_report') return out;
    const m = out.match(/^\[auto-report\](?: \(stop_reason=[^)]*\))? (Finished without explicit report|Turn failed before an explicit report)\. Last output:\n?/);
    if (!m) return out;
    const head = m[1].startsWith('Finished')
        ? T('Worker finished its turn without a separate report. Last output:')
        : T('Worker turn failed before a report. Last output:');
    const rest = out.slice(m[0].length).split('\n').filter(line => !line.startsWith('[tool] '))
        .map(line => line === '(no output)' ? T('(no output)') : line).join('\n');
    return `${head}\n\n${rest}`;
}

let _compactEventCards = new Map();

function resetCompactEventCards() {
    _compactEventCards.clear();
}

function _addCompactFullOutputButton(target, row, compactId, chat) {
    if (!row.content_truncated_bytes || !row._log_id) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'ml-2 text-xs text-sky-400 hover:text-sky-300';
    button.textContent = T('load full');
    button.addEventListener('click', async () => {
        button.disabled = true;
        button.textContent = T('loading…');
        try {
            const full = await api(`/api/logs/${row._log_id}`);
            _renderCompactEvent('compact_event', full.content, full.ts, null,
                element => element, {...full, event_id: compactId}, chat);
        } catch (error) {
            button.disabled = false;
            button.textContent = T('failed ({name}) — try again', {name: error.name});
        }
    });
    target.appendChild(button);
}

function _renderCompactEvent(type, content, ts, anchor, insertAndFollow, payload, chat) {
    if (type !== 'compact_event') return false;
    let event;
    try { event = JSON.parse(content); } catch { return true; }
    const compactId = payload?.event_id;
    if (!compactId || !event || typeof event !== 'object') return true;
    let state = _compactEventCards.get(compactId);
    if (!state) {
        const card = document.createElement('details');
        card.className = 'compact-event-card mx-2 my-2 rounded-lg border border-violet-500/40 bg-slate-900/70 text-sm';
        card.dataset.compactId = compactId;
        const heading = document.createElement('summary');
        heading.className = 'cursor-pointer list-none px-3 py-2 font-semibold text-violet-200';
        card.appendChild(heading);
        const body = document.createElement('div');
        body.className = 'space-y-2 px-3 pb-3';
        card.appendChild(body);
        insertAndFollow(card);
        state = {card, heading, body, events: new Map(), openPhases: new Set()};
        _compactEventCards.set(compactId, state);
    }
    if (payload?.id != null) {
        event._log_id = Number(payload.id);
        state.events.set(Number(payload.id), event);
    }
    else state.events.set(`${Date.now()}-${Math.random()}`, event);

    const entries = [...state.events.entries()].sort((a, b) => {
        if (typeof a[0] === 'number' && typeof b[0] === 'number') return a[0] - b[0];
        return String(a[0]).localeCompare(String(b[0]));
    }).map(([, value]) => value);
    const finish = [...entries].reverse().find(item => item.action === 'finish');
    const started = entries.find(item => item.action === 'start') || {};
    const status = finish?.status === 'complete' ? T('Ready')
        : finish?.status === 'fallback_draft' ? T('Draft restored')
        : finish ? T('Rolled back') : T('In progress');
    const percent = started.before_pct == null ? '' : ` · ${started.before_pct}%`;
    state.heading.textContent = `${T('Context compaction')}: ${status}${percent}`;

    const opened = new Set([...state.body.querySelectorAll('details[open]')]
        .map(node => node.dataset.phase).filter(Boolean));
    state.body.replaceChildren();
    const phases = ['draft', 'audit', 'final'];
    const labels = {draft: T('Draft summary'), audit: 'AUDIT', final: 'FINAL'};
    const descriptions = {
        draft: T('Builds a working summary from the session journal.'),
        audit: T('Checks the draft against the journal and identifies omissions.'),
        final: T('Writes the reviewed summary used to continue the session.'),
    };
    for (const phase of phases) {
        const rows = entries.filter(item => item.phase === phase
            || (phase === 'draft' && item.action === 'start'));
        if (!rows.length) continue;
        const details = document.createElement('details');
        details.dataset.phase = phase;
        details.open = opened.has(phase) || state.openPhases.has(phase);
        details.addEventListener('toggle', () => {
            if (details.open) state.openPhases.add(phase);
            else state.openPhases.delete(phase);
        });
        details.className = 'rounded border border-slate-700 px-2 py-1';
        const summary = document.createElement('summary');
        summary.className = 'cursor-pointer font-medium';
        const done = rows.some(item => item.action === 'step_done');
        const failed = rows.some(item => item.action === 'step_failed');
        summary.textContent = `${labels[phase]} · ${failed ? T('Failed') : done ? T('Ready') : T('In progress')}`;
        details.appendChild(summary);
        const description = document.createElement('p');
        description.className = 'my-1 text-xs text-slate-400';
        description.textContent = descriptions[phase];
        details.appendChild(description);

        const calls = new Map();
        for (const row of rows.filter(item => item.action === 'tool')) {
            const key = row.tool_use_id || `row-${entries.indexOf(row)}`;
            const pair = calls.get(key) || {call: null, result: null};
            pair[row.kind === 'tool_result' ? 'result' : 'call'] = row;
            calls.set(key, pair);
        }
        for (const pair of calls.values()) {
            const tool = document.createElement('details');
            tool.className = 'ml-2 rounded bg-slate-950/70 px-2 py-1';
            const toolSummary = document.createElement('summary');
            toolSummary.className = 'cursor-pointer text-xs';
            let rawCompactTool = pair.call?.tool_name || pair.result?.tool_name || '';
            if (rawCompactTool && pair.call?.content) {
                const sp = splitToolCallContent(pair.call.content);
                rawCompactTool = normalizeToolCall(rawCompactTool, sp.body || pair.call.content).name;
            }
            const name = rawCompactTool ? toolShortName(rawCompactTool) : T('Tool');
            const marker = pair.call && pair.result ? '✓' : pair.call ? '…' : '↳';
            toolSummary.textContent = `${marker} ${name}`;
            tool.appendChild(toolSummary);
            for (const [label, row] of [[T('Call'), pair.call], [T('Result'), pair.result]]) {
                if (!row) continue;
                const title = document.createElement('div');
                title.className = 'mt-1 text-xs text-slate-400';
                title.textContent = label;
                const text = document.createElement('pre');
                text.className = 'max-h-64 overflow-auto whitespace-pre-wrap break-words text-xs';
                text.textContent = row.content || '';
                tool.append(title, text);
                if (row.content_truncated_bytes) {
                    const clipped = document.createElement('p');
                    clipped.className = 'text-xs text-slate-500';
                    clipped.textContent = T('Output shortened for display ({n} source bytes)', {
                        n: row.content_truncated_bytes,
                    });
                    tool.appendChild(clipped);
                    _addCompactFullOutputButton(tool, row, compactId, chat);
                }
            }
            details.appendChild(tool);
        }
        for (const row of rows.filter(item => ['step_done', 'step_failed'].includes(item.action))) {
            if (row.summary) {
                const finalSummary = document.createElement('pre');
                finalSummary.className = 'max-h-72 overflow-auto whitespace-pre-wrap break-words rounded bg-slate-950/70 p-2 text-xs';
                finalSummary.textContent = row.summary;
                details.appendChild(finalSummary);
                if (row.content_truncated_bytes) {
                    const clipped = document.createElement('p');
                    clipped.className = 'text-xs text-slate-500';
                    clipped.textContent = T('Output shortened for display ({n} source bytes)', {
                        n: row.content_truncated_bytes,
                    });
                    details.appendChild(clipped);
                    _addCompactFullOutputButton(details, row, compactId, chat);
                }
            }
            if (row.error) {
                const error = document.createElement('p');
                error.className = 'text-xs text-amber-300';
                error.textContent = `${T('Fallback')}: ${row.error}`;
                details.appendChild(error);
            }
            const metrics = [];
            if (Number.isFinite(row.seconds)) metrics.push(`${row.seconds}s`);
            if (Number.isFinite(row.cost_usd)) metrics.push(`$${row.cost_usd.toLocaleString(orchLocale(), {minimumFractionDigits: 2, maximumFractionDigits: 2})}`);
            if (metrics.length) {
                const metricLine = document.createElement('p');
                metricLine.className = 'text-xs text-slate-400';
                metricLine.textContent = metrics.join(' · ');
                details.appendChild(metricLine);
            }
        }
        state.body.appendChild(details);
    }
    if (finish) {
        const metrics = [];
        if (finish.before_pct != null && finish.after_pct != null)
            metrics.push(`${T('Context')}: ${finish.before_pct}% → ${finish.after_pct}%`);
        if (finish.pre_tokens != null && finish.post_tokens != null)
            metrics.push(`${finish.pre_tokens.toLocaleString(orchLocale())} → ${finish.post_tokens.toLocaleString(orchLocale())} tokens`);
        if (Number.isFinite(finish.seconds)) metrics.push(`${finish.seconds}s`);
        if (Number.isFinite(finish.cost_usd)) metrics.push(`$${finish.cost_usd.toLocaleString(orchLocale(), {minimumFractionDigits: 2, maximumFractionDigits: 2})}`);
        if (metrics.length) {
            const footer = document.createElement('p');
            footer.className = 'border-t border-slate-700 pt-2 text-xs text-slate-400';
            footer.textContent = metrics.join(' · ');
            state.body.appendChild(footer);
        }
        if (finish.error) {
            const error = document.createElement('p');
            error.className = 'text-xs text-amber-300';
            error.textContent = finish.error;
            state.body.appendChild(error);
        }
        if (finish.summary) {
            const final = document.createElement('details');
            final.className = 'rounded border border-violet-500/30 px-2 py-1';
            const title = document.createElement('summary');
            title.className = 'cursor-pointer';
            title.textContent = T('Final summary');
            const summaryText = document.createElement('pre');
            summaryText.className = 'mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs';
            summaryText.textContent = finish.summary;
            final.append(title, summaryText);
            if (finish.content_truncated_bytes) {
                const clipped = document.createElement('p');
                clipped.className = 'text-xs text-slate-500';
                clipped.textContent = T('Output shortened for display ({n} source bytes)', {
                    n: finish.content_truncated_bytes,
                });
                final.appendChild(clipped);
                const finishRow = [...state.events.entries()].find(([, row]) => row.action === 'finish')?.[1];
                _addCompactFullOutputButton(final, finishRow || finish, compactId, chat);
            }
            state.body.appendChild(final);
        }
    }
    return true;
}

// ── T3 Code-style Technical Noise Collapse & Compact Inter-Agent Rows (V-1403) ──
let _t3BypassCollapse = false;
let _t3StepSeq = 0;
let _t3LazyToolsById = new Map();
let _t3LazyToolList = [];

function _t3RegisterLazyTool(group, item) {
    const entry = {group, item};
    _t3LazyToolList.push(entry);
    if (item.toolUseId) {
        _t3LazyToolsById.set(String(item.toolUseId), entry);
    }
}

function _t3UnregisterLazyTool(item) {
    if (item.toolUseId) {
        const key = String(item.toolUseId);
        if (_t3LazyToolsById.get(key)?.item === item) _t3LazyToolsById.delete(key);
    }
    const idx = _t3LazyToolList.findIndex(e => e.item === item);
    if (idx >= 0) _t3LazyToolList.splice(idx, 1);
}

function _t3FindLazyToolForResult(chat, payload, anchor, compact) {
    const toolUseId = payload?.tool_use_id;
    if (toolUseId) {
        const direct = _t3LazyToolsById.get(String(toolUseId));
        if (direct && direct.item.lazy && Boolean(direct.item.compact) === Boolean(compact)) {
            return direct;
        }
        const identity = typeof _acpCallIdentity === 'function' ? _acpCallIdentity(toolUseId) : null;
        if (identity) {
            const matches = _t3LazyToolList.filter(e =>
                e.item.lazy
                && Boolean(e.item.compact) === Boolean(compact)
                && e.item.toolUseId
                && _sameAcpCall(identity, _acpCallIdentity(e.item.toolUseId))
            );
            if (matches.length === 1) return matches[0];
        }
        return null;
    }
    // No tool_use_id: match only if there is a single unresolved lazy tool in the immediately preceding group.
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const insertionPoint = (!anchor && !replaying && typeof _hasStreamBubbleContent === 'function' && _hasStreamBubbleContent())
        ? null
        : _t3InsertionPoint(chat, anchor);
    const prev = _t3PrevMeaningfulSibling(chat, insertionPoint);
    if (!prev || prev.dataset.t3ActivityGroup !== '1' || !prev._t3State) return null;
    const pending = prev._t3State.items.filter(it =>
        it.lazy && it.kind === 'tool' && Boolean(it.compact) === Boolean(compact) && (!it.results || it.results.length === 0)
    );
    return pending.length === 1 ? {group: prev, item: pending[0]} : null;
}

function _t3StampActivityLogId(group, rawId) {
    const id = Number(rawId);
    if (Number.isSafeInteger(id) && id > (Number(group.dataset.chatActivityLogId) || 0)) {
        group.dataset.chatActivityLogId = String(id);
    }
}

function _t3RecordLazyToolResult(match, content, ts, payload, isBase64Image, isError) {
    const {group, item} = match;
    if (!group || !item || !group._t3State) return;
    if (!item.results) item.results = [];
    item.results.push({content, ts, payload, isBase64Image, isError});
    _t3StampActivityLogId(group, payload?.id);
    item.status = isError ? 'error' : 'ok';
    const state = group._t3State;
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const endMs = _t3ParseTs(ts, !replaying);
    if (Number.isFinite(endMs)) {
        if (!Number.isFinite(state.startTsMs)) state.startTsMs = endMs;
        if (!Number.isFinite(state.endTsMs) || endMs > state.endTsMs) state.endTsMs = endMs;
    }
    if (ts) state.lastTs = ts;
    _t3UpdateGroupHeader(group);
    if (group.dataset.expanded === '1') _t3ScheduleExpandedRender(group);
}

function _t3AdoptOrphanResultsForLazy(chat, group, item) {
    const toolUseId = item.toolUseId;
    if (!toolUseId || !chat) return;
    const identity = typeof _acpCallIdentity === 'function' ? _acpCallIdentity(toolUseId) : null;
    const selector = identity ? '[data-orphan-result-for]' : `[data-orphan-result-for="${CSS.escape(toolUseId)}"]`;
    for (const node of chat.querySelectorAll(selector)) {
        const saved = node._orphanResult;
        if (!saved || Boolean(saved.compact) !== Boolean(item.compact)) continue;
        const orphanId = node.dataset.orphanResultFor;
        if (orphanId !== toolUseId && !_sameAcpCall(identity, _acpCallIdentity(orphanId))) continue;
        delete node.dataset.orphanResultFor;
        delete node.dataset.unmatchedToolResult;
        node._orphanResult = null;
        node.textContent = '';
        node.style.display = 'none';
        if (typeof _t3RemoveStepNode === 'function') _t3RemoveStepNode(node);
        const isBase64 = _isChatImageContent(saved.content);
        const isError = /<tool_use_error>/.test(saved.content) || saved.payload?.tool_is_error === true || saved.payload?.tool_is_error === 1;
        _t3RecordLazyToolResult({group, item}, saved.content, saved.ts, saved.payload, isBase64, isError);
    }
}

function _t3NeedsDetail(row) {
    return row?.id != null && (row.history_deferred || row.trunc);
}

// Keep listening for live updates while the full rows are in flight. The same
// placeholder follows the step if its group is closed and opened again.
function _t3LoadDetails(group, item) {
    if (item.detailLoader) return item.detailLoader;
    const loader = document.createElement('button');
    loader.type = 'button';
    item.detailLoader = loader;
    const load = async () => {
        loader.disabled = true;
        loader.textContent = T('loading…');
        const signal = _chatLoadController?.signal;
        const fetchRow = row => api(`/api/logs/${row.id}`, {signal});
        try {
            const pending = [];
            const call = item.rawPayload;
            if (_t3NeedsDetail(call)) {
                pending.push(fetchRow(call).then(full => {
                    // A tool_update may have replaced the call while HTTP was in flight.
                    if (!signal?.aborted && item.rawPayload === call) {
                        item.rawPayload = full;
                        item.rawContent = full.content;
                    }
                }));
            }
            for (const result of item.results || []) {
                if (_t3NeedsDetail(result.payload)) {
                    pending.push(fetchRow(result.payload).then(full => {
                        if (signal?.aborted) return;
                        result.content = full.content;
                        result.payload = full;
                        result.isBase64Image = _isChatImageContent(full.content);
                        result.isError = Boolean(full.tool_is_error || full.content.includes('<tool_use_error>'));
                    }));
                }
            }
            // Wait for every read even on partial failure, so Retry never races a prior read.
            const reads = await Promise.allSettled(pending);
            const failed = reads.find(read => read.status === 'rejected');
            if (failed) throw failed.reason;
            item.detailLoader = null;
            if (!signal?.aborted && group.isConnected && loader.isConnected) {
                const card = _t3MaterializeItem(group, item);
                if (item.kind === 'thinking') _t3AutoOpenThinkingCard(card);
                loader.replaceWith(card);
                _scheduleChatTimelineHeights();
            }
        } catch (error) {
            if (signal?.aborted) return;
            loader.disabled = false;
            loader.textContent = T('failed ({name}) — try again', {name: error.name});
        }
    };
    loader.addEventListener('click', load);
    load();
    return loader;
}

function _t3MaterializeItem(group, item) {
    if (!item) return null;
    if (item.node) return item.node;
    if (!item.lazy) return null;
    if (item.kind === 'thinking' || item.kind === 'tool') {
        if (item.detailLoader || _t3NeedsDetail(item.rawPayload) ||
            item.results?.some(result => _t3NeedsDetail(result.payload))) {
            return _t3LoadDetails(group, item);
        }
    }
    const rawStore = group._t3RawStore;
    if (item.kind === 'guard') {
        const card = document.createElement('div');
        card.className = 't3-guard-card';
        card.dataset.guardKind = item.rawGuard?.kind || 'guard';
        const msgEl = document.createElement('div');
        msgEl.className = 't3-guard-message';
        msgEl.textContent = item.rawGuard?.message || item.preview || '';
        card.appendChild(msgEl);
        if (item.rawGuard?.metaText) {
            const metaEl = document.createElement('div');
            metaEl.className = 't3-guard-meta';
            metaEl.textContent = item.rawGuard.metaText;
            card.appendChild(metaEl);
        }
        if (typeof _stampChatLogNode === 'function') _stampChatLogNode(card, item.rawPayload);
        item.node = card;
        item.lazy = false;
        card._t3Group = group;
        card._t3Item = item;
        rawStore.appendChild(card);
        return card;
    }
    if (item.kind === 'thinking') {
        const card = _renderCodexThinking(item.rawContent || '', item.thinkingLabel || T('◇ Reasoning'));
        addTimestamp(card, item.ts);
        if (typeof _stampChatLogNode === 'function') _stampChatLogNode(card, item.rawPayload);
        item.node = card;
        item.lazy = false;
        card._t3Group = group;
        card._t3Item = item;
        rawStore.appendChild(card);
        return card;
    }
    if (item.kind === 'tool') {
        let card;
        if (item.compact) {
            card = buildCompactToolLine('tool', item.rawContent, item.ts, item.rawPayload);
            if (typeof _stampChatLogNode === 'function') _stampChatLogNode(card, item.rawPayload);
            item.node = card;
            item.lazy = false;
            card._t3Group = group;
            card._t3Item = item;
            rawStore.appendChild(card);
            for (const res of item.results || []) {
                _updateCompactToolResult(card, res.content, res.isBase64Image, res.isError);
            }
        } else {
            card = document.createElement('div');
            card.className = 'px-3 py-2 rounded-lg text-sm break-words chat-tool';
            _renderFullToolCall(item.rawContent, item.rawPayload, card);
            addCopyBtn(card, item.rawContent);
            addTimestamp(card, item.ts);
            if (typeof _stampChatLogNode === 'function') _stampChatLogNode(card, item.rawPayload);
            if (item.rawPayload && item.rawPayload.trunc) _attachTruncNotice(card, item.rawPayload, 'tool', item.ts);
            item.node = card;
            item.lazy = false;
            card._t3Group = group;
            card._t3Item = item;
            rawStore.appendChild(card);
            for (const res of item.results || []) {
                const prevOverride = _t3ToolTargetOverride;
                _t3ToolTargetOverride = card;
                try {
                    const tmpDiv = document.createElement('div');
                    tmpDiv.className = 'px-3 py-2 rounded-lg text-sm break-words chat-tool-result';
                    _renderFullToolResult(res.content, res.ts, res.payload, null, tmpDiv, () => {}, res.isBase64Image);
                } finally {
                    _t3ToolTargetOverride = prevOverride;
                }
            }
        }
        _t3UnregisterLazyTool(item);
        // Strip loud legacy emojis (✅ / 💀) inside flat T3 step details only.
        if (card) {
            card.querySelectorAll('.orchestra-tool-result, [data-t3-result-summary="1"]').forEach(el => {
                if (el.childElementCount === 0 && typeof el.textContent === 'string') {
                    el.textContent = el.textContent
                        .replace(/^✅\s*/, '✓ ')
                        .replace(/^💀\s*/, '· ')
                        .replace(/^⏸️?\s*/, '· ')
                        .replace(/^🔀\s*/, '· ');
                }
            });
        }
        return card;
    }
    return null;
}

const _T3_SVGS = {
    chevron: '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.5L10.5 8L6 12.5"/></svg>',
    command: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.5L6.25 8L2.5 11.5"/><path d="M7.75 11.5H13.5"/></svg>',
    read: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2.25H9.5L12.5 5.25V13.75H4V2.25Z"/><path d="M9.5 2.25V5.25H12.5"/><path d="M6 8.5H10.5M6 11H9.2"/></svg>',
    edit: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.2 2.8L13.2 4.8L5.6 12.4L2.6 13.4L3.6 10.4L11.2 2.8Z"/></svg>',
    search: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="7" cy="7" r="4.1"/><path d="M10.1 10.1L13.5 13.5"/></svg>',
    thinking: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.2L9.2 6.2L13.2 7.4L9.2 8.6L8 12.6L6.8 8.6L2.8 7.4L6.8 6.2L8 2.2Z"/></svg>',
    tool: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 5H13M3 11H13"/><circle cx="6" cy="5" r="1.5" fill="currentColor"/><circle cx="10.5" cy="11" r="1.5" fill="currentColor"/></svg>',
    arrowIn: '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 8H3.5"/><path d="M7.2 4.3L3.5 8L7.2 11.7"/></svg>',
    arrowOut: '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8H12.5"/><path d="M8.8 4.3L12.5 8L8.8 11.7"/></svg>',
    guard: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.2L12.8 4.1V7.7C12.8 10.6 10.8 12.8 8 13.8C5.2 12.8 3.2 10.6 3.2 7.7V4.1L8 2.2Z"/><path d="M8 5.6V8.4"/><circle cx="8" cy="10.4" r="0.6" fill="currentColor"/></svg>',
};

const _T3_GUARD_LOG_TYPES = new Set([
    'root_orchestrator_soft_limit',
    'turn_wrap_up_warned',
    'loop_detected',
    'runaway_guard',
    'turn_guard',
    'guard_notice',
    'policy_violation',
]);

const _T3_HIDDEN_GUARD_LOG_TYPES = new Set([
    'root_orchestrator_soft_limit',
    'runaway_guard',
]);

function _t3IsHiddenGuardNotice(type, content, payload) {
    const typeStr = String(type || '');
    const subtype = String(payload?.subtype || payload?.origin_detail?.subtype || '');
    if (_T3_HIDDEN_GUARD_LOG_TYPES.has(typeStr)
        || /(?:root_orchestrator_soft_limit|runaway_guard)/i.test(subtype)) {
        return true;
    }
    const rawText = typeof content === 'string' ? content : '';
    if (/Ход корневого оркестратора затянулся/i.test(rawText)) {
        return true;
    }
    return false;
}

function _t3ParseGuardNotice(type, content, payload) {
    const typeStr = String(type || '');
    const subtype = String(payload?.subtype || payload?.origin_detail?.subtype || '');
    const isExplicitType = _T3_GUARD_LOG_TYPES.has(typeStr)
        || /(?:runaway|guard|wrap_up|soft_limit|loop_detected)/i.test(subtype);
    const rawText = typeof content === 'string' ? content.trim() : '';
    let parsed = null;
    if (rawText.startsWith('{') && rawText.endsWith('}')) {
        try {
            const obj = JSON.parse(rawText);
            if (obj && typeof obj === 'object' && !Array.isArray(obj)) parsed = obj;
        } catch {}
    }
    const hasGuardKeys = Boolean(
        parsed && typeof parsed.message === 'string' && parsed.message.trim()
        && ('elapsed_seconds' in parsed || 'tools' in parsed || 'calls_remaining' in parsed
            || 'seconds_remaining' in parsed || 'loop_count' in parsed || 'guard' in parsed
            || 'runaway' in parsed
            || /Ход корневого оркестратора затянулся|Достигнуто \d+% лимита хода/i.test(parsed.message))
    );
    if (!isExplicitType && !hasGuardKeys) return null;

    const message = (parsed && typeof parsed.message === 'string' && parsed.message.trim())
        ? parsed.message.trim()
        : rawText;
    const metaParts = [];
    if (parsed) {
        if (Number.isFinite(Number(parsed.tools))) {
            metaParts.push(_t3IsRu() ? `инструментов: ${parsed.tools}` : `tools: ${parsed.tools}`);
        }
        if (Number.isFinite(Number(parsed.elapsed_seconds))) {
            const secs = Math.round(Number(parsed.elapsed_seconds));
            metaParts.push(_t3IsRu() ? `время: ${secs}с` : `elapsed: ${secs}s`);
        }
        if (Number.isFinite(Number(parsed.calls_remaining))) {
            metaParts.push(_t3IsRu() ? `осталось вызовов: ${parsed.calls_remaining}` : `calls left: ${parsed.calls_remaining}`);
        }
        if (Number.isFinite(Number(parsed.seconds_remaining))) {
            const secs = Math.round(Number(parsed.seconds_remaining));
            metaParts.push(_t3IsRu() ? `осталось: ${secs}с` : `left: ${secs}s`);
        }
    }
    return {
        kind: typeStr || 'guard',
        message,
        metaText: metaParts.join(' · '),
        rawText,
    };
}

const _T3_DIRECT_VISIBLE_TOOLS = new Set([
    'mcp__orchestra__notify_user',
    'mcp__orchestra__send_chart',
    'mcp__orchestra__send_file',
    'mcp__orchestra__send_files',
    'ImageGeneration',
    'ViewImage',
]);

const _T3_GROUPABLE_CATEGORIES = new Set(['command', 'read', 'edit', 'search']);

function _t3IsRu() {
    try {
        return typeof orchLocale === 'function' && String(orchLocale()).toLowerCase().startsWith('ru');
    } catch {
        return false;
    }
}

function _t3PluralRu(n, one, few, many) {
    const abs = Math.abs(Number(n) || 0) % 100;
    const mod10 = abs % 10;
    if (abs >= 11 && abs <= 19) return many;
    if (mod10 === 1) return one;
    if (mod10 >= 2 && mod10 <= 4) return few;
    return many;
}

function _t3ParseTs(ts, fallbackNow = false) {
    if (typeof ts === 'number' && Number.isFinite(ts)) {
        return ts > 1e12 ? ts : ts * 1000;
    }
    if (typeof ts === 'string' && ts.trim()) {
        const parsed = Date.parse(ts);
        if (Number.isFinite(parsed)) return parsed;
    }
    return fallbackNow ? Date.now() : null;
}

function _t3FormatTime(ts) {
    if (!ts) return '';
    const ms = _t3ParseTs(ts, false);
    if (!Number.isFinite(ms)) return '';
    try {
        return _formatChatTime(new Date(ms));
    } catch {
        return '';
    }
}

function _t3FormatDuration(ms) {
    if (!Number.isFinite(ms) || ms < 1000 || ms >= 86_400_000) return '';
    const totalSec = Math.round(ms / 1000);
    const ru = _t3IsRu();
    if (totalSec < 60) return ru ? `${totalSec}с` : `${totalSec}s`;
    if (totalSec < 3600) {
        const m = Math.floor(totalSec / 60);
        const s = totalSec % 60;
        if (ru) return s ? `${m}м ${s}с` : `${m}м`;
        return s ? `${m}m ${s}s` : `${m}m`;
    }
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    if (ru) return m ? `${h}ч ${m}м` : `${h}ч`;
    return m ? `${h}h ${m}m` : `${h}h`;
}

function _t3SingleLinePreview(text, maxLen = 110) {
    const clean = String(text || '')
        .replace(/^\[from:[^\]]+\]\s*/i, '')
        .replace(/```[\s\S]*?```/g, ' [code] ')
        .replace(/~~/g, '')
        .replace(/[#>*_`]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    if (!clean) return '';
    return clean.length > maxLen ? clean.slice(0, maxLen - 1) + '…' : clean;
}

function _t3ClassifyTool(rawName) {
    const canon = typeof canonicalToolName === 'function' ? canonicalToolName(rawName) : String(rawName || '');
    if (canon === 'mcp__orchestra__send_message') return 'inter_agent_out';
    if (canon === 'mcp__orchestra__spawn_worker') return 'inter_agent_spawn';
    if (_T3_DIRECT_VISIBLE_TOOLS.has(canon) || (typeof NOTIFY_USER_TOOL !== 'undefined' && canon === NOTIFY_USER_TOOL)) {
        return 'visible_direct';
    }
    if (canon === 'Bash' || canon === 'TerminalInput') return 'command';
    if (canon === 'Read') return 'read';
    if (['Edit', 'Write', 'FileChange', 'NotebookEdit', 'file'].includes(canon)) return 'edit';
    if (['Glob', 'Grep', 'WebSearch', 'WebFetch', 'ToolSearch',
        'mcp__websearch__search', 'mcp__websearch__search_web', 'mcp__websearch__web_fetch'].includes(canon)) {
        return 'search';
    }
    return 'tool';
}

function _t3IsNoiseCategory(category) {
    return category === 'command' || category === 'read' || category === 'edit'
        || category === 'search' || category === 'tool';
}

function _t3ExtractToolMeta(content, payload) {
    const split = splitToolCallContent(content);
    const rawArgSource = (payload?.raw_input && typeof payload.raw_input === 'object' && !Array.isArray(payload.raw_input) && (payload?.trunc || payload?.projection))
        ? payload.raw_input
        : (split.body || content);
    const norm = normalizeToolCall(payload?.tool_name || split.name, rawArgSource);
    const rawName = norm.name;
    const category = _t3ClassifyTool(rawName);
    const isOrch = rawName.startsWith('mcp__orchestra__');
    let parsed = (norm.input && typeof norm.input === 'object' && !Array.isArray(norm.input)) ? norm.input : null;
    if (!parsed && typeof norm.body === 'string') {
        try {
            const p = JSON.parse(norm.body);
            if (p && typeof p === 'object' && !Array.isArray(p)) parsed = p;
        } catch {}
    }
    const short = toolShortName(rawName);
    const title = isOrch ? _orchestraToolTitle(rawName) : T(short);
    const desc = norm.summary || (parsed && typeof parsed.description === 'string' ? parsed.description.trim() : '') || '';
    let preview = '';
    if (parsed) {
        if (category === 'command') {
            preview = _t3SingleLinePreview(desc || parsed.command || '', 84);
        } else if (category === 'read' || category === 'edit') {
            const fp = parsed.file_path || parsed.path || (Array.isArray(parsed.changes) && parsed.changes[0]?.path) || '';
            preview = fp ? (displayRepoPath(fp) || fp) : _t3SingleLinePreview(desc, 84);
        } else if (category === 'search') {
            const ws = codexWebSearchSpec(parsed);
            const q = parsed.pattern || parsed.query || parsed.url || (ws && (ws.queries[0] || ws.url || ws.pattern)) || desc;
            preview = _t3SingleLinePreview(q, 84);
        } else if (isOrch) {
            let orchPrev = _orchestraCompactPreview(rawName, parsed, desc) || desc;
            if (title && orchPrev.startsWith(`${title} · `)) orchPrev = orchPrev.slice(title.length + 3);
            else if (title && orchPrev === title) orchPrev = '';
            preview = _t3SingleLinePreview(orchPrev, 84);
        } else {
            preview = _t3SingleLinePreview(desc || parsed.name || parsed.title || parsed.Action || '', 84);
        }
    } else if (rawName === 'file' && /^(add|update) /.test(norm.body || '')) {
        preview = displayRepoPath(norm.body.replace(/^(add|update) /, '')) || norm.body;
    } else {
        preview = _t3SingleLinePreview(desc || norm.body || '', 84);
    }

    const ru = _t3IsRu();
    let liveSummary = '';
    if (category === 'command') liveSummary = desc ? _t3SingleLinePreview(desc, 52) : (ru ? 'выполняет команду' : 'running command');
    else if (category === 'read') liveSummary = preview ? (ru ? `читает ${preview}` : `reading ${preview}`) : (ru ? 'читает файл' : 'reading file');
    else if (category === 'edit') liveSummary = preview ? (ru ? `правит ${preview}` : `editing ${preview}`) : (ru ? 'изменяет файл' : 'editing file');
    else if (category === 'search') liveSummary = preview ? (ru ? `ищет ${preview}` : `searching ${preview}`) : (ru ? 'поиск' : 'searching');
    else liveSummary = _t3SingleLinePreview(desc || title, 52);

    return {rawName, category, title, preview, liveSummary, parsed, norm, summary: desc};
}

function _t3FormatStepCount(n) {
    const ru = _t3IsRu();
    return ru
        ? `${n} ${_t3PluralRu(n, 'шаг', 'шага', 'шагов')}`
        : `${n} ${n === 1 ? 'step' : 'steps'}`;
}

function _t3FormatCategoryGroupLabel(category, items) {
    const n = items.length;
    const ru = _t3IsRu();
    if (category === 'command') {
        return ru
            ? `Выполнил ${n} ${_t3PluralRu(n, 'команду', 'команды', 'команд')}`
            : `Ran ${n} ${n === 1 ? 'command' : 'commands'}`;
    }
    if (category === 'read') {
        return ru
            ? `Прочитал ${n} ${_t3PluralRu(n, 'файл', 'файла', 'файлов')}`
            : `Read ${n} ${n === 1 ? 'file' : 'files'}`;
    }
    if (category === 'edit') {
        return ru
            ? `Изменил ${n} ${_t3PluralRu(n, 'файл', 'файла', 'файлов')}`
            : `Changed ${n} ${n === 1 ? 'file' : 'files'}`;
    }
    if (category === 'search') {
        return ru
            ? `Поиск · ${n} ${_t3PluralRu(n, 'запрос', 'запроса', 'запросов')}`
            : `Ran ${n} ${n === 1 ? 'search' : 'searches'}`;
    }
    return items[0]?.title || (ru ? 'Шаг' : 'Step');
}

function _t3InsertionPoint(chat, anchor, options) {
    if (anchor) return anchor;
    if (options && options.live) return null;
    const liveSegment = typeof _firstLiveAcpSegment === 'function'
        ? _firstLiveAcpSegment(chat, options)
        : null;
    if (liveSegment) return liveSegment;
    if (typeof streamBubble !== 'undefined' && streamBubble && streamBubble.parentNode === chat) return streamBubble;
    return null;
}

function _t3NextMeaningfulSibling(node) {
    let cur = node ? (node.nextElementSibling || node.nextSibling || null) : null;
    while (cur && (cur.id === 'waiting-indicator' || (cur.hidden && cur.style && cur.style.display === 'none'))) {
        cur = cur.nextElementSibling || cur.nextSibling || null;
    }
    return cur;
}

function _t3PrevMeaningfulSibling(chat, insertionPoint) {
    let node = insertionPoint ? insertionPoint.previousElementSibling : chat.lastElementChild;
    while (node && (node.id === 'waiting-indicator' || (node.hidden && node.style.display === 'none'))) {
        node = node.previousElementSibling;
    }
    return node;
}

function _t3PruneDetached(group) {
    const state = group?._t3State;
    if (!state) return;
    if (!group.isConnected) return;
    state.items = state.items.filter(item => item.lazy || (item.node && item.node.isConnected));
}

function _t3UpdateGroupHeader(group) {
    // All staged groups get one header update just before the fragment is mounted.
    if (_historyRenderRoot) return;

    const state = group?._t3State;
    if (!state) return;
    _t3PruneDetached(group);
    const items = state.items;
    const count = items.length;
    group.dataset.t3StepCount = String(count);
    if (count === 0) {
        group.hidden = true;
        return;
    }
    group.hidden = false;

    const liveItems = items.filter(item => item.status === 'live');
    const isLive = !state.sealed && liveItems.length > 0;
    state.live = isLive;
    group.dataset.live = isLive ? '1' : '0';

    const dot = group._t3Dot;
    const labelEl = group._t3Label;
    const timeEl = group._t3Time;
    const ru = _t3IsRu();
    const stepsText = _t3FormatStepCount(count);

    if (dot) dot.hidden = !isLive;
    if (labelEl) {
        if (isLive) {
            const latestLive = liveItems[liveItems.length - 1];
            const detail = latestLive?.liveSummary || stepsText;
            const prefix = ru ? 'Работает…' : 'Working…';
            labelEl.textContent = detail && detail !== prefix ? `${prefix} · ${detail}` : `${prefix} · ${stepsText}`;
        } else {
            const durMs = (Number.isFinite(state.startTsMs) && Number.isFinite(state.endTsMs))
                ? Math.max(0, state.endTsMs - state.startTsMs)
                : 0;
            const durStr = _t3FormatDuration(durMs);
            if (durStr) {
                labelEl.textContent = ru
                    ? `Работал ${durStr} · ${stepsText}`
                    : `Worked for ${durStr} · ${stepsText}`;
            } else {
                labelEl.textContent = stepsText;
            }
        }
    }
    if (timeEl) {
        timeEl.textContent = _t3FormatTime(state.lastTs);
    }
}

function _t3AutoOpenThinkingCard(card) {
    if (!card || !card.classList?.contains('codex-thinking-card')) return;
    const body = card.querySelector('.codex-activity-body, .codex-live-thinking-body');
    const caret = card.querySelector('.codex-activity-caret');
    card.dataset.expanded = '1';
    if (body) body.style.display = 'block';
    if (caret) caret.textContent = '▼';
}

function _t3BuildStepRows(items) {
    const buckets = [];
    for (const item of items) {
        const last = buckets[buckets.length - 1];
        if (last && item.kind === 'tool' && last.kind === 'tool'
            && _T3_GROUPABLE_CATEGORIES.has(item.category) && last.category === item.category) {
            last.items.push(item);
        } else {
            buckets.push({
                key: item.key,
                kind: item.kind,
                category: item.category,
                items: [item],
            });
        }
    }
    return buckets;
}

function _t3RenderSteps(group) {
    const state = group?._t3State;
    if (!state || group.dataset.expanded !== '1') return;
    _t3PruneDetached(group);

    // Park all raw nodes safely in rawStore before rebuilding visible step rows so none detach.
    const rawStore = group._t3RawStore;
    for (const item of state.items) {
        if (item.node && item.node.parentNode !== rawStore) {
            rawStore.appendChild(item.node);
        }
    }

    const stepsEl = group._t3Steps;
    stepsEl.replaceChildren();
    const ru = _t3IsRu();
    const buckets = _t3BuildStepRows(state.items);

    for (const bucket of buckets) {
        const row = document.createElement('div');
        row.className = 't3-step-row';
        row.dataset.stepKey = bucket.key;
        row.dataset.stepKind = bucket.kind === 'thinking' ? 'thinking' : bucket.category;
        row.dataset.stepCount = String(bucket.items.length);
        const isOpen = state.openStepKeys.has(bucket.key);
        row.dataset.stepOpen = isOpen ? '1' : '0';

        const header = document.createElement('button');
        header.type = 'button';
        header.className = 't3-step-header';
        header.setAttribute('aria-expanded', String(isOpen));

        const iconSpan = document.createElement('span');
        iconSpan.className = 't3-step-icon';
        const svgKey = bucket.kind === 'thinking' ? 'thinking'
            : (_T3_SVGS[bucket.category] ? bucket.category : 'tool');
        iconSpan.innerHTML = _T3_SVGS[svgKey];

        const titleSpan = document.createElement('span');
        titleSpan.className = 't3-step-title';

        const previewSpan = document.createElement('span');
        previewSpan.className = 't3-step-preview';

        if (bucket.kind === 'thinking') {
            titleSpan.textContent = ru ? 'Размышления' : 'Thinking';
            previewSpan.textContent = bucket.items[0]?.preview || '';
        } else if (bucket.kind === 'turn_diff') {
            titleSpan.textContent = ru ? 'Изменения хода' : 'Turn diff';
        } else if (_T3_GROUPABLE_CATEGORIES.has(bucket.category)) {
            titleSpan.textContent = _t3FormatCategoryGroupLabel(bucket.category, bucket.items);
            if (bucket.items.length === 1 && bucket.items[0].preview) {
                previewSpan.textContent = bucket.items[0].preview;
            }
        } else {
            const first = bucket.items[0];
            titleSpan.textContent = first.title || (ru ? 'Инструмент' : 'Tool');
            previewSpan.textContent = first.preview || '';
        }

        const hasError = bucket.items.some(it => it.status === 'error');
        const hasLive = !state.sealed && bucket.items.some(it => it.status === 'live');
        const statusSpan = document.createElement('span');
        statusSpan.className = 't3-step-status' + (hasError ? ' is-error' : hasLive ? ' is-live' : '');
        statusSpan.textContent = hasError ? '✗' : hasLive ? '…' : '';

        const chevSpan = document.createElement('span');
        chevSpan.className = 't3-step-chevron';
        chevSpan.innerHTML = _T3_SVGS.chevron;

        if (previewSpan.textContent) {
            header.append(iconSpan, titleSpan, previewSpan, statusSpan, chevSpan);
        } else {
            const spacer = document.createElement('span');
            spacer.className = 't3-step-spacer';
            header.append(iconSpan, titleSpan, spacer, statusSpan, chevSpan);
        }

        const details = document.createElement('div');
        details.className = 't3-step-details';
        details.hidden = !isOpen;
        if (isOpen) {
            for (const it of bucket.items) {
                const node = it.node || _t3MaterializeItem(group, it);
                if (node) {
                    if (it.kind === 'thinking') _t3AutoOpenThinkingCard(node);
                    details.appendChild(node);
                }
            }
        }

        header.addEventListener('click', () => {
            const nextOpen = row.dataset.stepOpen !== '1';
            row.dataset.stepOpen = nextOpen ? '1' : '0';
            header.setAttribute('aria-expanded', String(nextOpen));
            details.hidden = !nextOpen;
            if (nextOpen) {
                state.openStepKeys.add(bucket.key);
                for (const it of bucket.items) {
                    const node = it.node || _t3MaterializeItem(group, it);
                    if (node) {
                        if (it.kind === 'thinking') _t3AutoOpenThinkingCard(node);
                        details.appendChild(node);
                    }
                }
            } else {
                state.openStepKeys.delete(bucket.key);
                for (const it of bucket.items) {
                    if (it.node) rawStore.appendChild(it.node);
                }
            }
            if (typeof _scheduleChatTimelineHeights === 'function') _scheduleChatTimelineHeights();
        });

        row.append(header, details);
        stepsEl.appendChild(row);
    }
}

function _t3ScheduleExpandedRender(group) {
    const state = group?._t3State;
    if (!state || group.dataset.expanded !== '1') return;
    if (state.renderScheduled) return;
    state.renderScheduled = true;
    const flush = () => {
        state.renderScheduled = false;
        if (group.isConnected && !group.closest?.('[inert]') && group.dataset.expanded === '1') _t3RenderSteps(group);
    };
    if (typeof queueMicrotask === 'function') queueMicrotask(flush);
    else setTimeout(flush, 0);
}

function _t3GetOrCreateGroup(chat, anchor, ts, options) {
    const insertionPoint = _t3InsertionPoint(chat, anchor, options);
    const prev = _t3PrevMeaningfulSibling(chat, insertionPoint);
    if (prev && prev.dataset.t3ActivityGroup === '1' && prev.dataset.t3Sealed !== '1') {
        return prev;
    }

    const group = document.createElement('div');
    group.className = 't3-activity-group';
    group.dataset.t3ActivityGroup = '1';
    group.dataset.expanded = '0';
    group.dataset.live = '0';

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 't3-activity-toggle';
    toggle.setAttribute('aria-expanded', 'false');

    const main = document.createElement('span');
    main.className = 't3-activity-main';

    const dot = document.createElement('span');
    dot.className = 't3-activity-live-dot';
    dot.hidden = true;

    const label = document.createElement('span');
    label.className = 't3-activity-label';

    const chevron = document.createElement('span');
    chevron.className = 't3-activity-chevron';
    chevron.innerHTML = _T3_SVGS.chevron;

    main.append(dot, label, chevron);

    const timeEl = document.createElement('span');
    timeEl.className = 't3-activity-time';

    toggle.append(main, timeEl);

    const body = document.createElement('div');
    body.className = 't3-activity-body';
    body.hidden = true;

    const steps = document.createElement('div');
    steps.className = 't3-activity-steps';

    const rawStore = document.createElement('div');
    rawStore.className = 't3-activity-raw-store';
    rawStore.hidden = true;

    body.append(steps, rawStore);
    group.append(toggle, body);

    group._t3Dot = dot;
    group._t3Label = label;
    group._t3Time = timeEl;
    group._t3Body = body;
    group._t3Steps = steps;
    group._t3RawStore = rawStore;
    group._t3State = {
        items: [],
        startTsMs: null,
        endTsMs: null,
        lastTs: ts || null,
        live: false,
        sealed: false,
        openStepKeys: new Set(),
        renderScheduled: false,
    };

    toggle.addEventListener('click', () => {
        const nextExpanded = group.dataset.expanded !== '1';
        group.dataset.expanded = nextExpanded ? '1' : '0';
        toggle.setAttribute('aria-expanded', String(nextExpanded));
        body.hidden = !nextExpanded;
        if (nextExpanded) {
            _t3RenderSteps(group);
        } else {
            for (const it of group._t3State.items) {
                if (it.node && it.node.parentNode !== rawStore) rawStore.appendChild(it.node);
            }
        }
        if (typeof _scheduleChatTimelineHeights === 'function') _scheduleChatTimelineHeights();
    });

    if (typeof _tagChatTimelineNode === 'function') _tagChatTimelineNode(group, 'tool', ts);
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const wasAtBottom = !replaying && !anchor && typeof _chatAtBottom === 'function' && _chatAtBottom(chat);
    const canFollow = wasAtBottom
        && (typeof _chatFollow === 'undefined' || _chatFollow)
        && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible());
    if (insertionPoint) chat.insertBefore(group, insertionPoint);
    else chat.appendChild(group);
    if (!replaying && !anchor && canFollow && !insertionPoint) chat.scrollTop = chat.scrollHeight;
    else if (!replaying && !anchor && !canFollow && typeof scrollAfterLoad !== 'undefined' && !scrollAfterLoad && typeof _markChatHasNewBelow === 'function') {
        _markChatHasNewBelow('tool');
    }
    return group;
}

function _t3SealPrecedingGroup(chat, anchor, ts, options) {
    if (!chat) return;
    const insertionPoint = _t3InsertionPoint(chat, anchor, options);
    const prev = _t3PrevMeaningfulSibling(chat, insertionPoint);
    if (!prev || prev.dataset.t3ActivityGroup !== '1') return;
    const state = prev._t3State;
    if (!state) return;
    state.sealed = true;
    prev.dataset.t3Sealed = '1';
    for (const it of state.items) {
        if (it.status === 'live') it.status = 'done';
    }
    const endMs = _t3ParseTs(ts, false);
    if (Number.isFinite(endMs) && Number.isFinite(state.startTsMs)) {
        const delta = endMs - state.startTsMs;
        if (delta > 0 && delta < 6 * 3600 * 1000 && (!Number.isFinite(state.endTsMs) || endMs > state.endTsMs)) {
            state.endTsMs = endMs;
        }
    }
    if (ts && !state.lastTs) state.lastTs = ts;
    _t3UpdateGroupHeader(prev);
    if (prev.dataset.expanded === '1') _t3ScheduleExpandedRender(prev);
}

// ── Quiet Collapsible Planned Server Restart Cluster ─────────────────────────
function _t3ClassifyRestartEntry(type, content, payload, openCluster) {
    const text = String(content || '').trim();
    if (!text) return null;
    const origin = payload && typeof payload.origin === 'string' ? payload.origin : '';
    const subtype = payload && payload.origin_detail && typeof payload.origin_detail.subtype === 'string'
        ? payload.origin_detail.subtype : '';

    // 1. Explicit restart triggers (start a cluster or join an open one).
    if (type === 'system' && (/рестарт:/i.test(text) || /Orchestra (?:server )?restart/i.test(text))) {
        return { role: 'trigger', kind: 'shutdown' };
    }
    if (type === 'status' && /stopped\s*\(server shutdown\)/i.test(text)) {
        return { role: 'trigger', kind: 'shutdown' };
    }
    if (
        type === 'user_message'
        && (
            (origin === 'system' && subtype === 'restart')
            || (origin === 'platform' && subtype === 'restart_wake')
            || /^\[system\]\s*Orchestra server restarted while your turn was running/i.test(text)
            || /^\[platform\]\s*Orchestra restart completed\./i.test(text)
        )
    ) {
        return { role: 'trigger', kind: 'resume_notice' };
    }

    // 2. Follow-up entries folded ONLY while inside an open restart cluster!
    if (!openCluster) return null;
    const st = openCluster._t3RestartState;
    if (type === 'tool_result' && st && !st.hasResumeNotice) {
        return { role: 'member', kind: 'late_tool_result' };
    }
    if (type === 'error') {
        if (/^turn FAILED:\s*interrupted\b/i.test(text)) {
            return { role: 'member', kind: 'interrupted' };
        }
        // Strictly transient post-restart ACP setup/transport glitches (NEVER quota/429/auth!).
        if (
            /^Antigravity ACP failure:\s*(?:ACP setup request timed out|ACP mux is unavailable|ACP request timed out before prompt submission|ACP session closed)/i.test(text)
            && !/quota|429|rate.?limit|auth|credential/i.test(text)
        ) {
            return { role: 'member', kind: 'transient_setup_error' };
        }
        if (st && st.hadTransientSetupError && /^turn FAILED:\s*protocol\b/i.test(text)) {
            return { role: 'member', kind: 'transient_protocol_fail' };
        }
        return null;
    }
    if (type === 'status') {
        if (/^turn ended\s*\(\s*interrupt\b/i.test(text)) {
            return { role: 'member', kind: 'turn_end_interrupt' };
        }
        if (/^prompt updated\b/i.test(text)) {
            return { role: 'member', kind: 'prompt_updated' };
        }
        if (/^context unknown\s*\(Antigravity did not report/i.test(text)) {
            return { role: 'member', kind: 'context_unknown' };
        }
        if (st && st.hadTransientSetupError && /^turn ended\s*\(\s*error,\s*0 turns\b/i.test(text)) {
            return { role: 'member', kind: 'transient_turn_end' };
        }
        return null;
    }
    return null;
}

function _t3UpdateRestartClusterHeader(cluster) {
    const st = cluster?._t3RestartState;
    if (!st || !cluster._t3Label) return;
    const ru = _t3IsRu();
    const resumed = st.resumed || st.hasResumeNotice;
    if (resumed) {
        cluster._t3Label.textContent = ru
            ? 'Перезапуск сервера · сессия восстановлена'
            : 'Server restart · session resumed';
    } else {
        cluster._t3Label.textContent = ru
            ? 'Перезапуск сервера'
            : 'Server restart';
    }
    if (cluster._t3Time) {
        cluster._t3Time.textContent = _t3FormatTime(st.lastTs || '');
    }
}

function _t3RenderRestartClusterBody(cluster) {
    const st = cluster?._t3RestartState;
    if (!st || !cluster._t3Body) return;
    cluster._t3Body.replaceChildren();
    for (const item of st.items) {
        const row = document.createElement('div');
        row.className = 't3-restart-item';
        const txt = document.createElement('span');
        txt.className = 't3-restart-item-text';
        txt.textContent = item.text;
        const tm = document.createElement('span');
        tm.className = 't3-restart-item-time';
        tm.textContent = _t3FormatTime(item.ts || '');
        row.append(txt, tm);
        cluster._t3Body.appendChild(row);
    }
}

function _t3CreateRestartCluster(chat, anchor, ts) {
    _t3SealPrecedingGroup(chat, anchor, ts);
    const cluster = document.createElement('div');
    cluster.className = 't3-restart-cluster';
    cluster.dataset.t3RestartCluster = '1';
    cluster.dataset.expanded = '0';
    cluster.dataset.t3Sealed = '0';

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 't3-restart-toggle';
    toggle.setAttribute('aria-expanded', 'false');

    const main = document.createElement('span');
    main.className = 't3-activity-main';

    const icon = document.createElement('span');
    icon.className = 't3-restart-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = '↻';

    const label = document.createElement('span');
    label.className = 't3-activity-label';

    const chevron = document.createElement('span');
    chevron.className = 't3-activity-chevron';
    chevron.innerHTML = _T3_SVGS.chevron;

    main.append(icon, label, chevron);

    const timeEl = document.createElement('span');
    timeEl.className = 't3-activity-time';

    toggle.append(main, timeEl);

    const body = document.createElement('div');
    body.className = 't3-restart-body';
    body.hidden = true;

    cluster.append(toggle, body);
    cluster._t3Label = label;
    cluster._t3Time = timeEl;
    cluster._t3Body = body;
    cluster._t3RestartState = {
        items: [],
        lastTs: ts || null,
        hasResumeNotice: false,
        hadTransientSetupError: false,
        resumed: false,
        sealed: false,
    };

    toggle.addEventListener('click', () => {
        const nextExpanded = cluster.dataset.expanded !== '1';
        cluster.dataset.expanded = nextExpanded ? '1' : '0';
        toggle.setAttribute('aria-expanded', String(nextExpanded));
        body.hidden = !nextExpanded;
        if (nextExpanded) _t3RenderRestartClusterBody(cluster);
        if (typeof _scheduleChatTimelineHeights === 'function') _scheduleChatTimelineHeights();
    });

    if (typeof _tagChatTimelineNode === 'function') _tagChatTimelineNode(cluster, 'status', ts);
    const insertionPoint = _t3InsertionPoint(chat, anchor);
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const wasAtBottom = replaying ? false : _chatAtBottom(chat);
    const canFollow = wasAtBottom
        && (typeof _chatFollow === 'undefined' || _chatFollow)
        && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible());
    if (insertionPoint) chat.insertBefore(cluster, insertionPoint);
    else chat.appendChild(cluster);
    if (!replaying && !anchor && canFollow && !insertionPoint) chat.scrollTop = chat.scrollHeight;
    else if (!replaying && !anchor && !canFollow && typeof scrollAfterLoad !== 'undefined' && !scrollAfterLoad && typeof _markChatHasNewBelow === 'function') {
        _markChatHasNewBelow('status');
    }
    return cluster;
}

function _t3SealRestartCluster(cluster, markResumed = false) {
    if (!cluster || cluster.dataset.t3RestartCluster !== '1') return;
    const st = cluster._t3RestartState;
    if (!st) return;
    st.sealed = true;
    if (markResumed) st.resumed = true;
    cluster.dataset.t3Sealed = '1';
    _t3UpdateRestartClusterHeader(cluster);
}

function _t3HandleRestartClusterEntry(chat, type, content, ts, anchor, payload) {
    if (!chat) return false;
    const insertionPoint = _t3InsertionPoint(chat, anchor);
    const prev = _t3PrevMeaningfulSibling(chat, insertionPoint);
    const openCluster = (prev && prev.dataset.t3RestartCluster === '1' && prev.dataset.t3Sealed !== '1')
        ? prev : null;

    const match = _t3ClassifyRestartEntry(type, content, payload, openCluster);
    if (!match) {
        // Late tool_result from a tool started before shutdown pairs into the preceding
        // activity group and must not split the active restart cluster.
        if (openCluster && type !== 'tool_result' && type !== 'tool_input_stream') {
            const markResumed = type !== 'error';
            _t3SealRestartCluster(openCluster, markResumed);
        }
        return false;
    }

    const cluster = openCluster || _t3CreateRestartCluster(chat, anchor, ts);
    _t3StampActivityLogId(cluster, payload?.id);
    const st = cluster._t3RestartState;
    st.items.push({ type, kind: match.kind, text: String(content || '').trim(), ts: ts || null });
    if (ts) st.lastTs = ts;
    if (match.kind === 'resume_notice') st.hasResumeNotice = true;
    if (match.kind === 'transient_setup_error') st.hadTransientSetupError = true;
    _t3UpdateRestartClusterHeader(cluster);
    if (cluster.dataset.expanded === '1') _t3RenderRestartClusterBody(cluster);
    _trimChatNodes(chat);
    return true;
}

function _t3AddStep(group, item) {
    const state = group?._t3State;
    if (!state || (!item?.node && !item?.lazy)) return;
    if (item.node) {
        group._t3RawStore.appendChild(item.node);
        item.node._t3Group = group;
        item.node._t3Item = item;
    }
    state.items.push(item);
    _t3StampActivityLogId(group, item.rawPayload?.id ?? item.node?.dataset.chatLogId);
    if (Number.isFinite(item.tsMs)) {
        if (!Number.isFinite(state.startTsMs) || item.tsMs < state.startTsMs) state.startTsMs = item.tsMs;
        if (!Number.isFinite(state.endTsMs) || item.tsMs > state.endTsMs) state.endTsMs = item.tsMs;
    }
    if (item.ts) state.lastTs = item.ts;
    _t3UpdateGroupHeader(group);
    if (group.dataset.expanded === '1') _t3ScheduleExpandedRender(group);
}

function _t3RemoveStepNode(node) {
    const group = node?._t3Group;
    const state = group?._t3State;
    if (!state) return;
    state.items = state.items.filter(it => it.node !== node);
    node._t3Group = null;
    node._t3Item = null;
    _t3UpdateGroupHeader(group);
    if (group.dataset.expanded === '1') _t3ScheduleExpandedRender(group);
}

function _t3NotifyToolResult(card, content, ts, isError = false) {
    const group = card?._t3Group;
    const item = card?._t3Item;
    if (!group || !item || !group._t3State) return;
    const state = group._t3State;
    item.status = isError ? 'error' : 'ok';
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const endMs = _t3ParseTs(ts, !replaying);
    if (Number.isFinite(endMs)) {
        if (!Number.isFinite(state.startTsMs)) state.startTsMs = endMs;
        if (!Number.isFinite(state.endTsMs) || endMs > state.endTsMs) state.endTsMs = endMs;
    }
    if (ts) state.lastTs = ts;
    _t3UpdateGroupHeader(group);
    if (group.dataset.expanded === '1') _t3ScheduleExpandedRender(group);
}

// ── Compact Collapsible Inter-Agent Rows (NEVER collapsed into noise group!) ──
function _t3CreateInterAgentToggle(div, {direction, peer, tagText = '', badges = [], preview = '', statusText = '', ts = '', titleAttr = '', onFirstExpand = null}) {
    div.dataset.expanded = '0';
    const header = document.createElement('button');
    header.type = 'button';
    header.className = 't3-ia-header flex items-center';
    header.setAttribute('aria-expanded', 'false');
    if (titleAttr) header.title = titleAttr;

    const dirSpan = document.createElement('span');
    dirSpan.className = 't3-ia-dir';
    dirSpan.innerHTML = direction === 'in' ? _T3_SVGS.arrowIn : _T3_SVGS.arrowOut;
    if (tagText) {
        const tag = document.createElement('span');
        tag.className = 't3-ia-dir-tag';
        tag.textContent = tagText;
        dirSpan.appendChild(tag);
    }

    const peerSpan = document.createElement('span');
    peerSpan.className = 't3-ia-peer' + (direction === 'spawn' ? ' codex-tool-title' : '');
    peerSpan.textContent = peer;

    header.append(dirSpan, peerSpan);
    for (const b of badges) {
        if (b) header.appendChild(b);
    }

    const sep = document.createElement('span');
    sep.className = 't3-ia-sep';
    sep.textContent = '·';

    const previewSpan = document.createElement('span');
    previewSpan.className = 't3-ia-preview';
    previewSpan.textContent = preview;
    if (preview) header.append(sep, previewSpan);
    else {
        const spacer = document.createElement('span');
        spacer.className = 't3-step-spacer';
        header.appendChild(spacer);
    }

    const meta = document.createElement('span');
    meta.className = 't3-ia-meta';

    const statusSpan = document.createElement('span');
    statusSpan.className = 't3-ia-status compact-result' + (direction === 'spawn' ? ' codex-tool-state' : '');
    statusSpan.textContent = statusText;

    const timeSpan = document.createElement('span');
    timeSpan.className = 't3-ia-time';
    timeSpan.textContent = _t3FormatTime(ts);

    const chevSpan = document.createElement('span');
    chevSpan.className = 't3-ia-chevron';
    chevSpan.innerHTML = _T3_SVGS.chevron;

    meta.append(statusSpan, timeSpan, chevSpan);
    header.appendChild(meta);

    const body = document.createElement('div');
    body.className = 't3-ia-body';
    body.hidden = true;

    let materialized = !onFirstExpand;
    header.addEventListener('click', () => {
        const nextExpanded = div.dataset.expanded !== '1';
        if (nextExpanded && !materialized) {
            materialized = true;
            onFirstExpand(body);
        }
        div.dataset.expanded = nextExpanded ? '1' : '0';
        header.setAttribute('aria-expanded', String(nextExpanded));
        body.hidden = !nextExpanded;
        if (typeof _scheduleChatTimelineHeights === 'function') _scheduleChatTimelineHeights();
    });

    div.append(header, body);
    return {header, body, peerSpan, previewSpan, statusSpan, timeSpan};
}

function _applyPendingIaResult(div, body) {
    const resEl = body.querySelector('.t3-ia-result');
    const pending = div._t3PendingIaResult;
    if (resEl && pending) {
        resEl.textContent = pending.text;
        resEl.className = 't3-ia-result' + (pending.isError ? ' is-error' : '');
        resEl.hidden = false;
    }
}

function _renderIncomingInterAgentRow(div, {origin, senders, originLabel, agentText, ts}) {
    const senderColor = typeof _senderColor === 'function' ? _senderColor(senders[0]) : '#38bdf8';
    const peerLabel = senders.join(', ');
    div.className = 't3-inter-agent t3-ia-in';
    div.dataset.from = peerLabel;
    div.dataset.origin = origin;
    div.dataset.chatInterAgent = 'in';
    div.style.setProperty('--ia-accent', senderColor);

    const preview = _t3SingleLinePreview(agentText, 120);
    const fullMeta = `${originLabel}: ${peerLabel} → ${selectedAgent || ''}`;
    _t3CreateInterAgentToggle(div, {
        direction: 'in',
        peer: peerLabel,
        preview,
        ts,
        titleAttr: fullMeta,
        onFirstExpand: (body) => {
            const label = document.createElement('div');
            label.className = 't3-ia-body-meta chat-from-label';
            label.style.color = senderColor;
            label.textContent = fullMeta;
            body.appendChild(label);

            const md = document.createElement('div');
            md.className = 'markdown-body';
            md.innerHTML = renderRichMarkdown(agentText);
            body.appendChild(md);
            renderImages(md, agentText);
            addCopyBtn(body, agentText);
        },
    });
}

function _renderOutgoingSendMessageRow(content, payload, ts, meta) {
    const div = document.createElement('div');
    div.className = 't3-inter-agent t3-ia-out chat-tool';
    div.dataset.lastTool = '1';
    div.dataset.toolContent = content;
    div.dataset.toolRawName = meta.rawName;
    div.dataset.toolRaw = meta.rawName;
    div.dataset.chatInterAgent = 'out';
    if (payload?.tool_use_id) div.dataset.toolUseId = payload.tool_use_id;
    const d = meta.parsed || {};
    if (d._codex_item_id && !div.dataset.toolUseId) div.dataset.toolUseId = d._codex_item_id;

    const to = d.to || '?';
    const msg = typeof d.message === 'string' ? d.message : '';
    const preview = _t3SingleLinePreview(msg || meta.summary || '', 120);

    _t3CreateInterAgentToggle(div, {
        direction: 'out',
        peer: to,
        preview,
        ts,
        titleAttr: `→ ${to}`,
        onFirstExpand: (body) => {
            const md = document.createElement('div');
            md.className = 'markdown-body';
            md.innerHTML = msg ? renderRichMarkdown(msg) : DOMPurify.sanitize(meta.summary || '');
            body.appendChild(md);
            if (msg) addCopyBtn(body, msg);

            const resEl = document.createElement('div');
            resEl.className = 't3-ia-result';
            resEl.hidden = true;
            body.appendChild(resEl);
            _applyPendingIaResult(div, body);

            _appendFullToolArguments(body, meta.rawName, d);
        },
    });
    return div;
}

function _renderOutgoingSpawnWorkerRow(content, payload, ts, meta) {
    const div = document.createElement('div');
    div.className = 't3-inter-agent t3-ia-spawn chat-tool codex-tool-card';
    div.dataset.lastTool = '1';
    div.dataset.isSpawnWorker = '1';
    div.dataset.toolContent = content;
    div.dataset.toolRawName = meta.rawName;
    div.dataset.toolRaw = meta.rawName;
    div.dataset.chatInterAgent = 'spawn';
    if (payload?.tool_use_id) div.dataset.toolUseId = payload.tool_use_id;
    const d = meta.parsed || {};
    if (d._codex_item_id && !div.dataset.toolUseId) div.dataset.toolUseId = d._codex_item_id;

    const workerName = d.name || '?';
    const task = typeof d.task === 'string' ? d.task : '';
    const desc = typeof d.description === 'string' ? d.description : '';
    const model = d.model || '';
    const role = d.role || '';
    const repoPath = d.repo_path || '';
    const sysPrompt = d.system_prompt || '';
    div.dataset.workerName = workerName;

    const badges = [];
    if (model && typeof modelBadge === 'function' && typeof _modelLabel === 'function') {
        const badge = modelBadge(model, {label: _modelLabel(model), pill: true});
        badges.push(badge);
    }
    if (role && role !== 'worker') {
        const roleBadge = document.createElement('span');
        roleBadge.className = 'ds-chip';
        roleBadge.textContent = role;
        badges.push(roleBadge);
    }

    const preview = _t3SingleLinePreview(task || desc || meta.summary || '', 110);
    _t3CreateInterAgentToggle(div, {
        direction: 'spawn',
        tagText: 'spawn',
        peer: T('Spawning {name}', {name: workerName}),
        badges,
        preview,
        ts,
        titleAttr: `spawn ${workerName}`,
        onFirstExpand: (body) => {
            if (task) {
                const taskEl = document.createElement('div');
                taskEl.className = 'markdown-body';
                taskEl.innerHTML = renderRichMarkdown(task);
                body.appendChild(taskEl);
            }
            if (repoPath) {
                const pathEl = document.createElement('div');
                pathEl.className = 't3-ia-body-meta';
                pathEl.textContent = repoPath;
                body.appendChild(pathEl);
            }
            if (sysPrompt) {
                const details = document.createElement('details');
                details.className = 'mt-2 text-xs';
                const sum = document.createElement('summary');
                sum.className = 'cursor-pointer';
                sum.style.color = 'var(--ink-dim)';
                sum.textContent = T('System prompt');
                const pre = document.createElement('pre');
                pre.style.cssText = 'margin-top:4px;padding:6px 8px;background:#0d1117;border:1px solid var(--border-soft);border-radius:6px;font-size:11px;white-space:pre-wrap;word-break:break-word;color:var(--ink-muted);max-height:200px;overflow-y:auto';
                pre.textContent = sysPrompt;
                details.append(sum, pre);
                body.appendChild(details);
            }

            const resEl = document.createElement('div');
            resEl.className = 't3-ia-result';
            resEl.hidden = true;
            body.appendChild(resEl);
            _applyPendingIaResult(div, body);
        },
    });

    return div;
}

function _findInterAgentToolForResult(chat, payload, anchor) {
    const toolUseId = payload?.tool_use_id;
    const sel = '[data-chat-inter-agent="out"], [data-chat-inter-agent="spawn"]';
    if (!toolUseId) {
        const candidates = _nodesBefore(chat, '[data-chat-inter-agent][data-last-tool]', anchor);
        return candidates.length === 1 ? candidates[0] : null;
    }
    const idSelector = `[data-tool-use-id="${CSS.escape(String(toolUseId))}"]`;
    const exact = chat.querySelector(idSelector + '[data-chat-inter-agent]');
    if (exact) return exact;
    const identity = _acpCallIdentity(toolUseId);
    if (!identity) return null;
    const matches = [...chat.querySelectorAll(sel)]
        .filter(node => _sameAcpCall(identity, _acpCallIdentity(node.dataset.toolUseId)));
    return matches.length === 1 ? matches[0] : null;
}

function _handleInterAgentToolResult(chat, content, ts, payload, anchor) {
    const card = _findInterAgentToolForResult(chat, payload, anchor);
    if (!card) return false;
    liveStopToolClock(card);
    delete card.dataset.lastTool;
    card.dataset.resultContent = content;
    const toolErrorMatch = content.match(/<tool_use_error>([\s\S]*?)<\/tool_use_error>/);
    const isError = Boolean(toolErrorMatch) || payload?.tool_is_error === true || payload?.tool_is_error === 1;
    card.dataset.resultIsError = isError ? '1' : '0';

    const statusSpan = card.querySelector('.t3-ia-status');
    const timeSpan = card.querySelector('.t3-ia-time');
    const resEl = card.querySelector('.t3-ia-result');
    const clean = String(content || '').replace(/^\{?"?result"?:\s*"?|"?\}?$/g, '').replace(/\\n/g, '\n').trim();
    const isPlaceholder = typeof isAcpToolPlaceholderResult === 'function'
        && isAcpToolPlaceholderResult(content, card.dataset.toolRawName || '');

    if (card.dataset.chatInterAgent === 'spawn') {
        const titleEl = card.querySelector('.codex-tool-title');
        if (titleEl && !isError) {
            titleEl.textContent = T('{name} spawned', {name: card.dataset.workerName || T('Worker')});
        }
        if (statusSpan) {
            statusSpan.textContent = isError ? T('failed') : T('done');
            statusSpan.className = 't3-ia-status codex-tool-state compact-result ' + (isError ? 'is-error' : 'is-ok');
        }
    } else {
        if (statusSpan) {
            statusSpan.textContent = isError ? '✗' : '✓';
            statusSpan.className = 't3-ia-status compact-result ' + (isError ? 'is-error' : 'is-ok');
        }
    }
    if (timeSpan && ts && !timeSpan.textContent) {
        timeSpan.textContent = _t3FormatTime(ts);
    }
    if (clean && !isPlaceholder) {
        const resultText = toolErrorMatch ? toolErrorMatch[1].trim() : clean;
        card._t3PendingIaResult = {text: resultText, isError};
        if (resEl) {
            resEl.textContent = resultText;
            resEl.className = 't3-ia-result' + (isError ? ' is-error' : '');
            resEl.hidden = false;
        }
    }
    return true;
}

let _acpSegments = new Map();
function _acpSegmentOrder(id) {
    if (typeof id !== 'string' || !id) return null;
    const match = /^acp:[^:]+:[^:]+:(?:[^:]+:)?(\d+)$/.exec(id)
        || /^rt:acp:[^:]+:(\d+)(?::\d+)?$/.exec(id);
    if (!match) return null;
    const order = Number(match[1]);
    return Number.isSafeInteger(order) ? order : null;
}
function _acpSegmentScope(id) {
    if (typeof id !== 'string' || !id) return null;
    const match = /^(acp:[^:]+:[^:]+):/.exec(id) || /^(rt:acp:[^:]+):/.exec(id);
    return match ? match[1] : null;
}
function _acpSegmentPrecedesLive(liveNode, segmentId) {
    if (!liveNode) return false;
    const newOrder = _acpSegmentOrder(segmentId);
    if (newOrder === null) return true;
    const liveId = liveNode.dataset ? (liveNode.dataset.segmentId || '') : '';
    const liveOrder = _acpSegmentOrder(liveId);
    if (liveOrder === null) return true;
    const newScope = _acpSegmentScope(segmentId);
    const liveScope = _acpSegmentScope(liveId);
    if (newScope && liveScope && newScope !== liveScope) return false;
    return newOrder < liveOrder;
}
function _runtimeTextFollows(activeId, nextId) {
    // SSE can deliver a new turn's partial before the previous turn's logs.
    // Only compare step and sequence numbers within a known shared turn.
    const scope = _acpSegmentScope(activeId);
    if (!scope || scope !== _acpSegmentScope(nextId)) return false;
    const activeStep = _acpSegmentOrder(activeId);
    const nextStep = _acpSegmentOrder(nextId);
    if (activeStep === null || nextStep === null) return false;
    if (nextStep !== activeStep) return nextStep > activeStep;
    return Number(nextId.split(':')[4] || 0) > Number(activeId.split(':')[4] || 0);
}
function _hasStreamBubbleContent() {
    if (typeof streamBubble === 'undefined' || !streamBubble || !streamBubble.isConnected) return false;
    if ((typeof streamContent === 'string' && streamContent.trim())
        || (typeof streamPending === 'string' && streamPending.trim())) {
        return true;
    }
    return Boolean(streamBubble.textContent && streamBubble.textContent.trim());
}
function _sealPrecedingLiveAcpSegments(chat, excludeId, options) {
    if (!chat) return;
    const strictOrderOnly = Boolean(options && options.strictOrderOnly);
    const exclude = excludeId ? String(excludeId) : '';
    const newOrder = exclude ? _acpSegmentOrder(exclude) : null;
    const newScope = exclude ? _acpSegmentScope(exclude) : null;
    if (strictOrderOnly && newOrder === null) return;
    for (const node of chat.children) {
        if (!node.dataset || node.dataset.acpSegmentLive !== '1') continue;
        const liveId = node.dataset.segmentId || '';
        if (exclude && liveId === exclude) continue;
        const liveOrder = liveId ? _acpSegmentOrder(liveId) : null;
        const liveScope = liveId ? _acpSegmentScope(liveId) : null;
        if (strictOrderOnly) {
            if (liveOrder === null || !newScope || !liveScope || newScope !== liveScope || !(liveOrder < newOrder)) {
                continue;
            }
        } else if (newOrder !== null && liveOrder !== null && newScope && liveScope && newScope === liveScope && liveOrder > newOrder) {
            continue;
        }
        node.dataset.acpSegmentLive = '0';
        node.classList.remove('streaming');
    }
}
function _firstLiveAcpSegment(chat, options) {
    if (!chat) return null;
    if (options && options.live) return null;
    const segmentId = options && options.segmentId ? String(options.segmentId) : '';
    for (const node of chat.children) {
        if (node.dataset && node.dataset.acpSegmentLive === '1') {
            if (!segmentId || _acpSegmentPrecedesLive(node, segmentId)) return node;
        }
    }
    return null;
}
function _renderAcpSegment(type, content, ts, anchor, payload) {
    const id = String(payload?.item_id || payload?.event_id || '');
    const sealedRuntime = id.startsWith('rt:acp:') && _acpSegments.has(id)
        && (type === 'text' || type === 'stream');
    if (!id.startsWith('acp:') && !sealedRuntime) return false;
    if (!['stream','text','thinking_stream','thinking'].includes(type)) return false;
    const isThought = type === 'thinking' || type === 'thinking_stream';
    if (HIDE_THINKING && isThought) return true;
    const chat = _chatRoot();
    const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    const follow = !replaying
        && (typeof _chatFollow === 'undefined' || _chatFollow)
        && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible())
        && typeof _chatAtBottom === 'function' && _chatAtBottom(chat);
    const live = type === 'stream' || type === 'thinking_stream';
    let segment = _acpSegments.get(id);
    if (segment && (!segment.node.isConnected || (typeof chat.contains === 'function' && !chat.contains(segment.node)))) {
        _acpSegments.delete(id);
        segment = null;
    }
    if (!segment) {
        const existing = chat.querySelector(`[data-segment-id="${CSS.escape(id)}"]`);
        if (existing) {
            segment = {node:existing, content:'', final:existing.dataset.acpSegmentLive === '0'};
            _acpSegments.set(id, segment);
        }
    }
    if (segment?.final && live) return true; // stale reconnect partial after its durable row
    const nextContent = live && segment && !payload?.replace ? segment.content + content : content;
    if (isThought && !String(nextContent || '').trim()) {
        if (!live && segment) {
            _t3RemoveStepNode(segment.node);
            segment.node.remove();
            _acpSegments.delete(id);
        }
        return true;
    }
    if (!isThought && segment) {
        const segAnchor = segment.node.parentNode === chat ? segment.node : anchor;
        _t3SealPrecedingGroup(chat, segAnchor, ts);
    }
    if (!segment) {
        const node = document.createElement('div');
        node.dataset.segmentId = id;
        if (isThought) {
            if (!anchor) _sealPrecedingLiveAcpSegments(chat, id, { strictOrderOnly: !live });
            node.dataset.expanded = '0';
            node.className = 'codex-activity-card codex-thinking-card' + (live ? ' codex-thinking-live' : '');
            segment = {node, content:'', final:false}; _acpSegments.set(id, segment);
            const group = _t3GetOrCreateGroup(chat, anchor, ts, { live, segmentId: id });
            const replaying = typeof _replayingHistory !== 'undefined' && _replayingHistory;
            _t3AddStep(group, {
                key: `acp-thought:${id}`,
                kind: 'thinking',
                category: 'thinking',
                rawName: 'thinking',
                title: _t3IsRu() ? 'Размышления' : 'Thinking',
                preview: _reasoningPreview(nextContent),
                liveSummary: _t3IsRu() ? 'размышляет' : 'thinking',
                status: live && !replaying ? 'live' : 'done',
                node,
                tsMs: _t3ParseTs(ts, !replaying),
                ts,
            });
        } else {
            const before = anchor || (!live ? _firstLiveAcpSegment(chat, { live: false, segmentId: id }) : null);
            if (!anchor) _sealPrecedingLiveAcpSegments(chat, id, { strictOrderOnly: !live });
            _t3SealPrecedingGroup(chat, before, ts, { live, segmentId: id });
            node.className = 'px-3 py-2 rounded-lg text-sm break-words chat-bot markdown-body';
            segment = {node, content:'', final:false}; _acpSegments.set(id, segment);
            if (before) chat.insertBefore(node, before); else chat.appendChild(node);
        }
    }
    segment.content = nextContent;
    const supersededByFollowing = !isThought && live && Boolean(
        segment.node.parentNode === chat
        && typeof _t3NextMeaningfulSibling === 'function'
        && _t3NextMeaningfulSibling(segment.node)
    );
    const effectiveLive = live && !supersededByFollowing;
    segment.node.dataset.acpSegmentLive = effectiveLive ? '1' : '0';
    let prose;
    if (isThought) {
        _syncThinkingCard(segment.node, segment.content, live ? T('◇ Reasoning live') : T('◇ Reasoning'), {live});
        segment.node.classList.toggle('streaming', live);
        if (segment.node._t3Item && segment.node._t3Group) {
            segment.node._t3Item.preview = _reasoningPreview(segment.content);
            segment.node._t3Item.status = live ? 'live' : 'done';
            _t3UpdateGroupHeader(segment.node._t3Group);
            if (segment.node._t3Group.dataset.expanded === '1') _t3ScheduleExpandedRender(segment.node._t3Group);
        }
    } else {
        segment.node.classList.toggle('streaming', effectiveLive);
        prose = _setAssistantMarkdown(segment.node, segment.content, live, Boolean(payload?.trunc));
    }
    if (!isThought && typeof _tagChatTimelineNode === 'function') _tagChatTimelineNode(segment.node, type, ts);
    if (!live) {
        segment.final = true;
        _stampChatLogNode(segment.node, payload);
        if (segment.node._t3Group) _t3StampActivityLogId(segment.node._t3Group, payload?.id);
        addTimestamp(segment.node, ts);
        if (type === 'text') {
            addCopyBtn(segment.node, segment.content);
            if (sealedRuntime) {
                renderImages(segment.node, prose);
                if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
                if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
            }
            if (payload?.trunc) _attachTruncNotice(segment.node, payload, type, ts, segment);
        }
        if (typeof _scheduleChatReadCapture === 'function') _scheduleChatReadCapture();
    }
    if (follow) {
        chat.scrollTop = chat.scrollHeight;
    } else if (!replaying && !anchor && !isThought && typeof scrollAfterLoad !== 'undefined' && !scrollAfterLoad) {
        if (typeof _markChatHasNewBelow === 'function') _markChatHasNewBelow();
        else if (typeof _syncChatJumpButton === 'function') _syncChatJumpButton();
    } else if (!live && !isThought && typeof _syncChatJumpButton === 'function') {
        _syncChatJumpButton();
    }
    // Keep only connected recent entries; completed DOM nodes remain in the journal view.
    if (_acpSegments.size > 512) {
        for (const [key, value] of _acpSegments) {
            if (value.final || !value.node.isConnected) _acpSegments.delete(key);
            if (_acpSegments.size <= 256) break;
        }
    }
    return true;
}

function renderNativeRequestCard(content) {
    const request = JSON.parse(content);
    const card = document.createElement('div');
    card.className = 'native-request-card';
    card.dataset.nativeRequestId = request.id;
    const heading = document.createElement('strong');heading.className='native-request-heading';
    heading.textContent = request.kind === 'question' ? 'Вопрос агента' : 'Подтверждение действия';
    const body = document.createElement('pre'); body.textContent = request.title + (Object.keys(request.details || {}).length ? '\n'+JSON.stringify(request.details,null,2) : '');
    const header=document.createElement('div');header.className='native-request-header';header.appendChild(heading);card.append(header, body);
    const state = document.createElement('span');state.className='native-request-status';state.textContent = request.state;header.appendChild(state);
    const actions=document.createElement('div');actions.className='native-request-actions';card.appendChild(actions);
    async function answer(option, cancel=false) {
        const buttons = [...card.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);
        try {
            const csrf = await api('/api/native-requests/csrf');
            const response = await api('/api/native-requests/'+encodeURIComponent(request.id)+'/respond', {
                method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf.token},
                body:JSON.stringify({owner_id:request.owner_id,binding:request.binding,option_id:option,cancel})});
            state.textContent = response.state || 'responding';
        } catch(error) {state.textContent = String(error);buttons.forEach(b=>b.disabled=false);}
    }
    for (const option of request.options) {
        const button=document.createElement('button');button.className='btn btn-sm';button.textContent=option.name+(option.warning ? " · "+option.warning : "");
        button.disabled=request.state!=='pending';button.onclick=()=>answer(option.optionId);actions.appendChild(button);
    }
    const cancel=document.createElement('button');cancel.className='btn btn-sm';cancel.textContent='Отмена';
    cancel.disabled=request.state!=='pending';cancel.onclick=()=>answer(null,true);actions.appendChild(cancel);
    // Revalidate on reconnect: old DB cards must never masquerade as live approvals.
    fetch('/api/native-requests?owner_id='+encodeURIComponent(request.owner_id),{credentials:'same-origin'})
      .then(r=>r.ok?r.json():[]).then(rows=>{if(!rows.some(r=>r.id===request.id)){card.querySelectorAll('button').forEach(b=>b.disabled=true);state.textContent='Запрос закрыт или устарел';}}).catch(()=>{});
    return card;
}

function _isChatImageContent(content) {
    return content.includes("'type': 'image'") || content.includes('"type": "image"') || content.includes('"type":"image"') || /['"]?data['"]?\s*[:=]\s*['"][A-Za-z0-9+/=\s]{500,}['"]/.test(content);
}

function _isPostCompactReminder(type, content) {
    return type === 'status' && content === 'Post-compact reminder: re-read AGENTS.md and STATE.md';
}

function addChatEntry(type, content, ts, anchor, payload) {
    const _logId = payload && payload.id;
    if (_logId != null && _renderedLogIds.has(_logId)) return;
    if (_logId != null) _renderedLogIds.add(_logId);
    if (type === 'cache_bust_detected') return; // Log only, before any stream or timeline changes.
    if (_isPostCompactReminder(type, content)) {
        const chat = _chatRoot();
        const marker = document.createElement('div');
        marker.className = 'chat-post-compact-reminder';
        marker.textContent = T('Post-compact reminder · re-read AGENTS.md and STATE.md');
        // Keep the marker in the chat without registering a timeline or read position.
        chat.insertBefore(marker, anchor || null);
        return;
    }
    if (HIDE_THINKING && (type === 'thinking' || type === 'thinking_stream')) return;
    if (type === 'thinking' && !String(content || '').trim()) return;
    if (_renderAcpSegment(type, content, ts, anchor, payload)) return;
    if (type === 'tool_update') { _updateAcpToolInput(content, payload); return; }
    if (type === 'native_request_closed') {
        const value=JSON.parse(content);const card=[..._chatRoot().querySelectorAll('[data-native-request-id]')].find(x=>x.dataset.nativeRequestId===value.id);
        if(card){card.querySelectorAll('button').forEach(x=>x.disabled=true);const state=card.querySelector('span');if(state)state.textContent=value.state;}
        return;
    }
    if (type === 'native_request') {
        const chat=_chatRoot();const card=renderNativeRequestCard(content);
        if(anchor)chat.insertBefore(card,anchor);else chat.appendChild(card);
        return card;
    }

    if (type === 'provider_limit') return; // Runtime telemetry; the status/error row carries the user notice.
    if (type === 'done_gate_verdict') return; // V-614 (removed 30.09): old rows stay in logs, never render them.
    if (type === 'error' && /^compact attempt \d+\/\d+ failed:/.test(content || '')) return;
    // Live sub-agent output → nest inside the sub-agent accordion, not the main flow
    if ((type === 'subagent_stream' || type === 'subagent_event') && payload && payload.subagent_id) {
        appendSubagentLog(payload.subagent_id, payload.event_type || 'stream', content, payload);
        return;
    }
    if (type !== 'user_message' && type !== 'stream') removeWaitingIndicator();
    const chat = _chatRoot();
    const replayingHistory = typeof _replayingHistory !== 'undefined' && _replayingHistory;
    let _insertedBeforeStream = false;
    const _insert = (el, insertOptions) => {
        _tagChatTimelineNode(el, type, ts);
        _stampChatLogNode(el, payload);
        if (payload && payload.trunc && type !== 'compact_event') _attachTruncNotice(el, payload, type, ts);
        if (anchor) return chat.insertBefore(el, anchor);
        const wasAtBottom = replayingHistory ? false : _chatAtBottom(chat);
        const canFollow = wasAtBottom
            && (typeof _chatFollow === 'undefined' || _chatFollow)
            && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible());
        let inserted;
        const liveInsert = Boolean(insertOptions && insertOptions.live);
        const liveSegment = liveInsert ? null : _firstLiveAcpSegment(chat, insertOptions);
        const beforeNode = liveInsert
            ? null
            : (liveSegment || (streamBubble && streamBubble.parentNode === chat ? streamBubble : null));
        if (beforeNode) {
            _insertedBeforeStream = true;
            inserted = chat.insertBefore(el, beforeNode);
        } else {
            inserted = chat.appendChild(el);
        }
        if (!replayingHistory && !scrollAfterLoad && !canFollow) _markChatHasNewBelow(type);
        return inserted;
    };
    const _insertAndFollow = (el, afterInsert, insertOptions) => {
        const wasAtBottom = replayingHistory
            ? false
            : ((type === 'user_message')
                ? _chatIsCurrentlyAtBottom(chat)
                : _chatAtBottom(chat));
        const canFollow = wasAtBottom
            && (typeof _chatFollow === 'undefined' || _chatFollow)
            && (typeof _chatIsDocumentVisible !== 'function' || _chatIsDocumentVisible());
        const inserted = _insert(el, insertOptions);
        if (afterInsert) afterInsert(inserted);
        if (!replayingHistory && !anchor && !_insertedBeforeStream && canFollow) {
            chat.scrollTop = chat.scrollHeight;
            if (typeof _scheduleChatReadCapture === 'function') _scheduleChatReadCapture();
        }
        // Status rows and cards return without a trim of their own.
        if (!anchor && typeof _trimChatNodes === 'function') _trimChatNodes(chat);
        return inserted;
    };

    if (_renderCompactEvent(type, content, ts, anchor, _insertAndFollow, payload, chat)) return;

    if (!_t3BypassCollapse && _t3HandleRestartClusterEntry(chat, type, content, ts, anchor, payload)) return;

    // Heuristic: detect base64 image payloads from tool results (e.g. screenshot tools)
    // A JSON example or chart can itself contain an image descriptor.
    // Do not swallow a fenced answer (or an individual delta in that answer).
    let _isBase64Image = _isChatImageContent(content);
    if (_isBase64Image && (type === 'text' || type === 'assistant' || type === 'stream')) {
        const answer = type === 'stream' ? streamContent + streamPending + content : content;
        if (/^ {0,3}(?:```|~~~)/m.test(answer)) _isBase64Image = false;
    }

    if (type === 'tool_input_stream') {
        removeWaitingIndicator();
        const rawToolName = payload?.tool_name || payload?.short_name || '';
        const cat = _t3ClassifyTool(rawToolName);
        if (!replayingHistory && !anchor) _sealPrecedingLiveAcpSegments(chat, '');
        const liveOpts = { live: !replayingHistory };
        if (!_t3BypassCollapse && _t3IsNoiseCategory(cat)) {
            const group = _t3GetOrCreateGroup(chat, anchor, ts, liveOpts);
            const liveInsert = (el) => {
                const ru = _t3IsRu();
                const shortName = typeof toolShortName === 'function' ? T(toolShortName(rawToolName)) : (rawToolName || 'tool');
                _t3AddStep(group, {
                    key: `live-input:${payload?.tool_use_id || ++_t3StepSeq}`,
                    kind: 'tool_input',
                    category: cat,
                    rawName: canonicalToolName(rawToolName),
                    title: shortName,
                    preview: '',
                    liveSummary: ru ? `вызывает ${shortName}` : `calling ${shortName}`,
                    status: 'live',
                    node: el,
                    tsMs: _t3ParseTs(ts, true),
                    ts,
                });
                return el;
            };
            liveRenderToolInput(payload || {}, content, liveInsert);
            return;
        }
        liveRenderToolInput(payload || {}, content, el => _insert(el, liveOpts));
        return;
    }

    if (type === 'tool_stream' && payload && payload.subagent_id) {
        liveRouteTaskOutput(payload, content);
        return;
    }

    if (type === 'thinking_stream') {
        const activity = (payload && payload.activity) || 'reasoning';
        const part = (payload && payload.thinking_part) || '';
        const itemId = (payload && payload.item_id) || '';
        const baseItemId = itemId.replace(/:(summary|raw|plan)$/, '');
        const key = `${activity}:${part}:${itemId}`;
        const collapsible = activity !== 'waiting';
        let liveCard = _codexLiveThoughts.get(key);
        if (!liveCard || !liveCard.isConnected) {
            liveCard = document.createElement('div');
            liveCard.className = 'codex-activity-card codex-thinking-card codex-thinking-live';
            liveCard.dataset.activity = activity;
            if (part) liveCard.dataset.thinkingPart = part;
            if (baseItemId) liveCard.dataset.baseItemId = baseItemId;
            liveCard.dataset.expanded = collapsible ? '0' : '1';
            const baseLabel = activity === 'plan'
                ? T('▦ Planning live')
                : activity === 'waiting'
                    ? T('⌁ Codex still working')
                    : (part === 'summary' ? T('◇ Reasoning summary') : T('◇ Reasoning live'));
            if (collapsible) {
                const header = document.createElement('button');
                header.className = 'codex-activity-header';
                const caret = document.createElement('span');
                caret.className = 'codex-activity-caret';
                caret.textContent = '▶';
                const titleEl = document.createElement('span');
                titleEl.className = 'codex-live-label codex-thinking-title';
                titleEl.textContent = baseLabel;
                const previewEl = document.createElement('span');
                previewEl.className = 'codex-thinking-preview';
                header.append(caret, titleEl, previewEl);
                const body = document.createElement('div');
                body.className = 'codex-live-thinking-body codex-activity-body';
                body.style.display = 'none';
                const cardRef = liveCard;
                header.addEventListener('click', () => {
                    const nextExpanded = cardRef.dataset.expanded !== '1';
                    cardRef.dataset.expanded = nextExpanded ? '1' : '0';
                    body.style.display = nextExpanded ? 'block' : 'none';
                    caret.textContent = nextExpanded ? '▼' : '▶';
                });
                liveCard.append(header, body);
            } else {
                const label = document.createElement('div');
                label.className = 'codex-live-label';
                label.textContent = baseLabel;
                const body = document.createElement('div');
                body.className = 'codex-live-thinking-body';
                liveCard.append(label, body);
            }
            _codexLiveThoughts.set(key, liveCard);
            _codexThinkingLive = liveCard;
            _codexThinkingKey = key;
            if (!replayingHistory && !anchor) _sealPrecedingLiveAcpSegments(chat, itemId);
            const group = _t3GetOrCreateGroup(chat, anchor, ts, { live: !replayingHistory, segmentId: itemId });
            _t3AddStep(group, {
                key: `thought-live:${key}`,
                kind: 'thinking',
                category: 'thinking',
                rawName: 'thinking',
                title: _t3IsRu() ? 'Размышления' : 'Thinking',
                preview: '',
                liveSummary: activity === 'plan'
                    ? (_t3IsRu() ? 'планирует' : 'planning')
                    : (_t3IsRu() ? 'размышляет' : 'thinking'),
                status: 'live',
                node: liveCard,
                tsMs: _t3ParseTs(ts, true),
                ts,
            });
        }
        const body = liveCard.querySelector('.codex-live-thinking-body');
        body.textContent = activity === 'waiting' || (payload && payload.replace)
            ? content
            : (body.textContent + content).slice(-30_000);
        const preview = _reasoningPreview(body.textContent);
        const previewEl = liveCard.querySelector('.codex-thinking-preview');
        if (previewEl) {
            previewEl.textContent = preview ? `· ${preview}` : '';
        }
        if (payload && payload.estimated_tokens) {
            liveCard.querySelector('.codex-live-label').textContent =
                T('◇ Reasoning live · ~{n} tokens', {n: Number(payload.estimated_tokens).toLocaleString(orchLocale())});
        }
        if (liveCard._t3Item && liveCard._t3Group) {
            liveCard._t3Item.preview = preview;
            if (preview) liveCard._t3Item.liveSummary = _t3SingleLinePreview(preview, 56);
            _t3UpdateGroupHeader(liveCard._t3Group);
            if (liveCard._t3Group.dataset.expanded === '1') _t3ScheduleExpandedRender(liveCard._t3Group);
        }
        return;
    }

    if (type === 'tool_stream' || type === 'tool_patch') {
        _queueOrApplyCodexToolUpdate(chat, type, content, payload, anchor);
        return;
    }

    if (type === 'turn_diff') {
        const patch = renderCodexFileChange({
            changes: [{path: T('Current turn'), kind: 'update', diff: content}],
        });
        if (!_codexTurnDiffBubble || !_codexTurnDiffBubble.isConnected) {
            _codexTurnDiffBubble = document.createElement('div');
            _codexTurnDiffBubble.className = 'codex-activity-card codex-turn-diff';
            const title = document.createElement('div');
            title.className = 'codex-live-label';
            title.textContent = T('± Live turn diff');
            _codexTurnDiffBubble.appendChild(title);
            if (!replayingHistory && !anchor) _sealPrecedingLiveAcpSegments(chat, '');
            const group = _t3GetOrCreateGroup(chat, anchor, ts, { live: !replayingHistory });
            _t3AddStep(group, {
                key: `turn-diff:${++_t3StepSeq}`,
                kind: 'turn_diff',
                category: 'edit',
                rawName: 'FileChange',
                title: _t3IsRu() ? 'Изменения хода' : 'Turn diff',
                preview: '',
                liveSummary: _t3IsRu() ? 'изменяет файлы' : 'changing files',
                status: 'live',
                node: _codexTurnDiffBubble,
                tsMs: _t3ParseTs(ts, true),
                ts,
            });
        }
        const old = _codexTurnDiffBubble.querySelector('.codex-file-change');
        if (old && patch) old.replaceWith(patch);
        else if (patch) _codexTurnDiffBubble.appendChild(patch);
        return;
    }

    if (_isBase64Image && type !== 'tool' && type !== 'tool_result') {
        _t3SealPrecedingGroup(chat, anchor, ts);
        const div = document.createElement('div');
        div.className = 'px-3 py-2 rounded-lg text-sm break-words chat-bot';
        const b64Match = content.match(/['"]?data['"]?\s*[:=]\s*['"]([A-Za-z0-9+/=\s]{500,})['"]/);
        if (b64Match && !(payload && payload.trunc)) {
            const img = document.createElement('img');
            img.src = 'data:image/png;base64,' + b64Match[1].replace(/\s/g, '');
            img.style.cssText = 'max-width:100%;max-height:300px;border-radius:6px;cursor:pointer';
            img.dataset.lightbox = '1';
            img.addEventListener('click', () => _showImageOverlay(img.src, img));
            div.appendChild(img);
        } else {
            div.textContent = T('🖼 [Image]');
            div.style.color = '#64748b';
        }
        addTimestamp(div, ts);
        _insertAndFollow(div);
        return;
    }

    // V-1403: Inter-agent outgoing tool calls (send_message / spawn_worker) ALWAYS stay directly
    // visible as clean compact collapsible rows outside the collapsed technical noise drawer.
    if (type === 'tool_result' && _handleInterAgentToolResult(chat, content, ts, payload, anchor)) {
        return;
    }
    let _toolInsertOpts = null;
    if (type === 'tool') {
        const liveTool = !replayingHistory && !anchor;
        const hadLiveAcp = liveTool && Boolean(_firstLiveAcpSegment(chat));
        if (hadLiveAcp) _sealPrecedingLiveAcpSegments(chat, '');
        const afterStream = liveTool && (hadLiveAcp || _hasStreamBubbleContent());
        _toolInsertOpts = afterStream
            ? { live: true }
            : { segmentId: String(payload?.event_id || payload?.item_id || '') };
    } else if (type === 'tool_result' && !replayingHistory && !anchor && _hasStreamBubbleContent()) {
        _toolInsertOpts = { live: true };
    }

    let toolMeta;
    if (type === 'tool' && !_t3BypassCollapse) {
        const pendingInput = _pendingAcpToolInputs.get(payload?.tool_use_id);
        const effContent = pendingInput ? pendingInput.content : content;
        const effPayload = pendingInput ? {...payload, ...pendingInput.payload} : payload;
        const meta = _t3ExtractToolMeta(effContent, effPayload);
        if (!pendingInput || !window.compactMode) toolMeta = meta;
        if (meta.category === 'inter_agent_out' || meta.category === 'inter_agent_spawn') {
            if (pendingInput) _pendingAcpToolInputs.delete(payload.tool_use_id);
            _t3SealPrecedingGroup(chat, anchor, ts, _toolInsertOpts);
            const row = meta.category === 'inter_agent_out'
                ? _renderOutgoingSendMessageRow(effContent, effPayload, ts, meta)
                : _renderOutgoingSpawnWorkerRow(effContent, effPayload, ts, meta);
            if (row.dataset.toolUseId) liveRemoveToolInput(row.dataset.toolUseId);
            _insertAndFollow(row, () => {
                _trimChatNodes(chat);
                _adoptOrphanResults(chat, row);
            }, _toolInsertOpts);
            return;
        }
    }

    if (_renderCompactToolEntry(type, content, ts, payload, chat, anchor, _insertAndFollow, _isBase64Image, toolMeta, _toolInsertOpts)) return;

    // A runtime ACP text ID is stable across deltas and the durable row.
    // Keep the active segment paced. Late rows for another segment must not
    // consume this buffer, even when both belong to the same turn step.
    const itemId = String(payload?.item_id || payload?.event_id || '');
    const runtimeId = (type === 'stream' || type === 'text') && itemId.startsWith('rt:acp:') ? itemId : '';
    const activeId = streamBubble?.dataset?.segmentId || '';
    if (type === 'stream' && runtimeId && runtimeId !== activeId
        && chat.querySelector(`[data-segment-id="${CSS.escape(runtimeId)}"]`)) return;
    if (type === 'stream' && runtimeId && runtimeId === activeId && _streamDeferredFinal) return;
    if (!anchor && !replayingHistory && streamBubble && runtimeId !== activeId
        && (type === 'stream' || (type === 'text' && activeId && runtimeId
            && _runtimeTextFollows(activeId, runtimeId)))) {
        _sealLiveStreamForChronologicalEntry(chat);
    }

    // Stream events feed the typewriter buffer — RAF loop renders incrementally
    if (type === 'stream') {
        removeWaitingIndicator();
        if (_rateLimitAgent) _hideRateLimitBanner();  // agent resumed → rate limit cleared
        if (!streamBubble) {
            _t3SealPrecedingGroup(chat, anchor, ts, { live: true });
            streamBubble = document.createElement('div');
            streamBubble.className = 'px-3 py-2 rounded-lg text-sm break-words chat-bot markdown-body streaming';
            streamBubble.style.position = 'relative';
            if (runtimeId) streamBubble.dataset.segmentId = runtimeId;
            const agentColor = agentColors[selectedAgent];
            if (agentColor) streamBubble.style.borderLeft = `3px solid ${agentColor}`;
            _insert(streamBubble, { live: true });
            if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
            if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
            _streamLastParse = 0;
            _streamPacer = new LivePacer();
        } else if (runtimeId && payload.replace) {
            streamContent = '';
            streamPending = '';
            _streamPacer = new LivePacer();
        }
        if (payload?.trunc || payload?.replace) streamBubble._streamTruncated = Boolean(payload.trunc);
        streamPending += content;
        _streamPacer.push(streamContent.length + streamPending.length, performance.now());
        if (!_streamRafId) _streamRafId = requestAnimationFrame(_streamRenderTick);
        return;
    }

    // 'text' event signals streaming finished — flush typewriter buffer,
    // replace with authoritative DB content, finalize with copy/timestamp.
    if (type === 'text') {
        const matchingStream = streamBubble && runtimeId === activeId;
        let textAnchor = (streamBubble && streamBubble.parentNode === chat) ? streamBubble : anchor;
        if (runtimeId && !matchingStream && !anchor && !replayingHistory) {
            // A reconnect may skip the first partial. Durable rows arrive in
            // log order, so an earlier reply belongs before even a sealed draft.
            for (const [id, segment] of _acpSegments) {
                if (segment.final || !id.startsWith('rt:acp:') || segment.node.parentNode !== chat) continue;
                if (_runtimeTextFollows(id, runtimeId)) continue;
                anchor = segment.node;
                textAnchor = anchor;
                break;
            }
        }
        _removeCodexThinkingLive('reasoning', '', textAnchor);
        _t3SealPrecedingGroup(chat, textAnchor, ts);
        const activeSealed = runtimeId ? [] : _sealedStreamFragments.filter(f => f?.node?.isConnected);
        if (activeSealed.length) {
            const textStr = String(content || '');
            const lastSealed = activeSealed[activeSealed.length - 1];
            const combinedPrefix = activeSealed.map(f => f.text || '').join('');
            const finishSealedMeta = (list) => {
                for (const frag of list) {
                    if (frag.node.querySelector('.viz-skeleton')) {
                        _setAssistantMarkdown(frag.node, frag.text, false, Boolean(payload?.trunc));
                    }
                    addCopyBtn(frag.node, frag.text || '');
                    addTimestamp(frag.node, ts);
                    frag.node.dataset.chatTimelineType = 'text';
                }
            };
            if (!matchingStream && textStr.trim() && textStr.trim() === (lastSealed.text || '').trim()) {
                finishSealedMeta(activeSealed.slice(0, -1));
                lastSealed.node.classList.remove('streaming');
                _setAssistantMarkdown(lastSealed.node, textStr, false, Boolean(payload?.trunc));
                if (payload?.trunc) _attachTruncNotice(lastSealed.node, payload, type, ts);
                _stampChatLogNode(lastSealed.node, payload);
                addCopyBtn(lastSealed.node, textStr);
                addTimestamp(lastSealed.node, ts);
                lastSealed.node.dataset.chatTimelineType = 'text';
                _sealedStreamFragments = [];
                if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
                if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
                _scheduleChatReadCapture();
                if (typeof _syncChatJumpButton === 'function') _syncChatJumpButton();
                return;
            }
            if (combinedPrefix && textStr.startsWith(combinedPrefix)) {
                const remainder = textStr.slice(combinedPrefix.length);
                finishSealedMeta(activeSealed);
                _sealedStreamFragments = [];
                if (!remainder.trim()) {
                    if (matchingStream) {
                        _streamFlush();
                        window.disposeVisuals?.(streamBubble);
                        streamBubble.remove();
                        streamBubble = null;
                        streamContent = '';
                        streamPending = '';
                        _streamDeferredFinal = null;
                    }
                    _stampChatLogNode(lastSealed.node, payload);
                    if (typeof _recomputeChatTimelineFinals === 'function') _recomputeChatTimelineFinals();
                    if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
                    _scheduleChatReadCapture();
                    if (typeof _syncChatJumpButton === 'function') _syncChatJumpButton();
                    return;
                }
                content = remainder.trimStart();
            } else {
                finishSealedMeta(activeSealed);
                _sealedStreamFragments = [];
            }
        }
        if (matchingStream) {
            _lastFinalizedStreamHasLogId = Boolean(payload && payload.id != null);
            _stampChatLogNode(streamBubble, payload);
            _completeStreamBubble(content, ts, payload);
            _scheduleChatReadCapture();
            if (typeof _syncChatJumpButton === 'function') _syncChatJumpButton();
            return;
        }
        if (content && content === _lastFinalizedStreamText && !(payload && payload.id != null)) {
            _lastFinalizedStreamText = '';
            _scheduleChatReadCapture();
            if (typeof _syncChatJumpButton === 'function') _syncChatJumpButton();
            return;
        }
        _lastFinalizedStreamText = '';
    }

    if (type === 'thinking') {
        const thActivity = (payload && payload.activity) || 'reasoning';
        const thItemId = (payload && payload.item_id) || '';
        _removeCodexThinkingLive(thActivity, thItemId);
        if (!thActivity || thActivity === 'reasoning') _removeCodexThinkingLive('reasoning', thItemId);
        const group = _t3GetOrCreateGroup(chat, anchor, ts, {
            live: false,
            segmentId: thItemId || String(payload?.event_id || ''),
        });
        const thinkingLabel = thActivity === 'plan' ? T('▦ Plan') : T('◇ Reasoning');
        if (group.dataset.expanded !== '1') {
            _t3AddStep(group, {
                key: payload?.id != null ? `thought:${payload.id}` : `thought:${thItemId || ++_t3StepSeq}`,
                kind: 'thinking',
                category: 'thinking',
                rawName: 'thinking',
                title: _t3IsRu() ? 'Размышления' : 'Thinking',
                preview: _reasoningPreview(content),
                liveSummary: _t3IsRu() ? 'размышляет' : 'thinking',
                status: 'done',
                node: null,
                lazy: true,
                rawContent: content,
                rawPayload: payload,
                thinkingLabel,
                tsMs: _t3ParseTs(ts, !replayingHistory),
                ts,
            });
            return;
        }
        const card = _renderCodexThinking(content, thinkingLabel);
        addTimestamp(card, ts);
        if (typeof _stampChatLogNode === 'function') _stampChatLogNode(card, payload);
        _t3AddStep(group, {
            key: payload?.id != null ? `thought:${payload.id}` : `thought:${thItemId || ++_t3StepSeq}`,
            kind: 'thinking',
            category: 'thinking',
            rawName: 'thinking',
            title: _t3IsRu() ? 'Размышления' : 'Thinking',
            preview: _reasoningPreview(content),
            liveSummary: _t3IsRu() ? 'размышляет' : 'thinking',
            status: 'done',
            node: card,
            tsMs: _t3ParseTs(ts, !replayingHistory),
            ts,
        });
        return;
    }

    if (type === 'plan') {
        _removeCodexThinkingLive('plan');
        const card = _renderCodexPlan(content);
        addTimestamp(card, ts);
        _insert(card);
        return;
    }

    if (_t3IsHiddenGuardNotice(type, content, payload)) {
        return;
    }

    const guardNotice = !_t3BypassCollapse ? _t3ParseGuardNotice(type, content, payload) : null;
    if (guardNotice) {
        const group = _t3GetOrCreateGroup(chat, anchor, ts);
        _t3AddStep(group, {
            key: payload?.id != null ? `guard:${payload.id}` : `guard:${++_t3StepSeq}`,
            kind: 'guard',
            category: 'guard',
            rawName: guardNotice.kind,
            title: _t3IsRu() ? 'Служебное напоминание' : 'Guard notice',
            preview: _t3SingleLinePreview(guardNotice.message, 84),
            liveSummary: _t3IsRu() ? 'проверяет лимиты хода' : 'checking turn limits',
            status: 'done',
            node: null,
            lazy: true,
            rawGuard: guardNotice,
            rawPayload: payload,
            tsMs: _t3ParseTs(ts, !replayingHistory),
            ts,
        });
        _trimChatNodes(chat);
        return;
    }

    const platformNotice = renderSystemChatEntry(type, content, ts);
    if (platformNotice) {
        if (!replayingHistory && !anchor) {
            _sealLiveStreamForChronologicalEntry(chat);
            _insert(platformNotice, { live: true });
        } else {
            _insert(platformNotice);
        }
        return;
    }

    if (type === 'review') {
        let reviewData = {};
        try { reviewData = JSON.parse(content); } catch {}
        const review = document.createElement('div');
        review.className = 'codex-review';
        const phase = reviewData.phase === 'exited' ? T('Review completed') : T('Review mode');
        review.innerHTML = `<div class="codex-review-title">◎ ${phase}</div><div class="codex-review-body"></div>`;
        review.querySelector('.codex-review-body').textContent = reviewData.review || '';
        addTimestamp(review, ts);
        _insert(review);
        return;
    }

    if (_renderStatusEntry(type, content, ts, anchor, _insertAndFollow, payload, chat)) return;

    if (_renderSubagentLifecycleEntry(type, content, ts, payload, chat, _insertAndFollow)) return;

    const div = document.createElement('div');
    div.className = `px-3 py-2 rounded-lg text-sm break-words ${
        type === 'user_message' ? 'chat-user ml-16' :
        type === 'tool' ? 'chat-tool' :
        type === 'tool_result' ? 'chat-tool-result' :
        type === 'error' ? 'text-red-400 text-xs' :
        'chat-bot markdown-body'
    }`;
    let _entryInsertOpts = _toolInsertOpts;
    if (type === 'user_message') {
        if (!replayingHistory && !anchor) {
            _sealLiveStreamForChronologicalEntry(chat);
            _entryInsertOpts = { live: true };
        }
        _t3SealPrecedingGroup(chat, anchor, ts, _entryInsertOpts);
        const allowedOrigins = new Set([
            'user', 'agent', 'background_task', 'platform', 'system', 'unknown',
        ]);
        const suppliedOrigin = payload && payload.origin;
        const suppliedDetail = payload && payload.origin_detail;
        const suppliedSenders = suppliedDetail && suppliedDetail.senders;
        const detailKeys = suppliedDetail && typeof suppliedDetail === 'object'
            ? Object.keys(suppliedDetail)
            : [];
        const validOptionalText = value => value === undefined
            || (typeof value === 'string' && (value === '' || Boolean(value.trim())));
        const validDetail = suppliedDetail
            && typeof suppliedDetail === 'object'
            && !Array.isArray(suppliedDetail)
            && detailKeys.every(key => ['senders', 'subtype', 'ref'].includes(key))
            && Array.isArray(suppliedSenders)
            && suppliedSenders.length > 0
            && suppliedSenders.every(sender => typeof sender === 'string' && sender.trim())
            && validOptionalText(suppliedDetail.subtype)
            && validOptionalText(suppliedDetail.ref);
        const validOrigin = allowedOrigins.has(suppliedOrigin);
        const origin = validOrigin && validDetail ? suppliedOrigin : 'unknown';
        const senders = validOrigin && validDetail
            ? suppliedSenders.map(sender => sender.trim())
            : ['unknown'];
        const displayContent = payload && typeof payload.display_content === 'string'
            ? payload.display_content
            : content;
        const dashboardMessage = origin === 'unknown' && validDetail && suppliedDetail.subtype === 'dashboard';
        const isKeshaIncoming = _isKeshaIncomingMessage(
            origin,
            validDetail ? suppliedDetail : null,
            senders,
            displayContent,
            dashboardMessage,
        );
        if (!isKeshaIncoming && (origin === 'user' || dashboardMessage)) {
            if (dashboardMessage) div.setAttribute('aria-label', T('Message from dashboard'));
            div.className += ' markdown-body';
            const voiceParsed = _extractNativeVoiceBadges(displayContent);
            div.innerHTML = voiceParsed.cleanText
                ? DOMPurify.sanitize(marked.parse(voiceParsed.cleanText))
                : '';
            _renderNativeVoiceBadges(div, voiceParsed.items);
            renderImages(div, voiceParsed.cleanText || displayContent);
        } else {
            const originLabels = {
                agent: T('Agent'),
                background_task: T('Background task'),
                platform: T('Platform'),
                system: T('System'),
                unknown: T('Unknown'),
            };
            const fromPrefixMatch = String(displayContent || '').match(/^\[from:\s*([^\]]+)\]/i);
            const effectiveOrigin = isKeshaIncoming
                ? 'agent'
                : ((origin === 'unknown' && fromPrefixMatch) ? 'agent' : origin);
            const effectiveSenders = isKeshaIncoming
                ? ((senders.length && senders[0] !== 'unknown') ? senders : ['kesha'])
                : ((origin === 'unknown' && fromPrefixMatch)
                    ? [fromPrefixMatch[1].trim()]
                    : senders);
            const agentText = _agentMessageDisplay(displayContent, suppliedDetail && suppliedDetail.subtype);
            const isInterAgentRow = ['agent', 'background_task', 'platform', 'system'].includes(effectiveOrigin)
                || Boolean(fromPrefixMatch);
            if (isInterAgentRow) {
                _renderIncomingInterAgentRow(div, {
                    origin: effectiveOrigin,
                    senders: effectiveSenders,
                    originLabel: originLabels[effectiveOrigin] || T('Agent'),
                    agentText,
                    ts,
                });
            } else {
                const senderColor = _senderColor(senders[0]);
                div.dataset.from = senders.join(', ');
                div.dataset.origin = origin;
                div.style.borderLeft = `3px solid ${senderColor}`;
                div.className = 'px-3 py-2 rounded-lg text-sm break-words chat-bot';
                const label = document.createElement('div');
                label.className = 'text-xs mb-1 chat-from-label';
                label.style.color = senderColor;
                label.textContent = `${originLabels[origin]}: ${senders.join(', ')} → ${selectedAgent}`;
                div.appendChild(label);
                const body = document.createElement('div');
                body.className = 'markdown-body';
                body.innerHTML = renderRichMarkdown(agentText);
                div.appendChild(body);
                renderImages(body, agentText);
            }
        }
    }
    else if (type === 'tool') {
        if (!_t3BypassCollapse) {
            const pendingInput = _pendingAcpToolInputs.get(payload?.tool_use_id);
            const effContent = pendingInput ? pendingInput.content : content;
            const effPayload = pendingInput ? {...payload, ...pendingInput.payload} : payload;
            const meta = toolMeta || _t3ExtractToolMeta(effContent, effPayload);
            if (_t3IsNoiseCategory(meta.category)) {
                if (pendingInput) _pendingAcpToolInputs.delete(payload.tool_use_id);
                const toolUseId = effPayload?.tool_use_id || meta.parsed?._codex_item_id || '';
                if (toolUseId) liveRemoveToolInput(toolUseId);
                const group = _t3GetOrCreateGroup(chat, anchor, ts, _toolInsertOpts);
                if (group.dataset.expanded !== '1') {
                    const item = {
                        key: toolUseId || (effPayload?.id != null ? `log:${effPayload.id}` : `t3:${++_t3StepSeq}`),
                        kind: 'tool',
                        category: meta.category,
                        rawName: meta.rawName,
                        title: meta.title,
                        preview: meta.preview,
                        liveSummary: meta.liveSummary,
                        status: replayingHistory ? 'done' : 'live',
                        node: null,
                        lazy: true,
                        compact: false,
                        rawContent: effContent,
                        rawPayload: effPayload,
                        toolUseId,
                        results: [],
                        tsMs: _t3ParseTs(ts, !replayingHistory),
                        ts,
                    };
                    _t3AddStep(group, item);
                    _t3RegisterLazyTool(group, item);
                    _t3AdoptOrphanResultsForLazy(chat, group, item);
                    _trimChatNodes(chat);
                    return;
                }
                _renderFullToolCall(effContent, effPayload, div);
                addCopyBtn(div, effContent);
                addTimestamp(div, ts);
                if (typeof _stampChatLogNode === 'function') _stampChatLogNode(div, effPayload);
                if (effPayload && effPayload.trunc) _attachTruncNotice(div, effPayload, type, ts);
                _t3AddStep(group, {
                    key: div.dataset.toolUseId || (effPayload?.id != null ? `log:${effPayload.id}` : `t3:${++_t3StepSeq}`),
                    kind: 'tool',
                    category: meta.category,
                    rawName: meta.rawName,
                    title: meta.title,
                    preview: meta.preview,
                    liveSummary: meta.liveSummary,
                    status: replayingHistory ? 'done' : 'live',
                    node: div,
                    tsMs: _t3ParseTs(ts, !replayingHistory),
                    ts,
                });
                _trimChatNodes(chat);
                if (div.dataset.lastTool) liveStartToolClock(div, div.dataset.toolRawName, effContent, ts);
                _adoptOrphanResults(chat, div);
                return;
            }
            _renderFullToolCall(content, payload, div);
            _t3SealPrecedingGroup(chat, anchor, ts, _toolInsertOpts);
        } else {
            _renderFullToolCall(content, payload, div);
        }
    }
    else if (type === 'tool_result') {
        const isErr = /<tool_use_error>/.test(content) || payload?.tool_is_error === true || payload?.tool_is_error === 1;
        const lazyMatch = _t3FindLazyToolForResult(chat, payload, anchor, false);
        if (lazyMatch) {
            _t3RecordLazyToolResult(lazyMatch, content, ts, payload, _isBase64Image, isErr);
            return;
        }
        const targetTool = _toolForResult(chat, payload, anchor, false);
        const renderedOrphan = _renderFullToolResult(content, ts, payload, anchor, div, _insertAndFollow, _isBase64Image);
        if (targetTool && targetTool._t3Group) {
            _t3NotifyToolResult(targetTool, content, ts, isErr);
        }
        if (!renderedOrphan) return;
        // Fold non-media orphan tool_result inside .t3-activity-group so standalone "Tool result — ..."
        // rows never leak into the main chat stream outside the collapsed activity drawer.
        if (!_t3BypassCollapse && !_isBase64Image) {
            addCopyBtn(div, content);
            addTimestamp(div, ts);
            if (typeof _stampChatLogNode === 'function') _stampChatLogNode(div, payload);
            if (payload && payload.trunc) _attachTruncNotice(div, payload, type, ts);
            const cleanPrev = _t3SingleLinePreview(
                String(content || '').replace(/^<tool_use_error>([\s\S]*?)<\/tool_use_error>$/, '$1'),
                84,
            );
            const group = _t3GetOrCreateGroup(chat, anchor, ts, _toolInsertOpts);
            _t3AddStep(group, {
                key: payload?.id != null ? `orphan-res:${payload.id}` : `orphan-res:${++_t3StepSeq}`,
                kind: 'tool_result',
                category: 'tool',
                rawName: 'tool_result',
                title: _t3IsRu() ? 'Результат инструмента' : 'Tool result',
                preview: cleanPrev,
                liveSummary: _t3IsRu() ? 'результат инструмента' : 'tool result',
                status: isErr ? 'error' : 'ok',
                node: div,
                tsMs: _t3ParseTs(ts, !replayingHistory),
                ts,
            });
            _trimChatNodes(chat);
            return;
        }
    }
    else if (type === 'error') {
        _t3SealPrecedingGroup(chat, anchor, ts);
        if (/rate.?limit/i.test(content)) {
            div.textContent = T('⏳ Rate limit — Anthropic temporarily limited requests (this is NOT your subscription limit). Orchestra will retry automatically.');
            div.className = div.className.replace('text-red-400', 'text-amber-400');
        } else {
            div.textContent = content;
        }
    }
    else {
        _t3SealPrecedingGroup(chat, anchor, ts);
        if (runtimeId) div.dataset.segmentId = runtimeId;
        let prose = content;
        if (type === 'text' || type === 'assistant') {
            prose = _setAssistantMarkdown(div, content, false, Boolean(payload?.trunc));
        } else {
            div.innerHTML = renderRichMarkdown(content);
        }
        const agentColor = agentColors[selectedAgent];
        if (agentColor) div.style.borderLeft = `3px solid ${agentColor}`;
        renderImages(div, prose);
    }

    if (!div.dataset.chatInterAgent) {
        addCopyBtn(div, content);
        addTimestamp(div, ts);
    }
    if (type === 'tool' && div.dataset.toolUseId) liveRemoveToolInput(div.dataset.toolUseId);
    _insertAndFollow(div, () => {
        if (div.isConnected && (type === 'text' || type === 'assistant') && div.querySelector('.viz-card')) {
            window.rebindVisualObserver?.(div);
        }
        _trimChatNodes(chat);
        if (type === 'tool' && div.dataset.lastTool) liveStartToolClock(div, div.dataset.toolRawName, content, ts);
        if (type === 'tool') _adoptOrphanResults(chat, div);
    }, _entryInsertOpts);
}
