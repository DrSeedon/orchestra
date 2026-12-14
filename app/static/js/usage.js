/* usage.js — usage bar rendering, sparklines, countdown. Loaded before app.js. */

if (typeof window !== 'undefined' && typeof window.T !== 'function') {
    window.T = (key, values = {}) => Object.entries(values || {}).reduce(
        (text, [name, value]) => text.replaceAll(`{${name}}`, value), String(key),
    );
}
if (typeof window !== 'undefined' && typeof window.api !== 'function') {
    window.api = async () => ({});
}

let _usageData = null;
let _quotaMapData = null;
let _usageError = false;
let _usageCountdownInterval = null;

function _usageNoDataLabel() {
    return Connection.ownsErrors() ? '—' : T('no data');
}

function _antigravityWindow(raw, minutes) {
    const remaining = raw?.remaining_fraction;
    const valid = typeof remaining === 'number' && Number.isFinite(remaining)
        && remaining >= 0 && remaining <= 1;
    return valid ? {
        utilization: (1 - remaining) * 100,
        window_minutes: minutes,
        resets_at: raw.reset_time,
    } : null;
}

function _antigravityUsageBuckets() {
    const quota = _usageData?.antigravity || {};
    const quota5h = _usageData?.antigravity_5h || {};
    return [
        ['gemini-weekly', 'gemini-5h', 'Gemini', 'antigravity_gemini', 'gemini'],
        ['3p-weekly', '3p-5h', 'Claude/3P', 'antigravity_3p', '3p'],
    ].map(([id, id5h, label, provider, tone]) => ({
        id, label, provider, tone,
        windows: [
            {key: id5h, period: '5h', sample: _antigravityWindow(quota5h[id5h], 300)},
            {key: id, period: '7d', sample: _antigravityWindow(quota[id], 10080)},
        ],
    }));
}
function _hasAntigravityUsage() {
    return Boolean(_usageData) && !_isProviderDisabled('antigravity')
        && (Object.prototype.hasOwnProperty.call(_usageData, 'antigravity')
            || Object.prototype.hasOwnProperty.call(_usageData, 'antigravity_5h'));
}
function _formatShortCountdown(isoStr) {
    const raw = _resetCountdown(isoStr);
    if (!raw) return '';
    const isRu = typeof orchLocale === 'function' && String(orchLocale()).startsWith('ru');
    const dUnit = isRu ? 'д' : 'd';
    const hUnit = isRu ? 'ч' : 'h';
    const mUnit = isRu ? 'м' : 'm';
    const dMatch = raw.match(/(\d+)d/);
    const hMatch = raw.match(/(\d+)h/);
    const mMatch = raw.match(/(\d+)m/);
    if (dMatch) {
        const d = Number(dMatch[1]);
        const h = hMatch ? Number(hMatch[1]) : 0;
        return h > 0 ? `${d}${dUnit} ${h}${hUnit}` : `${d}${dUnit}`;
    }
    if (hMatch) {
        const h = Number(hMatch[1]);
        const m = mMatch ? Number(mMatch[1]) : 0;
        return m > 0 ? `${h}${hUnit} ${m}${mUnit}` : `${h}${hUnit}`;
    }
    return mMatch ? `${Number(mMatch[1])}${mUnit}` : raw;
}

function _antigravityGateLabel(key) {
    const gate = _usageData?.antigravity_gate?.[key];
    if (!gate || gate.state === 'unknown') return '';
    const pp = Number.isFinite(gate.headroom_pp) ? Math.round(Math.abs(gate.headroom_pp)) : null;
    let text;
    if (gate.state === 'blocked') {
        text = pp != null
            ? T('workers paused (over limit by {pp} pp), orchestrators run', {pp})
            : T('workers paused, orchestrators run');
    } else {
        text = pp != null
            ? T('within norm (headroom +{pp} pp)', {pp})
            : T('running');
    }
    return `<span class="usage-agy-gate" data-state="${gate.state}">${text}</span>`;
}

function _antigravityReset(sample) {
    return sample?.resets_at
        ? `<span class="usage-agy-reset" data-reset-countdown="${escHtml(sample.resets_at)}">${_resetCountdown(sample.resets_at)}</span>`
        : '';
}

function _antigravityCompactWindow(key, period, sample) {
    const gate = _usageData?.antigravity_gate?.[key];
    const windowMs = period === '5h' ? 5 * 3600000 : 7 * 86400000;
    const normNum = sample.resets_at ? _resetPctNum(sample.resets_at, windowMs) : null;
    const normPct = normNum != null ? Math.round(normNum) : null;
    const utilPct = Math.round(Number(sample.utilization) || 0);
    const shortReset = _formatShortCountdown(sample.resets_at);
    const isBlocked = gate?.state === 'blocked';
    const barColor = isBlocked ? '#f87171' : _usageColor(sample.utilization, normNum);
    const showNorm = period === '7d' && (utilPct > 5 || isBlocked) && normPct != null;
    const normHtml = showNorm
        ? `<span class="usage-norm">(${T('norm {pct}%', {pct: normPct})})</span>`
        : '';
    const resetHtml = shortReset
        ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span class="usage-agy-reset">${shortReset}</span>`
        : '';
    const stopHtml = isBlocked
        ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span class="usage-workers-stop" data-agy-stop="true">${T('workers paused')}</span>`
        : '';

    const tipParts = [];
    if (isBlocked) {
        tipParts.push(T('Over weekly pace ({util}% vs norm {norm}%). Ordinary workers wait for pace to cool down; orchestrators & Kesha work normally.', {
            util: utilPct,
            norm: normPct != null ? normPct : '—',
        }));
    } else if (normPct != null) {
        tipParts.push(`${period}: ${utilPct}% (${T('norm {pct}%', {pct: normPct})})`);
    }
    if (shortReset) tipParts.push(`${T('Reset in')}: ${shortReset}`);
    return `<span class="usage-agy-win" data-agy-window="${key}" title="${escHtml(tipParts.join(' · '))}">`
        + `<span class="usage-win-label">${period}</span>`
        + `${_miniBar(sample.utilization, barColor, 0, 44)}${normHtml}${resetHtml}${stopHtml}</span>`;
}

function _antigravityCompactBucket(bucket) {
    const w5h = bucket.windows.find(w => w.period === '5h');
    const w7d = bucket.windows.find(w => w.period === '7d');
    const chunks = [];
    if (w5h?.sample) chunks.push(_antigravityCompactWindow(w5h.key, '5h', w5h.sample));
    if (w7d?.sample) chunks.push(_antigravityCompactWindow(w7d.key, '7d', w7d.sample));
    else if (w5h?.sample) {
        chunks.push(`<span class="usage-agy-win" data-agy-window="${w7d.key}"><span class="usage-win-label">7d</span><span class="usage-no-data">${T('no data')}</span></span>`);
    }
    const body = chunks.length
        ? chunks.join('<span class="usage-win-sep" aria-hidden="true"></span>')
        : `<span class="usage-no-data">${T('no data')}</span>`;
    return `<span class="usage-agy-bucket usage-agy-bucket-${bucket.tone}" data-antigravity-bucket="${bucket.id}">`
        + `<span class="usage-agy-bucket-name">${bucket.label}</span>${body}</span>`;
}

let _usageFetchPromise = null;
let _usageLastSuccessAt = 0;
let _usageLastFetchStartedAt = 0;
let _usageConsecutiveFails = 0;
let _usageEverSucceeded = false;
const _USAGE_REFRESH_INTERVAL_MS = 120000;
const _USAGE_CLICK_DEBOUNCE_MS = 1000;

// Color encodes pace vs. ideal burn rate: green = under budget, red = over,
// yellow = on track. When resetPct is known, diff drives color rather than raw %.
function _usageColor(usagePct, resetPct) {
    if (resetPct == null) {
        if (usagePct >= 80) return '#ef4444';
        if (usagePct >= 50) return '#eab308';
        return '#22c55e';
    }
    const diff = usagePct - resetPct;
    if (diff < -10) return '#22c55e';
    if (diff > 10) return '#ef4444';
    // Smooth hue transition between yellow (60°) and red/green for near-ideal pace
    const hue = Math.max(0, Math.min(120, 60 - diff * 6));
    return `hsl(${hue}, 80%, 50%)`;
}

function _resetCountdown(isoStr) {
    if (!isoStr) return '';
    const ms = new Date(isoStr) - Date.now();
    if (ms <= 0) return '';
    const h = Math.floor(ms / 3600000); const m = Math.floor((ms % 3600000) / 60000);
    if (h >= 24) { const d = Math.floor(h / 24); return `${d}d ${h % 24}h ${m}m`; }
    return `${h}h ${m}m`;
}

function _krskReset(isoStr) {
    if (!isoStr) return '';
    const at = new Date(isoStr);
    if (Number.isNaN(at.getTime())) return '';
    return new Intl.DateTimeFormat(orchLocale(), {
        timeZone: 'Asia/Krasnoyarsk',
        weekday: 'short', day: 'numeric', month: 'short',
        hour: '2-digit', minute: '2-digit', hour12: false,
    }).format(at);
}

function _resetPctNum(isoStr, windowMs) {
    if (!isoStr) return null;
    const remaining = new Date(isoStr) - Date.now();
    const elapsed = windowMs - remaining;
    return Math.max(0, Math.min(100, elapsed / windowMs * 100));
}

// Прогресс окна считается из времени, поэтому сотые тут настоящие —
// в отличие от utilization, который провайдер отдаёт уже округлённым.
function _resetPctText(pct) {
    return _formatPercent(pct, 2);
}

// Computes how long to wait (or "ok") based on pace vs. ideal linear burn.
// cooldownMin = how many minutes to wait at 0% usage to get back on pace.
function _paceIndicator(currentPct, isoStr, windowMs) {
    if (!isoStr) return '';
    const remainMs = Math.max(0, new Date(isoStr) - Date.now());
    const elapsedMs = windowMs - remainMs;
    const idealPct = (elapsedMs / windowMs) * 100;
    const delta = currentPct - idealPct;
    if (delta <= 5) return `<span style="color:var(--ok)" title="${T('Usage does not outpace linear window pace')}">${T('pace ok')}</span>`;
    const cooldownMin = Math.round(delta * windowMs / 100 / 60000);
    const color = delta <= 20 ? '#eab308' : '#ef4444';
    let label;
    if (cooldownMin < 60) label = `${cooldownMin}m`;
    else if (cooldownMin < 1440) label = `${Math.floor(cooldownMin/60)}h ${cooldownMin%60}m`;
    else label = `${Math.floor(cooldownMin/1440)}d ${Math.floor((cooldownMin%1440)/60)}h ${cooldownMin%60}m`;
    return `<span style="color:${color}" title="${T('Local estimate of outpacing linear pace. Not a separate limit window and not an official provider timer.')}">${T('pace +{label}', {label})}</span>`;
}

function _releaseDurationFromSeconds(totalSeconds) {
    const rounded = Math.max(0, Math.round(Number(totalSeconds)));
    if (!Number.isFinite(rounded)) return '';
    if (rounded < 60) return `${rounded}m`;
    const minutes = Math.floor((rounded % 3600) / 60);
    const hours = Math.floor((rounded % 86400) / 3600);
    const days = Math.floor(rounded / 86400);
    if (days > 0) return `${days}d ${hours}h ${minutes}m`;
    if (hours > 0) return `${hours}h ${minutes}m`;
    return `${minutes}m`;
}

