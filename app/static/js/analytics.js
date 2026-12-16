// Usage Analytics control room. One snapshot powers every view.
let _analyticsChart = null;
let _analyticsPeriod = 'week';
let _analyticsView = 'overview';
let _analyticsPayload = null;
let _analyticsAgentFilter = 'all';
let _analyticsSelectedAgent = null;
let _analyticsRequestVersion = 0;

const _analyticsPeriods = {
    today: { label: T('Today'), days: 1 },
    week: { label: T('7 days'), days: 7 },
    month: { label: T('30 days'), days: 30 },
    all: { label: T('All time'), days: 9999 },
};

const _analyticsViews = {
    overview: T('Pools & costs'),
    hub: T('Hub'),
    speeds: T('Model speed'),
    agents: T('Agents'),
    efficiency: T('Efficiency'),
    reliability: T('Reliability'),
};

// Chart.js — 204 КБ ради одной диаграммы в этой модалке. Он качался на КАЖДОЙ загрузке
// дашборда, а модалку открывают единицы раз в день (#64). Теперь грузится при открытии,
// один раз за жизнь страницы. Адрес берётся из шаблона — там же, где версия для кеша.
let _chartJsPromise = null;

function _ensureChartJs() {
    if (typeof Chart !== 'undefined') return Promise.resolve();
    if (_chartJsPromise) return _chartJsPromise;
    const src = document.getElementById('analytics-modal')?.dataset.chartSrc;
    _chartJsPromise = src
        ? new Promise((resolve, reject) => {
            const el = document.createElement('script');
            el.src = src;
            el.onload = resolve;
            el.onerror = () => reject(new Error(T('failed to load {src}', {src})));
            document.head.appendChild(el);
        })
        : Promise.reject(new Error(T('analytics modal markup missing data-chart-src')));
    return _chartJsPromise;
}

function openAnalyticsModal() {
    const modal = document.getElementById('analytics-modal');
    if (!modal) return;
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    _analyticsPayload = null;
    _analyticsRenderControls();
    document.addEventListener('keydown', _analyticsEscHandler);
    // старт загрузки заранее, параллельно запросу данных; отказ покажет _analyticsRenderChart
    _ensureChartJs().catch(() => {});
    _analyticsLoad();
}

