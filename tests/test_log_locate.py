"""Log fragments use the same authenticated chat and history as manual navigation."""

import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect

from app import auth, db
from app.routes.sessions import locate_log


@pytest.fixture
def journal():
    db.init_db()
    with db._conn() as conn:
        for i, status in enumerate(("idle", "archived"), 1):
            conn.execute(
                """INSERT INTO sessions(id,name,scope,cwd,model,status,created_at)
                   VALUES (?, 'child', ?, '/test', 'sample', ?, '2026-01-01')""",
                (f"s{i}", f"/test/{i}", status),
            )
            conn.execute(
                "INSERT INTO logs(id,session_id,type,content,ts) VALUES (?,?,'text',?,'2026-01-01')",
                (i, f"s{i}", "body " * 5000),
            )


def test_auth_visibility_and_validation(journal, monkeypatch):
    from app.main import app

    monkeypatch.setenv("DASHBOARD_USER", "reader")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "synthetic")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-only")
    # Exercise the actual middleware without starting the application lifespan.
    client = TestClient(app)
    url = "/api/logs/1/locate"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": "Bearer test-only"}).status_code == 403
    cookie = auth.create_session("reader")
    client.cookies.set("session", cookie)
    assert client.get(url, headers={"X-Orchestra-Session-Id": "s1"}).status_code == 403
    result = client.get(url)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json() == {"session_id": "s1", "name": "child", "scope": "/test/1"}
    for log_id in (2, 3, 2**63 - 1):
        missing = client.get(f"/api/logs/{log_id}/locate")
        assert missing.status_code == 404 and missing.json() == {"error": "not found"}
    for invalid in ("0", "-1", "+1", "1.0", "1e2", "02", "٣", "bad", 2**63, "1" * 100):
        assert client.get(f"/api/logs/{invalid}/locate").status_code == 422
    auth.revoke_session(cookie)
    assert client.get(url).status_code == 401
    client.close()


@pytest.mark.asyncio
async def test_lookup_is_indexed_off_loop_and_body_free(journal, monkeypatch):
    connect = db._conn
    queries = []
    loop_thread = threading.get_ident()

    def tracked_connection():
        assert threading.get_ident() != loop_thread
        conn = connect()
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(db, "_conn", tracked_connection)
    response = await locate_log("1", Request({"type": "http", "headers": []}))
    assert response.status_code == 200
    query, = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
    assert "content" not in query.lower() and "*" not in query
    with connect() as conn:
        plans = [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]
    assert len(plans) == 2 and all("SEARCH" in plan for plan in plans), plans


@pytest.mark.asyncio
async def test_log_context_offloads_to_worker_thread(journal, monkeypatch):
    from app.routes import sessions as sessions_routes

    loop_thread = threading.get_ident()
    seen_threads: list[int] = []
    real_get_log_context = sessions_routes.get_log_context

    def tracked_get_log_context(*args, **kwargs):
        seen_threads.append(threading.get_ident())
        return real_get_log_context(*args, **kwargs)

    monkeypatch.setattr(sessions_routes, "get_log_context", tracked_get_log_context)
    response = await sessions_routes.log_context_endpoint(1, scope="/test/1")
    assert response.status_code == 200
    assert seen_threads and all(tid != loop_thread for tid in seen_threads)


ORIGIN = "https://dashboard.invalid/"
APP = Path(__file__).resolve().parents[1] / "app"


def _row(name, log_id, text):
    return dict(id=log_id, session_id="s-" + name, type="text", content=text, ts="2026-01-01T10:00:00Z")


