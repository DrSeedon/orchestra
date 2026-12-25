// Classic dashboard script. A fragment selects an existing chat, never a new SSE cursor.
(() => {
    let pending = null;
    let fallback = null;
    let notice = null;

    function unavailable() {
        const toast = document.createElement('div');
        toast.className = 'copy-toast';
        toast.setAttribute('role', 'status');
        toast.style.background = 'var(--danger)';
        toast.style.animationDuration = '4s';
        toast.textContent = T('Message unavailable');
        document.body.append(toast);
        notice = toast;
        setTimeout(() => toast.remove(), 4000);
    }

    async function jump(id, signal) {
        let generation = _chatLoadGeneration;
        const hash = location.hash;
        const current = () => !signal.aborted && hash === location.hash && generation === _chatLoadGeneration;
        try {
            const {name, scope, session_id: sessionId} = await api(`/api/logs/${id}/locate`, {
                priority: 'critical', cache: 'no-store', signal,
            });
            if (!current()) return;
            const root = orchData.find(o => o.scope === scope && o.name === name)
                || orchData.find(o => o.scope === scope);
            if (!root || !name || !sessionId || (root.name === name && root.id !== sessionId)) {
                return unavailable();
            }

            // Select a child in one switch so we never mark its parent's replies as read.
            let history;
            if (scope !== currentScope || (root.name === name && selectedAgent !== name)) {
                selectOrchestrator(root.name, scope, name);
                history = _activeChatLoad;
            } else {
                history = selectedAgent === name && _chatLoading ? _activeChatLoad : selectAgent(name);
            }
            generation = _chatLoadGeneration;
            await history;
            if (!current()) return;
            const chat = $('#chat');
            if (!_chatLoadIsCurrent(generation, name, scope) || !_chatSnapshotReady
                || _chatSessionId !== sessionId || !chat || chat.inert || chat.dataset.offlineSnapshot) {
                return unavailable();
            }

            // Only top-level rows are owned by the chat. A reply may itself contain data attributes.
            const target = () => chat.querySelector(`:scope > [data-chat-log-id="${id}"]`);
            // A live panel can have trimmed rows while its cursor still covers them.
            if (!target() && (chat._trimmed || id > chatLogs[name].lastId)) {
                const refresh = _showChatFor(name, scope, {preserveExisting: true});
                generation = _chatLoadGeneration;
                const ready = await refresh;
                if (!current()) return;
                if (!ready || _chatSessionId !== sessionId) return unavailable();
            }
            const meta = chatLogs[name];
            let node = target();
            while (!node && meta.canLoadOlder && id < meta.firstId) {
                const before = meta.firstId;
                await loadMoreLogs();
                if (!current() || _chatSessionId !== sessionId) return;
                if (!(meta.firstId < before)) break;
                node = target();
            }
            if (!node?.offsetHeight) return unavailable();
            const truncation = [...node.children].find(child => typeof child._loadDetail === 'function');
            if (truncation) {
                await truncation._loadDetail();
                if (!current() || _chatSessionId !== sessionId) return;
                node = target();
                if (!node?.offsetHeight) return unavailable();
            }
            _chatUserScrolledSinceLoad = true;
            _cancelChatTimelineFollow();
            const rect = node.getBoundingClientRect();
            const inset = Math.max(12, (chat.clientHeight - rect.height) / 2);
            _fastSmoothScrollChat(chat, chat.scrollTop + rect.top - chat.getBoundingClientRect().top - inset, 0);
            node.animate([{outline: '2px solid var(--accent)'}, {outline: '2px solid transparent'}], 2400);
        } catch {
            if (current()) unavailable();
        } finally {
            if (current() && !currentScope && fallback) selectOrchestrator(fallback.name, fallback.scope);
        }
    }

    function navigate() {
        pending?.abort();
        notice?.remove();
        const match = /^#log=([1-9][0-9]{0,15})$/.exec(location.hash);
        const id = Number(match?.[1]);
        if (!Number.isSafeInteger(id)) {
            if (location.hash.startsWith('#log=')) unavailable();
            return false;
        }
        pending = new AbortController();
        void jump(id, pending.signal);
        return true;
    }

    window.OrchestraLogLocate = {
        initial(defaultTab) {
            if (fallback) return false;
            fallback = {name: defaultTab.name, scope: defaultTab.scope};
            return navigate();
        },
    };
    window.addEventListener('hashchange', () => {
        if (!fallback) return; // Initial project list is still loading.
        if (!navigate() && !currentScope) selectOrchestrator(fallback.name, fallback.scope);
    });
})();
