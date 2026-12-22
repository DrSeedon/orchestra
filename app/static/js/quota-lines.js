window.QuotaPanel = (() => {
/* ============================================================================
 * Правило допуска по квоте — две линии расхода (#344).
 *
 * Панель НЕ считает правило: пороги, допуск и вердикты приходят готовыми из
 * /api/usage/quota-map (#343). Здесь только геометрия — перевод чисел сервера в
 * координаты SVG. Единственная местная формула — форма диагонали между узлами,
 * и она строится на константах rule.* того же ответа, а не на своей копии чисел.
 * ========================================================================== */

function _qlPlot(width, height, left, right, bottom) {
    const top = 18, plotWidth = width - left - right, plotHeight = height - top - bottom;
    return {
        width, height, left, top, plotWidth, plotHeight,
        x: t => left + t * plotWidth,
        y: pct => top + (1 - pct / 100) * plotHeight,
    };
}
const _QL_FULL_PLOT = _qlPlot(960, 470, 54, 20, 44);
const _QL_FOCUSED_PLOT = _qlPlot(440, 250, 44, 22, 38);
const _QL_SHORT_PLOT = _qlPlot(890, 202, 44, 24, 27);
const _QL_REFRESH_MS = 120000;
const _QL_RESET_HISTORY_HOURS = 252, _QL_RESET_HISTORY_STEP_MINUTES = 30;
const _QL_RESET_JUMP_MS = 3600000;
const _QL_RESET_HISTORY_CACHE_MS = 300000;
const _QL_KR_HOUR_FORMAT = new Intl.DateTimeFormat(orchLocale(), {
    timeZone: 'Asia/Krasnoyarsk', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

const _QL_PANELS = [
    {key: 'all', title: T('Pool quotas (7d)'), sub: T('0–100%'),
     buckets: ['codex', 'anthropic', 'antigravity_gemini', 'antigravity_argon', 'antigravity_3p']},
];

const _QL_POOL_NAMES = {
    codex: {short: 'Codex', limitName: 'Codex'},
    anthropic: {short: 'Claude', limitName: 'Claude'},
    antigravity_gemini: {short: 'Gemini', limitName: 'Gemini'},
    antigravity_argon: {short: 'Argon', limitName: 'Argon'},
    antigravity_3p: {short: 'Claude/3P', limitName: '3P'},
};

function _qlPoolMeta(bucketId) {
    return _QL_POOL_NAMES[bucketId] || {short: bucketId, limitName: bucketId};
}

function _qlPoolEntries(panel) {
    const disabledProviders = typeof window !== 'undefined' && Array.isArray(window._usageData?.disabled_providers)
        ? window._usageData.disabled_providers : [];
    const entries = [];
    const ids = panel.profileBucket ? [panel.profileBucket.bucket] : panel.buckets;
    for (const id of ids) {
        if (id === 'anthropic' && disabledProviders.includes('claude')) continue;
        if (id.startsWith('antigravity_') && disabledProviders.includes('antigravity')) continue;
        const bucket = panel.profileBucket || _qlBucket(id);
        if (!bucket) continue;
        // Skip anthropic when unconfigured/disabled and other 7d telemetry exists.
        if (id === 'anthropic' && !bucket.data_available) {
            const hasActivePeer = panel.buckets.some(otherId => otherId !== 'anthropic' && _qlBucket(otherId)?.data_available);
            if (hasActivePeer) continue;
        }
        // Skip retired Argon when it has no live telemetry.
        if (id === 'antigravity_argon' && !bucket.data_available) continue;
        const meta = panel.profileBucket ? {short: bucket.label} : _qlPoolMeta(id);
        const lanes = Array.isArray(bucket.lanes) ? bucket.lanes : [];
        const primaryLane = lanes.find(l => l.gated) || lanes[0] || {
            lane: panel.profileBucket ? 'profile' : id,
            label: meta.short, gated: false, blocked: false, release_status: 'no_data',
        };
        const blockedLanes = lanes.filter(l => l.blocked);
        const openLanes = lanes.filter(l => !l.blocked && l.release_status !== 'no_data');
        entries.push({
            bucket,
            lanes,
            primaryLane,
            blockedLanes,
            openLanes,
            short: meta.short,
            limitName: meta.limitName,
            point: _qlPoint(bucket),
        });
    }
    return entries;
}

// Stable server `reason_key` -> English template (the i18n dictionary key). The server's
// `reason` stays the ready English sentence for other consumers; the panel renders
// the template through T so the Russian locale reads Russian.
const _QL_REASONS = {
    hard_stop: "utilization {util}% is at or above the hard stop {hard_stop}% for lane '{lane}'",
    above_line: 'utilization {util}% is above the line limit {limit}% (norm {norm}% + tolerance {tolerance} pp)',
    no_reset_window: 'utilization {util}% is below the hard stop {hard_stop}%; the window has no parseable reset, so the line is not applied',
    within_line: 'utilization {util}% is at or below the line limit {limit}%',
    override_active: 'gate override active for {seconds} more seconds; utilization {util}% is below the hard stop {hard_stop}%',
    lane_not_gated: "lane '{lane}' is not gated by the line; utilization {util}% is below the hard stop {hard_stop}%",
    pool_exhausted: 'a pool window is exhausted (100%) until its reset at {reset_at}',
    outside_policy: '{label} is outside the subscription quota policy',
    observation_failed: 'quota observation failed: {error}',
    timestamp_missing: 'observation timestamp is missing or malformed',
    timestamp_future: 'observation timestamp is in the future',
    observation_stale: 'observation is stale',
    window_missing: 'deciding window is missing',
    utilization_missing: 'utilization is missing or malformed',
    antigravity_cooldown: 'Antigravity cooldown active until {until_krs} KRAT',
};

function _qlReasonText(lane) {
    const template = _QL_REASONS[lane?.reason_key];
    return template ? T(template, lane.reason_params || {}) : String(lane?.reason || '');
}

const _QL_NO_RULE = T('no data — server did not send rule constants');

let _quotaLinesData = null;
let _quotaLinesError = '';
let _quotaLinesOpen = false;
let _quotaLinesLast = null;  // last good quota map: the gate chip must not fall to «no data» on one failed refresh
let _quotaLinesFetchId = 0;
let _quotaPopoverAnchor = null;
let _quotaLinesTimer = null;
let _quotaResetHistory = null, _quotaResetHistoryAt = 0, _quotaResetHistoryPending = null;
let _quotaResetHistoryAttemptAt = 0;
// Server withholds subscription quotas outside owner mode: the panel has nothing to
// govern there, and "no data — owner_mode_only" read as a fault to outside users.
let _quotaLinesOwnerOnly = false;

// Цвет полосы = цвет её модели/пула из дизайн-системы (design-system.css). SVG-атрибуту
// нужен вычисленный цвет, поэтому cssToken, а не var().
const _QL_LANE_TOKENS = {sol: '--model-sol', luna: '--model-luna', spark: '--model-spark', claude: '--provider-anthropic'};
function _qlLaneColor(lane) {
    if (lane.startsWith('agy_')) {
        return cssToken(`--quota-antigravity-${lane.slice(4).replaceAll('_', '-')}`, '#e2e8f0');
    }
    return cssToken(_QL_LANE_TOKENS[lane] || '--ink', '#e2e8f0');
}

// Форма диагонали допуска между началом и концом окна. Значение В ТЕКУЩЕЙ точке
// берётся из lanes[].limit_pct сервера, а не отсюда, — иначе панель и гейт разойдутся.
// `lane` обязателен для полос с собственной формой: Sol — степенная кривая, Claude — day/night.
// Формула обязана совпадать с `line_limit` в app/quota_gate.py — расхождение здесь означает,
// что юзер видит на графике не тот порог, по которому его воркеров реально блокируют.
function _qlDayHoursBetween(startLocalHour, elapsedHours, dayStartHour) {
    const cumulative = position => {
        const fullDays = Math.floor(position / 24);
        const localHour = position - fullDays * 24;
        const dayLength = 24 - dayStartHour;
        return fullDays * dayLength + Math.min(dayLength, Math.max(0, localHour - dayStartHour));
    };
    return cumulative(startLocalHour + elapsedHours) - cumulative(startLocalHour);
}

function _qlClaudeDayNightLimit(t, rule, hardStop, windowMinutes, windowStartMs) {
    const minutes = Number.isFinite(windowMinutes) && windowMinutes > 0 ? windowMinutes : 10080;
    const spanHours = minutes / 60;
    let startHour = 14;
    if (Number.isFinite(windowStartMs)) {
        const parts = Object.fromEntries(_QL_KR_HOUR_FORMAT.formatToParts(new Date(windowStartMs))
            .map(part => [part.type, part.value]));
        startHour = Number(parts.hour) + Number(parts.minute) / 60 + Number(parts.second) / 3600;
    }
    const configuredDayStart = Number(rule.claude_day_start_hour);
    const dayStart = Number.isFinite(configuredDayStart)
        ? Math.min(23.999999, Math.max(0, configuredDayStart))
        : 8;
    const progress = Math.min(1, Math.max(0, t));
    const elapsedHours = progress * spanHours;
    const totalDay = _qlDayHoursBetween(startHour, spanHours, dayStart);
    const elapsedDay = _qlDayHoursBetween(startHour, elapsedHours, dayStart);
    const totalNight = spanHours - totalDay;
    const elapsedNight = elapsedHours - elapsedDay;
    const start = Number(rule.tolerance_start_pp);
    const rise = Math.max(0, hardStop - start);
    const nightShare = Math.min(1, Math.max(0, Number(rule.claude_night_quota_share)));
    const dayWeight = totalDay > 0 ? 1 - nightShare : 0;
    const nightWeight = totalNight > 0 ? nightShare : 0;
    const weightTotal = dayWeight + nightWeight;
    if (!weightTotal) return hardStop;
    const dayRate = totalDay ? rise * dayWeight / weightTotal / totalDay : 0;
    const nightRate = totalNight ? rise * nightWeight / weightTotal / totalNight : 0;
    const legacySlope = 100 + Number(rule.tolerance_end_pp) - start;
    const headroom = legacySlope * Number(rule.claude_weekly_shift_hours || 0) / spanHours;
    const limit = start + dayRate * elapsedDay + nightRate * elapsedNight + headroom;
    return Math.min(hardStop, limit);
}

function _qlLimitAt(t, rule, lane, windowMinutes = 10080, windowStartMs = null) {
    if (rule.codex_claude_pacing && ['sol', 'luna', 'spark'].includes(lane)) {
        return Math.min(_qlHardStop(rule, lane),
            _qlLimitAt(t, rule, 'claude', windowMinutes, windowStartMs));
    }
    const start = Number(rule.tolerance_start_pp), end = Number(rule.tolerance_end_pp);
    const exponent = Number(rule.curve_exponent) || 1;
    const hasDayNightShape = lane === 'claude'
        && rule.claude_night_quota_share != null
        && Number.isFinite(Number(rule.claude_night_quota_share));
    const hardStop = _qlHardStop(rule, lane);
    if (hasDayNightShape) {
        return _qlClaudeDayNightLimit(t, rule, hardStop, windowMinutes, windowStartMs);
    }
    const shiftHours = lane === 'claude' ? Number(rule.claude_weekly_shift_hours) : 0;
    const lineProgress = lane === 'claude' && Number.isFinite(shiftHours) ? t + shiftHours / 168 : t;
    const curved = lane && (rule.curved_lanes || []).includes(lane) && exponent > 1;
    const norm = (curved && lineProgress > 0) ? Math.pow(lineProgress, 1 / exponent) : lineProgress;
    return Math.min(hardStop, norm * 100 + start + (end - start) * lineProgress);
}

function _qlMonotoneLimitAt(t, rule, lane, windowMinutes, windowStartMs, history, atMs) {
    if (rule.codex_claude_pacing && ['sol', 'luna', 'spark'].includes(lane)) {
        return Math.min(_qlHardStop(rule, lane), _qlMonotoneLimitAt(
            t, rule, 'claude', windowMinutes, windowStartMs, history, atMs));
    }
    const current = _qlLimitAt(t, rule, lane, windowMinutes, windowStartMs);
    if (lane !== 'claude' || !Array.isArray(history)) return current;
    let limit = current;
    for (const event of history) {
        const effectiveAt = Number(event.effective_from) * 1000;
        const policy = event.policy;
        if (!Number.isFinite(effectiveAt) || effectiveAt > atMs
            || !policy || !(policy.gated_lanes || []).includes('claude')) continue;
        limit = Math.max(limit, _qlLimitAt(t, policy, lane, windowMinutes, windowStartMs));
    }
    return limit;
}

// Явные потолки владельца. Зеркало `QuotaPolicy.hard_stop_for`.
function _qlHardStop(rule, lane) {
    const hard = Number(rule.hard_stop_pct);
    const policyLane = lane.replace(/^(agy_.+)_5h$/, '$1');
    const defaultStop = policyLane.startsWith('agy_') ? Number(rule.antigravity_default_hard_stop_pct ?? hard) : hard;
    const laneHard = Number((rule.lane_hard_stop_pct || {})[policyLane] ?? defaultStop);
    return Number.isFinite(laneHard) ? Math.min(hard, laneHard) : hard;
}

function _qlRuleAt(ts, now, currentRule, history) {
    if (ts >= now || !Array.isArray(history) || history.length === 0) {
        return {policy: currentRule, effectiveFrom: 'current'};
    }
    let activeRule = currentRule;
    let effectiveFrom = 'current';
    for (const event of history) {
        const effectiveAtMs = Number(event.effective_from) * 1000;
        if (!Number.isFinite(effectiveAtMs) || effectiveAtMs > ts) break;
        if (event.policy && typeof event.policy === 'object') {
            activeRule = event.policy;
            effectiveFrom = String(event.effective_from);
        }
    }
    return {policy: activeRule, effectiveFrom};
}

function _qlBucket(bucketId) {
    return (_quotaLinesData?.buckets || []).find(b => b.bucket === bucketId) || null;
}

function _qlDurationFromSeconds(totalSeconds) {
    const rounded = Math.max(0, Math.round(Number(totalSeconds)));
    if (!Number.isFinite(rounded)) return '';
    const minutes = Math.floor((rounded % 3600) / 60);
    const hours = Math.floor((rounded % 86400) / 3600);
    const days = Math.floor(rounded / 86400);
    if (days > 0) return `${days}d ${hours}h ${minutes}m`;
    if (hours > 0) return `${hours}h ${minutes}m`;
    return `${minutes}m`;
}

function _qlReleaseText(lane) {
    const status = String(lane.release_status || '').trim();
    const seconds = Number(lane.release_in_seconds);
    const hasSeconds = Number.isFinite(seconds);

    if (status === 'opens_in') {
        return hasSeconds ? T('opens in {duration}', {duration: _qlDurationFromSeconds(seconds)}) : T('opens soon');
    }
    if (status === 'at_reset') {
        return hasSeconds
            ? T('opens at reset, in {duration}', {duration: _qlDurationFromSeconds(seconds)})
            : T('opens at reset');
    }
    if (status === 'no_data') {
        return T('no data');
    }
    return T('running');
}

function _qlLaneSummary(lane) {
    return _qlReleaseText(lane);
}

function _qlShortWait(lane) {
    const status = String(lane?.release_status || '').trim();
    const seconds = Number(lane?.release_in_seconds);
    if ((status === 'opens_in' || status === 'at_reset') && Number.isFinite(seconds)) {
        return T('in {duration}', {duration: _formatShortDuration(seconds)});
    }
    if (status === 'at_reset') return T('at reset');
    if (status === 'opens_in') return T('soon');
    return '';
}

function _qlAllLanes() {
    const activeIds = new Set(_QL_PANELS[0].buckets);
    const lanes = [];
    for (const bucket of (_quotaLinesData?.buckets || [])) {
        if (!activeIds.has(bucket.bucket)) continue;
        for (const lane of (bucket.lanes || [])) lanes.push(lane);
    }
    return lanes;
}

async function _qlLoadResetHistory() {
    const now = Date.now();
    if (_quotaResetHistory && now - _quotaResetHistoryAt < _QL_RESET_HISTORY_CACHE_MS) {
        return _quotaResetHistory;
    }
    if (_quotaResetHistoryPending) return _quotaResetHistoryPending;
    if (now - _quotaResetHistoryAttemptAt < _QL_RESET_HISTORY_CACHE_MS) return _quotaResetHistory;
    _quotaResetHistoryAttemptAt = now;
    _quotaResetHistoryPending = (async () => {
        const raw = await api(
            `/api/usage/history?hours=${_QL_RESET_HISTORY_HOURS}`,
            {timeoutMs: 5000},
        );
        const data = typeof raw === 'string' ? JSON.parse(raw) : raw;
        if (!Array.isArray(data?.rows)) throw new Error('usage history response has no rows');
        _quotaResetHistory = data;
        _quotaResetHistoryAt = Date.now();
        return data;
    })().catch(error => {
        console.warn(`quota reset history unavailable: ${error?.message || error}`);
        return _quotaResetHistory;
    }).finally(() => { _quotaResetHistoryPending = null; });
    return _quotaResetHistoryPending;
}

function _qlObservedWindowResets(history, bucketId, window) {
    if (!Array.isArray(history?.rows) || !window) return [];
    const expectedId = String(window.id || ''), expectedMinutes = Number(window.window_minutes);
    const maxGap = (Number(history.step_minutes) || _QL_RESET_HISTORY_STEP_MINUTES) * 2 * 60000;
    const resets = [];
    let previous = null;
    for (const row of history.rows) {
        const windows = row?.providers?.[bucketId]?.windows;
        const match = Array.isArray(windows)
            ? windows.find(item => String(item?.id || '') === expectedId)
                || windows.find(item => Number(item?.window_minutes) === expectedMinutes)
            : null;
        const ts = Date.parse(row?.ts);
        const utilization = match?.utilization;
        const resetAt = Date.parse(match?.resets_at);
        if (!match || !Number.isFinite(ts) || !Number.isFinite(utilization)
            || !Number.isFinite(resetAt) || Number(match.window_minutes) !== expectedMinutes) {
            previous = null;
            continue;
        }
        // The 30-min grid can skip the 0% sample (Codex 58% -> 0% -> 1% within one step),
        // so a forward jump of resets_at larger than its own jitter/drift also marks a reset.
        if (previous && ts - previous.ts <= maxGap && resetAt > previous.resetAt
            && (resetAt - previous.resetAt > _QL_RESET_JUMP_MS
                || (previous.utilization > 0 && utilization === 0))) {
            resets.push({at: ts, window_minutes: expectedMinutes, prev_resets_at: previous.resetAt});
        }
        previous = {ts, utilization, resetAt};
    }
    return resets;
}

// The gate measures progress against the resets_at it saw at that moment, so a cycle
// ended by an early reset is drawn up to the reset only, never stretched to the ceiling.
function _qlResetCycles(events, reset, duration, now) {
    const sorted = events.filter(e => Number.isFinite(Number(e.at)) && Number(e.at) <= now)
        .sort((a, b) => a.at - b.at);
    const cycles = [];
    const lead = sorted[0]?.prev_resets_at;
    if (Number.isFinite(lead)) cycles.push({start: lead - duration, end: sorted[0].at, windowStart: lead - duration});
    for (let i = 0; i < sorted.length; i++) {
        const nextEvent = sorted[i + 1];
        const resetAt = nextEvent ? nextEvent.prev_resets_at : reset;
        const end = nextEvent ? nextEvent.at : reset;
        if (Number.isFinite(resetAt) && end > sorted[i].at) {
            cycles.push({start: sorted[i].at, end, windowStart: resetAt - duration});
        }
    }
    return cycles;
}

function _qlApplyWindowResetHistory(data, history) {
    if (!Array.isArray(data?.buckets) || !Array.isArray(history?.rows)) return;
    for (const bucket of data.buckets) {
        bucket.timeline = bucket.timeline || {points: []};
        bucket.timeline.reset_events = _qlObservedWindowResets(
            history, bucket.history_provider || bucket.bucket, bucket.window,
        );
    }
}

function _qlParseTsMs(value) {
    if (value === null || value === undefined || value === '') return NaN;
    const num = Number(value);
    if (Number.isFinite(num)) return num * 1000;
    return Date.parse(String(value));
}

function _qlMonotoneTimelinePoints(points) {
    let previousReset = null;
    let peak = -Infinity;
    return points.map(point => {
        const reset = _qlParseTsMs(point.resets_at) / 1000;
        const utilization = Number(point.utilization);
        if (Number.isFinite(reset) && previousReset !== null && reset > previousReset) {
            peak = -Infinity;
        }
        if (Number.isFinite(reset)) previousReset = reset;
        peak = Math.max(peak, utilization);
        return {...point, utilization: peak};
    });
}

function _qlStepTimelineAcrossResets(points, isSparsePool) {
    if (!Array.isArray(points) || points.length < 2) return points || [];
    const out = [];
    for (let i = 0; i < points.length; i++) {
        const curr = points[i];
        const t2 = Number(curr.ts) * 1000;
        const u2 = Number(curr.utilization);
        if (!Number.isFinite(t2) || !Number.isFinite(u2)) continue;
        if (out.length > 0) {
            const prev = out[out.length - 1];
            const t1 = Number(prev.ts) * 1000;
            const u1 = Number(prev.utilization);
            const reset1 = _qlParseTsMs(prev.resets_at);
            const reset2 = _qlParseTsMs(curr.resets_at);
            const winMin = Number(curr.window_minutes ?? prev.window_minutes);
            const durMs = Number.isFinite(winMin) && winMin > 0 ? winMin * 60000 : NaN;
            const crossedReset = (
                (Number.isFinite(reset1) && reset1 > t1 && reset1 <= t2)
                || (Number.isFinite(reset1) && Number.isFinite(reset2) && reset2 - reset1 > _QL_RESET_JUMP_MS)
            );
            const largeGap = (t2 - t1) > 3600000;
            if (crossedReset && (isSparsePool || largeGap)) {
                const dropAt = (Number.isFinite(reset1) && reset1 > t1 && reset1 <= t2)
                    ? reset1
                    : (Number.isFinite(reset2) && Number.isFinite(durMs) && reset2 - durMs > t1 && reset2 - durMs <= t2)
                        ? reset2 - durMs
                        : t1;
                if (u1 > 0 && dropAt > t1) {
                    out.push({...prev, ts: dropAt / 1000, utilization: u1});
                }
                if (u1 > 0 || u2 > 0) {
                    out.push({...prev, ts: dropAt / 1000, utilization: 0});
                    const winStart2 = (Number.isFinite(reset2) && Number.isFinite(durMs))
                        ? reset2 - durMs : NaN;
                    const idleUntil = (Number.isFinite(winStart2) && winStart2 >= dropAt && winStart2 < t2)
                        ? winStart2
                        : dropAt;
                    if (idleUntil > dropAt) {
                        out.push({...curr, ts: idleUntil / 1000, utilization: 0});
                    }
                }
            }
        }
        out.push(curr);
    }
    return out;
}

function _qlLaneLabel(laneId) {
    const found = _qlAllLanes().find(lane => lane.lane === laneId);
    return T(found ? (found.label || laneId) : laneId);
}

// Hard-stop ceilings in words, including any explicit owner-set lane ceiling. Label
// must match the `ql-hard` lines on the chart — both use the same numbers.
function _qlCeilingText(rule) {
    const own = Object.entries(rule.lane_hard_stop_pct || {})
        .filter(([, pct]) => Number.isFinite(Number(pct)))
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([lane, pct]) => `${_qlLaneLabel(lane)} ${_formatPercent(pct)}%`);
    const common = `${_formatPercent(rule.hard_stop_pct)}%`;
    return own.length ? `${own.join(', ')}, ${T('others')} ${common}` : common;
}

// Gate state — first thing readable from the panel (#V-547). Previously the
// diagonal lifted from ALL lanes differed from a working rule only by an italic
// badge note, so two different modes looked identical on the panel.
// Source is server's `rule.gated_lanes`: panel doesn't decide who gets gated.
function _qlCompactCeilingRange(rule) {
    const stops = new Set([Number(rule.hard_stop_pct)]);
    for (const lane of _qlAllLanes()) {
        const s = _qlHardStop(rule, lane.lane);
        if (Number.isFinite(s)) stops.add(s);
    }
    const valid = [...stops].filter(Number.isFinite).sort((a, b) => a - b);
    if (!valid.length) return `${_formatPercent(rule.hard_stop_pct)}%`;
    return valid.length > 1
        ? `${_formatPercent(valid[0])}–${_formatPercent(valid[valid.length - 1])}%`
        : `${_formatPercent(valid[0])}%`;
}

function _qlGateState() {
    // Только настоящий обрыв/рестарт глушит вердикт; медленный ответ (degraded) — нет.
    const hardDown = ['restarting', 'recovering', 'offline'].includes(Connection.state?.phase);
    const rule = (_quotaLinesData || _quotaLinesLast)?.rule;
    if (hardDown || !rule || !Array.isArray(rule.gated_lanes)) {
        return {state: 'nodata', text: T('gate: no data'), title: ''};
    }
    const detailedCeilings = _qlCeilingText(rule);
    const compactCeiling = _qlCompactCeilingRange(rule);
    const left = Number(rule.override_seconds_left) || 0;
    if (left > 0) {
        const until = rule.override_until
            ? new Date(rule.override_until).toLocaleString(orchLocale())
            : T('{min} min', {min: Math.ceil(left / 60)});
        return {
            state: 'override',
            text: T('gate lifted until {until}', {until}),
            title: detailedCeilings,
        };
    }
    if (!rule.gated_lanes.length) {
        return {
            state: 'off',
            text: T('gate lifted · ceiling {ceiling}', {ceiling: compactCeiling}),
            title: detailedCeilings,
        };
    }
    const held = rule.gated_lanes.map(_qlLaneLabel);
    const free = _qlAllLanes()
        .filter(lane => !rule.gated_lanes.includes(lane.lane))
        .map(lane => T(lane.label || lane.lane));
    const title = `${held.join(', ')}${free.length ? ` · ${T('outside gate')}: ${free.join(', ')}` : ''} · ${detailedCeilings}`;
    return {
        state: 'on',
        text: T('gate ON · ceiling {ceiling}', {ceiling: compactCeiling}),
        title,
    };
}

function _qlTrace(bucket, plot) {
    const trace = bucket?.trace;
    const points = trace && Array.isArray(trace.points) ? trace.points : [];
    const cleaned = [];
    for (const point of points) {
        const util = Number(point?.utilization);
        const progress = Number(point?.progress);
        if (!Number.isFinite(util) || !Number.isFinite(progress)) continue;
        cleaned.push({
            util,
            progress: Math.max(0, Math.min(1, progress)),
            x: plot.x(Math.max(0, Math.min(1, progress))),
            y: plot.y(util),
        });
    }
    return cleaned;
}

function _qlTone(verdict) {
    return verdict.nodata ? 'ql-nodata' : verdict.blocked ? 'ql-verdict-blocked' : 'ql-verdict-open';
}

// Coordinates are SVG baselines. Reserve the second line before placing a
// point label, so both its title and its detail stay above the bottom axis.
function _qlPlaceY(preferred, rows, {gap = 16, detail = 0, upward = false, plot = _QL_FULL_PLOT} = {}) {
    const maxY = plot.top + plot.plotHeight - 8 - detail;
    const minY = plot.top + 12;
    const start = Math.min(maxY, Math.max(minY, preferred));
    const free = row => rows.every(used => Math.abs(used - row) >= gap);
    const direction = upward ? -1 : 1;
    for (const step of [direction, -direction]) {
        for (let row = start; row >= minY && row <= maxY; row += step) {
            if (!free(row)) continue;
            rows.push(row);
            return row;
        }
    }
    return start;
}

// Точка рисуется, только когда сервер сказал, что данные есть. utilization=0 при
// data_available=false — это «телеметрии нет», и молчаливый ноль соврал бы «всё чисто».
function _qlPoint(bucket) {
    if (!bucket || !bucket.data_available || !bucket.window) return null;
    const util = Number(bucket.window.utilization);
    if (!Number.isFinite(util)) return null;
    const progress = bucket.window.progress;
    return {
        util,
        progress: Number.isFinite(progress) ? Number(progress) : null,
        tolerance: Number.isFinite(bucket.tolerance_pp) ? Number(bucket.tolerance_pp) : null,
        fresh: bucket.fresh !== false,
    };
}

function _qlLanes(panel) {
    const lanes = [];
    for (const id of panel.buckets) {
        const bucket = _qlBucket(id);
        for (const lane of (bucket?.lanes || [])) lanes.push({...lane, bucketId: id, bucket});
    }
    return lanes;
}

function _qlTimelineSvg(panel, rule, plot = _QL_FULL_PLOT) {
    const compact = plot === _QL_FOCUSED_PLOT;
    const {width, height, left: plotLeft, top, plotWidth, plotHeight, y} = plot;
    const now = panel.profileBucket ? Date.now() : Date.parse(_quotaLinesData?.generated_at) || Date.now();
    const half = 84 * 60 * 60 * 1000;
    const from = now - half, to = now + half;
    const x = ts => plot.x((ts - from) / (to - from));
    const p = [];
    const day = 86400000, zoneOffset = 7 * 3600000;
    const firstLocalDay = Math.floor((from + zoneOffset) / day) * day - zoneOffset;
    for (let start = firstLocalDay; start < to; start += day) {
        const nightStart = start;
        const nightEnd = start + 8 * 3600000;
        const left = Math.max(from, nightStart), right = Math.min(to, nightEnd);
        if (right > left) p.push(`<rect class="ql-night" x="${x(left)}" y="${top}" width="${x(right)-x(left)}" height="${plotHeight}"/>`);
    }
    for (let pct = 0; pct <= 100; pct += compact ? 25 : 20) {
        p.push(`<line class="ql-grid" x1="${plotLeft}" y1="${y(pct)}" x2="${plotLeft + plotWidth}" y2="${y(pct)}"/>`);
        p.push(`<text class="ql-axis" x="${plotLeft - 10}" y="${y(pct) + 4}" text-anchor="end">${pct}%</text>`);
    }
    const tickFormat = new Intl.DateTimeFormat(orchLocale(), {
        timeZone: 'Asia/Krasnoyarsk', weekday: 'short', hour: '2-digit', hourCycle: 'h23',
        ...(compact ? {day: 'numeric'} : {}),
    });
    const twoHours = 2 * 3600000;
    const firstTick = Math.ceil((from + zoneOffset) / twoHours) * twoHours - zoneOffset;
    for (let tick = firstTick; tick <= to; tick += twoHours) {
        const tx = x(tick), parts = Object.fromEntries(tickFormat.formatToParts(new Date(tick)).map(part => [part.type, part.value]));
        const hour = Number(parts.hour);
        const nightBoundary = hour === 0 || (!compact && hour === 8);
        if (compact && !nightBoundary) continue;
        p.push(`<line class="ql-grid" data-ql-time-tick="${hour}" x1="${tx}" y1="${top}" x2="${tx}" y2="${top + plotHeight}"/>`);
        if (compact) {
            p.push(`<text class="ql-axis" x="${tx}" y="${top + plotHeight + 16}" text-anchor="middle">${_escHtml(parts.weekday)} ${_escHtml(parts.day)}</text>`);
        } else if (nightBoundary) {
            p.push(`<text class="ql-axis ql-time-boundary" data-ql-time-boundary="${hour}" x="${tx}" y="${top + plotHeight + 8}" text-anchor="middle"><tspan x="${tx}">${_escHtml(parts.weekday)}</tspan><tspan x="${tx}" dy="12">${_escHtml(parts.hour)}:00</tspan></text>`);
        } else if (hour % 4 === 0) {
            p.push(`<text class="ql-axis" data-ql-time-label="${hour}" x="${tx}" y="${top + plotHeight + 34}" text-anchor="middle">${_escHtml(parts.hour)}</text>`);
        }
    }

    const timelineEdgeLabels = [];
    const timelineLanes = new Set(_qlLanes(panel).map(lane => lane.lane));
    for (const event of (compact ? [] : _quotaLinesData?.rule_history || [])) {
        for (const lane of Object.keys(event.policy?.lane_hard_stop_pct || {})) timelineLanes.add(lane);
    }
    const hardPolicyCuts = panel.profileBucket ? [] : [from,
        ...(_quotaLinesData?.rule_history || []).map(event => Number(event.effective_from) * 1000)
            .filter(ts => Number.isFinite(ts) && ts > from && ts < to),
        ...(now > from && now < to ? [now] : []),
        to,
    ].sort((a, b) => a - b);
    const poolEntries = _qlPoolEntries(panel);
    for (let segment = 0; segment < hardPolicyCuts.length - 1; segment++) {
        const segmentLeft = hardPolicyCuts[segment], segmentRight = hardPolicyCuts[segment + 1];
        if (segmentRight <= segmentLeft) continue;
        const active = _qlRuleAt((segmentLeft + segmentRight) / 2, now, rule,
            _quotaLinesData?.rule_history);
        const stops = new Map();
        for (const lane of timelineLanes) {
            const stop = compact && active.policy.override_seconds_left > 0
                ? Number(active.policy.hard_stop_pct) : _qlHardStop(active.policy, lane);
            const key = String(stop);
            if (!stops.has(key)) stops.set(key, {stop, lanes: []});
            stops.get(key).lanes.push(lane);
        }
        const projected = segmentLeft >= now;
        for (const {stop, lanes} of stops.values()) {
            const uniqueLine = _formatPercent(stop);
            const common = Number(stop) === Number(active.policy.hard_stop_pct);
            const lane = lanes[0];
            const label = T('stop {pct}%', {pct: uniqueLine});
            p.push(`<line class="ql-hard ql-timeline-hard${projected ? ' ql-timeline-projection' : ''}" data-ql-timeline-hard="${uniqueLine}" x1="${x(segmentLeft)}" y1="${y(stop)}" x2="${x(segmentRight)}" y2="${y(stop)}"/>`);
            if (segmentRight === to) {
                const explanation = common
                    ? T('hard {pct}% — stop for lanes without own ceiling', {pct: uniqueLine})
                    : T('{label} — hard {pct}%', {label: _qlLaneLabel(lane), pct: uniqueLine});
                timelineEdgeLabels.push({text: label, title: explanation, y: y(stop) - 5, color: '#fdba74', stop: uniqueLine});
            }
        }
    }

    // Quota policy curves restart at each provider window boundary. Historical
    // intervals also split at the time each rule snapshot became effective.
    for (const entry of poolEntries) {
        const bucket = entry.bucket;
        const window = bucket.window;
        const reset = Date.parse(window?.resets_at);
        const duration = Number(window?.window_minutes) * 60000;
        if (!Number.isFinite(reset) || !(duration > 0)) continue;
        if (panel.profileBucket || bucket.bucket.startsWith('antigravity_')) {
            const color = bucket.color || _qlLaneColor(entry.primaryLane.lane);
            const resetTimes = [reset, ...(bucket.timeline?.reset_events || []).map(event => event.at)];
            for (const at of new Set(resetTimes)) {
                if (at < from || at > to) continue;
                p.push(`<line class="ql-agy-reset" data-ql-reset="${_usageAttribute(bucket.bucket)}" stroke="${color}" x1="${x(at)}" x2="${x(at)}" y1="${top}" y2="${top + plotHeight}"><title>${_escHtml(entry.short)} · ${_krskReset(new Date(at))}</title></line>`);
            }
        }
        const cycles = [];
        if (Array.isArray(bucket.timeline?.reset_events)
            && bucket.timeline.reset_events.length > 0) {
            cycles.push(..._qlResetCycles(bucket.timeline.reset_events, reset, duration, now));
        } else if (panel.profileBucket) {
            cycles.push({start: reset - duration, end: reset});
        } else {
            for (let end = reset; end - duration < to; end += duration) {
                cycles.push({start: end - duration, end});
            }
            for (let end = reset - duration; end > from; end -= duration) {
                cycles.push({start: end - duration, end});
            }
        }
        for (const {start, end, windowStart} of cycles) {
            const span = duration;
            const left = Math.max(from, start), right = Math.min(to, end);
            if (right <= left) continue;
            const progressAt = ts => Math.max(0, Math.min(1, (ts - (windowStart ?? start)) / span));
            if (panel.profileBucket) {
                p.push(`<line class="ql-diag" data-ql-weekly-pace x1="${x(left)}" y1="${y(progressAt(left) * 100)}" x2="${x(right)}" y2="${y(progressAt(right) * 100)}"><title>${T('steady burn')}</title></line>`);
                continue;
            }
            const events = (_quotaLinesData?.rule_history || [])
                .map(event => Number(event.effective_from) * 1000)
                .filter(ts => Number.isFinite(ts) && ts > left && ts < right)
                .sort((a, b) => a - b);
            const cuts = [left, ...events, ...(now > left && now < right ? [now] : []), right]
                .sort((a, b) => a - b);
            // One consolidated threshold curve per pool (primary/gated lane).
            const lane = entry.primaryLane.lane;
            for (let segment = 0; segment < cuts.length - 1; segment++) {
                const segmentLeft = cuts[segment], segmentRight = cuts[segment + 1];
                const active = _qlRuleAt((segmentLeft + segmentRight) / 2, now, rule,
                    _quotaLinesData?.rule_history);
                const segmentRule = active.policy;
                const gated = (segmentRule.gated_lanes || []).includes(lane);
                const projectionClass = segmentLeft >= now ? ' ql-timeline-projection' : '';
                const inactiveClass = compact && segmentRule.override_seconds_left > 0 ? ' ql-gated-off' : '';
                if (gated) {
                    const coords = [];
                    for (let i = 0; i <= 50; i++) {
                        const ts = segmentLeft + (segmentRight - segmentLeft) * i / 50;
                        coords.push(`${x(ts)},${y(_qlMonotoneLimitAt(
                            progressAt(ts), segmentRule, lane, span / 60000, windowStart ?? start,
                            _quotaLinesData?.rule_history, ts,
                        ))}`);
                    }
                    const colorClass = lane === 'sol' ? 'ql-gated-sol' : '';
                    p.push(`<polyline ${lane.startsWith('agy_') ? `style="stroke:${_qlLaneColor(lane)}"` : ''} class="ql-gated ql-timeline-threshold ${colorClass}${projectionClass}${inactiveClass}" data-ql-timeline-threshold="${_escHtml(lane)}" data-ql-policy-from="${_escHtml(active.effectiveFrom)}" data-ql-window-start="${start / 1000}" data-ql-window-end="${end / 1000}" points="${coords.join(' ')}"/>`);
                    if (segmentRight === to) {
                        const isUnused3p = bucket.bucket === 'antigravity_3p' && (!entry.point || entry.point.util <= 0);
                        if (!isUnused3p) {
                            const value = _qlMonotoneLimitAt(
                                progressAt(segmentRight), segmentRule, lane, span / 60000, windowStart ?? start,
                                _quotaLinesData?.rule_history, segmentRight,
                            );
                            const title = T('threshold {label}', {label: entry.short});
                            timelineEdgeLabels.push({
                                text: compact ? T('Gate threshold') : T('limit {name}', {name: entry.limitName}),
                                title,
                                y: y(value) - 5,
                                color: _qlLaneColor(lane),
                            });
                        }
                    }
                }
            }
        }
    }
    // Facts stop at now. Add one consolidated sample per pool; right half is policy only.
    const timelinePointEntries = poolEntries
        .filter(entry => entry.point !== null && (!panel.profileBucket || (entry.bucket.observedAt >= from && entry.bucket.observedAt <= now)))
        .sort((a, b) => a.point.util - b.point.util);
    let pointIndex = 0;
    const timelinePointRows = [];
    for (const entry of timelinePointEntries) {
        const {primaryLane, short, point, bucket} = entry;
        const color = bucket.color || _qlLaneColor(primaryLane.lane);
        const pointX = x(panel.profileBucket ? bucket.observedAt : now);
        p.push(`<circle data-ql-timeline-point="${_escHtml(primaryLane.lane)}" cx="${pointX}" cy="${y(point.util)}" r="${5.5 + pointIndex * 2}" fill="none" stroke="${color}" stroke-width="2.5"><title>${_escHtml(short)}: ${_formatPercent(point.util)}%</title></circle>`);
        const lowPoint = point.util < 15;
        const labelY = _qlPlaceY(y(point.util) + (lowPoint ? -10 : 4),
            timelinePointRows, {gap: 18, upward: lowPoint, plot});
        p.push(`<text class="ql-timeline-point-label" data-ql-timeline-label="${_escHtml(primaryLane.lane)}" x="${pointX + 14}" y="${labelY}" text-anchor="start" fill="${color}">${compact ? '' : _escHtml(short) + ' '}${_formatPercent(point.util)}%${point.fresh ? '' : T(' (stale)')}</text>`);
        pointIndex++;
    }
    p.push(`<line class="ql-now" x1="${x(now)}" y1="${top}" x2="${x(now)}" y2="${top + plotHeight}"/>`);
    const histories = new Set();
    for (const {bucket} of poolEntries) {
        if (histories.has(bucket.bucket)) continue;
        histories.add(bucket.bucket);
        const points = bucket.timeline?.points || [];
        const current = _qlPoint(bucket);
        const measured = points.filter(point => Number(point.ts) * 1000 >= from && Number(point.ts) * 1000 <= now);
        const isAgy = bucket.bucket.startsWith('antigravity_');
        const withCurrent = [
            ...measured,
            ...(current && !panel.profileBucket ? [{
                ts: now / 1000,
                utilization: current.util,
                resets_at: bucket.window?.resets_at,
                window_minutes: bucket.window?.window_minutes,
            }] : []),
        ];
        const basePoints = isAgy ? withCurrent : _qlMonotoneTimelinePoints(withCurrent);
        const tracePoints = _qlStepTimelineAcrossResets(basePoints, isAgy);
        const coords = tracePoints.map(point => [Number(point.ts) * 1000, Number(point.utilization)])
            .filter(([ts, util]) => Number.isFinite(ts) && Number.isFinite(util) && ts >= from && ts <= now)
            .map(([ts, util]) => `${x(ts)},${y(util)}`);
        if (coords.length === 1 && (isAgy || panel.profileBucket)) {
            const [cx, cy] = coords[0].split(',');
            p.push(`<circle data-ql-timeline-history="${_usageAttribute(bucket.bucket)}" cx="${cx}" cy="${cy}" r="3" fill="${bucket.color || _qlLaneColor(bucket.lanes[0].lane)}"/>`);
        }
        if (coords.length > 1) p.push(`<polyline class="ql-trace ql-timeline-history ql-trace-${_usageAttribute(bucket.bucket.replaceAll('_', '-'))}" ${bucket.color ? `stroke="${bucket.color}"` : ''} data-ql-timeline-history="${_usageAttribute(bucket.bucket)}" points="${coords.join(' ')}"/>`);
    }
    const edgeLabelRows = compact ? timelinePointRows : [];
    for (const item of timelineEdgeLabels) {
        const labelY = _qlPlaceY(item.y, edgeLabelRows, {plot});
        p.push(`<text class="ql-timeline-edge-label"${item.stop ? ` data-ql-stop-label="${item.stop}"` : ''} x="${plotLeft + plotWidth - 4}" y="${labelY}" text-anchor="end" fill="${item.color}"><title>${_escHtml(item.title)}</title>${_escHtml(item.text)}</text>`);
    }
    return `<svg class="ql-chart" data-ql-timeline="${_escHtml(panel.key)}" viewBox="0 0 ${width} ${height}" preserveAspectRatio="xMidYMid meet">${p.join('')}</svg>`;
}

function _qlChartSvg(panel, rule, plot = _QL_FULL_PLOT) {
    const compact = plot === _QL_FOCUSED_PLOT;
    const {width, height, left: plotLeft, top, plotWidth, plotHeight, x: xAt, y: yAt} = plot;
    const p = [];
    const limitAt = (t, lane) => {
        const bucketId = {claude: 'anthropic', sol: 'codex', luna: 'codex', spark: 'codex_spark'}[lane];
        const win = (_qlBucket(bucketId) || _qlLanes(panel).find(item => item.lane === lane)?.bucket)?.window;
        const minutes = Number(win?.window_minutes);
        const reset = Date.parse(win?.resets_at);
        const start = Number.isFinite(reset) && minutes > 0 ? reset - minutes * 60000 : null;
        return _qlMonotoneLimitAt(t, rule, lane, minutes, start,
            _quotaLinesData?.rule_history,
            start !== null ? start + t * minutes * 60000 : Date.now());
    };

    for (let pct = 0; pct <= 100; pct += compact ? 25 : 20) {
        p.push(`<line class="ql-grid" x1="${plotLeft}" y1="${yAt(pct)}" x2="${plotLeft + plotWidth}" y2="${yAt(pct)}"/>`);
        p.push(`<text class="ql-axis" x="${plotLeft - 10}" y="${yAt(pct) + 4}" text-anchor="end">${pct}%</text>`);
    }
    for (let d = 0; d <= 10; d += compact ? 2 : 1) {
        const t = d / 10;
        p.push(`<line class="ql-grid" x1="${xAt(t)}" y1="${top}" x2="${xAt(t)}" y2="${top + plotHeight}"/>`);
        p.push(`<text class="ql-axis" x="${xAt(t)}" y="${top + plotHeight + 19}" text-anchor="middle">${d * 10}%</text>`);
    }
    p.push(`<text class="ql-axis" x="${plotLeft + plotWidth / 2}" y="${height - 7}" text-anchor="middle">${T('window progress share')}</text>`);

    // Separate thresholds keep each pool's curve, cap and day/night profile accurate.
    if (!compact) {
        const band = [];
        for (let i = 0; i <= 100; i++) { const t = i / 100; band.push(`${xAt(t)},${yAt(t * 100)}`); }
        for (let i = 100; i >= 0; i--) { const t = i / 100; band.push(`${xAt(t)},${yAt(limitAt(t, 'claude'))}`); }
        p.push(`<polygon class="ql-band" points="${band.join(' ')}"/>`);
    }
    p.push(`<line class="ql-diag" x1="${xAt(0)}" y1="${yAt(0)}" x2="${xAt(1)}" y2="${yAt(100)}"><title>${T('steady burn')}</title></line>`);
    const gatedLanes = rule?.gated_lanes || [];
    const _ghost = lane => gatedLanes.includes(lane) && !(rule.override_seconds_left > 0) ? '' : ' ql-gated-off';
    const poolEntries = _qlPoolEntries(panel);
    for (const entry of poolEntries) {
        const lane = entry.primaryLane.lane;
        const bucket = entry.bucket;
        if (!bucket?.window || (compact && !entry.primaryLane.gated && !gatedLanes.includes(lane))) continue;
        if (!lane.startsWith('agy_') && !rule.codex_claude_pacing && lane !== 'claude'
            && !(rule.curved_lanes || []).includes(lane)) continue;
        const points = [];
        for (let i = 0; i <= 100; i++) {
            const t = i / 100;
            points.push(`${xAt(t)},${yAt(limitAt(t, lane))}`);
        }
        const colorClass = lane === 'sol' ? ' ql-gated-sol' : '';
        p.push(`<polyline ${lane.startsWith('agy_') ? `style="stroke:${_qlLaneColor(lane)}"` : ''} class="ql-gated${colorClass}${_ghost(lane)}" data-ql-threshold="${_escHtml(lane)}" points="${points.join(' ')}"/>`);
    }

    const lanesWithStops = _qlLanes(panel);
    const stopFor = lane => compact && rule.override_seconds_left > 0
        ? Number(rule.hard_stop_pct) : _qlHardStop(rule, lane);
    const stopCaption = compact ? ' ql-stop-caption' : '';
    const hard = Number(rule?.hard_stop_pct);
    const stopLabelRows = [];
    if (!compact || lanesWithStops.some(lane => stopFor(lane.lane) === hard)) {
        p.push(`<line class="ql-hard" x1="${xAt(0)}" y1="${yAt(hard)}" x2="${xAt(1)}" y2="${yAt(hard)}"/>`);
        const hardTitle = T('hard {pct}% — stop for lanes without own ceiling', {pct: _formatPercent(hard)});
        const hardLabelY = _qlPlaceY(yAt(hard) - 7, stopLabelRows, {plot});
        p.push(`<text class="ql-axis ql-quota-label${stopCaption}" data-ql-stop-label="common" x="${plotLeft + plotWidth - 4}" y="${hardLabelY}" text-anchor="end" fill="#fdba74"><title>${_escHtml(hardTitle)}</title>${T('stop {pct}%', {pct: _formatPercent(hard)})}</text>`);
    }
    const shownStops = new Set();
    for (const lane of lanesWithStops) {
        const stop = stopFor(lane.lane);
        if (!(stop < hard) || shownStops.has(stop)) continue;
        shownStops.add(stop);
        p.push(`<line class="ql-hard" data-ql-hard-lane="${_escHtml(lane.lane)}" x1="${xAt(0)}" y1="${yAt(stop)}" x2="${xAt(1)}" y2="${yAt(stop)}"/>`);
        const laneLabel = T(lane.label || lane.lane);
        const laneStopTitle = T('{label} — hard {pct}%', {label: laneLabel, pct: _formatPercent(stop)});
        const stopLabelY = _qlPlaceY(yAt(stop) - 7, stopLabelRows, {plot});
        p.push(`<text class="ql-axis ql-quota-label${stopCaption}" data-ql-stop-label="${_escHtml(lane.lane)}" x="${plotLeft + plotWidth - 4}" y="${stopLabelY}" text-anchor="end" fill="#fdba74"><title>${_escHtml(laneStopTitle)}</title>${T('stop {pct}%', {pct: _formatPercent(stop)})}</text>`);
    }
    if (!compact) {
        p.push(`<line class="ql-orch" x1="${xAt(0)}" y1="${yAt(100)}" x2="${xAt(1)}" y2="${yAt(100)}"/>`);
        p.push(`<text class="ql-axis ql-halo" x="${plotLeft + 6}" y="${yAt(100) + 15}" fill="#c7d2fe"><title>${T('orchestrator always runs — no limit')}</title>${T('orchestrator ∞')}</text>`);
    }

    const traceNotices = [];
    const pointLabelRows = compact ? stopLabelRows : [];
    for (const {bucket, primaryLane, point} of poolEntries) {
        const points = _qlTrace(bucket, plot);
        if (points.length < 2) {
            if (panel.profileBucket && points.length && !point) {
                const [{x, y}] = points;
                p.push(`<circle class="ql-profile-history-point" cx="${x}" cy="${y}" r="3" fill="${bucket.color}"/>`);
            }
            if (point && point.progress === null) {
                p.push(`<line class="ql-noprogress" data-ql-flat="${_usageAttribute(bucket.bucket)}" x1="${xAt(0)}" y1="${yAt(point.util)}" x2="${xAt(1)}" y2="${yAt(point.util)}"/>`);
            }
            continue;
        }
        const traceClass = `ql-trace ql-trace-${_usageAttribute(bucket.bucket.replaceAll('_', '-'))}`;
        const tracePoints = points.map(item => `${item.x},${item.y}`).join(' ');
        p.push(`<polyline class="${traceClass}" ${bucket.color ? `stroke="${bucket.color}"` : ''} points="${tracePoints}"/>`);
        if (point && point.progress === null) {
            p.push(`<line class="ql-noprogress" data-ql-flat="${_usageAttribute(bucket.bucket)}" x1="${xAt(0)}" y1="${yAt(point.util)}" x2="${xAt(1)}" y2="${yAt(point.util)}"/>`);
        }
    }

    const sortedEntries = poolEntries
        .filter(entry => entry.point !== null)
        .sort((a, b) => a.point.util - b.point.util);
    let chartIdx = 0;
    for (const entry of sortedEntries) {
        const {bucket, lanes, primaryLane, blockedLanes, short, point} = entry;
        if (point.progress === null) {
            if (chartIdx === 0 && rule) {
                p.push(`<text class="ql-axis ql-halo" x="${plotLeft + 6}" y="${yAt(point.util) - 8}" fill="#e2e8f0">${T('{label}: reset time unknown — only hard {pct}%', {label: _escHtml(short), pct: _formatPercent(_qlHardStop(rule, primaryLane.lane))})}</text>`);
            }
            if (panel.profileBucket) {
                p.push(`<text class="ql-axis ql-halo" x="${plotLeft + 6}" y="${Math.max(top + 10, yAt(point.util) - 8)}">${_formatPercent(point.util)}% · ${T('Reset time unavailable')}</text>`);
            }
            chartIdx++;
            continue;
        }
        chartIdx++;
        const x = xAt(point.progress), y = yAt(point.util);
        p.push(`<line class="ql-cursor" x1="${x}" y1="${top}" x2="${x}" y2="${top + plotHeight}"/>`);
        const right = point.progress > 0.6;
        const dx = right ? -12 : 12;
        const color = bucket.color || _qlLaneColor(primaryLane.lane);
        const markerClass = `ql-point-${primaryLane.lane || 'lane'}`;
        const anchor = right ? 'end' : 'start';
        const lowPoint = point.util < 15;
        const showDetail = point.util > 0 || blockedLanes.length > 0;
        const nearHardStop = Math.abs(y - yAt(hard)) < 28;
        const stackedLabelY = _qlPlaceY(nearHardStop ? y + 36 : y - 20,
            pointLabelRows, showDetail ? {gap: 30, detail: 13, upward: lowPoint, plot} : {gap: 22, upward: lowPoint, plot});
        p.push(`<circle data-ql-point="${_escHtml(primaryLane.lane)}" class="${markerClass}" cx="${x}" cy="${y}" r="5.5" fill="none" stroke="${color}" stroke-width="2.5"/>`);
        const laneLimit = Number.isFinite(primaryLane.limit_pct) ? Number(primaryLane.limit_pct) : null;
        const laneDetails = lanes.map(l => {
            const lim = Number.isFinite(l.limit_pct) ? `, ${T('limit {limit}%', {limit: _formatPercent(l.limit_pct, 1)})}` : '';
            return `${T(l.label || l.lane)}${lim}`;
        }).join(' · ');
        const labelTitle = `${T('actual {util}% · expected {expected}%', {
            util: _formatPercent(point.util), expected: _formatPercent(point.progress * 100),
        })}${laneDetails ? ` · ${laneDetails}` : ''}`;
        p.push(`<text class="ql-quota-label ql-point-label" tabindex="0" data-ql-label="${_escHtml(primaryLane.lane)}" x="${x + dx}" y="${stackedLabelY}" text-anchor="${anchor}" fill="${color}"><title>${_escHtml(labelTitle)}</title>${compact ? '' : _escHtml(short) + ' '}${_formatPercent(point.util)}%${point.fresh ? '' : T(' (stale)')}</text>`);
        if (showDetail) {
            const detail = T('pace {pct}%', {pct: _formatPercent(point.progress * 100)});
            p.push(`<text class="ql-axis ql-quota-label" data-ql-detail="${_escHtml(primaryLane.lane)}" x="${x + dx}" y="${stackedLabelY + 12}" text-anchor="${anchor}"><title>${_escHtml(labelTitle)}</title>${detail}</text>`);
        }
    }

    return {
        svg: `<svg class="ql-chart" data-ql-chart="${_escHtml(panel.key)}" viewBox="0 0 ${width} ${height}" preserveAspectRatio="xMidYMid meet">${p.join('')}</svg>`,
        traceNotices,
    };
}

// SINGLE verdict owner: both collapsed summary and panel body print text
// FROM HERE. They cannot diverge by construction — previously summary had
// its own branch and on response without `rule` block it drew "running"
// while body honestly said "no data".
// Label must directly state who runs and who stands — and not invent
// "running" when server said data_available=false.
function _qlVerdict(panel) {
    if (Connection.ownsErrors()) return {text: '—', nodata: true};
    if (_quotaLinesError) return {text: _quotaLinesError, nodata: true};
    if (!_quotaLinesData) return {text: T('allowance rule — loading…'), nodata: true};
    if (!_quotaLinesData.rule) return {text: _QL_NO_RULE, nodata: true};
    const entries = _qlPoolEntries(panel);
    if (!entries.length) {
        return {text: T('no data — pool missing from server response'), nodata: true};
    }
    const hasLanes = entries.some(e => e.lanes.length > 0);
    if (!hasLanes) return {text: T('no data — server did not send allowance lanes'), nodata: true};
    const known = entries.filter(e => e.bucket.data_available
        && e.bucket.fresh !== false
        && e.lanes.some(l => l.release_status !== 'no_data'));
    if (!known.length) return {text: T('no data — no pool telemetry, gate returns unknown'), nodata: true};
    if (known.length < entries.length) {
        return {text: T('no data — some lanes missing telemetry'), nodata: true, blocked: false};
    }
    const blocked = known.filter(e => e.blockedLanes.length > 0).map(e => e.short);
    const open = known.filter(e => e.blockedLanes.length === 0).map(e => e.short);
    const parts = [];
    if (blocked.length) parts.push(T('{lanes} — workers paused', {lanes: blocked.join(', ')}));
    if (open.length) parts.push(T('{lanes} — ok', {lanes: open.join(', ')}));
    return {
        text: parts.join(' · '),
        nodata: false,
        blocked: blocked.length > 0,
    };
}

function _qlPanelHtml(panel) {
    const rule = _quotaLinesData?.rule;
    const verdict = _qlVerdict(panel);
    const entries = _qlPoolEntries(panel);
    if (!rule || !entries.length) {
        return `<section class="ql-panel" data-ql-panel="${_escHtml(panel.key)}">
            <div class="ql-head"><h3>${_escHtml(panel.title)}</h3><span>${_escHtml(panel.sub)}</span></div>
            <p class="ql-nodata" data-ql-verdict>${_escHtml(verdict.text)}</p>
        </section>`;
    }
    const pills = entries.map(entry => {
        const {bucket, lanes, primaryLane, blockedLanes, openLanes, short, point} = entry;
        const nodata = !bucket?.data_available
            || bucket.fresh === false
            || lanes.every(l => l.release_status === 'no_data');
        const state = nodata ? 'nodata' : blockedLanes.length > 0 ? 'blocked' : 'open';
        const tip = lanes.filter(l => l.reason).map(l => `${T(l.label || l.lane)}: ${_qlReasonText(l)}`).join(' · ');
        let bodyText;
        if (nodata || !point) {
            bodyText = `${_escHtml(short)}: <b>${_escHtml(T('no data'))}</b>`;
        } else {
            const utilPct = _formatPercent(point.util);
            const normPct = point.progress != null ? _formatPercent(point.progress * 100) : null;
            const normSuffix = (Math.round(point.util) > 5 || blockedLanes.length > 0) && normPct != null
                ? ` (${_escHtml(T('norm {pct}%', {pct: normPct}))})`
                : '';
            if (blockedLanes.length > 0 && openLanes.length > 0) {
                const bNames = blockedLanes.map(l => _escHtml(T(l.label || l.lane))).join(', ');
                const oNames = openLanes.map(l => _escHtml(T(l.label || l.lane))).join(', ');
                const wait = _qlShortWait(blockedLanes[0]);
                bodyText = `${_escHtml(short)}: ${utilPct}%${normSuffix} · <b>${bNames} ${_escHtml(T('paused'))}${wait ? ` (${_escHtml(wait)})` : ''}</b>, ${oNames} ${_escHtml(T('ok'))}`;
            } else if (blockedLanes.length > 0) {
                const wait = _qlShortWait(blockedLanes[0]);
                bodyText = `${_escHtml(short)}: ${utilPct}%${normSuffix} · <b>${_escHtml(T('workers paused'))}${wait ? ` (${_escHtml(wait)})` : ''}</b>, ${_escHtml(T('orchestrators ok'))}`;
            } else {
                bodyText = `${_escHtml(short)}: ${utilPct}%${normSuffix} · <b>${_escHtml(T('ok'))}</b>`;
            }
        }
        return `<span class="ql-badge ql-badge-${state}" data-ql-lane="${_escHtml(primaryLane.lane)}" data-ql-bucket="${_escHtml(bucket.bucket)}" title="${_escHtml(tip)}">${bodyText}</span>`;
    }).join('');
    const chart = _qlChartSvg(panel, rule);
    return `<section class="ql-panel" data-ql-panel="${_escHtml(panel.key)}">
        <div class="ql-head"><h3>${_escHtml(panel.title)}</h3><span>${_escHtml(panel.sub)}</span></div>
        <div class="ql-head ql-timeline-head"><h4>${T('Usage over time')}</h4><span>${T('±3.5d · Krasnoyarsk')}</span></div>
        <div class="ql-timeline-legend">
            <span><i class="ql-timeline-key-fact"></i>${T('usage history & current')}</span>
            <span><i class="ql-timeline-key-threshold"></i>${T('threshold; future projection dimmed')}</span>
        </div>
        ${_qlTimelineSvg(panel, rule)}
        ${chart.svg}
        <div class="ql-legend">
            <span><i style="background:var(--ink-faint)"></i>${T('steady burn')}</span>
            <span><i style="background:var(--model-sol)"></i>${T('threshold for gated lanes')}</span>
            <span><i style="background:#fb923c"></i>${T('hard {pct}%', {pct: _formatPercent(rule.hard_stop_pct)})}</span>
            <span><i style="background:var(--accent)"></i>${T('orchestrator — no limit')}</span>
        </div>
        <div class="ql-badges">${pills}<span class="ql-badge ql-badge-always" data-ql-lane="orchestrator">${T('Orchestrators: <b>ok</b>')}</span></div>
    </section>`;
}

// Summary — same verdicts, only shorter. Common failure (error, loading, no
// rule) gives both pools ONE text: no point printing it twice.
function _qlSummary() {
    const items = _qlVisiblePanels().map(panel => ({panel, verdict: _qlVerdict(panel)}));
    if (items.every(i => i.verdict.text === items[0].verdict.text)) {
        const verdict = items[0].verdict;
        return `<span class="ql-sum-item" data-ql-sum><span class="${_qlTone(verdict)}">${_escHtml(verdict.text)}</span></span>`;
    }
    return items.map(({panel, verdict}) =>
        `<span class="ql-sum-item" data-ql-sum><b>${_escHtml(panel.title)}:</b> <span class="${_qlTone(verdict)}">${_escHtml(verdict.text)}</span></span>`
    ).join('');
}

function _qlVisiblePanels() {
    return _QL_PANELS.filter(panel => panel.key === 'all' || panel.buckets.some(_qlBucket));
}

function renderQuotaLines() {
    const root = document.getElementById('quota-lines');
    if (!root) return;
    root.hidden = _quotaLinesOwnerOnly;
    const body = _qlVisiblePanels().map(_qlPanelHtml).join('');
    const gate = _qlGateState();
    const overrideOn = gate.state === 'override';
    const hourControl = gate.state === 'on'
        ? `<button type="button" id="quota-gate-hour" class="ql-gate-btn">${T('lift gate for an hour')}</button>`
        : '';
    // Button always present except on connection loss: pressing it blindly,
    // not knowing gate state, means lifting rule at random.
    const overrideControls = gate.state === 'nodata' ? '' : overrideOn
        ? `<button type="button" id="quota-gate-submit" class="ql-gate-btn">${T('return gate now')}</button>`
        : `<label class="ql-gate-expiry"><span>${T('lift gate until')}</span><input id="quota-gate-until" type="datetime-local" aria-label="${T('gate expiry date and time')}"></label><button type="button" id="quota-gate-submit" class="ql-gate-btn">${T('lift gate')}</button>${hourControl}`;
    root.innerHTML = `
        <div class="ql-bar">
            <button type="button" id="quota-lines-toggle" aria-expanded="${_quotaLinesOpen}">${_quotaLinesOpen ? '▾' : '▸'} ${T('allowance rule')}</button>
            <span class="ql-gate ql-gate-${gate.state}" data-ql-gate="${gate.state}" title="${_escHtml(gate.title || '')}">${_escHtml(gate.text)}</span>
            ${overrideControls}
            <span class="ql-gate-error" id="quota-gate-error" role="alert"></span>
            <div class="ql-sum">${_qlSummary()}</div>
        </div>
        <div class="ql-body" ${_quotaLinesOpen ? '' : 'hidden'}>${body}</div>`;
    root.querySelector('#quota-lines-toggle').onclick = () => {
        _quotaLinesOpen = !_quotaLinesOpen;
        renderQuotaLines();
    };
    const submitOverride = async (button, payload) => {
        button.disabled = true;
        let errorText = '';
        try {
            await api('/api/usage/quota-override', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(payload),
            });
        } catch (error) {
            errorText = error && error.message ? error.message : T('request failed');
        } finally {
            // The server may apply an override even when its reply is lost.
            if (typeof _invalidateQuotaMap === 'function') {
                _invalidateQuotaMap();
            } else if (_quotaMapFetchPromise) {
                ++_quotaLinesFetchId;
                await Promise.allSettled([_quotaMapFetchPromise]);
            }
            await fetchQuotaLines();
            if (errorText) {
                const errorNode = root.querySelector('#quota-gate-error');
                if (errorNode) errorNode.textContent = errorText;
            }
        }
    };
    const hourButton = root.querySelector('#quota-gate-hour');
    if (hourButton) {
        hourButton.onclick = () => submitOverride(hourButton, {minutes: 60});
    }
    const overrideButton = root.querySelector('#quota-gate-submit');
    if (overrideButton) {
        overrideButton.onclick = () => {
            const expiryInput = root.querySelector('#quota-gate-until');
            const selected = expiryInput ? new Date(expiryInput.value) : null;
            if (!overrideOn && (!expiryInput.value || Number.isNaN(selected.getTime()))) {
                root.querySelector('#quota-gate-error').textContent = T('choose a valid expiry date and time');
                return;
            }
            return submitOverride(overrideButton, overrideOn
                ? {minutes: 0}
                : {expires_at: selected.toISOString()});
        };
    }
    _qlUpdateGateChip();
    const focused = document.querySelector('#usage-popover .ql-focused-panel:not([data-ql-profile])');
    if (focused) focused.outerHTML = _qlProviderPanelHtml(focused.dataset.qlChipPanel, true);
    _qlRefreshProfile();
}

async function fetchQuotaLines() {
    const request = ++_quotaLinesFetchId;
    const sharedWithUsage = typeof _reconcileQuotaMap === 'function';
    try {
        while (request === _quotaLinesFetchId) {
            if (sharedWithUsage && _usageHeaderFlight) await _usageHeaderFlight;
            if (request !== _quotaLinesFetchId) return;
            const map = sharedWithUsage
                ? await _reconcileQuotaMap()
                : {data: await _fetchQuotaMapShared()};
            if (request !== _quotaLinesFetchId) return;
            const data = typeof map.data === 'string' ? JSON.parse(map.data) : map.data;
            if (!data) throw new Error('quota-map request failed');
            const resetHistory = await _qlLoadResetHistory();
            if (request !== _quotaLinesFetchId) return;
            if (sharedWithUsage && map.epoch !== _quotaMapEpoch) continue;
            _qlApplyWindowResetHistory(data, resetHistory);
            _quotaLinesOwnerOnly = data.data_available === false && data.error === 'owner_mode_only';
            if (data.data_available === false) {
                _quotaLinesData = null;
                if (_quotaLinesOwnerOnly) _quotaLinesLast = null;
                _quotaLinesError = T('no data — {error}', {error: data.error || T('server did not send quota map')});
            } else {
                _quotaLinesData = data;
                _quotaLinesLast = data;
                _quotaLinesError = '';
            }
            break;
        }
    } catch (e) {
        if (request !== _quotaLinesFetchId) return;
        _quotaLinesData = null;
        _quotaLinesError = T('no data — {error}', {error: e && e.message ? e.message : T('request failed')});
    }
    renderQuotaLines();
}


// Provider chips in #usage-bar own their charts: each chip's popover embeds only that
// provider's pools (7d/5h chart), and the «gate» chip opens the whole allowance rule.
const _QL_CHIP_BUCKETS = {
    antigravity: ['antigravity_gemini', 'antigravity_3p', 'antigravity_argon'],
    gemini: ['antigravity_gemini'],
    '3p': ['antigravity_3p'],
    claude: ['anthropic'],
    codex: ['codex'],
};

const _QL_SHORT_WINDOW_MS = 5 * 3600000;
const _QL_SHORT_VIEW_MS = 7 * 86400000;
const _QL_SHORT_MAX_GAP_MS = 2.5 * 3600000;

function _qlShortHistory(source, window, from, to) {
    const points = new Map();
    function add(ts, util, reset) {
        if (ts >= from && ts <= to && Number.isFinite(util)) points.set(ts, {ts, util, reset});
    }
    if (source.profileHistory) {
        for (const point of source.profileHistory) add(point.ts * 1000, point.utilization, _qlParseTsMs(point.resets_at));
        return [...points.values()];
    }
    const bucketId = source.history_provider || source.bucket;
    // The shared history request also supplies reset provenance for the weekly charts.
    for (const row of _quotaResetHistory?.rows || []) {
        const sample = _historyProviders(row)[bucketId]?.windows?.find(item =>
            Number(item.window_minutes) === 300);
        if (sample) {
            add(_qlParseTsMs(row.sample_ts ?? row.ts), sample.utilization, _qlParseTsMs(sample.resets_at));
        }
    }

    const reset = _qlParseTsMs(window?.resets_at);
    if (source.window?.window_minutes === 300) {
        for (const point of source.trace?.points || []) {
            add(_qlParseTsMs(point.ts), point.utilization, reset);
        }
    }
    const observed = _qlParseTsMs(source.observed_at);
    if (!Number.isFinite(reset) || (observed >= reset - _QL_SHORT_WINDOW_MS && observed <= reset)) {
        add(observed, window?.utilization, reset);
    }
    return [...points.values()].sort((a, b) => a.ts - b.ts);
}

function _qlShortSvg(bucket, short, window, rule) {
    const source = short || bucket;
    if (!source) return '';
    const to = source.profileHistory ? Date.now() : Date.parse(_quotaLinesData?.generated_at) || Date.now();
    const from = to - _QL_SHORT_VIEW_MS;
    const history = _qlShortHistory(source, window, from, to);
    const duration = source.profileHistory
        ? (Number(window?.window_minutes) || source.profileHistory.at(-1)?.window_minutes || 300) * 60000
        : _QL_SHORT_WINDOW_MS;
    if (!window && !history.length) return '';

    const plot = _QL_SHORT_PLOT;
    const {width, height, left, top, plotHeight, y} = plot;
    const x = ts => plot.x((ts - from) / (to - from));
    const lane = short?.lanes?.find(item => item.gated) || short?.lanes?.[0];
    const nativeLimit = Boolean(source.profileHistory) || ['codex', 'anthropic'].includes(bucket?.bucket);
    const cap = nativeLimit ? 100 : lane?.hard_limit_pct
        ?? (lane && rule ? (rule.override_seconds_left > 0
            ? rule.hard_stop_pct : _qlHardStop(rule, lane.lane)) : null);
    const color = source.color || _qlLaneColor(lane?.lane || bucket?.lanes?.[0]?.lane || 'unknown');
    const p = [];

    const day = 86400000, zoneOffset = 7 * 3600000;
    const dayFormat = new Intl.DateTimeFormat(orchLocale(), {
        timeZone: 'Asia/Krasnoyarsk', weekday: 'short', day: 'numeric',
    });
    const firstLocalDay = Math.floor((from + zoneOffset) / day) * day - zoneOffset;
    for (let start = firstLocalDay; start < to; start += day) {
        const nightLeft = Math.max(from, start), nightRight = Math.min(to, start + 8 * 3600000);
        if (nightRight > nightLeft) {
            p.push(`<rect class="ql-night" x="${x(nightLeft)}" y="${top}" width="${x(nightRight) - x(nightLeft)}" height="${plotHeight}"/>`);
        }
        if (start < from) continue;
        const px = x(start);
        const parts = Object.fromEntries(dayFormat.formatToParts(new Date(start)).map(part => [part.type, part.value]));
        p.push(`<line class="ql-grid" x1="${px}" y1="${top}" x2="${px}" y2="${top + plotHeight}"/>`);
        p.push(`<text class="ql-axis" x="${px}" y="${height - 8}" text-anchor="middle">${_escHtml(parts.weekday)} ${_escHtml(parts.day)}</text>`);
    }
    for (let pct = 0; pct <= 100; pct += 25) {
        p.push(`<line class="ql-grid" x1="${x(from)}" y1="${y(pct)}" x2="${x(to)}" y2="${y(pct)}"/>`);
        p.push(`<text class="ql-axis" x="${left - 8}" y="${y(pct) + 4}" text-anchor="end">${pct}%</text>`);
    }

    const cycles = [];
    const segments = [];
    let prev = null;
    let cycle = null;
    const utilY = util => y(Math.max(0, Math.min(100, util)));
    for (const point of history) {
        const nextStart = point.reset - duration;
        const insideWindow = nextStart <= point.ts && point.ts < point.reset;
        const crossedReset = prev && cycle
            && ((prev.ts < cycle.reset && cycle.reset <= point.ts)
                || (insideWindow && point.reset > cycle.reset && (nextStart > prev.ts
                    || point.reset - cycle.reset > _QL_RESET_JUMP_MS)));
        if (crossedReset) {
            // An early reset ends the old pace ramp at the next window's start.
            if (nextStart > prev.ts && nextStart <= point.ts) cycle.end = Math.min(cycle.end, nextStart);
            cycle = null;
        }
        if (insideWindow) {
            if (cycle) {
                cycle.reset = cycle.end = point.reset;
            } else {
                cycle = {reset: point.reset, end: point.reset};
                cycles.push(cycle);
            }
        }
        if (!prev || point.ts - prev.ts > _QL_SHORT_MAX_GAP_MS) segments.push([]);
        segments.at(-1).push(`${x(point.ts).toFixed(2)},${utilY(point.util).toFixed(2)}`);
        prev = point;
    }
    const currentReset = _qlParseTsMs(window?.resets_at);
    if (currentReset > to && currentReset - duration <= to) {
        // The current window can be known even when its observation time is missing.
        if (cycle?.reset > to) {
            cycle.reset = cycle.end = currentReset;
        } else {
            cycles.push({reset: currentReset, end: currentReset});
        }
    }
    for (const {reset, end} of cycles) {
        const start = reset - duration;
        const a = Math.max(from, start), b = Math.min(to, end);
        if (a >= b) continue;
        const progress = ts => (ts - start) / duration;
        p.push(`<line class="ql-diag" data-ql-5h-pace x1="${x(a)}" y1="${y(progress(a) * 100)}" x2="${x(b)}" y2="${y(progress(b) * 100)}"><title>${T('steady burn')}</title></line>`);
        if (short && lane?.gated && rule && reset === currentReset) {
            const coords = Array.from({length: 51}, (_, i) => {
                const at = a + i / 50 * (b - a);
                return `${x(at)},${y(_qlMonotoneLimitAt(progress(at), rule, lane.lane, 300, start, _quotaLinesData?.rule_history, at))}`;
            });
            p.push(`<polyline class="ql-gated" data-ql-5h-gate points="${coords.join(' ')}"><title>${T('Gate threshold')}</title></polyline>`);
        }
    }
    const capLabelY = y(cap) - 6;
    if (Number.isFinite(cap)) {
        p.push(`<line class="ql-hard" data-ql-5h-threshold="${cap}" x1="${x(from)}" y1="${y(cap)}" x2="${x(to)}" y2="${y(cap)}"/>`);
    }
    const isolated = [];
    const paths = [];
    for (const coords of segments) {
        if (coords.length > 1) paths.push(`M${coords.join(' L')}`);
        else isolated.push(coords[0].split(','));
    }
    if (paths.length) p.push(`<path class="ql-short-fact" data-ql-5h-history d="${paths.join(' ')}" fill="none" stroke="${color}"/>`);
    for (const [px, py] of isolated) {
        p.push(`<circle data-ql-5h-history fill="${color}" cx="${px}" cy="${py}" r="2"/>`);
    }

    const last = history.at(-1);
    if (last) {
        const px = x(last.ts), py = utilY(last.util), right = last.ts > from + _QL_SHORT_VIEW_MS * .8;
        const labelY = _qlPlaceY(py - 8, right && Number.isFinite(cap) ? [capLabelY] : [], {plot});
        const progress = Number.isFinite(last.reset) ? (1 - (last.reset - last.ts) / duration) : null;
        const hint = progress != null && progress >= 0 && progress <= 1
            ? T('actual {util}% · expected {expected}%', {util: _formatPercent(last.util), expected: _formatPercent(progress * 100)})
            : `${_formatPercent(last.util)}%`;
        p.push(`<circle data-ql-hover tabindex="0" cx="${px}" cy="${py}" r="4" fill="var(--surface-2)" stroke="${color}" stroke-width="2"><title>${_escHtml(hint)}</title></circle>`);
        p.push(`<text class="ql-point-label ql-halo" x="${px + (right ? -9 : 9)}" y="${labelY}" text-anchor="${right ? 'end' : 'start'}" fill="${color}">${_formatPercent(last.util)}%</text>`);
    } else {
        const note = Number.isFinite(window?.utilization) ? `${_formatPercent(window.utilization)}% · ` : '';
        p.push(`<text class="ql-axis" x="${plot.x(.5)}" y="${y(38)}" text-anchor="middle">${note}${T('No history for this window')}</text>`);
    }
    if (Number.isFinite(cap)) {
        const label = nativeLimit ? T('Provider limit {pct}%', {pct: cap}) : T('stop {pct}%', {pct: _formatPercent(cap)});
        p.push(`<text class="ql-axis ql-stop-caption ql-halo" x="${x(to) - 5}" y="${capLabelY}" text-anchor="end">${label}</text>`);
    }
    return `<svg class="ql-chart" data-ql-5h viewBox="0 0 ${width} ${height}">${p.join('')}</svg>`;
}

function _qlFocusedStatus(bucket) {
    if (!bucket?.data_available || bucket.fresh === false || !bucket.lanes?.length) return T('no data');
    return bucket.lanes.map(lane => {
        const caption = lane.release_status === 'no_data' ? T('no data') : lane.blocked ? T('paused') : T('ok');
        const wait = lane.blocked ? _qlShortWait(lane) : '';
        const name = bucket.lanes.length > 1 ? `${T(lane.label || lane.lane)} ` : '';
        return `<span class="${lane.blocked ? 'ql-verdict-blocked' : ''}" title="${_escHtml(_qlReasonText(lane))}">${_escHtml(name + caption + (wait ? ` (${wait})` : ''))}</span>`;
    }).join(' · ');
}

function _qlFocusedWindowDetails(label, window, source) {
    const reset = _qlParseTsMs(window?.resets_at);
    const remaining = (reset - Date.now()) / 1000;
    let resetTime = T('Reset time unavailable');
    if (Number.isFinite(reset)) {
        const when = _krskReset(new Date(reset));
        resetTime = remaining > 0
            ? `${T('Reset in')} ${_formatShortDuration(remaining)} · ${when}`
            : `${T('Reset passed')} · ${when}`;
    }
    const observed = _qlParseTsMs(source?.observed_at);
    const ageMinutes = Math.floor((Date.now() - observed) / 60000);
    const age = ageMinutes < 1 ? T('just now') : T('{min} min ago', {min: ageMinutes});
    const freshness = !Number.isFinite(observed) ? T('Observation unavailable')
        : T('{status} {age}', {status: source.fresh === false ? T('stale') : T('updated'), age});
    return `<div><b>${label}</b> · ${resetTime} · ${freshness}</div>`;
}

function _qlProviderPanelHtml(providerId, includeUnavailable = false) {
    const buckets = _QL_CHIP_BUCKETS[providerId];
    if (!buckets) return '';
    if (!includeUnavailable && !buckets.some(_qlBucket)) return '';
    const panel = {key: `chip-${providerId}`, title: T('Pool quotas (7d)'), sub: T('0–100%'), buckets};
    if (buckets.length > 1) {
        return `<div class="ql-chip-panel" data-ql-chip-panel="${providerId}">${_qlPanelHtml(panel)}</div>`;
    }

    const [bucketId] = buckets;
    const bucket = _qlBucket(bucketId);
    const rule = _quotaLinesData?.rule;
    const short = _qlBucket(`${bucketId}_5h`) || (bucket?.window?.window_minutes === 300 ? bucket : null);
    const shortWindow = short?.window || bucket?.reference_windows?.find(item => item.window_minutes === 300);
    const weekly = bucket?.window?.window_minutes === 10080 && bucket.data_available ? bucket : null;
    const name = _qlPoolMeta(bucketId).short;
    const agyBucket = bucketId.startsWith('antigravity_') ? ` data-antigravity-bucket="${providerId}-weekly"` : '';
    const primaryStatus = _qlFocusedStatus(bucket);
    const shortStatus = short && short !== bucket
        ? `${T('5h')} ${_qlFocusedStatus(short)} · ${T('7d')} ${primaryStatus}` : primaryStatus;
    const gateStatus = `<div><b>${T('Gate verdict')}</b> · ${shortStatus}${rule?.override_seconds_left > 0 ? ` · ${T('Gate lifted temporarily')}` : ''}</div>`;
    return _qlFocusedPanelHtml({panel, name, bucket, short, shortWindow, weekly, rule, details: agyBucket, gateStatus, providerId});
}

function _qlFocusedPanelHtml({panel, name, bucket, short, shortWindow, weekly, rule, details = '',
    gateStatus = '', providerId, profile = false}) {
    const noData = `<p class="ql-nodata ql-focused-empty">${T('no data')}</p>`;
    const plot = _QL_FOCUSED_PLOT;
    const hasWeeklyChart = weekly && (rule || profile);
    const shortMinutes = shortWindow?.window_minutes || short?.profileHistory?.at(-1)?.window_minutes;
    const shortLabel = T(profile && shortMinutes ? windowLabel(shortMinutes) : '5h');
    const longLabel = T(profile && weekly?.window ? windowLabel(weekly.window.window_minutes) : '7d');
    return `<div class="ql-focused-panel" data-ql-chip-panel="${_usageAttribute(providerId)}"${profile ? ' data-ql-profile' : ''}>
        <div class="ql-focused-plots">
            <section class="ql-focused-short">
                <header><h3>${shortLabel} · ${_escHtml(name)}</h3>
                    <div class="ql-focused-key"><span class="ql-key-fact">${T('usage')}</span>
                        <span class="ql-key-pace">${T('steady burn')}</span></div>
                </header>
                ${_qlShortSvg(bucket, short, shortWindow, rule) || noData}
            </section>
            <section>
                <header><h3>${longLabel} · ${T('Usage over time')}</h3><span>${T('±3.5d · Krasnoyarsk')}</span></header>
                ${hasWeeklyChart ? _qlTimelineSvg(panel, rule, plot) : noData}
            </section>
            <section>
                <header><h3>${longLabel} · ${T('Window fill')}</h3>
                    ${hasWeeklyChart && weekly.lanes?.some(lane => rule?.gated_lanes?.includes(lane.lane))
                        ? `<span class="ql-focused-key"><span class="ql-key-pace">${T('Gate threshold')}</span></span>` : ''}
                </header>
                ${hasWeeklyChart ? _qlChartSvg(panel, rule, plot).svg : noData}
            </section>
        </div>
        <div class="ql-focused-details" data-usage-details${details}>
            ${_qlFocusedWindowDetails(shortLabel, shortWindow, profile && !shortWindow ? null : short || bucket)}
            ${_qlFocusedWindowDetails(longLabel, profile ? weekly?.currentWindow : weekly?.window,
                profile && !weekly?.currentWindow ? null : weekly)}
            ${gateStatus}
        </div>
    </div>`;
}

function _qlProfileHistory(profile) {
    const byWindow = new Map();
    const rows = Array.isArray(_quotaResetHistory?.profile_rows)
        ? _quotaResetHistory.profile_rows : _quotaResetHistory?.rows || [];
    const now = Date.now() / 1000;
    const add = (window, at) => {
        if (!window?.id || !Number.isFinite(window.utilization) || !(Number(window.window_minutes) > 0) || !(at <= now)) return;
        const reset = _qlParseTsMs(window.resets_at);
        if (!byWindow.has(window.id)) byWindow.set(window.id, new Map());
        const points = byWindow.get(window.id);
        if (points.has(at)) return;
        points.set(at, {
            ts: at, utilization: window.utilization, window_minutes: Number(window.window_minutes),
            resets_at: Number.isFinite(reset) ? new Date(reset).toISOString() : null,
        });
    };
    for (const row of rows) {
        const observation = _usageProfileObservation(row, profile);
        if (observation?.stale || observation?.status === 'unavailable' || observation?.data_available === false) continue;
        const at = _qlParseTsMs(observation?.observed_at ?? row.sample_ts ?? row.ts) / 1000;
        for (const window of observation?.windows || []) add(window, at);
    }

    const at = _qlParseTsMs(profile.data?.fetched_at) / 1000;
    for (const prefix of ['', 'third_party_']) {
        add(_usageProfileWindow(profile.data, prefix + 'five_hour', 300), at);
        add(_usageProfileWindow(profile.data, prefix + 'seven_day', 10080), at);
    }
    return byWindow;
}

function _qlProfileWeekly(profile, label, color, currentWindow, points) {
    if (!currentWindow && !points.length) return null;
    const observed = _qlParseTsMs(profile.data?.fetched_at);
    const anchor = currentWindow || points.at(-1);
    const duration = anchor.window_minutes * 60000;
    const reset = _qlParseTsMs(anchor.resets_at);
    const progressAt = (at, resetAt) => Number.isFinite(resetAt)
        ? Math.max(0, Math.min(1, 1 - (resetAt - at) / duration)) : null;
    const resetEvents = [];
    let lastReset = NaN;
    for (const point of points) {
        const nextReset = _qlParseTsMs(point.resets_at);
        if (!Number.isFinite(nextReset)) continue;
        if (nextReset - lastReset > _QL_RESET_JUMP_MS) {
            resetEvents.push({
                at: Math.max(resetEvents.at(-1)?.at || 0, Math.min(lastReset, point.ts * 1000)),
                prev_resets_at: lastReset,
            });
        }
        lastReset = nextReset;
    }
    const trace = points.filter(point => reset === _qlParseTsMs(point.resets_at)
        && point.ts * 1000 >= reset - duration && point.ts * 1000 <= reset)
        .map(point => ({...point, progress: progressAt(point.ts * 1000, reset)}));
    return {
        bucket: profile.historyProvider, label, color, currentWindow,
        window: {...anchor, progress: progressAt(Number.isFinite(observed) ? observed : Date.now(), reset)},
        observed_at: profile.data?.fetched_at, observedAt: observed,
        data_available: Boolean(currentWindow), fresh: !profile.stale,
        timeline: {points, reset_events: resetEvents}, trace: {points: trace},
    };
}

function _qlProfilePanelHtml(profile, selectedBucket = '') {
    const history = _qlProfileHistory(profile);
    const isAgy = profile.family === 'antigravity';
    const pools = isAgy ? _usageAgyProfileBuckets(profile) : [{
        prefix: '', windows: [
            {key:'five_hour', sample:_usageProfileWindow(profile.data, 'five_hour', 300)},
            {key:'seven_day', sample:_usageProfileWindow(profile.data, 'seven_day', 10080)},
        ],
    }];
    const status = profile.data ? (profile.stale ? T('stale') : '') : T('Limit data unavailable');
    const diagnostic = profile.data?.stale_reason || profile.error || '';
    const html = pools.map(pool => {
        if (selectedBucket && pool.id !== selectedBucket) return '';
        const name = isAgy ? `${profile.label} · ${pool.label}` : profile.label;
        const color = isAgy ? cssToken(`--quota-antigravity-${pool.tone}`) :
            _qlLaneColor(profile.family === 'codex' ? 'sol' : 'claude');
        const points = window => {
            const series = [...(history.get(window.key)?.values() || [])].sort((a, b) => a.ts - b.ts);
            const minutes = window.sample?.window_minutes || series.at(-1)?.window_minutes;
            return series.filter(point => point.window_minutes === minutes);
        };
        const [short, week] = pool.windows;
        const shortPoints = points(short);
        const weekly = _qlProfileWeekly(profile, name, color, week.sample, points(week));
        if (pool.prefix && !selectedBucket && !short.sample && !shortPoints.length && !weekly) return '';
        return _qlFocusedPanelHtml({
            panel: {key: `chip-${profile.id}`, buckets: [], profileBucket: weekly},
            name, weekly, providerId: profile.id, profile: true, shortWindow: short.sample,
            short: {color, profileHistory: shortPoints, observed_at: profile.data?.fetched_at, fresh: !profile.stale},
            details: isAgy ? ` data-antigravity-bucket="${pool.id}"` : '',
        });
    }).join('');
    return html + (status ? `<div class="ql-focused-details usage-no-data" title="${_usageAttribute(diagnostic)}">${status}</div>` : '');
}

function _qlRefreshProfile(tip = document.getElementById('usage-popover')) {
    const section = tip?.querySelector('.usage-provider-focused[data-usage-profile-id]');
    if (!section?.isConnected) return;
    const profile = _usageQuotaProfiles(_usageData).find(item =>
        item.profileId === section.dataset.usageProfileId && item.family === section.dataset.usageFamily);
    if (!profile) {
        _closeUsagePopover();
        return;
    }
    const tooltip = tip.querySelector('.ql-hover-tooltip');
    if (tooltip) tooltip.hidden = true;
    section.innerHTML = _qlProfilePanelHtml(profile, tip.usageAnchor?.dataset.antigravityBucket);
}

async function _qlLoadProfileHistory(tip) {
    await _qlLoadResetHistory();
    _qlRefreshProfile(tip);
}

function _qlGateChip() {
    const gate = _qlGateState();
    const blocked = _qlAllLanes().some(lane => lane.blocked);
    let text = gate.text, tone = gate.state;
    if (gate.state === 'on') { text = blocked ? T('workers stopped') : T('gate: ok'); tone = blocked ? 'blocked' : 'ok'; }
    else if (gate.state === 'off' || gate.state === 'override') tone = 'ok';
    return {text, tone, title: gate.title || ''};
}

function _qlGateChipHtml() {
    const chip = _qlGateChip();
    return `<span class="usage-provider-group usage-gate-chip ql-chip-${chip.tone}" data-usage-compact-provider="gate" title="${_escHtml(chip.title)}">`
        + `<span class="usage-provider-title">${_escHtml(chip.text)}</span></span>`;
}

function _qlUpdateGateChip() {
    const el = document.querySelector('[data-usage-compact-provider="gate"]');
    if (!el) return;
    const chip = _qlGateChip();
    el.className = `usage-provider-group usage-gate-chip ql-chip-${chip.tone}`;
    el.title = chip.title;
    const label = el.querySelector('.usage-provider-title');
    if (label && label.textContent !== chip.text) label.textContent = chip.text;
}

function _qlClosePopover() {
    const root = document.getElementById('quota-lines');
    if (!root || !root.classList.contains('ql-popover-open')) return false;
    root.classList.remove('ql-popover-open');
    root.style.removeProperty('--ql-top');
    root.style.top = '';
    _quotaPopoverAnchor = null;
    return true;
}

function _qlTogglePopover(anchor) {
    const root = document.getElementById('quota-lines');
    if (!root) return;
    if (_quotaPopoverAnchor === anchor && _qlClosePopover()) return;
    _closeUsagePopover();
    _quotaLinesOpen = true;
    renderQuotaLines();
    root.classList.add('ql-popover-open');
    root.style.setProperty('--ql-top', `${anchor.getBoundingClientRect().bottom + 6}px`);
    root.style.top = 'var(--ql-top)';
    _quotaPopoverAnchor = anchor;
}

function initQuotaLines() {
    const bar = document.getElementById('usage-bar');
    if (!bar || document.getElementById('quota-lines')) return;
    const root = document.createElement('div');
    root.id = 'quota-lines';
    root.className = 'ql-host';
    document.body.appendChild(root);
    root.addEventListener('click', event => event.stopPropagation());
    document.addEventListener('click', _qlClosePopover);
    document.addEventListener('keydown', event => { if (event.key === 'Escape') _qlClosePopover(); });
    renderQuotaLines();
    fetchQuotaLines();
    if (_quotaLinesTimer) clearInterval(_quotaLinesTimer);
    _quotaLinesTimer = setInterval(fetchQuotaLines, _QL_REFRESH_MS);
}



    return {
        init: initQuotaLines,
        fetch: fetchQuotaLines,
        render: renderQuotaLines,
        providerPanelHtml: _qlProviderPanelHtml,
        profilePanelHtml: _qlProfilePanelHtml,
        loadProfileHistory: _qlLoadProfileHistory,
        refreshProfile: _qlRefreshProfile,
        gateChipHtml: _qlGateChipHtml,
        togglePopover: _qlTogglePopover,
        closePopover: _qlClosePopover,
        limitAt: _qlLimitAt,
        monotoneLimitAt: _qlMonotoneLimitAt,
        setErrorForTest(value) { _quotaLinesError = value || ''; renderQuotaLines(); },
    };
})();
