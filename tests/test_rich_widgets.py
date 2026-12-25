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