function closeAnalyticsModal() {
    const modal = document.getElementById('analytics-modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    _analyticsRequestVersion += 1;
    _analyticsDestroyChart();
    document.removeEventListener('keydown', _analyticsEscHandler);
}

function _analyticsEscHandler(event) {
    if (event.key === 'Escape') closeAnalyticsModal();
}

function _analyticsDestroyChart() {
    if (_analyticsChart) {
        _analyticsChart.destroy();
        _analyticsChart = null;
    }
}

function _analyticsRenderControls() {
    const periods = document.getElementById('analytics-periods');
    const views = document.getElementById('analytics-view-tabs');
    const close = document.getElementById('analytics-close');
    if (periods) {
        periods.innerHTML = Object.entries(_analyticsPeriods).map(([key, item]) =>
            `<button type="button" data-analytics-period="${key}" class="${key === _analyticsPeriod ? 'active' : ''}">${item.label}</button>`
        ).join('');
        periods.querySelectorAll('[data-analytics-period]').forEach(button => {
            button.addEventListener('click', () => {
                const next = button.dataset.analyticsPeriod;
                if (next === _analyticsPeriod) return;
                _analyticsPeriod = next;
                _analyticsSelectedAgent = null;
                _analyticsRenderControls();
                _analyticsLoad();
            });
        });
    }
    if (views) {
        views.innerHTML = Object.entries(_analyticsViews).map(([key, label]) =>
            `<button type="button" role="tab" aria-selected="${key === _analyticsView}" data-analytics-view="${key}" class="${key === _analyticsView ? 'active' : ''}">${label}</button>`
        ).join('');
        views.querySelectorAll('[data-analytics-view]').forEach(button => {
            button.addEventListener('click', () => {
                if (_analyticsView === button.dataset.analyticsView) return;
                const wasHub = _analyticsView === 'hub';
                _analyticsView = button.dataset.analyticsView;
                _analyticsRenderControls();
                views.querySelector('[aria-selected="true"]').focus({preventScroll: true});
                if (_analyticsView === 'hub' || (wasHub && !_analyticsPayload)) _analyticsLoad();
                else _analyticsRender();
            });
        });
    }
    if (close) close.onclick = closeAnalyticsModal;
}

async function _analyticsLoad() {
    const body = document.getElementById('analytics-body');
    if (!body) return;
    _analyticsDestroyChart();
    const requestVersion = ++_analyticsRequestVersion;
    if (_analyticsView === 'hub') return _loadHubUsagePanel(body);
    _analyticsPayload = null;
    body.innerHTML = '<div class="analytics-state"><span class="analytics-loader"></span>' + T('Collecting unified snapshot…') + '</div>';
    const days = _analyticsPeriods[_analyticsPeriod].days;
    try {
        const payload = await api(`/api/usage/analytics?days=${days}`, { timeoutMs: 15000 });
        if (requestVersion !== _analyticsRequestVersion) return;
        _analyticsPayload = payload;
        _analyticsRenderQuality();
        _analyticsRender();
    } catch (error) {
        if (requestVersion !== _analyticsRequestVersion) return;
        _analyticsPayload = null;
        _analyticsRenderQuality();
        body.innerHTML = `<div class="analytics-state analytics-state-error"><strong>${T('Snapshot unavailable')}</strong><span>${_analyticsEsc(error && error.message ? error.message : T('Unknown error'))}</span></div>`;
    }
}

function _analyticsRenderQuality() {
    const quality = document.getElementById('analytics-quality');
    if (!quality) return;
    if (!_analyticsPayload) {
        quality.innerHTML = '<span class="analytics-badge analytics-badge-danger">' + T('no data') + '</span>';
        return;
    }
    const period = _analyticsPayload.period || {};
    const generated = _analyticsDateTime(_analyticsPayload.generated_at);
    quality.innerHTML = `${period.complete
        ? '<span class="analytics-badge analytics-badge-ok">' + T('full window') + '</span>'
        : '<span class="analytics-badge analytics-badge-warn">' + T('partial history') + '</span>'}
        <span class="analytics-generated">${generated}</span>`;
}

function _analyticsRender() {
    const body = document.getElementById('analytics-body');
    if (!body || !_analyticsPayload) return;
    _analyticsDestroyChart();
    if (_analyticsView === 'agents') {
        _analyticsRenderAgents(body);
    } else if (_analyticsView === 'speeds') {
        _analyticsRenderSpeeds(body);
    } else if (_analyticsView === 'efficiency') {
        _analyticsRenderEfficiency(body);
    } else if (_analyticsView === 'reliability') {
        _analyticsRenderReliability(body);
    } else {
        _analyticsRenderOverview(body);
    }
}

function _analyticsRenderSpeeds(body) {
    const speeds = _analyticsPayload.model_speeds || {};
    const current = speeds.current || {};
    const lastHour = current.last_hour || [];
    const lastDay = current.last_day || [];
    const models = [...new Map([...lastHour, ...lastDay].map(item => [
        `${item.runtime}:${item.model}`, item,
    ])).values()].sort((a, b) => a.model.localeCompare(b.model));
    const hourByModel = new Map(lastHour.map(item => [`${item.runtime}:${item.model}`, item]));
    const dayByModel = new Map(lastDay.map(item => [`${item.runtime}:${item.model}`, item]));
    const cards = models.map(item => {
        const key = `${item.runtime}:${item.model}`;
        const hour = hourByModel.get(key);
        const day = dayByModel.get(key);
        const value = (point, windowLabel) => `<div class="analytics-speed-value">
            <b>${_analyticsSpeed(point?.median_tokens_per_second)}</b>
            <small>${windowLabel}${point ? ' · ' + _analyticsSpeedDetails(point) : ''}</small>
        </div>`;
        return `<article class="analytics-speed-card" data-analytics-speed-model="${_analyticsEsc(item.model)}">
            <div><strong class="ds-model-text" style="--ds-c:${modelColorVar(item.model)}">${_analyticsEsc(item.model)}</strong><span>${_analyticsEsc(item.runtime)}</span></div>
            ${value(hour, T('last hour'))}
            ${value(day, T('last 24 hours'))}
        </article>`;
    }).join('');
    body.innerHTML = `<section class="analytics-speed-grid">
        <article class="analytics-panel">
            <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Generation')}</span><h3>${T('Model speed')}</h3></div><span>${T('Median output tokens per second')}</span></div>
            <div class="analytics-speed-cards">${cards || `<div class="analytics-empty">${T('No timed model turns in this period.')}</div>`}</div>
            <p class="analytics-footnote">${T('Speed uses API time, estimated model time with overlapping tool intervals removed once, or full turn time. Incomplete samples are excluded. Estimated output counts are marked separately.')}</p>
        </article>
        <article class="analytics-panel">
            <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Trend')}</span><h3>${T('Generation speed over time')}</h3></div><span>${Number(speeds.bucket_seconds) === 3600 ? T('hourly') : T('daily')}</span></div>
            ${(speeds.series || []).length ? '<div class="analytics-chart-wrap"><canvas id="analytics-speed-chart"></canvas></div>' : `<div class="analytics-empty">${T('No timed model turns in this period.')}</div>`}
        </article>
    </section>`;
    _analyticsRenderSpeedChart(speeds.series || [], speeds.bucket_seconds);
}

function _analyticsSpeed(value) {
    return value == null ? T('no data') : `${_analyticsNumber(value)} ${T('tokens/s')}`;
}

function _analyticsDurationBasis(basis) {
    if (basis === 'api') return T('API time');
    if (basis === 'model_estimate') return T('Estimated model time (tool intervals removed)');
    if (basis === 'turn') return T('Turn time');
    return basis === 'mixed' ? T('Mixed duration basis') : T('no data');
}

function _analyticsSpeedDetails(point) {
    const count = T('{n} turns', {n: _analyticsNumber(point.samples)});
    const estimated = point.estimated_output_samples
        ? ' · ' + T('{n} with estimated output', {n: _analyticsNumber(point.estimated_output_samples)}) : '';
    return `${count} · ${_analyticsDurationBasis(point.duration_basis)}${estimated}`;
}

async function _analyticsRenderSpeedChart(series, bucketSeconds) {
    const canvas = document.getElementById('analytics-speed-chart');
    if (!canvas || !series.length) return;
    try {
        await _ensureChartJs();
    } catch (e) {
        canvas.replaceWith(Object.assign(document.createElement('div'), {
            className: 'analytics-text-warn', textContent: T('Chart not rendered: {error}', {error: e.message}),
        }));
        return;
    }
    const times = series.map(point => Date.parse(point.bucket)).sort((a, b) => a - b);
    const interval = Number(bucketSeconds) === 86400 ? 86400000 : 3600000;
    const labels = [];
    for (let time = times[0]; time <= times.at(-1); time += interval) labels.push(time);
    const models = [...new Map(series.map(point => [
        `${point.runtime}:${point.model}`, point,
    ])).values()];
    // Линия модели — её цвет из дизайн-системы, тот же, что у бейджа в списке агентов.
    const datasets = models.map(item => {
        const key = `${item.runtime}:${item.model}`;
        const points = new Map(series.filter(point => `${point.runtime}:${point.model}` === key)
            .map(point => [Date.parse(point.bucket), point]));
        return {
            label: `${item.model} (${item.runtime})`,
            data: labels.map(label => points.get(label)?.median_tokens_per_second ?? null),
            samples: labels.map(label => points.get(label)),
            borderColor: modelColor(item.model, item.provider),
            backgroundColor: modelColor(item.model, item.provider),
            pointRadius: 2,
            tension: .2,
            spanGaps: false,
        };
    });
    _analyticsChart = new Chart(canvas, {
        type: 'line',
        data: { labels: labels.map(label => _analyticsDateTime(new Date(label).toISOString())), datasets },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { position: 'bottom', labels: { color: '#94a3b8', boxWidth: 10, font: { size: 9 } } },
                tooltip: { callbacks: { label(ctx) {
                    const point = ctx.dataset.samples[ctx.dataIndex];
                    return point ? `${ctx.dataset.label} · ${_analyticsSpeed(ctx.raw)} · ${_analyticsSpeedDetails(point)}` : '';
                } } },
            },
            scales: {
                x: { ticks: { color: '#64748b', maxTicksLimit: 10, font: { size: 8 } }, grid: { display: false } },
                y: { beginAtZero: true, title: { display: true, text: T('tokens/s'), color: '#94a3b8' }, ticks: { color: '#64748b', font: { size: 8 } }, grid: { color: 'rgba(51, 65, 85, .35)' } },
            },
        },
    });
}

