// Only assistant fences passed by the markdown renderer can create a managed card.
(() => {
    'use strict';

    const t = key => window.T ? window.T(key) : key;
    const MAX_BYTES = 256 * 1024, MAX_POINTS = 10000, MAX_LIVE = 12;
    const cards = new WeakMap(), live = new Set();
    const isObject = x => x !== null && typeof x === 'object' && !Array.isArray(x);
    const list = x => x == null ? [] : Array.isArray(x) ? x : [x];
    const unsupported = 'Unsupported chart options';
    const tooLarge = 'Chart exceeds size or complexity limits';
    function check(ok, reason = unsupported) {
        if (!ok) throw new Error(t(reason));
    }

    // Rebuild a subset of ECharts options. There are deliberately no arbitrary component
    // bags (baseOption/media), toolbox, graphic, links, CSS, callbacks or image patterns.
    const components = new Set(['series', 'grid', 'xAxis', 'yAxis', 'legend', 'dataset',
        'visualMap', 'dataZoom', 'tooltip', 'axisPointer', 'color', 'textStyle', 'animation']);
    const seriesTypes = new Set(['line', 'bar', 'scatter', 'boxplot', 'heatmap', 'pie', 'candlestick', 'funnel']);
    const fields = new Set(`
        type name data value values source sourceHeader dimensions transform config fromDatasetIndex
        fromTransformResult boundIQR layout datasetIndex encode x y itemName seriesName tooltip
        xAxis yAxis xAxisIndex yAxisIndex seriesIndex gridIndex dimension index
        show position left top right bottom width height containLabel orient align verticalAlign
        min max minInterval scale splitNumber boundaryGap inverse offset nameLocation
        nameGap nameRotate nameTextStyle axisLabel axisTick axisLine onZero splitLine splitArea minorTick
        minorSplitLine showMinLabel showMaxLabel alignWithLabel hideOverlap rotate margin distance
        color opacity fontSize fontWeight fontStyle textStyle borderColor borderWidth borderRadius
        padding lineHeight overflow areaStyle lineStyle itemStyle emphasis select blur focus selectedMode
        label labelLine labelLayout length length2 avoidLabelOverlap smooth step showSymbol symbol
        showAllSymbol symbolSize symbolOffset symbolRotate connectNulls stack barWidth barMaxWidth
        barMinWidth barGap barCategoryGap boxWidth radius center startAngle clockwise roseType
        markLine markArea markPoint coord valueIndex valueDim silent precision endLabel
        trigger triggerOn axisPointer axis snap crossStyle pointer handle size icon itemWidth
        itemHeight itemGap text textGap inRange outOfRange calculable horizontal vertical pieces
        categories range splitList lt gt lte gte realtime start end startValue endValue
        filterMode zoomLock brushSelect showDetail showDataShadow moveOnMouseMove zoomOnMouseWheel
        moveOnMouseWheel preventDefaultMouseMove disabled animation animationDuration
        animationDurationUpdate animationDelay animationDelayUpdate
    `.trim().split(/\s+/));
    const dangerousText = /(?:image|path):\/\/|(?:https?|javascript|vbscript|file|blob|data):|\/\/|url\s*\(|<\s*[!/?a-z]|=>|\bfunction\s*\w*\s*\(/i;

    function parse(source) {
        check(source.length <= MAX_BYTES && new TextEncoder().encode(source).length <= MAX_BYTES, tooLarge);
        let raw;
        try { raw = JSON.parse(source); } catch { throw new Error(t('Invalid chart JSON')); }
        check(isObject(raw) && list(raw.series).length);
        check(!('baseOption' in raw || 'options' in raw || 'media' in raw || 'timeline' in raw));
        let nodes = 0, rows = 0;
        function clean(value, depth = 0, parent = '') {
            check(depth <= 20 && ++nodes <= 60000, tooLarge);
            if (typeof value === 'string') {
                check(value.length <= 2048, tooLarge);
                check(!dangerousText.test(value) && !/[\x00-\x08\x0b\x0c\x0e-\x1f]/.test(value));
            }
            if (typeof value === 'number') check(Number.isFinite(value) && Math.abs(value) <= 1e15);
            if (Array.isArray(value)) {
                check(value.length <= MAX_POINTS, tooLarge);
                return value.map(v => clean(v, depth + 1, parent));
            }
            if (!isObject(value)) return value;
            const out = {};
            for (const [k, v] of Object.entries(value)) {
                if (!(depth ? fields : components).has(k)) continue;
                if (k === 'data' || k === 'source') {
                    check(Array.isArray(v));
                    rows += v.length;
                    check(rows <= MAX_POINTS, tooLarge);
                    // A single very wide row can determine the allocation for every row.
                    check(v.every(row => !Array.isArray(row) || row.length <= 256), tooLarge);
                }
                if (parent === 'encode') {
                    check(list(v).every(i => typeof i === 'string' || (Number.isInteger(i) && i >= 0 && i < 128)));
                } else if (k === 'tooltip') {
                    // In particular, never accept formatter, extraCssText, className or appendTo.
                    check(isObject(v) || typeof v === 'boolean');
                    const config = isObject(v) ? clean(v, depth + 1, k) : {show: v};
                    out[k] = {...config, renderMode: 'richText', confine: true};
                    continue;
                }
                if (k === 'animation' && v !== false) continue;
                if (k.startsWith('animationD')) {
                    out[k] = k.includes('Delay') ? 0 : Math.min(600, Math.max(0, Number.isFinite(v) ? v : 0));
                    continue;
                }
                if (k === 'splitNumber') check(Number.isInteger(v) && v > 0 && v <= 100, tooLarge);
                if (k.endsWith('Index') || k === 'dimension') {
                    check(list(v).every(i => Number.isInteger(i) && i >= 0 && i < 128));
                }
                if (k === 'dimensions') check(Array.isArray(v) && v.length <= 128, tooLarge);
                if (k === 'value' && Array.isArray(v)) check(v.length <= 128, tooLarge);
                if (k === 'encode') check(isObject(v));
                if (k === 'datasetIndex' || k === 'fromDatasetIndex') check(Number.isInteger(v));
                if (k === 'color') check(list(v).every(color => typeof color === 'string'));
                if (k === 'transform') check(depth <= 3 && isObject(v) && v.type === 'boxplot');
                if (k === 'type') check(typeof v === 'string');
                if (['fontSize', 'lineHeight', 'symbolSize', 'borderWidth', 'precision'].includes(k)) {
                    check(list(v).every(n => Number.isFinite(n) && n >= 0 && n <= (k === 'precision' ? 16 : 256)));
                }
                out[k] = clean(v, depth + 1, k);
            }
            return out;
        }
        const option = clean(raw);
        for (const k of ['series', 'dataset', 'xAxis', 'yAxis', 'grid', 'legend', 'visualMap', 'dataZoom']) {
            const items = list(option[k]);
            check(items.length <= (k === 'series' ? 48 : 12), tooLarge);
            check(items.every(isObject));
        }
        for (const axis of [...list(option.xAxis), ...list(option.yAxis)]) {
            check(!axis.type || ['category', 'value', 'time', 'log'].includes(axis.type));
        }
        for (const zoom of list(option.dataZoom)) check(!zoom.type || ['slider', 'inside'].includes(zoom.type));
        for (const map of list(option.visualMap)) check(!map.type || ['piecewise', 'continuous'].includes(map.type));
        for (const legend of list(option.legend)) check(!legend.type || ['plain', 'scroll'].includes(legend.type));

        // Count the output of each reference, including implicit dataset 0. A native
        // boxplot emits one box per row and at most one outlier per observation.
        const sizes = [], datasets = list(option.dataset);
        let generated = 0;
        for (const ds of datasets) {
            if (ds.source) {
                check(!ds.transform && ds.source.every(row => Array.isArray(row)
                    && row.every(v => v === null || ['string', 'number'].includes(typeof v))));
                sizes.push(ds.source.length);
                continue;
            }
            const input = datasets[ds.fromDatasetIndex ?? 0];
            check(sizes.length > (ds.fromDatasetIndex ?? 0));
            if (ds.transform) {
                check(input.source && input.source.every(row => row.length && row.every(Number.isFinite)));
                generated += input.source.reduce((count, row) => count + row.length, 0);
                check(generated <= MAX_POINTS, tooLarge);
                sizes.push(input.source.length);
            } else {
                check(input.transform && ds.fromTransformResult === 1);
                const matrix = datasets[input.fromDatasetIndex ?? 0].source;
                sizes.push(matrix.reduce((count, row) => count + row.length, 0));
            }
        }
        let points = 0;
        for (const s of list(option.series)) {
            check(seriesTypes.has(s.type));
            const count = s.data?.length ?? sizes[s.datasetIndex ?? 0];
            check(Number.isInteger(count));
            points += count;
            check(points <= MAX_POINTS, tooLarge);
        }
        const title = list(raw.title)[0];
        return {option, title: typeof title === 'string' ? title : title?.text, desc: raw.description || title?.subtext};
    }

    // Capture only the template's script, never an id/name on a message element.
    let library;
    function load() {
        if (typeof window.echarts?.init === 'function') return Promise.resolve(window.echarts);
        if (!library) library = new Promise((resolve, reject) => {
            const src = document.querySelector('script#rich-visuals[data-echarts-src]')?.dataset.echartsSrc;
            check(/^\/static\/css\/vendor\/echarts\.min\.js(?:\?[\w=&.-]+)?$/.test(src), 'Chart library unavailable');
            const script = document.createElement('script');
            script.src = new URL(src, location.origin).href;
            script.onload = () => typeof window.echarts?.init === 'function' ? resolve(window.echarts) : script.onerror();
            script.onerror = () => {
                script.remove();
                reject(new Error(t('Chart library unavailable')));
            };
            document.head.append(script);
        }).catch(error => { library = null; throw error; });
        return library;
    }

    const marker = 'orch_viz_inflight';
    function keyOf(source) {
        let n = 2166136261;
        for (let i = 0; i < source.length; i++) n = Math.imul(n ^ source.charCodeAt(i), 16777619);
        return (n >>> 0).toString(36);
    }
    function guarded(state, render) {
        let previous;
        try { previous = sessionStorage.getItem(marker); } catch { /* storage disabled */ }
        check(previous !== state.key, 'Previous render interrupted');
        try { sessionStorage.setItem(marker, state.key); } catch { /* storage disabled */ }
        try { return render(); } finally {
            try {
                if (previous) sessionStorage.setItem(marker, previous);
                else sessionStorage.removeItem(marker);
            } catch { /* storage disabled */ }
        }
    }

    function token(name) {
        return window.cssToken?.(name) || getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    }
    function theme() {
        const ink = token('--ink-body'), line = token('--border');
        const axis = {
            axisLabel: {color: token('--ink-soft'), hideOverlap: true},
            axisLine: {lineStyle: {color: token('--border-strong')}},
            splitLine: {lineStyle: {color: line, type: 'dashed'}},
            nameTextStyle: {color: ink},
        };
        return {
            backgroundColor: token('--surface'),
            color: ['--accent', '--ok-soft', '--warn-ink', '--accent-alt', '--danger-soft', '--accent-violet'].map(token),
            textStyle: {color: ink, fontFamily: token('--font-sans') || 'system-ui'},
            categoryAxis: axis, valueAxis: axis, timeAxis: axis, logAxis: axis,
            legend: {textStyle: {color: ink}, inactiveColor: token('--ink-dim'), pageTextStyle: {color: ink}},
            boxplot: {itemStyle: {color: token('--accent-soft'), borderColor: token('--accent-mute')}},
            tooltip: {backgroundColor: token('--surface-2'), borderColor: line, textStyle: {color: ink}},
            visualMap: {textStyle: {color: ink}},
            dataZoom: {textStyle: {color: ink}, borderColor: line, fillerColor: token('--accent-soft')},
        };
    }

    const mobile = window.matchMedia?.('(max-width: 640px)');
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    function options(state, exporting = false) {
        const o = state.option;
        const slider = list(o.dataZoom).some(item => item.type !== 'inside');
        const result = {
            ...o, animation: !exporting && !reduced?.matches && o.animation !== false,
            animationDuration: 320, animationDurationUpdate: 200,
            tooltip: {trigger: 'item', ...o.tooltip, renderMode: 'richText', confine: true},
        };
        // ECharts defaults to the bottom, where the dashboard reserves space for ticks.
        const current = live.has(state) ? state.chart.getOption() : null;
        if (o.legend) result.legend = list(o.legend).map((legend, i) => {
            const next = {type: 'scroll', ...legend, selected: current?.legend?.[i]?.selected || {}};
            if (legend.top == null && legend.bottom == null && legend.y == null) next.top = 4;
            return next;
        });
        const legends = list(result.legend).filter(l => l.show !== false);
        const atBottom = l => l.bottom != null || l.top === 'bottom' || l.y === 'bottom';
        const topLegend = legends.some(l => !atBottom(l));
        if ((o.xAxis || o.yAxis) && !o.grid) {
            result.grid = {left: 16, right: 16, top: topLegend ? 48 : 28,
                bottom: slider ? 56 : legends.some(atBottom) ? 48 : 16, containLabel: true};
        }
        // A top legend and axis name need two separate lines on narrow cards.
        if (isObject(result.grid) && topLegend
                && list(o.yAxis).some(axis => axis.name && (!axis.nameLocation || axis.nameLocation === 'end'))
                && (result.grid.top == null || typeof result.grid.top === 'number')) {
            result.grid = {...result.grid, top: Math.max(68, result.grid.top || 0)};
        }
        result.series = list(o.series).map(series => {
            const line = series.markLine;
            if (!line?.data?.some(Array.isArray)) return series;
            return {...series, markLine: {...line, label: {position: 'insideEndTop', ...line.label}}};
        });
        if (o.dataZoom) result.dataZoom = list(o.dataZoom).map((zoom, i) => {
            const prev = current?.dataZoom?.[i];
            const next = prev ? {...zoom, start: prev.start, end: prev.end} : {...zoom};
            if (mobile?.matches && !state.full && zoom.type === 'inside') next.disabled = true;
            return next;
        });
        return result;
    }

    function node(tag, name, text) {
        const el = document.createElement(tag);
        el.className = name;
        if (text) el.textContent = text;
        return el;
    }
    function sourceView(s, code) {
        s.code = code;
        s.buttons.code.setAttribute('aria-pressed', String(code));
        s.buttons.visual.setAttribute('aria-pressed', String(!code));
        s.buttons.copy.hidden = !code;
        s.buttons.png.hidden = s.buttons.svg.hidden = code;
        s.pre.hidden = !code;
        s.plot.hidden = code;
        s.placeholder.hidden = code || !!s.chart;
        if (code && !s.pre.firstChild) {
            const content = node('code', 'language-json', s.source);
            s.pre.append(content);
            if (s.source.length <= MAX_BYTES) {
                try { window.hljs?.highlightElement(content); } catch { /* use plain text */ }
            }
        }
        if (!code && s.bound) show(s);
    }
    function release(s) {
        live.delete(s);
        s.chart?.dispose();
        s.chart = null;
        s.placeholder.hidden = s.code;
        s.placeholder.textContent = t('Chart paused');
    }
    function fail(s, message) {
        release(s);
        s.error = message;
        s.reason.textContent = message;
        s.reason.title = message;
        s.alert.hidden = false;
        s.buttons.visual.hidden = true;
        sourceView(s, true);
    }
    function update(s) {
        if (!s.chart || !s.card.isConnected) return;
        try {
            guarded(s, () => {
                const next = options(s);
                s.chart.setTheme(theme());
                s.chart.setOption(next, true);
            });
        } catch { fail(s, t('Unable to render chart')); }
    }
    function touch(s) {
        if (live.delete(s)) live.add(s);
    }
    function makeRoom(s) {
        if (live.size < MAX_LIVE) return true;
        const oldest = [...live].find(other => !other.full && (other.code || !other.visible));
        if (!oldest && !s.visible && !s.full) return false;
        const victim = oldest || [...live].find(other => !other.full);
        release(victim);
        return true;
    }
    function ready(s) {
        return s.bound && !s.error && !s.code && s.card.isConnected && s.plot.clientWidth && s.plot.clientHeight;
    }
    async function show(s) {
        if (!ready(s)) return;
        if (s.chart) {
            touch(s);
            if (s.chart.getWidth() !== s.plot.clientWidth || s.chart.getHeight() !== s.plot.clientHeight) {
                try { s.chart.resize(); } catch { fail(s, t('Unable to render chart')); }
            }
            return;
        }
        if (s.loading || !(s.near || s.visible || s.full)) return;
        s.loading = true;
        let lib;
        try {
            lib = await load();
            if (!ready(s) || !(s.near || s.visible || s.full) || !makeRoom(s)) return;
            guarded(s, () => {
                s.chart = lib.init(s.plot, theme(), {renderer: 'canvas', devicePixelRatio: Math.min(2, window.devicePixelRatio || 1)});
                s.chart.setOption(options(s));
            });
            live.add(s);
            s.placeholder.hidden = true;
        } catch (error) {
            if (s.bound && s.card.isConnected) {
                fail(s, !lib || error.message === t('Previous render interrupted') ? error.message : t('Unable to render chart'));
            }
        } finally { s.loading = false; }
    }

    // A second threshold at the viewport restores a card that was evicted while
    // still inside the prefetch band (e.g. a dense column of short charts).
    function observe(margin, field) {
        if (!window.IntersectionObserver) return null;
        return new IntersectionObserver(entries => {
            for (const entry of entries) {
                const s = cards.get(entry.target);
                if (!s?.bound) continue;
                s[field] = entry.isIntersecting;
                if (entry.isIntersecting) show(s);
            }
        }, {rootMargin: margin});
    }
    const near = observe('600px 0px', 'near'), visible = observe('0px', 'visible');
    const resize = window.ResizeObserver && new ResizeObserver(entries => {
        for (const entry of entries) {
            const s = cards.get(entry.target);
            if (s?.bound && (s.chart || s.near || s.visible)) show(s);
        }
    });
    function each(root, fn) {
        if (cards.has(root)) fn(cards.get(root));
        root?.querySelectorAll?.('.viz-chart').forEach(el => {
            if (cards.has(el)) fn(cards.get(el));
        });
    }
    function rebind(root) {
        each(root, s => {
            if (s.bound || s.error) return;
            s.bound = true;
            near?.observe(s.card);
            visible?.observe(s.card);
            resize?.observe(s.card);
            if (!near) { s.visible = true; show(s); }
        });
    }
    function suspend(root) {
        each(root, s => {
            s.bound = s.near = s.visible = false;
            near?.unobserve(s.card);
            visible?.unobserve(s.card);
            resize?.unobserve(s.card);
            release(s);
            if (s.full) closeFull(s);
        });
    }
    function dispose(root) {
        suspend(root);
        each(root, s => {
            s.events.abort();
            cards.delete(s.card);
        });
    }
    window.addEventListener('orchestra:theme-change', () => live.forEach(update));
    for (const query of [mobile, reduced]) query?.addEventListener?.('change', () => live.forEach(update));

    function download(s, format) {
        const chart = s.chart;
        if (!chart) return;
        const link = document.createElement('a');
        link.download = 'chart.' + format;
        if (format === 'png') {
            link.href = chart.getDataURL({type: 'png', pixelRatio: 2, backgroundColor: token('--surface')});
        } else {
            // A canvas data URL with type "svg" is still a bitmap. Render a second,
            // non-interactive vector view with the current dimensions and selections.
            const svg = window.echarts.init(null, theme(), {
                renderer: 'svg', ssr: true, width: chart.getWidth(), height: chart.getHeight(),
            });
            try {
                const content = guarded(s, () => {
                    svg.setOption(options(s, true));
                    return svg.renderToSVGString();
                });
                link.href = URL.createObjectURL(new Blob([content], {type: 'image/svg+xml'}));
                setTimeout(() => URL.revokeObjectURL(link.href), 1000);
            } finally { svg.dispose(); }
        }
        link.click();
    }
    function fullState(s, full) {
        s.full = full;
        const button = s.buttons.fullscreen;
        button.title = t(full ? 'Exit fullscreen' : 'Fullscreen');
        button.setAttribute('aria-label', button.title);
        button.textContent = full ? '×' : '⛶';
        if (mobile?.matches) update(s);
        if (!full) button.focus({preventScroll: true});
    }
    function closeFull(s) {
        if (document.fullscreenElement === s.card) document.exitFullscreen().catch(() => {});
        s.card.classList.remove('viz-fullscreen');
        fullState(s, false);
    }
    async function openFull(s) {
        try {
            await s.card.requestFullscreen();
        } catch {
            if (!s.bound && !s.error) return;
            s.card.classList.add('viz-fullscreen');
            fullState(s, true);
            s.buttons.fullscreen.focus();
        }
    }
    function prefill(s) {
        if (s.full) closeFull(s);
        const input = document.querySelector('textarea#chat-input');
        if (!input || input.disabled) return;
        const prompt = t('Please fix the previous chart') + ' (' + s.title + '). ' + s.error;
        if (!input.value.endsWith(prompt)) {
            input.value += (input.value ? '\n' : '') + prompt;
            input.dispatchEvent(new Event('input', {bubbles: true}));
        }
        input.focus();
    }
    async function copy(s) {
        try {
            await navigator.clipboard.writeText(s.source);
            s.buttons.copy.textContent = t('Copied');
            setTimeout(() => { s.buttons.copy.textContent = t('Copy'); }, 1500);
        } catch {
            const selection = window.getSelection();
            selection.selectAllChildren(s.pre);
        }
    }
    function navigate(s, event) {
        if (event.key === 'Escape' && s.full) { closeFull(s); return; }
        if (event.target !== s.plot || !s.chart) return;
        if (event.key === 'Escape') { s.chart.dispatchAction({type: 'hideTip'}); return; }
        if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
        event.preventDefault();
        const series = s.chart.getModel().getSeries();
        const step = ['ArrowLeft', 'ArrowUp'].includes(event.key) ? -1 : 1;
        if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
            s.series = (s.series + step + series.length) % series.length;
        } else s.index += step;
        const count = series[s.series].getData().count();
        if (!count) return;
        s.index = (Math.max(-1, s.index) + count) % count;
        s.chart.dispatchAction({type: 'showTip', seriesIndex: s.series, dataIndex: s.index});
    }

    function create(spec) {
        const card = node('section', 'viz-card viz-chart');
        const s = {card, source: spec.source, buttons: {}, events: new AbortController(), index: -1, series: 0};
        const listen = (target, type, fn) => target.addEventListener(type, fn, {signal: s.events.signal});
        cards.set(card, s);
        let parsed, reason;
        try {
            parsed = parse(s.source);
            s.option = parsed.option;
            s.key = keyOf(s.source);
        } catch (error) { reason = error.message; }
        const text = value => typeof value === 'string' ? value.trim() : '';
        s.title = text(spec.title) || text(parsed?.title) || t('Chart');
        const desc = text(spec.desc) || text(parsed?.desc);
        card.setAttribute('aria-label', s.title);
        const head = node('div', 'viz-head'), caption = node('div', 'viz-caption');
        caption.append(node('div', 'viz-title', s.title));
        if (desc) caption.append(node('div', 'viz-desc', desc));
        const tools = node('div', 'viz-tools'), tabs = node('div', 'viz-tabs');
        tools.append(tabs);
        head.append(caption, tools);
        const stage = node('div', 'viz-stage');
        stage.style.height = Math.min(1200, Math.max(80, Number(spec.height) || 340)) + 'px';
        s.plot = node('div', 'viz-plot');
        s.plot.tabIndex = 0;
        s.plot.setAttribute('role', 'group');
        s.plot.setAttribute('aria-label', [s.title, desc, t('Use arrow keys to explore data')].filter(Boolean).join('. '));
        s.placeholder = node('div', 'viz-placeholder', t('Building chart…'));
        s.alert = node('div', 'viz-error');
        s.alert.setAttribute('role', 'alert');
        s.alert.hidden = true;
        s.reason = node('span', 'viz-reason');
        s.alert.append(s.reason);
        s.pre = node('pre', 'viz-source');
        s.pre.tabIndex = 0;
        stage.append(s.plot, s.placeholder, s.alert, s.pre);
        card.append(head, stage);

        function button(parent, action, label, fn) {
            const b = node('button', '', t(label));
            b.type = 'button';
            b.dataset.action = action;
            listen(b, 'click', fn);
            parent.append(b);
            s.buttons[action] = b;
        }
        button(tabs, 'visual', 'Chart', () => sourceView(s, false));
        button(tabs, 'code', 'Code', () => sourceView(s, true));
        button(tools, 'copy', 'Copy', () => copy(s));
        for (const format of ['png', 'svg']) {
            button(tools, format, format.toUpperCase(), async () => {
                try {
                    if (!s.chart) await show(s);
                    download(s, format);
                } catch { fail(s, t('Chart export failed')); }
            });
        }
        button(tools, 'fullscreen', 'Fullscreen', () => s.full ? closeFull(s) : openFull(s));
        button(s.alert, 'fix', 'Ask agent to fix', () => prefill(s));
        const full = s.buttons.fullscreen;
        full.title = t('Fullscreen');
        full.setAttribute('aria-label', full.title);
        full.textContent = '⛶';
        listen(card, 'fullscreenchange', () => fullState(s, document.fullscreenElement === card));
        listen(card, 'keydown', event => navigate(s, event));
        listen(card, 'pointerdown', () => touch(s));
        listen(s.plot, 'focus', () => show(s));
        listen(s.placeholder, 'click', () => show(s));
        if (reason) fail(s, reason);
        else sourceView(s, false);
        return card;
    }

    window.OrchestraCharts = {create, rebind, suspend, dispose};
})();