function _quotaWindowMatch(bucketWindow, candidate) {
    if (!bucketWindow || !candidate) return false;
    // Raw provider responses omit the synthetic window id; duration and reset still
    // identify the same window after _usageProviderWindows supplies its duration.
    if (bucketWindow.id && candidate.id && String(bucketWindow.id) !== String(candidate.id)) return false;
    if (bucketWindow.window_minutes && candidate.window_minutes
        && Number(bucketWindow.window_minutes) !== Number(candidate.window_minutes)) return false;

    const bucketReset = Date.parse(bucketWindow.resets_at);
    const candidateReset = Date.parse(candidate.resets_at);
    if (Number.isFinite(bucketReset) && Number.isFinite(candidateReset)) {
        return Math.abs(bucketReset - candidateReset) <= 1000;
    }
    return String(bucketWindow.resets_at || '') === String(candidate.resets_at || '');
}

function _quotaMapLaneRelease(windowData, bucketId = null) {
    if (!_quotaMapData || !_quotaMapData.buckets) {
        return {status: 'no_data', release_in_seconds: null};
    }
    const buckets = _quotaMapData.buckets.filter(item => !bucketId || item.bucket === bucketId);
    const chooseLane = (bucket) => Array.isArray(bucket?.lanes)
        ? (bucket.lanes.find(item => item?.gated) || bucket.lanes[0])
        : null;
    const laneRelease = (bucket) => {
        if (!bucket) return {status: 'no_data', release_in_seconds: null};
        const lane = chooseLane(bucket);
        if (!lane) return {status: 'open', release_in_seconds: null};
        return {
            status: String(lane.release_status || (lane.blocked ? 'at_reset' : 'open')),
            release_in_seconds: Number(lane.release_in_seconds),
        };
    };
    if (!windowData) {
        const bucket = buckets[0];
        return bucket && bucket.data_available && bucket.window ? laneRelease(bucket) : {status: 'no_data', release_in_seconds: null};
    }

    const exact = buckets.filter(item => _quotaWindowMatch(item.window, windowData));
    const throughReference = exact.length
        ? exact
        : buckets.filter(item => (item.reference_windows || [])
            .some(window => _quotaWindowMatch(window, windowData)));

    const bucket = throughReference.length === 1
        ? throughReference[0]
        : throughReference.find(item => item.data_available && item.window && String(item.window.id) === String(windowData.id))
            || buckets.find(item => item.data_available && item.bucket === bucketId && item.window && item.window.id);
    if (!bucket) return {status: 'no_data', release_in_seconds: null};
    if (!bucket.data_available || !bucket.window || !bucket.window.id) {
        return {status: 'no_data', release_in_seconds: null};
    }
    return laneRelease(bucket);
}

function _quotaMapLaneStatusText(windowData, bucketId = null) {
    const {status, release_in_seconds} = _quotaMapLaneRelease(windowData, bucketId);
    const seconds = Number(release_in_seconds);
    const hasSeconds = Number.isFinite(seconds);
    if (status === 'opens_in') {
        return hasSeconds ? T('opens in {duration}', {duration: _releaseDurationFromSeconds(seconds)}) : T('opens soon');
    }
    if (status === 'at_reset') {
        return hasSeconds ? T('opens at reset, in {duration}', {duration: _releaseDurationFromSeconds(seconds)}) : T('opens at reset');
    }
    if (status === 'no_data') {
        return Connection.ownsErrors() ? '' : T('no data');
    }
    return T('running');
}

function _quotaMapLaneHeadroomText(windowData, bucketId = null) {
    if (!_quotaMapData || !Array.isArray(_quotaMapData.buckets) || !windowData) return '';
    const bucket = _quotaMapData.buckets.find(item =>
        (!bucketId || item.bucket === bucketId)
        && item.data_available
        && item.fresh !== false
        && item.window
        && _quotaWindowMatch(item.window, windowData)
    );
    const lane = bucket?.lanes?.find(item => item?.gated);
    if (!lane || lane.headroom_pp == null) return '';
    const headroom = Number(lane.headroom_pp);
    if (!Number.isFinite(headroom)) return '';
    const value = Math.abs(headroom).toFixed(1);
    const signed = headroom < 0 ? `−${value}` : `+${value}`;
    let text = `🎯 ${signed}`;
    if (headroom < 0) {
        const release = _quotaMapLaneRelease(windowData, bucketId);
        const seconds = Number(release.release_in_seconds);
        if ((release.status === 'opens_in' || release.status === 'at_reset')
            && Number.isFinite(seconds)) {
            text += ` · 🕐 ${_releaseDurationFromSeconds(seconds)}`;
        }
    }
    return text;
}

function _etaToLimit(currentPct, isoStr, windowMs) {
    if (!isoStr || currentPct <= 0) return '';
    const remainMs = Math.max(0, new Date(isoStr) - Date.now());
    const elapsedMs = windowMs - remainMs;
    if (elapsedMs <= 0) return '';
    const rate = currentPct / elapsedMs;
    const pctLeft = 100 - currentPct;
    if (pctLeft <= 0) return `<span style="color:var(--danger)">${T('⚡ limit!')}</span>`;
    const etaMs = pctLeft / rate;
    const etaMin = Math.round(etaMs / 60000);
    const color = etaMin < 30 ? '#ef4444' : etaMin < 120 ? '#eab308' : '#22c55e';
    let label;
    if (etaMin < 60) label = `${etaMin}m`;
    else if (etaMin < 1440) label = `${Math.floor(etaMin/60)}h ${etaMin%60}m`;
    else label = `${Math.floor(etaMin/1440)}d ${Math.floor((etaMin%1440)/60)}h`;
    return `<span style="color:${color}">${T('⏳{label}', {label})}</span>`;
}

function _miniBar(pct, color, lockedPct = 0, width = 64) {
    const formatted = _formatPercent(pct);
    const locked = Math.min(Math.max(Number(lockedPct) || 0, 0), Math.max(0, 100 - Number(formatted)));
    const lock = locked > 0.05
        ? `<span data-week-lock-segment="true" style="position:absolute;right:0;top:0;width:${locked}%;height:100%;background:repeating-linear-gradient(135deg,#475569 0 2px,#1e293b 2px 4px)"></span>`
        : '';
    return `<span class="usage-minibar" style="display:inline-flex;align-items:center;gap:5px"><span style="position:relative;display:inline-block;width:${width}px;height:6px;border-radius:999px;background:rgba(51,65,85,0.68);box-shadow:inset 0 1px 2px rgba(0,0,0,0.35);overflow:hidden;vertical-align:middle"><span style="display:block;width:${Math.min(Number(formatted), 100)}%;height:100%;border-radius:999px;background:${color};transition:width 0.25s ease"></span>${lock}</span><span class="usage-pct" style="color:var(--ink-strong);font-weight:700;font-variant-numeric:tabular-nums">${formatted}%</span></span>`;
}

// One source with the Telegram card: `quota_headroom` from /api/usage (_quota_headroom).
function _weekLockInfo() {
    const head = _usageData && _usageData.quota_headroom;
    if (!head) return null;
    const locked = Number(head.locked_pct);
    const available = Number(head.available_pct);
    if (!Number.isFinite(locked) || !Number.isFinite(available) || locked <= 0.05) return null;
    return {locked, available};
}

function _weekLockLabel(info) {
    const title = T('The weekly limit is nearly used up, so only {avail}% of this 5-hour window can actually be used before it resets; the hatched {locked}% is locked by the week.',
        {avail: _formatPercent(info.available), locked: _formatPercent(info.locked)});
    return ` <span data-week-lock="true" title="${title}" style="color:var(--warn);cursor:help">${T('usable {avail}%', {avail: _formatPercent(info.available)})}</span>`;
}

function _usageProviderAccent(providerId) {
    const meta = _PROVIDER_META[providerId] || {};
    return providerColorVar(meta.provider);
}

function _isolatedClaudeLabel(data) {
    const profile = data?.isolated_claude;
    const badge = profile?.badge;
    if (badge) return /^claude /i.test(badge) ? badge : `Claude ${badge}`;
    return profile?.display_name || data?.isolated_claude_label || 'Claude Team';
}

function _isolatedCodexLabel(data) {
    const profile = data?.isolated_codex;
    const badge = profile?.badge;
    if (badge) return /^codex /i.test(badge) ? badge : `Codex ${badge}`;
    return profile?.display_name || data?.isolated_codex_label || 'Codex Team';
}

function _isolatedAntigravityLabel(data) {
    const profile = data?.isolated_antigravity;
    const badge = profile?.badge;
    if (badge) return /^antigravity /i.test(badge) ? badge : `Antigravity ${badge}`;
    return profile?.display_name || data?.isolated_antigravity_label || 'Antigravity Team';
}

function _usageProviderWindows(providerId, capacity) {
    const meta = _PROVIDER_META[providerId];
    return meta.windows(capacity || {})
        .filter(([, window]) => window)
        .map(([label, window, defaultMinutes]) => ({
            label,
            window: defaultMinutes && !window.window_minutes
                ? {...window, window_minutes:defaultMinutes}
                : window,
        }));
}

function _usageFreshnessHtml() {
    if (Connection.ownsErrors()) return '';
    if (_usageFetchPromise) {
        return `<span id="usage-freshness" style="color:var(--accent-alt)">${T('updating…')}</span>`;
    }
    if (!_usageLastSuccessAt) return '';
    const ageMinutes = Math.floor((Date.now() - _usageLastSuccessAt) / 60000);
    const age = ageMinutes < 1 ? T('just now') : T('{min} min ago', {min: ageMinutes});
    if (_usageError) {
        return `<span id="usage-freshness" style="color:var(--warn)">${T('update error · data from {age}', {age})}</span>`;
    }
    const stale = Date.now() - _usageLastSuccessAt >= _USAGE_REFRESH_INTERVAL_MS;
    return `<span id="usage-freshness" style="color:${stale ? '#eab308' : '#64748b'}">${T('{status} {age}', {status: stale ? T('stale') : T('updated'), age})}</span>`;
}

function _renderUsageBarShell(bar, groups) {
    const warnHtml = (_usageError && !Connection.ownsErrors())
        ? `<span style="color:var(--warn)" title="${T('Using cached data')}">⚠️</span>`
        : '';
    // Gate chip sits right after the isolated profile (or last if hidden).
    const gateChip = window.QuotaPanel?.gateChipHtml?.() || '';
    const chipGroups = [...groups];
    if (gateChip) {
        const isolatedIdx = chipGroups.map(g =>
            String(g).includes('data-usage-compact-provider="isolated-claude"')
            || String(g).includes('data-usage-compact-provider="isolated-codex"')
            || String(g).includes('data-usage-compact-provider="isolated-antigravity"')
        ).lastIndexOf(true);
        chipGroups.splice(isolatedIdx >= 0 ? isolatedIdx + 1 : chipGroups.length, 0, gateChip);
    }
    bar.innerHTML = `<div class="usage-limits">${chipGroups.join('')}</div>`
        + `<div class="usage-actions">${warnHtml}${_usageFreshnessHtml()}</div>`;
}

function _isProviderDisabled(p) {
    return Array.isArray(_usageData && _usageData.disabled_providers)
        && _usageData.disabled_providers.includes(p);
}