function _analyticsRenderOverview(body) {
    const data = _analyticsPayload;
    const summary = data.summary || {};
    const lifetime = summary.lifetime || {};
    const providers = data.providers || {};
    const providerCards = Object.keys(_PROVIDER_META)
        .filter(provider => providers[provider] || _analyticsCapacity(provider))
        .map(provider => _analyticsProviderCard(provider, providers[provider] || {}))
        .join('');
    const routing = _analyticsRoutingSignal();
    const linkedTasks = Number(summary.linked_completed_tasks || 0);
    const observedTasks = Number(
        summary.fully_costed_linked_tasks
        ?? summary.fully_observed_linked_tasks
        ?? linkedTasks
    );
    const taskCostPartial = summary.task_cost_coverage_complete === false;
    const taskCost = taskCostPartial
        ? T('partial data')
        : summary.cost_per_linked_task == null
        ? T('no linkage')
        : _analyticsMoney(summary.cost_per_linked_task);
    const linkageCoverage = `${_analyticsNumber(linkedTasks)} / ${_analyticsNumber(summary.completed_tasks)}`;
    const taskCostDetail = taskCostPartial
        ? T('precisely estimated {observed} / {linked} · linkage {coverage}', {
            observed: _analyticsNumber(observedTasks),
            linked: _analyticsNumber(linkedTasks),
            coverage: linkageCoverage
        })
        : T('linkage coverage {coverage}', {coverage: linkageCoverage});
    const pricedTurns = Number(summary.priced_turns ?? summary.agent_turns ?? 0);
    const unaccountedTurns = Number(summary.unaccounted_turns || 0);
    const observedCostDetail = T('{priced} priced turns', {priced: _analyticsNumber(pricedTurns)})
        + (unaccountedTurns ? ` · ${T('{n} unaccounted', {n: _analyticsNumber(unaccountedTurns)})}` : '');

    const apiCredits = data.claude_api_credits || {};
    const creditState = apiCredits.available
        ? T('Available for selected workflow tasks')
        : T(({missing_key: 'API key not configured',
            expired: 'Credits expired', exhausted: 'Credits exhausted',
            unknown_usage: 'Tracking unavailable'}[apiCredits.reason]) || 'no data');

    body.innerHTML = `
        ${_analyticsWakePanel()}
        <section class="analytics-route analytics-route-${routing.tone}">
            <div><span class="analytics-eyebrow">${T('Where to route now')}</span><strong>${routing.title}</strong></div>
            <p>${routing.detail}</p>
        </section>
        <section>
            <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Two independent pools')}</span><h3>${T('Pools and costs')}</h3></div><span>${T('Costs are virtual, limits are subscription-based')}</span></div>
            <div class="analytics-provider-grid">${providerCards || '<div class="analytics-empty">' + T('Provider data not yet accumulated.') + '</div>'}</div>
        </section>
        <section class="analytics-panel" data-analytics-api-credits>
            <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Claude workflow tasks')}</span><h3>${T('Claude API credits')}</h3></div><span>${creditState}</span></div>
            <div class="analytics-reliability-stats">
                <div><span>${T('Estimated remaining')}</span><strong>${_analyticsMoney(apiCredits.remaining_usd)}</strong></div>
                <div><span>${T('Tracked spend')}</span><strong>${_analyticsMoney(apiCredits.tracked_spend_usd)}</strong></div>
                <div><span>${T('Balance baseline')}</span><strong>${_analyticsDateTime(apiCredits.baseline_at)}</strong></div>
                <div><span>${T('Credits expire')}</span><strong>${_analyticsDateTime(apiCredits.expires_at)}</strong></div>
            </div>
            <p class="analytics-footnote">${T('Usage estimate includes only Claude API-credit turns recorded by Orchestra; other Console clients are not included.')}</p>
        </section>
        <section class="analytics-kpi-grid">
            ${_analyticsKpi(T('For period'), _analyticsMoney(summary.observed_cost_usd), observedCostDetail)}
            ${_analyticsKpi(T('Task cost'), taskCost, taskCostDetail)}
            ${_analyticsKpi(T('Active now'), _analyticsNumber(lifetime.active_agents), T('{n} agents total', {n: _analyticsNumber(lifetime.agents)}))}
            ${_analyticsKpi(T('All time'), _analyticsMoney(lifetime.cost_usd), T('{n} turns', {n: _analyticsNumber(lifetime.turns)}))}
        </section>
        <section class="analytics-overview-grid">
            <article class="analytics-panel analytics-chart-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Burn rate')}</span><h3>${T('Daily spend')}</h3></div><span>${T('Claude + Codex, stacked')}</span></div>
                <div class="analytics-chart-wrap">${(data.daily || []).length ? '<canvas id="analytics-chart"></canvas>' : '<div class="analytics-empty">' + T('No turn cost data for period.') + '</div>'}</div>
            </article>
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Dispatcher')}</span><h3>${T('Signals')}</h3></div></div>
                <div class="analytics-signal-list">
                    ${_analyticsSignalRows()}
                </div>
            </article>
        </section>`;
    const historyRows = (data.claude_history_comparison || []).map(item => {
        const triple = key => {
            const format = value => _analyticsNumber((value || {})[key] || 0);
            return `${format(item.orchestra)} / ${format(item.claude_history)} / ${format(item.difference)}`;
        };
        return `<tr><td>${_analyticsEsc(item.day)}</td><td>${_analyticsEsc(item.project)}</td>
            <td>${triple('input_tokens')}</td><td>${triple('output_tokens')}</td>
            <td>${triple('cache_read_tokens')}</td><td>${triple('cache_write_tokens')}</td></tr>`;
    }).join('');
    body.querySelector('.analytics-overview-grid').insertAdjacentHTML('afterend', `
        <section class="analytics-panel">
            <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Claude history')}</span><h3>${T('Orchestra / history / difference')}</h3></div></div>
            <div class="analytics-table-wrap"><table class="analytics-table"><thead><tr>
                <th>${T('Day')}</th><th>${T('Project')}</th><th>${T('Input')}</th><th>${T('Output')}</th>
                <th>${T('Cache read')}</th><th>${T('Cache write')}</th>
            </tr></thead><tbody>${historyRows || `<tr><td colspan="6">${T('No Claude history collected yet.')}</td></tr>`}</tbody></table></div>
            <p class="analytics-footnote">${T('Each token cell is Orchestra / Claude history / history minus Orchestra.')}</p>
        </section>`);
    const wakeButton = body.querySelector('[data-analytics-wake]');
    if (wakeButton) wakeButton.onclick = () => _analyticsScheduleWake(wakeButton);
    _analyticsRenderChart(data.daily || []);
}

