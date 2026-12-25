"""Offline dashboard chart rendering with the bundled UMD and stock browser APIs."""

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest
from playwright.sync_api import expect

STATIC = Path(__file__).resolve().parents[1] / "app/static"
VENDOR = STATIC / "css/vendor/echarts.min.js"
BASE = "https://dashboard.test/"
BUNDLE = BASE + "static/css/vendor/echarts.min.js?v=abc"
SAMPLE = {
    "title": {"text": "Latency", "subtext": "Milliseconds"},
    "tooltip": {"trigger": "axis"},
    "legend": {},
    "xAxis": {"type": "category", "data": ["Mon", "Tue"]},
    "yAxis": {},
    "series": [{"type": "bar", "name": "Median", "data": [12, 21]}],
}
pytestmark = pytest.mark.browser


def _boot(page, *, lang="en"):
    requests = []

    def serve(route):
        url = route.request.url
        requests.append(url)
        if url == BASE:
            route.fulfill(content_type="text/html", body="""
                <!doctype html><meta charset="utf-8">
                <script id="rich-visuals" data-echarts-src="/static/css/vendor/echarts.min.js?v=abc"></script>
                <div class="markdown-body"></div><textarea id="chat-input"></textarea>""")
        elif url == BUNDLE:
            route.fulfill(path=VENDOR, content_type="application/javascript")
        else:
            route.abort()

    page.route("**/*", serve)
    page.goto(BASE)
    for css in ["design-system", "style", "chat-t3", "vendor/highlight-github-dark.min", "rich-visuals"]:
        page.add_style_tag(path=STATIC / f"css/{css}.css")
    page.add_style_tag(content=":root[data-theme] { --winter-bg-image: none !important; }")
    page.evaluate("lang => window.__ORCH_LANG__ = lang", lang)
    for script in ["css/vendor/highlight.min.js", "js/i18n.js", "js/rich-charts.js"]:
        page.add_script_tag(path=STATIC / script)
    page.evaluate("""() => {
        window.root = document.querySelector('.markdown-body');
        window.add = spec => {
            const card = OrchestraCharts.create(spec);
            root.append(card);
            OrchestraCharts.rebind(card);
            return card;
        };
        window.chart = (card = root.firstChild) => echarts.getInstanceByDom(card.querySelector('.viz-plot'));
    }""")
    return requests


@pytest.fixture
def view(browser):
    page = browser.new_page(viewport={"width": 840, "height": 650}, reduced_motion="reduce")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        requests = _boot(page)
        yield page, requests
        assert not errors
        assert set(requests) <= {BASE, BUNDLE}
    finally:
        page.close()


def _add(page, data=SAMPLE, **metadata):
    page.evaluate("spec => {add(spec)}", {"source": json.dumps(data), **metadata})


@pytest.mark.parametrize("width", [840, 390])
def test_legend_clears_plot_and_ticks_and_respects_explicit_placement(view, width):
    page, _ = view
    page.set_viewport_size({"width": width, "height": 720})
    page.add_style_tag(content=".markdown-body { margin-inline: 24px }")
    ticks = ["06", "08", "10", "12", "14", "16", "18"]
    options = {
        "xAxis": {"type": "category", "data": ticks}, "yAxis": {},
        "series": [
            {"type": "bar", "name": "Today", "data": [2, 9, 16, 24, 21, 14, 5]},
            {"type": "line", "name": "Forecast", "data": [3, 7, 17, 20, 19, 12, 4]},
        ],
    }
    for legend in ({}, {"top": 0}, {"bottom": 0}):
        page.evaluate("OrchestraCharts.dispose(root); root.replaceChildren()")
        _add(page, {**options, "legend": legend}, height=230)
        expect(page.locator("canvas")).to_have_count(1)
        # Compare actual rendered bounds in the same canvas coordinate system.
        bounds = page.evaluate("""ticks => {
            const model = chart().getModel();
            const group = chart().getViewOfComponentModel(model.getComponent('legend')).group;
            function rect(el) {
                const r = el.getBoundingRect().clone();
                r.applyTransform(el.getComputedTransform());
                return [r.y, r.y + r.height];
            }
            const plot = model.getComponent('grid').coordinateSystem.getRect();
            const labels = chart().getZr().storage.getDisplayList()
                .filter(el => el.type === 'tspan' && ticks.includes(el.style.text))
                .map(rect).filter(([y]) => y >= plot.y + plot.height);
            return {legend: rect(group), labels, plotTop: plot.y, height: chart().getHeight()};
        }""", ticks)
        top, bottom = bounds["legend"]
        assert bounds["labels"] and top < bottom
        if "bottom" in legend:
            assert bottom == pytest.approx(bounds["height"], abs=1)
            assert top > max(y for _, y in bounds["labels"])
        else:
            if "top" in legend:
                assert top == pytest.approx(0, abs=1)
            assert bottom < bounds["plotTop"]
            assert bottom < min(y for y, _ in bounds["labels"])