function renderUsageBar() {
    const profBtn = document.getElementById('profiles-btn');
    if (profBtn) profBtn.style.display = _isProviderDisabled('claude') ? 'none' : '';
    const bar = document.getElementById('usage-bar');
    if (!bar) return;
    if (!_usageData) {
        if (_usageError) {
            if (Connection.ownsErrors()) {
                bar.innerHTML = '';
                bar.style.display = 'none';
                return;
            }
            bar.style.cssText = 'display:flex;align-items:center;padding:0 12px;height:28px;background:var(--surface);border-bottom:1px solid rgba(51,65,85,0.55);font-size:11px;color:var(--warn);flex-shrink:0';
            bar.textContent = T('⚠ Usage unavailable');
        } else {
            bar.innerHTML = '';
            bar.style.display = 'none';
        }
        return;
    }
    bar.style.cssText = 'display:flex;align-items:flex-start;gap:8px;padding:5px 12px;min-height:32px;height:auto;background:var(--surface);border-bottom:1px solid rgba(51,65,85,0.55);font-size:11px;color:var(--ink-muted);flex-shrink:0;overflow:visible;white-space:nowrap;cursor:pointer';
    bar.title = T('Click to refresh usage data');

    const a = _usageData.anthropic || {};
    const isolated = _usageData.isolated_claude || null;
    const isolatedCodex = _usageData.isolated_codex || null;
    const isolatedAgy = _usageData.isolated_antigravity || null;
    const cx = _usageData.codex || {};
    const gx = _usageData.grok || null;
    const groups = [];

    const _renderCompactProvider = (provider) => {
        const meta = _PROVIDER_META[provider.id];
        const color = _usageProviderAccent(provider.id);
        const title = T(provider.compactTitle || meta.compactTitle || meta.title);
        const titleHtml = `<span class="usage-provider-title" style="color:${color}">`
            + `<span class="usage-provider-dot" style="background:${color}" aria-hidden="true"></span>${title}</span>`;
        if (!provider.windows.length) {
            groups.push(
                `<span class="usage-provider-group" data-usage-compact-provider="${provider.id}">`
                + titleHtml
                + `<span class="usage-provider-values"><span class="usage-no-data">${_usageNoDataLabel()}</span></span>`
                + '</span>',
            );
            return;
        }
        const providerParts = [];
        for (const item of provider.windows) {
            const window = item.window;
            const windowMs = window.window_minutes * 60000;
            const rpNum = _resetPctNum(window.resets_at, windowMs);
            const c = _usageColor(window.utilization, rpNum);
            const utilRounded = Math.round(Number(window.utilization) || 0);
            if (provider.id === 'codex') {
                const showPrefix = provider.windows.length > 1 || Number(window.window_minutes) === 300;
                const prefixHtml = showPrefix
                    ? `<span class="usage-win-label">${windowLabel(window.window_minutes)}</span>`
                    : '';
                const normPct = rpNum != null ? Math.round(rpNum) : null;
                const normHtml = normPct != null && (utilRounded > 5 || showPrefix)
                    ? `<span class="usage-norm">(${T('norm {pct}%', {pct: normPct})})</span>`
                    : '';
                const shortCd = _formatShortCountdown(window.resets_at);
                const release = _quotaMapLaneRelease(window, provider.bucketId);
                const isBlocked = release.status === 'opens_in' || release.status === 'at_reset';
                const stopHtml = isBlocked
                    ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span class="usage-workers-stop" data-quota-blocked="true">${T('workers paused')}</span>`
                    : '';
                const tip = isBlocked
                    ? T('Over weekly pace ({util}% vs norm {norm}%). Ordinary workers wait for pace to cool down; orchestrators & Kesha work normally.', {
                        util: utilRounded, norm: normPct != null ? normPct : '—',
                    })
                    : (normPct != null ? T('Weekly pace OK ({util}% vs norm {norm}%).', {util: utilRounded, norm: normPct}) : '');
                providerParts.push(
                    `<span class="usage-win-item" title="${escHtml(tip)}">${prefixHtml}${_miniBar(window.utilization, isBlocked ? '#f87171' : c, 0, 56)}${normHtml}`
                    + `${shortCd ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span class="usage-reset-time">${shortCd}</span>` : ''}${stopHtml}</span>`,
                );
                continue;
            }
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(window.resets_at);
            const release = _quotaMapLaneStatusText(window, provider.bucketId);
            const headroom = _quotaMapLaneHeadroomText(window, provider.bucketId);
            const label = windowLabel(window.window_minutes);
            providerParts.push(
                `<span class="usage-win-item"><span class="usage-win-label">${label}</span>${_miniBar(window.utilization, c, 0, 56)}${rp}`
                + `${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}`
                + `${headroom ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span data-quota-headroom="true">${headroom}</span>` : release ? `<span class="usage-agy-sep" aria-hidden="true">·</span>${release}` : ''}</span>`,
            );
        }
        groups.push(
            `<span class="usage-provider-group" data-usage-compact-provider="${provider.id}">`
            + titleHtml
            + `<span class="usage-provider-values">${providerParts.join('<span class="usage-win-sep" aria-hidden="true"></span>')}</span>`
            + '</span>',
        );
    };

    // 1st: Antigravity (Gemini + visually distinct Claude/3P)
    if (_hasAntigravityUsage()) {
        const parts = _antigravityUsageBuckets().map(_antigravityCompactBucket);
        groups.push(
            '<span class="usage-provider-group" data-usage-compact-provider="antigravity">'
            + '<span class="usage-provider-title" style="color:var(--provider-google-antigravity)">'
            + '<span class="usage-provider-dot" style="background:var(--provider-google-antigravity)" aria-hidden="true"></span>Antigravity</span>'
            + `<span class="usage-provider-values">${parts.join('')}</span></span>`,
        );
    }

    // 2nd: Codex (and Codex Spark when present)
    const codexProviders = [
        {id:'codex', bucketId:'codex', windows:_usageProviderWindows('codex', cx)},
        {id:'codex-spark', bucketId:'codex_spark', windows:_usageProviderWindows('codex', cx.spark), compactTitle:'Codex Spark'},
    ].filter(provider => !_isProviderDisabled('codex') && provider.windows.length);
    for (const provider of codexProviders) _renderCompactProvider(provider);

    // 3rd: isolated Claude profile
    if (isolated || _usageData.isolated_claude_configured) {
        const accent = _usageProviderAccent('isolated-claude');
        const titleHtml = `<span class="usage-provider-title" style="color:${accent}">`
            + `<span class="usage-provider-dot" style="background:${accent}" aria-hidden="true"></span>${escHtml(_isolatedClaudeLabel(_usageData))}</span>`;
        const isolatedParts = [];
        const isolatedFh = isolated?.five_hour;
        if (isolatedFh && typeof isolatedFh.utilization === 'number' && Number.isFinite(isolatedFh.utilization)) {
            const rpNum = _resetPctNum(isolatedFh.resets_at, 5 * 3600000);
            const c = _usageColor(isolatedFh.utilization, rpNum);
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(isolatedFh.resets_at);
            isolatedParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T('5h')}</span>${_miniBar(isolatedFh.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
        }
        const isolatedSd = isolated?.seven_day;
        if (isolatedSd && typeof isolatedSd.utilization === 'number' && Number.isFinite(isolatedSd.utilization)) {
            const rpNum = _resetPctNum(isolatedSd.resets_at, 7 * 86400000);
            const c = _usageColor(isolatedSd.utilization, rpNum);
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(isolatedSd.resets_at);
            isolatedParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T('7d')}</span>${_miniBar(isolatedSd.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
        }
        if (!isolatedParts.length) {
            // V-1495: недоступные данные — явное «нет данных», не ноль: ноль
            // читается как «квота свободна».
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-claude">'
                + titleHtml
                + `<span class="usage-provider-values"><span class="usage-no-data">${_usageNoDataLabel()}</span></span>`
                + '</span>',
            );
        } else {
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-claude">'
                + titleHtml
                + `<span class="usage-provider-values">${isolatedParts.join('<span class="usage-win-sep" aria-hidden="true"></span>')}</span>`
                + '</span>',
            );
        }
    }

    // 4th: isolated Codex profile
    if (isolatedCodex || _usageData.isolated_codex_configured) {
        const accent = _usageProviderAccent('isolated-codex');
        const titleHtml = `<span class="usage-provider-title" style="color:${accent}">`
            + `<span class="usage-provider-dot" style="background:${accent}" aria-hidden="true"></span>${escHtml(_isolatedCodexLabel(_usageData))}</span>`;
        const isolatedCodexParts = [];
        const icFh = isolatedCodex?.five_hour;
        if (icFh && typeof icFh.utilization === 'number' && Number.isFinite(icFh.utilization)) {
            const fhMins = Number(icFh.window_minutes) || 300;
            const rpNum = _resetPctNum(icFh.resets_at, fhMins * 60000);
            const c = _usageColor(icFh.utilization, rpNum);
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(icFh.resets_at);
            isolatedCodexParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T(windowLabel(fhMins))}</span>${_miniBar(icFh.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
        }
        const icSd = isolatedCodex?.seven_day;
        if (icSd && typeof icSd.utilization === 'number' && Number.isFinite(icSd.utilization)) {
            const sdMins = Number(icSd.window_minutes) || 10080;
            const rpNum = _resetPctNum(icSd.resets_at, sdMins * 60000);
            const c = _usageColor(icSd.utilization, rpNum);
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(icSd.resets_at);
            isolatedCodexParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T(windowLabel(sdMins))}</span>${_miniBar(icSd.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
        }
        if (!isolatedCodexParts.length) {
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-codex">'
                + titleHtml
                + `<span class="usage-provider-values"><span class="usage-no-data">${_usageNoDataLabel()}</span></span>`
                + '</span>',
            );
        } else {
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-codex">'
                + titleHtml
                + `<span class="usage-provider-values">${isolatedCodexParts.join('<span class="usage-win-sep" aria-hidden="true"></span>')}</span>`
                + '</span>',
            );
        }
    }

    // 5th: isolated Antigravity profile
    if (isolatedAgy || _usageData.isolated_antigravity_configured) {
        const accent = _usageProviderAccent('isolated-antigravity');
        const titleHtml = `<span class="usage-provider-title" style="color:${accent}">`
            + `<span class="usage-provider-dot" style="background:${accent}" aria-hidden="true"></span>${escHtml(_isolatedAntigravityLabel(_usageData))}</span>`;
        const isolatedAgyParts = [];
        for (const [win, defaultMins, fixedLabel] of [
            [isolatedAgy?.five_hour, 300, null],
            [isolatedAgy?.seven_day, 10080, null],
            [isolatedAgy?.third_party_five_hour, 300, '3P 5h'],
            [isolatedAgy?.third_party_seven_day, 10080, '3P 7d'],
        ]) {
            if (!win || typeof win.utilization !== 'number' || !Number.isFinite(win.utilization)) continue;
            const mins = Number(win.window_minutes) || defaultMins;
            const rpNum = _resetPctNum(win.resets_at, mins * 60000);
            const c = _usageColor(win.utilization, rpNum);
            const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
            const cd = _resetCountdown(win.resets_at);
            const lbl = fixedLabel || T(windowLabel(mins));
            isolatedAgyParts.push(`<span class="usage-win-item"><span class="usage-win-label">${lbl}</span>${_miniBar(win.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
        }
        if (!isolatedAgyParts.length) {
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-antigravity">'
                + titleHtml
                + `<span class="usage-provider-values"><span class="usage-no-data">${_usageNoDataLabel()}</span></span>`
                + '</span>',
            );
        } else {
            groups.push(
                '<span class="usage-provider-group" data-usage-compact-provider="isolated-antigravity">'
                + titleHtml
                + `<span class="usage-provider-values">${isolatedAgyParts.join('<span class="usage-win-sep" aria-hidden="true"></span>')}</span>`
                + '</span>',
            );
        }
    }

    // Secondary / optional providers (shown only when enabled)
    const claudeParts = [];
    const fh = a.five_hour;
    if (fh) {
        const rpNum = _resetPctNum(fh.resets_at, 5 * 3600000);
        const c = _usageColor(fh.utilization, rpNum);
        const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
        const cd = _resetCountdown(fh.resets_at);
        const lock = _weekLockInfo();
        claudeParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T('5h')}</span>${_miniBar(fh.utilization, c, lock ? lock.locked : 0, 56)}${lock ? _weekLockLabel(lock) : ''}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}</span>`);
    }
    const sd = a.seven_day;
    if (sd) {
        const rpNum = _resetPctNum(sd.resets_at, 7 * 86400000);
        const c = _usageColor(sd.utilization, rpNum);
        const rp = rpNum != null ? `<span class="usage-norm">(${_resetPctText(rpNum)}%)</span>` : '';
        const cd = _resetCountdown(sd.resets_at);
        const release = _quotaMapLaneStatusText(sd, 'anthropic');
        const headroom = _quotaMapLaneHeadroomText(sd, 'anthropic');
        claudeParts.push(`<span class="usage-win-item"><span class="usage-win-label">${T('7d')}</span>${_miniBar(sd.utilization, c, 0, 56)}${rp}${cd ? `<span class="usage-reset-time">${cd}</span>` : ''}${headroom ? `<span class="usage-agy-sep" aria-hidden="true">·</span><span data-quota-headroom="true">${headroom}</span>` : release ? `<span class="usage-agy-sep" aria-hidden="true">·</span>${release}` : ''}</span>`);
    }
    if (!_isProviderDisabled('claude') && claudeParts.length) {
        const claudeColor = _usageProviderAccent('claude');
        groups.push(
            '<span class="usage-provider-group" data-usage-compact-provider="claude">'
            + `<span class="usage-provider-title" style="color:${claudeColor}"><span class="usage-provider-dot" style="background:${claudeColor}" aria-hidden="true"></span>Claude</span>`
            + `<span class="usage-provider-values">${claudeParts.join('<span class="usage-win-sep" aria-hidden="true"></span>')}</span>`
            + '</span>',
        );
    }

    if (!_isProviderDisabled('grok')) {
        _renderCompactProvider({id:'grok', bucketId:'grok', windows:_usageProviderWindows('grok', gx), showUnavailable:true});
    }

    _renderUsageBarShell(bar, groups);

    {
        let tip = null, showTimer = null, hideTimer = null;
        const hideTip = () => {
            clearTimeout(showTimer);
            clearTimeout(hideTimer);
            if (tip) { tip.remove(); tip = null; }
        };
        let focusProvider = '';
        const showTip = (anchor, delay = 200) => {
            clearTimeout(hideTimer);
            const anchorEl = anchor instanceof Element ? anchor : bar;
            showTimer = setTimeout(async () => {
                if (tip?.isConnected) return;
                document.getElementById('usage-popover')?.remove();
                const _a = _usageData?.anthropic || {};
                const _isolated = _usageData?.isolated_claude || null;
                const _isolatedCodex = _usageData?.isolated_codex || null;
                const _isolatedAgy = _usageData?.isolated_antigravity || null;
                const _c = _usageData?.codex || {};
                const _g = _usageData?.grok || null;
                const _o = _usageData?.orchestra || {};
                const _row = (label, val, color) => `<div style="display:flex;justify-content:space-between"><span>${label}</span><span style="color:${color || '#cbd5e1'}">${val}</span></div>`;
                const _windowBlock = (window, label, accent) => {
                    const windowMs = window.window_minutes * 60000;
                    const cd = _resetCountdown(window.resets_at);
                    const pace = _paceIndicator(window.utilization, window.resets_at, windowMs);
                    const eta = _etaToLimit(window.utilization, window.resets_at, windowMs);
                    const rpNum = _resetPctNum(window.resets_at, windowMs);
                    let html = `<div style="margin-bottom:9px"><div style="color:${accent};font-weight:600;margin-bottom:2px">${T('{label} window', {label})}</div>`;
                    html += _row(T('Used'), `${_formatPercent(window.utilization)}%`, window.utilization >= 80 ? '#ef4444' : window.utilization >= 50 ? '#eab308' : '#22c55e');
                    if (cd) html += _row(T('Reset in'), cd, '#64748b');
                    // Weekly window lives in days — "in 3d 21h" doesn't read as a moment in time.
                    if (window.window_minutes >= 1440) {
                        const krsk = _krskReset(window.resets_at);
                        if (krsk) html += _row(T('Reset (Krasnoyarsk)'), krsk, '#64748b');
                    }
                    if (rpNum != null) html += _row(T('Window progress'), `${_resetPctText(rpNum)}%`, '#64748b');
                    html += _row(T('Deviation'), pace, null);
                    if (eta) html += _row(T('Limit in'), eta, null);
                    return html + '</div>';
                };
                let h = '';
                const claudeMeta = _PROVIDER_META.claude;
                let claudeHtml = '';
                if (!_isProviderDisabled('claude')) {
                    claudeHtml = '<section data-usage-provider="claude" style="min-width:0">';
                    claudeHtml += `<div style="color:${_usageProviderAccent('claude')};font-weight:700;margin-bottom:7px">${T(claudeMeta.usageTitle)}</div>`;
                    for (const item of _usageProviderWindows('claude', _a)) {
                        claudeHtml += _windowBlock(item.window, T(item.label), claudeMeta.windowAccent);
                    }
                    claudeHtml += `<div data-usage-history="${claudeMeta.historyProviders.join(',')}"></div></section>`;
                }

                const codexMeta = _PROVIDER_META.codex;
                const codexProviders = [
                    {title:codexMeta.usageTitle, accent:_usageProviderAccent('codex'), windowAccent:codexMeta.windowAccent, windows:_usageProviderWindows('codex', _c).map(item => item.window)},
                    {title:'⚡ GPT-5.3-Codex-Spark', accent:'var(--model-spark)', windowAccent:'var(--model-spark-soft)', windows:_usageProviderWindows('codex', _c.spark).map(item => item.window)},
                ].filter(provider => provider.windows.length);
                let codexHtml = '<section data-usage-provider="codex" style="min-width:0">';
                for (const provider of codexProviders) {
                    codexHtml += `<div data-codex-block="${provider.accent === 'var(--model-spark)' ? 'spark' : 'main'}" style="border-bottom:1px solid rgba(51,65,85,0.45);padding-bottom:4px;margin-bottom:7px">`;
                    codexHtml += `<div style="color:${provider.accent};font-weight:700;margin-bottom:5px">${T(provider.title)}</div>`;
                    for (const window of provider.windows) {
                        codexHtml += _windowBlock(window, T(windowLabel(window.window_minutes)), provider.windowAccent);
                    }
                    codexHtml += '</div>';
                }
                codexHtml += `<div data-usage-history="${codexMeta.historyProviders.join(',')}"></div></section>`;

                const grokMeta = _PROVIDER_META.grok;
                const grokWindows = _usageProviderWindows('grok', _g);
                let grokHtml = '<section data-usage-provider="grok" style="min-width:0">';
                grokHtml += `<div style="color:${_usageProviderAccent('grok')};font-weight:700;margin-bottom:7px">${T(grokMeta.usageTitle)}</div>`;
                if (grokWindows.length) {
                    for (const item of grokWindows) {
                        grokHtml += _windowBlock(item.window, T(windowLabel(item.window.window_minutes)), grokMeta.windowAccent);
                    }
                    grokHtml += `<div data-usage-history="${grokMeta.historyProviders.join(',')}"></div>`;
                } else {
                    grokHtml += `<div style="color:var(--ink-dim);font-style:italic">${T('Limit data unavailable')}</div>`;
                }
                grokHtml += '</section>';

                let antigravityHtml = '';
                if (_hasAntigravityUsage()) {
                    antigravityHtml = '<section data-usage-provider="antigravity" style="min-width:0">'
                        + '<div style="color:var(--provider-google-antigravity);font-weight:700;margin-bottom:7px">Antigravity</div>';
                    for (const {id, label, provider, tone, windows} of _antigravityUsageBuckets()) {
                        const bucketColor = `var(--quota-${provider.replaceAll('_', '-')})`;
                        antigravityHtml += `<div class="usage-agy-details usage-agy-details-${tone}" data-antigravity-bucket="${id}"><b style="color:${bucketColor}">${label}</b>`;
                        for (const {key, period, sample} of windows) {
                            const reading = sample
                                ? _windowBlock(sample, period, bucketColor)
                                    + _antigravityReset(sample) + _antigravityGateLabel(key)
                                : `<div>${period} · ${T('Данные лимита недоступны')}</div>`;
                            antigravityHtml += `<div data-agy-window="${key}">${reading}</div>`;
                        }
                        antigravityHtml += `</div>`;
                    }
                    antigravityHtml += '<div data-usage-history="antigravity_gemini,antigravity_3p"></div></section>';
                }

                const isolatedMeta = _PROVIDER_META['isolated-claude'];
                let isolatedHtml = '';
                if (_isolated || _usageData?.isolated_claude_configured) {
                    const isolatedWindows = _usageProviderWindows('isolated-claude', _isolated)
                        .filter(item => typeof item.window?.utilization === 'number' && Number.isFinite(item.window.utilization));
                    isolatedHtml = '<section data-usage-provider="isolated-claude" style="min-width:0">';
                    isolatedHtml += `<div style="color:${_usageProviderAccent('isolated-claude')};font-weight:700;margin-bottom:7px">${escHtml(_isolatedClaudeLabel(_usageData))}</div>`;
                    if (isolatedWindows.length) {
                        for (const item of isolatedWindows) {
                            isolatedHtml += _windowBlock(item.window, T(item.label), isolatedMeta.windowAccent);
                        }
                    } else {
                        const errReason = _usageData?.isolated_claude_error;
                        isolatedHtml += `<div style="color:var(--ink-dim);font-style:italic">${escHtml(errReason || T('Limit data unavailable'))}</div>`;
                    }
                    isolatedHtml += `<div data-usage-history="${isolatedMeta.historyProviders.join(',')}"></div></section>`;
                }

                const isolatedCodexMeta = _PROVIDER_META['isolated-codex'];
                let isolatedCodexHtml = '';
                if (_isolatedCodex || _usageData?.isolated_codex_configured) {
                    const isolatedCodexWindows = _usageProviderWindows('isolated-codex', _isolatedCodex)
                        .filter(item => typeof item.window?.utilization === 'number' && Number.isFinite(item.window.utilization));
                    isolatedCodexHtml = '<section data-usage-provider="isolated-codex" style="min-width:0">';
                    isolatedCodexHtml += `<div style="color:${_usageProviderAccent('isolated-codex')};font-weight:700;margin-bottom:7px">${escHtml(_isolatedCodexLabel(_usageData))}</div>`;
                    if (isolatedCodexWindows.length) {
                        for (const item of isolatedCodexWindows) {
                            isolatedCodexHtml += _windowBlock(item.window, T(item.label), isolatedCodexMeta.windowAccent);
                        }
                    } else {
                        const errReason = _usageData?.isolated_codex_error;
                        isolatedCodexHtml += `<div style="color:var(--ink-dim);font-style:italic">${escHtml(errReason || T('Limit data unavailable'))}</div>`;
                    }
                    isolatedCodexHtml += `<div data-usage-history="${isolatedCodexMeta.historyProviders.join(',')}"></div></section>`;
                }

                const isolatedAgyMeta = _PROVIDER_META['isolated-antigravity'];
                let isolatedAgyHtml = '';
                if (_isolatedAgy || _usageData?.isolated_antigravity_configured) {
                    const isolatedAgyWindows = _usageProviderWindows('isolated-antigravity', _isolatedAgy)
                        .filter(item => typeof item.window?.utilization === 'number' && Number.isFinite(item.window.utilization));
                    isolatedAgyHtml = '<section data-usage-provider="isolated-antigravity" style="min-width:0">';
                    isolatedAgyHtml += `<div style="color:${_usageProviderAccent('isolated-antigravity')};font-weight:700;margin-bottom:7px">${escHtml(_isolatedAntigravityLabel(_usageData))}</div>`;
                    if (isolatedAgyWindows.length) {
                        for (const item of isolatedAgyWindows) {
                            isolatedAgyHtml += _windowBlock(item.window, T(item.label), isolatedAgyMeta.windowAccent);
                        }
                    } else {
                        const errReason = _usageData?.isolated_antigravity_error;
                        isolatedAgyHtml += `<div style="color:var(--ink-dim);font-style:italic">${escHtml(errReason || T('Limit data unavailable'))}</div>`;
                    }
                    isolatedAgyHtml += `<div data-usage-history="${isolatedAgyMeta.historyProviders.join(',')}"></div></section>`;
                }

                const orMeta = _usageData?.openrouter || null;
                let orHtml = '';
                if (orMeta && !_isProviderDisabled('harness')) {
                    orHtml = '<section data-usage-provider="openrouter" style="min-width:0">';
                    orHtml += `<div style="color:var(--provider-openrouter);font-weight:700;margin-bottom:7px">${T('OpenRouter (free)')}</div>`;
                    if (!orMeta.available) {
                        orHtml += `<div style="color:var(--ink-dim);font-style:italic">${escHtml(orMeta.reason || T('Data unavailable'))}</div>`;
                    } else {
                        const d = orMeta.daily || {}, m = orMeta.minute || {};
                        orHtml += _row(T('Daily'), `${d.count}/${d.limit}`, '#cbd5e1');
                        orHtml += _row(T('Minute'), `${m.count}/${m.limit}`, '#cbd5e1');
                        orHtml += _row(T('Count source'), T('local'), '#64748b');
                        const rec = orMeta.reconciliation;
                        if (rec) {
                            orHtml += `<div style="margin-top:4px;color:var(--ink-muted)">${T('Yesterday ({day}): provider {provider}, local {local}, Δ {delta}', {day: escHtml(rec.day), provider: rec.provider_requests, local: rec.local_requests, delta: rec.delta})}</div>`;
                            const bs = rec.local_by_status || {};
                            const parts = Object.keys(bs).map(k => `${k}×${bs[k]}`).join(', ');
                            if (parts) orHtml += `<div style="color:var(--ink-dim);font-size:10px">${T('Local attempts yesterday: {parts}', {parts: escHtml(parts)})}</div>`;
                        }
                    }
                    orHtml += '</section>';
                }

                h += focusProvider
                    ? '<div id="usage-sparkline-slot" class="usage-tip-grid usage-tip-single" style="display:block">'
                    : '<div id="usage-sparkline-slot" class="usage-tip-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px">';
                const hubMeta = _PROVIDER_META.hub;
                const hubHtml = '<section data-usage-provider="hub" style="min-width:0">'
                    + `<div style="color:${_usageProviderAccent('hub')};font-weight:700;margin-bottom:7px">${T(hubMeta.usageTitle)}</div>`
                    + `<div data-usage-hub-pool style="color:var(--ink-dim);font-style:italic">${T('Loading…')}</div></section>`;
                h += antigravityHtml
                    + (_isProviderDisabled('codex') ? '' : codexHtml)
                    + isolatedHtml
                    + isolatedCodexHtml
                    + isolatedAgyHtml
                    + orHtml
                    + claudeHtml
                    + (_isProviderDisabled('grok') ? '' : grokHtml)
                    + (_isProviderDisabled('hub') ? '' : hubHtml) + '</div>';
                if (typeof _o.total_cost_usd === 'number') {
                    h += '<div style="border-top:1px solid rgba(51,65,85,0.5);padding-top:6px;margin-top:4px">';
                    h += _row(T('💰 Cost'), `${MODEL_COST_CURRENCY}${_o.total_cost_usd.toLocaleString(orchLocale(), {minimumFractionDigits: 0, maximumFractionDigits: 0})}`, '#22c55e');
                    if (typeof _usageData.voice_cost_usd === 'number') {
                        h += `<div style="font-size:10px">${_row(T('🎤 Voice'), `${MODEL_COST_CURRENCY}${_usageData.voice_cost_usd.toLocaleString(orchLocale(), {minimumFractionDigits: 2, maximumFractionDigits: 2})}`, '#94a3b8')}</div>`;
                    }
                    // Subscription price comes from SUBSCRIPTION_COST (.env). Not set — no row:
                    // hardcoded constant was already wrong, and among calculated numbers a fake
                    // one is indistinguishable from real.
                    if (_usageData.subscription_cost) {
                        h += _row(T('Subscription'), escHtml(_usageData.subscription_cost), '#64748b');
                    }
                    h += '</div>';
                }
                if (typeof _o.agents_count === 'number') {
                    h += `<div style="border-top:1px solid rgba(51,65,85,0.5);padding-top:6px;margin-top:4px">📈 ${T('Agents')}: <span style="color:var(--ink-body)">${_o.agents_count}</span></div>`;
                }
                tip = document.createElement('div');
                tip.id = 'usage-popover';
                tip.dataset.focus = focusProvider;
                const focusSection = {gemini: 'antigravity', '3p': 'antigravity', 'codex-spark': 'codex'}[focusProvider] || focusProvider;
                const charts = ['gemini', '3p', 'codex', 'claude'].includes(focusProvider)
                    ? window.QuotaPanel?.providerPanelHtml?.(focusProvider, true) : '';
                if (charts) {
                    tip.classList.add('usage-popover-charts');
                    tip.innerHTML = `<div id="usage-sparkline-slot">
                        <section data-usage-provider="${focusSection}" class="usage-provider-focused">${charts}</section>
                    </div>`;
                } else if (!focusProvider) {
                    tip.innerHTML = '<div class="usage-view-tabs"></div>'
                        + `<div>${h}</div><div hidden></div>`;
                    _initUsageTabs(...tip.children);
                } else {
                    tip.innerHTML = h;
                    _focusUsagePopover(tip, focusProvider);
                    const focused = tip.querySelector(`[data-usage-provider="${focusSection}"]`);
                    if (focused) {
                        focused.classList.add('usage-provider-focused');
                        const panel = window.QuotaPanel?.providerPanelHtml?.(focusProvider) || '';
                        if (panel) focused.insertAdjacentHTML('beforeend', panel);
                    }
                }
                const rect = anchorEl.getBoundingClientRect();
                tip.style.setProperty('--usage-anchor-left', `${rect.left}px`);
                tip.style.setProperty('--usage-top', `${rect.bottom + 6}px`);
                document.body.appendChild(tip);
                if (!charts) {
                    _loadSparkline(tip);
                    _loadHubPool(tip);
                }
                tip.addEventListener('click', (event) => event.stopPropagation());
            }, delay);
        };
        // The freshness label opens the overview. Provider chips retain their focused charts.
        window.openUsageOverview = () => {
            hideTip();
            document.getElementById('usage-popover')?.remove();
            window.QuotaPanel?.closePopover?.();
            focusProvider = '';
            showTip(bar, 0);
        };
        const freshness = bar.querySelector('#usage-freshness');
        if (freshness && !window.matchMedia('(max-width: 768px)').matches) {
            freshness.setAttribute('role', 'button');
            freshness.tabIndex = 0;
            freshness.title = T('Usage & Limits');
            freshness.addEventListener('keydown', event => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    window.openUsageOverview();
                }
            });
        }
        // Every provider chip opens the same rich popover, focused on that provider.
        bar.querySelectorAll('[data-usage-compact-provider]').forEach((chip) => {
            chip.setAttribute('role', 'button');
            chip.setAttribute('tabindex', '0');
            const open = (event) => {
                event.preventDefault();
                event.stopPropagation();
                const id = chip.dataset.usageCompactProvider;
                if (id === 'gate') {
                    hideTip();
                    document.getElementById('usage-popover')?.remove();
                    window.QuotaPanel?.togglePopover?.(chip);
                    return;
                }
                window.QuotaPanel?.closePopover?.();
                const existing = document.getElementById('usage-popover');
                if (existing) {
                    const same = existing.dataset.focus === id;
                    existing.remove();
                    tip = null;
                    if (same) return;
                }
                hideTip();
                focusProvider = id;
                showTip(chip, 0);
            };
            chip.addEventListener('click', open);
            chip.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') open(event);
            });
        });
        // Gemini and Claude/3P buckets inside the Antigravity chip each own a popover.
        const bucketFocus = {'gemini-weekly': 'gemini', '3p-weekly': '3p'};
        bar.querySelectorAll('.usage-agy-bucket[data-antigravity-bucket]').forEach((bucket) => {
            const id = bucketFocus[bucket.dataset.antigravityBucket];
            if (!id) return;
            bucket.setAttribute('role', 'button');
            bucket.setAttribute('tabindex', '0');
            bucket.dataset.usageFocus = id;
            const open = (event) => {
                event.preventDefault();
                event.stopPropagation();
                window.QuotaPanel?.closePopover?.();
                const existing = document.getElementById('usage-popover');
                if (existing) {
                    const same = existing.dataset.focus === id;
                    existing.remove();
                    tip = null;
                    if (same) return;
                }
                hideTip();
                focusProvider = id;
                showTip(bucket, 0);
            };
            bucket.addEventListener('click', open);
            bucket.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') open(event);
            });
        });
    }
}

// A chip popover shows exactly one provider: drop every other section, the cost footer
// and (for Gemini / Claude/3P / Codex lanes) the sibling lane blocks.
function _focusUsagePopover(tip, focus) {
    const sectionId = {gemini: 'antigravity', '3p': 'antigravity', 'codex-spark': 'codex'}[focus] || focus;
    tip.querySelectorAll('section[data-usage-provider]').forEach((node) => {
        if (node.dataset.usageProvider !== sectionId) node.remove();
    });
    Array.from(tip.children).forEach((node) => {
        if (node.id !== 'usage-sparkline-slot') node.remove();
    });
    const section = tip.querySelector(`section[data-usage-provider="${sectionId}"]`);
    if (!section) return;
    const agyBucket = {gemini: 'gemini-weekly', '3p': '3p-weekly'}[focus];
    if (agyBucket) {
        section.querySelectorAll('[data-antigravity-bucket]').forEach((node) => {
            if (node.dataset.antigravityBucket !== agyBucket) node.remove();
        });
        section.querySelector('[data-usage-history]')?.setAttribute(
            'data-usage-history', focus === 'gemini' ? 'antigravity_gemini' : 'antigravity_3p');
    }
    if (focus === 'codex' || focus === 'codex-spark') {
        section.querySelectorAll('[data-codex-block]').forEach((node) => {
            if ((node.dataset.codexBlock === 'spark') !== (focus === 'codex-spark')) node.remove();
        });
    }
}

// Hub pool: /api/usage/hub-pool is cached on the server for 5 minutes and redacted there
// (no account ids or e-mails), so the card only formats what it is given.
function _hubPoolWindowHtml(window) {
    const used = Number(window.used_pct);
    const hasUsed = Number.isFinite(used);
    const left = hasUsed ? Math.max(0, Math.min(100, 100 - used)) : null;
    const color = left == null ? '#64748b' : left < 20 ? '#ef4444' : left < 50 ? '#eab308' : '#22c55e';
    const name = window.label || window.kind || '';
    const reset = window.resets_at ? _resetCountdown(window.resets_at) : '';
    return `<div style="display:flex;justify-content:space-between;gap:8px"><span>${escHtml(String(name))}</span>`
        + `<span style="color:${color}">${left == null ? '–' : _formatPercent(left) + '% ' + T('left')}`
        + `${reset ? ` <span style="color:#64748b">· ${T('Reset in')} ${escHtml(reset)}</span>` : ''}</span></div>`;
}

function _hubPoolHtml(pool) {
    if (!pool || !pool.available) {
        return `<div style="color:var(--ink-dim);font-style:italic">${T('Hub pool unavailable')}</div>`;
    }
    let html = '';
    for (const id of ['claude', 'codex', 'grok']) {
        const p = pool.providers?.[id];
        if (!p) continue;
        html += `<div data-usage-hub-provider="${id}" style="margin-bottom:9px">`
            + `<div style="color:var(--provider-hub);font-weight:600;margin-bottom:2px">${escHtml(id)} · ${T('{usable}/{total} accounts usable', {usable: p.usable, total: p.accounts})}</div>`;
        html += (p.windows || []).map(_hubPoolWindowHtml).join('')
            || `<div style="color:var(--ink-dim);font-style:italic">${T('Limit data unavailable')}</div>`;
        const credits = p.reset_credits;
        if (credits && Number(credits.available) > 0) {
            html += `<div style="color:#64748b">${T('Reset credits')}: ${escHtml(String(credits.available))}</div>`;
        }
        html += '</div>';
    }
    return html || `<div style="color:var(--ink-dim);font-style:italic">${T('Hub pool unavailable')}</div>`;
}

async function _loadHubPool(tipEl) {
    const slot = tipEl.querySelector('[data-usage-hub-pool]');
    if (!slot) return;
    let pool = null;
    try {
        pool = await api('/api/usage/hub-pool', { timeoutMs: 30000 });
    } catch (e) { /* shown as unavailable below */ }
    if (!slot.isConnected) return;
    slot.style.cssText = '';
    slot.innerHTML = _hubPoolHtml(pool);
}

let _sparkData = null, _sparkDataTs = 0, _sparkPeriodIdx = {}, _sparkError = '', _sparkStepMin = 5;
let _sparkOldestTs = '';
// Грузим ровно то, что рисуем: график показывает один период якорного окна, а самое
// длинное окно у провайдеров — 7 суток. История растёт вечно, и тянуть её целиком
// значит вернуться к тому же таймауту через пару лет. Остальное приезжает по клику ◀.
const _SPARK_VIEW_HOURS = 168;

function _sparkMessage(slot, text, isError) {
    slot.innerHTML = `<div style="font-size:10px;color:${isError ? '#eab308' : '#475569'};font-style:italic"></div>`;
    slot.firstChild.textContent = text;
}

// Имя с префиксом _spark: app.js уже держит глобальный _fetchHistory(name, scope)
// и грузится ПОСЛЕ usage.js, поэтому его объявление перекрывало это.
async function _sparkFetch(until) {
    // Общий таймаут api() = 5 с выбран для мелких ответов и обрывался раньше этого
    // запроса (год в 5-минутной сетке — 4.36 МБ), а падение пряталось за пустым catch.
    const query = until
        ? `hours=${_SPARK_VIEW_HOURS}&until=${encodeURIComponent(until)}`
        : `hours=${_SPARK_VIEW_HOURS}`;
    const history = await api(`/api/usage/history?${query}`, { timeoutMs: 30000 });
    if (!Array.isArray(history?.rows)) {
        throw new Error(T('response without rows: {history}', {history: JSON.stringify(history).slice(0, 80)}));
    }
    _sparkStepMin = Number(history.step_minutes) || 5;
    _sparkOldestTs = history.oldest_ts || '';
    return history.rows;
}

// Есть ли на сервере снимки старше самого старого загруженного.
function _sparkHasOlder() {
    if (!_sparkOldestTs || !_sparkData?.length) return false;
    // Через Date, а не сравнением строк: смешать «+00:00» и «Z» достаточно, чтобы
    // лексикографический порядок соврал, а стрелка исчезла или зациклилась.
    return new Date(_sparkData[0].ts) > new Date(_sparkOldestTs);
}

// Cache sparkline data for 5 minutes — tooltip opens frequently, avoid hammering /api/usage/history
async function _loadSparkline(tipEl) {
    const slots = [...tipEl.querySelectorAll('[data-usage-history]')];
    if (!slots.length) return;
    const now = Date.now();
    if (!_sparkData || now - _sparkDataTs >= 300000) {
        try {
            _sparkData = await _sparkFetch('');
            _sparkDataTs = now;
            _sparkError = '';
        } catch (e) {
            _sparkData = null;
            _sparkError = T('{name}: {message}', {name: e?.name || T('Error'), message: e?.message || T('no message')});
            console.error(`usage history fetch failed: ${_sparkError}`);
        }
    }
    if (!Array.isArray(_sparkData) || _sparkData.length < 1) {
        // Previously "Collecting data..." hung in all cases — both when collection
        // hadn't started and when the request failed. These are different things.
        const why = _sparkError
            ? T('History failed to load — {error}', {error: _sparkError})
            : T('No snapshots yet: chart appears after two measurements in one window');
        slots.forEach(slot => _sparkMessage(slot, why, Boolean(_sparkError)));
        return;
    }
    _sparkPeriodIdx = {};
    slots.forEach(slot => {
        const providerFilter = new Set(slot.dataset.usageHistory.split(','));
        _renderSparklines(slot, providerFilter);
    });
}

function _historyProviders(row) {
    if (row?.providers && typeof row.providers === 'object') return row.providers;
    const windows = [];
    // null в колонке = источник не ответил (#150). `Number(null)` даёт 0, и окно
    // с нулём нарисовало бы провал в пол там, где данных нет вовсе
    const pct = value => (value == null || value === '' || !Number.isFinite(Number(value)))
        ? null : Number(value);
    const fiveHour = pct(row?.five_hour_pct);
    const sevenDay = pct(row?.seven_day_pct);
    if (fiveHour !== null && (row.five_hour_resets_at || fiveHour === 0)) {
        windows.push({id:'five_hour', label:'5h', utilization:fiveHour,
            window_minutes:300, resets_at:row.five_hour_resets_at || null});
    }
    if (sevenDay !== null && (row.seven_day_resets_at || sevenDay === 0)) {
        windows.push({id:'seven_day', label:'7d', utilization:sevenDay,
            window_minutes:10080, resets_at:row.seven_day_resets_at || null});
    }
    return windows.length ? {anthropic:{label:'Claude', windows}} : {};
}

function _usageHistorySeries(data) {
    const series = new Map();
    for (const row of data) {
        for (const [providerId, provider] of Object.entries(_historyProviders(row))) {
            for (const window of provider.windows || []) {
                if (!Number.isFinite(Number(window.utilization)) || !Number(window.window_minutes)) continue;
                const key = `${providerId}:${window.id}`;
                if (!series.has(key)) {
                    series.set(key, {
                        key, providerId, providerLabel: provider.label || providerId,
                        windowId: window.id, windowLabel: window.label || windowLabel(window.window_minutes),
                        points: [],
                    });
                }
                series.get(key).points.push({
                    ts: row.ts,
                    utilization: Number(window.utilization),
                    resets_at: window.resets_at || null,
                    window_minutes: Number(window.window_minutes),
                });
            }
        }
    }
    return [...series.values()];
}

function _usagePeriods(series) {
    const raw = [];
    let current = [];
    for (const point of series.points) {
        const prev = current[current.length - 1];
        const resetChanged = prev?.resets_at && point.resets_at &&
            Math.abs(new Date(point.resets_at) - new Date(prev.resets_at)) > 3600000;
        const durationChanged = prev && prev.window_minutes !== point.window_minutes;
        if (current.length && (resetChanged || durationChanged)) {
            raw.push(current);
            current = [];
        }
        current.push(point);
    }
    if (current.length) raw.push(current);
    return raw.map(period => {
        const latest = period[period.length - 1];
        if (!latest?.resets_at) return period;
        const start = new Date(latest.resets_at).getTime() - latest.window_minutes * 60000;
        return period.filter(point => new Date(point.ts).getTime() >= start);
    }).filter(period => period.length >= 2);
}

function _seriesPointsForPeriod(series, anchorPeriod) {
    if (!anchorPeriod?.length) return [];
    const start = new Date(anchorPeriod[0].ts).getTime();
    const end = new Date(anchorPeriod[anchorPeriod.length - 1].ts).getTime();
    return series.points.filter(point => {
        const ts = new Date(point.ts).getTime();
        return ts >= start && ts <= end;
    });
}

function _renderSparklines(slot, providerFilter = null) {
    const data = _sparkData;
    if (!data || data.length < 1) return;
    const PL = 28, PR = 12, W = 280, H = 50, gw = W - PL - PR, gh = H;
    const DAYS = T('Sun Mon Tue Wed Thu Fri Sat').split(' ');
    // Линии в SVG-атрибутах: нужен вычисленный цвет, var() туда не подставится.
    const providerColors = {
        anthropic: [cssToken('--provider-anthropic', '#94a3b8'), cssToken('--provider-anthropic-soft', '#94a3b8')],
        isolated_claude: [cssToken('--provider-isolated-claude', '#c084fc'), cssToken('--provider-isolated-claude-soft', '#e9d5ff')],
        isolated_codex: [cssToken('--provider-isolated-codex', '#34d399'), cssToken('--provider-isolated-codex-soft', '#a7f3d0')],
        isolated_antigravity: [cssToken('--provider-isolated-antigravity', '#22d3ee'), cssToken('--provider-isolated-antigravity-soft', '#a5f3fc')],
        codex: [cssToken('--provider-openai', '#94a3b8'), cssToken('--provider-openai-soft', '#94a3b8')],
        codex_spark: [cssToken('--model-spark', '#94a3b8'), cssToken('--model-spark-soft', '#94a3b8')],
        antigravity_gemini: [cssToken('--quota-antigravity-gemini'), cssToken('--quota-antigravity-gemini-5h')],
        antigravity_3p: [cssToken('--quota-antigravity-3p'), cssToken('--quota-antigravity-3p-5h')],
        grok: [cssToken('--provider-x-ai', '#94a3b8'), cssToken('--ink-muted', '#94a3b8')],
    };

    const mkSvg = (pts, idealPts, color, guides) => {
        const allV = [...pts.map(p=>p.v), ...idealPts.map(p=>p.v)];
        let yMin = Math.floor(Math.min(...allV)), yMax = Math.ceil(Math.max(...allV));
        if (yMax - yMin < 5) { yMin = Math.max(0, yMin - 3); yMax = yMin + 6; }
        const yRange = yMax - yMin || 1;
        const yOf = (p) => gh - ((Math.min(p.v, 100) - yMin) / yRange) * gh;
        const toStr = (arr) => arr.map(p => `${(PL + p.t * gw).toFixed(1)},${yOf(p).toFixed(1)}`).join(' ');
        // Точка с gap открывает новый отрезок: между ней и предыдущей снимков не
        // было, и одна полилиния через дырку нарисовала бы выдуманные данные.
        const segments = (arr) => {
            const out = [];
            for (const p of arr) {
                if (p.gap || !out.length) out.push([]);
                out[out.length - 1].push(p);
            }
            return out;
        };
        const totalH = H + 14;
        let s = `<svg width="${W}" height="${totalH}" viewBox="0 0 ${W} ${totalH}" style="display:block">`;
        s += `<text x="${PL - 3}" y="8" text-anchor="end" fill="#64748b" font-size="9">${yMax}%</text>`;
        s += `<text x="${PL - 3}" y="${gh - 1}" text-anchor="end" fill="#64748b" font-size="9">${yMin}%</text>`;
        for (const guide of guides) {
            const mx = PL + guide.t * gw;
            const lx = Math.max(PL + 12, Math.min(W - 14, mx));
            s += `<line x1="${mx}" y1="0" x2="${mx}" y2="${gh}" stroke="rgba(100,116,139,0.3)" stroke-width="0.5"/>`;
            s += `<text x="${lx}" y="${H + 11}" text-anchor="middle" fill="#64748b" font-size="8">${guide.label}</text>`;
        }
        for (const seg of segments(idealPts)) {
            if (seg.length >= 2) s += `<polyline points="${toStr(seg)}" fill="none" stroke="#475569" stroke-width="1" stroke-dasharray="4 3" stroke-linejoin="round" opacity="0.6"/>`;
        }
        for (const seg of segments(pts)) {
            if (seg.length >= 2) s += `<polyline points="${toStr(seg)}" fill="none" stroke="${color}" stroke-width="1.5" stroke-linejoin="round"/>`;
            else s += `<circle cx="${(PL + seg[0].t * gw).toFixed(1)}" cy="${yOf(seg[0]).toFixed(1)}" r="${pts.length === 1 ? 3 : 1.5}" fill="${color}"/>`;
        }
        s += '</svg>';
        return s;
    };

    const getGuides = (slice) => {
        if (slice.length < 2) return [];
        const t0 = new Date(slice[0].ts).getTime(), tN = new Date(slice[slice.length-1].ts).getTime();
        const range = tN - t0 || 1;
        const step = range > 36 * 3600000 ? 86400000 : range > 8 * 3600000 ? 6 * 3600000 : 3600000;
        const guides = [];
        for (let at = Math.ceil(t0 / step) * step; at < tN; at += step) {
            const date = new Date(at);
            const label = step === 86400000
                ? DAYS[date.getDay()]
                : `${String(date.getHours()).padStart(2, '0')}:00`;
            guides.push({t:(at - t0) / range, label});
        }
        return guides;
    };

    // Сервер отдаёт сетку с известным шагом и не выдаёт точку там, где снимков
    // не было. Значит соседи дальше шага = провал в данных, а не редкая выборка.
    const gapMs = _sparkStepMin * 1.5 * 60000;

    const mkPts = (slice, providerId = '') => {
        if (!slice.length) return { pts: [], ideal: [] };
        const t0 = new Date(slice[0].ts).getTime(), tN = new Date(slice[slice.length-1].ts).getTime();
        const range = tN - t0 || 1;
        const continuous = String(providerId || '').startsWith('antigravity_');
        const pts = [], ideal = [];
        let prevMs = null;
        let prevResetMs = null;
        for (const point of slice) {
            const ms = new Date(point.ts).getTime();
            const t = (ms - t0) / range;
            const timeGap = prevMs !== null && ms - prevMs > gapMs;
            const resetMs = point.resets_at ? new Date(point.resets_at).getTime() : null;
            const resetChanged = prevResetMs !== null && resetMs !== null && Math.abs(resetMs - prevResetMs) > 600000;
            prevMs = ms;
            prevResetMs = resetMs;
            const gap = continuous ? false : timeGap;
            const idealGap = continuous ? resetChanged : timeGap;
            pts.push({t, v:point.utilization, gap});
            if (!point.resets_at) { ideal.push({t, v:0, gap: idealGap}); continue; }
            const windowMs = point.window_minutes * 60000;
            const remain = resetMs - ms;
            ideal.push({t, v:Math.max(0, Math.min(100, (windowMs - remain) / windowMs * 100)), gap: idealGap});
        }
        return { pts, ideal };
    };

    const grouped = new Map();
    for (const series of _usageHistorySeries(data)) {
        if (!grouped.has(series.providerId)) grouped.set(series.providerId, []);
        grouped.get(series.providerId).push(series);
    }
    // Порядок серий задаёт цвет из палитры. Без сортировки он зависел от того, какое
    // окно попалось в первой строке данных: подгрузили старый кусок, где 5h ещё не
    // было, — и 5h с 7d менялись местами и цветами прямо под курсором.
    for (const providerSeries of grouped.values()) {
        providerSeries.sort((a, b) =>
            (a.points[0]?.window_minutes || 0) - (b.points[0]?.window_minutes || 0));
    }
    let html = '';
    for (const [providerId, providerSeries] of grouped) {
        if (providerFilter && !providerFilter.has(providerId)) continue;
        const palette = providerColors[providerId] || ['#c084fc', '#f0abfc'];
        // The longest window owns period navigation. Shorter windows use the
        // same time slice, so Claude 5h and 7d always describe one selected week.
        const anchorSeries = providerSeries.reduce((longest, series) =>
            series.points[0]?.window_minutes > longest.points[0]?.window_minutes ? series : longest
        );
        const periods = _usagePeriods(anchorSeries);
        if (!periods.length) continue;
        const periodIdx = Math.max(0, Math.min(_sparkPeriodIdx[anchorSeries.key] || 0, periods.length - 1));
        _sparkPeriodIdx[anchorSeries.key] = periodIdx;
        const anchorPeriod = periods[periods.length - 1 - periodIdx];
        // Стрелка живёт, даже когда загруженные периоды кончились: следующий приедет
        // по клику. Иначе ленивая загрузка выглядела бы как потеря истории.
        const hasOlder = periodIdx < periods.length - 1 || _sparkHasOlder();
        const hasNewer = periodIdx > 0;
        const anchorMinutes = anchorSeries.points[0]?.window_minutes || 0;
        const periodLabel = periodIdx === 0
            ? 'current'
            : anchorMinutes >= 10080
                ? `${periodIdx}w ago`
                : `${periodIdx} period${periodIdx === 1 ? '' : 's'} ago`;
        html += `<div style="border-top:1px solid rgba(51,65,85,0.45);padding-top:7px;margin-top:7px">`;
        html += `<div style="font-size:10px;color:${palette[0]};font-weight:700;letter-spacing:.04em;margin-bottom:4px">${escHtml(providerSeries[0].providerLabel)} history</div>`;
        providerSeries.forEach((series, index) => {
            const period = _seriesPointsForPeriod(series, anchorPeriod);
            if (!period?.length) return;
            const isAnchor = series.key === anchorSeries.key;
            const color = palette[index % palette.length];
            const current = period[period.length - 1].utilization;
            const points = mkPts(period, providerId);
            const older = isAnchor && hasOlder
                ? `<span data-spark-nav="older" data-spark-key="${series.key}" data-spark-periods="${periods.length}" style="cursor:pointer;color:var(--ink-dim)">◀</span>`
                : isAnchor ? '<span style="color:var(--surface-2)">◀</span>' : '';
            const newer = isAnchor && hasNewer
                ? `<span data-spark-nav="newer" data-spark-key="${series.key}" style="cursor:pointer;color:var(--ink-dim)">▶</span>`
                : isAnchor ? '<span style="color:var(--surface-2)">▶</span>' : '';
            html += `<div data-usage-series="${series.key}" style="margin-bottom:5px"><div style="font-size:10px;display:flex;align-items:center;gap:4px">${older}<span style="color:${color};font-weight:600">${T(series.windowLabel)}</span><span style="color:var(--ink-dim)">${_formatPercent(current)}% · ${periodLabel}</span>${newer}</div>`;
            html += `<div style="font-size:8px;color:var(--ink-ghost);margin-bottom:2px">${T('━ usage ┈ ideal pace')}</div>${mkSvg(points.pts, points.ideal, color, getGuides(period))}</div>`;
        });
        html += '</div>';
    }
    if (!html) {
        // Data exists but no chart for THIS provider. Previously the same
        // "Collecting data..." was shown for both no-data-at-all and no-data-for-Codex,
        // making them indistinguishable.
        const hasPoints = [...grouped.keys()].some(id => !providerFilter || providerFilter.has(id));
        // Exactly the FIRST snapshot OVERALL, not the first loaded: with lazy loading
        // data[0] is the current chunk boundary, so "tracking since" would be a lie.
        const since0 = _sparkOldestTs || data[0]?.ts;
        const firstTs = since0 ? new Date(since0) : null;
        const since = firstTs && !isNaN(firstTs)
            ? T(' Tracking since {date}.', {date: firstTs.toLocaleDateString(orchLocale())})
            : '';
        slot.innerHTML = '<div style="font-size:10px;color:var(--ink-ghost);font-style:italic"></div>';
        slot.firstChild.textContent = hasPoints
            ? T('Not enough points: chart needs ≥2 measurements in one window.{since}', {since})
            : T('This provider has no history.{since}', {since});
        return;
    }
    slot.innerHTML = html;
    slot.querySelectorAll('[data-spark-nav]').forEach(button => {
        button.addEventListener('click', async event => {
            event.stopPropagation();
            const key = button.dataset.sparkKey;
            const delta = button.dataset.sparkNav === 'older' ? 1 : -1;
            const idx = Math.max(0, (_sparkPeriodIdx[key] || 0) + delta);
            _sparkPeriodIdx[key] = idx;
            const loaded = Number(button.dataset.sparkPeriods) || 1;
            if (delta > 0 && idx >= loaded - 1 && _sparkHasOlder()) {
                _sparkMessage(slot, T('Loading previous period…'), false);
                try {
                    _sparkData = (await _sparkFetch(_sparkData[0].ts)).concat(_sparkData);
                } catch (e) {
                    _sparkError = T('{name}: {message}', {name: e?.name || T('Error'), message: e?.message || T('no message')});
                    console.error(`usage history chunk failed: ${_sparkError}`);
                    _sparkMessage(slot, T('Previous period failed to load — {error}', {error: _sparkError}), true);
                    return;
                }
            }
            _renderSparklines(slot, providerFilter);
        });
    });
}

// Снимок с прошлой загрузки страницы. Без него первый недошедший `/api/usage` на дырявом
// канале давал «⚠ Usage unavailable» — не потому, что данных нет, а потому, что их негде
// было взять: память пуста, пока не ответит сеть.
function _restoreUsageSnapshot() {
    if (_usageData) return;
    const snapshot = snapshotLoad('usage');
    if (!snapshot) return;
    _usageData = snapshot.data;
    _usageLastSuccessAt = snapshot.ts;
}

async function fetchUsage({manual = false} = {}) {
    if (_usageFetchPromise) return _usageFetchPromise;
    _usageLastFetchStartedAt = Date.now();
    _usageFetchPromise = (async () => {
        try {
            const [usage] = await Promise.allSettled([
                // Provider refresh may legitimately spend up to 10s each on Anthropic,
                // Codex and Grok. Cached values stay visible while this single request
                // runs; the generic 2s×3 retry policy only multiplies the same refresh.
                api('/api/usage', {timeoutMs: 30000}),
            ]);
            // `/api/usage` — единственный владелец provider refresh. Карта читает уже
            // обновлённый кеш, иначе два параллельных GET снова увидят старую точку.
            const [quotaMap] = await Promise.allSettled([
                typeof _fetchQuotaMapShared === 'function'
                    ? _fetchQuotaMapShared()
                    : api('/api/usage/quota-map'),
            ]);
            // Keep last valid quotaMap on transient failure so #usage-bar chips do not flash/jump.
            if (quotaMap.status === 'fulfilled' && quotaMap.value) {
                _quotaMapData = quotaMap.value;
            }
            if (usage.status === 'fulfilled') {
                _usageData = usage.value;
                _usageError = false;
                _usageConsecutiveFails = 0;
                _usageEverSucceeded = true;
                _usageLastSuccessAt = Date.now();
                snapshotSave('usage', _usageData);
                Connection.clear('usage');
            } else {
                _usageError = true;
                _usageConsecutiveFails += 1;
                if (!_usageData) _restoreUsageSnapshot();
                if (_usageData && (manual || !_usageEverSucceeded || _usageConsecutiveFails >= 2)) {
                    Connection.stale('usage', _usageLastSuccessAt);
                }
            }
            if (!_usageError && quotaMap.status !== 'fulfilled') {
                console.error(`quota-map fetch failed: ${quotaMap.reason && quotaMap.reason.message || 'unknown'}`);
            }
            if (_usageError) {
                const reason = usage.reason || null;
                const detail = reason instanceof Error
                    ? `${reason.name}: ${reason.message || '(no message)'}`
                    : String(reason);
                console.error(`Usage fetch failed: ${detail}`);
            }
        } catch (error) {
            _usageError = true;
            _usageConsecutiveFails += 1;
            const detail = error instanceof Error
                ? `${error.name}: ${error.message || '(no message)'}`
                : String(error);
            console.error(`Usage fetch failed: ${detail}`);
            // Своих данных ещё нет — показываем прошлые с меткой возраста вместо пустоты.
            _restoreUsageSnapshot();
            if (_usageData && (manual || !_usageEverSucceeded || _usageConsecutiveFails >= 2)) {
                Connection.stale('usage', _usageLastSuccessAt);
            }
        }
    })();
    // Only flash "updating…" immediately on explicit user click or when bar is empty;
    // silent background 2m polls update in-place on completion to avoid width/wrap flicker.
    if (manual || !_usageData) renderUsageBar();
    try {
        await _usageFetchPromise;
    } finally {
        _usageFetchPromise = null;
        renderUsageBar();
    }
}

function initUsageBar() {
    // Сперва снимок, потом сеть: полоса заполнена с первого кадра, а свежий ответ её
    // молча заменит. Обратный порядок показывал пустоту ровно на время запроса — на
    // канале юзера это 2-6 с, а при провале навсегда.
    _restoreUsageSnapshot();
    renderUsageBar();
    fetchUsage();
    const bar = document.getElementById('usage-bar');
    if (bar) {
        bar.addEventListener('click', (event) => {
            if (event.target.closest('[data-usage-compact-provider]')) return;
            if (event.target.closest('#usage-freshness') && !window.matchMedia('(max-width: 768px)').matches) {
                window.openUsageOverview?.();
                return;
            }
            if (_usageFetchPromise) return;
            if (Date.now() - _usageLastFetchStartedAt < _USAGE_CLICK_DEBOUNCE_MS) return;
            fetchUsage({manual: true});
        });
    }
    document.addEventListener('click', () => document.getElementById('usage-popover')?.remove());
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') document.getElementById('usage-popover')?.remove();
    });
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState !== 'visible') return;
        const lastRefresh = Math.max(_usageLastSuccessAt, _usageLastFetchStartedAt);
        if (Date.now() - lastRefresh >= _USAGE_REFRESH_INTERVAL_MS) fetchUsage();
    });
    // Full data refresh every 2 minutes; countdown rerender every minute (no API call)
    setInterval(fetchUsage, _USAGE_REFRESH_INTERVAL_MS);
    _usageCountdownInterval = setInterval(() => {
        if (_usageData) renderUsageBar();
        document.querySelectorAll('.hub-usage time').forEach(node => {
            const remaining = _formatShortCountdown(node.dateTime);
            if (remaining) node.textContent = remaining;
            else node.parentElement.hidden = true;
        });
    }, 60000);
}

// Both the overview and the mobile sheet keep their original quota nodes and handlers.
function _initUsageTabs(tabs, quotas, hub) {
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', T('Usage & Limits'));
    tabs.innerHTML = `<button role="tab" type="button" data-usage-view="quotas">${T('Quotas')}</button>
        <button role="tab" type="button" data-usage-view="hub">${T('Hub')}</button>`;
    const buttons = [...tabs.children];
    const select = view => {
        for (const button of buttons) {
            const selected = button.dataset.usageView === view;
            button.setAttribute('aria-selected', String(selected));
            button.tabIndex = selected ? 0 : -1;
        }
        quotas.hidden = view === 'hub';
        hub.hidden = !quotas.hidden;
        if (!hub.hidden) _loadHubUsagePanel(hub);
    };
    for (const button of buttons) {
        button.onclick = () => select(button.dataset.usageView);
        button.onkeydown = event => {
            if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
            event.preventDefault();
            const next = buttons.find(other => other !== button);
            next.focus();
            next.click();
        };
    }
    select('quotas');
    return select;
}

function _fetchHubUsage() {
    const src = document.getElementById('mobile-hub-usage')?.dataset.workerSrc;
    if (!src || !window.Worker) return api('/api/usage/hub', {timeoutMs: 8000});
    return new Promise(resolve => {
        const worker = new Worker(src);
        const finish = data => {
            clearTimeout(timer);
            worker.terminate();
            resolve(data);
        };
        const timer = setTimeout(() => finish(null), 10000);
        worker.onmessage = event => finish(event.data);
        worker.onerror = event => {
            event.preventDefault();
            finish(null);
        };
    });
}

async function _loadHubUsagePanel(container) {
    // A previous request may finish after a tab switch. Only update its own node.
    const panel = document.createElement('div');
    panel.className = 'hub-usage';
    panel.setAttribute('aria-live', 'polite');
    panel.textContent = T('Loading…');
    container.replaceChildren(panel);
    container.scrollTop = 0;
    try {
        const data = await _fetchHubUsage();
        if (!data) throw new Error('Hub unavailable');
        if (panel.isConnected) _renderHubUsagePanel(panel, data);
    } catch {
        panel.textContent = T('Hub data unavailable. Waiting for a server update.');
    }
}

function _renderHubUsagePanel(container, data) {
    const {spend, pools} = data;
    const week = T('Last 7d');
    const money = value => '$' + value.toLocaleString(orchLocale(), {
        minimumFractionDigits: 2, maximumFractionDigits: 2,
    });
    const turns = item => T('{n} turns', {n: item.turns.toLocaleString(orchLocale())});
    const kpi = (label, item) => `<div class="hub-kpi">
        <span>${label} · ${T('API equivalent')}</span>
        <div><strong>${money(item.cost_usd)}</strong> ${turns(item)}</div></div>`;
    const bar = pct => `<div class="hub-meter" aria-hidden="true"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></div>`;
    const ranking = (label, items, key) => `<section class="hub-card">
        <h3>${label} · ${week}</h3>
        ${items.map(item => `<div class="hub-rank">
            <div><span>${escHtml(item[key])}</span><b>${money(item.cost_usd)}</b> ${turns(item)}</div>
            ${bar(spend.last_7d.cost_usd ? 100 * item.cost_usd / spend.last_7d.cost_usd : 0)}
        </div>`).join('') || T('no data')}</section>`;
    const countdown = iso => Date.parse(iso) > Date.now()
        ? `<time datetime="${new Date(iso).toISOString()}">${_formatShortCountdown(iso)}</time>` : '';
    const windowRow = win => {
        const pct = win.used_pct;
        const known = Number.isFinite(pct);
        const minutes = win.window_minutes;
        const duration = minutes === 300 ? '5h' : minutes === 10080 ? '7d' : win.kind;
        const reset = countdown(win.resets_at);
        return `<div class="hub-window"><span>${escHtml(win.label || duration || '—')}</span>
            ${known ? bar(pct) : '<span></span>'}<b>${known ? _formatPercent(pct) + '%' : '—'}</b>
            <span title="${T('Reset in')}">${reset ? '↻ ' + reset : ''}</span></div>`;
    };
    const slotRow = slot => {
        const cooldown = countdown(slot.cooldown_until);
        const error = slot.error === 'Unavailable' ? T('Unavailable') : slot.error;
        return `<div class="hub-slot${slot.active ? ' hub-active' : ''}">
            <div class="hub-slot-title"><b>${escHtml(slot.id)}</b>
                ${slot.active ? `<span>${T('Active slot')}</span>` : ''}
                ${slot.plan ? `<small>${escHtml(slot.plan)}</small>` : ''}
                ${slot.rejected ? `<small class="hub-warning">${T('Rejected')}</small>` : ''}
                ${error ? `<small class="hub-warning">${escHtml(error)}</small>` : ''}
                ${cooldown ? `<small class="hub-warning">${T('Cooldown')} · ${cooldown}</small>` : ''}
            </div>${slot.windows.map(windowRow).join('')}</div>`;
    };
    const names = {antigravity: 'Antigravity', claude: 'Claude', codex: 'Codex', grok: 'Grok'};
    const cards = pools?.available ? Object.entries(names).map(([key, name]) =>
        `<section class="hub-card" data-hub-provider="${key}"><h3>${name}</h3>
         ${pools.providers[key]?.slots.map(slotRow).join('') || T('no data')}</section>`
    ).join('') : T('Hub pools temporarily unavailable');
    container.innerHTML = `<div class="hub-kpis">${kpi(T('24h'), spend.last_24h)}${kpi(week, spend.last_7d)}</div>
        <div class="hub-grid">${ranking(T('By model'), spend.by_model_7d, 'model')}
        ${ranking(T('By project'), spend.by_project_7d, 'project')}</div>
        <h3>${T('Hub pools')}</h3><div class="hub-grid">${cards}</div>`;
}