function _analyticsWakePanel() {
    const wake = _analyticsPayload.wake_after_reset || {};
    const scheduled = wake.scheduled || [];
    const manual = wake.manual || [];
    const unavailable = wake.unavailable || [];
    const warnings = wake.warnings || [];
    const lines = [];
    let tone = 'neutral';
    for (const item of scheduled) {
        const names = (item.agents || []).map(_analyticsEsc).join(', ');
        const provider = _analyticsEsc(item.provider || 'provider');
        if (item.preserved) {
            const covered = names || T('current turns not covered');
            lines.push(T('Previous timer {provider} at {time}: {covered}.', {
                provider,
                time: _analyticsDateTime(item.reset_at),
                covered
            }));
        } else if (item.reason === 'available_now') {
            lines.push(T('Waking {provider} now: {names}.', {
                provider,
                names: names || '—'
            }));
        } else {
            lines.push(T('Scheduled {provider} at {time}: {names}.', {
                provider,
                time: _analyticsDateTime(item.reset_at),
                names: names || '—'
            }));
        }
    }
    for (const item of manual) {
        const names = (item.agents || []).map(_analyticsEsc).join(', ');
        const url = _analyticsEsc(item.manual_action_url || 'https://claude.ai/settings/usage');
        lines.push(T('Will not wake automatically: {names}. Base quota not reset by timer; check limit in <a href="{url}" target="_blank" rel="noopener">Claude Usage</a> and press the button again.', {
            names: names || '—',
            url
        }));
    }
    for (const item of unavailable) {
        const names = (item.agents || []).map(_analyticsEsc).join(', ');
        lines.push(T('Not scheduled: {names}. {reason}.', {
            names: names || '—',
            reason: _analyticsEsc(item.reason || T('No fresh quota data'))
        }));
    }
    for (const item of warnings) {
        const names = (item.agents || []).map(_analyticsEsc).join(', ');
        lines.push(T('Warning for {names}: {reason}.', {
            names: names || '—',
            reason: _analyticsEsc(item.reason || T('plan not updated'))
        }));
    }
    if (manual.length || unavailable.length) {
        tone = 'danger';
    } else if (warnings.length) {
        tone = 'danger';
    } else if (scheduled.length) {
        tone = 'ok';
    }
    if (!lines.length) {
        lines.push(
            wake.candidate_count
                ? T('Nothing scheduled.')
                : T('Nothing scheduled: no agents whose last turn ended by subscription limit.')
        );
    }
    const detail = lines.join('<br>');
    return `<section class="analytics-wake analytics-wake-${tone}">
        <div>
            <span class="analytics-kicker">${T('Recovery')}</span>
            <strong>${T('Wake after reset')}</strong>
            <p data-analytics-wake-status>${detail}</p>
        </div>
        <button type="button" data-analytics-wake>${T('Wake after reset')}</button>
    </section>`;
}

async function _analyticsScheduleWake(button) {
    const status = button.closest('.analytics-wake').querySelector('[data-analytics-wake-status]');
    button.disabled = true;
    button.textContent = T('Scheduling…');
    try {
        const result = await api('/api/usage/wake-after-reset', { method: 'POST' });
        _analyticsPayload.wake_after_reset = result;
        _analyticsRender();
    } catch (error) {
        status.textContent = error && error.message ? error.message : T('Failed to set timer.');
        button.disabled = false;
        button.textContent = T('Retry');
    }
}