def test_toolbar_export_theme_keyboard_and_parking(view):
    page, requests = view
    assert requests == [BASE]
    _add(page)
    expect(page.locator("canvas")).to_have_count(1)
    assert requests == [BASE, BUNDLE]
    expect(page.locator(".viz-title")).to_have_text("Latency")
    expect(page.locator(".viz-desc")).to_have_text("Milliseconds")
    assert page.evaluate("chart().getOption().animation") is False
    page.evaluate("""() => {
        window.before = chart();
        window.picks = [];
        before.on('showTip', e => picks.push(e.dataIndex));
        OrchestraCharts.rebind(root);
        OrchestraCharts.rebind(root.firstChild);
    }""")
    page.locator(".viz-plot").focus()
    page.keyboard.press("ArrowRight")
    assert 0 in page.evaluate("picks")
    page.keyboard.press("Escape")
    assert page.evaluate("before === chart()")
    page.locator('[data-action="code"]').click()
    expect(page.locator(".viz-source code")).to_have_text(json.dumps(SAMPLE))
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.locator('[data-action="copy"]').click()
    expect(page.locator('[data-action="copy"]')).to_have_text("Copied")
    assert page.evaluate("navigator.clipboard.readText()") == json.dumps(SAMPLE)
    page.locator('[data-action="visual"]').click()
    page.locator('[data-action="fullscreen"]').click()
    expect(page.locator('[data-action="fullscreen"]')).to_have_attribute("aria-label", "Exit fullscreen")
    assert page.evaluate("document.querySelector('.viz-stage').clientHeight") > 340
    page.locator('[data-action="fullscreen"]').click()
    expect(page.locator(".viz-stage")).to_have_css("height", "340px")
    for fmt in ("png", "svg"):
        with page.expect_download(timeout=3000) as pending:
            page.locator(f'[data-action="{fmt}"]').click()
        payload = pending.value.path().read_bytes()
        if fmt == "png":
            assert payload.startswith(b"\x89PNG") and len(payload) > 2000
        else:
            svg = ElementTree.fromstring(payload)
            assert svg.tag.endswith("}svg") and svg.findall(".//{*}path")
            assert not svg.findall(".//{*}image") and b"Median" in payload
    previous = page.evaluate("chart().getOption().color")
    page.evaluate("""() => {
        chart().dispatchAction({type: 'legendUnSelect', name: 'Median'});
        document.documentElement.dataset.theme = 'winter-town';
        dispatchEvent(new Event('orchestra:theme-change'));
    }""")
    assert page.evaluate("chart().getOption().color") != previous
    assert page.evaluate("chart().getOption().legend[0].selected.Median") is False
    page.evaluate("OrchestraCharts.suspend(root)")
    expect(page.locator("canvas, .viz-card :is(img,iframe,[id],button:disabled)")).to_have_count(0)
    assert page.evaluate("before.isDisposed()")
    page.evaluate("OrchestraCharts.rebind(root)")
    expect(page.locator("canvas")).to_have_count(1)
    page.evaluate("OrchestraCharts.dispose(root); OrchestraCharts.rebind(root)")
    expect(page.locator("canvas")).to_have_count(0)
    assert requests.count(BUNDLE) == 1


