import http.client
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

from app.local_git import run_local_git

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = [sys.executable, str(ROOT / "scripts" / "quickstart.py"), "--demo"]


@dataclass(frozen=True)
class DemoInstance:
    url: str
    access_code: str = field(repr=False)


@pytest.fixture
def demo_env(tmp_path):
    home = tmp_path / "demo-home"
    home.mkdir()
    return {
        "HOME": str(home), "TMPDIR": str(tmp_path), "PATH": os.defpath,
        "PYTHONDONTWRITEBYTECODE": "1", "ORCHESTRA_ACP_OFFLINE": "1",
        "ORCHESTRA_DB_PATH": str(tmp_path / "must-not-be-created.db"),
        "GIT_DIR": str(tmp_path / "must-not-be-created.git"),
    }


@pytest.fixture
def demo(demo_env, tmp_path):
    with subprocess.Popen(LAUNCH, env=demo_env, cwd=tmp_path, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as process:
        try:
            ready, _, _ = select.select([process.stdout], [], [], 10)
            assert ready, "Demo did not print a URL"
            first_line = process.stdout.readline().decode()
            if not first_line:
                pytest.fail(process.stderr.read().decode())
            url = re.fullmatch(r"Open (http://127\.0\.0\.1:[0-9]+)/login\n", first_line)[1]
            access_code = process.stdout.readline().decode().strip().removeprefix("Temporary access code: ")
            yield DemoInstance(url, access_code)
        finally:
            process.send_signal(signal.SIGTERM)
            _, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, stderr.decode()
    assert not list(tmp_path.glob("orchestra-demo-*"))
    assert not list(tmp_path.glob("must-not-be-created.*"))


def request(url, method, path, *, headers=None, body=None):
    port = urlsplit(url).port
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()
    finally:
        connection.close()


def test_demo_login_sequence_and_repository_isolation(demo, tmp_path):
    url, code = demo.url, demo.access_code
    (workspace,) = tmp_path.glob("orchestra-demo-*")
    assert (workspace / ".git").is_dir()
    baseline = run_local_git(workspace, "rev-parse", "HEAD")
    status, headers, _ = request(url, "GET", "/")
    assert status == 303 and headers["Location"] == "/login"
    login, _, body = request(url, "GET", "/login")
    assert login == 200 and '<html lang="en">' in body and code not in body
    assert request(url, "GET", "/api/state")[0] == 401
    assert request(url, "GET", "/", headers={"Host": "demo.example.invalid"})[0] == 403
    assert request(url, "GET", "/../test_shipping.py")[0] == 404
    assert request(url, "GET", "/.git/config")[0] == 404
    assert request(url, "POST", "/api/test", headers={"Origin": url})[0] == 401
    headers = {"Origin": url, "Content-Type": "application/x-www-form-urlencoded"}
    assert request(url, "POST", "/login", headers=headers, body="code=wrong")[1]["Location"] == "/login?failed=1"
    status, response, _ = request(url, "POST", "/login", headers=headers, body=urlencode({"code": code}))
    assert status == 303 and response["Location"] == "/"
    assert "HttpOnly; SameSite=Strict" in response["Set-Cookie"]
    assert code not in response["Set-Cookie"]
    headers = {"Cookie": response["Set-Cookie"].split(";", 1)[0], "Origin": url}
    assert request(url, "GET", "/", headers=headers)[0] == 200
    assert request(url, "POST", "/api/test", headers={**headers, "Origin": "http://example.invalid"})[0] == 403
    assert request(url, "POST", "/api/test", headers={"Cookie": headers["Cookie"]})[0] == 403
    assert json.loads(request(url, "POST", "/api/fix", headers=headers)[2])["phase"] == "ready"
    assert not run_local_git(workspace, "diff", "HEAD")
    red = json.loads(request(url, "POST", "/api/test", headers=headers)[2])
    assert red["phase"] == "red" and "FAIL: test_order_of_exactly_50_qualifies" in red["red"]
    assert red["diff"] == ""
    green = json.loads(request(url, "POST", "/api/fix", headers=headers)[2])
    assert green["phase"] == "green" and "Ran 3 tests" in green["green"] and green["green"].endswith("OK\n")
    assert green["red"] == red["red"]
    assert green["diff"] == run_local_git(workspace, "diff", "--no-color", "HEAD", "--")
    assert "+    return subtotal_cents >= 5000" in green["diff"]
    assert "+    def test_order_of_exactly_50_qualifies" in green["diff"]
    assert json.loads(request(url, "POST", "/api/fix", headers=headers)[2]) == green
    assert json.loads(request(url, "GET", "/api/state", headers=headers)[2]) == green
    assert run_local_git(workspace, "rev-parse", "HEAD") == baseline


def test_demo_reports_busy_port_and_cleans_up(demo_env, tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        outcome = subprocess.run([*LAUNCH, "--port", str(listener.getsockname()[1])],
                                 env=demo_env, capture_output=True, text=True, timeout=10)
    assert outcome.returncode == 1
    assert "Address already in use" in outcome.stderr
    assert "Temporary access code" not in outcome.stdout
    assert not list(tmp_path.glob("orchestra-demo-*"))


def test_demo_reports_missing_git_and_cleans_up(demo_env, tmp_path):
    outcome = subprocess.run(LAUNCH, env={**demo_env, "PATH": str(tmp_path)},
                             capture_output=True, text=True, timeout=10)
    assert outcome.returncode == 1
    assert "Quickstart failed: git init failed" in outcome.stderr
    assert "Temporary access code" not in outcome.stdout
    assert not list(tmp_path.glob("orchestra-demo-*"))


@pytest.mark.browser
@pytest.mark.parametrize("viewport", [{"width": 1200, "height": 860}, {"width": 390, "height": 760}])
def test_demo_in_browser(demo, browser, viewport):
    from playwright.sync_api import expect

    url, code = demo.url, demo.access_code
    page = browser.new_page(viewport=viewport, reduced_motion="reduce")
    errors = []
    external = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def block_external(route):
        if route.request.url.startswith(f"{url}/"):
            route.continue_()
        else:
            external.append(route.request.url)
            route.abort()

    page.route("**/*", block_external)
    try:
        page.goto(url)
        page.get_by_label("Temporary access code").fill("wrong")
        page.get_by_role("button", name="Open dashboard").click()
        expect(page.get_by_role("alert")).to_contain_text("didn’t match")
        page.get_by_label("Temporary access code").fill(code)
        page.get_by_role("button", name="Open dashboard").click()
        expect(page.get_by_text("Worker activity is simulated", exact=False)).to_be_visible()
        page.get_by_role("button", name="Run regression test").click()
        expect(page.get_by_role("status")).to_contain_text("Regression test failed")
        page.get_by_role("button", name="Apply fix and rerun").press("Enter")
        expect(page.get_by_role("status")).to_contain_text("All 3 tests passed")
        page.get_by_role("button", name="Inspect Git diff").click()
        expect(page.get_by_role("heading", name="Git diff")).to_be_focused()
        expect(page.locator("#diff")).to_contain_text("+    return subtotal_cents >= 5000")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.get_by_role("link", name="Connect a real runtime").click()
        expect(page.get_by_text("Stop this demo with Ctrl+C.", exact=False)).to_be_visible()
        page.reload()
        expect(page.get_by_role("status")).to_contain_text("All 3 tests passed")
        assert not errors and not external
    finally:
        page.close()


@pytest.mark.browser
def test_dashboard_login_offers_english_before_sign_in(browser):
    from jinja2 import Environment, FileSystemLoader
    from playwright.sync_api import expect

    templates = Environment(loader=FileSystemLoader(ROOT / "app" / "templates"))
    page = browser.new_page()
    responses = {
        "/login": ("text/html", templates.get_template("login.html").render(error="")),
        "/static/js/i18n.js": ("text/javascript", (ROOT / "app" / "static" / "js" / "i18n.js").read_text()),
        "/static/css/design-system.css": ("text/css", (ROOT / "app" / "static" / "css" / "design-system.css").read_text()),
    }

    def fulfill(route):
        resource = responses.get(urlsplit(route.request.url).path)
        if resource:
            content_type, body = resource
            route.fulfill(status=200, content_type=content_type, body=body)
        else:
            route.abort()

    page.route("**/*", fulfill)
    try:
        page.goto("http://127.0.0.1:18770/login")
        english = page.get_by_role("button", name="English", exact=True)
        expect(english).to_have_attribute("aria-pressed", "false")
        english.press("Enter")
        expect(english).to_have_attribute("aria-pressed", "true")
        expect(page.get_by_placeholder("Username")).to_be_visible()
        page.reload()
        expect(english).to_have_attribute("aria-pressed", "true")
    finally:
        page.close()