function _analyticsProviderCard(provider, stats) {
    const meta = _PROVIDER_META[provider] || {
        title: provider, runtime: '', provider: 'unknown', windows: () => [],
    };
    const capacity = _analyticsCapacity(provider);
    const { title, runtime } = meta;
    const ttl = stats.cache_persistent
        ? '∞'
        : stats.cache_ttl_seconds
        ? `${Math.round(stats.cache_ttl_seconds / 60)} min${stats.cache_ttl_approximate ? ' ≈' : ''}`
        : '—';
    let windows = '';
    if (capacity) {
        windows = meta.windows(capacity)
            .filter(([, value]) => value && value.utilization != null)
            .map(([label, value]) => _analyticsWindow(label, value))
            .join('');
        if (provider === 'codex' && capacity.spark) {
            const sparkWindows = [capacity.spark.primary, capacity.spark.secondary]
                .filter(value => value && value.utilization != null);
            if (sparkWindows.length) {
                windows += `<div class="analytics-spark"><span>${T('Spark — separate pool')}</span>${sparkWindows.map(value => _analyticsWindow(windowLabel(value.window_minutes), value)).join('')}</div>`;
            }
        }
    }
    return `<article class="analytics-provider" style="--ds-c:${providerColorVar(meta.provider)}" data-analytics-provider="${provider}">
        <div class="analytics-provider-head">
            <div><span class="analytics-provider-dot"></span><div><h3>${T(title)}</h3><p>${T(runtime)}</p></div></div>
            <strong>${_analyticsMoney(stats.cost_usd)}${stats.unaccounted_turns ? ` <small>· ${T('{n} unaccounted', {n: _analyticsNumber(stats.unaccounted_turns)})}</small>` : ''}</strong>
        </div>
        <div class="analytics-provider-metrics">
            <div><span>${T('Turns')}</span><strong>${_analyticsNumber(stats.turns)}</strong></div>
            <div><span>${T('Cache hit')}</span><strong>${stats.cache_hit_pct == null ? '—' : `${_formatPercent(stats.cache_hit_pct)}%`}</strong></div>
            <div><span>${T('Cold starts')}</span><strong>${_analyticsNumber(stats.cold_starts)}</strong></div>
            <div><span>${T('TTL')}</span><strong>${ttl}</strong></div>
        </div>
        <div class="analytics-window-list">${windows || '<span class="analytics-muted">' + T('Provider limits unavailable — values not substituted with zeros.') + '</span>'}</div>
    </article>`;
}

function _analyticsWindow(label, value) {
    const pct = Math.max(0, Math.min(Number(value.utilization) || 0, 100));
    const formattedPct = _formatPercent(pct);
    const tone = pct >= 80 ? 'danger' : pct >= 55 ? 'warn' : 'ok';
    return `<div class="analytics-window">
        <div><span>${T(label)}</span><strong class="analytics-text-${tone}">${formattedPct}%</strong></div>
        <div class="analytics-meter"><i class="analytics-meter-${tone}" style="width:${formattedPct}%"></i></div>
        <small>${value.resets_at ? T('reset {time}', {time: _analyticsDateTime(value.resets_at)}) : T('reset unknown')}</small>
    </div>`;
}

function _analyticsRoutingSignal() {
    const claude = _analyticsCapacity('claude');
    const codex = _analyticsCapacity('codex');
    const claudeValues = claude ? [claude.five_hour, claude.seven_day].filter(Boolean).map(item => Number(item.utilization)) : [];
    const codexValues = codex ? [codex.primary, codex.secondary].filter(Boolean).map(item => Number(item.utilization)) : [];
    if (!claudeValues.length || !codexValues.length) {
        return {
            tone: 'neutral',
            title: T('Insufficient limit data'),
            detail: T('Routing not guessed: at least one provider snapshot missing.')
        };
    }
    const claudePressure = Math.max(...claudeValues);
    const codexPressure = Math.max(...codexValues);
    const provider = codexPressure <= claudePressure ? 'Codex' : 'Claude';
    return {
        tone: Math.min(claudePressure, codexPressure) >= 80 ? 'danger' : 'ok',
        title: T('{provider} — freer', {provider}),
        detail: T('Claude peak load {claude}%, Codex {codex}%. This is a pool load signal, not automatic switching.', {
            claude: _formatPercent(claudePressure),
            codex: _formatPercent(codexPressure)
        }),
    };
}

function _analyticsSignalRows() {
    const agents = _analyticsPayload.agents || [];
    const anomalies = agents.filter(agent => agent.anomaly);
    const providers = _analyticsPayload.providers || {};
    const cold = Object.entries(providers)
        .sort((a, b) => (b[1].cold_starts || 0) - (a[1].cold_starts || 0))[0];
    const period = _analyticsPayload.period || {};
    return `
        <div class="analytics-signal"><span class="${anomalies.length ? 'analytics-text-warn' : 'analytics-text-ok'}">${anomalies.length ? T('CHECK') : T('OK')}</span><div><strong>${T('{n} anomalous agents', {n: anomalies.length})}</strong><p>${T('Signal: priced turn cost ≥ 4× median with two or more priced turns.')}</p></div></div>
        <div class="analytics-signal"><span>${cold ? _analyticsEsc(cold[0].toUpperCase()) : '—'}</span><div><strong>${cold ? T('{n} cold starts', {n: _analyticsNumber(cold[1].cold_starts)}) : T('Cache still empty')}</strong><p>${T('Cache lifetime computed separately per client.')}</p></div></div>
        <div class="analytics-signal"><span class="${period.complete ? 'analytics-text-ok' : 'analytics-text-warn'}">${period.complete ? T('FULL') : T('PART')}</span><div><strong>${period.complete ? T('Full window') : T('Partial retention')}</strong><p>${period.observed_from ? T('Observing since {time}.', {time: _analyticsDateTime(period.observed_from)}) : T('No observations for period.')}</p></div></div>`;
}

