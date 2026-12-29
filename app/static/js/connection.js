window.Connection = (() => {
    const GENERATION_KEY = 'orchestra_server_generation';
    const RESTART_MAX_MS = 120000;
    const storageGet = key => {
        try { return localStorage.getItem(key) || ''; } catch { return ''; }
    };
    const storageSet = (key, value) => {
        try { localStorage.setItem(key, value); } catch {}
    };
    const state = {
        phase: 'online', reason: '', title: '', message: '', path: '', attempts: 0,
        generation: storageGet(GENERATION_KEY), startedAt: '',
        lastOkAt: Date.now(), stale: new Map(), failures: new Map(), flash: '',
        flashTimer: null,
    };
    let restartPending = false;
    let restartPendingSince = 0;
    let consecutiveFailures = 0;
    const slowCounts = new Map();
    const SLOW_FAILS_TO_WARN = 3;
    const TRANSIENT_BANNER_GRACE_MS = 1600;
    let transientBannerTimer = null;
    let pendingTransient = null;
    let suppressTransientUntil = 0;
    let lastGenerationRecoverAt = 0;
    let generationStart = null;
    const GENERATION_RECOVER_COOLDOWN_MS = 30000;
    let lastDegradedHealAt = 0;
    let degradedHealTimer = null;
    const DEGRADED_HEAL_COOLDOWN_MS = 4000;
    // A failed background read means an outage only if nothing has answered for this long.
    const POLL_LOSS_MS = 10000;
    let lastHealthyAt = Date.now();
    let wasDown = false;
    let reconnecting = false;
    let recovering = false;
    let heartbeatSequence = 0;
    let lastSettledHeartbeat = 0;

    // Jittered exponential backoff for stream reconnects and outage probes: 1-2 s,
    // 2-4 s, 4-8 s and so on, never above capMs.
    function retryDelay(attempt, capMs = 30000) {
        const ceiling = Math.min(capMs, 1000 * 2 ** Math.max(1, attempt));
        return Math.round(ceiling / 2 + Math.random() * ceiling / 2);
    }

    // Keep heartbeat transport diagnostics without letting a build probe
    // hold the chat offline or keep a resolved stream warning alive.
    function firstFailure() {
        for (const [path, entry] of state.failures) {
            if (!entry.probe) return path;
        }
        return '';
    }

    function _clearDegradedHealTimer() {
        if (degradedHealTimer) {
            clearTimeout(degradedHealTimer);
            degradedHealTimer = null;
        }
    }

    function _runDegradedSelfHeal() {
        degradedHealTimer = null;
        if (recovering || restartPending || state.phase === 'restarting' || state.phase === 'offline') return;
        if (state.phase !== 'degraded' || state.reason === 'restart_failed') return;
        if (!firstFailure() && !state.stale.size) {
            set('online', {reason: '', path: '', message: ''});
            return;
        }
        lastDegradedHealAt = Date.now();
        const healStartedAt = Date.now();
        const tasks = [];
        const agent = typeof selectedAgent === 'string' && selectedAgent;
        const historyPath = agent && `/api/sessions/${encodeURIComponent(agent)}/logs`;
        // Other endpoints cannot vouch for a history load in progress or a stream still down.
        const streamPath = agent && `/api/sessions/${encodeURIComponent(agent)}/stream`;
        const unresolved = key => (key === historyPath && _chatLoading)
            || (key === streamPath && typeof eventSource !== 'undefined' && !eventSource?._opened);
        const recovered = () => {
            set('online', {reason: '', path: '', message: ''});
            try { window._resetPollBackoff?.(); } catch {}
        };
        const failedHistory = (historyPath && state.failures.has(historyPath))
            || state.failures.has('recovery/chat');
        if (failedHistory && !_chatLoading) {
            tasks.push(Promise.resolve().then(() => {
                if (state.failures.has('recovery/chat')) {
                    if (typeof _captureChatReadFrontier === 'function') _captureChatReadFrontier();
                    if (typeof resetChatTransientState === 'function') resetChatTransientState();
                }
                if (agent && typeof currentScope === 'string' && currentScope) {
                    if (typeof _prepareChatAnchorRestore === 'function') _prepareChatAnchorRestore(true);
                    return _showChatFor(agent, currentScope, {preserveExisting: true});
                }
                return null;
            }));
        }
        if (
            state.stale.has('sessions')
            || state.failures.has('/api/stats')
            || state.failures.has('/api/sessions')
            || state.failures.has('recovery/sessions')
            || state.failures.has('recovery/stats')
        ) {
            tasks.push(Promise.resolve().then(() => typeof refreshSessions === 'function' ? refreshSessions({force: true}) : null));
        }
        if (
            state.stale.has('usage')
            || state.failures.has('/api/usage')
            || state.failures.has('recovery/usage')
        ) {
            tasks.push(Promise.resolve().then(() => typeof fetchUsage === 'function' ? fetchUsage() : null));
        }
        if (
            state.stale.has('orchestrators')
            || state.failures.has('/api/orchestrators')
            || state.failures.has('recovery/orchestrators')
        ) {
            tasks.push(Promise.resolve().then(() => typeof loadOrchestrators === 'function' ? loadOrchestrators() : null));
        }
        if (typeof checkPendingRestart === 'function' && window._hasActiveRestartPendingBanner?.()) {
            tasks.push(Promise.resolve().then(() => checkPendingRestart()));
        }
        if (!tasks.length) {
            if ([...state.failures.keys()].some(unresolved)) return;
            state.failures.clear();
            if (!state.stale.size) recovered();
            return;
        }
        void Promise.allSettled(tasks).then(() => {
            if (state.phase !== 'degraded' || state.reason === 'restart_failed') return;
            if (!state.stale.size) {
                for (const [key, entry] of [...state.failures.entries()]) {
                    if (unresolved(key)) continue;
                    if (!entry || entry.at < healStartedAt) state.failures.delete(key);
                }
            }
            if (!firstFailure() && !state.stale.size) recovered();
        });
    }

    function _scheduleDegradedSelfHeal() {
        if (recovering || restartPending || state.phase !== 'degraded' || state.reason === 'restart_failed') return;
        if (!firstFailure() && !state.stale.size) return;
        const elapsed = Date.now() - lastDegradedHealAt;
        if (elapsed >= DEGRADED_HEAL_COOLDOWN_MS) {
            _runDegradedSelfHeal();
            return;
        }
        if (!degradedHealTimer) {
            degradedHealTimer = setTimeout(_runDegradedSelfHeal, DEGRADED_HEAL_COOLDOWN_MS - elapsed);
        }
    }
    const initialPageBuild = document.body?.dataset?.build || '';
    const getPageBuild = () => initialPageBuild || document.body?.dataset?.build || '';
    let dismissedBuild = '';
    let activeBuildBanner = '';
    const drain = {
        state: 'open',
        remainingS: null,
        busyCount: null,
        parkedCount: null,
        seenHeader: false,
        observedAt: 0,
    };

    const ownsErrors = () => state.phase !== 'online';
    const pathOf = url => String(url || '').split('?')[0];
    const isLoginRedirect = response => response?.redirected && pathOf(response.url).endsWith('/login');

    function clearPendingTransient() {
        if (transientBannerTimer) {
            clearTimeout(transientBannerTimer);
            transientBannerTimer = null;
        }
        pendingTransient = null;
    }

    function beginSwitch(graceMs = 2000) {
        suppressTransientUntil = Math.max(suppressTransientUntil, Date.now() + Math.max(0, Number(graceMs) || 0));
        clearPendingTransient();
    }

    const _isRuLocale = () => (typeof orchLang === 'function'
        ? orchLang() === 'ru'
        : String(document.documentElement?.lang || '').toLowerCase().startsWith('ru'));

    function _loc(en, ru, params = null) {
        const dict = window.orchDict;
        const hasDict = dict && Object.prototype.hasOwnProperty.call(dict, en);
        let text;
        if (typeof T === 'function' && (!_isRuLocale() || hasDict)) {
            return T(en, params || undefined);
        }
        text = _isRuLocale() ? ru : en;
        if (params) {
            for (const [key, val] of Object.entries(params)) {
                text = text.replaceAll(`{${key}}`, String(val));
            }
        }
        return text;
    }

    function parseDrainHeader(raw) {
        if (typeof raw !== 'string') return null;
        const trimmed = raw.trim();
        if (!trimmed) return null;
        let drainState = '';
        let remainingS = null;
        let busyCount = null;
        let parkedCount = null;
        for (const segment of trimmed.split(';')) {
            const part = segment.trim();
            if (!part) continue;
            const eq = part.indexOf('=');
            if (eq === -1) {
                const token = part.toLowerCase();
                if (token === 'soft_drain' || token === 'soft') drainState = 'soft_drain';
                else if (token === 'committing') drainState = 'committing';
                else if (token === 'open') drainState = 'open';
                continue;
            }
            const key = part.slice(0, eq).trim().toLowerCase();
            const val = part.slice(eq + 1).trim();
            if (key === 'state') {
                const norm = val.toLowerCase();
                if (norm === 'soft_drain' || norm === 'soft') drainState = 'soft_drain';
                else if (norm === 'committing') drainState = 'committing';
                else if (norm === 'open') drainState = 'open';
            } else if (key === 'remaining_s' || key === 'remaining') {
                const n = Number(val);
                if (Number.isFinite(n)) remainingS = Math.max(0, n);
            } else if (key === 'busy') {
                const n = Number(val);
                if (Number.isFinite(n)) busyCount = Math.max(0, Math.floor(n));
            } else if (key === 'parked') {
                const n = Number(val);
                if (Number.isFinite(n)) parkedCount = Math.max(0, Math.floor(n));
            }
        }
        if (!drainState) return null;
        if (drainState === 'committing' && remainingS === null) remainingS = 0;
        return {
            state: drainState,
            remainingS,
            busyCount,
            parkedCount,
            raw: trimmed,
            observedAt: Date.now(),
        };
    }

    function reloadPreservingDrafts() {
        try { window.App?.persistDrafts?.(); } catch {}
        if (typeof state._reloadFn === 'function') {
            state._reloadFn();
        } else {
            window.location.reload();
        }
    }

    function _ensureBuildReloadBanner() {
        let banner = document.getElementById('build-reload-banner');
        if (banner) return banner;
        banner = document.createElement('div');
        banner.id = 'build-reload-banner';
        banner.className = 'build-reload-banner hidden';
        banner.setAttribute('role', 'status');
        banner.setAttribute('aria-live', 'polite');
        const anchor = document.getElementById('restart-pending-banner')
            || document.getElementById('connection-banner');
        const usageBar = document.getElementById('usage-bar');
        if (anchor && anchor.parentNode) {
            anchor.parentNode.insertBefore(banner, anchor.nextSibling);
        } else if (usageBar && usageBar.parentNode) {
            usageBar.parentNode.insertBefore(banner, usageBar);
        } else {
            document.body.prepend(banner);
        }
        return banner;
    }

    function hideBuildBanner() {
        activeBuildBanner = '';
        const banner = document.getElementById('build-reload-banner');
        if (!banner) return;
        banner.classList.add('hidden');
        banner.replaceChildren();
        delete banner.dataset.build;
    }

    function showBuildBanner(serverBuild) {
        const build = String(serverBuild || '').trim();
        const current = getPageBuild();
        if (!build || !current || build === current) return;
        if (build === dismissedBuild) return;
        const existing = document.getElementById('build-reload-banner');
        if (build === activeBuildBanner && existing && !existing.classList.contains('hidden')) return;
        activeBuildBanner = build;
        console.warn(`[build] страница собрана на ${current}, сервер отдаёт ${build}`);

        const banner = _ensureBuildReloadBanner();
        banner.dataset.build = build;
        banner.replaceChildren();

        const icon = document.createElement('span');
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = '↻';

        const msg = document.createElement('span');
        msg.className = 'build-reload-text';
        msg.textContent = _loc(
            'New interface version available — reload when ready (unsent draft is preserved)',
            'Доступно обновление интерфейса — обновите, когда удобно (черновик сохранится)',
        );

        const actions = document.createElement('span');
        actions.className = 'build-reload-actions';

        const reloadBtn = document.createElement('button');
        reloadBtn.id = 'build-reload-btn';
        reloadBtn.type = 'button';
        reloadBtn.className = 'build-reload-btn build-reload-btn-primary';
        reloadBtn.textContent = _loc('Reload', 'Обновить');
        reloadBtn.addEventListener('click', () => reloadPreservingDrafts());

        const laterBtn = document.createElement('button');
        laterBtn.id = 'build-later-btn';
        laterBtn.type = 'button';
        laterBtn.className = 'build-reload-btn build-reload-btn-later';
        laterBtn.textContent = _loc('Later', 'Позже');
        laterBtn.addEventListener('click', () => {
            dismissedBuild = build;
            hideBuildBanner();
        });

        actions.append(reloadBtn, laterBtn);
        banner.append(icon, msg, actions);
        banner.classList.remove('hidden');
    }

    function rerenderDependents() {
        if (typeof renderUsageBar === 'function') renderUsageBar();
        window.QuotaPanel?.render?.();
        if (typeof window.onOrchestraConnectionPhaseChange === 'function') {
            try { window.onOrchestraConnectionPhaseChange(state.phase); } catch {}
        }
    }

    function savedDetail() {
        const items = [...state.stale.entries()]
            .map(([key, ts]) => `${T(key)}: ${snapshotAgeLabel(ts)}`);
        return items.length ? ` ${T('Shown saved:')} ${items.join(' · ')}.` : '';
    }

    function detail() {
        if (state.message) return state.message;
        if (state.phase === 'restarting') {
            return T('On-screen data saved; chat, files, sessions, and usage will update automatically.')
                + savedDetail();
        }
        if (state.phase === 'recovering') {
            return T('Updating chat, files, sessions, usage, quotas, and models.') + savedDetail();
        }
        if (state.phase === 'offline') {
            return T('Cause is checked automatically; saved data is not presented as fresh.')
                + savedDetail();
        }
        if (state.phase === 'degraded') {
            const source = state.path ? `${state.path} ${T('did not respond in time.')}` : T('Some data did not update.');
            return source + savedDetail();
        }
        return state.flash;
    }

    function render() {
        const banner = document.getElementById('connection-banner');
        if (!banner) return;
        if (state.phase === 'online' && !state.flash) {
            banner.classList.add('hidden');
            banner.replaceChildren();
            delete banner.dataset.phase;
            return;
        }
        const labels = {
            restarting: ['🔄', T('Orchestra is restarting')],
            recovering: ['↻', state.reason === 'restart' ? T('Orchestra restarted') : T('Connection restored')],
            degraded: ['⚠', T('Connection unstable')],
            offline: ['●', T('Orchestra unavailable')],
            online: ['✓', state.flash || T('Connection restored')],
        };
        const [icon, defaultTitle] = labels[state.phase] || labels.offline;
        banner.dataset.phase = state.phase;
        banner.classList.remove('hidden');
        banner.innerHTML = `<span aria-hidden="true">${icon}</span>`
            + `<b>${escHtml(state.title || defaultTitle)}</b>`
            + (detail() ? `<span class="connection-detail">${escHtml(detail())}</span>` : '');
    }

    function set(phase, options = {}) {
        clearPendingTransient();
        state.phase = phase;
        if (Object.hasOwn(options, 'reason')) state.reason = options.reason || '';
        state.title = options.title || '';
        state.message = options.message || '';
        if (Object.hasOwn(options, 'path')) state.path = options.path || '';
        if (Object.hasOwn(options, 'attempts')) state.attempts = Number(options.attempts) || 0;
        if (Object.hasOwn(options, 'flash')) state.flash = options.flash || '';
        if (state.flashTimer) {
            clearTimeout(state.flashTimer);
            state.flashTimer = null;
        }
        render();
        rerenderDependents();
    }

    function startReconnect() {
        if (reconnecting) return;
        reconnecting = true;
        void reconnectLoop();
    }

    function fail(url, error, attempts = 1) {
        const path = pathOf(url);
        if (restartPending || state.phase === 'restarting') {
            state.failures.set(path, {error, at: Date.now()});
            wasDown = true;
            set('restarting', {reason: 'restart', path, attempts});
            startReconnect();
            return;
        }
        const hardDown = error?.name === 'TypeError'
            || Number(error?.status) >= 502 || navigator.onLine === false;
        // A server refusal of the current snapshot leaves the chat empty. Other
        // successful panel requests cannot establish its freshness or recover it.
        const failedSnapshot = Number(error?.status) >= 500 && /^\/api\/sessions\/[^/]+\/logs$/.test(path);
        // Suppress transient SSE/poll hiccups during intentional orchestrator/agent switch.
        if (!failedSnapshot && Date.now() < suppressTransientUntil && attempts < 3 && navigator.onLine !== false) {
            return;
        }
        // Скрытая вкладка троттлится браузером: таймауты там — не сбой сервера.
        if (document.hidden && !hardDown) return;
        let sustainedSlow = false;
        if (!hardDown && error?.name === 'TimeoutError' && attempts < 3) {
            // Одиночный медленный ответ — не повод пугать баннером: ждём серию.
            const count = (slowCounts.get(path) || 0) + 1;
            slowCounts.set(path, count);
            if (count < SLOW_FAILS_TO_WARN) return;
            sustainedSlow = true;
        }
        state.failures.set(path, {error, at: Date.now()});
        const nextPhase = hardDown ? 'offline' : 'degraded';
        const nextOpts = {reason: hardDown ? 'unconfirmed' : 'slow', path, attempts};
        const commitFailure = () => {
            clearPendingTransient();
            if (hardDown) {
                wasDown = true;
                consecutiveFailures += 1;
            }
            set(nextPhase, nextOpts);
            if (hardDown && consecutiveFailures >= 2) startReconnect();
        };
        // Debounce single-attempt transient glitches (~1.6s grace): if the server responds
        // before the grace window expires, cancel cleanly without flashing the top banner
        // or firing a full recover() + 5s green flash cycle.
        const isImmediate = failedSnapshot || attempts >= 3 || sustainedSlow || navigator.onLine === false
            || state.phase !== 'online' || consecutiveFailures >= 1;
        if (isImmediate) {
            commitFailure();
            return;
        }
        pendingTransient = {path, nextPhase, nextOpts, hardDown};
        if (!transientBannerTimer) {
            transientBannerTimer = setTimeout(() => {
                const pending = pendingTransient;
                clearPendingTransient();
                if (!pending || !firstFailure()) return;
                if (pending.hardDown) {
                    wasDown = true;
                    consecutiveFailures += 1;
                }
                set(pending.nextPhase, pending.nextOpts);
                if (pending.hardDown && consecutiveFailures >= 2) startReconnect();
            }, TRANSIENT_BANNER_GRACE_MS);
        }
    }

    // One background read can fail on its own. Only a corroborated loss takes the whole
    // dashboard offline: no network, or no healthy reply from any endpoint. Otherwise it
    // counts as a slow reply, so a persistent failure still raises a warning.
    function failPoll(url, error) {
        const lost = navigator.onLine === false || Date.now() - lastHealthyAt > POLL_LOSS_MS;
        fail(url, lost ? error : {name: 'TimeoutError', message: String(error?.message || '')}, 1);
    }

    function ok(url) {
        consecutiveFailures = 0;
        lastHealthyAt = Date.now();
        const p = pathOf(url);
        slowCounts.delete(p);
        state.lastOkAt = Date.now();
        state.failures.delete(p);
        // A late response from another panel cannot confirm the failed
        // stream or snapshot. Its own successful read cancels the warning.
        if (pendingTransient && !firstFailure()) clearPendingTransient();
        if (state.phase === 'degraded' && state.reason !== 'restart_failed') {
            if (!firstFailure() && !state.stale.size) {
                set('online', {reason: '', path: '', message: ''});
            } else {
                _scheduleDegradedSelfHeal();
            }
        }
        if (wasDown && state.phase === 'offline' && !restartPending
            && !firstFailure() && !state.stale.size && p.startsWith('/api/sessions')) {
            wasDown = false;
            reconnecting = false;
            set('online', {reason: '', path: '', message: ''});
            // Queued sends keep their own backoff. Only a confirmed recovery wakes them.
            try { window._retryOfflineQueues?.(); } catch {}
        } else if (wasDown && !restartPending && state.phase !== 'restarting') {
            reconnecting = false;
            void recover();
        }
    }

    function setRestarting(on) {
        if (on) restartPendingSince = Date.now();
        if (on === restartPending) return;
        const wasPending = restartPending;
        restartPending = on;
        if (on) {
            wasDown = true;
            set('restarting', {reason: 'restart'});
            startReconnect();
        } else if (wasPending && state.phase === 'restarting') {
            set('recovering', {reason: 'restart'});
        }
    }

    function parseGenerationStart(generation, startedAt) {
        // Only a pair from one response can establish process order. Require a
        // zone and reject normalized dates (e.g. February 30) and loose JS dates.
        if (!generation || !startedAt) return null;
        const parts = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$/.exec(startedAt);
        if (!parts) return null;
        const [, wall, fraction = '', zone] = parts;
        const utc = Date.parse(wall + zone);
        if (!Number.isFinite(utc) || new Date(wall + 'Z').toISOString().slice(0, 19) !== wall) return null;
        // Date.parse loses sub-millisecond precision. Compare fractional digits
        // separately so equivalent offsets and trailing zeros still tie.
        return {generation, utc, fraction: fraction.replace(/0+$/, '')};
    }

    function olderThanCurrent(start) {
        return Boolean(start && generationStart?.generation === state.generation
            && (start.utc < generationStart.utc
                || (start.utc === generationStart.utc && start.fraction < generationStart.fraction)));
    }

    function observe(response, url = '') {
        if ((response?.status === 401 || isLoginRedirect(response))
            && typeof _resetChatAuth === 'function') _resetChatAuth(new Error('401: Unauthorized'));
        const header = name => response?.headers?.get?.(name) || '';
        const restarting = header('X-Orchestra-Restarting');
        const generation = header('X-Orchestra-Generation');
        const startedAt = header('X-Orchestra-Started-At');
        const drainRaw = header('X-Orchestra-Drain');
        const serverBuild = header('X-Orchestra-Build');
        const previous = state.generation || storageGet(GENERATION_KEY);
        const changed = Boolean(previous && generation && previous !== generation);
        const start = parseGenerationStart(generation, startedAt);
        if (olderThanCurrent(start)) return {stale: true};
        if (generation) {
            // A generation change without a usable time invalidates the old pair.
            if (start || changed) generationStart = start;
            state.generation = generation;
            storageSet(GENERATION_KEY, generation);
        }
        if (startedAt) state.startedAt = startedAt;
        state.lastOkAt = Date.now();
        if (serverBuild && (!response || typeof response.status !== 'number' || response.status < 502)) {
            showBuildBanner(serverBuild);
        }
        const parsedDrain = parseDrainHeader(drainRaw);
        if (parsedDrain) {
            drain.seenHeader = parsedDrain.state !== 'open';
            drain.state = parsedDrain.state;
            drain.remainingS = parsedDrain.remainingS;
            drain.busyCount = parsedDrain.busyCount;
            drain.parkedCount = parsedDrain.parkedCount;
            drain.observedAt = parsedDrain.observedAt;
            try { window.onOrchestraDrainHeader?.(parsedDrain); } catch {}
        } else if (
            // Absence can end a header-announced drain. If only the stats
            // body reported it, an unrelated reply cannot disprove it.
            (restarting === '0' && drain.seenHeader)
            || (changed && (drain.seenHeader || window._hasActiveRestartPendingBanner?.()))
        ) {
            drain.seenHeader = false;
            drain.state = 'open';
            drain.remainingS = null;
            drain.busyCount = null;
            drain.parkedCount = null;
            drain.observedAt = Date.now();
            try {
                window.onOrchestraDrainHeader?.({
                    state: 'open',
                    remainingS: null,
                    busyCount: null,
                    parkedCount: null,
                    raw: '',
                    observedAt: drain.observedAt,
                    fromAbsence: true,
                });
            } catch {}
        }
        if (restarting === '1') {
            setRestarting(true);
        } else if (changed && Date.now() - lastGenerationRecoverAt > GENERATION_RECOVER_COOLDOWN_MS) {
            lastGenerationRecoverAt = Date.now();
            wasDown = true;
            restartPending = false;
            set('recovering', {reason: 'restart', path: pathOf(url)});
        } else if (restarting === '0' && restartPending) {
            restartPending = false;
            set('recovering', {reason: 'restart', path: pathOf(url)});
        }
        // The API may still be reading the body when another process takes over.
        return {get stale() { return olderThanCurrent(start); }};
    }

    function restartFromBody(status, text) {
        if (status !== 503) return false;
        try { return JSON.parse(text)?.error?.code === 'restart_pending'; } catch { return false; }
    }

    function restartAttempt(message, failed) {
        if (failed) {
            set('degraded', {reason: 'restart_failed', title: T('Restart failed'), message});
            return;
        }
        restartPending = true;
        restartPendingSince = Date.now();
        wasDown = true;
        set('restarting', {reason: 'restart', title: T('Orchestra is restarting'), message});
        startReconnect();
    }

    function stale(key, ts, {manual = false} = {}) {
        // A manual refresh deserves immediate feedback. Background usage
        // failures have a timestamp and warning on the panel itself.
        if (key === 'usage' && !manual) return;
        state.stale.set(key, ts);
        if (!['restarting', 'recovering', 'offline'].includes(state.phase)) {
            set('degraded', {reason: 'stale'});
        } else render();
    }

    function clear(key) {
        state.stale.delete(key);
        state.failures.delete(`/api/${key}`);
        state.failures.delete(`recovery/${key}`);
        if (key === 'sessions') {
            state.stale.delete('usage'); // the panel keeps its own error and age
            state.failures.delete('/api/stats');
            state.failures.delete('recovery/stats');
        }
        if (state.phase === 'degraded' && state.reason !== 'restart_failed'
            && !firstFailure() && !state.stale.size) {
            set('online', {reason: '', path: '', message: ''});
        } else render();
    }

    async function recover() {
        if (recovering) return;
        recovering = true;
        _clearDegradedHealTimer();
        const reason = state.reason;
        let scheduleSelfHeal = false;
        try {
            set('recovering', {reason});
            restartPending = false;
            try { window._resetPollBackoff?.(); } catch {}
            try { window._retryOfflineQueues?.(); } catch {}
            const restartBtn = document.getElementById('restart-btn');
            if (restartBtn) { restartBtn.disabled = false; restartBtn.textContent = '⟳'; }
            // Panels handle transport failures locally. Include unexpected
            // errors already known when primary recovery finishes, without
            // waiting on slow providers or letting late results change phase.
            const panelErrors = new Map();
            for (const [name, refresh] of [
                ['models', () => loadModels()],
                ['usage', () => fetchUsage()],
                ['quota', () => window.QuotaPanel?.fetch?.()],
            ]) {
                state.failures.delete(`recovery/${name}`);
                void Promise.resolve().then(refresh).catch(error => {
                    console.warn('Panel refresh:', error);
                    panelErrors.set(name, error);
                });
            }
            // Defer invocation as well as awaiting: one synchronous renderer error
            // must not prevent the other surfaces from recovering.
            const refreshes = [
                ['chat', () => {
                    if (typeof _captureChatReadFrontier === 'function') _captureChatReadFrontier();
                    resetChatTransientState();
                    if (selectedAgent && currentScope) {
                        if (typeof _prepareChatAnchorRestore === 'function') _prepareChatAnchorRestore(true);
                        return _showChatFor(selectedAgent, currentScope, {preserveExisting: true});
                    }
                    return null;
                }],
                ['sessions', () => refreshSessions({force: true})],
                ['restart_pending', () => typeof checkPendingRestart === 'function' ? checkPendingRestart() : null],
                ['orchestrators', () => loadOrchestrators()],
                ['files', () => refreshOpenFolders()],
            ];
            const results = await Promise.allSettled(
                refreshes.map(([, refresh]) => Promise.resolve().then(refresh)),
            );
            const errors = [];
            function recordError(name, error) {
                state.failures.set(`recovery/${name}`, {error, at: Date.now()});
                errors.push(`${name}: ${String(error)}`);
            }
            results.forEach((result, index) => {
                const name = refreshes[index][0];
                if (result.status === 'rejected') recordError(name, result.reason);
                else state.failures.delete(`recovery/${name}`);
            });
            for (const [name, error] of panelErrors) recordError(name, error);
            wasDown = false;
            if (firstFailure() || state.stale.size) {
                lastDegradedHealAt = Date.now();
                set('degraded', {
                    reason: 'partial_recovery',
                    path: firstFailure(),
                    message: errors.length ? T('Failed to update: {errors}', {errors: errors.join('; ')}) : '',
                });
                scheduleSelfHeal = true;
                return;
            }
            if (reason !== 'restart') {
                set('online', {reason: '', path: '', message: '', flash: ''});
                return;
            }
            const flash = T('Orchestra restarted · data updated');
            set('online', {reason: '', path: '', flash});
            state.flashTimer = setTimeout(() => {
                state.flash = '';
                render();
            }, 5000);
        } finally {
            recovering = false;
            if (scheduleSelfHeal) _scheduleDegradedSelfHeal();
        }
    }

    function needsHeartbeatGet(response) {
        const headers = response.headers;
        if (isLoginRedirect(response)
            || headers.get('X-Orchestra-Restarting') === '1'
            || headers.get('X-Orchestra-Restart-Error')
            || headers.get('X-Orchestra-Drain')) return false;
        // Existing servers or proxies may reject HEAD or return a headerless success.
        return [404, 405, 501].includes(response.status)
            || (response.ok && !headers.get('X-Orchestra-Build'));
    }

    async function heartbeat() {
        const sequence = ++heartbeatSequence;
        try {
            const options = {
                cache: 'no-store', signal: AbortSignal.timeout(8000),
            };
            let response = await fetch('/api/models', {...options, method: 'HEAD'});
            if (sequence < lastSettledHeartbeat) return;
            if (needsHeartbeatGet(response)) {
                response = await fetch('/api/models', {...options, method: 'GET'});
                if (sequence < lastSettledHeartbeat) return;
            }
            lastSettledHeartbeat = sequence;
            if (observe(response, '/api/models').stale) return;
            if (response.headers.get('X-Orchestra-Restarting') === null
                && restartPending && Date.now() - restartPendingSince > RESTART_MAX_MS) {
                setRestarting(false);
            }
            const restartError = response.headers.get('X-Orchestra-Restart-Error');
            if (restartError) {
                let reason = restartError;
                try { reason = decodeURIComponent(restartError); } catch {}
                restartAttempt(T('Restart did not happen: {reason}', {reason}), true);
                const restartBtn = document.getElementById('restart-btn');
                if (restartBtn) { restartBtn.disabled = false; restartBtn.textContent = '⟳'; }
            }
            if (response.status < 502) {
                _pollNoteSuccess('heartbeat');
                ok('/api/models');
                if (response.ok && !restartPending && !recovering && !drain.seenHeader
                    && window._hasActiveRestartPendingBanner?.() && typeof checkPendingRestart === 'function') {
                    void checkPendingRestart();
                }
            } else {
                // A failed build probe alone says nothing about a live chat.
                _pollNoteFailure('heartbeat', {name: 'TypeError'});
            }
        } catch (error) {
            if (sequence < lastSettledHeartbeat) return;
            lastSettledHeartbeat = sequence;
            _pollNoteFailure('heartbeat', error);
            if (error.name === 'TypeError') {
                state.failures.set('/api/models', {error, at: Date.now(), probe: true});
            }
        }
    }

    async function reconnectLoop() {
        for (let attempt = 1; reconnecting; attempt++) {
            await new Promise(resolve => setTimeout(resolve, retryDelay(document.hidden ? Infinity : attempt, 8000)));
            if (!reconnecting) return;
            await heartbeat();
            if (state.phase === 'online' || state.phase === 'recovering') reconnecting = false;
        }
    }

    function init() {
        _pollRegister('heartbeat', heartbeat, 8000, false);
    }

    return {
        state, drain, ownsErrors, set, observe, fail, failPoll, ok, retryDelay, setRestarting, restartFromBody,
        restartAttempt, stale, clear, recover, heartbeat, init, beginSwitch,
        showBuildBanner, hideBuildBanner, reloadPreservingDrafts, parseDrainHeader,
        resetForTest() {
            lastSettledHeartbeat = ++heartbeatSequence;
            clearPendingTransient();
            _clearDegradedHealTimer();
            suppressTransientUntil = 0;
            recovering = false;
            reconnecting = false;
            restartPending = false;
            wasDown = false;
            lastDegradedHealAt = 0;
            dismissedBuild = '';
            hideBuildBanner();
            drain.state = 'open';
            drain.remainingS = null;
            drain.busyCount = null;
            drain.parkedCount = null;
            drain.seenHeader = false;
            drain.observedAt = 0;
            delete state._reloadFn;
            state.failures.clear();
            state.stale.clear();
            slowCounts.clear();
            consecutiveFailures = 0;
            lastHealthyAt = Date.now();
            lastGenerationRecoverAt = 0;
            generationStart = null;
        },
    };
})();