def test_rebuild_nested_options_and_bound_animation(view):
    page, _ = view
    page.emulate_media(reduced_motion="no-preference")
    tooltip = {
        "trigger": "item", "renderMode": "html", "formatter": "<b>{a}</b>",
        "appendTo": "body", "extraCssText": "color:red", "className": "custom",
    }
    spec = {
        **SAMPLE,
        "__proto__": {"foreignKey": True},
        "graphic": [{"type": "image"}],
        "toolbox": {"feature": {"dataView": {"show": True}}},
        "backgroundColor": {"image": "https://assets.test/texture.png"},
        "tooltip": tooltip,
        "animationDuration": 999999,
        "xAxis": {**SAMPLE["xAxis"], "tooltip": tooltip},
        "series": [{
            "type": "bar", "animationDurationUpdate": 999999, "animationDelay": 999999,
            "tooltip": tooltip, "itemStyle": {"image": "image://test"},
            "data": [{"value": 12, "tooltip": tooltip}, 21],
        }],
    }
    _add(page, spec)
    expect(page.locator("canvas")).to_have_count(1)
    page.evaluate("chart().dispatchAction({type:'showTip',seriesIndex:0,dataIndex:0})")
    assert page.evaluate("""() => {
        const o = chart().getOption(), s = o.series[0];
        return !o.toolbox?.length && !o.graphic?.length && !s.itemStyle.image
            && !({}).foreignKey && o.animationDuration <= 600
            && s.animationDurationUpdate <= 600 && s.animationDelay === 0
            && [o.tooltip[0], o.xAxis[0].tooltip, s.tooltip, s.data[0].tooltip].every(
                v => v.renderMode === 'richText' && v.confine && !v.formatter &&
                     !v.extraCssText && !v.className && v.appendTo !== 'body');
    }""")
    expect(page.locator(".custom, .viz-plot b, img")).to_have_count(0)


def test_refuse_invalid_and_expensive_input_without_loading_or_sending(view):
    page, requests = view
    page.evaluate("""() => {
        const line = {type:'line', data:[1]};
        const rows = Array.from({length: 5001}, () => [1,2]);
        for (const spec of [
            'bad JSON', 'я'.repeat(140000), [], {series:[{type:'custom'}]},
            {series:[{type:'line',data:[1],symbol:'image://file.png'}]},
            {series:[{...line, name:'function () {}'}]},
            {series:[line], baseOption:{series:[line]}},
            {series:[line], dataset:[{source:[[1]]},{transform:{type:'other'}}]},
            {series:[{type:'bar',data:Array(10001).fill(1)}]},
            {dataset:[{source:rows}],series:[{type:'line'}, {type:'bar'}]},
            {dataset:[{source:rows},{transform:{type:'boxplot'}},
                {fromDatasetIndex:1,fromTransformResult:1}],series:[{type:'scatter', datasetIndex:2}]},
            {series:[line],visualMap:{splitNumber:100000}},
        ]) add({source: typeof spec === 'string' ? spec : JSON.stringify(spec)});
    }""")
    expect(page.locator(".viz-error:visible")).to_have_count(12)
    expect(page.locator(".viz-source:visible")).to_have_count(12)
    expect(page.locator("canvas")).to_have_count(0)
    page.locator("#chat-input").fill("draft")
    page.locator('[data-action="fix"]').first.click()
    assert page.locator("#chat-input").input_value().startswith("draft\nPlease fix")
    assert requests == [BASE]


def test_scroll_50_charts_fixed_height_lru_and_reentry(view):
    page, _ = view
    height = page.evaluate("""source => {
        for(let i = 0; i < 50; i++) add({title:'Chart '+i, source, height:180});
        return root.scrollHeight;
    }""", json.dumps(SAMPLE))
    first = page.locator(".viz-chart").first
    expect(first.locator("canvas")).to_have_count(1)
    assert page.locator("canvas").count() < 12
    for i in [8, 15, 22, 29, 36, 43, 49]:
        card = page.locator(".viz-chart").nth(i)
        top = card.evaluate("el => {el.scrollIntoView({block:'center'}); return scrollY}")
        expect(card.locator("canvas")).to_have_count(1)
        assert page.evaluate("[scrollY, root.scrollHeight]") == [top, height]
        assert page.locator("canvas").count() <= 12
    expect(first.locator("canvas")).to_have_count(0)
    expect(first.locator("div.viz-placeholder")).to_be_visible()
    first.scroll_into_view_if_needed()
    expect(first.locator("canvas")).to_have_count(1)
    expect(page.locator(".viz-card img")).to_have_count(0)
    assert page.locator("canvas").count() <= 12
    page.evaluate("OrchestraCharts.dispose(root)")
    expect(page.locator("canvas")).to_have_count(0)