function _analyticsRenderAgents(body) {
    const allAgents = _analyticsPayload.agents || [];
    const agents = allAgents.filter(agent => {
        if (_analyticsAgentFilter === 'anomaly') return agent.anomaly;
        if (_PROVIDER_META[_analyticsAgentFilter]) return agent.provider === _analyticsAgentFilter;
        return true;
    });
    const selected = _analyticsSelectedAgent
        ? allAgents.find(agent => String(agent.id) === String(_analyticsSelectedAgent))
        : null;
    body.innerHTML = `
        <section class="analytics-panel analytics-agents-panel">
            <div class="analytics-section-head analytics-filter-head">
                <div><span class="analytics-kicker">${T('Fleet')}</span><h3>${T('Agents and costs')}</h3></div>
                <div class="analytics-filters">
                    ${[['all', T('All')], ...Object.entries(_PROVIDER_META).map(([key, meta]) => [key, T(meta.title)]), ['anomaly', T('Anomalies')]].map(([key, label]) =>
                        `<button type="button" data-analytics-agent-filter="${key}" class="${key === _analyticsAgentFilter ? 'active' : ''}">${label}</button>`
                    ).join('')}
                </div>
            </div>
            <div class="analytics-table-wrap">
                <table class="analytics-table">
                    <thead><tr><th>${T('Agent')}</th><th>${T('Model')}</th><th>${T('Provider')}</th><th>${T('Turns')}</th><th>${T('Observed cost')}</th><th>${T('Cost / priced turn')}</th><th>${T('Last turn')}</th></tr></thead>
                    <tbody id="analytics-agent-table">${agents.map(agent => `
                        <tr data-analytics-agent="${_analyticsEsc(agent.id)}" class="${agent.anomaly ? 'analytics-row-anomaly' : ''}">
                            <td><strong>${_analyticsEsc(agent.name || T('unknown'))}</strong>${agent.anomaly ? `<span class="analytics-badge analytics-badge-warn">${T('4× signal')}</span>` : ''}<small>${_analyticsEsc(agent.scope || '')}</small></td>
                            <td><span class="ds-model-text" style="--ds-c:${modelColorVar(agent.model)}">${_analyticsEsc(agent.model || T('unknown'))}</span></td>
                            <td><span class="analytics-provider-tag analytics-provider-tag-${_analyticsEsc(agent.provider)}">${_analyticsEsc(agent.provider)}</span></td>
                            <td>${_analyticsNumber(agent.turns)}</td>
                            <td>${_analyticsMoney(agent.cost_usd)}${agent.unaccounted_turns ? `<small>${T('{n} unaccounted', {n: _analyticsNumber(agent.unaccounted_turns)})}</small>` : ''}</td>
                            <td>${_analyticsMoney(agent.cost_per_priced_turn ?? agent.cost_per_turn)}</td>
                            <td>${_analyticsDateTime(agent.last_turn)}</td>
                        </tr>`).join('')}</tbody>
                </table>
                ${agents.length ? '' : '<div class="analytics-empty">' + T('No agents for this filter.') + '</div>'}
            </div>
        </section>
        <section id="analytics-agent-detail" class="analytics-agent-detail">${selected ? _analyticsAgentDetail(selected) : '<span>' + T('Click an agent — a verifiable breakdown will appear here.') + '</span>'}</section>`;
    body.querySelectorAll('[data-analytics-agent-filter]').forEach(button => {
        button.addEventListener('click', () => {
            _analyticsAgentFilter = button.dataset.analyticsAgentFilter;
            _analyticsSelectedAgent = null;
            _analyticsRenderAgents(body);
        });
    });
    body.querySelectorAll('[data-analytics-agent]').forEach(row => {
        row.addEventListener('click', () => {
            _analyticsSelectedAgent = row.dataset.analyticsAgent;
            _analyticsRenderAgents(body);
        });
    });
}

function _analyticsAgentDetail(agent) {
    return `<div><span class="analytics-kicker">${T('Agent drill-down')}</span><h3>${_analyticsEsc(agent.name)}</h3><p>${_analyticsEsc(agent.scope || T('folder unknown'))}</p></div>
        <dl>
            <div><dt>${T('Model')}</dt><dd class="ds-model-text" style="--ds-c:${modelColorVar(agent.model)}">${_analyticsEsc(agent.model || T('unknown'))}</dd></div>
            <div><dt>${T('Provider')}</dt><dd>${_analyticsEsc(agent.provider || T('unknown'))}</dd></div>
            <div><dt>${T('Turns')}</dt><dd>${_analyticsNumber(agent.turns)}</dd></div>
            <div><dt>${T('Observed cost')}</dt><dd>${_analyticsMoney(agent.cost_usd)}</dd></div>
            <div><dt>${T('Priced / unaccounted')}</dt><dd>${_analyticsNumber(agent.priced_turns ?? agent.turns)} / ${_analyticsNumber(agent.unaccounted_turns)}</dd></div>
            <div><dt>${T('Cost / priced turn')}</dt><dd>${_analyticsMoney(agent.cost_per_priced_turn ?? agent.cost_per_turn)}</dd></div>
            <div><dt>${T('Last turn')}</dt><dd>${_analyticsDateTime(agent.last_turn)}</dd></div>
        </dl>
        ${agent.anomaly ? '<p class="analytics-detail-note">' + T('Signal, not verdict: priced turn cost ≥ 4× fleet median with minimum two priced turns.') + '</p>' : ''}`;
}

