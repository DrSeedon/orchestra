"""Offline browser contracts for finalized widget cards."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser
STATIC = Path(__file__).resolve().parents[1] / "app/static"
ORIGIN = "https://dashboard.test"
ASSET = "/static/css/vendor/echarts.min.js?v=abc"
SLIDER = """<label>Units <input type="range" min="1" max="10" value="3"></label>
<output>6</output>
<script>
const units = document.querySelector('input');
units.oninput = () => document.querySelector('output').value = units.value * 2;
</script>"""


@pytest.fixture
def host(browser):
    context = browser.new_context(offline=True, reduced_motion="reduce")
    page = context.new_page()
    page.set_default_timeout(3000)
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        if route.request.url == ORIGIN + "/":
            route.fulfill(
                content_type="text/html",
                headers={"Content-Security-Policy": "frame-src 'self'", "Referrer-Policy": "no-referrer"},
                body=f"""<!doctype html><style>:root{{--accent:teal;--surface:white}}</style>
                <script id="rich-visuals" data-echarts-src="{ASSET}"></script><main></main>""",
            )
        else:
            requests.append(route.request.url)
            route.abort()

    context.route("**/*", serve)
    page.goto(ORIGIN)
    page.add_script_tag(path=STATIC / "css/vendor/highlight.min.js")
    page.add_script_tag(path=STATIC / "js/rich-widgets.js")
    page.evaluate("""() => {
        window.root = document.querySelector('main');
        window.api = OrchestraWidgets;
        window.add = spec => {
            const card = api.create({kind:'widget', title:'', desc:'', libs:'', ...spec});
            root.append(card);
            api.rebind(card);
            return card;
        };
    }""")
    try:
        yield page
    finally:
        context.close()
    assert requests == []
    assert errors == []


def add(page, source=SLIDER, **kwargs):
    page.evaluate("spec => { add(spec); }", {"source": source, **kwargs})
    return page.locator(".viz-widget").last


def settle(page):
    page.evaluate("""async () => {
        for (let i = 0; i < 4; i++) await new Promise(requestAnimationFrame);
    }""")


def test_opaque_frame_bootstrap_and_resource_policy(host):
    card = add(host, """<output>ready</output>
        <script>
        const statusText = document.querySelector('output');
        fetch('/fixture').catch(() => statusText.value = 'blocked');
        </script>
        <img src="https://assets.invalid/fixture.png">""")
    frame = card.locator("iframe")
    expect(frame).to_have_attribute("sandbox", "allow-scripts")
    expect(frame).to_have_attribute("referrerpolicy", "no-referrer")
    expect(frame).to_have_attribute("loading", "lazy")
    assert frame.evaluate("""f => {
        const head = f.srcdoc.split('</head>')[0];
        return head.startsWith('<!doctype html><html><head><meta http-equiv="Content-Security-Policy"')
            && head.includes('"><script>') && head.includes("connect-src 'none'")
            && head.includes("frame-src 'none'") && f.contentDocument === null;
    }""")
    output = frame.content_frame.locator("output")
    expect(output).to_have_text("blocked")
    assert output.evaluate("""() => {
        function canRead(read) {
            try { return Boolean(read()); } catch { return false; }
        }
        return [origin, canRead(() => parent.document), canRead(() => localStorage),
            canRead(() => document.cookie), document.head.querySelectorAll('script').length,
            typeof window.token, typeof window.nonce];
    }""") == ["null", False, False, False, 0, "undefined", "undefined"]
    expect(card.locator(".viz-stage")).to_have_css("height", "80px")
    # The enclosing page supplies the frame navigation restriction.
    output.evaluate("() => { location.href = 'https://outside.invalid/fixture'; }")
    settle(host)
    assert host.url == ORIGIN + "/"


def test_resize_ignores_unrelated_messages_and_clamps_content(host):
    card = add(host, '<div style="height:150px"></div>')
    stage = card.locator(".viz-stage")
    expect(stage).to_have_css("height", "150px")
    box = card.frame_locator("iframe").locator("div")
    box.evaluate("""node => {
        parent.postMessage({type:'orch:resize', token:'unrelated', height:850}, '*');
        parent.postMessage({type:'other', height:850}, '*');
        node.style.height = '153px';
    }""")
    settle(host)
    expect(stage).to_have_css("height", "150px")
    box.evaluate("node => node.style.height = '2000px'")
    expect(stage).to_have_css("height", "1200px")
    box.evaluate("node => node.style.height = '4px'")
    expect(stage).to_have_css("height", "80px")


def test_viewport_growth_breaker_requires_real_input(host):
    source = '<button style="height:calc(100vh + 10px);display:block">More</button>'
    card = add(host, source, height=100)
    stage = card.locator(".viz-stage")
    expect(stage).to_have_css("height", "180px")
    button = card.frame_locator("iframe").locator("button")
    button.dispatch_event("pointerdown")
    button.dispatch_event("keydown", {"key": "Enter"})
    button.evaluate("node => node.style.height = 'calc(100vh + 20px)'")
    settle(host)
    expect(stage).to_have_css("height", "180px")
    button.click()
    expect(stage).to_have_css("height", "340px")
    host.evaluate("api.suspend(root); api.rebind(root)")
    expect(card.frame_locator("iframe").locator("button")).to_be_visible()
    settle(host)
    expect(stage).to_have_css("height", "340px")


def test_reserve_by_source_and_width_before_lazy_mount(host):
    source = '<div style="height:250px">A</div>'
    add(host, source)
    expect(host.locator(".viz-stage")).to_have_css("height", "250px")
    assert host.evaluate("""source => {
        api.dispose(root);
        root.replaceChildren();
        root.style.marginTop = '3000px';
        const height = spec => add(spec).querySelector('.viz-stage').style.height;
        const same = height({source});
        const other = height({source:'B', height:0});
        root.style.width = '200px';
        return [same, other, height({source, height:3000})];
    }""", source) == ["250px", "80px", "1200px"]
    settle(host)
    expect(host.locator("iframe")).to_have_count(0)
    host.locator(".viz-widget").first.scroll_into_view_if_needed()
    expect(host.locator("iframe").first).to_be_visible()


def test_controls_theme_and_parking(host):
    host.set_viewport_size({"width": 390, "height": 780})
    card = add(host, title="<b>Units</b>", desc="A < B")
    expect(card.locator(".viz-title")).to_have_text("<b>Units</b>")
    expect(card.locator(".viz-desc")).to_have_text("A < B")
    slider = card.frame_locator("iframe").get_by_role("slider")
    result = card.frame_locator("iframe").locator("output")
    expect(slider).to_have_css("accent-color", "rgb(0, 128, 128)")
    slider.press("ArrowRight")
    expect(result).to_have_text("8")
    host.evaluate("""() => {
        api.rebind(root);
        document.documentElement.style.setProperty('--accent', 'purple');
        dispatchEvent(new Event('orchestra:theme-change'));
    }""")
    expect(slider).to_have_css("accent-color", "rgb(128, 0, 128)")
    card.get_by_text("Code", exact=True).click()
    expect(card.locator("pre code")).to_be_visible()
    assert card.locator("pre").text_content() == SLIDER
    host.context.grant_permissions(["clipboard-write", "clipboard-read"], origin=ORIGIN)
    card.get_by_text("Copy", exact=True).click()
    expect(card.get_by_text("Copied", exact=True)).to_be_visible()
    assert host.evaluate("navigator.clipboard.readText()") == SLIDER
    card.get_by_text("Visual", exact=True).click()
    card.get_by_text("Fullscreen", exact=True).click()
    card.get_by_text("Exit fullscreen", exact=True).click()
    expect(result).to_have_text("8")
    card.get_by_text("Stop", exact=True).click()
    host.evaluate("api.suspend(root); api.rebind(root)")
    settle(host)
    expect(card.locator("iframe")).to_have_count(0)
    card.get_by_text("Reset", exact=True).click()
    expect(result).to_have_text("6")
    assert host.evaluate("""() => {
        api.suspend(root);
        return !root.querySelector('iframe, [id], button:disabled, img');
    }""")
    host.evaluate("api.rebind(root)")
    expect(result).to_have_text("6")
    host.evaluate("api.dispose(root); api.rebind(root)")
    settle(host)
    expect(host.locator("iframe")).to_have_count(0)


def test_only_registered_cards_run_and_lru_keeps_three(host):
    host.evaluate("""() => {
        const placeholder = document.createElement('div');
        placeholder.className = 'viz-card viz-widget';
        placeholder.dataset.source = 'plain text';
        root.append(placeholder);
        api.rebind(root);
    }""")
    for number in range(3):
        add(host, f"<button>{number}</button>")
        expect(host.locator("iframe")).to_have_count(number + 1)
    first, second = host.locator("section").nth(0), host.locator("section").nth(1)
    first.frame_locator("iframe").locator("button").click()
    settle(host)
    add(host, "<button>3</button>")
    expect(second.get_by_text("Run", exact=True)).to_be_visible()
    expect(first.locator("iframe")).to_have_count(1)
    expect(host.locator("iframe")).to_have_count(3)
    second.get_by_text("Run", exact=True).click()
    expect(second.frame_locator("iframe").locator("button")).to_have_text("1")
    expect(host.locator("iframe")).to_have_count(3)
    expect(host.locator("div.viz-widget iframe")).to_have_count(0)


def test_library_is_explicit_local_inlined_once_and_retryable(host):
    requests = []

    def vendor(route):
        requests.append(route.request.url)
        if len(requests) == 1:
            route.fulfill(status=503)
        else:
            route.fulfill(content_type="text/javascript", body='window.echarts = {label:"</ScRiPt>"};')

    host.route(ORIGIN + ASSET, vendor)
    host.evaluate("""() => {
        const decoy = document.createElement('div');
        decoy.id = 'rich-visuals';
        decoy.dataset.echartsSrc = '/other';
        document.documentElement.prepend(decoy);
    }""")
    plain = add(host, "<span>local</span>", libs="unknown")
    expect(plain.frame_locator("iframe").locator("span")).to_have_text("local")
    assert requests == []
    source = '<output></output><script>document.querySelector("output").value=echarts.label</script>'
    card = add(host, source, libs="echarts")
    expect(card.locator(".viz-error")).to_be_visible()
    expect(card.locator(".viz-source")).to_be_visible()
    card.get_by_text("Reset", exact=True).click()
    expect(card.frame_locator("iframe").locator("output")).to_have_text("</ScRiPt>")
    another = add(host, source, libs="echarts")
    expect(another.frame_locator("iframe").locator("output")).to_have_text("</ScRiPt>")
    assert requests == [ORIGIN + ASSET] * 2
    assert host.evaluate("typeof window.echarts") == "undefined"


def test_suspension_cancels_pending_mount(host):
    pending = []
    host.route(ORIGIN + ASSET, lambda route: pending.append(route))
    with host.expect_request(ORIGIN + ASSET):
        card = add(host, "<output>Ready</output>", libs="echarts")
    host.evaluate("api.suspend(root)")
    pending[0].fulfill(content_type="text/javascript", body="window.echarts = {};")
    settle(host)
    expect(card.locator("iframe")).to_have_count(0)
    host.evaluate("api.rebind(root)")
    expect(card.frame_locator("iframe").locator("output")).to_have_text("Ready")


def test_untrusted_library_locations_fail_closed_until_reset(host):
    host.evaluate("""() => {
        document.querySelector('script#rich-visuals').dataset.echartsSrc =
            'https://assets.invalid/static/css/vendor/echarts.min.js';
    }""")
    card = add(host, "<title>Local only</title><p>Example</p>", libs="echarts")
    expect(card.locator(".viz-title")).to_have_text("Local only")
    expect(card.locator(".viz-error")).to_be_visible()
    expect(card.locator("iframe")).to_have_count(0)
    host.evaluate("document.querySelector('script#rich-visuals').dataset.echartsSrc = '/other.js'")
    card.get_by_text("Reset", exact=True).click()
    expect(card.locator(".viz-error")).to_be_visible()
    expect(card.locator("iframe")).to_have_count(0)


DARK_GRID_WIDGET = """<style>
* { box-sizing: border-box; }
body { margin: 0; padding: 14px; color: inherit; background: transparent; font-family: var(--font-sans, system-ui); }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.panel { border: 1px solid var(--border-soft); border-radius: var(--r-md); padding: 12px; background: var(--surface-2); }
.kpi-row { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }
.kpi { padding: 10px; border-radius: var(--r-sm); background: var(--surface-3); }
.bar-row { margin: 10px 0; }
.bar-track { height: 10px; border-radius: var(--r-pill); background: var(--surface-3); overflow: hidden; }
.bar-fill { height: 100%; background: var(--accent); }
label { display: block; margin: 10px 0; }
input[type=range] { width: 100%; }
</style>
<div class="grid">
  <div class="panel">
    <h3>Parameters</h3>
    <label>Alpha <input type="range" min="0" max="100" value="40"></label>
    <label>Beta <input type="range" min="0" max="100" value="60"></label>
    <label>Gamma <input type="range" min="0" max="100" value="25"></label>
    <label>Delta <input type="range" min="0" max="100" value="75"></label>
  </div>
  <div class="panel">
    <h3>Summary</h3>
    <div class="kpi-row">
      <div class="kpi"><div>Rate</div><strong>42%</strong></div>
      <div class="kpi"><div>Score</div><strong>88</strong></div>
      <div class="kpi"><div>Index</div><strong>94%</strong></div>
    </div>
    <div id="bars"></div>
  </div>