def test_mobile_native_transform_inside_zoom_and_reduced_motion(browser):
    page = browser.new_page(viewport={"width": 390, "height": 640}, has_touch=True, reduced_motion="reduce")
    try:
        requests = _boot(page, lang="ru")
        _add(page, {
            "dataset": [
                {"source": [[1, 2, 3, 4, 5, 65], [2, 3, 4, 5, 6, 7]]},
                {"transform": {"type": "boxplot"}},
                {"fromDatasetIndex": 1, "fromTransformResult": 1},
            ],
            "xAxis": {"type": "category"}, "yAxis": {},
            "dataZoom": [{"type": "inside"}, {"type": "slider"}],
            "series": [{"type": "boxplot", "datasetIndex": 1}, {"type": "scatter", "datasetIndex": 2}],
        }, title="Распределение по группам", desc="Пример с одним выбросом")
        expect(page.locator("canvas")).to_have_count(1)
        expect(page.locator('[data-action="visual"]')).to_have_text("График")
        assert page.evaluate("""() => {
            const [boxes, outliers] = chart().getModel().getSeries().map(s => s.getData());
            return boxes.count() === 2 && boxes.getItemLayout(0).ends.flat().every(Number.isFinite)
                && outliers.count() === 1 && outliers.getItemLayout(0).every(Number.isFinite)
                && chart().getOption().dataZoom[0].disabled
                && getComputedStyle(document.querySelector('canvas')).touchAction === 'pan-y'
                && document.documentElement.scrollWidth === innerWidth;
        }""")
        page.locator('[data-action="fullscreen"]').tap()
        page.wait_for_function("() => !chart().getOption().dataZoom[0].disabled")
        assert requests == [BASE, BUNDLE]
    finally:
        page.close()


def test_interrupted_render_falls_back_without_poisoning_other_charts(view):
    page, _ = view
    source = json.dumps(SAMPLE)
    fingerprint = page.evaluate("""source => {
        let n = 2166136261;
        for (const c of source) n = Math.imul(n ^ c.charCodeAt(0), 16777619);
        const key = (n >>> 0).toString(36);
        sessionStorage.setItem('orch_viz_inflight', key);
        return key;
    }""", source)
    _add(page)
    _add(page, {**SAMPLE, "animation": False})
    expect(page.locator(".viz-error:visible")).to_contain_text("interrupted")
    expect(page.locator("canvas")).to_have_count(1)
    assert page.evaluate("sessionStorage.getItem('orch_viz_inflight')") == fingerprint


def test_lazy_load_failure_and_recovery_with_no_stale_mounts(view):
    page, requests = view
    page.route(BUNDLE, lambda route: route.abort(), times=1)
    _add(page)
    expect(page.locator(".viz-error:visible")).to_contain_text("unavailable")

    def dispose_during_load(route):
        page.evaluate("OrchestraCharts.dispose(root.firstChild)")
        route.fallback()

    page.route(BUNDLE, dispose_during_load, times=1)
    page.evaluate("""source => {
        OrchestraCharts.dispose(root);
        root.replaceChildren();
        add({source, height:120});
        add({source, height:120});
        add({source, height:120});
    }""", json.dumps(SAMPLE))
    expect(page.locator("canvas")).to_have_count(2)
    expect(page.locator(".viz-card").first.locator("canvas")).to_have_count(0)
    assert requests == [BASE, BUNDLE]
    assert page.evaluate("sessionStorage.getItem('orch_viz_inflight')") is None