function _analyticsRenderEfficiency(body) {
    const providers = _analyticsPayload.providers || {};
    const models = _analyticsPayload.models || [];
    body.innerHTML = `
        <section class="analytics-efficiency-grid">
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Cache')}</span><h3>${T('Efficiency by clients')}</h3></div><span>${T('only comparable turns')}</span></div>
                <div class="analytics-cache-grid">${Object.keys(_PROVIDER_META).filter(p => providers[p]).map(provider => {
                    const item = providers[provider] || {};
                    const ttl = item.cache_ttl_seconds ? Math.round(item.cache_ttl_seconds / 60) : null;
                    return `<div class="analytics-cache-card">
                        <div><strong>${T(_PROVIDER_META[provider].title)}</strong><span>${T('TTL')} ${item.cache_persistent ? '∞' : ttl == null ? '—' : `${ttl} min${item.cache_ttl_approximate ? ' ≈' : ''}`}</span></div>
                        <b>${item.cache_hit_pct == null ? '—' : `${_formatPercent(item.cache_hit_pct)}%`}</b>
                        <p>${T('comparable turns: {n}', {n: _analyticsNumber(item.comparable_turns)})} · ${T('cold starts: {n}', {n: _analyticsNumber(item.cold_starts)})}</p>
                    </div>`;
                }).join('')}</div>
            </article>
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Model mix')}</span><h3>${T('Where work went')}</h3></div><span>${T('shares of observed cost')}</span></div>
                <div class="analytics-model-list">${(function() {
                    const rows = models.map(model => {
                        const priced = _analyticsNumber(model.priced_turns || model.turns);
                        const unaccounted = model.unaccounted_turns ? ' · ' + T('{n} unaccounted', {n: _analyticsNumber(model.unaccounted_turns)}) : '';
                        const pct = model.cost_share_pct == null ? '—' : _formatPercent(model.cost_share_pct, 1) + '%';
                        const trackPct = _formatPercent(Math.max(0, Math.min(Number(model.cost_share_pct) || 0, 100)), 1);
                        return `<div class="analytics-model-row">
                            <div><strong class="ds-model-text" style="--ds-c:${modelColorVar(model.model)}">${_analyticsEsc(model.model || T('unknown'))}</strong><span>${_analyticsEsc(model.provider)} · ${T('priced: {n}', {n: priced})}${unaccounted}</span></div>
                            <div class="analytics-model-value"><b>${pct}</b><span>${_analyticsMoney(model.cost_usd)}</span></div>
                            <div class="analytics-model-track"><i class="analytics-model-${_analyticsEsc(model.provider)}" style="width:${trackPct}%"></i></div>
                        </div>`;
                    }).join('');
                    return rows || '<div class="analytics-empty">' + T('No model composition data.') + '</div>';
                }())}</div>
            </article>
        </section>`;
}

function _analyticsRenderReliability(body) {
    const reliability = _analyticsPayload.reliability || {};
    const subagents = reliability.subagents || {};
    const background = reliability.background_tasks || {};
    const voice = reliability.voice || {};
    const linkage = reliability.task_linkage || {};
    const errors = reliability.tool_errors || {};
    const turns = reliability.turn_usage || {};
    const errorItems = errors.items || [];
    let errorBlock;
    if (!errors.collector_ready) {
        errorBlock = '<div class="analytics-collector-gap"><strong>' + T('no collector') + '</strong><span>' + T('Past tool failures not observed structurally; showing zero would be a lie.') + '</span></div>';
    } else if (errorItems.length) {
        errorBlock = `<div class="analytics-error-list">${errorItems.map(item => {
            const rawTool = item.tool_name || item.tool || '';
            const toolLabel = rawTool ? (typeof toolShortName === 'function' ? toolShortName(rawTool) : rawTool) : T('unknown');
            return `<div><strong>${_analyticsEsc(toolLabel)}</strong><span>${T('failures: {n}', {n: _analyticsNumber(item.count)})}</span><p>${_analyticsEsc(item.last_error || item.error || '')}</p></div>`;
        }).join('')}${errors.coverage_complete ? '' : '<div class="analytics-collector-gap"><strong>' + T('partial coverage') + '</strong><span>' + T('Rating includes only events after collector start.') + '</span></div>'}</div>`;
    } else if (errors.coverage_complete) {
        errorBlock = '<div class="analytics-error-list"><span class="analytics-text-ok">' + T('No errors in fully collected window.') + '</span></div>';
    } else {
        errorBlock = `<div class="analytics-collector-gap"><strong>` + T('partial coverage') + `</strong><span>` + T('Collector running since {time}; earlier failures unknown.', {time: _analyticsDateTime(errors.collector_started_at)}) + `</span></div>`;
    }
    const turnBlock = turns.collector_ready
        ? `<strong>` + T('structural turns: {n}', {n: _analyticsNumber(turns.recorded_rows)}) + `</strong><span>` + T('priced: {priced} · unaccounted: {unaccounted} · {coverage} · since {time}', {
            priced: _analyticsNumber(turns.priced_rows ?? turns.recorded_rows),
            unaccounted: _analyticsNumber(turns.unaccounted_rows),
            coverage: turns.coverage_complete ? T('full window') : T('partial coverage'),
            time: _analyticsDateTime(turns.collector_started_at || turns.observed_from)
        }) + `</span>`
        : '<strong>' + T('no collector') + '</strong><span>' + T('Tokens, model and cache per turn not yet collected structurally.') + '</span>';
    body.innerHTML = `
        <section class="analytics-reliability-grid">
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Delegation')}</span><h3>${T('Native subagents')}</h3></div><span>${T('no background Bash')}</span></div>
                <div class="analytics-status-grid">
                    ${_analyticsStatus(T('Completed'), subagents.completed, 'ok')}
                    ${_analyticsStatus(T('Failed'), subagents.failed, 'danger')}
                    ${_analyticsStatus(T('Running'), subagents.running, 'cyan')}
                    ${_analyticsStatus(T('Stopped'), subagents.stopped, 'muted')}
                </div>
                <div class="analytics-reliability-stats">
                    <div><span>${T('Background Bash')}</span><strong>${_analyticsNumber(background.total)}</strong><small>${T('failures: {n} · same event stream, but not delegation', {n: _analyticsNumber(background.failed)})}</small></div>
                    ${subagents.unclassified ? `<div><span>${T('Unknown type')}</span><strong>${_analyticsNumber(subagents.unclassified)}</strong><small>${T('task_type not recognized — not counted in delegation')}</small></div>` : ''}
                </div>
                <p class="analytics-footnote">${T('Counted are local_agent (Claude) and codex. Background Bash tasks arrive via the same subagent_start event and previously ended up here too — on live data this inflated the number by ~390×.')}</p>
            </article>
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Coverage')}</span><h3>${T('Tasks and voice')}</h3></div></div>
                <div class="analytics-reliability-stats">
                    <div><span>${T('Task linkage')}</span><strong>${_analyticsNumber(linkage.linked)} / ${_analyticsNumber(linkage.total)}</strong><small>${T('task cost counted only for linked sessions')}</small></div>
                    <div><span>${T('Voice')}</span><strong>${_analyticsNumber(voice.entries)} ${T('entries')}</strong><small>${_analyticsDuration(voice.duration_sec)} · ${_analyticsMoney(voice.cost_usd)}</small></div>
                </div>
            </article>
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Tool health')}</span><h3>${T('Tool errors')}</h3></div></div>
                ${errorBlock}
            </article>
            <article class="analytics-panel">
                <div class="analytics-section-head"><div><span class="analytics-kicker">${T('Structured telemetry')}</span><h3>${T('Events per turn')}</h3></div></div>
                <div class="analytics-collector-gap">${turnBlock}</div>
            </article>
        </section>`;
}