</div>
<script>
const bars = document.getElementById('bars');
for (let i = 1; i <= 4; i++) {
  const row = document.createElement('div');
  row.className = 'bar-row';
  row.innerHTML = '<div>Outcome ' + i + ' (' + (i * 20) + '%)</div>'
    + '<div class="bar-track"><div class="bar-fill" style="width:' + (i * 20) + '%"></div></div>'
    + '<div class="detail" style="font-size:12px;color:var(--ink-soft);margin-top:4px">Detail row ' + i + '</div>';
  bars.appendChild(row);
}
</script>"""


def _rgb_luminance(rgb_text: str) -> float:
    nums = [float(part) for part in rgb_text.split("(")[1].split(")")[0].split(",")[:3]]
    return (0.2126 * nums[0] + 0.7152 * nums[1] + 0.0722 * nums[2]) / 255.0


@pytest.fixture
def dark_host(browser):
    context = browser.new_context(offline=True, reduced_motion="reduce", viewport={"width": 960, "height": 900})
    page = context.new_page()
    page.set_default_timeout(4000)
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        if route.request.url == ORIGIN + "/":
            route.fulfill(
                content_type="text/html",
                headers={"Content-Security-Policy": "frame-src 'self'", "Referrer-Policy": "no-referrer"},
                body=f'<!doctype html><html data-theme="winter-pines"><head>'
                     f'<script id="rich-visuals" data-echarts-src="{ASSET}"></script>'
                     f'</head><body><main style="width:700px"></main></body></html>',
            )
        else:
            requests.append(route.request.url)
            route.abort()

    context.route("**/*", serve)
    page.goto(ORIGIN)
    page.add_style_tag(path=STATIC / "css/design-system.css")
    page.add_style_tag(path=STATIC / "css/rich-visuals.css")
    page.add_script_tag(path=STATIC / "css/vendor/highlight.min.js")
    page.add_script_tag(path=STATIC / "js/rich-widgets.js")
    page.evaluate("""() => {
        window.root = document.querySelector('main');
        window.api = OrchestraWidgets;
        window.add = spec => {
            const card = api.create({kind:'widget', title:'', desc:'', libs:'', ...spec});
            root.append(card);
            api.rebind(card);
            return card;
        };
    }""")
    try:
        yield page
    finally:
        context.close()
    assert requests == []
    assert errors == []


def test_dark_theme_widget_contrast_color_scheme_resize_and_live_switch(dark_host):
    card = add(dark_host, DARK_GRID_WIDGET, title="Interactive Grid", height=260)
    stage = card.locator(".viz-stage")
    frame = card.frame_locator("iframe")
    expect(frame.locator("#bars .bar-row")).to_have_count(4)

    # Wait for orch:resize to expand the stage beyond the initial 260px height.
    dark_host.wait_for_function("""() => {
        const stage = document.querySelector('.viz-widget .viz-stage');
        return stage && parseFloat(getComputedStyle(stage).height) > 300;
    }""")
    settle(dark_host)

    metrics = frame.locator("body").evaluate("""body => {
        const htmlStyle = getComputedStyle(document.documentElement);
        const bodyStyle = getComputedStyle(body);
        const headingStyle = getComputedStyle(document.querySelector('h3'));
        const rangeStyle = getComputedStyle(document.querySelector('input[type=range]'));
        const detailStyle = getComputedStyle(document.querySelector('.detail'));
        const lastBar = document.querySelector('#bars .bar-row:last-child');
        return {
            htmlColor: htmlStyle.color,
            bodyColor: bodyStyle.color,
            headingColor: headingStyle.color,
            detailColor: detailStyle.color,
            htmlColorScheme: htmlStyle.colorScheme,
            rangeColorScheme: rangeStyle.colorScheme,
            inkSoft: htmlStyle.getPropertyValue('--ink-soft').trim(),
            borderSoft: htmlStyle.getPropertyValue('--border-soft').trim(),
            accentSoft: htmlStyle.getPropertyValue('--accent-soft').trim(),
            bodyScrollHeight: body.scrollHeight,
            lastBarBottom: lastBar.getBoundingClientRect().bottom,
        };
    }""")
    stage_height = stage.evaluate("el => el.getBoundingClientRect().height")

    assert metrics["htmlColor"] == "rgb(228, 239, 241)"
    assert metrics["bodyColor"] == "rgb(228, 239, 241)"
    assert metrics["headingColor"] == "rgb(228, 239, 241)"
    assert _rgb_luminance(metrics["bodyColor"]) > 0.7
    assert metrics["detailColor"] != "rgb(0, 0, 0)"
    assert metrics["htmlColorScheme"] == "dark"
    assert metrics["rangeColorScheme"] == "dark"
    assert metrics["inkSoft"] == "#9bb5bc"
    assert metrics["borderSoft"]
    assert metrics["accentSoft"]
    assert stage_height > 260
    assert stage_height >= metrics["bodyScrollHeight"] - 2
    assert stage_height >= metrics["lastBarBottom"] - 2

    # Switch to classic dark theme and verify tokens update inside the live iframe.
    dark_host.evaluate("""() => {
        document.documentElement.dataset.theme = 'classic';
        dispatchEvent(new Event('orchestra:theme-change'));
    }""")
    expect(frame.locator("body")).to_have_css("color", "rgb(226, 232, 240)")
    expect(frame.locator("input[type=range]").first).to_have_css("accent-color", "rgb(129, 140, 248)")
    assert frame.locator("html").evaluate("el => getComputedStyle(el).colorScheme") == "dark"

    # Switch to a light surface and verify live color-scheme transition.
    dark_host.evaluate("""() => {
        document.documentElement.style.setProperty('--surface', '#ffffff');
        document.documentElement.style.setProperty('--ink', '#111827');
        dispatchEvent(new Event('orchestra:theme-change'));
    }""")
    expect(frame.locator("body")).to_have_css("color", "rgb(17, 24, 39)")
    assert frame.locator("html").evaluate("el => getComputedStyle(el).colorScheme") == "light"
    assert frame.locator("input[type=range]").first.evaluate("el => getComputedStyle(el).colorScheme") == "light"


def test_fullscreen_button_sizing_widget_vs_chart(dark_host):
    card = add(dark_host, "<p>Sample</p>", title="Sizing Check")
    dark_host.evaluate("""() => {
        const chart = document.createElement('section');
        chart.className = 'viz-card viz-chart';
        chart.innerHTML = '<div class="viz-head"><div class="viz-tools">'
            + '<button type="button" data-action="fullscreen">⛶</button></div></div>';
        root.append(chart);
    }""")
    widget_full = card.locator('button[data-action="fullscreen"]').evaluate("el => getComputedStyle(el).fontSize")
    widget_reset = card.locator('button[data-action="reset"]').evaluate("el => getComputedStyle(el).fontSize")
    chart_full = dark_host.locator('.viz-chart button[data-action="fullscreen"]').evaluate(
        "el => getComputedStyle(el).fontSize"
    )
    assert widget_full == widget_reset == "12px"
    assert chart_full == "19px"