@pytest.fixture
def dashboard(browser):
    context = browser.new_context(service_workers="block")
    page = context.new_page()
    page.set_default_timeout(5000)
    errors, requests, held = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""
        window.__ORCH_LANG__ = 'en';
        window.streams = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.readyState = 1; streams.push(this); }
            close() { this.readyState = 2; }
        };
        window.live = () => streams.filter(s => s.readyState === 1);
    """)
    template = Environment(loader=FileSystemLoader(APP / "templates")).get_template("dashboard.html")
    html = template.render(is_owner_mode=True)
    # Component-only test also runs before the dashboard template is assembled.
    if "js/log-locate.js" not in html:
        html = html.replace("</body>", '<script src="/static/js/log-locate.js"></script></body>')
    agents = {
        name: dict(name=name, scope="/test/" + parent, id="s-" + name, status="idle",
                   model="sample", is_orchestrator=name == parent,
                   role="orchestrator" if name == parent else "worker",
                   parent_name="" if name == parent else parent)
        for name, parent in (("alpha", "alpha"), ("beta", "beta"), ("child", "beta"))
    }
    full = _row("child", 20, "sample " * 2400 + "\n\nFull message ending")
    rows = {
        "alpha": [_row("alpha", 1, "First project")],
        "beta": [_row("beta", 2, "Second project")],
        "child": [_row("child", i, f"Reply {i}") for i in range(10, 260)],
    }
    rows["child"][10] = dict(full, content=full["content"][:16384], trunc=len(full["content"]))

    def serve(route):
        url = urlsplit(route.request.url)
        path, query = url.path, parse_qs(url.query)
        if url.netloc != "dashboard.invalid":
            return route.abort()
        if path == "/":
            return route.fulfill(body=html, content_type="text/html")
        if path.startswith("/static/"):
            asset = (APP / path[1:]).resolve()
            if asset.is_relative_to(APP / "static") and asset.is_file():
                return route.fulfill(path=asset)
            return route.abort()
        if path == "/api/orchestrators":
            return route.fulfill(json=[a for a in agents.values() if a["is_orchestrator"]])
        if path == "/api/sessions":
            return route.fulfill(json=[a for a in agents.values() if a["scope"] == query["scope"][0]])
        if path.endswith("/locate"):
            requests.append(path)
            log_id = int(path.split("/")[3])
            if log_id == 404:
                return route.fulfill(status=404, json={"error": "not found"})
            name = {1: "alpha", 2: "beta"}.get(log_id, "child")
            result = dict(name=name, session_id=agents[name]["id"], scope=agents[name]["scope"])
            if log_id == 88:
                held.append((route, result))
                return
            if log_id == 99:
                result["session_id"] = "previous-session"
            return route.fulfill(json=result)
        if path.endswith("/logs"):
            name = path.split("/")[3]
            assert query["scope"] == [agents[name]["scope"]]
            before = int(query["before_id"][0])
            requests.append((name, before))
            return route.fulfill(json=[r for r in rows[name] if r["id"] < before][-int(query["limit"][0]):])
        if path == "/api/logs/20":
            requests.append(path)
            return route.fulfill(json=full)
        if path == "/api/models":
            return route.fulfill(json={"models": [], "scope_policies": {}})
        if path.startswith(("/api/tasks", "/api/jobs", "/api/owner-activity")):
            return route.fulfill(json=[])
        return route.fulfill(json={}) if path.startswith("/api/") else route.abort()

    context.route("**/*", serve)
    page.expose_function("lookupHeld", lambda: bool(held))
    yield page, requests, held
    context.close()
    assert not errors


def _message(page, log_id):
    return page.locator(f'#chat > [data-chat-log-id="{log_id}"]')


@pytest.mark.browser
def test_reload_pagination_full_message_and_live_tail(dashboard):
    page, requests, _ = dashboard
    page.goto(ORIGIN + "#log=20")
    target = _message(page, 20)
    for attempt in range(2):
        if attempt:
            page.reload()
        expect(target).to_contain_text("Full message ending")
        expect(target).to_be_in_viewport()
        expect(target.locator(".trunc-notice")).to_have_count(0)
        expect(page.locator("#orch-picker")).to_have_value("/test/beta")
        assert page.evaluate("streams.map(s => s.url)") == [
            "/api/sessions/child/stream?scope=%2Ftest%2Fbeta&after_id=259"
        ]
    assert requests.count("/api/logs/20") == 2
    assert ("child", 160) in requests and ("child", 60) in requests
    page.evaluate("location.hash = 'log=180'")
    expect(_message(page, 180)).to_be_in_viewport()
    page.evaluate("row => live()[0].onmessage({data: JSON.stringify(row)})", _row("child", 260, "Live"))
    expect(_message(page, 260)).to_have_count(1)
    expect(_message(page, 180)).to_be_in_viewport()
    assert page.evaluate("streams.length") == 1
    page.evaluate("location.hash = 'log=2'")
    expect(_message(page, 2)).to_be_in_viewport()
    page.evaluate("location.hash = 'log=1'")
    expect(_message(page, 1)).to_be_in_viewport()
    assert page.evaluate("live().length") == 1


@pytest.mark.browser
def test_failed_links_and_late_resolution_preserve_selection(dashboard):
    page, requests, held = dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(ORIGIN + "#log=404")
    expect(_message(page, 1)).to_be_in_viewport()
    for fragment in ("log=-1", "log=9007199254740992", "log=1&extra"):
        page.evaluate("fragment => location.hash = fragment", fragment)
        expect(page.locator(".copy-toast")).to_have_text("Message unavailable")
    assert [r for r in requests if isinstance(r, str)] == ["/api/logs/404/locate"]
    page.evaluate("location.hash = 'log=88'")
    page.wait_for_function("() => lookupHeld()")
    page.locator("#sidebar-toggle").click()
    page.locator('#orch-tabs [data-orch-name="beta"]').click()
    expect(_message(page, 2)).to_be_in_viewport()
    route, response = held.pop()
    route.fulfill(json=response)
    page.wait_for_function("() => performance.getEntriesByName(location.origin + '/api/logs/88/locate').length")
    expect(_message(page, 2)).to_be_in_viewport()
    assert not any(isinstance(r, tuple) and r[0] == "child" for r in requests)
    assert page.evaluate("live().length") == 1
    page.evaluate("location.hash = 'log=190'")
    expect(_message(page, 190)).to_be_in_viewport()
    page.evaluate("location.hash = 'log=99'")
    expect(page.locator(".copy-toast")).to_have_text("Message unavailable")
    expect(_message(page, 190)).to_be_in_viewport()
    assert ("child", 160) not in requests


@pytest.mark.browser
def test_new_fragment_joins_inflight_older_page(dashboard):
    page, requests, held = dashboard
    page.goto(ORIGIN + "#log=190")
    expect(_message(page, 190)).to_be_in_viewport()

    def hold_older(route):
        before = parse_qs(urlsplit(route.request.url).query)["before_id"][0]
        if before == "160":
            held.append(route)
        else:
            route.fallback()

    page.route("**/api/sessions/child/logs?*", hold_older)
    page.evaluate("location.hash = 'log=40'")
    page.wait_for_function("() => lookupHeld()")
    with page.expect_response("**/logs/120/locate"):
        page.evaluate("location.hash = 'log=120'")
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    assert len(held) == 1
    held.pop().fulfill(json=[_row("child", i, f"Reply {i}") for i in range(60, 160)])
    expect(_message(page, 120)).to_be_in_viewport()
    expect(page.locator(".copy-toast")).to_have_count(0)
    assert ("child", 60) not in requests
    assert page.evaluate("streams.length") == 1