function _analyticsStatus(label, value, tone) {
    return `<div><span>${label}</span><strong class="analytics-text-${tone}">${_analyticsNumber(value)}</strong></div>`;
}

async function _analyticsRenderChart(daily) {
    if (!daily.length) return;
    const canvas = document.getElementById('analytics-chart');
    if (!canvas) return;
    try {
        await _ensureChartJs();
    } catch (e) {
        // Молчать нельзя: пустое место на графике выглядит как «данных нет»
        canvas.replaceWith(Object.assign(document.createElement('div'), {
            className: 'analytics-text-warn', textContent: T('Chart not rendered: {error}', {error: e.message}),
        }));
        return;
    }
    _analyticsChart = new Chart(canvas, {
        type: 'bar',
        data: {
            labels: daily.map(day => String(day.day || '').slice(5)),
            datasets: [
                {
                    label: 'Claude',
                    data: daily.map(day => {
                        const value = (((day.providers || {}).claude || {}).cost_usd);
                        return value == null ? null : Number(value);
                    }),
                    backgroundColor: providerColor('anthropic') + 'b8',
                    borderColor: providerColor('anthropic'),
                    borderWidth: 1,
                },
                {
                    label: 'Codex',
                    data: daily.map(day => {
                        const value = (((day.providers || {}).codex || {}).cost_usd);
                        return value == null ? null : Number(value);
                    }),
                    backgroundColor: providerColor('openai') + 'a6',
                    borderColor: providerColor('openai'),
                    borderWidth: 1,
                },
            ],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { position: 'bottom', labels: { color: '#94a3b8', boxWidth: 10, font: { size: 10 } } },
                tooltip: {
                    backgroundColor: '#0b111b',
                    borderColor: '#334155',
                    borderWidth: 1,
                    callbacks: { label: context => `${context.dataset.label}: ${_analyticsMoney(context.raw)}` },
                },
            },
            scales: {
                x: { stacked: true, ticks: { color: '#64748b', font: { size: 9 } }, grid: { display: false } },
                y: { stacked: true, beginAtZero: true, ticks: { color: '#64748b', font: { size: 9 } }, grid: { color: 'rgba(51, 65, 85, .35)' } },
            },
        },
    });
}

function _analyticsCapacity(provider) {
    const capacity = (_analyticsPayload || {}).capacity || {};
    const key = _PROVIDER_CAPACITY_KEY[provider];
    return key ? capacity[key] : null;
}

function _analyticsKpi(label, value, detail) {
    return `<article><span>${label}</span><strong>${value}</strong><small>${detail}</small></article>`;
}

function _analyticsMoney(value) {
    if (value == null || Number.isNaN(Number(value))) return '—';
    const amount = Number(value);
    return `${MODEL_COST_CURRENCY}${amount.toLocaleString(orchLocale(), { minimumFractionDigits: amount < 100 ? 2 : 0, maximumFractionDigits: 2 })}`;
}

function _analyticsNumber(value) {
    return Number(value || 0).toLocaleString(orchLocale());
}

function _analyticsDateTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return _analyticsEsc(String(value));
    return date.toLocaleString(orchLocale(), { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false });
}

function _analyticsDuration(seconds) {
    const total = Number(seconds || 0);
    if (total < 60) return T('{sec} sec', {sec: Math.round(total)});
    return T('{min} min {sec} sec', {min: Math.floor(total / 60), sec: Math.round(total % 60)});
}

function _analyticsEsc(value) {
    const node = document.createElement('div');
    node.textContent = value == null ? '' : String(value);
    return node.innerHTML;
}
