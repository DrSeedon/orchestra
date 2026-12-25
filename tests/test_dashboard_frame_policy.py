"""Exercise the dashboard's HTTP policy and preview renderers without a server."""

import os
import re
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from PIL import Image
from playwright.sync_api import expect

from app.routes import system


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    app = FastAPI()
    app.include_router(system.router)
    app.mount("/static", StaticFiles(directory=Path(system.__file__).parents[1] / "static"))
    with TestClient(app, base_url="https://dashboard.invalid") as client:
        yield client


def test_dashboard_response_policy(dashboard):
    response = dashboard.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    directives = response.headers["content-security-policy"].split(";")
    assert "frame-src 'self'" in [directive.strip() for directive in directives]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.fixture(scope="module")
def browser(launch_browser):
    # Full headless Chromium includes the native PDF viewer, unlike headless shell.
    with launch_browser(
        channel="chromium",
        executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"),
        args=["--host-resolver-rules=MAP * ~NOTFOUND"],
    ) as instance:
        yield instance


@pytest.fixture
def dashboard_page(browser, dashboard):
    external = []

    def serve(route):
        url = route.request.url
        if not url.startswith(str(dashboard.base_url) + "/"):
            external.append(url)
            return route.abort()
        path = urlsplit(url).path
        if path not in {"/", "/api/files/raw"} and not path.startswith("/static/"):
            return route.abort()
        if path == "/api/files/raw":
            assert "referer" not in route.request.headers
        response = dashboard.get(url)
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    with browser.new_context(offline=True, service_workers="block") as context:
        # Leave Chromium's internal PDF viewer resources to the browser.
        context.route(re.compile(r"^https?://"), serve)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.goto(str(dashboard.base_url))
        yield page
        assert external == []


@pytest.mark.browser
def test_local_previews(dashboard_page, tmp_path):
    page = dashboard_page
    html = tmp_path / "preview.html"
    html.write_text("<p></p><script>document.querySelector('p').textContent = 'Ready'</script>")
    page.evaluate("path => openFilePreview(path)", str(html))
    frame = page.locator("iframe.fp-html-frame")
    expect(frame).to_have_attribute("sandbox", "allow-scripts")
    expect(frame.content_frame.locator("p")).to_have_text("Ready")

    pdf = tmp_path / "preview.pdf"
    Image.new("RGB", (300, 300), "magenta").save(pdf)
    page.evaluate("path => openFilePreview(path)", str(pdf))
    frame = page.locator("iframe.fp-pdf-frame")
    expect(frame).to_be_visible()
    assert frame.get_attribute("sandbox") is None

    # The native viewer can finish painting after the iframe's load event.
    deadline = monotonic() + 5
    magenta = pytest.approx((255, 0, 255), abs=5)
    while True:
        with Image.open(BytesIO(frame.screenshot())) as image:
            center = image.getpixel((image.width // 2, image.height // 2))
        if center == magenta or monotonic() >= deadline:
            break
    assert center == magenta


@pytest.mark.browser
def test_srcdoc_cannot_navigate_off_origin(dashboard_page):
    page = dashboard_page
    page.evaluate("""() => new Promise(resolve => {
        window.violations = [];
        document.addEventListener('securitypolicyviolation', event => {
            violations.push([event.effectiveDirective, new URL(event.blockedURI).origin, event.disposition]);
        });
        const frame = document.createElement('iframe');
        frame.sandbox = 'allow-scripts';
        frame.style.cssText = 'position:fixed;left:0;top:0;width:240px;height:120px;z-index:2147483647;border:0;';
        frame.addEventListener('load', () => resolve(), {once: true});
        frame.srcdoc = `<button onclick="location.href='https://other.invalid/'">Go</button>`;
        document.body.append(frame);
    })""")
    button = page.frame_locator("iframe[srcdoc]").get_by_role("button", name="Go")
    expect(button).to_be_visible()
    # Trigger inside the sandboxed OOPIF context so Chromium's cross-process
    # Viz hit-test warmup under CI load cannot silently drop the mouse click.
    button.evaluate("el => el.click()")
    page.wait_for_function("violations.length > 0", timeout=10000)
    assert page.evaluate("violations") == [["frame-src", "https://other.invalid", "enforce"]]
