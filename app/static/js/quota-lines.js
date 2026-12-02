window.QuotaPanel = (() => {
/* ============================================================================
 * Правило допуска по квоте — две линии расхода (#344).
 *
 * Панель НЕ считает правило: пороги, допуск и вердикты приходят готовыми из
 * /api/usage/quota-map (#343). Здесь только геометрия — перевод чисел сервера в
 * координаты SVG. Единственная местная формула — форма диагонали между узлами,
 * и она строится на константах rule.* того же ответа, а не на своей копии чисел.
 * ========================================================================== */

const _QL_W = 960, _QL_H = 470, _QL_ML = 54, _QL_MR = 20, _QL_MT = 18, _QL_MB = 44;
const _QL_PW = _QL_W - _QL_ML - _QL_MR, _QL_PH = _QL_H - _QL_MT - _QL_MB;
const _QL_REFRESH_MS = 120000;
const _QL_RESET_HISTORY_HOURS = 252, _QL_RESET_HISTORY_STEP_MINUTES = 30;
const _QL_RESET_JUMP_MS = 3600000;
const _QL_RESET_HISTORY_CACHE_MS = 300000;
const _QL_LABEL_MIN_Y = _QL_MT + 12;
const _QL_LABEL_MAX_Y = _QL_MT + _QL_PH - 8;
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
    for (const id of panel.buckets) {
        if (id === 'anthropic' && disabledProviders.includes('claude')) continue;
        if (id.startsWith('antigravity_') && disabledProviders.includes('antigravity')) continue;
        const bucket = _qlBucket(id);
        if (!bucket) continue;
        // Skip anthropic when unconfigured/disabled and other 7d telemetry exists.
        if (id === 'anthropic' && !bucket.data_available) {
            const hasActivePeer = panel.buckets.some(otherId => otherId !== 'anthropic' && _qlBucket(otherId)?.data_available);
            if (hasActivePeer) continue;
        }
        // Skip retired Argon when it has no live telemetry.
        if (id === 'antigravity_argon' && !bucket.data_available) continue;
        const meta = _qlPoolMeta(id);
        const lanes = Array.isArray(bucket.lanes) ? bucket.lanes : [];
        const primaryLane = lanes.find(l => l.gated) || lanes[0] || {
            lane: id, label: meta.short, gated: false, blocked: false, release_status: 'no_data',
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
let _quotaPopoverAnchor = null;
let _quotaLinesTimer = null;
let _quotaResetHistory = null, _quotaResetHistoryAt = 0, _quotaResetHistoryPending = null;
let _quotaResetHistoryAttemptAt = 0;
// Server withholds subscription quotas outside owner mode: the panel has nothing to
// govern there, and "no data — owner_mode_only" read as a fault to outside users.
let _quotaLinesOwnerOnly = false;

const _qlX = t => _QL_ML + t * _QL_PW;
const _qlY = p => _QL_MT + (1 - p / 100) * _QL_PH;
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

function _qlShortDurationFromSeconds(totalSeconds) {
    const rounded = Math.max(0, Math.round(Number(totalSeconds)));
    if (!Number.isFinite(rounded)) return '';
    const isRu = typeof orchLocale === 'function' && String(orchLocale()).startsWith('ru');
    const dUnit = isRu ? 'д' : 'd';
    const hUnit = isRu ? 'ч' : 'h';
    const mUnit = isRu ? 'м' : 'm';
    const days = Math.floor(rounded / 86400);
    const hours = Math.floor((rounded % 86400) / 3600);
    const mins = Math.floor((rounded % 3600) / 60);
    if (days > 0) return hours > 0 ? `${days}${dUnit} ${hours}${hUnit}` : `${days}${dUnit}`;
    if (hours > 0) return mins > 0 ? `${hours}${hUnit} ${mins}${mUnit}` : `${hours}${hUnit}`;
    return `${mins}${mUnit}`;
}

function _qlShortWait(lane) {
    const status = String(lane?.release_status || '').trim();
    const seconds = Number(lane?.release_in_seconds);
    if ((status === 'opens_in' || status === 'at_reset') && Number.isFinite(seconds)) {
        return T('in {duration}', {duration: _qlShortDurationFromSeconds(seconds)});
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
    if (now - _quotaResetHistoryAttemptAt < _QL_RESET_HISTORY_CACHE_MS) return _quotaResetHistory;
    if (_quotaResetHistoryPending) return _quotaResetHistoryPending;
    _quotaResetHistoryAttemptAt = now;
    _quotaResetHistoryPending = (async () => {
        const raw = await api(
            `/api/usage/history?hours=${_QL_RESET_HISTORY_HOURS}&step_minutes=${_QL_RESET_HISTORY_STEP_MINUTES}`,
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

function _qlTrace(bucket) {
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
            x: _qlX(Math.max(0, Math.min(1, progress))),
            y: _qlY(util),
        });
    }
    return cleaned;
}

function _qlTone(verdict) {
    return verdict.nodata ? 'ql-nodata' : verdict.blocked ? 'ql-verdict-blocked' : 'ql-verdict-open';
}

// Coordinates are SVG baselines. Reserve the second line before placing a
// point label, so both its title and its detail stay above the bottom axis.
function _qlPlaceY(preferred, rows, {gap = 16, detail = 0, upward = false} = {}) {
    const maxY = _QL_LABEL_MAX_Y - detail;
    const start = Math.min(maxY, Math.max(_QL_LABEL_MIN_Y, preferred));
    const free = row => rows.every(used => Math.abs(used - row) >= gap);
    const direction = upward ? -1 : 1;
    for (const step of [direction, -direction]) {
        for (let row = start; row >= _QL_LABEL_MIN_Y && row <= maxY; row += step) {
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

function _qlTimelineSvg(panel, rule) {
    const now = Date.parse(_quotaLinesData?.generated_at) || Date.now();
    const half = 84 * 60 * 60 * 1000;
    const from = now - half, to = now + half;
    const x = ts => _QL_ML + (ts - from) / (to - from) * _QL_PW;
    const y = _qlY;
    const p = [];
    const day = 86400000, zoneOffset = 7 * 3600000;
    const firstLocalDay = Math.floor((from + zoneOffset) / day) * day - zoneOffset;
    for (let start = firstLocalDay; start < to; start += day) {
        const nightStart = start;
        const nightEnd = start + 8 * 3600000;
        const left = Math.max(from, nightStart), right = Math.min(to, nightEnd);
        if (right > left) p.push(`<rect class="ql-night" x="${x(left)}" y="${_QL_MT}" width="${x(right)-x(left)}" height="${_QL_PH}"/>`);
    }
    for (let pct = 0; pct <= 100; pct += 20) {
        p.push(`<line class="ql-grid" x1="${_QL_ML}" y1="${y(pct)}" x2="${_QL_ML + _QL_PW}" y2="${y(pct)}"/>`);
        p.push(`<text class="ql-axis" x="${_QL_ML - 10}" y="${y(pct) + 4}" text-anchor="end">${pct}%</text>`);
    }
    const tickFormat = new Intl.DateTimeFormat(orchLocale(), {timeZone: 'Asia/Krasnoyarsk', weekday: 'short', hour: '2-digit', hourCycle: 'h23'});
    const twoHours = 2 * 3600000;
    const firstTick = Math.ceil((from + zoneOffset) / twoHours) * twoHours - zoneOffset;
    for (let tick = firstTick; tick <= to; tick += twoHours) {
        const tx = x(tick), parts = Object.fromEntries(tickFormat.formatToParts(new Date(tick)).map(part => [part.type, part.value]));
        const hour = Number(parts.hour);
        const nightBoundary = hour === 0 || hour === 8;
        p.push(`<line class="ql-grid" data-ql-time-tick="${hour}" x1="${tx}" y1="${_QL_MT}" x2="${tx}" y2="${_QL_MT + _QL_PH}"/>`);
        if (nightBoundary) {
            p.push(`<text class="ql-axis ql-time-boundary" data-ql-time-boundary="${hour}" x="${tx}" y="${_QL_MT + _QL_PH + 8}" text-anchor="middle"><tspan x="${tx}">${_escHtml(parts.weekday)}</tspan><tspan x="${tx}" dy="12">${_escHtml(parts.hour)}:00</tspan></text>`);
        } else if (hour % 4 === 0) {
            p.push(`<text class="ql-axis" data-ql-time-label="${hour}" x="${tx}" y="${_QL_MT + _QL_PH + 34}" text-anchor="middle">${_escHtml(parts.hour)}</text>`);
        }
    }

    const timelineEdgeLabels = [];
    const timelineLanes = new Set(_qlLanes(panel).map(lane => lane.lane));
    for (const event of (_quotaLinesData?.rule_history || [])) {
        for (const lane of Object.keys(event.policy?.lane_hard_stop_pct || {})) timelineLanes.add(lane);
    }
    const hardPolicyCuts = [from,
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
            const stop = _qlHardStop(active.policy, lane);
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
                timelineEdgeLabels.push({text: label, title: explanation, y: y(stop) - 5, color: '#fdba74'});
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
        if (bucket.bucket.startsWith('antigravity_')) {
            const lane = entry.primaryLane.lane;
            const resetTimes = [reset, ...(bucket.timeline?.reset_events || []).map(event => event.at)];
            for (const at of new Set(resetTimes)) {
                if (at < from || at > to) continue;
                p.push(`<line class="ql-agy-reset" data-ql-reset="${_escHtml(bucket.bucket)}" stroke="${_qlLaneColor(lane)}" x1="${x(at)}" x2="${x(at)}" y1="${_QL_MT}" y2="${_QL_MT + _QL_PH}"><title>${_escHtml(entry.short)} · ${new Date(at).toISOString()}</title></line>`);
            }
        }
        const cycles = [];
        if (Array.isArray(bucket.timeline?.reset_events)
            && bucket.timeline.reset_events.length > 0) {
            cycles.push(..._qlResetCycles(bucket.timeline.reset_events, reset, duration, now));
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
                    p.push(`<polyline ${lane.startsWith('agy_') ? `style="stroke:${_qlLaneColor(lane)}"` : ''} class="ql-gated ql-timeline-threshold ${colorClass}${projectionClass}" data-ql-timeline-threshold="${_escHtml(lane)}" data-ql-policy-from="${_escHtml(active.effectiveFrom)}" data-ql-window-start="${start / 1000}" data-ql-window-end="${end / 1000}" points="${coords.join(' ')}"/>`);
                    if (segmentRight === to) {
                        const isUnused3p = bucket.bucket === 'antigravity_3p' && (!entry.point || entry.point.util <= 0);
                        if (!isUnused3p) {
                            const value = _qlMonotoneLimitAt(
                                progressAt(segmentRight), segmentRule, lane, span / 60000, windowStart ?? start,
                                _quotaLinesData?.rule_history, segmentRight,
                            );
                            const title = T('threshold {label}', {label: entry.short});
                            timelineEdgeLabels.push({
                                text: T('limit {name}', {name: entry.limitName}),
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
        .filter(entry => entry.point !== null)
        .sort((a, b) => a.point.util - b.point.util);
    let pointIndex = 0;
    const timelinePointRows = [];
    for (const entry of timelinePointEntries) {
        const {primaryLane, short, point} = entry;
        const color = _qlLaneColor(primaryLane.lane);
        p.push(`<circle data-ql-timeline-point="${_escHtml(primaryLane.lane)}" cx="${x(now)}" cy="${y(point.util)}" r="${5.5 + pointIndex * 2}" fill="none" stroke="${color}" stroke-width="2.5"><title>${_escHtml(short)}: ${_formatPercent(point.util)}%</title></circle>`);
        const lowPoint = point.util < 15;
        const labelY = _qlPlaceY(y(point.util) + (lowPoint ? -10 : 4),
            timelinePointRows, {gap: 18, upward: lowPoint});
        p.push(`<text class="ql-timeline-point-label" data-ql-timeline-label="${_escHtml(primaryLane.lane)}" x="${x(now) + 14}" y="${labelY}" text-anchor="start" fill="${color}">${_escHtml(short)} ${_formatPercent(point.util)}%${point.fresh ? '' : T(' (stale)')}</text>`);
        pointIndex++;
    }
    p.push(`<line class="ql-now" x1="${x(now)}" y1="${_QL_MT}" x2="${x(now)}" y2="${_QL_MT + _QL_PH}"/>`);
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
            ...(current ? [{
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
        if (coords.length === 1 && isAgy) {
            const [cx, cy] = coords[0].split(',');
            p.push(`<circle data-ql-timeline-history="${_escHtml(bucket.bucket)}" cx="${cx}" cy="${cy}" r="3" fill="${_qlLaneColor(bucket.lanes[0].lane)}"/>`);
        }
        if (coords.length > 1) p.push(`<polyline class="ql-trace ql-timeline-history ql-trace-${bucket.bucket.replaceAll('_', '-') }" data-ql-timeline-history="${_escHtml(bucket.bucket)}" points="${coords.join(' ')}"/>`);
    }
    const edgeLabelRows = [];
    for (const item of timelineEdgeLabels) {
        const labelY = _qlPlaceY(item.y, edgeLabelRows);
        p.push(`<text class="ql-timeline-edge-label" x="${_QL_ML + _QL_PW - 4}" y="${labelY}" text-anchor="end" fill="${item.color}"><title>${_escHtml(item.title)}</title>${_escHtml(item.text)}</text>`);
    }
    return `<svg class="ql-chart" data-ql-timeline="${_escHtml(panel.key)}" viewBox="0 0 ${_QL_W} ${_QL_H}" preserveAspectRatio="xMidYMid meet">${p.join('')}</svg>`;
}

function _qlChartSvg(panel, rule) {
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

    for (let pct = 0; pct <= 100; pct += 20) {
        p.push(`<line class="ql-grid" x1="${_QL_ML}" y1="${_qlY(pct)}" x2="${_QL_ML + _QL_PW}" y2="${_qlY(pct)}"/>`);
        p.push(`<text class="ql-axis" x="${_QL_ML - 10}" y="${_qlY(pct) + 4}" text-anchor="end">${pct}%</text>`);
    }
    for (let d = 0; d <= 10; d++) {
        const t = d / 10;
        p.push(`<line class="ql-grid" x1="${_qlX(t)}" y1="${_QL_MT}" x2="${_qlX(t)}" y2="${_QL_MT + _QL_PH}"/>`);
        p.push(`<text class="ql-axis" x="${_qlX(t)}" y="${_QL_MT + _QL_PH + 19}" text-anchor="middle">${d * 10}%</text>`);
    }
    p.push(`<text class="ql-axis" x="${_QL_ML + _QL_PW / 2}" y="${_QL_H - 7}" text-anchor="middle">${T('window progress share')}</text>`);

    // Separate thresholds keep each pool's curve, cap and day/night profile accurate.
    const band = [];
    for (let i = 0; i <= 100; i++) { const t = i / 100; band.push(`${_qlX(t)},${_qlY(t * 100)}`); }
    for (let i = 100; i >= 0; i--) { const t = i / 100; band.push(`${_qlX(t)},${_qlY(limitAt(t, 'claude'))}`); }
    p.push(`<polygon class="ql-band" points="${band.join(' ')}"/>`);
    p.push(`<line class="ql-diag" x1="${_qlX(0)}" y1="${_qlY(0)}" x2="${_qlX(1)}" y2="${_qlY(100)}"/>`);
    const gatedLanes = Array.isArray(rule.gated_lanes) ? rule.gated_lanes : [];
    const _ghost = lane => gatedLanes.includes(lane) && !(rule.override_seconds_left > 0) ? '' : ' ql-gated-off';
    const poolEntries = _qlPoolEntries(panel);
    for (const entry of poolEntries) {
        const lane = entry.primaryLane.lane;
        const bucket = entry.bucket;
        if (!bucket?.window) continue;
        if (!lane.startsWith('agy_') && !rule.codex_claude_pacing && lane !== 'claude'
            && !(rule.curved_lanes || []).includes(lane)) continue;
        const points = [];
        for (let i = 0; i <= 100; i++) {
            const t = i / 100;
            points.push(`${_qlX(t)},${_qlY(limitAt(t, lane))}`);
        }
        const colorClass = lane === 'sol' ? ' ql-gated-sol' : '';
        p.push(`<polyline ${lane.startsWith('agy_') ? `style="stroke:${_qlLaneColor(lane)}"` : ''} class="ql-gated${colorClass}${_ghost(lane)}" data-ql-threshold="${_escHtml(lane)}" points="${points.join(' ')}"/>`);
    }

    const hard = Number(rule.hard_stop_pct);
    p.push(`<line class="ql-hard" x1="${_qlX(0)}" y1="${_qlY(hard)}" x2="${_qlX(1)}" y2="${_qlY(hard)}"/>`);
    const stopLabelRows = [];
    const hardTitle = T('hard {pct}% — stop for lanes without own ceiling', {pct: _formatPercent(hard)});
    const hardLabelY = _qlPlaceY(_qlY(hard) - 7, stopLabelRows);
    p.push(`<text class="ql-axis ql-quota-label" data-ql-stop-label="common" x="${_QL_ML + _QL_PW - 4}" y="${hardLabelY}" text-anchor="end" fill="#fdba74"><title>${_escHtml(hardTitle)}</title>${T('stop {pct}%', {pct: _formatPercent(hard)})}</text>`);
    const shownStops = new Set();
    for (const lane of _qlLanes(panel)) {
        const stop = _qlHardStop(rule, lane.lane);
        if (!(stop < hard) || shownStops.has(stop)) continue;
        shownStops.add(stop);
        p.push(`<line class="ql-hard" data-ql-hard-lane="${_escHtml(lane.lane)}" x1="${_qlX(0)}" y1="${_qlY(stop)}" x2="${_qlX(1)}" y2="${_qlY(stop)}"/>`);
        const laneLabel = T(lane.label || lane.lane);
        const laneStopTitle = T('{label} — hard {pct}%', {label: laneLabel, pct: _formatPercent(stop)});
        const stopLabelY = _qlPlaceY(_qlY(stop) - 7, stopLabelRows);
        p.push(`<text class="ql-axis ql-quota-label" data-ql-stop-label="${_escHtml(lane.lane)}" x="${_QL_ML + _QL_PW - 4}" y="${stopLabelY}" text-anchor="end" fill="#fdba74"><title>${_escHtml(laneStopTitle)}</title>${T('stop {pct}%', {pct: _formatPercent(stop)})}</text>`);
    }
    p.push(`<line class="ql-orch" x1="${_qlX(0)}" y1="${_qlY(100)}" x2="${_qlX(1)}" y2="${_qlY(100)}"/>`);
    p.push(`<text class="ql-axis ql-halo" x="${_QL_ML + 6}" y="${_qlY(100) + 15}" fill="#c7d2fe"><title>${T('orchestrator always runs — no limit')}</title>${T('orchestrator ∞')}</text>`);

    const traceNotices = [];
    const pointLabelRows = [];
    for (const {bucket, primaryLane, point} of poolEntries) {
        const points = _qlTrace(bucket);
        if (points.length < 2) {
            if (point && point.progress === null) {
                p.push(`<line class="ql-noprogress" data-ql-flat="${_escHtml(bucket.bucket)}" x1="${_qlX(0)}" y1="${_qlY(point.util)}" x2="${_qlX(1)}" y2="${_qlY(point.util)}"/>`);
            }
            continue;
        }
        const traceClass = `ql-trace ql-trace-${bucket.bucket.replaceAll('_', '-')}`;
        const tracePoints = points.map(item => `${item.x},${item.y}`).join(' ');
        p.push(`<polyline class="${traceClass}" points="${tracePoints}"/>`);
        if (point && point.progress === null) {
            p.push(`<line class="ql-noprogress" data-ql-flat="${_escHtml(bucket.bucket)}" x1="${_qlX(0)}" y1="${_qlY(point.util)}" x2="${_qlX(1)}" y2="${_qlY(point.util)}"/>`);
        }
    }

    const sortedEntries = poolEntries
        .filter(entry => entry.point !== null)
        .sort((a, b) => a.point.util - b.point.util);
    let chartIdx = 0;
    for (const entry of sortedEntries) {
        const {bucket, lanes, primaryLane, blockedLanes, short, point} = entry;
        if (point.progress === null) {
            if (chartIdx === 0) {
                p.push(`<text class="ql-axis ql-halo" x="${_QL_ML + 6}" y="${_qlY(point.util) - 8}" fill="#e2e8f0">${T('{label}: reset time unknown — only hard {pct}%', {label: _escHtml(short), pct: _formatPercent(_qlHardStop(rule, primaryLane.lane))})}</text>`);
            }
            chartIdx++;
            continue;
        }
        chartIdx++;
        const x = _qlX(point.progress), y = _qlY(point.util);
        p.push(`<line class="ql-cursor" x1="${x}" y1="${_QL_MT}" x2="${x}" y2="${_QL_MT + _QL_PH}"/>`);
        const right = point.progress > 0.6;
        const dx = right ? -12 : 12;
        const color = _qlLaneColor(primaryLane.lane);
        const markerClass = `ql-point-${primaryLane.lane || 'lane'}`;
        const anchor = right ? 'end' : 'start';
        const lowPoint = point.util < 15;
        const showDetail = point.util > 0 || blockedLanes.length > 0;
        const nearHardStop = Math.abs(y - _qlY(hard)) < 28;
        const stackedLabelY = _qlPlaceY(nearHardStop ? y + 36 : y - 20,
            pointLabelRows, showDetail ? {gap: 30, detail: 13, upward: lowPoint} : {gap: 22, detail: 0, upward: lowPoint});
        p.push(`<circle data-ql-point="${_escHtml(primaryLane.lane)}" class="${markerClass}" cx="${x}" cy="${y}" r="5.5" fill="none" stroke="${color}" stroke-width="2.5"/>`);
        const laneLimit = Number.isFinite(primaryLane.limit_pct) ? Number(primaryLane.limit_pct) : null;
        const laneDetails = lanes.map(l => {
            const lim = Number.isFinite(l.limit_pct) ? `, ${T('limit {limit}%', {limit: _formatPercent(l.limit_pct, 1)})}` : '';
            return `${T(l.label || l.lane)}${lim}`;
        }).join(' · ');
        const labelTitle = `${T('actual {util}% · expected {expected}%', {
            util: _formatPercent(point.util), expected: _formatPercent(point.progress * 100),
        })}${laneDetails ? ` · ${laneDetails}` : ''}`;
        p.push(`<text class="ql-quota-label ql-point-label" data-ql-label="${_escHtml(primaryLane.lane)}" x="${x + dx}" y="${stackedLabelY}" text-anchor="${anchor}" fill="${color}"><title>${_escHtml(labelTitle)}</title>${_escHtml(short)} ${_formatPercent(point.util)}%${point.fresh ? '' : T(' (stale)')}</text>`);
        if (showDetail) {
            const detail = T('pace {pct}%', {pct: _formatPercent(point.progress * 100)});
            p.push(`<text class="ql-axis ql-quota-label" data-ql-detail="${_escHtml(primaryLane.lane)}" x="${x + dx}" y="${stackedLabelY + 12}" text-anchor="${anchor}"><title>${_escHtml(labelTitle)}</title>${detail}</text>`);
        }
    }

    return {
        svg: `<svg class="ql-chart" data-ql-chart="${_escHtml(panel.key)}" viewBox="0 0 ${_QL_W} ${_QL_H}" preserveAspectRatio="xMidYMid meet">${p.join('')}</svg>`,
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
            // State redraws from server response, not from our intent.
            _quotaMapData = null;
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
}

async function fetchQuotaLines() {
    try {
        const usageInFlight = typeof _usageFetchPromise !== 'undefined'
            ? _usageFetchPromise
            : null;
        let dataRaw;
        if (usageInFlight) {
            await usageInFlight;
            if (!_quotaMapData) throw new Error('quota-map request failed');
            dataRaw = _quotaMapData;
        } else {
            dataRaw = await _fetchQuotaMapShared();
        }
        const data = typeof dataRaw === 'string' ? JSON.parse(dataRaw) : dataRaw;
        const resetHistory = await _qlLoadResetHistory();
        _qlApplyWindowResetHistory(data, resetHistory);
        _quotaLinesOwnerOnly = !!data && data.data_available === false && data.error === 'owner_mode_only';
        if (data && data.data_available === false) {
            _quotaLinesData = null;
            _quotaLinesError = T('no data — {error}', {error: data.error || T('server did not send quota map')});
        } else {
            _quotaLinesData = data;
            _quotaLinesLast = data;
            _quotaLinesError = '';
        }
    } catch (e) {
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

function _qlProviderPanelHtml(providerId) {
    const buckets = _QL_CHIP_BUCKETS[providerId];
    if (!buckets || !_quotaLinesData || _quotaLinesData.data_available === false) return '';
    const panel = {key: `chip-${providerId}`, title: T('Pool quotas (7d)'), sub: T('0–100%'), buckets};
    if (!buckets.some(_qlBucket)) return '';
    return `<div class="ql-chip-panel" data-ql-chip-panel="${providerId}">${_qlPanelHtml(panel)}</div>`;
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
    root.style.top = '';
    _quotaPopoverAnchor = null;
    return true;
}

function _qlTogglePopover(anchor) {
    const root = document.getElementById('quota-lines');
    if (!root) return;
    if (_quotaPopoverAnchor === anchor && _qlClosePopover()) return;
    document.getElementById('usage-popover')?.remove();
    _quotaLinesOpen = true;
    renderQuotaLines();
    root.classList.add('ql-popover-open');
    root.style.top = `${anchor.getBoundingClientRect().bottom + 6}px`;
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
        gateChipHtml: _qlGateChipHtml,
        togglePopover: _qlTogglePopover,
        closePopover: _qlClosePopover,
        limitAt: _qlLimitAt,
        monotoneLimitAt: _qlMonotoneLimitAt,
        setErrorForTest(value) { _quotaLinesError = value || ''; renderQuotaLines(); },
    };
})();
