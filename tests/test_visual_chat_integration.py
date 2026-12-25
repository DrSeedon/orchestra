"""Exercise inline visuals through the dashboard HTTP response and vendored engines."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.test_dashboard_frame_policy import dashboard  # noqa: F401 (FastAPI fixture)

pytestmark = pytest.mark.browser

CHART = '''```chart title="Solar output" desc="Simulated power in kW" height=230
{"tooltip":{"trigger":"axis"},"legend":{"top":8},
 "xAxis":{"type":"category","data":["06","08","10","12","14","16","18"]},"yAxis":{},
 "series":[{"type":"bar","name":"Today","barMaxWidth":44,"itemStyle":{"borderRadius":[5,5,0,0]},
            "data":[2,9,16,24,21,14,5]},
           {"type":"line","name":"Forecast","smooth":true,"symbolSize":7,"data":[3,7,17,20,19,12,4]}]}
```'''
DETAIL = r"""At noon, output reached **24 kW**. Energy at constant power is $E = P \times t$.

```widget title="Energy at 24 kW" height=96
<div style="padding:14px 18px">
  <output style="float:right;color:var(--accent);font-weight:bold">72 kWh</output>
  <label for="hours">Hours of sunshine</label>
  <input id="hours" type="range" min="1" max="8" value="3" style="width:100%;margin:12px 0">
</div>
<script>
document.querySelector('input').oninput = e => {
  document.querySelector('output').value = 24 * e.target.value + ' kWh';
};
</script>
```"""
EXAMPLE = """```html
<input type="range">
<script>window.exampleValue = 7</script>
```"""


def _row(name, entry, content):
    return dict(id=entry, session_id="s-" + name, type="text", content=content, ts="2026-01-01T12:00:00Z")


@pytest.fixture
def chat(browser, dashboard):
    origin = str(dashboard.base_url)
    agents = [
        dict(name=name, scope="/demo", id="s-" + name, model="sample", status="idle",
             is_orchestrator=root, role="orchestrator" if root else "worker", parent_name="" if root else "demo")
        for name, root in [("demo", True), ("solar", False)]
    ]
    # The history cap lands inside the chart. Only the detail route has the rest.
    cap = 16 * 1024
    answer = CHART.replace("{", "{" + " " * cap, 1) + "\n\n" + DETAIL
    full = _row("solar", 20, answer)
    routes = {
        "/api/orchestrators": agents[:1],
        "/api/sessions": agents,
        "/api/stats": {"active": 0, "total_sessions": len(agents), "total_cost_usd": 0},
        "/api/models": {"models": [], "scope_policies": {}},
        "/api/sessions/demo/logs": [_row("demo", 1, "Sample readings")],
        "/api/sessions/solar/logs": [
            *[_row("solar", i, f"Reading {i}") for i in range(2, 20)],
            dict(full, content=answer[:cap], trunc=len(answer.encode())),
            *[_row("solar", i, f"Reading {i}") for i in range(21, 65)],
        ],
        "/api/logs/20/locate": dict(name="solar", scope="/demo", session_id="s-solar"),
        "/api/logs/20": full,
    }
    errors, requests = [], []

    def serve(route):
        url = route.request.url
        if not url.startswith(origin + "/"):
            errors.append(url)
            return route.abort()
        path = urlsplit(url).path
        requests.append(path)
        if path == "/" or path.startswith("/static/"):
            response = dashboard.get(url)
            return route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
        if path.startswith(("/api/tasks", "/api/jobs", "/api/owner-activity")):
            return route.fulfill(json=[])
        return route.fulfill(json=routes.get(path, {}))

    # Playwright's service_workers="block" injects a navigator.serviceWorker
    # read into opaque frames, where Chromium throws a SecurityError.
    with browser.new_context(offline=True, reduced_motion="reduce",
                             viewport={"width": 1360, "height": 960}) as context:
        context.route("**/*", serve)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("""
            if (window === window.top) {
                window.__ORCH_LANG__ = 'en';
                window.EventSource = class { readyState = 1; close() { this.readyState = 2; } };
            }
        """)

        def open_chat(fragment=""):
            response = page.goto(origin + "/" + fragment)
            assert response.ok
            assert "frame-src 'self'" in response.headers["content-security-policy"]
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["x-content-type-options"] == "nosniff"
            return page

        yield open_chat, requests
    assert errors == []


def _check_visuals(page):
    chat = page.locator("#chat")
    expect(chat.locator(".katex .katex-html")).to_be_visible()
    expect(chat.locator(".viz-plot canvas")).to_be_visible()
    expect(chat.locator(".viz-error:visible")).to_have_count(0)
    frame = chat.locator(".viz-widget-frame")
    expect(frame).to_have_attribute("sandbox", "allow-scripts")
    expect(frame).to_have_attribute("referrerpolicy", "no-referrer")
    slider = frame.content_frame.get_by_role("slider")
    expect(slider).to_have_value("3")
    slider.press("ArrowRight")
    expect(frame.content_frame.locator("output")).to_have_text("96 kWh")
    assert slider.evaluate("() => window.origin") == "null"
    # Check real paint and layout after any asynchronous resize or remount.
    page.wait_for_function("""() => {
        const plot = document.querySelector('#chat .viz-plot');
        const chart = echarts.getInstanceByDom(plot);
        if (!chart || chart.getWidth() !== plot.clientWidth) return false;
        const canvas = plot.querySelector('canvas'), ctx = canvas.getContext('2d');
        const [x, y] = chart.convertToPixel({seriesIndex: 0}, [3, 12]);
        const scale = canvas.width / chart.getWidth();
        const noonBar = ctx.getImageData(x * scale, y * scale, 1, 1).data;
        const corner = ctx.getImageData(0, 0, 1, 1).data;
        return noonBar[3] > 0 && noonBar.some((v, i) => v !== corner[i]);
    }""")
    assert chat.locator(".viz-card, .viz-head, canvas, iframe").evaluate_all("""nodes =>
        nodes.every(el => {
            const box = el.getBoundingClientRect();
            return box.width > 220 && box.left >= 0 && box.right <= innerWidth + 1
                && el.scrollWidth <= el.clientWidth + 1;
        })""")


def test_stream_to_final_and_mobile_theme(chat):
    open_chat, requests = chat
    page = open_chat()
    expect(page.locator('#chat > [data-chat-log-id="1"]')).to_be_visible()
    page.evaluate("text => addChatEntry('stream', text)", CHART[:-1])
    expect(page.locator("#chat .viz-skeleton")).to_have_count(1)
    expect(page.locator("#chat canvas")).to_have_count(0)
    page.evaluate("text => addChatEntry('stream', text)", CHART[-1])
    canvas = page.locator("#chat .viz-plot canvas")
    expect(canvas).to_be_visible()
    first = canvas.element_handle()
    page.evaluate("text => addChatEntry('stream', text)", "\n\n" + DETAIL)
    expect(page.locator("#chat .viz-skeleton .viz-title")).to_have_text("Energy at 24 kW")
    expect(page.locator("#chat iframe")).to_have_count(0)
    assert canvas.evaluate("(el, first) => el === first", first)
    answer = "\n\n".join([CHART, DETAIL, EXAMPLE])
    page.evaluate("row => addChatEntry('text', row.content, row.ts, null, row)", _row("demo", 2, answer))
    expect(page.locator('#chat > [data-chat-log-id="2"] code.language-html.hljs')).to_contain_text("exampleValue")
    expect(page.locator("#chat input, #chat script, #chat .viz-skeleton")).to_have_count(0)
    assert page.evaluate("typeof window.exampleValue") == "undefined"
    assert canvas.evaluate("(el, first) => el === first", first)
    widget_body = page.frame_locator("#chat iframe").locator("body")
    expect(widget_body.get_by_role("slider")).to_be_visible()
    plot = page.locator("#chat .viz-plot")
    background = "el => echarts.getInstanceByDom(el).getOption().backgroundColor"
    initial = plot.evaluate(background)
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("setTheme('classic')")
    _check_visuals(page)
    assert plot.evaluate(background) == page.evaluate("cssToken('--surface')") != initial
    surface = page.locator("#chat .viz-widget").evaluate("el => getComputedStyle(el).backgroundColor")
    expect(widget_body).to_have_css("background-color", surface)
    expect(canvas).to_have_css("touch-action", "pan-y")
    for asset in ["echarts.min.js", "katex.min.js", "katex.min.css"]:
        assert requests.count("/static/css/vendor/" + asset) == 1


def test_hash_full_message_and_warm_return(chat):
    open_chat, requests = chat
    page = open_chat("#log=20")
    target = page.locator('#chat > [data-chat-log-id="20"]')
    expect(target.locator(".viz-plot canvas")).to_be_in_viewport(ratio=0.95)
    expect(target.locator(".trunc-notice")).to_have_count(0)
    _check_visuals(page)
    panel = page.locator("#chat").element_handle()
    widget = target.locator(".viz-widget").element_handle()
    chart = target.locator(".viz-plot").evaluate_handle("el => echarts.getInstanceByDom(el)")
    page.locator('#chat > [data-chat-log-id="64"]').scroll_into_view_if_needed()
    expect(target).not_to_be_in_viewport()
    expect(target.locator(".viz-widget-frame")).to_have_count(1)
    page.evaluate("selectAgent('demo')")
    expect(page.locator('#chat > [data-chat-log-id="1"]')).to_be_visible()
    assert panel.evaluate("""el => el.isConnected && el.inert && el === _parkedChat?.chat
        && !el.querySelector('iframe, canvas')""")
    assert chart.evaluate("chart => chart.isDisposed()")
    page.evaluate("selectAgent('solar')")
    assert panel.evaluate("el => el === document.querySelector('#chat') && !el.inert")
    assert target.locator(".viz-widget").evaluate("(el, widget) => el === widget", widget)
    target.scroll_into_view_if_needed()
    _check_visuals(page)
    assert requests.count("/api/logs/20/locate") == requests.count("/api/logs/20") == 1
