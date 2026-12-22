"""Playwright smoke tests for Orchestra dashboard.

The dashboard is started in-process by ``dashboard_browser`` (isolated DB,
no auth). A missing :8888 must not skip these tests — that printed green
while 12 checks never ran (#145, #242).
"""

import base64
import json
import os
import re
import shutil
import time
import socket
import subprocess
import tempfile
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit
from datetime import datetime, timezone
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from starlette.requests import Request

_DASHBOARD_ORIGIN = ""
_I18N_JS = Path(__file__).resolve().parent.parent / "app/static/js/i18n.js"


def _raw_file_request(headers=None):
    raw_headers = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/api/files/raw", "headers": raw_headers})


def _pin_english(page: Page) -> None:
    """Этот набор проверяет АНГЛИЙСКИЕ подписи, а с V-584 локаль по умолчанию русская.

    Английская локаль — это исходные строки в коде, поэтому ожидания тестов остаются
    дословно теми же, что и были. Русскую локаль проверяют tests/test_i18n_dashboard.py
    и прогон по экранам .orchestra/tasks/V-584/audit_screens.py.
    """
    page.add_init_script("window.__ORCH_LANG__ = 'en';")


def _load_i18n(page: Page) -> None:
    """Страницам-стендам нужен тот же T(), что и дашборду: код зовёт его напрямую.

    Язык ставится ЗДЕСЬ скриптом, а не через add_init_script: документ стенда уже
    создан к этому моменту, и init-скрипт на него не попадёт.
    """
    page.add_script_tag(content="window.__ORCH_LANG__ = 'en';")
    page.add_script_tag(path=str(_I18N_JS))


def _set_harness_document(page: Page, html: str) -> None:
    # Scripts loaded after navigation can use storage on this intercepted origin.
    url = "http://dashboard-fixture.test/"
    page.set_default_timeout(10000)
    page.route(url, lambda route: route.fulfill(content_type="text/html", body=html))
    page.goto(url)
    vendor = _I18N_JS.parents[1] / "css/vendor"
    for script in ("marked.min.js", "purify.min.js"):
        page.add_script_tag(path=str(vendor / script))


# Cold starts measured 34.574s and >60s under host contention; keep a finite 2x bound.
_DASHBOARD_START_TIMEOUT_S = 120.0
HTML_ARTIFACT_CSP = (
    "sandbox allow-scripts; "
    "default-src 'unsafe-inline' 'unsafe-eval' data: blob:; "
    "connect-src 'none'"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".html", ".HTM"])
async def test_raw_html_response_has_sandbox_csp(tmp_path, monkeypatch, suffix):
    from app.routes import system

    target = tmp_path / f"artifact{suffix}"
    target.write_text("<script>document.body.textContent = 'works'</script>")
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])

    response = await system.get_file_raw(str(target), _raw_file_request())

    assert response.headers["content-security-policy"] == HTML_ARTIFACT_CSP


@pytest.mark.asyncio
async def test_raw_non_html_response_has_no_artifact_csp(tmp_path, monkeypatch):
    from app.routes import system

    target = tmp_path / "notes.txt"
    target.write_text("safe text")
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])

    response = await system.get_file_raw(str(target), _raw_file_request())

    assert "content-security-policy" not in response.headers


@pytest.mark.asyncio
async def test_raw_file_falls_back_from_deleted_archived_worktree_to_same_scope(
    tmp_path, monkeypatch,
):
    from starlette.responses import FileResponse

    from app.routes import system

    scope = tmp_path / "project"
    scope.mkdir()
    (scope / ".git").mkdir()
    repo_slug = system._slugify(str(scope.resolve()))
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setattr(system, "WORKTREE_ROOT", worktree_root)
    relative = Path(".orchestra/tasks/V-817/request.docx")
    main_file = scope / relative
    main_file.parent.mkdir(parents=True)
    main_file.write_bytes(b"the merged project copy")
    worktree = worktree_root / repo_slug / "retired-worker"
    worktree_file = worktree / relative
    assert not worktree.exists()

    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **_kwargs: [{
        "status": "archived",
        "scope": str(scope),
        "worktree_path": str(worktree),
    }])

    response = await system.get_file_raw(
        str(worktree_file), _raw_file_request(), download=True,
    )

    assert isinstance(response, FileResponse)
    assert Path(response.path) == main_file
    assert response.headers["content-disposition"].endswith('filename="request.docx"')


@pytest.mark.asyncio
async def test_raw_file_does_not_fallback_while_archived_worktree_still_exists(
    tmp_path, monkeypatch,
):
    from starlette.responses import JSONResponse

    from app.routes import system

    scope = tmp_path / "project"
    scope.mkdir()
    (scope / ".git").mkdir()
    repo_slug = system._slugify(str(scope.resolve()))
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setattr(system, "WORKTREE_ROOT", worktree_root)
    worktree = worktree_root / repo_slug / "retired-worker"
    worktree.mkdir(parents=True)
    relative = Path(".orchestra/tasks/V-817/request.docx")
    main_file = scope / relative
    main_file.parent.mkdir(parents=True)
    main_file.write_bytes(b"main copy must not shadow an existing worktree")
    missing_worktree_file = worktree / relative

    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **_kwargs: [{
        "status": "archived",
        "scope": str(scope),
        "worktree_path": str(worktree),
    }])

    response = await system.get_file_raw(str(missing_worktree_file), _raw_file_request())

    assert isinstance(response, JSONResponse)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_raw_file_does_not_fallback_between_different_repository_scopes(
    tmp_path, monkeypatch,
):
    from starlette.responses import JSONResponse

    from app.routes import system

    scope = tmp_path / "project"
    scope.mkdir()
    (scope / ".git").mkdir()
    worktree_root = tmp_path / "worktrees"
    monkeypatch.setattr(system, "WORKTREE_ROOT", worktree_root)
    worktree = worktree_root / "other-repository" / "retired-worker"
    relative = Path(".orchestra/tasks/V-817/request.docx")
    main_file = scope / relative
    main_file.parent.mkdir(parents=True)
    main_file.write_bytes(b"must not serve a different repository's file")
    missing_worktree_file = worktree / relative

    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **_kwargs: [{
        "status": "archived",
        "scope": str(scope),
        "worktree_path": str(worktree),
    }])

    response = await system.get_file_raw(str(missing_worktree_file), _raw_file_request())

    assert isinstance(response, JSONResponse)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_raw_file_still_denies_paths_outside_allowed_roots(tmp_path, monkeypatch):
    from starlette.responses import JSONResponse

    from app.routes import system

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    outside_path = outside / "missing.docx"
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(allowed)])
    monkeypatch.setattr(
        system, "get_all_sessions",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("fallback must not run")),
    )

    response = await system.get_file_raw(str(outside_path), _raw_file_request(), download=True)

    assert isinstance(response, JSONResponse)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_raw_missing_download_returns_human_readable_page(tmp_path, monkeypatch):
    from starlette.responses import HTMLResponse

    from app.routes import system

    missing = tmp_path / "gone.docx"
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(system, "get_all_sessions", lambda **_kwargs: [])

    response = await system.get_file_raw(str(missing), _raw_file_request(), download=True)

    assert isinstance(response, HTMLResponse)
    assert response.status_code == 404
    assert b"File unavailable" in response.body
    assert b"gone.docx was not found" in response.body


@pytest.mark.asyncio
async def test_raw_image_preview_is_bounded_webp_and_original_stays_untouched(
    tmp_path,
    monkeypatch,
):
    from io import BytesIO

    from PIL import Image
    from starlette.responses import FileResponse

    from app.routes import system

    target = tmp_path / "wedding.jpg"
    Image.new("RGB", (1200, 800), "#b45309").save(target, "JPEG", quality=96)
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])

    preview = await system.get_file_raw(str(target), _raw_file_request(), preview=320)
    with Image.open(BytesIO(preview.body)) as rendered:
        assert rendered.format == "WEBP"
        assert rendered.size == (320, 213)

    original = await system.get_file_raw(str(target), _raw_file_request())
    assert isinstance(original, FileResponse)
    assert Path(original.path) == target
    assert len(preview.body) < target.stat().st_size
    assert preview.headers["cache-control"] == "no-cache"
    unchanged = await system.get_file_raw(
        str(target), _raw_file_request({"If-None-Match": preview.headers["etag"]}), preview=320
    )
    assert unchanged.status_code == 304
    assert unchanged.body == b""

    Image.new("RGB", (1200, 800), "#047857").save(target, "JPEG", quality=96)
    replaced = await system.get_file_raw(
        str(target), _raw_file_request({"If-None-Match": preview.headers["etag"]}), preview=320
    )
    assert replaced.status_code == 200
    assert replaced.headers["etag"] != preview.headers["etag"]
    assert replaced.body != preview.body


def test_raw_video_supports_range_and_full_download(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routes import system

    target = tmp_path / "clip.mp4"
    content = bytes(range(256)) * 8
    target.write_bytes(content)
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    app = FastAPI()
    app.include_router(system.router)

    with TestClient(app) as client:
        ranged = client.get(
            "/api/files/raw", params={"path": str(target)}, headers={"Range": "bytes=10-19"}
        )
        full = client.get("/api/files/raw", params={"path": str(target)})
        cached = client.get(
            "/api/files/raw", params={"path": str(target)},
            headers={"If-None-Match": full.headers["etag"]},
        )
        cached_by_date = client.get(
            "/api/files/raw", params={"path": str(target)},
            headers={"If-Modified-Since": full.headers["last-modified"]},
        )
        target.write_bytes(b"rewritten media content")
        replaced = client.get(
            "/api/files/raw", params={"path": str(target)},
            headers={"If-None-Match": full.headers["etag"]},
        )

    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 10-19/{len(content)}"
    assert ranged.content == content[10:20]
    assert ranged.headers["accept-ranges"] == "bytes"
    assert full.status_code == 200
    assert full.content == content
    assert full.headers["cache-control"] == "no-cache"
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached_by_date.status_code == 304
    assert replaced.status_code == 200
    assert replaced.content == b"rewritten media content"
    assert replaced.headers["etag"] != full.headers["etag"]


def test_html_preview_uses_protected_raw_url_and_opaque_origin_sandbox(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    _route_frontend_sources(page)
    page.route(
        "**/api/files/raw*",
        lambda route: route.fulfill(status=200, content_type="text/html", body="<p>preview</p>"),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof openFilePreview === 'function'")
    page.evaluate("openFilePreview('/tmp/harness.html')")

    iframe = page.locator("#file-preview-content iframe")
    expect(iframe).to_have_count(1)
    assert set((iframe.get_attribute("sandbox") or "").split()) == {"allow-scripts"}
    open_link = page.locator("#file-preview-open")
    assert open_link.get_attribute("target") == "_blank"
    raw_url = urlsplit(open_link.get_attribute("href") or "")
    assert raw_url.path == "/api/files/raw"
    assert parse_qs(raw_url.query)["path"] == ["/tmp/harness.html"]
    page.close()


def _dashboard_base() -> str:
    if not _DASHBOARD_ORIGIN:
        pytest.fail("dashboard fixture did not start — dashboard_browser is required")
    return _DASHBOARD_ORIGIN


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _dashboard_output_tail(proc: subprocess.Popen) -> str:
    if proc.stdout is None:
        return "<stdout unavailable>"
    try:
        proc.stdout.seek(0, os.SEEK_END)
        proc.stdout.seek(max(0, proc.stdout.tell() - 4000))
        output = proc.stdout.read() or b""
    except (BlockingIOError, OSError, ValueError) as exc:
        return f"<stdout unreadable: {type(exc).__name__}: {exc}>"
    return output.decode("utf-8", "replace")[-4000:] or "<empty>"


def _seed_dashboard_db(db_path: Path) -> None:
    """One orchestrator + the notify probe so selectAgent/waiters have a name."""
    from app import db as dbmod
    from app.db import init_db, save_session

    init_db(db_path)
    with dbmod._conn(db_path) as connection:
        now = datetime.now(timezone.utc).isoformat()
        save_session({
            "id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope",
            "cwd": "/tmp/fe-scope", "model": "claude-opus-5[1m]",
            "system_prompt": "", "status": "idle", "session_id": None,
            "cost_usd": 0.0, "worktree_path": None, "branch": None,
            "is_orchestrator": True, "color": "", "created_at": now,
            "finished_at": None, "role": "orchestrator",
        }, _connection=connection)
        save_session({
            "id": "fe-notify-id", "name": "notify-268-probe",
            "scope": "/tmp/fe-scope", "cwd": "/tmp/fe-scope",
            "model": "claude-sonnet-5[1m]", "system_prompt": "",
            "status": "idle", "session_id": None, "cost_usd": 0.0,
            "worktree_path": None, "branch": None,
            "is_orchestrator": False, "color": "", "created_at": now,
            "finished_at": None, "role": "worker",
            "parent_id": "fe-orch-id", "parent_name": "fe-orch",
        }, _connection=connection)


def _start_dashboard_server(db_path: Path) -> tuple[subprocess.Popen, str]:
    # Match a clean CI runner even when pytest is started from an operator shell.
    # Keep provider homes, CLI tools, credentials and systemd sockets out of uvicorn.
    home = db_path.parent / "home"
    home.mkdir(exist_ok=True)
    env = {
        key: os.environ[key]
        for key in (
            "INTERNAL_TOKEN", "PYTEST_CURRENT_TEST", "ORCHESTRA_PROJECT_CATALOG",
            "ORCHESTRA_PROJECT_CATALOG_ROOT", "ORCHESTRA_RUNNER_SOCKET",
            "ORCHESTRA_ACP_MUX_SOCKET", "ORCHESTRA_HUB_PROJECTS_FILE",
            "ORCHESTRA_CLAUDE_PROFILES_FILE", "ORCHESTRA_PROVIDER_ACCOUNTS_FILE",
        )
        if key in os.environ
    }
    env.update({
        "HOME": str(home),
        "PATH": os.defpath,
        "ORCHESTRA_ACP_OFFLINE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "ORCHESTRA_DB_PATH": str(db_path),
        "ORCHESTRA_TASK_REPOSITORY": str(db_path.parent / "tasks"),
        "ALLOWED_ROOTS": str(db_path.parent.parent),
    })
    port = _free_port()
    root = Path(__file__).resolve().parent.parent
    # A pipe fills across tests and blocks the server event loop on logging.
    output = tempfile.TemporaryFile(dir=db_path.parent)
    try:
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", str(port),
                "--log-level", "warning",
            ],
            cwd=str(root),
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        output.close()
        raise
    proc.stdout = output
    origin = f"http://127.0.0.1:{port}"
    started = time.monotonic()
    deadline = started + _DASHBOARD_START_TIMEOUT_S
    last = "no attempt"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = _dashboard_output_tail(proc)
            if proc.stdout is not None:
                proc.stdout.close()
            raise RuntimeError(
                f"dashboard fixture exited {proc.returncode}; "
                f"output tail:\n{output}"
            )
        try:
            with urllib.request.urlopen(origin, timeout=1) as response:
                if response.status == 200:
                    return proc, origin
                last = f"HTTP {response.status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.1)
    proc.kill()
    reap_error = ""
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired as retry_exc:
            reap_error = f"; reap={type(retry_exc).__name__}: {retry_exc}"
    elapsed = time.monotonic() - started
    output = _dashboard_output_tail(proc)
    if proc.stdout is not None:
        proc.stdout.close()
    raise RuntimeError(
        f"dashboard fixture did not return HTTP 200 at {origin} after "
        f"{elapsed:.1f}s; returncode={proc.poll()}; last probe={last}{reap_error}; "
        f"output tail:\n{output}"
    )


def _stop_dashboard_server(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()


def _goto_dashboard(page: Page, language: str = "en"):
    """Open the fixture dashboard. Missing HTML is a failure, not a skip (#242)."""
    origin = _dashboard_base()
    page.set_default_timeout(10000)
    page.add_init_script(f"window.__ORCH_LANG__ = {json.dumps(language)};")
    try:
        resp = page.goto(origin, wait_until="domcontentloaded")
    except Exception as exc:
        pytest.fail(
            f"dashboard at {origin} unreachable ({type(exc).__name__}: {exc})"
        )
    if resp is None or resp.status != 200:
        status = "no response" if resp is None else f"HTTP {resp.status}"
        pytest.fail(f"dashboard at {origin} returned {status}")
    if page.locator("#agent-list").count() == 0:
        pytest.fail(f"dashboard at {origin} has no #agent-list")
    return resp


def _goto_dashboard_or_skip(page: Page):
    """Open a dashboard in the shared fixture mode or fallback to external URL."""
    if _DASHBOARD_ORIGIN:
        return _goto_dashboard(page)

    base = os.environ.get("ORCHESTRA_TEST_BASE", "http://127.0.0.1:8888")
    _pin_english(page)
    try:
        resp = page.goto(base, wait_until="domcontentloaded")
    except Exception as exc:
        pytest.fail(
            f"dashboard on {base} unavailable ({type(exc).__name__}: {exc})"
        )
    if resp is None or resp.status != 200:
        status = "no response" if resp is None else f"HTTP {resp.status}"
        pytest.fail(f"dashboard on {base} returned {status}")
    if page.locator("#agent-list").count() == 0:
        if page.locator('input[name="password"]').count() == 0:
            pytest.fail(
                f"{base} did not render #agent-list and no login form present"
            )
        user = os.environ.get("DASHBOARD_USER")
        password = os.environ.get("DASHBOARD_PASSWORD")
        if not user or not password:
            pytest.fail(
                f"{base} requires dashboard auth but DASHBOARD_USER/PASSWORD not set"
            )
        page.fill('input[name="username"]', user)
        page.fill('input[name="password"]', password)
        page.click('button[type="submit"]')
        page.wait_for_selector("#agent-list", timeout=20000)
    return resp


@pytest.fixture(scope="module")
def dashboard_browser(tmp_path_factory):
    db_path = tmp_path_factory.mktemp("fe-dash") / "orchestra.db"
    _seed_dashboard_db(db_path)
    proc, origin = _start_dashboard_server(db_path)
    global _DASHBOARD_ORIGIN
    _DASHBOARD_ORIGIN = origin
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:
                pytest.fail(
                    f"chromium unavailable ({type(exc).__name__}: {exc}); "
                    "install: playwright install --with-deps chromium"
                )
            yield browser
            browser.close()
    finally:
        _DASHBOARD_ORIGIN = ""
        _stop_dashboard_server(proc)


@pytest.fixture(scope="module")
def dashboard_page(dashboard_browser: Browser):
    page = dashboard_browser.new_page()
    _goto_dashboard(page)
    expect(page.locator("#agent-list")).to_be_visible()
    yield page
    page.close()


@pytest.fixture(autouse=True)
def _close_test_dashboard_contexts(request):
    if "dashboard_browser" not in request.fixturenames:
        yield
        return
    browser = request.getfixturevalue("dashboard_browser")
    # The authenticated i18n fixture returns (browser, origin) and closes its own contexts.
    if not isinstance(browser, Browser):
        yield
        return
    existing = set(browser.contexts)
    yield
    for context in browser.contexts:
        if context not in existing:
            context.close()


def _repo_scope():
    """Scope сервера — путь РЕПОЗИТОРИЯ, а не рабочей копии: из worktree они разные."""
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=Path(__file__).parent, capture_output=True, text=True, check=True,
    ).stdout.strip()
    return str(Path(common).parent)


@pytest.mark.browser
@pytest.mark.parametrize("target_model, reason", [
    ("claude-sonnet-5-6[1m]", None),
    ("hub-gpt-6.1-sol", None),
    ("hub-claude-sonnet-5-6", "Creative scene direction"),
])
def test_model_picker_preserves_same_runtime_dialog_and_surfaces_transfer_result(
    browser: Browser, target_model, reason,
):
    scripts = Path(__file__).parent.parent / "app/static/js"
    page = browser.new_page()
    try:
        page.route("**/*", lambda route: route.abort())
        _set_harness_document(page, "<button id='anchor'>Models</button><span id='ai-model'></span>")
        _load_i18n(page)
        for script in ("theme.js", "utils.js", "app.js"):
            page.add_script_tag(path=str(scripts / script))
        page.evaluate("""({model, reason}) => {
            _MODELS = [{id: model, label: 'Target model'}];
            currentScope = 'picker-test-scope';
            _ensureModels = async () => {};
            window.reasonPrompts = 0;
            window.prompt = () => {
                window.reasonPrompts++;
                if (reason === null) throw new Error('Unexpected reason prompt');
                return reason;
            };
            window.alerts = 0;
            window.alert = () => { window.alerts++; };
            window.requests = [];
            window.transfers = [];
            window.addChatEntry = (type, text) => window.transfers.push({type, text});
            window.api = async (url, options) => {
                window.requests.push({url, method: options.method, body: JSON.parse(options.body)});
                return {history_transfer: {mode: 'native_in_place'}};
            };
            window.sessionReloads = 0;
            window.loadSessions = () => { window.sessionReloads++; };
        }""", {"model": target_model, "reason": reason})
        page.evaluate("_showModelPicker('picker-worker', 'claude-opus-5-5', $('#anchor'))")
        page.locator("#model-picker-dd button.model-picker-row").click(timeout=5000)
        assert page.evaluate("window.reasonPrompts") == 0
        if target_model == "hub-gpt-6.1-sol":
            assert page.evaluate("window.requests") == []
            assert page.evaluate("window.alerts") == 1
            assert page.evaluate("window.transfers") == []
            assert page.evaluate("window.sessionReloads") == 0
            assert page.locator("#ai-model").inner_text() == ""
            assert page.locator("#model-picker-dd").count() == 0
            return
        expected_body = {"model": target_model, "scope": "picker-test-scope"}
        assert page.evaluate("window.requests") == [{
            "url": "/api/sessions/picker-worker/change-model",
            "method": "POST",
            "body": expected_body,
        }]
        assert page.evaluate("window.alerts") == 0
        assert page.evaluate("window.transfers.map(entry => entry.type)") == ["status"]
        assert page.locator("#ai-model").inner_text() == target_model
        assert page.evaluate("window.sessionReloads") == 1
        assert page.locator("#model-picker-dd").count() == 0
    finally:
        page.close()


def test_dashboard_loads(dashboard_page: Page):
    expect(dashboard_page).to_have_title("🎼 Orchestra")


def test_sidebar_agents_visible(dashboard_page: Page):
    agent_list = dashboard_page.locator("#agent-list")
    expect(agent_list).to_be_visible()


def test_tg_topic_context_menu_persists_through_frontend_api(dashboard_browser: Browser):
    page = dashboard_browser.new_page()
    try:
        _route_frontend_sources(page)
        _goto_dashboard(page)
        page.wait_for_function("() => typeof _showAgentContextMenu === 'function'")
        page.evaluate("currentScope = '/tmp/fe-scope'")

        for enabled, label in ((True, "OFF → ON"), (False, "ON → OFF")):
            page.evaluate("""enabled => _showAgentContextMenu(
                {clientX: 20, clientY: 20},
                {name: 'notify-268-probe', tg_topic: enabled},
            )""", not enabled)
            with page.expect_response(lambda response: (
                response.request.method == "POST"
                and response.url.endswith("/api/sessions/notify-268-probe/tg_topic")
            )) as response_info:
                page.get_by_text(f"📌 TG Topic: {label}", exact=True).click()

            response = response_info.value
            assert response.status == 200
            assert response.json()["tg_topic"] is enabled

            reloaded = page.request.get(
                f"{_dashboard_base()}/api/sessions?scope=%2Ftmp%2Ffe-scope"
            )
            assert reloaded.status == 200
            worker = next(
                session for session in reloaded.json()
                if session["name"] == "notify-268-probe"
            )
            assert bool(worker["tg_topic"]) is enabled
    finally:
        page.close()


def test_tg_topic_frontend_and_route_share_the_persistent_api_contract():
    import ast

    root = Path(__file__).resolve().parent.parent
    frontend = (root / "app/static/js/app.js").read_text()
    start = frontend.index("function _showAgentContextMenu")
    end = frontend.index("\nconst FILE_ICONS", start)
    menu_function = frontend[start:end]
    node = shutil.which("node")
    assert node, "Node.js is required to exercise the dashboard TG topic action"
    script = r"""
global.window = {innerWidth: 1000, innerHeight: 800};
let currentScope = '/test/scope';
let _agentCtxMenu = null;
let request = null;
let refreshCount = 0;
const element = () => ({
    style: {}, children: [],
    addEventListener(name, fn) { this['on_' + name] = fn; },
    appendChild(child) { this.children.push(child); },
    getBoundingClientRect() { return {right: 10, bottom: 10, width: 10, height: 10}; },
    remove() {},
});
global.document = {
    createElement: element,
    addEventListener() {},
    body: {appendChild(menu) { global.menu = menu; }},
};
global.api = async (url, opts) => { request = {url, opts}; return {}; };
global.refreshSessions = async () => { refreshCount += 1; };
""" + menu_function + r"""
(async () => {
    _showAgentContextMenu({clientX: 0, clientY: 0}, {name: 'worker', tg_topic: false});
    menu.children[0].on_click({stopPropagation() {}});
    await new Promise(resolve => setTimeout(resolve, 0));
    console.log(JSON.stringify({
        url: request.url,
        method: request.opts.method,
        body: request.opts.body ? JSON.parse(request.opts.body) : null,
        refreshCount,
    }));
})();
"""
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, timeout=10, check=True,
    )
    frontend_request = json.loads(result.stdout)
    frontend_ok = frontend_request == {
        "url": "/api/sessions/worker/tg_topic",
        "method": "POST",
        "body": {"scope": "/test/scope", "enabled": True},
        "refreshCount": 1,
    }

    routes = ast.parse((root / "app/routes/sessions.py").read_text())
    declared = set()
    for node in ast.walk(routes):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            target = decorator.func
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "router"
                and target.attr in {"post", "patch"}
                and decorator.args
                and isinstance(decorator.args[0], ast.Constant)
            ):
                declared.add((target.attr, decorator.args[0].value))

    route_ok = (
        ("post", "/api/sessions/{name}/tg_topic") in declared
        and ("patch", "/api/sessions/{name}/tg-topic") not in declared
    )
    assert frontend_ok and route_ok, (
        f"frontend request={frontend_request}; route contract valid={route_ok}"
    )


def test_live_stream_status_updates_selected_agent_badge(dashboard_page: Page):
    dashboard_page.wait_for_function("() => typeof _applyLiveAgentStatus === 'function'")
    dashboard_page.wait_for_selector('.agent-item[data-agent-name="notify-268-probe"]')
    dashboard_page.evaluate("""() => {
        window.__savedRenderAgentList403 = renderAgentList;
        renderAgentList = () => {};
    }""")
    try:
        dashboard_page.evaluate(
            """() => _applyLiveAgentStatus('notify-268-probe', 'running')"""
        )
        # Exercise the real refresh source while its list renderer is isolated;
        # otherwise a concurrent refresh can replace the live badge mid-assertion.
        dashboard_page.evaluate("""async () => {
            await refreshSessions();
        }""")

        item = dashboard_page.locator(
            '.agent-item[data-agent-name="notify-268-probe"]'
        )
        expect(item.locator('.agent-status')).to_have_text("running")
        expect(item.locator('.agent-status svg[data-status-icon="running"]')).to_have_count(1)
        wakes = dashboard_page.evaluate("""() => {
            const seen = [];
            window._pollWake = key => seen.push(key);
            _streamStatusRefreshAt = 0;
            _wakeStatusRefreshFromStream();
            _wakeStatusRefreshFromStream();
            return seen;
        }""")
        assert wakes == ["sessions"]
    finally:
        dashboard_page.evaluate("""() => {
            renderAgentList = window.__savedRenderAgentList403;
            delete window.__savedRenderAgentList403;
        }""")


def test_chat_input_exists(dashboard_page: Page):
    chat_input = dashboard_page.locator("#chat-input")
    expect(chat_input).to_be_visible()
    expect(chat_input).to_be_enabled()


def test_internal_telemetry_status_is_not_rendered_in_chat(
    dashboard_browser: Browser,
):
    """SSE status classification reaches the real addChatEntry wiring."""
    source = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
    page = dashboard_browser.new_page()
    page.route(
        "**/static/js/chat.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=source,
        ),
    )
    _goto_dashboard(page)
    try:
        rendered = page.evaluate("""() => {
            const chat = document.querySelector('#chat');
            chat.replaceChildren();
            const raw = 'RATE_LIMIT_RAW {"utilization":0.32}';
            addChatEntry('status', raw, null, null, {
                type: 'status', status_hidden: true,
            });
            return {raw, text: chat.textContent};
        }""")
    finally:
        page.close()

    assert rendered["raw"] not in rendered["text"]


def test_send_button_exists(dashboard_page: Page):
    send_btn = dashboard_page.locator("#send-btn")
    expect(send_btn).to_be_visible()
    expect(send_btn).to_have_text("Send")


def test_usage_bar_visible(dashboard_page: Page):
    usage_bar = dashboard_page.locator("#usage-bar")
    expect(usage_bar).to_be_attached()


def test_stream_updates_preserve_chat_selection(dashboard_browser: Browser):
    source = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
    stream_code = source.split("let streamBubble = null;", 1)[1].split(
        "function _renderJsonGrid", 1,
    )[0]
    live_source = (Path(__file__).parent.parent / "app/static/js/live-activity.js").read_text()
    pacer_code = "class LivePacer" + live_source.split("class LivePacer", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    page = dashboard_browser.new_page()
    page.set_content(
        '<div id="chat"><div id="stream"><p>Streaming text to copy</p>'
        '<span class="typing-cursor">▍</span></div></div>'
    )
    page.add_script_tag(
        content=f"""
            const $ = selector => document.querySelector(selector);
            const DOMPurify = {{sanitize: value => value}};
            const marked = {{parse: value => `<p>${{value}}</p>`}};
            function addCopyBtn() {{}}
            function addTimestamp() {{}}
            function _chatAtBottom() {{ return true; }}
            function _markChatHasNewBelow() {{}}
            {pacer_code}
            let streamBubble = null;
            {stream_code}
        """
    )

    page.evaluate(
        """() => {
            streamBubble = document.querySelector('#stream');
            streamContent = 'Streaming text to copy';
            streamPending = ' plus update';
        }"""
    )
    page.locator("#stream p").dblclick(position={"x": 25, "y": 8})
    selected = page.evaluate("() => window.getSelection().toString()")
    assert selected

    before = page.evaluate(
        """() => {
            const selection = window.getSelection();
            _streamRenderTick();
            return {
                selectedAfterUpdate: selection.toString(),
                pending: streamPending,
            };
        }"""
    )

    assert before == {
        "selectedAfterUpdate": selected,
        "pending": " plus update",
    }

    page.evaluate(
        """() => {
            window.getSelection().removeAllRanges();
            document.dispatchEvent(new Event('selectionchange'));
        }"""
    )
    page.wait_for_function("() => streamPending === ''")
    expect(page.locator("#stream")).to_contain_text("plus update")

    deferred = page.evaluate(
        """() => {
            const chat = document.querySelector('#chat');
            chat.innerHTML = '<div id="stream"><p>Final text to copy</p></div>';
            streamBubble = document.querySelector('#stream');
            streamContent = 'Final text to copy';
            streamPending = ' plus buffered';
            const node = streamBubble.querySelector('p').firstChild;
            const range = document.createRange();
            range.setStart(node, 0);
            range.setEnd(node, 10);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            _completeStreamBubble('', '2026-07-30T00:00:00Z');
            return {
                selected: selection.toString(),
                deferred: _streamDeferredFinal !== null,
                bubbleStillLive: streamBubble !== null,
            };
        }"""
    )

    assert deferred == {
        "selected": "Final text",
        "deferred": True,
        "bubbleStillLive": True,
    }
    page.evaluate(
        """() => {
            window.getSelection().removeAllRanges();
            document.dispatchEvent(new Event('selectionchange'));
        }"""
    )
    page.wait_for_function("() => streamBubble === null")
    expect(page.locator("#chat")).to_contain_text("Final text to copy plus buffered")
    page.close()


def test_model_xml_is_displayed_without_execution_verdict(dashboard_browser: Browser):
    browser = dashboard_browser
    root = Path(__file__).parent.parent / "app/static"
    source = (root / "js/chat.js").read_text()
    page = browser.new_page()
    _set_harness_document(page, '<div id="message"></div><div id="stream" class="streaming"></div>')
    _load_i18n(page)
    for script in ("theme.js", "utils.js", "live-activity.js", "chat.js", "app.js"):
        page.add_script_tag(path=str(root / "js" / script))
    page.evaluate("streamBubble = document.querySelector('#stream')")
    text = '<function_calls><invoke name="Bash"><parameter name="cmd">pwd</parameter></invoke>'
    for content in (text, [{'type': 'text', 'text': text}]):
        page.evaluate("""content => {
            document.querySelector('#message').innerHTML = _renderTranscriptMsg({
                type: 'assistant', content,
            });
        }""", content)
        expect(page.locator('#message')).to_contain_text(text)
        expect(page.locator('.unexecuted-tool-call-warning')).to_have_count(0)
    page.evaluate("text => _finalizeStreamBubble('```xml\\n' + text + '\\n```', '')", text)
    expect(page.locator('#stream')).to_contain_text('pwd')
    expect(page.locator('.unexecuted-tool-call-warning')).to_have_count(0)
    assert '_markUnexecutedToolCall' not in source
    page.close()


_PINNED_ORCH_TAB = "task197-pinned-orch"


def test_header_has_orch_tabs(dashboard_browser: Browser):
    """Вкладки шапки рисуются из /api/orchestrators, не из шаблона.

    Пустой ``#orch-tabs`` — flex без padding, bounding box 0×0, и Playwright
    считает его невидимым. ``to_be_visible()`` на контейнере поэтому зеленеет
    только когда живой сервер уже успел прислать оркестраторов — в полном
    прогоне тот же запрос тормозит или падает в пустой ``catch {}``, и тест
    краснеет (#185, #187, #197). Пиним ответ: живая БД больше не участвует.
    """
    page = dashboard_browser.new_page()
    pinned = [{
        "id": "sess-task197",
        "name": _PINNED_ORCH_TAB,
        "scope": "/tmp/task197-pinned",
        "status": "idle",
        "any_running": False,
        "any_waiting": False,
    }]

    def orch_list(route):
        url = route.request.url.split("?", 1)[0].rstrip("/")
        if route.request.method == "GET" and url.endswith("/api/orchestrators"):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(pinned),
            )
            return
        route.fallback()

    page.route(re.compile(r"/api/orchestrators(?:\?|$)"), orch_list)
    try:
        _goto_dashboard(page)
        tab = page.locator(f'#orch-tabs .orch-tab[data-orch-name="{_PINNED_ORCH_TAB}"]')
        expect(tab).to_be_visible()
        expect(tab).to_contain_text(_PINNED_ORCH_TAB)
    finally:
        page.close()


def test_hidden_orchestrator_menu_shares_tab_status_builder():
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()

    def function_source(name):
        start = source.index(f"function {name}(")
        end = source.index("\n}", start) + 2
        return source[start:end]

    painter = function_source("_paintStatusDot")
    tabs = function_source("renderOrchTabs")
    hidden = function_source("_renderHiddenTabsDropdown")
    live_update = function_source("updateOrchTabDots")

    assert "_orchState(o)" in painter
    assert "_paintStatusDot(dot, o)" in tabs
    assert "_paintStatusDot(status, o)" in hidden
    assert "_updateHiddenBtn()" in live_update


def test_orchestrator_tabs_and_hidden_list_show_status_without_cache_warmth(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    try:
        _goto_dashboard(page)
        result = page.evaluate("""() => {
            const turn = minutesAgo => new Date(Date.now() - minutesAgo * 60_000).toISOString();
            const rows = [
                {name: 'running-orchestrator', status: 'running', model: 'agy-sonnet',
                 cache_ttl_seconds: 3300, cache_ttl_approximate: true, last_turn_ts: turn(1)},
                {name: 'waiting-orchestrator', status: 'idle', any_waiting: true, model: 'codex',
                 cache_ttl_seconds: 0, cache_persistent: true, last_turn_ts: turn(120)},
                {name: 'idle-orchestrator', status: 'idle', model: 'sonnet',
                 cache_ttl_seconds: 3600, last_turn_ts: turn(90)},
            ].map((row, index) => ({id: `hidden-${index}`, scope: `/hidden/${index}`, ...row}));
            const readStatus = (item) => {
                const dot = item.querySelector('.tab-dot');
                return {
                    status: dot.dataset.status,
                    svgIcon: dot.querySelector('svg')?.dataset.statusIcon || '',
                    text: item.textContent,
                    hasCacheTag: Boolean(item.querySelector(
                        '.cache-pill, [data-tier], [data-cache-expires], [title*="cache" i]'
                    )),
                };
            };

            orchData = rows;
            _setHiddenTabs(new Set());
            renderOrchTabs(orchData);
            const pinned = rows.map(({name}) => {
                const tab = document.querySelector(`#orch-tabs [data-orch-name="${name}"]`);
                return {...readStatus(tab), model: tab.querySelector('.orch-tab-model').title};
            });

            _setHiddenTabs(new Set(rows.map(row => row.name)));
            renderOrchTabs(orchData);
            document.querySelector('#hidden-tabs-btn').click();
            const hidden = name => readStatus(document.querySelector(
                `#hidden-tabs-dropdown [data-orch-name="${name}"]`
            ));
            const before = rows.map(({name}) => hidden(name));

            const waiting = rows[1];
            waiting.any_waiting = false;
            waiting.status = 'running';
            waiting.any_running = true;
            updateOrchTabDots();
            return {pinned, before, afterLiveUpdate: hidden(waiting.name)};
        }""")
    finally:
        page.close()

    for pinned, hidden, state in zip(result["pinned"], result["before"], ("running", "waiting", "idle"), strict=True):
        assert pinned["status"] == pinned["svgIcon"] == state
        assert pinned["model"]
        assert pinned["text"] == state
        assert hidden["status"] == hidden["svgIcon"] == state
        assert hidden["text"] == f"👁{state}"
        assert not pinned["hasCacheTag"] and not hidden["hasCacheTag"]
    assert result["afterLiveUpdate"] == {
        "status": "running", "svgIcon": "running", "text": "👁waiting", "hasCacheTag": False,
    }


def test_unread_dot_survives_orchestrator_list_poll(dashboard_browser: Browser):
    """V-863 / V-1402: the 60 s list poll replaces orchData; unread state appears and clears with zero red dots."""
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()

    def function_source(name):
        marker = f"function {name}"
        return marker + source.split(marker, 1)[1].split("\n}\n", 1)[0] + "\n}"

    page = dashboard_browser.new_page()
    page.set_content("<div id='tab'></div>")
    page.add_script_tag(content="\n".join([
        "const _unreadTabs = new Set(); let orchData = []; let currentScope = '/mine';",
        "let selectedAgent = null; const $ = s => document.querySelector(s);",
        function_source("_orchestratorTurnFinished"),
        function_source("_markUnreadTurns"),
        function_source("_syncUnreadDot"),
        # the real _renderOrchestrators minus DOM picker work: only the compare-then-replace order matters
        "function _poll(list) { const fresh = list.filter(o => !o.parent_name);"
        " _markUnreadTurns(orchData, fresh); orchData = fresh; }",
    ]))
    result = page.evaluate("""() => {
        const o = (scope, status, ts) => ({name: scope.slice(1), scope, status, last_turn_ts: ts});
        const tab = document.getElementById('tab');
        const unreadFlag = scope => {
            _syncUnreadDot(tab, scope);
            return {
                unread: tab.classList.contains('is-unread') && tab.dataset.unread === '1' ? 1 : 0,
                redDots: tab.querySelectorAll('.tab-unread').length,
            };
        };
        _poll([o('/mine', 'idle', 't0'), o('/other', 'running', 't0'), o('/quick', 'idle', 't0')]);
        const quiet = unreadFlag('/other');
        _poll([o('/mine', 'idle', 't1'), o('/other', 'idle', 't1'), o('/quick', 'idle', 't1')]);
        const finishedOther = _unreadTabs.has('/other');
        const shortTurn = _unreadTabs.has('/quick');
        const ownTab = _unreadTabs.has('/mine');
        const shown = unreadFlag('/other');
        _unreadTabs.delete('/other');
        return {quiet, finishedOther, shortTurn, ownTab, shown, cleared: unreadFlag('/other')};
    }""")
    page.close()
    assert result == {
        "quiet": {"unread": 0, "redDots": 0},
        "finishedOther": True,
        "shortTurn": True,
        "ownTab": False,
        "shown": {"unread": 1, "redDots": 0},
        "cleared": {"unread": 0, "redDots": 0},
    }


def test_orchestrator_unread_tracks_own_turn_only(dashboard_browser: Browser):
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    def function_source(name):
        marker = f"function {name}"
        return marker + source.split(marker, 1)[1].split("\n}\n", 1)[0] + "\n}"

    page = dashboard_browser.new_page()
    page.set_content("<div id='tab'></div>")
    page.add_script_tag(content="\n".join([
        "const _unreadTabs = new Set();",
        function_source("_orchestratorTurnFinished"),
        function_source("_syncUnreadDot"),
    ]))

    result = page.evaluate("""() => {
        const workerFinished = _orchestratorTurnFinished(
            {status: 'idle', any_running: true},
            {status: 'idle', any_running: false},
        );
        const orchestratorFinished = _orchestratorTurnFinished(
            {status: 'running', any_running: true},
            {status: 'idle', any_running: true},
        );
        const tab = document.getElementById('tab');
        _syncUnreadDot(tab, '/foreign');
        const before = tab.classList.contains('is-unread') ? 1 : 0;
        _unreadTabs.add('/foreign');
        _syncUnreadDot(tab, '/foreign');
        _syncUnreadDot(tab, '/foreign');
        const afterAdd = tab.classList.contains('is-unread') ? 1 : 0;
        const redDots = tab.querySelectorAll('.tab-unread').length;
        _unreadTabs.delete('/foreign');
        _syncUnreadDot(tab, '/foreign');
        const afterDelete = tab.classList.contains('is-unread') ? 1 : 0;
        return {workerFinished, orchestratorFinished, before, afterAdd, afterDelete, redDots};
    }""")
    page.close()

    assert result == {
        "workerFinished": False,
        "orchestratorFinished": True,
        "before": 0,
        "afterAdd": 1,
        "afterDelete": 0,
        "redDots": 0,
    }


def test_json_preview_keeps_long_numbers_verbatim(dashboard_browser: Browser):
    """#136: просмотр .json не должен округлять целые больше 2^53."""
    utils = (Path(__file__).parent.parent / "app/static/js/utils.js").read_text()
    pretty = "function _prettyJsonText" + utils.split(
        "function _prettyJsonText", 1,
    )[1].split("\nmarked.setOptions", 1)[0]
    app = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    # просмотрщик обязан звать форматтер текста, а не пересобирать разобранный объект
    assert "pretty = _prettyJsonText(raw)" in app
    assert "JSON.stringify(JSON.parse(raw)" not in app

    raw = '{"id": 1917704623170653147, "a": [1.0, {}, []], "s": "\\"x\\""}'
    page = dashboard_browser.new_page()
    page.set_content("<div></div>")
    page.add_script_tag(content=pretty)
    shown = page.evaluate("raw => _prettyJsonText(raw)", raw)
    page.close()

    assert "1917704623170653147" in shown
    assert shown == (
        '{\n  "id": 1917704623170653147,\n  "a": [\n    1.0,\n    {},\n    []\n  ],'
        '\n  "s": "\\"x\\""\n}'
    )


def test_dropped_path_lands_at_caret_not_at_end(dashboard_browser: Browser):
    """#94: юзер печатал в середине — путь обязан встать туда, а не в конец."""
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    insert_code = "function _insertPathAtCaret" + source.split(
        "function _insertPathAtCaret", 1,
    )[1].split("\nasync function _handleChatDrop", 1)[0]

    page = dashboard_browser.new_page()
    page.set_content('<textarea id="chat-input"></textarea>')
    page.add_script_tag(content=f"""
        let pastedImages = [];
        function showImagePreview() {{}}
        {insert_code}
        window.insert = (text, start, end) => {{
            const i = document.querySelector('#chat-input');
            i.value = text; i.focus(); i.setSelectionRange(start, end ?? start);
            _insertPathAtCaret(i, '/tmp/pic.png', '/tmp/pic.png');
            return {{value: i.value, start: i.selectionStart, end: i.selectionEnd}};
        }};
    """)
    middle = page.evaluate("() => insert('посмотри сюда', 9)")
    selection = page.evaluate("() => insert('убери это слово', 6, 9)")
    empty = page.evaluate("() => insert('', 0)")
    tail = page.evaluate("() => insert('хвост', 5)")
    page.close()

    assert middle["value"] == "посмотри \n/tmp/pic.png\nсюда"
    # каретка сразу после пути — юзер дописывает ПОСЛЕ него, а не перед
    assert middle["start"] == middle["end"] == len("посмотри \n/tmp/pic.png")
    assert selection["value"] == "убери \n/tmp/pic.png\n слово"
    assert empty["value"] == "/tmp/pic.png "
    assert empty["start"] == empty["end"] == len("/tmp/pic.png ")
    assert tail["value"] == "хвост\n/tmp/pic.png "


def test_chat_drop_handles_files_tree_paths_and_upload_errors(
    dashboard_browser: Browser,
):
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    chat_source = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
    assert "function initChatDrop()" in source
    assert source.index("initChatDrop();") < source.index("loadOrchestrators();")
    assert "fileDropReady" not in source
    drop_code = "let _dropDragCounter = 0;" + source.split(
        "let _dropDragCounter = 0;", 1,
    )[1].split("function initTabContextMenu", 1)[0]
    # Срез содержит ВЫЗОВЫ _trackUpload/_uploadToChat, а их определения лежат
    # ниже по файлу — страница падала на "_trackUpload is not defined".
    # Берём настоящий блок загрузки, а не заглушки: заглушка спрятала бы
    # регрессию внутри него.
    upload_helpers = "const _pendingUploads = new Set();" + chat_source.split(
        "const _pendingUploads = new Set();", 1,
    )[1].split("const _COMPRESS_MIN_BYTES", 1)[0]
    # V-1470 moved the upload queue and retry classification above the helpers.
    queue = "const _OFFLINE_RETRY_BACKOFF_MS" + chat_source.split(
        "const _OFFLINE_RETRY_BACKOFF_MS", 1,
    )[1].split("function _isTransientSendError", 1)[0]
    drop_code = queue + upload_helpers + drop_code

    page = dashboard_browser.new_page()
    page.set_content("""
        <base href="http://orchestra.test/">
        <div id="input-shell">
            <div id="input-row">
                <textarea id="chat-input" placeholder="Message..."></textarea>
            </div>
        </div>
    """)
    _load_i18n(page)

    def upload(route):
        body = route.request.post_data or ""
        match = re.search(r'filename="([^"]+)"', body)
        name = match.group(1) if match else "unknown"
        if name == "blocked.py":
            route.fulfill(
                status=400,
                content_type="application/json",
                body='{"error":"file type .py not allowed"}',
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=f'{{"path":"/tmp/{name}","url":"/uploads/{name}"}}',
        )

    page.route("**/api/upload", upload)
    page.add_script_tag(content=f"""
        const $ = selector => document.querySelector(selector);
        const currentScope = '/test', selectedAgent = 'test-chat';
        let pastedImages = [];
        const previewPaths = [];
        function showImagePreview(url, path) {{ previewPaths.push({{url, path}}); }}
        {drop_code}
        initChatDrop();
        window.testDrop = async (names, path = '') => {{
            const input = $('#chat-input');
            input.value = '';
            const dt = new DataTransfer();
            for (const name of names) {{
                dt.items.add(new File([`body:${{name}}`], name, {{type: 'text/plain'}}));
            }}
            if (path) dt.setData('text/plain', path);
            input.dispatchEvent(new DragEvent(
                'dragenter',
                {{bubbles: true, cancelable: true, dataTransfer: dt}},
            ));
            const hinted = input.placeholder;
            const over = new DragEvent(
                'dragover',
                {{bubbles: true, cancelable: true, dataTransfer: dt}},
            );
            input.dispatchEvent(over);
            const drop = new DragEvent(
                'drop',
                {{bubbles: true, cancelable: true, dataTransfer: dt}},
            );
            input.dispatchEvent(drop);
            // Аплоады идут ПОСЛЕДОВАТЕЛЬНО, и фиксированные 100 мс под нагрузкой
            // не покрывали поздний — тест терял его путь (#105: 3 красных из 9 ещё
            // до #94). Ждём УСЛОВИЕ: каждый файл либо дал путь, либо назван в ошибке.
            // Дедлайн — только страховка от зависания, не мерка скорости.
            const settled = () => names.every(name =>
                input.value.includes(`/tmp/${{name}}`)
                || ($('#chat-drop-error')?.textContent || '').includes(name));
            const deadline = Date.now() + 10000;
            while (!settled() && Date.now() < deadline) {{
                await new Promise(resolve => setTimeout(resolve, 10));
            }}
            return {{
                value: input.value,
                hinted,
                overPrevented: over.defaultPrevented,
                dropPrevented: drop.defaultPrevented,
                error: document.querySelector('#chat-drop-error')?.textContent || '',
            }};
        }};
    """)

    outside = page.evaluate("""() => {
        const dt = new DataTransfer();
        dt.items.add(new File(['body'], 'outside.txt', {type: 'text/plain'}));
        document.body.dispatchEvent(new DragEvent(
            'dragenter',
            {bubbles: true, cancelable: true, dataTransfer: dt},
        ));
        const over = new DragEvent(
            'dragover',
            {bubbles: true, cancelable: true, dataTransfer: dt},
        );
        document.body.dispatchEvent(over);
        const drop = new DragEvent(
            'drop',
            {bubbles: true, cancelable: true, dataTransfer: dt},
        );
        document.body.dispatchEvent(drop);
        return {
            placeholder: document.querySelector('#chat-input').placeholder,
            overPrevented: over.defaultPrevented,
            dropPrevented: drop.defaultPrevented,
        };
    }""")
    single = page.evaluate("() => testDrop(['one.txt'])")
    multi = page.evaluate("() => testDrop(['first.txt', 'second.txt'])")
    tree = page.evaluate("() => testDrop([], '/project/from-tree.md')")
    partial_failure = page.evaluate(
        "() => testDrop(['ok.txt', 'blocked.py', 'tail.txt'])",
    )
    page.close()

    assert outside == {
        "placeholder": "Message...",
        "overPrevented": True,
        "dropPrevented": True,
    }
    assert single == {
        "value": "/tmp/one.txt ",
        "hinted": "📎 Drop files here",
        "overPrevented": True,
        "dropPrevented": True,
        "error": "",
    }
    assert multi["value"] == "/tmp/first.txt \n/tmp/second.txt "
    assert tree["value"] == "/project/from-tree.md "
    assert partial_failure["value"] == "/tmp/ok.txt \n/tmp/tail.txt "
    # Интент — юзеру названы ФАЙЛ и ПРИЧИНА. Дословная склейка не проверяется:
    # сообщение обросло классом исключения ("Error:"), что как раз соответствует
    # нашему правилу «показывать класс ошибки», и смысл не поменялся.
    assert "blocked.py" in partial_failure["error"]
    assert "file type .py not allowed" in partial_failure["error"]


def test_left_panel_has_tabs(dashboard_page: Page):
    files_tab = dashboard_page.locator('[data-left-tab="files"]')
    tasks_tab = dashboard_page.locator('[data-left-tab="tasks"]')
    jobs_tab = dashboard_page.locator('[data-left-tab="jobs"]')
    expect(files_tab).to_be_visible()
    expect(tasks_tab).to_be_visible()
    expect(jobs_tab).to_be_visible()


def test_agent_info_panel_exists(dashboard_page: Page):
    info = dashboard_page.locator("#agent-info")
    expect(info).to_be_visible()


def test_info_panel_shows_only_workers_with_checklists(dashboard_page: Page):
    dashboard_page.evaluate("""() => renderInfoPanel({
        session: {name: selectedAgent, is_orchestrator: true},
        children: [
            {name: 'worker-with-checklist', model: 'codex', status: 'running',
             checklist: {completed: 1, total: 2, current: 'Review patch',
               items: [{text: 'Inspect source', done: true}, {text: 'Review patch', current: true}]}},
            {name: 'worker-without-checklist', model: 'sonnet', status: 'running'},
        ],
    })""")
    panel = dashboard_page.locator("#info-panel")
    cards = panel.locator(".info-worker-card")
    expect(cards).to_have_count(1)
    assert "worker-with-checklist" in cards.first.inner_text()
    assert "worker-without-checklist" not in panel.inner_text()
    expect(panel.locator("details")).to_have_count(0)


def test_info_panel_displays_step_estimate_and_live_elapsed_time(dashboard_browser: Browser):
    dashboard_page = dashboard_browser.new_page()
    _goto_dashboard(dashboard_page)
    dashboard_page.wait_for_function("() => selectedAgent && currentScope", timeout=5000)
    payload = {
        "session": {"name": dashboard_page.evaluate("() => selectedAgent"), "is_orchestrator": True},
        "children": [{
            "name": "worker-estimates", "model": "codex", "status": "running",
            "checklist": {
                "completed": 1, "total": 2, "current": "Implement",
                "items": [
                    {"text": "Plan", "done": True, "estimate_minutes": 10, "actual_seconds": 120},
                    {"text": "Implement", "current": True, "estimate_minutes": 5,
                     "actual_seconds": 30, "active_since": time.time() - 30},
                ],
            },
        }],
    }
    dashboard_page.route("**/info-panel*", lambda route: route.fulfill(json=payload))
    dashboard_page.get_by_role("button", name="Details", exact=True).click()
    panel = dashboard_page.locator("#info-panel")
    expect(panel.locator('[data-estimate-minutes="10"]')).to_be_visible()
    expect(panel.locator('[data-estimate-minutes="5"]')).to_be_visible()
    elapsed = panel.locator("[data-checklist-elapsed]").nth(1)
    initial = elapsed.inner_text()
    assert elapsed.get_attribute("data-active-since") is not None
    dashboard_page.wait_for_function(
        "initial => document.querySelectorAll('#info-panel [data-checklist-elapsed]')[1].textContent !== initial",
        arg=initial,
        timeout=2500,
    )


def test_checklist_reminder_is_hidden_on_a_card_that_is_not_running(dashboard_page: Page):
    html = dashboard_page.evaluate("""() => ['running', 'idle'].map(status => _checklistCardHtml({
        name: 'w-' + status, model: 'codex', status,
        checklist: {
            completed: 0, total: 1, current: 'Step', reminded_at: '2026-10-19T01:30:00+00:00',
            items: [{text: 'Step', current: true, estimate_minutes: 5, actual_seconds: 10}],
        },
    }))""")
    assert "checklist-reminder" in html[0]
    assert "checklist-reminder" not in html[1]


def test_no_js_errors(dashboard_browser: Browser):
    errors = []
    page = dashboard_browser.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    _goto_dashboard(page)
    expect(page.locator("#agent-list")).to_be_visible()
    page.wait_for_timeout(2000)
    page.close()
    assert len(errors) == 0, f"JS errors on page: {errors}"


@pytest.mark.parametrize(
    ("model", "status", "age_minutes", "cache_fields"),
    [
        ("agy-sonnet", "running", 1, {"cache_ttl_seconds": 3300, "cache_ttl_approximate": True}),
        ("agy-sonnet", "idle", 29, {"cache_ttl_seconds": 3300, "cache_ttl_approximate": True}),
        ("agy-sonnet", "idle", 70, {"cache_ttl_seconds": 3300, "cache_ttl_approximate": True}),
        ("codex", "idle", 120, {"cache_ttl_seconds": 0, "cache_persistent": True}),
        ("sonnet", "idle", 49, {"cache_ttl_seconds": 3600}),
        ("sonnet", "idle", 61, {"cache_ttl_seconds": 3600}),
    ],
    ids=("running", "warm", "expired-approximate", "persistent", "cooling", "cold"),
)
def test_worker_card_preserves_model_status_and_cost_without_cache_warmth(
    dashboard_browser: Browser, model, status, age_minutes, cache_fields,
):
    page = dashboard_browser.new_page()
    try:
        _goto_dashboard(page)
        page.evaluate("""({model, status, ageMinutes, cacheFields}) => {
            const worker = {
                id: 'cache-policy-worker', name: 'sample-worker', role: 'worker',
                model, status, cost_usd: 2.25, ...cacheFields,
                last_turn_ts: new Date(Date.now() - ageMinutes * 60_000).toISOString(),
            };
            const list = document.createElement('div');
            list.id = 'worker-fixture';
            list.append(createAgentItem(worker));
            document.body.prepend(list);
        }""", {"model": model, "status": status, "ageMinutes": age_minutes, "cacheFields": cache_fields})
        card = page.locator("#worker-fixture .agent-item")
        expect(card.get_by_text("sample-worker", exact=True)).to_be_visible()
        expect(card.locator(".agent-status")).to_have_attribute("data-status", status)
        expect(card.locator(".ds-model")).to_be_visible()
        expect(card.get_by_text("$2.25", exact=True)).to_be_visible()
        expect(card.locator('.cache-pill, [data-tier], [data-cache-expires], [title*="cache" i]')).to_have_count(0)
        expect(card).not_to_contain_text(re.compile(r"[🔥🟡🔴🧊♾∞]|\b\d+m\b"))
    finally:
        page.close()


def _open_tool_fixture_page(browser: Browser) -> Page:
    page = browser.new_page()
    _goto_dashboard(page)
    expect(page.locator("#chat")).to_be_visible()
    page.wait_for_function(
        "() => typeof selectedAgent !== 'undefined' && selectedAgent !== null"
    )
    page.evaluate("""() => {
        selectedAgent = null;
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        window.compactMode = false;
        document.querySelector('#chat').innerHTML = '';
    }""")
    _install_tool_step_expander(page)
    return page


def test_photo_batch_renders_as_compact_expandable_gallery(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.route(
        "**/api/files/raw?**",
        lambda route: route.fulfill(
            status=200,
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="16" height="12"/>',
        ),
    )
    paths = [f"/tmp/telegram-photo-{i:02}.jpg" for i in range(85)]
    content = "\n".join(f"[photo: {path}]" for path in paths)
    page.evaluate(
        "([content]) => addChatEntry('user_message', content, null)",
        [content],
    )

    gallery = page.locator("#chat .chat-image-gallery")
    expect(gallery).to_have_count(1)
    expect(gallery).to_have_attribute("data-image-count", "85")
    expect(gallery.locator(".chat-image-gallery-thumb")).to_have_count(4)
    expect(gallery.locator(".chat-image-gallery-more")).to_have_text("+81")
    assert gallery.locator("img").first.get_attribute("src").endswith(
        "&preview=640"
    )
    assert gallery.locator("img").first.get_attribute("decoding") == "async"
    assert gallery.bounding_box()["height"] < 500
    opened = page.evaluate("""() => {
        window.__openedPhoto = '';
        openImageLightbox = src => { window.__openedPhoto = src; };
        document.querySelector('.chat-image-gallery-thumb').click();
        return window.__openedPhoto;
    }""")
    assert "preview=" not in opened
    assert "telegram-photo-00.jpg" in opened

    toggle = gallery.locator(".chat-image-gallery-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(gallery.locator(".chat-image-gallery-thumb")).to_have_count(85)
    expect(toggle).to_have_attribute("aria-expanded", "true")
    grid_metrics = gallery.locator(".chat-image-gallery-grid").evaluate(
        "el => ({clientHeight: el.clientHeight, scrollHeight: el.scrollHeight})"
    )
    assert grid_metrics["scrollHeight"] > grid_metrics["clientHeight"]

    toggle.click()
    expect(gallery.locator(".chat-image-gallery-thumb")).to_have_count(4)
    page.close()


def test_single_chat_photo_keeps_plain_preview(dashboard_browser: Browser):
    page = _open_tool_fixture_page(dashboard_browser)
    page.route(
        "**/api/files/raw?**",
        lambda route: route.fulfill(
            status=200,
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="16" height="12"/>',
        ),
    )
    page.evaluate(
        "() => addChatEntry('user_message', '[photo: /tmp/only-photo.jpg]', null)"
    )

    expect(page.locator("#chat .chat-image-gallery")).to_have_count(0)
    image = page.locator("#chat img.chat-inline-image")
    expect(image).to_have_count(1)
    assert image.get_attribute("src").endswith("&preview=640")
    assert image.get_attribute("decoding") == "async"
    page.close()


def _route_frontend_sources(page: Page, source_path: Path | None = None) -> None:
    """Живой сервер отдаёт статику из ГЛАВНОГО чекаута — подменяем её своей.

    Стиль подменяем НАРАВНЕ со скриптом: иначе проверка внешнего вида зеленела бы
    на main, а не на ветке.
    """
    source = (
        source_path or Path(__file__).parent.parent / "app/static/js/app.js"
    ).read_text()
    page.route(
        "**/static/js/app.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=source,
        ),
    )
    style = (Path(__file__).parent.parent / "app/static/css/style.css").read_text()
    page.route(
        "**/static/css/style.css*",
        lambda route: route.fulfill(status=200, content_type="text/css", body=style),
    )


@pytest.mark.parametrize("compact", [False, True])
def test_send_chart_result_renders_image_and_keeps_delivery_receipt(
    dashboard_browser: Browser,
    compact: bool,
    request,
):
    page = dashboard_browser.new_page()
    request.addfinalizer(page.close)
    _route_frontend_sources(page)
    chat_source = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
    page.route(
        "**/static/js/chat.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=chat_source,
        ),
    )
    page.route(
        "**/api/orchestrators**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body="[]",
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof addChatEntry === 'function'")
    page.evaluate("""compact => {
        _chatLoadController?.abort();
        _chatLoadGeneration += 1;
        _chatLoading = false;
        _chatSnapshotReady = false;
        if (eventSource) { eventSource.close(); eventSource = null; }
        selectedAgent = null;
        currentScope = null;
        window.compactMode = compact;
        document.querySelector('#chat').replaceChildren();
    }""", compact)
    def serve_chart(route):
        if route.request.url.endswith("/charts/report.png"):
            route.fulfill(
                status=200,
                content_type="image/png",
                body=base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
                ),
            )
        else:
            route.abort()

    page.route("**/charts/**", serve_chart)
    tool = (
        'mcp__orchestra__send_chart: '
        '{"kind":"bars","title":"Вес ответа","data":{}}'
    )
    result = (
        "File accepted; event_id=chart-event-1; state=QUEUED | "
        "chart: /srv/orchestra/data/charts/report.png"
    )
    invalid_result = (
        "File accepted; event_id=chart-event-2; state=QUEUED | "
        "chart: /srv/orchestra/data/charts/report.txt"
    )
    missing_result = (
        "File accepted; event_id=chart-event-3; state=QUEUED | "
        "chart: /srv/orchestra/data/charts/missing.png"
    )
    page.evaluate(
        "([tool, result, invalidResult, missingResult]) => {"
        "addChatEntry('tool', tool, null, null, {tool_use_id: 'chart-call-1'});"
        "addChatEntry('tool_result', result, null, null, {tool_use_id: 'chart-call-1'});"
        "addChatEntry('tool', tool, null, null, {tool_use_id: 'chart-call-2'});"
        "addChatEntry('tool_result', invalidResult, null, null, {tool_use_id: 'chart-call-2'});"
        "addChatEntry('tool', tool, null, null, {tool_use_id: 'chart-call-3'});"
        "addChatEntry('tool_result', missingResult, null, null, {tool_use_id: 'chart-call-3'});"
        "}",
        [tool, result, invalid_result, missing_result],
    )

    image = page.locator("#chat img[alt='Chart']")
    expect(image).to_have_count(1)
    assert "/charts/report.png" in (image.get_attribute("src") or "")
    assert "?t=" not in (image.get_attribute("src") or "")
    warnings = page.locator("#chat [data-role='chart-status']")
    expect(warnings).to_have_count(2)
    warning_text = warnings.all_text_contents()
    assert "/srv/orchestra/data/charts/report.txt" in warning_text[0]
    assert "/srv/orchestra/data/charts/missing.png" in warning_text[1]
    body = page.locator("#chat").inner_text()
    assert "event_id=chart-event-1" in body
    assert "/srv/orchestra/data/charts/report.png" not in body


@pytest.mark.parametrize("prefix", ["[17:38]", "[17:38 TG]"])
def test_user_message_renders_display_only_payload_without_durable_timestamp(
    dashboard_browser: Browser, prefix: str,
):
    page = dashboard_browser.new_page()
    _route_frontend_sources(page)
    chat_source = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
    page.route(
        "**/static/js/chat.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=chat_source,
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof addChatEntry === 'function'")
    page.wait_for_timeout(2000)
    page.evaluate("""(prefix) => {
        selectedAgent = null;
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        document.querySelector('#chat').innerHTML = '';
        addChatEntry(
            'user_message', prefix + ' raw durable text', null, null,
            {origin: 'user', origin_detail: {senders: ['user']},
             display_content: 'raw durable text'},
        );
    }""", prefix)
    rendered = page.locator("#chat").inner_text()
    assert "raw durable text" in rendered
    assert prefix not in rendered
    page.close()


def _open_send_files_fixture_page(browser: Browser) -> Page:
    page = browser.new_page()
    _route_frontend_sources(page)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    page.route(
        "**/api/files/raw*",
        lambda route: route.fulfill(
            status=200,
            content_type="image/png",
            body=png,
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof addChatEntry === 'function'")
    page.wait_for_timeout(2000)
    page.evaluate("""() => {
        selectedAgent = null;
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        window.compactMode = false;
        document.querySelector('#chat').innerHTML = '';
    }""")
    return page


def test_document_upload_card_appears_immediately_and_reports_progress(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    page.add_init_script("""
        window.__uploadProgress405 = [];
        class UploadXHR405 {
            constructor() {
                this.upload = {addEventListener: (_type, callback) => { this._progress = callback; }};
                this._listeners = {};
            }
            open(method, url) { this.method = method; this.url = url; }
            addEventListener(type, callback) { this._listeners[type] = callback; }
            send() {
                this._progress?.({lengthComputable: true, loaded: 1024, total: 2048});
                window.__uploadProgress405.push(50);
                setTimeout(() => {
                    this.status = 200;
                    this.responseText = JSON.stringify({path: '/tmp/report.pdf', url: '/uploads/report.pdf'});
                    this._listeners.load?.();
                }, 20);
            }
        }
        window.XMLHttpRequest = UploadXHR405;
    """)
    _route_frontend_sources(page)
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _uploadToChat === 'function'")
    state = page.evaluate("""async () => {
        const file = new File(['x'.repeat(2048)], 'report.pdf', {type: 'application/pdf'});
        const upload = _uploadToChat(file, file.name);
        const card = document.querySelector('.upload-file-card');
        const before = {
            count: document.querySelectorAll('.upload-file-card').length,
            name: card?.querySelector('.upload-file-name')?.textContent || '',
            size: card?.textContent || '',
            progress: card?.querySelector('.upload-progress')?.value || 0,
            download: card?.querySelector('a')?.download || '',
        };
        await upload;
        return {
            before,
            progressEvents: window.__uploadProgress405.length,
            path: card?.dataset.filePath || '',
            finalProgress: card?.querySelector('.upload-progress')?.value || 0,
            input: document.querySelector('#chat-input').value,
        };
    }""")
    page.close()

    assert state["before"]["count"] == 1
    assert state["before"]["name"] == "report.pdf"
    assert state["before"]["download"] == "report.pdf"
    assert state["before"]["progress"] == 50
    assert state["progressEvents"] >= 1
    assert state["path"] == "/tmp/report.pdf"
    assert state["finalProgress"] == 100
    assert state["input"] == "/tmp/report.pdf "


def test_pasted_image_previews_use_one_bounded_square_size(
    dashboard_browser: Browser,
    request,
):
    page = dashboard_browser.new_page()
    request.addfinalizer(page.close)
    _route_frontend_sources(page)
    page.route(
        "**/api/orchestrators**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body="[]",
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _showUploadingChip === 'function'")
    page.evaluate("""() => {
        if (eventSource) { eventSource.close(); eventSource = null; }
        selectedAgent = null;
        currentScope = null;
    }""")
    page.evaluate("""() => {
        const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="4000" height="1000"></svg>';
        const dataUrl = 'data:image/svg+xml,' + encodeURIComponent(svg);
        showImagePreview(dataUrl, '/tmp/panorama.svg');
    }""")
    try:
        page.wait_for_function("""() => {
            const image = document.querySelector('#paste-preview img');
            return image?.complete && image.naturalWidth > 0
                && getComputedStyle(image).maxWidth === '64px';
        }""", timeout=8000)
    except PlaywrightTimeout:
        state = page.evaluate("""() => ({
            image: (() => {
                const image = document.querySelector('#paste-preview img');
                if (!image) return null;
                const style = getComputedStyle(image);
                return {complete: image.complete, naturalWidth: image.naturalWidth,
                        maxWidth: style.maxWidth, maxHeight: style.maxHeight,
                        objectFit: style.objectFit};
            })(),
            stylesheets: [...document.styleSheets].map(sheet => ({
                href: sheet.href,
                hasPreviewRule: [...(sheet.cssRules || [])].some(rule =>
                    rule.selectorText?.includes('.paste-preview-image')),
            })),
        })""")
        pytest.fail(f"preview image or CSS did not settle: {state}")
    saved_metrics = page.evaluate("""() => {
        const image = document.querySelector('#paste-preview img');
        const rect = image.getBoundingClientRect();
        const style = getComputedStyle(image);
        const result = {
            width: rect.width,
            height: rect.height,
            objectFit: style.objectFit,
            maxWidth: style.maxWidth,
            maxHeight: style.maxHeight,
        };
        clearPastePreview();
        return result;
    }""")
    page.evaluate("""() => {
        const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="4000" height="1000"></svg>';
        const file = new File([svg], 'panorama.svg', {type: 'image/svg+xml'});
        window.__uploadingPreviewCleanup = _showUploadingChip(file, file.name);
    }""")
    page.wait_for_function("""() => {
        const image = document.querySelector('#paste-preview img');
        return image?.complete && image.naturalWidth > 0
            && getComputedStyle(image).maxWidth === '34px';
    }""", timeout=8000)
    uploading_metrics = page.evaluate("""() => {
        const image = document.querySelector('#paste-preview img');
        const rect = image.getBoundingClientRect();
        const style = getComputedStyle(image);
        const result = {
            width: rect.width,
            height: rect.height,
            objectFit: style.objectFit,
            maxWidth: style.maxWidth,
            maxHeight: style.maxHeight,
        };
        window.__uploadingPreviewCleanup();
        return result;
    }""")
    metrics = {"saved": saved_metrics, "uploading": uploading_metrics}
    expected = {
        "width": 64,
        "height": 64,
        "objectFit": "cover",
        "maxWidth": "64px",
        "maxHeight": "64px",
    }
    uploading_expected = {
        "width": 34,
        "height": 34,
        "objectFit": "cover",
        "maxWidth": "34px",
        "maxHeight": "34px",
    }
    assert metrics == {"saved": expected, "uploading": uploading_expected}


def test_document_upload_card_cancels_xhr_without_inserting_path(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    page.add_init_script("""
        window.__uploadAborted405 = false;
        class PendingUploadXHR405 {
            constructor() {
                this.upload = {addEventListener: () => {}};
                this._listeners = {};
            }
            open() {}
            addEventListener(type, callback) { this._listeners[type] = callback; }
            send() {}
            abort() {
                window.__uploadAborted405 = true;
                this._listeners.abort?.();
            }
        }
        window.XMLHttpRequest = PendingUploadXHR405;
    """)
    _route_frontend_sources(page)
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _uploadToChat === 'function'")
    state = page.evaluate("""async () => {
        const file = new File(['x'], 'cancel.pdf', {type: 'application/pdf'});
        const upload = _uploadToChat(file, file.name);
        const card = document.querySelector('.upload-file-card');
        card.querySelector('button').click();
        await upload;
        return {
            cards: document.querySelectorAll('.upload-file-card').length,
            input: document.querySelector('#chat-input').value,
            aborted: window.__uploadAborted405,
        };
    }""")
    page.close()

    assert state == {"cards": 0, "input": "", "aborted": True}


def _emit_send_files_result(page: Page, paths: list[str], result: str) -> None:
    page.evaluate(
        """({paths, result}) => {
            const args = {paths, caption: 'batch'};
            addChatEntry(
                'tool',
                'mcp__orchestra__send_files: ' + JSON.stringify(args),
                null,
                null,
                {tool_use_id: 'send-files-test'},
            );
            addChatEntry(
                'tool_result',
                result,
                null,
                null,
                {tool_use_id: 'send-files-test'},
            );
        }""",
        {"paths": paths, "result": result},
    )


def test_send_files_batch_renders_paths_and_download_actions(
    dashboard_browser: Browser,
):
    page = _open_send_files_fixture_page(dashboard_browser)
    paths = ["/tmp/first.pdf", "/tmp/second.pdf", "/tmp/third.pdf"]
    _emit_send_files_result(
        page,
        paths,
        "Files accepted; event_id=e; state=QUEUED; 3 files.",
    )

    card = page.locator('[data-tool-raw-name="mcp__orchestra__send_files"]')
    expect(card.locator(".sf-file-item")).to_have_count(3)
    for row in card.locator(".sf-file-item").all():
        expect(row.locator("button")).to_have_count(2)
    expect(card.locator(".sf-actions button")).to_have_count(1)
    expect(card.locator(".tool-body")).to_have_count(0)
    for index, path in enumerate(paths):
        expect(card.locator(".sf-file-item").nth(index)).to_contain_text(path)
    page.close()


def test_send_files_batch_renders_image_preview_and_lightbox(
    dashboard_browser: Browser,
):
    page = _open_send_files_fixture_page(dashboard_browser)
    thumb_count = page.evaluate("""() => {
        const paths = ['/tmp/preview.png', '/tmp/notes.pdf'];
        const args = {paths, caption: 'batch'};
        addChatEntry(
            'tool',
            'mcp__orchestra__send_files: ' + JSON.stringify(args),
            null,
            null,
            {tool_use_id: 'send-files-image-test'},
        );
        addChatEntry(
            'tool_result',
            'Files accepted; event_id=e; state=QUEUED; 2 files.',
            null,
            null,
            {tool_use_id: 'send-files-image-test'},
        );
        const thumb = document.querySelector(
            '[data-tool-raw-name="mcp__orchestra__send_files"] .sf-thumb'
        );
        thumb?.dispatchEvent(new MouseEvent('click', {bubbles: true}));
        return document.querySelectorAll(
            '[data-tool-raw-name="mcp__orchestra__send_files"] .sf-thumb'
        ).length;
    }""")
    assert thumb_count == 1
    expect(page.locator(".img-lightbox")).to_have_count(1)
    page.close()


def test_send_files_batch_collapses_after_eight_files(
    dashboard_browser: Browser,
):
    page = _open_send_files_fixture_page(dashboard_browser)
    paths = [f"/tmp/file-{index}.pdf" for index in range(10)]
    _emit_send_files_result(
        page,
        paths,
        "Files accepted; event_id=e; state=QUEUED; 10 files.",
    )

    card = page.locator('[data-tool-raw-name="mcp__orchestra__send_files"]')
    expect(card.locator(".sf-file-item")).to_have_count(10)
    expect(card.locator(".sf-file-item").nth(8)).to_be_hidden()
    expect(card.locator(".sf-list-toggle")).to_contain_text("Show all 10 files")
    card.locator(".sf-list-toggle").click()
    expect(card.locator(".sf-file-item").nth(8)).to_be_visible()
    page.close()


def test_send_file_single_keeps_existing_rendering(
    dashboard_browser: Browser,
):
    page = _open_send_files_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        addChatEntry(
            'tool',
            'mcp__orchestra__send_file: ' + JSON.stringify({path: '/tmp/solo.pdf'}),
            null,
            null,
            {tool_use_id: 'send-file-test'},
        );
        addChatEntry(
            'tool_result',
            'File accepted; event_id=e; state=QUEUED.',
            null,
            null,
            {tool_use_id: 'send-file-test'},
        );
    }""")

    card = page.locator('[data-tool-raw-name="mcp__orchestra__send_file"]')
    expect(card.locator(".sf-file-list")).to_have_count(0)
    expect(card.locator("button")).to_have_count(3)
    expect(card.get_by_role("button", name=re.compile("Download"))).to_have_count(1)
    expect(card.get_by_role("button", name=re.compile("Open"))).to_have_count(1)
    expect(card.locator(".sf-actions")).to_have_count(0)
    page.close()


def _open_tool_correlation_page(
    browser: Browser,
    compact_mode: bool,
    source_path: Path | None = None,
    language: str = "en",
) -> Page:
    page = browser.new_page()
    _route_frontend_sources(page, source_path)
    chat_source = (Path(__file__).resolve().parent.parent / "app/static/js/chat.js").read_text()
    page.route(
        "**/static/js/chat.js*",
        lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=chat_source,
        ),
    )
    i18n_source = (Path(__file__).resolve().parent.parent / "app/static/js/i18n.js").read_text()
    page.route(
        "**/static/js/i18n.js*",
        lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=i18n_source,
        ),
    )
    _goto_dashboard(page, language)
    page.wait_for_function("() => typeof addChatEntry === 'function'")
    # ОСТАНОВИТЬ опрос, а не ждать случайной тишины. Начальная загрузка дашборда идёт
    # асинхронно и сама переписывает `#chat`: вкинутые раньше записи её `refreshAll`
    # затирает уже после вставки, и тест видит пустой чат (`счётчик='🔔 0'`, карточек
    # нет) — 3 падения из 6 прогонов подряд при 15 с в одиночку.
    # Гасим тем же механизмом, что и прод: скрытая вкладка не опрашивает
    # (`_pollCanRun`, `app/static/js/app.js`). Ожидание ПОСЛЕ этого гарантированно
    # сходится. Прежняя версия ждала `!refreshInProgress && _pollInFlight.size === 0`
    # без остановки опроса — на раннере это условие не наступало вовсе, ожидание
    # выедало свой бюджет и роняло 11 тестов, которые до правки проходили.
    page.evaluate("""() => {
        Object.defineProperty(document, 'hidden', {configurable: true, value: true});
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    page.wait_for_function(
        """() => !_pollCanRun() && !refreshInProgress
            && _pollTimers.size === 0 && _pollInFlight.size === 0""",
        timeout=10000,
    )
    page.evaluate("""compactMode => {
        _chatLoadController?.abort();
        _chatLoadController = null;
        ++_chatLoadGeneration;
        _chatSessionId = null;
        selectedAgent = null;
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        window.compactMode = compactMode;
        document.querySelector('#chat').innerHTML = '';
    }""", compact_mode)
    _install_tool_step_expander(page)
    return page


def _install_tool_step_expander(page: Page) -> None:
    page.evaluate("""() => {
        window.expandFixtureToolSteps = () => {
            document.querySelectorAll('#chat .t3-activity-toggle[aria-expanded="false"]')
                .forEach(button => button.click());
            document.querySelectorAll('#chat .t3-step-header[aria-expanded="false"]')
                .forEach(button => button.click());
        };
    }""")


def test_orchestra_tool_cards_have_compact_and_readable_full_views(
    dashboard_browser: Browser,
):
    page = _open_tool_correlation_page(dashboard_browser, True, language="ru")
    page.evaluate("""() => {
        const examples = [
            ['mcp__orchestra__update_checklist', {
                items: ['Inspect the changed files', 'Capture the dashboard card', 'Run browser checks'],
                completed: [0], current: 1, estimates_minutes: [null, 5, 10],
            }, 'checklist-card', {status: 'updated', id: 'check-142'}],
            ['mcp__orchestra__publish_artifact', {
                path: '.orchestra/tasks/V-967/screenshots/tool-cards.png',
                caption: 'Tool card review', ttl_seconds: 86400,
                }, 'artifact-card', {status: 'published', id: 'artifact-142'}],
            ['mcp__orchestra__list_agents', {}, 'agents-card', 'Worker A | idle | sonnet · ctx:4%'],
            ['mcp__orchestra__future_tool_preview', {
                name: 'planner', purpose: 'Protect the shared UI verification run while the dashboard renders a readable card for a new Orchestra MCP tool.',
                steps: [{text: 'Inspect candidate tools', status: 'done', estimate_minutes: 3}],
            }, 'future-tool-card', {status: 'acquired', id: 'lock-142'}],
        ];
        for (const [name, args, id, result] of examples) {
            addChatEntry('tool', `${name}: ${JSON.stringify(args)}`, null, null,
                {tool_use_id: id});
            addChatEntry('tool_result', typeof result === 'string' ? result : JSON.stringify(result), null, null,
                {tool_use_id: id});
        }
    }""")
    page.wait_for_timeout(100)
    # V-1403: ordinary tools collapse by default; expand activity group & step rows to inspect compact cards.
    page.evaluate("expandFixtureToolSteps()")
    compact_rows = page.locator('#chat [data-compact-tool]')
    expect(compact_rows).to_have_count(4)
    for row in compact_rows.all():
        text = row.inner_text()
        assert '{"' not in text
        assert 'mcp__orchestra__' not in text
    expect(compact_rows.nth(0)).to_contain_text('Чеклист')
    expect(compact_rows.nth(1)).to_contain_text('Публикация')
    expect(compact_rows.nth(2)).to_contain_text('Агенты')
    expect(compact_rows.nth(2)).to_contain_text('В работе: 0')
    expect(compact_rows.nth(3)).to_contain_text('Future Tool Preview')
    assert page.evaluate("_orchestraResultSummary('{\"operation_state\":\"FAILED\",\"operation_id\":\"merge-142\"}').icon") == '❌'

    screenshot_dir = Path(__file__).resolve().parent.parent / '.orchestra/tasks/V-967'
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    chat_box = page.locator('#chat').bounding_box()
    page.screenshot(path=str(screenshot_dir / 'tool-cards-compact.png'), clip=chat_box)

    compact_rows.nth(3).click()
    full_card = page.locator('#chat [data-tool-use-id="future-tool-card"]:not([data-compact-tool])')
    expect(full_card).to_contain_text('Protect the shared UI verification run')
    expect(full_card.locator('.orchestra-tool-long-text')).to_have_count(1)
    expect(full_card).to_contain_text('Назначение')
    expect(full_card).not_to_contain_text('text:')
    expect(full_card).not_to_contain_text('status:')
    expect(full_card.locator('details[data-tool-full-arguments]')).to_have_count(1)
    expect(full_card.locator('details[data-tool-full-arguments] summary')).to_have_text('Полные аргументы')
    assert full_card.locator('details[data-tool-technical-details]').count() == 1, (
        full_card.evaluate("el => el.dataset.toolRawName") + "\n" + full_card.inner_text()
    )
    expect(full_card).to_contain_text('получено · #lock-142')
    expect(full_card.locator('details[data-tool-technical-details] summary')).to_have_text('Технические детали')
    expect(full_card.locator('details[data-tool-technical-details]')).not_to_have_attribute('open', '')
    page.screenshot(path=str(screenshot_dir / 'tool-cards-expanded.png'), clip=chat_box)
    for index, card_id, filename in [
        (0, 'checklist-card', 'tool-cards-expanded-checklist.png'),
        (1, 'artifact-card', 'tool-cards-expanded-artifact.png'),
    ]:
        compact_rows.nth(index).click()
        card = page.locator(f'#chat [data-tool-use-id="{card_id}"]:not([data-compact-tool])')
        card.scroll_into_view_if_needed()
        expect(card.locator('details[data-tool-full-arguments]')).to_have_count(1)
        if card_id == 'checklist-card':
            expect(card).to_contain_text('✓')
            expect(card).to_contain_text('Готово')
            expect(card).to_contain_text('●')
            expect(card).to_contain_text('Текущий шаг')
            expect(card.locator('.orchestra-checklist-item').nth(2)).to_contain_text('·Осталось')
            expect(card).to_contain_text('5 мин')
        page.screenshot(path=str(screenshot_dir / filename), clip=chat_box)
    page.close()


def test_orchestra_agent_counts_do_not_expose_pluralization_markers_in_english(
    dashboard_browser: Browser,
):
    page = _open_tool_correlation_page(dashboard_browser, True)
    page.evaluate("""() => {
        addChatEntry('tool', 'mcp__orchestra__list_agents: {}', null, null,
            {tool_use_id: 'agents-count'});
        addChatEntry('tool_result', 'Worker A | idle | sonnet · ctx:4%', null, null,
            {tool_use_id: 'agents-count'});
    }""")
    page.evaluate("expandFixtureToolSteps()")
    result = page.locator('[data-tool-use-id="agents-count"] .compact-result').inner_text()
    page.close()

    assert 'Running: 0' in result
    assert 'Waiting: 0' in result
    assert 'Broken: 0' in result
    assert '(many)' not in result


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_parallel_tool_results_follow_tool_use_id_in_both_renderers(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    source_override = os.environ.get("ORCHESTRA_TOOL_CORRELATION_SOURCE")
    source_path = Path(source_override) if source_override else None
    page = _open_tool_correlation_page(dashboard_browser, compact_mode, source_path)
    page.evaluate("""() => {
        const calls = [
            ['mcp__orchestra__task_create', {title:'CALL-A'} , 'parallel-a', 26001],
            ['mcp__orchestra__list_agents', {}, 'parallel-b', 26002],
            ['mcp__orchestra__worker_wip', {name:'CALL-C'}, 'parallel-c', 26003],
        ];
        for (const [name, args, toolUseId, id] of calls) {
            addChatEntry('tool', `${name}: ${JSON.stringify(args)}`, null, null,
                {id, tool_use_id:toolUseId});
        }

        // A real parallel block logs every call before any result. Results may
        // then finish in a different order; each marker deliberately differs.
        for (const [toolUseId, marker, id] of [
            ['parallel-c', 'RESULT-ONLY-C', 26006],
            ['parallel-a', 'RESULT-ONLY-A', 26004],
            ['parallel-b', 'RESULT-ONLY-B', 26005],
        ]) {
            addChatEntry('tool_result', marker, null, null, {id, tool_use_id:toolUseId});
        }
    }""")
    page.evaluate("expandFixtureToolSteps()")
    result_by_id = page.evaluate("""() => {
        const selector = window.compactMode ? '[data-compact-tool]' : '[data-tool-use-id]:not([data-compact-tool])';
        return Object.fromEntries([...document.querySelectorAll(`#chat ${selector}`)]
            .map(card => [
                card.dataset.toolUseId,
                window.compactMode ? card.dataset.resultContent || '' : card.innerText,
            ]));
    }""")
    page.close()

    assert set(result_by_id) == {"parallel-a", "parallel-b", "parallel-c"}
    for tool_use_id, marker in {
        "parallel-a": "RESULT-ONLY-A",
        "parallel-b": "RESULT-ONLY-B",
        "parallel-c": "RESULT-ONLY-C",
    }.items():
        assert marker in result_by_id[tool_use_id]
        assert not any(
            other in result_by_id[tool_use_id]
            for other in {"RESULT-ONLY-A", "RESULT-ONLY-B", "RESULT-ONLY-C"}
            if other != marker
        )


# V-815: tool outcomes are structured; words such as `error` in successful metadata
# must not turn a completed call red.
def test_orchestra_tool_result_uses_structured_outcome_not_error_words(
    dashboard_browser: Browser,
):
    page = _open_tool_correlation_page(dashboard_browser, False)
    # Excerpt from seedon-orchestrator's real merge_worker tool_result (DB log 639841,
    # 2026-10-11T08:10:48Z); unrelated acceptance text and identifiers are omitted.
    logged_success = (
        "{'error': None, 'git': {'commits_merged': 1, 'status': 'SUCCEEDED'}, "
        "'operation_state': 'SUCCEEDED', 'review': {'comparison_error': ''}}"
    )
    page.evaluate("""({loggedSuccess}) => {
        const add = (name, id, result, isError) => {
            addChatEntry('tool', `${name}: ${JSON.stringify({name:'fixture'})}`, null, null,
                {id: id + 1, tool_use_id: id});
            addChatEntry('tool_result', result, null, null,
                {id: id + 2, tool_use_id: id, tool_is_error: isError ? 1 : 0});
        };
        add('mcp__orchestra__merge_worker', 'logged-success', loggedSuccess, false);
        add('mcp__orchestra__rename_worker', 'empty-error',
            \"{'error': None, 'comparison_error': ''}\", false);
        add('mcp__orchestra__merge_worker', 'partial',
            \"{'operation_state': 'PARTIAL', 'error': {'code': 'FINALIZATION'}}\", false);
        add('mcp__orchestra__merge_worker', 'failed',
            \"{'operation_state': 'FAILED', 'error': {'code': 'CONFLICT'}}\", false);
        add('mcp__orchestra__merge_worker', 'mcp-error', 'tool_error: denied', true);
    }""", {"loggedSuccess": logged_success})
    page.evaluate("expandFixtureToolSteps()")

    success = page.locator('[data-tool-use-id="logged-success"]')
    expect(success.locator('.flex.items-center')).to_contain_text('Merged')
    expect(success.locator('.flex.items-center')).to_contain_text('1 commits')
    expect(success.locator('.flex.items-center')).not_to_contain_text('Tool failed')

    empty_error = page.locator('[data-tool-use-id="empty-error"]')
    expect(empty_error.locator('.flex.items-center')).not_to_contain_text('Tool failed')
    for tool_id in ('partial', 'failed'):
        card = page.locator(f'[data-tool-use-id="{tool_id}"]')
        expect(card.locator('.flex.items-center')).to_contain_text('Tool failed')
    mcp_error = page.locator('[data-tool-use-id="mcp-error"] .text-red-400')
    expect(mcp_error).to_be_visible()
    expect(mcp_error).to_contain_text('tool_error: denied')
    page.close()


# Формы идентификатора, реально встречающиеся в журнале: Claude/MCP пишет `toolu_*`,
# Codex и Luna — `exec-<uuid>`, а у нативных Codex-событий он приходит только внутри
# тела вызова как `_codex_item_id`.
_TOOL_ID_FORMS = [
    ("claude", "toolu_01G5brx7JCG8nwANkQmhc6eF", False),
    ("codex_column", "exec-58a05905-8ec3-4b60-8ef8-b62fd6da3f42", False),
    ("codex_item_id_in_body", "exec-f47f37ef-c04d-44af-ac6a-2e5a3ebcc0ef", True),
]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
@pytest.mark.parametrize(
    ("id_form", "base_id", "id_only_in_body"),
    _TOOL_ID_FORMS,
    ids=[form[0] for form in _TOOL_ID_FORMS],
)
def test_split_history_page_pairs_results_with_calls_that_arrive_later(
    dashboard_browser: Browser,
    compact_mode: bool,
    id_form: str,
    base_id: str,
    id_only_in_body: bool,
):
    """История приезжает страницами и разрезает параллельный блок.

    Результаты нарисованы более новой страницей, а их вызовы приходят следующей,
    более старой — то есть ПОЗЖЕ и с якорем. Живой замер #260: `cardInDom: false`,
    `hasAnchor: true` — вызова в DOM ещё нет, и exact-only оставлял вечную сироту.
    """
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    orphans_before = page.evaluate(
        """({baseId, idOnlyInBody}) => {
        const chat = document.querySelector('#chat');
        const idA = baseId + '-a';
        const idB = baseId + '-b';

        // Новая страница: два результата параллельного блока, вызовов ещё нет.
        addChatEntry('tool_result', 'SPLIT-RESULT-A', null, null, {id:31003, tool_use_id:idA});
        addChatEntry('tool_result', 'SPLIT-RESULT-B', null, null, {id:31004, tool_use_id:idB});
        const orphansBefore = chat.querySelectorAll('[data-unmatched-tool-result]').length;

        // Следующая, более СТАРАЯ страница дорисовывается НАД показанным.
        const anchor = chat.firstElementChild;
        for (const [name, marker, id, logId] of [
            ['mcp__orchestra__worker_wip', 'CALL-A', idA, 31001],
            ['mcp__orchestra__worker_wip', 'CALL-B', idB, 31002],
        ]) {
            const args = idOnlyInBody
                ? {name: marker, _codex_item_id: id}
                : {name: marker};
            const payload = idOnlyInBody ? {id: logId} : {id: logId, tool_use_id: id};
            addChatEntry('tool', `${name}: ${JSON.stringify(args)}`, null, anchor, payload);
        }

        return orphansBefore;
    }""",
        {"baseId": base_id, "idOnlyInBody": id_only_in_body},
    )
    page.evaluate("expandFixtureToolSteps()")
    rendered = page.evaluate("""() => {
        const chat = document.querySelector('#chat');
        const sel = window.compactMode
            ? '[data-compact-tool]'
            : '[data-tool-use-id]:not([data-compact-tool])';
        const cards = Object.fromEntries([...chat.querySelectorAll(sel)].map(card => [
            card.dataset.toolUseId,
            window.compactMode ? (card.dataset.resultContent || '') : card.innerText,
        ]));
        return {
            orphansAfter: chat.querySelectorAll('[data-unmatched-tool-result]').length,
            cards,
        };
    }""")
    page.close()

    assert orphans_before == 2, "результаты без вызова обязаны быть видны сразу"
    assert rendered["orphansAfter"] == 0, "приехавший вызов обязан забрать свою сироту"
    cards = rendered["cards"]
    id_a, id_b = f"{base_id}-a", f"{base_id}-b"
    assert set(cards) == {id_a, id_b}
    assert "SPLIT-RESULT-A" in cards[id_a]
    assert "SPLIT-RESULT-B" not in cards[id_a]
    assert "SPLIT-RESULT-B" in cards[id_b]
    assert "SPLIT-RESULT-A" not in cards[id_b]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_notify_user_call_is_highlighted_and_navigable_from_the_timeline(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    """#241: оркестратор зовёт юзера только `notify_user`, и это надо находить глазами.

    Форма строки — контракт `back`: обычный вызов тула, без новых полей и без нового API.
    """
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    reason = "кеш падает 93.6% → 15%"
    page.evaluate(
        """reason => {
        // Рядом идёт обычная пара вызов/результат: подсветка не должна её задеть.
        addChatEntry('tool', 'Bash: {"command":"echo NEIGHBOUR"}', null, null,
            {id:33001, tool_use_id:'toolu_neighbour'});
        addChatEntry('tool_result', 'NEIGHBOUR-RESULT', null, null,
            {id:33002, tool_use_id:'toolu_neighbour'});
        addChatEntry(
            'tool',
            `mcp__orchestra__notify_user: ${JSON.stringify({reason})}`,
            '2026-08-13T12:00:00+00:00',
            null,
            {id:33003, tool_use_id:'toolu_notify241'},
        );
    }""",
        reason,
    )
    page.evaluate("expandFixtureToolSteps()")
    # Свой потолок с диагнозом: без него пропажа зова из списка падает молчаливым
    # 30-секундным таймаутом и не говорит, ЧТО именно сломалось.
    try:
        # Ждать надо ОБА признака. Счётчик в списке зовов и карточка в чате рисуются
        # разными путями, поэтому «счётчик уже 🔔 1» НЕ означает «карточка в DOM».
        # Под нагрузкой карточка отстаёт, `chat.querySelector(...)` отдаёт null, и
        # следующий `getComputedStyle(card)` падает
        # `TypeError: Failed to execute 'getComputedStyle' on 'Window': parameter 1 is
        # not of type 'Element'` — то есть тест ронял сам себя гонкой, а не ловил дефект.
        # В одиночку он проходил за 15.5 с и потому выглядел исправным.
        page.wait_for_function(
            """() => document.querySelector('#chat-notify-count')?.textContent === '🔔 1'
                && document.querySelector('#chat [data-tool-use-id="toolu_notify241"]')
                && document.querySelector('#chat [data-tool-use-id="toolu_neighbour"]')
                && document.querySelector('#chat-timeline-track .is-notify')""",
            timeout=5000,
        )
    except PlaywrightTimeout:
        actual = page.evaluate(
            """() => [document.querySelector('#chat-notify-count')?.textContent,
                document.querySelectorAll('#chat-timeline-track .is-notify').length,
                !!document.querySelector('#chat [data-tool-use-id="toolu_notify241"]'),
                !!document.querySelector('#chat [data-tool-use-id="toolu_neighbour"]')]"""
        )
        page.close()
        pytest.fail(
            f"зов не попал в список: счётчик={actual[0]!r}, меток={actual[1]}, "
            f"карточка зова={actual[2]}, карточка соседа={actual[3]}"
        )

    state = page.evaluate("""() => {
        const chat = document.querySelector('#chat');
        const card = chat.querySelector('[data-tool-use-id="toolu_notify241"]');
        const neighbour = chat.querySelector('[data-tool-use-id="toolu_neighbour"]');
        const marker = document.querySelector('#chat-timeline-track .is-notify');
        const nav = document.querySelector('#chat-notify-nav');
        return {
            cardHighlighted: card.classList.contains('chat-notify-user'),
            cardText: card.innerText,
            navKind: card.dataset.chatNavKind,
            navLabel: card.dataset.chatNavLabel,
            markers: document.querySelectorAll('#chat-timeline-track .is-notify').length,
            markerTitle: marker?.title || '',
            navHidden: nav.classList.contains('hidden'),
            navDisabled: document.querySelector('#chat-notify-next').disabled,
            neighbourText: neighbour.innerText,
            neighbourHighlighted: neighbour.classList.contains('chat-notify-user'),
            orphans: chat.querySelectorAll('[data-unmatched-tool-result]').length,
        };
    }""")

    assert state["cardHighlighted"], "зов обязан быть выделен в потоке"
    assert reason in state["cardText"], state["cardText"]
    assert '{"reason"' not in state["cardText"], "сырой JSON юзеру не нужен"
    # Список: своя метка на дорожке, счётчик и работающая навигация.
    assert state["navKind"] == "notify"
    assert state["markers"] == 1
    assert reason in state["navLabel"] and reason in state["markerTitle"]
    assert state["navHidden"] is False
    assert state["navDisabled"] is False

    # Соседняя пара цела — корреляция важнее подсветки.
    assert "NEIGHBOUR-RESULT" in state["neighbourText"]
    assert state["neighbourHighlighted"] is False
    assert state["orphans"] == 0

    page.click("#chat-notify-next")
    jumped = page.evaluate("""() => {
        const marker = document.querySelector('#chat-timeline-track .is-notify');
        const card = document.querySelector('#chat [data-tool-use-id="toolu_notify241"]');
        const box = card.getBoundingClientRect();
        const chatBox = document.querySelector('#chat').getBoundingClientRect();
        return {
            active: marker.classList.contains('is-active'),
            inView: box.top < chatBox.bottom && box.bottom > chatBox.top,
        };
    }""")
    page.close()
    assert jumped["active"], "клик по навигации обязан подсветить метку"
    assert jumped["inView"], "клик обязан привести зов во вьюпорт"


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_notify_nav_hides_itself_when_no_calls_are_present(dashboard_browser: Browser, compact_mode: bool):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    page.evaluate("() => initChatTimeline()")
    page.evaluate("""() => {
        addChatEntry('tool', 'Bash: {"command":"echo PLAIN"}', null, null, {id:34001, tool_use_id:'toolu_plain'});
    }""")
    page.wait_for_function("() => document.querySelector('#chat-timeline-track')?.children.length >= 1")
    state = page.evaluate("""() => ({
        navHidden: document.querySelector('#chat-notify-nav').classList.contains('hidden'),
        count: document.querySelector('#chat-notify-count').textContent,
        markers: document.querySelectorAll('#chat-timeline-track .is-notify').length,
    })""")
    page.close()
    assert state["navHidden"] is True, "без зовов полоса навигации занимала бы место впустую"
    assert state["count"] == "🔔 0"
    assert state["markers"] == 0


# Дословный отказ сервера на время перезапуска: `mutating_admission_verdict`, app/main.py:138.
_RESTART_REFUSAL = {
    "error": {
        "allowed": False,
        "retryable": True,
        "outcome_unknown": False,
        "code": "restart_pending",
        "message": "Orchestra is restarting; this call was refused before any side effect.",
    }
}


def _open_restart_page(browser: Browser) -> tuple[Page, dict]:
    """Дашборд с управляемыми ответами API.

    `send_refused` — отказ `restart_pending` на отправку; `server_down` — сервис ушёл
    (это делает перезапуск, и уходит он для ВСЕХ запросов сразу, а не только для одного
    маршрута: `_onServerOk` из соседнего успешного ответа обнуляет счётчик отказов и
    оверлей не появляется вовсе — поймано первым прогоном); `restart_header` — заголовок
    серверной части #269.
    """
    page = browser.new_page()
    _route_frontend_sources(page)
    state = {
        "send_refused": True,
        "server_down": False,
        "restart_header": None,
        "restart_error": None,
    }

    def api_route(route):
        url = route.request.url
        if state["server_down"]:
            route.fulfill(status=502, content_type="text/plain", body="bad gateway")
            return
        if re.search(r"/api/sessions/[^/]+/send", url):
            if state["send_refused"]:
                route.fulfill(status=503, content_type="application/json",
                              body=json.dumps(_RESTART_REFUSAL))
            else:
                route.fulfill(status=200, content_type="application/json",
                              body='{"ok": true}')
            return
        if url.split("?")[0].endswith("/api/models") and (
            state["restart_header"] is not None or state["restart_error"] is not None
        ):
            response = route.fetch()
            headers = dict(response.headers)
            if state["restart_header"] is not None:
                headers["X-Orchestra-Restarting"] = state["restart_header"]
            if state["restart_error"] is not None:
                headers["X-Orchestra-Restart-Error"] = state["restart_error"]
            route.fulfill(response=response, headers=headers)
            return
        route.continue_()

    page.route(re.compile(r"/api/"), api_route)
    _goto_dashboard(page)
    page.wait_for_function("() => typeof sendChat === 'function' && selectedAgent")
    return page, state


def test_restart_button_shows_current_attempt_failure(dashboard_browser: Browser, request):
    """Текущая неудачная попытка видна сразу; следующий клик для диагноза не нужен."""
    page = _open_tool_correlation_page(dashboard_browser, compact_mode=False)
    request.addfinalizer(page.close)
    page.set_default_timeout(8000)
    reason = "2 mutating tool calls still in flight"
    restart_requests = []

    def restart_route(route):
        restart_requests.append(route.request.url)
        route.fulfill(
            status=409,
            content_type="application/json",
            body=json.dumps({"detail": {"phase": "preparation", "reason": reason}}),
        )

    page.route("**/api/restart*", restart_route)
    page.wait_for_function("() => typeof restartServer === 'function'", timeout=8000)

    page.click("#settings-btn")
    page.click("#restart-btn")
    page.wait_for_function(
        "() => (document.querySelector('#connection-banner .connection-detail')?.textContent || '')"
        ".includes('2 mutating tool calls still in flight')",
        timeout=8000,
    )
    state = page.evaluate("""() => ({
        notice: document.querySelector('#connection-banner').textContent,
        disabled: document.querySelector('#restart-btn').disabled,
        label: document.querySelector('#restart-btn').textContent,
    })""")
    assert restart_requests, "restart button did not issue the API request"
    assert reason in state["notice"], {"notice": state["notice"], "requests": restart_requests}
    assert state["disabled"] is False, "после отказа кнопку можно нажать снова"
    assert state["label"] == "⟳"


def test_restart_button_shows_journal_loss_before_reboot(dashboard_browser: Browser, request):
    """Успешный рестарт не прячет потерянный журнал за общим `scheduled`."""
    page = _open_tool_correlation_page(dashboard_browser, compact_mode=False)
    request.addfinalizer(page.close)
    page.set_default_timeout(8000)
    reason = "OperationalError: database is locked"
    restart_requests = []

    def restart_route(route):
        restart_requests.append(route.request.url)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "ok": True,
                "scheduled": True,
                "journal_loss": {
                    "ok": False,
                    "phase": "session_db",
                    "reason": reason,
                },
            }),
        )

    page.route("**/api/restart*", restart_route)
    page.wait_for_function("() => typeof restartServer === 'function'", timeout=8000)

    page.click("#settings-btn")
    page.click("#restart-btn")
    try:
        page.wait_for_function(
            "() => (document.querySelector('#connection-banner .connection-detail')?.textContent || '')"
            ".includes('OperationalError: database is locked')",
            timeout=8000,
        )
    except PlaywrightTimeout:
        state = page.evaluate("""() => ({
            phase: document.querySelector('#connection-banner')?.dataset.phase || '',
            detail: document.querySelector('#connection-banner .connection-detail')?.textContent || '',
            buttonDisabled: document.querySelector('#restart-btn')?.disabled,
        })""")
        pytest.fail(f"journal loss did not reach the UI; requests={restart_requests}, state={state}")
    notice = page.locator("#connection-banner").inner_text()

    assert restart_requests, "restart button did not issue the API request"
    assert reason in notice, {"notice": notice, "requests": restart_requests}


def test_restart_signal_failure_reaches_frontend_on_heartbeat(dashboard_browser: Browser):
    """Ошибка после POST-ответа приходит существующим heartbeat, а кнопка оживает."""
    page, state = _open_restart_page(dashboard_browser)
    reason = "synthetic signal failure"
    page.evaluate("""() => {
        const btn = document.querySelector('#restart-btn');
        btn.disabled = true;
        btn.textContent = '⏳';
    }""")
    state["restart_error"] = quote(reason, safe="")

    page.wait_for_function(
        "() => (document.querySelector('#connection-banner')?.textContent || '').includes('synthetic signal failure')",
        timeout=15000,
    )
    visible = page.evaluate("""() => ({
        notice: document.querySelector('#connection-banner').textContent,
        disabled: document.querySelector('#restart-btn').disabled,
        label: document.querySelector('#restart-btn').textContent,
    })""")
    page.close()

    assert reason in visible["notice"]
    assert visible["disabled"] is False
    assert visible["label"] == "⟳"


def test_connection_state_confirms_external_restart_by_process_generation(
    dashboard_browser: Browser,
):
    page, _state = _open_restart_page(dashboard_browser)
    page.wait_for_function("() => typeof Connection?.observe === 'function'")
    state = page.evaluate("""() => {
        localStorage.setItem('orchestra_server_generation', 'generation-old');
        Connection.state.generation = 'generation-old';
        Connection.fail('/api/files', new TypeError('Failed to fetch'), 3);
        const before = {
            phase: Connection.state.phase,
            text: document.querySelector('#connection-banner')?.textContent || '',
        };
        const response = new Response('{}', {status: 200, headers: {
            'X-Orchestra-Restarting': '0',
            'X-Orchestra-Generation': 'generation-new',
            'X-Orchestra-Started-At': new Date().toISOString(),
        }});
        Connection.observe(response, '/api/models');
        return {
            before,
            after: {
                phase: Connection.state.phase,
                text: document.querySelector('#connection-banner')?.textContent || '',
                generation: Connection.state.generation,
            },
        };
    }""")
    page.close()

    assert state["before"]["phase"] == "offline"
    assert state["after"]["phase"] == "recovering"
    assert state["after"]["generation"] == "generation-new"


def test_restart_owns_one_status_and_suppresses_component_diagnoses(
    dashboard_browser: Browser,
):
    page, _state = _open_restart_page(dashboard_browser)
    page.wait_for_function("() => typeof Connection?.set === 'function'")
    state = page.evaluate("""() => {
        Connection.set('restarting', {reason: 'restart confirmed'});
        Connection.fail('/api/files', new DOMException('signal timed out', 'TimeoutError'), 3);
        Connection.stale('sessions', Date.now() - 120000);
        _usageError = true;
        renderUsageBar();
        QuotaPanel.setErrorForTest('нет данных — quota-map request failed');
        return {
            bannerCount: document.querySelectorAll('#connection-banner:not(.hidden)').length,
            phase: document.querySelector('#connection-banner')?.dataset.phase || '',
            legacyNetBanner: !!document.querySelector('#net-fail-banner'),
            staleStrip: !!document.querySelector('#stale-notice-strip'),
            usageFreshness: document.querySelector('#usage-freshness')?.textContent || '',
            quotaSummary: document.querySelector('#quota-lines .ql-sum')?.textContent || '',
        };
    }""")
    page.close()

    assert state["bannerCount"] == 1
    assert state["phase"] == "restarting"
    assert state["legacyNetBanner"] is False
    assert state["staleStrip"] is False
    assert state["usageFreshness"] == ""
    assert "quota-map request failed" not in state["quotaSummary"]


def test_connection_recovery_refreshes_every_visible_data_surface(
    dashboard_browser: Browser,
):
    page, _state = _open_restart_page(dashboard_browser)
    page.wait_for_function("() => typeof Connection?.set === 'function'")
    calls = page.evaluate("""async () => {
        const calls = {};
        const hit = name => { calls[name] = (calls[name] || 0) + 1; };
        Connection.resetForTest();
        selectedAgent = 'restart-probe';
        currentScope = '/restart-probe';
        _showChatFor = async () => { hit('chat'); };
        refreshSessions = async () => { hit('sessions'); };
        loadOrchestrators = async () => { hit('orchestrators'); };
        loadModels = async () => { hit('models'); };
        refreshOpenFolders = async () => { hit('files'); };
        fetchUsage = async () => { hit('usage'); };
        QuotaPanel.fetch = async () => { hit('quota'); };
        Connection.set('recovering', {reason: 'restart confirmed'});
        await Connection.recover();
        return {calls, phase: Connection.state.phase};
    }""")
    page.close()

    assert calls["calls"] == {
        "chat": 1,
        "sessions": 1,
        "orchestrators": 1,
        "models": 1,
        "files": 1,
        "usage": 1,
        "quota": 1,
    }
    assert calls["phase"] == "online"


def test_chat_transient_state_has_one_complete_reset_owner(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    state = page.evaluate("""() => {
        localMessages.add('local');
        pendingUserMsgs = ['pending'];
        pendingBubble = document.createElement('div');
        _finalizedBubble = document.createElement('div');
        uiDebounceTimer = setTimeout(() => {}, 60000);
        streamBubble = document.createElement('div');
        streamContent = 'stream';
        streamPending = 'pending-stream';
        _streamDeferredFinal = {text: 'final'};
        _lastFinalizedStreamText = 'old-final';
        _codexThinkingLive = document.createElement('div');
        _codexThinkingKey = 'thinking';
        resetChatTransientState();
        return {
            local: localMessages.size,
            pending: pendingUserMsgs.length,
            pendingBubble: pendingBubble === null,
            finalizedBubble: _finalizedBubble === null,
            debounce: uiDebounceTimer === null,
            streamBubble: streamBubble === null,
            streamContent,
            streamPending,
            deferred: _streamDeferredFinal === null,
            lastFinal: _lastFinalizedStreamText,
            thinking: _codexThinkingLive === null && _codexThinkingKey === '',
        };
    }""")
    page.close()

    assert state == {
        "local": 0,
        "pending": 0,
        "pendingBubble": True,
        "finalizedBubble": True,
        "debounce": True,
        "streamBubble": True,
        "streamContent": "",
        "streamPending": "",
        "deferred": True,
        "lastFinal": "",
        "thinking": True,
    }


def test_user_message_stays_before_agent_entries_arriving_during_stream(
    dashboard_browser: Browser,
):
    """#527 + V-1520: a user bubble stays before later agent entries AND below already-streamed text."""
    page = _open_chat_snapshot_page(dashboard_browser)
    page.wait_for_timeout(2000)
    page.evaluate("""() => {
        resetChatTransientState();
        document.querySelector('#chat').replaceChildren();
        addChatEntry('stream', 'AGENT-STREAMING');
        pendingUserMsgs = ['USER-DURING-STREAM'];
        showPendingBubble();
    }""")
    page.evaluate("""() => addChatEntry('status', 'AGENT-AFTER-USER')""")

    order = page.evaluate("""() => [...document.querySelector('#chat').children].map(node => ({
        kind: node.classList.contains('chat-user') ? 'user'
            : node.classList.contains('chat-bot') ? 'stream' : 'agent',
        streaming: node.classList.contains('streaming'),
        text: node.textContent,
    }))""")
    assert [entry["kind"] for entry in order] == ["stream", "user", "agent"], order
    assert order[0]["streaming"] is False and "AGENT-STREAMING" in order[0]["text"]
    assert order[1]["text"].startswith("USER-DURING-STREAM")
    assert "AGENT-AFTER-USER" in order[2]["text"]
    page.close()


_NOTIFY_AGENT = "notify-268-probe"
_NOTIFY_SESSION = "sess-268"
_LEGACY_TURN_MARKER = "[[ORCHESTRA:SILENT_TURN]]"


def _notify_stub(permission: str) -> str:
    """Подменяем Notification: настоящее системное окно из headless не наблюдаемо."""
    return f"""
    window.__notifications = [];
    window.__permissionRequests = 0;
    class FakeNotification {{
        static permission = '{permission}';
        static requestPermission() {{
            window.__permissionRequests++;
            FakeNotification.permission = 'granted';
            return Promise.resolve('granted');
        }}
        constructor(title, options) {{
            this.title = title;
            this.options = options || {{}};
            window.__notifications.push({{title, body: this.options.body,
                tag: this.options.tag, requireInteraction: !!this.options.requireInteraction}});
        }}
        close() {{}}
    }}
    window.Notification = FakeNotification;
    """


def _notify_row(log_id: int, reason: str) -> dict:
    """Форма строки — контракт `back` из #241: обычный вызов тула, без новых полей."""
    return {
        "id": log_id,
        "type": "tool",
        "content": "mcp__orchestra__notify_user: "
        + json.dumps({"reason": reason}, ensure_ascii=False),
        "ts": "2026-08-13T12:00:00+00:00",
        "session_id": _NOTIFY_SESSION,
        "tool_use_id": f"toolu_call{log_id}",
    }


def _legacy_turn_row(log_id: int, row_type: str = "text", content: str | None = None) -> dict:
    return {
        "id": log_id,
        "type": row_type,
        "content": _LEGACY_TURN_MARKER if content is None else content,
        "ts": "2026-08-16T12:00:00+00:00",
        "session_id": _NOTIFY_SESSION,
    }


def test_legacy_turn_marker_is_visible_in_history(
    dashboard_browser: Browser,
):
    rows = [
        _legacy_turn_row(51001),
        _legacy_turn_row(51002, content=f" {_LEGACY_TURN_MARKER}"),
        _legacy_turn_row(51003, content=f"{_LEGACY_TURN_MARKER}\n"),
        _legacy_turn_row(51004, content=f"prefix {_LEGACY_TURN_MARKER}"),
        _legacy_turn_row(51005, content=f"{_LEGACY_TURN_MARKER} suffix"),
        _legacy_turn_row(51006, content=_LEGACY_TURN_MARKER.replace("TURN", "TURN_")),
        _legacy_turn_row(51007, "user_message"),
        _legacy_turn_row(51008, "error"),
        _legacy_turn_row(51009, "status", "turn ended"),
    ]
    page, _ = _open_notify_stream_page(
        dashboard_browser,
        "granted",
        history_rows=rows,
        stream_pages=[[]],
        stable_sse=True,
    )
    try:
        state = page.wait_for_function("""() => {
            const ids = [...document.querySelectorAll('#chat [data-chat-log-id]')]
                .map(node => node.dataset.chatLogId);
            if (!ids.includes('51009')) return false;
            return {ids,
                lastId: chatLogs['notify-268-probe']?.lastId};
        }""", timeout=8000).json_value()
    finally:
        page.close()

    assert {str(row_id) for row_id in range(51001, 51010)} <= set(state["ids"]), (
        "exact text, variants, user_message/error, and status rows "
        "must remain visible"
    )
    assert state["lastId"] == 51009, "history cursor must advance across all rows"


def test_legacy_turn_marker_is_visible_in_live_sse(
    dashboard_browser: Browser,
):
    page, stream_calls = _open_notify_stream_page(
        dashboard_browser,
        "granted",
        history_rows=[],
        stream_pages=[[
            _legacy_turn_row(52001),
            _legacy_turn_row(52002, content=f" {_LEGACY_TURN_MARKER}"),
            _legacy_turn_row(52003, "status", "turn ended"),
        ]],
    )
    try:
        state = page.wait_for_function("""() => {
            const ids = [...document.querySelectorAll('#chat [data-chat-log-id]')]
                .map(node => node.dataset.chatLogId);
            if (!ids.includes('52003')) return false;
            return {ids, lastId: chatLogs['notify-268-probe']?.lastId};
        }""", timeout=8000).json_value()
    finally:
        page.close()

    assert stream_calls, "live SSE route must have been exercised"
    assert "52001" in state["ids"], "exact marker must get a live bubble"
    assert "52002" in state["ids"], "near-match live text must remain visible"
    assert "52003" in state["ids"], "turn ended telemetry must remain visible"
    assert state["lastId"] == 52003, "SSE cursor must advance across all rows"


def test_dashboard_polling_pauses_hidden_and_resumes_after_visibility_and_online(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    page.add_init_script("""() => {
        window.EventSource = class StableEventSource {
            constructor(url) { this.url = url; this.readyState = 1; }
            close() { this.readyState = 2; }
        };
    }""")
    _route_frontend_sources(page)
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _pollRegister === 'function'")
    page.evaluate("""() => {
        _pollStop('oracle-301');
        window.__pollHits301 = 0;
        _pollRegister('oracle-301', () => { window.__pollHits301++; }, 30);
    }""")
    try:
        page.wait_for_function("() => window.__pollHits301 >= 2", timeout=5000)
        active_hits = page.evaluate("() => window.__pollHits301")

        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
            window.__hiddenPollHits301 = 0;
            _pollRegister('hidden-oracle-301', () => { window.__hiddenPollHits301++; }, 30);
        }""")
        page.wait_for_timeout(300)
        hidden_hits = page.evaluate("() => window.__pollHits301")
        hidden_registered_hits = page.evaluate("() => window.__hiddenPollHits301")

        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: false});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function(
            f"() => window.__pollHits301 > {hidden_hits}", timeout=5000
        )
        visible_again_hits = page.evaluate("() => window.__pollHits301")

        page.evaluate("""() => {
            Object.defineProperty(navigator, 'onLine', {configurable: true, value: false});
            window.dispatchEvent(new Event('offline'));
        }""")
        page.wait_for_timeout(300)
        offline_hits = page.evaluate("() => window.__pollHits301")

        page.evaluate("""() => {
            Object.defineProperty(navigator, 'onLine', {configurable: true, value: true});
            window.dispatchEvent(new Event('online'));
        }""")
        page.wait_for_function(
            f"() => window.__pollHits301 > {offline_hits}", timeout=5000
        )
    finally:
        page.close()

    assert hidden_hits <= active_hits + 1, "hidden tab must not spend polling ticks"
    assert hidden_registered_hits == 0, "hidden tab must not start a newly registered poller"
    assert visible_again_hits > hidden_hits, "visibility return must resume polling"
    assert offline_hits <= visible_again_hits + 1, "offline browser must pause polling"


def test_dashboard_polling_coalesces_same_inflight_request(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    _route_frontend_sources(page)
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _pollCoalesce === 'function'")
    try:
        result = page.evaluate("""async () => {
            window.__coalesceRuns301 = 0;
            const fn = async () => {
                window.__coalesceRuns301++;
                await new Promise(resolve => setTimeout(resolve, 50));
                return 'same-result';
            };
            const [a, b] = await Promise.all([
                _pollCoalesce('oracle-dedup-301', fn),
                _pollCoalesce('oracle-dedup-301', fn),
            ]);
            return {runs: window.__coalesceRuns301, a, b};
        }""")
    finally:
        page.close()

    assert result == {"runs": 1, "a": "same-result", "b": "same-result"}


def test_dashboard_polling_scheduler_coalesces_wake_and_file_failure_backoff(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    page.add_init_script("""() => {
        window.EventSource = class StableEventSource {
            constructor(url) { this.url = url; this.readyState = 1; }
            close() { this.readyState = 2; }
        };
    }""")
    _route_frontend_sources(page)
    file_mode = {"value": "ok"}

    def api_route(route):
        path = route.request.url.split("?", 1)[0].split("/api", 1)[-1]
        path = "/api" + path
        if path == "/api/files":
            if file_mode["value"] == "503":
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": "temporary file service failure"}),
                )
                return
            if file_mode["value"] == "timeout":
                return
            payload = [{"path": "/tmp/fe-scope/ok.txt", "name": "ok.txt", "is_dir": False}]
        elif path == "/api/orchestrators":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope"}]
        elif path == "/api/sessions":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope", "status": "idle", "model": "claude-opus-5[1m]"}]
        elif path == "/api/stats":
            payload = {"active": 0, "total_sessions": 1, "total_cost_usd": 0}
        elif path == "/api/models":
            payload = {"models": [], "proxy_connected": False}
        elif path.endswith("/stream"):
            route.fulfill(status=200, content_type="text/event-stream", body="")
            return
        elif path.endswith("/logs"):
            payload = []
        elif path.endswith("/context"):
            payload = {"percentage": 0, "total_tokens": 0, "max_tokens": 1}
        elif path == "/api/logs/sync":
            payload = {"logs": [], "max_log_id": 0, "live_sessions": []}
        else:
            payload = {}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    page.route(re.compile(r"/api/"), api_route)
    _goto_dashboard(page)
    try:
        page.wait_for_function("() => selectedAgent === 'fe-orch'", timeout=8000)
        page.evaluate("""() => {
            _pollStop('scheduler-oracle-301');
            window.__schedulerCalls301 = 0;
            window.__releaseScheduler301 = null;
            _pollRegister('scheduler-oracle-301', () => {
                window.__schedulerCalls301++;
                return new Promise(resolve => { window.__releaseScheduler301 = resolve; });
            }, 30);
        }""")
        page.wait_for_function("() => window.__schedulerCalls301 === 1", timeout=5000)
        page.evaluate("""() => {
            for (let i = 0; i < 8; i++) {
                document.dispatchEvent(new Event('visibilitychange'));
                window.dispatchEvent(new Event('online'));
            }
        }""")
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__schedulerCalls301") == 1
        page.evaluate("() => window.__releaseScheduler301()")
        page.wait_for_function("() => window.__schedulerCalls301 === 2", timeout=5000)
        page.evaluate("() => _pollStop('scheduler-oracle-301')")

        page.evaluate("() => switchLeftTab('files')")
        page.wait_for_function(
            "() => document.querySelector('#file-tree')?.innerText.includes('ok.txt')",
            timeout=5000,
        )
        file_mode["value"] = "503"
        page.evaluate("""() => {
            _pollStop('files');
            _pollRegister('files', refreshOpenFolders, 10000);
        }""")
        page.wait_for_function(
            "() => (_pollFailures.get('files') || 0) > 0", timeout=5000
        )
        file_state = page.evaluate("""() => ({
            failures: _pollFailures.get('files') || 0,
            nextDelay: _pollDelay('files', 10000),
            treeText: document.querySelector('#file-tree')?.innerText || '',
        })""")
        page.evaluate("""() => {
            _pollStop('files');
            _pollFailures.delete('files');
            window.__pollDelays301 = [];
            const nativeSetTimeout = window.setTimeout;
            window.setTimeout = (fn, ms, ...args) => {
                if (ms >= 10000) window.__pollDelays301.push(ms);
                return nativeSetTimeout(fn, ms, ...args);
            };
            const nativeFetch = window.fetch;
            window.fetch = (url, options = {}) => {
                if (!String(url).includes('/api/files')) return nativeFetch(url, options);
                return new Promise((resolve, reject) => {
                    const signal = options.signal;
                    if (signal?.aborted) {
                        reject(new DOMException('timed out', 'TimeoutError'));
                        return;
                    }
                    signal?.addEventListener('abort', () => {
                        reject(new DOMException('timed out', 'TimeoutError'));
                    }, {once: true});
                });
            };
        }""")
        file_mode["value"] = "timeout"
        page.evaluate("() => _pollRegister('files', refreshOpenFolders, 10000)")
        page.wait_for_function(
            "() => (_pollFailures.get('files') || 0) > 0 "
            "&& window.__pollDelays301.some(delay => delay > 10000)",
            timeout=30000,
        )
        timeout_state = page.evaluate("""() => ({
            failures: _pollFailures.get('files') || 0,
            delays: window.__pollDelays301,
            treeText: document.querySelector('#file-tree')?.innerText || '',
        })""")
    finally:
        page.close()

    assert file_state["failures"] >= 1
    assert file_state["nextDelay"] > 10000
    assert "ok.txt" in file_state["treeText"]
    assert timeout_state["failures"] >= 1
    assert any(delay > 10000 for delay in timeout_state["delays"])
    assert "ok.txt" in timeout_state["treeText"]


def test_dashboard_polling_resume_refreshes_status_after_hidden(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    page.add_init_script("""() => {
        window.EventSource = class StableEventSource {
            constructor(url) { this.url = url; this.readyState = 1; }
            close() { this.readyState = 2; }
        };
    }""")
    _route_frontend_sources(page)
    status = {"value": "idle"}

    def api_route(route):
        path = route.request.url.split("?", 1)[0].split("/api", 1)[-1]
        path = "/api" + path
        if path == "/api/orchestrators":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope"}]
        elif path == "/api/sessions":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope", "status": status["value"], "model": "claude-opus-5[1m]"}]
        elif path == "/api/stats":
            payload = {"active": 0, "total_sessions": 1, "total_cost_usd": 0}
        elif path == "/api/models":
            payload = {"models": [], "proxy_connected": False}
        elif path.endswith("/stream"):
            route.fulfill(status=200, content_type="text/event-stream", body="")
            return
        elif path.endswith("/logs"):
            payload = []
        elif path.endswith("/context"):
            payload = {"percentage": 0, "total_tokens": 0, "max_tokens": 1}
        elif path == "/api/logs/sync":
            payload = {"logs": [], "max_log_id": 0, "live_sessions": []}
        else:
            payload = {}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    page.route(re.compile(r"/api/"), api_route)
    _goto_dashboard(page)
    try:
        page.wait_for_function("() => selectedAgent === 'fe-orch'", timeout=8000)
        page.wait_for_function(
            "() => document.querySelector('[data-session-id=\"fe-orch-id\"]')?.innerText.includes('idle')",
            timeout=8000,
        )
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        status["value"] = "running"
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: false});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function(
            "() => document.querySelector('[data-session-id=\"fe-orch-id\"]')?.innerText.includes('running')",
            timeout=8000,
        )
    finally:
        page.close()


def test_hidden_dashboard_stops_polling_and_resumes_when_visible(
    dashboard_browser: Browser,
):
    """Скрытая вкладка не опрашивает сервер, видимая опрашивает.

    Прежняя версия (`test_dashboard_polling_equivalent_twelve_minutes_before_after`)
    сравнивала ветку с `main` по числу запросов за 12 симулированных минут на 100-кратных
    часах. Как замер она негодна (#197: `before_total` гулял 1456–2242 на НЕИЗМЕННОМ коде,
    регрессия объявлялась 2 раза из 3), а как тест — неисполнима в CI: локально 29.50 с
    при `--timeout=30`, на раннере выходила за бюджет, и pytest-timeout срабатывал посреди
    живого Playwright, оставляя `chrome-headless-shell` и вешая шард целиком на 27+ минут.
    Здесь от неё осталось ЗАЩИЩАЕМОЕ свойство без временнóго утверждения: механизм опроса
    выключается при скрытой вкладке и включается обратно. Ожидания событийные
    (`wait_for_function`), фиксированных пауз нет вовсе.
    """
    page = dashboard_browser.new_page()
    counts: dict[str, int] = {}
    polling_paths = {"/api/models", "/api/sessions", "/api/stats", "/api/orchestrators"}

    def api_route(route):
        path = route.request.url.split("?", 1)[0].split("/api", 1)[-1]
        path = "/api" + path
        if path in polling_paths:
            counts[path] = counts.get(path, 0) + 1
        if path.endswith("/stream"):
            route.fulfill(status=200, content_type="text/event-stream", body="")
            return
        if path == "/api/orchestrators":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope"}]
        elif path == "/api/sessions":
            payload = [{"id": "fe-orch-id", "name": "fe-orch", "scope": "/tmp/fe-scope",
                        "status": "idle", "model": "claude-opus-5[1m]"}]
        elif path == "/api/stats":
            payload = {"active": 0, "total_sessions": 1, "total_cost_usd": 0}
        elif path == "/api/models":
            payload = {"models": [], "proxy_connected": False}
        elif path.endswith("/logs"):
            payload = []
        else:
            payload = []
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    try:
        page.add_init_script("""
            window.EventSource = class StableEventSource {
                constructor(url) { this.url = url; this.readyState = 1; }
                close() { this.readyState = 2; }
            };
        """)
        _route_frontend_sources(page)
        page.route(re.compile(r"/api/"), api_route)
        _goto_dashboard(page)
        page.wait_for_function("() => selectedAgent === 'fe-orch'", timeout=8000)

        # Положительный контроль ДО скрытия: счётчик считает, опрос идёт. Без него
        # «ноль запросов у скрытой вкладки» проходил бы и на мёртвой странице.
        page.wait_for_function(
            "() => _pollCanRun() && _pollTimers.size > 0", timeout=8000,
        )
        assert sum(counts.values()) > 0, counts

        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_function("""() => !_pollCanRun() && !refreshInProgress
            && _pollTimers.size === 0 && _pollInFlight.size === 0
        """, timeout=8000)
        assert page.evaluate("() => _pollCanRun()") is False
        assert page.evaluate("() => _pollTimers.size") == 0
        assert page.evaluate("() => _pollInFlight.size") == 0

        counts.clear()
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, value: false});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        # Опрос обязан ВЕРНУТЬСЯ — иначе проверка выше зелена на сломанной странице,
        # где опрос не работает вообще. Ожидание событийное, а не по часам.
        page.wait_for_function(
            "() => _pollCanRun() && _pollTimers.size > 0", timeout=8000,
        )
    finally:
        page.close()


def _open_notify_stream_page(
    browser: Browser,
    permission: str,
    history_rows: list[dict],
    stream_pages: list[list[dict]],
    history_status: int = 200,
    stable_sse: bool = False,
) -> tuple[Page, list[int]]:
    """Гоняем НАСТОЯЩИЙ путь: история → `_renderHistory` → `connectSSE` → onmessage.

    Прямой вызов `_maybeNotifyCall` читался бы как покрытие и им не был: мутация
    «убрать проводку в поток» осталась бы зелёной.
    """
    page = browser.new_page()
    if stable_sse:
        page.add_init_script("""
            window.EventSource = class StableEventSource {
                constructor(url) { this.url = url; this.readyState = 1; }
                close() { this.readyState = 2; }
            };
        """)
    page.add_init_script(_notify_stub(permission))
    _route_frontend_sources(page)

    history_calls: list[int] = []

    def history_route(route):
        history_calls.append(1)
        # Initial history may be requested more than once while selection settles.
        # Only a request below the initial sentinel is actual pagination.
        initial_before = f"before_id={2 ** 31 - 1}"
        rows = history_rows if initial_before in route.request.url else []
        route.fulfill(status=history_status, content_type="application/json",
                      body=json.dumps(rows, ensure_ascii=False))

    stream_calls: list[int] = []

    def stream_route(route):
        stream_calls.append(1)
        # Каждому подключению — своя порция; последняя повторяется дальше, потому что
        # поток рвётся и переподключается, а живой сервер после рестарта способен
        # переслать уже показанное.
        rows = stream_pages[min(len(stream_calls) - 1, len(stream_pages) - 1)]
        body = "".join(
            f"data: {json.dumps(row, ensure_ascii=False)}\n\n" for row in rows
        )
        route.fulfill(status=200, content_type="text/event-stream", body=body)

    # Только СВОЙ агент: страница на загрузке уже держит поток агента по умолчанию, и
    # широкий шаблон кормил бы синтетикой ещё и его — уведомление приходило бы с чужим
    # именем в заголовке (поймано первым же прогоном).
    page.route(re.compile(rf"/api/sessions/{_NOTIFY_AGENT}/logs\?"), history_route)
    page.route(re.compile(rf"/api/sessions/{_NOTIFY_AGENT}/stream\?"), stream_route)
    _goto_dashboard(page)
    # Сперва дать странице восстановить своего последнего агента: её выбор приходит
    # асинхронно и иначе перебивает наш уже после selectAgent.
    page.wait_for_function(
        "() => typeof selectAgent === 'function' && selectedAgent && currentScope && orchData.length"
    )
    page.evaluate("() => _pollStop('sessions')")
    page.evaluate("name => selectAgent(name)", _NOTIFY_AGENT)
    page.wait_for_function("name => selectedAgent === name", arg=_NOTIFY_AGENT)
    # Worker selection no longer refreshes the whole sidebar; the fresh snapshot and SSE
    # are the only chat-critical requests.
    return page, stream_calls


def test_live_call_notifies_once_while_history_and_replays_stay_silent(
    dashboard_browser: Browser,
):
    """#268: уведомление браузера на зов оркестратора — ровно одно на зов.

    Дашборд перерисовывает поток, дорисовывает историю сверху и переподключает SSE,
    поэтому одна и та же строка приходит не раз. Старые зовы из истории при загрузке
    не уведомляют вовсе: юзеру нужно свежее, а не разбор архива.
    """
    old_reason = "СТАРЫЙ ЗОВ из истории"
    live_reason = "кеш падает 93.6% → 15%"
    page, stream_calls = _open_notify_stream_page(
        dashboard_browser,
        "granted",
        history_rows=[_notify_row(41001, old_reason)],
        stream_pages=[[_notify_row(41010, live_reason)]],
    )
    try:
        page.wait_for_function("() => window.__notifications.length >= 1", timeout=8000)
    except PlaywrightTimeout:
        pytest.fail(
            f"live notify never fired: {page.evaluate('() => window.__notifications')}"
        )
    try:
        page.wait_for_function(
            "() => document.querySelectorAll('#chat .chat-notify-user').length >= 1",
            timeout=5000,
        )
    except PlaywrightTimeout:
        pytest.fail(
            "notify card never appeared after live call: count="
            f"{page.evaluate('() => document.querySelectorAll(\"#chat .chat-notify-user\").length')}"
        )

    # Reconnect is a count, not a clock. 5s sleep under module load was the flake.
    deadline = time.monotonic() + 8
    while len(stream_calls) < 2 and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    if len(stream_calls) < 2:
        pytest.fail(f"stream did not reconnect, connections={len(stream_calls)}")

    state = page.evaluate("""() => ({
        notifications: window.__notifications,
        cards: document.querySelectorAll('#chat .chat-notify-user').length,
        permissionBtn: !!document.querySelector('#chat-notify-permission'),
    })""")
    page.close()

    assert len(stream_calls) >= 2, (
        f"поток обязан был переподключиться, подключений {len(stream_calls)}"
    )
    assert len(state["notifications"]) == 1, state["notifications"]
    notification = state["notifications"][0]
    assert notification["body"] == live_reason
    assert _NOTIFY_AGENT in notification["title"], notification["title"]
    assert notification["tag"] == "orchestra-call-41010"
    assert notification["requireInteraction"] is True
    assert old_reason not in json.dumps(state["notifications"], ensure_ascii=False), (
        "зов из истории приехал бы уведомлением при каждой перезагрузке страницы"
    )
    assert state["cards"] >= 1, "подсветка зова из #241 обязана остаться живой"
    assert state["permissionBtn"] is False, "разрешение уже есть — кнопке неоткуда взяться"


def test_history_failure_is_fail_loud_and_never_streams_archive_row_by_row(
    dashboard_browser: Browser,
):
    """A failed snapshot must not resurrect the exact stale/SSE staircase being fixed."""
    page, stream_calls = _open_notify_stream_page(
        dashboard_browser,
        "granted",
        history_rows=[],
        stream_pages=[
            [_notify_row(43001, "АРХИВНЫЙ зов из пачки потока")],
            [_notify_row(43010, "живой зов после взвода")],
        ],
        history_status=500,
    )
    page.wait_for_function(
        "() => document.querySelector('#connection-banner')?.dataset.phase === 'degraded'",
        timeout=20000,
    )
    state = page.evaluate("""() => ({
        notifications: window.__notifications,
        phase: document.querySelector('#connection-banner')?.dataset.phase || '',
        localError: !!document.querySelector('#chat .chat-load-error'),
        banners: document.querySelectorAll('#connection-banner:not(.hidden)').length,
    })""")
    page.close()

    assert stream_calls == []
    assert state["notifications"] == []
    assert state["phase"] == "degraded"
    assert state["localError"] is False
    assert state["banners"] == 1


def test_notification_permission_is_asked_by_click_and_never_on_load(
    dashboard_browser: Browser,
):
    """Всплывший на загрузке запрос юзер отклонит один раз — и канал потерян навсегда."""
    page, _ = _open_notify_stream_page(
        dashboard_browser,
        "default",
        history_rows=[],
        stream_pages=[[_notify_row(42010, "зов без разрешения")]],
    )
    page.wait_for_selector("#chat-notify-permission", timeout=15000)
    before = page.evaluate("""() => ({
        requests: window.__permissionRequests,
        notifications: window.__notifications.length,
    })""")
    page.click("#chat-notify-permission")
    page.wait_for_function("() => window.__permissionRequests === 1", timeout=5000)
    after = page.evaluate("""() => ({
        requests: window.__permissionRequests,
        btn: !!document.querySelector('#chat-notify-permission'),
        permission: Notification.permission,
    })""")
    page.close()

    assert before["requests"] == 0, "на загрузке разрешение не спрашиваем"
    assert before["notifications"] == 0, "без разрешения уведомление создавать нечем"
    assert after["requests"] == 1
    assert after["permission"] == "granted"
    assert after["btn"] is False, "решение принято — второй раз браузер не спросит"


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_legacy_rows_without_tool_use_id_pair_by_adjacency(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    """63.7% строк журнала старше поля `tool_use_id` и не несут его вовсе.

    Для них соседство — единственный доступный признак и он верный; exact-only
    рисовал бы «Результат без вызова» на КАЖДОЙ такой строке.
    """
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    rendered = page.evaluate("""() => {
        const chat = document.querySelector('#chat');
        addChatEntry('tool', 'Bash: {"command":"echo LEGACY-ONE"}', null, null, {id:32001});
        addChatEntry('tool_result', 'LEGACY-RESULT-ONE', null, null, {id:32002});
        addChatEntry('tool', 'Bash: {"command":"echo LEGACY-TWO"}', null, null, {id:32003});
        addChatEntry('tool_result', 'LEGACY-RESULT-TWO', null, null, {id:32004});
        expandFixtureToolSteps();
        const sel = window.compactMode
            ? '[data-compact-tool]'
            : '[data-tool-raw-name]:not([data-compact-tool])';
        return {
            orphans: chat.querySelectorAll('[data-unmatched-tool-result]').length,
            cards: [...chat.querySelectorAll(sel)].map(card => (
                window.compactMode
                    ? `${card.innerText} ${card.dataset.resultContent || ''}`
                    : card.innerText
            )),
        };
    }""")
    page.close()

    assert rendered["orphans"] == 0, "у строки без идентификатора сироты быть не может"
    cards = rendered["cards"]
    assert len(cards) == 2
    assert "LEGACY-RESULT-ONE" in cards[0] and "LEGACY-RESULT-TWO" not in cards[0]
    assert "LEGACY-RESULT-TWO" in cards[1] and "LEGACY-RESULT-ONE" not in cards[1]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_unmatched_tool_result_is_visible_and_never_attaches_to_another_call(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    rendered = page.evaluate("""() => {
        addChatEntry(
            'tool',
            'mcp__orchestra__task_create: {"title":"DO-NOT-ATTACH"}',
            null,
            null,
            {id:26011, tool_use_id:'known-call'},
        );
        addChatEntry(
            'tool_result',
            'ORPHAN-RESULT-MARKER',
            null,
            null,
            {id:26012, tool_use_id:'missing-call'},
        );
        expandFixtureToolSteps();
        const call = document.querySelector('[data-tool-use-id="known-call"]');
        const orphan = document.querySelector('[data-unmatched-tool-result]');
        return {
            callText: call.innerText,
            orphanText: orphan?.innerText || '',
            orphanId: orphan?.dataset.orphanResultFor || '',
            orphanCount: document.querySelectorAll('[data-unmatched-tool-result]').length,
        };
    }""")
    page.close()

    assert rendered["orphanCount"] == 1
    assert rendered["orphanId"] == "missing-call"
    assert "ORPHAN-RESULT-MARKER" in rendered["orphanText"]
    assert "ORPHAN-RESULT-MARKER" not in rendered["callText"]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_v1392_acp_orphan_placeholder_is_hidden_and_real_output_is_readable(
    dashboard_browser: Browser, compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode, language="ru")
    state = page.evaluate("""() => {
        const chat = document.querySelector('#chat');
        const prefix = 'acp:12345678-1234-1234-1234-123456789abc:0123456789abcdef0123456789abcdef:';
        const toolId = prefix + 'call_12345678901234567890';
        const placeholders = ['', '  \\n', '📎', '{"output": ""}', 'Tool execution was canceled.'];
        placeholders.forEach((text, i) => addChatEntry('tool_result', text, null, null, {
            id: 33001 + i, tool_use_id: i ? prefix + 'call_' + i : toolId,
            tool_is_error: i === placeholders.length - 1,
        }));
        const before = chat.innerText.trim();
        const anchor = chat.querySelector('[data-chat-log-id="33001"]');

        addChatEntry('tool_result', 'USEFUL-OUTPUT\\nsecond line <sample>', null, null,
            {id: 33006, tool_use_id: prefix + 'call_6'});
        addChatEntry('tool_result', 'Tool execution was canceled: user requested a stop', null, null,
            {id: 33007, tool_use_id: prefix + 'call_7', tool_is_error: true});
        const useful = chat.querySelector('[data-chat-log-id="33006"]');
        const remainsExpandable = useful.querySelector('summary')?.textContent.includes('USEFUL-OUTPUT')
            && useful.querySelector('details').textContent.includes('second line <sample>');

        // A hidden screenshot-shaped row still completes a call on an older page.
        addChatEntry('tool', 'fixture: {}', null, anchor, {id: 33000, tool_use_id: toolId});
        expandFixtureToolSteps();
        const text = chat.innerText;
        const call = chat.querySelector('[data-chat-log-id="33000"]');
        return {
            before, text, remainsExpandable,
            usefulCount: chat.querySelectorAll('[data-unmatched-tool-result]').length,
            adopted: anchor.isConnected && !anchor.dataset.orphanResultFor
                && (window.compactMode ? call.dataset.resultContent === '' : !call.dataset.lastTool),
        };
    }""")
    page.close()

    assert state["before"] == ""
    assert "acp:" not in state["text"]
    assert "Результат без вызова" not in state["text"]
    assert "Результат инструмента — USEFUL-OUTPUT" in state["text"]
    assert "user requested a stop" in state["text"]
    assert state["remainsExpandable"]
    assert state["usefulCount"] == 2
    assert state["adopted"]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_v1392_acp_call_suffix_pairs_in_both_orders_without_crossing_turns(
    dashboard_browser: Browser, compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    state = page.evaluate("""() => {
        const chat = document.querySelector('#chat');
        const scope = 'acp:session:turn:';
        const otherTurn = 'acp:session:other-turn:';
        const call = (id, toolId, anchor = null) =>
            addChatEntry('tool', 'fixture: {}', null, anchor, {id, tool_use_id: toolId});
        const result = (id, toolId, text) =>
            addChatEntry('tool_result', text, null, null, {id, tool_use_id: toolId});
        const card = id => chat.querySelector(`[data-chat-log-id="${id}"]`);
        const output = id => window.compactMode ? card(id).dataset.resultContent || '' : card(id).innerText;

        result(34002, scope + 'call_late', 'LATE-RESULT');
        const anchor = card(34002);
        // History prepends before a direct child; the orphan row now lives inside its group.
        call(34001, 'call_late', anchor.closest('#chat > *'));
        result(34002, scope + 'call_late', 'LATE-RESULT');

        call(34003, scope + 'call_early');
        result(34004, 'call_early', 'EARLY-RESULT');

        result(34006, 'call_raw', 'RAW-RESULT');
        call(34005, scope + 'call_raw');

        call(34007, scope + 'native:call_nested');
        result(34008, scope + 'call_nested', 'NESTED-RESULT');

        call(34009, otherTurn + 'call_scoped');
        result(34010, scope + 'call_scoped', 'SCOPED-RESULT');
        const crossTurnOrphan = Boolean(card(34010)?.dataset.orphanResultFor);
        call(34011, scope + 'native:call_scoped');

        call(34012, scope + 'call_exact');
        call(34013, scope + 'native:call_exact');
        result(34014, scope + 'call_exact', 'EXACT-RESULT');

        call(34015, scope + 'call_ambiguous');
        call(34016, otherTurn + 'call_ambiguous');
        result(34017, 'call_ambiguous', 'AMBIGUOUS-RESULT');
        expandFixtureToolSteps();
        if (window.compactMode) card(34015).click();

        return {
            outputs: [34001, 34003, 34005, 34007, 34009, 34011, 34012, 34013, 34015, 34016].map(output),
            anchorKept: anchor.isConnected && !anchor.dataset.orphanResultFor,
            crossTurnOrphan,
            orphans: [...chat.querySelectorAll('[data-unmatched-tool-result]')].map(node => node.innerText),
        };
    }""")
    page.close()

    expected = [
        "LATE-RESULT", "EARLY-RESULT", "RAW-RESULT", "NESTED-RESULT", None,
        "SCOPED-RESULT", "EXACT-RESULT", None, None, None,
    ]
    for output, marker in zip(state["outputs"], expected, strict=True):
        hits = [value for value in expected if value and value in output]
        assert hits == ([marker] if marker else [])
        if marker:
            assert output.count(marker) == 1
    assert state["anchorKept"] and state["crossTurnOrphan"]
    assert len(state["orphans"]) == 1 and "AMBIGUOUS-RESULT" in state["orphans"][0]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_load_more_keeps_tool_use_id_for_old_parallel_calls(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    page.route(
        "**/api/sessions/history-fixture/logs*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                [
                    {
                        "id": 41,
                        "type": "tool",
                        "content": 'mcp__orchestra__task_create: {"title":"OLD-A"}',
                        "ts": None,
                        "tool_use_id": "old-a",
                    },
                    {
                        "id": 42,
                        "type": "tool",
                        "content": "mcp__orchestra__list_agents: {}",
                        "ts": None,
                        "tool_use_id": "old-b",
                    },
                    {
                        "id": 43,
                        "type": "tool_result",
                        "content": "OLD-RESULT-A",
                        "ts": None,
                        "tool_use_id": "old-a",
                    },
                    {
                        "id": 44,
                        "type": "tool_result",
                        "content": "OLD-RESULT-B",
                        "ts": None,
                        "tool_use_id": "old-b",
                    },
                ]
            ),
        ),
    )
    result_by_id = page.evaluate("""async compactMode => {
        window.compactMode = compactMode;
        selectedAgent = 'history-fixture';
        currentScope = '/fixture';
        chatLogs[selectedAgent] = {lastId:100, firstId:100, initialCount:1};
        await loadMoreLogs();
        expandFixtureToolSteps();
        const selector = compactMode
            ? '[data-compact-tool]'
            : '[data-tool-use-id]:not([data-compact-tool])';
        return Object.fromEntries([...document.querySelectorAll(`#chat ${selector}`)]
            .map(card => [
                card.dataset.toolUseId,
                compactMode ? card.dataset.resultContent || '' : card.innerText,
            ]));
    }""", compact_mode)
    page.close()

    assert "OLD-RESULT-A" in result_by_id["old-a"]
    assert "OLD-RESULT-B" in result_by_id["old-b"]
    assert "OLD-RESULT-B" not in result_by_id["old-a"]
    assert "OLD-RESULT-A" not in result_by_id["old-b"]


def test_load_more_increases_visible_cards(dashboard_browser: Browser):
    """Loading older rows grows the visible history and preserves the current messages."""
    page = _open_tool_correlation_page(dashboard_browser, False)
    page.route(
        "**/api/sessions/history-fixture/logs*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                [
                    {
                        "id": 500 + i,
                        "type": "tool_result",
                        "content": f"OLDER-{i}",
                        "ts": None,
                    }
                    for i in range(1, 501)
                ]
            ),
        ),
    )
    before = page.evaluate("""() => {
        selectedAgent = 'history-fixture';
        currentScope = '/fixture';
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        const chat = document.querySelector('#chat');
        chat.replaceChildren();
        _renderHistory(selectedAgent, Array.from({length: 500}, (_, i) => ({
            id: 1000 + i, type: 'text', content: `visible-${1000 + i}`,
        })));
        chat.scrollTop = 0;
        _chatFollow = false;
        return document.querySelectorAll('#chat [data-chat-log-id]').length;
    }""")
    page.click("#load-more-btn")
    page.wait_for_function(
        f"() => document.querySelectorAll('#chat [data-chat-log-id]').length > {before}",
        timeout=10000,
    )
    after = page.evaluate("""() => {
        _chatFollow = false;
        addChatEntry('text', 'LIVE-AFTER-ARCHIVE', null, null, {id: 2001});
        const ids = [...document.querySelectorAll('#chat [data-chat-log-id]')]
            .map(node => Number(node.dataset.chatLogId));
        return {
            count: ids.length,
            keptCurrentStart: ids.includes(1000),
            keptCurrentEnd: ids.includes(1499),
            keptLive: ids.includes(2001),
        };
    }""")
    page.close()

    assert after["count"] > before, (before, after)
    assert after["keptCurrentStart"] is True
    assert after["keptCurrentEnd"] is True
    assert after["keptLive"] is True


def test_short_snapshot_offers_one_shot_previous_100_without_cache(
    dashboard_browser: Browser,
):
    page = _open_tool_correlation_page(dashboard_browser, False)
    requests: list[str] = []
    older = [
        {"id": 90 + i, "session_id": "history-id", "type": "text",
         "content": f"older-{i}", "ts": "2026-08-28T08:00:00+00:00"}
        for i in range(10)
    ]

    def history_route(route):
        requests.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(older))

    page.route("**/api/sessions/history-fixture/logs*", history_route)
    before = page.evaluate("""() => {
        selectedAgent = 'history-fixture';
        currentScope = '/fixture';
        _chatSessionId = 'history-id';
        if (eventSource) { eventSource.close(); eventSource = null; }
        const chat = document.querySelector('#chat');
        chat.replaceChildren();
        _renderHistory(selectedAgent, Array.from({length: 10}, (_, i) => ({
            id: 100 + i,
            session_id: 'history-id',
            type: 'text',
            content: `current-${i}`,
            ts: '2026-08-28T09:00:00+00:00',
        })));
        return document.querySelector('#load-more-btn')?.textContent || '';
    }""")

    page.click("#load-more-btn")
    page.wait_for_function(
        "() => (document.querySelector('#chat')?.textContent || '').includes('older-0')",
        timeout=10000,
    )
    after = page.evaluate("""() => {
        updateLoadMoreBtn();
        const hiddenAfterRefresh = !document.querySelector('#load-more-btn');
        const loaded = chatLogs['history-fixture']?.olderPageLoaded === true;
        document.querySelector('#chat').replaceChildren();
        _renderHistory('history-fixture', [{
            id: 109, session_id: 'history-id', type: 'text', content: 're-entry',
            ts: '2026-08-28T09:00:00+00:00',
        }]);
        return {
            hiddenAfterRefresh,
            loaded,
            reentryButton: document.querySelector('#load-more-btn')?.textContent || '',
        };
    }""")
    page.close()

    assert before
    assert after["hiddenAfterRefresh"] is True
    assert after["loaded"] is True
    assert after["reentryButton"] == before
    assert len(requests) == 1
    assert "before_id=100" in requests[0]
    assert "limit=100" in requests[0]
    assert "cap=16384" in requests[0]


def test_full_previous_page_keeps_offering_older_history(
    dashboard_browser: Browser,
):
    """Owner 25.09: after one «previous 100» the button vanished and older history was unreachable."""
    page = _open_tool_correlation_page(dashboard_browser, False)
    requests: list[str] = []

    def history_route(route):
        requests.append(route.request.url)
        before_id = int(route.request.url.split("before_id=")[1].split("&")[0])
        rows = [
            {"id": before_id - 100 + i, "session_id": "history-id", "type": "text",
             "content": f"older-{before_id - 100 + i}", "ts": "2026-08-28T08:00:00+00:00"}
            for i in range(100)
        ]
        route.fulfill(status=200, content_type="application/json", body=json.dumps(rows))

    page.route("**/api/sessions/history-fixture/logs*", history_route)
    page.evaluate("""() => {
        selectedAgent = 'history-fixture';
        currentScope = '/fixture';
        _chatSessionId = 'history-id';
        if (eventSource) { eventSource.close(); eventSource = null; }
        document.querySelector('#chat').replaceChildren();
        _renderHistory(selectedAgent, Array.from({length: 10}, (_, i) => ({
            id: 1000 + i, session_id: 'history-id', type: 'text',
            content: `current-${i}`, ts: '2026-08-28T09:00:00+00:00',
        })));
    }""")
    page.click("#load-more-btn")
    page.wait_for_function(
        "() => (document.querySelector('#chat')?.textContent || '').includes('older-900')",
        timeout=10000,
    )
    page.click("#load-more-btn")
    page.wait_for_function(
        "() => (document.querySelector('#chat')?.textContent || '').includes('older-800')",
        timeout=10000,
    )
    page.close()

    assert len(requests) == 2
    assert "before_id=1000" in requests[0]
    assert "before_id=900" in requests[1]


def test_tool_view_mode_is_visible_without_desktop_header_overflow(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page(viewport={"width": 1280, "height": 800})
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    page.route(
        "**/static/js/app.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=source,
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _toolForResult === 'function'")
    button = page.locator("#compact-toggle-btn")
    expect(button).to_have_text("📄 Normal")

    measurements = []
    page.click("#settings-btn")  # V-1326: view mode lives in the settings popover
    for width in (1280, 1440, 1680, 1920):
        page.set_viewport_size({"width": width, "height": 800})
        measurements.append(page.evaluate("""() => {
            const button = document.querySelector('#compact-toggle-btn');
            const rect = button.getBoundingClientRect();
            return {
                viewport: innerWidth,
                bodyFits: document.body.scrollWidth <= document.body.clientWidth,
                buttonLeft: rect.left,
                buttonRight: rect.right,
                buttonVisible: getComputedStyle(button).display !== 'none',
            };
        }"""))

    button.click()
    expect(button).to_have_text("📋 Compact")
    expect(button).to_have_attribute("aria-pressed", "true")
    page.close()

    assert all(item["bodyFits"] for item in measurements)
    assert all(item["buttonVisible"] for item in measurements)
    assert all(
        0 <= item["buttonLeft"] < item["buttonRight"] <= item["viewport"]
        for item in measurements
    )


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_task_result_leads_with_action_and_keeps_raw_details(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    rendered = page.evaluate("""compactMode => {
        addChatEntry(
            'tool',
            'mcp__orchestra__task_create: {"title":"Fix result correlation"}',
            null,
            null,
            {id:26101, tool_use_id:'task-create-260'},
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({
                par:'ORC-260', id:9001, task_id:9001,
                title:'Fix result correlation', project:'Orchestra',
                price_rub:0, status:'new', priority:0,
                description:'Every result belongs to its own call.',
            }),
            null,
            null,
            {id:26102, tool_use_id:'task-create-260'},
        );
        expandFixtureToolSteps();
        const compactCard = document.querySelector('[data-tool-use-id="task-create-260"]');
        const compactResult = compactCard.querySelector('.compact-result')?.textContent || '';
        if (compactMode) compactCard.click();
        const card = compactMode
            ? document.querySelector('[data-tool-use-id="task-create-260"]:not([data-compact-tool])')
            : compactCard;
        const details = card.querySelector('details[data-tool-technical-details]');
        return {
            compactResult,
            cardText: (compactMode ? card : card.closest('.t3-step-row')).innerText,
            detailsLabel: details.querySelector('summary').textContent,
            detailsOpen: details.open,
            raw: details.querySelector('pre').textContent,
        };
    }""", compact_mode)
    page.close()

    assert "Fix result correlation" in rendered["cardText"]
    assert rendered["detailsLabel"]
    assert not rendered["detailsOpen"]
    assert '"price_rub": 0' in rendered["raw"]
    assert '"task_id": 9001' in rendered["raw"]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_live_task_tool_rows_show_russian_labels_and_escaped_title(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    rendered = page.evaluate("""compactMode => {
        const toolText = (selector) => {
            const card = document.querySelector(selector);
            if (!card) return '';
            const compactPreview = card.querySelector('.compact-preview');
            if (compactPreview && compactPreview.textContent) return compactPreview.textContent.trim();
            return (card.innerText || '').trim();
        };
            addChatEntry(
                'tool',
                'mcp__orchestra__task_create: {"title":"Live create <b>escape</b>" }',
            null,
            null,
                {id:27001, tool_use_id:'live-create'},
            );
            expandFixtureToolSteps();
            const createActionBeforeResult = toolText('[data-tool-use-id="live-create"]');
            addChatEntry(
            'tool_result',
            JSON.stringify({
                par: 'LC-1',
                id: 1,
                task_id: 1,
                title: 'Live create <b>escape</b>',
                status: 'new',
            }),
            null,
            null,
            {id:27002, tool_use_id:'live-create'},
        );
        addChatEntry(
            'tool',
            'mcp__orchestra__task_get: {"par":"LG-2"}',
            null,
            null,
            {id:27003, tool_use_id:'live-get'},
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({
                par: 'LG-2',
                id: 2,
                task_id: 2,
                title: 'Live get',
                status: 'new',
            }),
            null,
            null,
            {id:27004, tool_use_id:'live-get'},
        );
        addChatEntry(
            'tool',
            'mcp__orchestra__task_update: {"par":"LU-3","status":"done"}',
            null,
            null,
            {id:27005, tool_use_id:'live-update'},
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({
                par: 'LU-3',
                old_status: 'new',
                new_status: 'done',
                updated: ['status'],
            }),
            null,
            null,
            {id:27006, tool_use_id:'live-update'},
        );
        addChatEntry(
            'tool',
            'mcp__orchestra__task_list: {"status":"new","project":"Orchestra","assignee":"frontend"}',
            null,
            null,
            {id:27007, tool_use_id:'live-list'},
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({
                tasks: [
                    {task_id: 1, par: 'OR-1', title: 'A', status: 'new'},
                    {task_id: 2, par: 'OR-2', title: 'B', status: 'new'},
                ],
                total_debt: '0',
            }),
            null,
            null,
            {id:27008, tool_use_id:'live-list'},
        );
        addChatEntry(
            'tool',
            'mcp__orchestra__task_archive: {"id":"ARCH-9"}',
            null,
            null,
            {id:27009, tool_use_id:'live-unknown'},
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({status: 'ok'}),
            null,
            null,
            {id:27010, tool_use_id:'live-unknown'},
        );

            expandFixtureToolSteps();
            const compactCard = document.querySelector('[data-tool-use-id="live-create"]');
            const compactCreatePreview = compactCard.querySelector('.compact-preview')?.textContent || '';
            const compactResult = compactCard.querySelector('.compact-result')?.textContent || '';
        if (compactMode) compactCard.click();
        const createCard = compactMode
            ? document.querySelector('[data-tool-use-id="live-create"]:not([data-compact-tool])')
            : compactCard;
        const createDetails = createCard.querySelector('details[data-tool-technical-details]');
            const getCard = document.querySelector('[data-tool-use-id="live-get"]');
            const updateCard = document.querySelector('[data-tool-use-id="live-update"]');
            const listCard = document.querySelector('[data-tool-use-id="live-list"]');
            const compactBuilderText = (content) =>
                buildCompactToolLine('tool', content, null, {})
                    .querySelector('.compact-preview')?.textContent || '';
            const compactBuilder = {
                create: compactBuilderText('mcp__orchestra__task_create: {"title":"Builder <b>escape</b>"}'),
                get: compactBuilderText('mcp__orchestra__task_get: {"par":"BG-4"}'),
                update: compactBuilderText('mcp__orchestra__task_update: {"par":"BU-5","status":"done"}'),
                list: compactBuilderText('mcp__orchestra__task_list: {"status":"new","project":"Builder"}'),
                unknown: compactBuilderText('mcp__orchestra__task_archive: {"id":"ARCH-9"}'),
            };
            return {
                compactMode,
                compactCreatePreview,
                compactResult,
                compactBuilder,
                createActionBeforeResult,
            createText: createCard?.innerText || '',
            createHtml: createCard?.innerHTML || '',
            createDetails: createDetails?.querySelector('pre')?.textContent || '',
            getText: toolText('[data-tool-use-id=\"live-get\"]'),
            updateText: toolText('[data-tool-use-id=\"live-update\"]'),
            listText: toolText('[data-tool-use-id=\"live-list\"]'),
                unknownText: toolText('[data-tool-use-id="live-unknown"]'),
            };
    }""", compact_mode)
    page.close()

    assert "Live create <b>escape</b>" in rendered["createDetails"]
    assert "&lt;b&gt;escape&lt;/b&gt;" in rendered["createHtml"]
    if compact_mode:
        assert "#1" in rendered["compactResult"]
    assert rendered["getText"] and rendered["updateText"] and rendered["listText"]
    assert json.loads(rendered["createDetails"]) == {
        "par": "LC-1",
        "id": 1,
        "task_id": 1,
        "title": "Live create <b>escape</b>",
        "status": "new",
    }
    assert all(rendered["compactBuilder"].values())
    assert "ARCH-9" in rendered["compactBuilder"]["unknown"]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_task_tool_rows_from_history_keep_raw_details_and_fallback(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    page.route(
        "**/api/sessions/history-fixture/logs*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([
                {
                    "id": 27101,
                    "type": "tool",
                    "content": 'mcp__orchestra__task_create: {"title":"History <b>escape</b>"}',
                    "tool_use_id": "history-create",
                },
                {
                    "id": 27102,
                    "type": "tool_result",
                    "content": '{"par":"HC-1","id":1,"task_id":1,"title":"History <b>escape</b>"}',
                    "tool_use_id": "history-create",
                },
                {
                    "id": 27103,
                    "type": "tool",
                    "content": 'mcp__orchestra__task_get: {"par":"HG-2"}',
                    "tool_use_id": "history-get",
                },
                {
                    "id": 27104,
                    "type": "tool_result",
                    "content": '{"par":"HG-2","id":2,"task_id":2,"title":"History get","status":"in_progress"}',
                    "tool_use_id": "history-get",
                },
                {
                    "id": 27105,
                    "type": "tool",
                    "content": 'mcp__orchestra__task_update: {"par":"HU-3","status":"done"}',
                    "tool_use_id": "history-update",
                },
                {
                    "id": 27106,
                    "type": "tool_result",
                    "content": '{"par":"HU-3","old_status":"new","new_status":"done","updated":["status"]}',
                    "tool_use_id": "history-update",
                },
                {
                    "id": 27107,
                    "type": "tool",
                    "content": 'mcp__orchestra__task_list: {"status":"new","project":"History","assignee":"QA"}',
                    "tool_use_id": "history-list",
                },
                {
                    "id": 27108,
                    "type": "tool_result",
                    "content": '{"tasks":[{"par":"HS-1","title":"A","status":"new"}],"total_debt":"0"}',
                    "tool_use_id": "history-list",
                },
                {
                    "id": 27109,
                    "type": "tool",
                    "content": 'mcp__orchestra__task_archive: {"id":"ARCH-9"}',
                    "tool_use_id": "history-unknown",
                },
                {
                    "id": 27110,
                    "type": "tool_result",
                    "content": '{"status":"ok"}',
                    "tool_use_id": "history-unknown",
                },
            ]),
        ),
    )
    rendered = page.evaluate("""async compactMode => {
        selectedAgent = 'history-fixture';
        currentScope = '/fixture';
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        if (window.chatLogs) chatLogs = {};
        chatLogs[selectedAgent] = {lastId:27111, firstId:27111, initialCount:1};
        await loadMoreLogs();
        expandFixtureToolSteps();

        const compactCard = (id) =>
            document.querySelector(`[data-compact-tool][data-tool-use-id="${id}"]`);
        const compactText = (id) =>
            compactCard(id)?.querySelector('.compact-preview')?.textContent || '';
        const compactPreviews = {
            create: compactText('history-create'),
            get: compactText('history-get'),
            update: compactText('history-update'),
            list: compactText('history-list'),
            unknown: compactText('history-unknown'),
        };
        if (compactMode) {
            compactCard('history-create')?.click();
            compactCard('history-get')?.click();
        }
        const fullCard = (id) => compactMode
            ? document.querySelector(`[data-tool-use-id="${id}"]:not([data-compact-tool])`)
            : document.querySelector(`[data-tool-use-id="${id}"]`);
        const getCard = fullCard('history-get');
        const createCard = fullCard('history-create');
        const updateCard = compactMode ? compactCard('history-update') : fullCard('history-update');
        const listCard = compactMode ? compactCard('history-list') : fullCard('history-list');
        const unknownCard = compactMode ? compactCard('history-unknown') : fullCard('history-unknown');
        const createDetails = createCard.querySelector('details[data-tool-technical-details]');
        const getDetails = getCard.querySelector('details[data-tool-technical-details]');
        return {
            compactPreviews,
            getText: getCard?.innerText || '',
            createText: createCard?.innerText || '',
            createHtml: createCard?.innerHTML || '',
            createDetails: createDetails?.querySelector('pre')?.textContent || '',
            updateText: updateCard?.innerText || '',
            listText: listCard?.innerText || '',
            getDetails: getDetails?.querySelector('pre')?.textContent || '',
            unknownText: unknownCard?.innerText || '',
        };
    }""", compact_mode)
    page.close()

    if compact_mode:
        assert all(rendered["compactPreviews"].values())
    assert "History <b>escape</b>" in rendered["createDetails"]
    assert "History &lt;b&gt;escape&lt;/b&gt;" in rendered["createHtml"]
    assert rendered["getText"] and rendered["updateText"] and rendered["listText"]
    assert json.loads(rendered["createDetails"])["title"] == "History <b>escape</b>"
    assert json.loads(rendered["getDetails"])["par"] == "HG-2"
    assert "ARCH-9" in rendered["unknownText"]


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_agent_result_summarizes_statuses_and_keeps_raw_details(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode)
    rendered = page.evaluate("""compactMode => {
        addChatEntry(
            'tool',
            'mcp__orchestra__list_agents: {}',
            null,
            null,
            {id:26201, tool_use_id:'agent-list-260'},
        );
        addChatEntry(
            'tool_result',
            [
                '## Orchestrators',
                '🟢 👑 **Orchestra-orchestrator** | running | opus | ctx:31% | "Coordinates work"',
                '🟡 ⚙️ **frontend** | waiting | sol | ctx:42% | 260 | "Waiting review"',
                '❌ ⚙️ **broken-worker** | broken | sol | ctx:18% | 259 | "Needs restart"',
            ].join('\\n'),
            null,
            null,
            {id:26202, tool_use_id:'agent-list-260'},
        );
        expandFixtureToolSteps();
        const compactCard = document.querySelector('[data-tool-use-id="agent-list-260"]');
        const compactResult = compactCard.querySelector('.compact-result')?.textContent || '';
        if (compactMode) compactCard.click();
        const card = compactMode
            ? document.querySelector('[data-tool-use-id="agent-list-260"]:not([data-compact-tool])')
            : compactCard;
        const details = card.querySelector('details[data-tool-technical-details]');
        return {
            compactResult,
            cardText: card.innerText,
            summary: card.querySelector('[data-agent-summary]').textContent,
            attention: card.querySelector('[data-agent-attention]').textContent,
            detailsOpen: details.open,
            raw: details.querySelector('pre').textContent,
        };
    }""", compact_mode)
    page.close()

    assert rendered["summary"]
    if compact_mode:
        assert "3" in rendered["compactResult"]
    assert "frontend — waiting" in rendered["attention"]
    assert "broken-worker — broken" in rendered["attention"]
    assert not rendered["detailsOpen"]
    assert "## Orchestrators" in rendered["raw"]
    assert "ctx:42%" in rendered["raw"]


@pytest.mark.browser
def test_chat_rich_markdown_tables_keep_inline_pipes_offline(dashboard_browser: Browser):
    static = Path(__file__).resolve().parent.parent / "app/static"
    markdown = """\
> [!info] Metrics
>
> | Metric | :info[Current | live] | Notes |
> | --- | :---: | ---: |
> | Usage | :bar[4.3% | 7d] | **tracked** |
> | Limit | `:bar[64.5% | 1d]` | :ok[`A | B`] |
> | Literal | :badge[A | B] | Done |
> | Escaped | \\:ok[A | B] | [docs](https://example.test/) |

~~~md
| :bar[4.3% | 7d] | code |
| --- | --- |
~~~
"""

    context = dashboard_browser.new_context(offline=True)
    try:
        page = context.new_page()
        page.set_content('<main id="chat" class="markdown-body"></main>')
        for script in (
            "css/vendor/marked.min.js",
            "css/vendor/purify.min.js",
            "js/utils.js",
            "js/live-activity.js",
            "js/chat.js",
        ):
            page.add_script_tag(path=str(static / script))
        page.evaluate("text => { document.querySelector('#chat').innerHTML = renderRichMarkdown(text); }", markdown)

        table = page.locator(".rich-callout-body table")
        expect(table.locator("thead th")).to_have_text(["Metric", "Current | live", "Notes"])
        expect(table.locator("thead th").nth(1)).to_have_attribute("align", "center")
        expect(table.locator("tbody td")).to_have_text([
            "Usage", "4.3% · 7d", "tracked",
            "Limit", "64.5% · 1d", "A | B",
            "Literal", ":badge[A | B]", "Done",
            "Escaped", ":ok[A | B]", "docs",
        ])
        expect(table.locator(".rich-bar progress[value='4.3']")).to_have_count(1)
        expect(table.locator(".rich-bar progress[value='64.5']")).to_have_count(1)
        expect(table.locator(".rich-badge code")).to_have_text("A | B")
        expect(table.locator("strong")).to_have_text("tracked")
        expect(table.locator("a")).to_have_attribute("href", "https://example.test/")
        expect(page.locator("#chat > pre code")).to_contain_text("| :bar[4.3% | 7d] | code |")

        page.evaluate("""() => {
            document.querySelector('#chat').innerHTML = renderRichMarkdown(
                '| Literal | Notes |\\n| --- | --- |\\n| :other[A | B] | **plain** |'
            );
        }""")
        expect(page.locator("#chat > table tbody td")).to_have_text([":other[A | B]", "plain"])
        expect(page.locator("#chat > table strong")).to_have_text("plain")
    finally:
        context.close()


def test_task_card_uses_real_long_description_and_shared_expandable_body(
    dashboard_browser: Browser,
):
    root = Path(__file__).parent.parent
    source = (root / "app/static/js/chat.js").read_text()
    app_source = (root / "app/static/js/app.js").read_text()
    helper_code = (
        "const _TASK_PRIORITY_META"
        + source.split("const _TASK_PRIORITY_META", 1)[1].split(
            "// Central renderer", 1,
        )[0]
    )
    # Isolated fixture DB has no TM rows. A real paragraph (not "x"*200) still
    # exercises wrap/expand; pulling live tasks was a silent skip on empty scope.
    description = (
        "Need a description long enough to wrap in the task card: the renderer "
        "collapses after two lines and the expand control must stay attached to "
        "this body, not to a sibling. Extra sentences keep the length above the "
        "180-character floor that used to come from a live ticket."
    )
    assert len(description) > 180
    task = {
        "description": description,
        "assignee": "frontend",
        "task_id": 987,
        "priority": 1,
        "title": "fixture task",
        "par": 987,
    }

    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    page.set_content(
        '<body style="background:#0a0e17;color:#e2e8f0">'
        '<style>#chat-card,#panel-card,#xss-card{width:420px}</style>'
        '<div id="chat-card"></div><div id="panel-card"></div><div id="xss-card"></div>'
        '</body>'
    )
    page.add_style_tag(path=str(root / "app/static/css/style.css"))
    _load_i18n(page)
    page.add_script_tag(path=str(root / "app/static/css/vendor/marked.min.js"))
    page.add_script_tag(path=str(root / "app/static/css/vendor/purify.min.js"))
    page.add_script_tag(content="const CUR = '₽';\n" + helper_code)
    page.evaluate(
        """task => {
            document.querySelector('#chat-card').innerHTML = _taskCardBodyHtml(task);
            document.querySelector('#panel-card').innerHTML = _taskCardBodyHtml(task);
            document.querySelector('#xss-card').innerHTML = _taskCardBodyHtml({
                description: '<img src=x onerror="window.taskXss=1"><script>window.taskXss=1</script>',
            });
        }""",
        task,
    )

    chat = page.locator("#chat-card")
    panel = page.locator("#panel-card")
    expect(chat).to_contain_text("frontend")
    expect(chat).to_contain_text("987")
    expect(chat.locator("[data-task-description-toggle]")).to_have_count(1)
    assert chat.inner_html() == panel.inner_html()

    description = chat.locator("[data-task-description-body]")
    assert description.evaluate("el => el.scrollHeight > el.clientHeight")
    chat.locator("[data-task-description-toggle]").click()
    assert description.evaluate("el => el.style.maxHeight") == "none"
    chat.locator("[data-task-description-toggle]").click()
    assert description.evaluate("el => el.style.maxHeight") == "64px"

    assert page.evaluate("() => window.taskXss") is None
    expect(page.locator("#xss-card script")).to_have_count(0)
    expect(page.locator("#xss-card img")).not_to_have_attribute("onerror", "window.taskXss=1")

    assert "taskBody.innerHTML = _taskCardBodyHtml(parsed);" in source
    assert "h += _taskCardBodyHtml(t);" in source
    assert "html += _taskCardBodyHtml(t);" in app_source
    page.close()


def test_chat_restores_last_read_boundary_only_when_unread(
    dashboard_browser: Browser,
):
    root = Path(__file__).parent.parent
    source = (root / "app/static/js/app.js").read_text()
    helper_code = (
        "const _CHAT_BOTTOM_GAP"
        + source.split("const _CHAT_BOTTOM_GAP", 1)[1].split(
            "window.compactMode", 1,
        )[0]
    )
    page = dashboard_browser.new_page(viewport={"width": 900, "height": 700})
    page.route(
        "http://chat-receipts.test/",
        lambda route: route.fulfill(status=200, content_type="text/html", body=""),
    )
    page.goto("http://chat-receipts.test/")
    page.set_content(
        """
        <style>
          .hidden { display:none !important }
          #chat { height:240px; overflow-y:auto }
          #chat > div { height:48px }
          .chat-unread-divider { height:20px !important }
        </style>
        <div style="position:relative;width:500px">
          <div id="chat"></div>
          <button id="chat-jump-latest" class="hidden"></button>
        </div>
        """
    )
    page.add_script_tag(
        content="""
        const $ = selector => document.querySelector(selector);
        const T = (key, values = {}) => Object.entries(values).reduce(
            (text, [name, value]) => text.replaceAll(`{${name}}`, value), key,
        );
        let currentScope = '/scope';
        let selectedAgent = 'agent-a';
        let scrollAfterLoad = false;
        """
        + helper_code
        + """
        localStorage.clear();
        sessionStorage.clear();
        window.fillChat = (total = 24, start = 1) => {
            const chat = $('#chat');
            chat.innerHTML = '';
            for (let id = start; id < start + total; id++) {
                const row = document.createElement('div');
                row.className = 'chat-bot';
                row.dataset.chatLogId = String(id);
                row.textContent = `agent work ${id}`;
                chat.appendChild(row);
            }
            chat.scrollTop = 0;
        };
        initChatPositionMemory();
        """,
    )

    # Reading in the middle records the lowest visible log, not the user's last message.
    read_id = page.evaluate(
        """() => {
            window.fillChat(24);
            $('#chat').scrollTop = 8 * 48;
            _captureChatReadFrontier();
            return _chatReadReceipt(_chatPositionKey());
        }"""
    )
    assert 9 <= read_id < 24

    page.evaluate(
        """() => {
            window.fillChat(30);
            _prepareChatAnchorRestore(true);
            _restoreChatAnchor(_chatPositionKey());
        }"""
    )
    divider = page.locator(".chat-unread-divider")
    expect(divider).to_have_count(1)
    assert page.evaluate(
        """() => Number($('.chat-unread-divider').nextElementSibling.dataset.chatLogId)"""
    ) == read_id + 1
    # V-1464 (Telegram-style): opening with unread messages scrolls to the unread boundary
    # (NOT bottom) and shows #chat-jump-latest with the unread count remaining below viewport.
    assert not page.evaluate("() => _chatAtBottom()")
    expect(page.locator("#chat-jump-latest")).to_be_visible()
    assert page.evaluate("() => Number($('#chat-jump-latest').dataset.unreadCount)") > 0

    # If the saved boundary fell outside the loaded window, start at the first
    # available unread record instead of cascading through older history.
    page.evaluate(
        """() => {
            selectedAgent = 'agent-boundary-outside-window';
            _saveChatReadReceipt(_chatPositionKey(), 50);
            window.fillChat(24, 100);
            _prepareChatAnchorRestore(true);
            _restoreChatAnchor(_chatPositionKey());
        }"""
    )
    assert page.evaluate(
        """() => Number($('.chat-unread-divider').nextElementSibling.dataset.chatLogId)"""
    ) == 100

    # A receipt at the old bottom puts the divider immediately before new work.
    page.evaluate(
        """() => {
            selectedAgent = 'agent-at-bottom';
            window.fillChat(24);
            $('#chat').scrollTop = $('#chat').scrollHeight;
            _captureChatReadFrontier();
            window.fillChat(28);
            _prepareChatAnchorRestore(true);
            _restoreChatAnchor(_chatPositionKey());
        }"""
    )
    expect(page.locator(".chat-unread-divider")).to_have_count(1)
    assert page.evaluate(
        """() => Number($('.chat-unread-divider').nextElementSibling.dataset.chatLogId)"""
    ) == 25

    # Opening and leaving before history settles must not invent a read boundary.
    page.evaluate(
        """() => {
            selectedAgent = 'agent-opened-and-left';
            window.fillChat(24);
            scrollAfterLoad = true;
            _captureChatReadFrontier();
            _prepareChatAnchorRestore(true);
            _restoreChatAnchor(_chatPositionKey());
        }"""
    )
    assert page.evaluate("() => _chatReadReceipt(_chatPositionKey())") is None
    expect(page.locator(".chat-unread-divider")).to_have_count(0)

    # Live work at the bottom stays pinned and advances the read frontier.
    page.evaluate(
        """() => {
            selectedAgent = 'agent-live';
            scrollAfterLoad = false;
            window.fillChat(24);
            $('#chat').scrollTop = $('#chat').scrollHeight;
            _captureChatReadFrontier();
            const wasAtBottom = _chatAtBottom();
            const row = document.createElement('div');
            row.className = 'chat-bot';
            row.dataset.chatLogId = '25';
            row.textContent = 'live work 25';
            $('#chat').appendChild(row);
            if (wasAtBottom) $('#chat').scrollTop = $('#chat').scrollHeight;
            _captureChatReadFrontier();
        }"""
    )
    assert page.evaluate("() => _chatAtBottom()") is True
    assert page.evaluate("() => _chatReadReceipt(_chatPositionKey())") == 25
    expect(page.locator(".chat-unread-divider")).to_have_count(0)

    assert "_scheduleChatInitialSettle();" in source
    assert "_unreadTabs.delete(currentScope);" in source
    assert "_prepareChatAnchorRestore(true);" in source
    assert source.count("_unreadTabs.add(") == 1
    # V-1464: bounded localStorage map preserves read receipts across page reloads (0 IndexedDB history mirrors).
    code_without_comments = re.sub(r"//[^\n]*", "", helper_code)
    assert "localStorage" in code_without_comments
    assert "_CHAT_READ_RECEIPTS_MAX" in code_without_comments
    assert "indexedDB" not in code_without_comments
    page.close()


def test_chat_timeline_navigates_events_and_cycles_user_messages(
    dashboard_browser: Browser,
):
    root = Path(__file__).parent.parent
    source = (root / "app/static/js/app.js").read_text()
    chat_source = (root / "app/static/js/chat.js").read_text()
    timeline_code = (
        "let _chatTimelineObserver"
        + source.split("let _chatTimelineObserver", 1)[1].split(
            "function _prepareChatAnchorRestore", 1,
        )[0]
    )
    page = dashboard_browser.new_page(viewport={"width": 900, "height": 700})
    page.set_content(
        """
        <div style="position:relative;width:520px;height:260px">
          <div id="chat" style="height:100%;overflow-y:auto"></div>
          <aside id="chat-timeline" class="chat-timeline">
            <div class="chat-timeline-user-nav">
              <button id="chat-user-prev">↑</button><span id="chat-user-count"></span>
              <button id="chat-user-next">↓</button>
            </div>
            <div id="chat-timeline-track" class="chat-timeline-track"></div>
          </aside>
          <button id="chat-jump-latest"></button>
        </div>
        """
    )
    page.add_style_tag(path=str(root / "app/static/css/style.css"))
    page.add_script_tag(
        content="""
        const $ = selector => document.querySelector(selector);
        const T = (key, values = {}) => Object.entries(values).reduce(
            (text, [name, value]) => text.replaceAll(`{${name}}`, value), key,
        );
        const orchLocale = () => 'en-US';  // global from utils.js; _tagChatTimelineNode formats time with it
        let _chatFollow = true;
        let scrollAfterLoad = true;
        let _pendingChatRestore = null;
        const _syncChatJumpButton = () => {};
        """
        + timeline_code
        + """
        window.addTimelineEntry = (type, label, from = '') => {
            const node = document.createElement('div');
            node.style.height = '90px';
            node.style.flex = '0 0 90px';
            node.dataset.testLabel = label;
            if (from) node.dataset.from = from;
            node.textContent = label;
            _tagChatTimelineNode(node, type, '2026-08-11T10:00:00Z');
            $('#chat').appendChild(node);
            return node;
        };
        addTimelineEntry('assistant', 'agent-1');
        addTimelineEntry('user_message', 'mine-1');
        addTimelineEntry('tool', 'tool-1');
        addTimelineEntry('user_message', 'worker-1', 'worker');
        addTimelineEntry('assistant', 'agent-2');
        addTimelineEntry('user_message', 'mine-2');
        initChatTimeline();
        """,
    )

    expect(page.locator("#chat-timeline-track .chat-timeline-marker")).to_have_count(6)
    expect(page.locator("#chat-timeline-track .is-user")).to_have_count(2)
    expect(page.locator("#chat-timeline-track .is-worker")).to_have_count(1)
    assert re.findall(r"\d+", page.locator("#chat-user-count").text_content() or "") == ["2"]

    page.locator("#chat-timeline-track .is-tool").click()
    page.wait_for_timeout(400)
    assert page.evaluate(
        """() => {
            const chat = $('#chat');
            const node = chat.querySelector('[data-test-label="tool-1"]');
            const chatCenter = chat.getBoundingClientRect().top + chat.clientHeight / 2;
            const nodeCenter = node.getBoundingClientRect().top + node.offsetHeight / 2;
            return Math.abs(chatCenter - nodeCenter) < 3;
        }"""
    )

    page.locator("#chat-user-prev").click()
    page.wait_for_timeout(400)
    assert page.evaluate(
        """() => {
            const users = [...document.querySelectorAll('#chat-timeline-track .is-user')];
            return $('#chat-timeline-track .is-active') === users.at(-1);
        }"""
    )
    page.locator("#chat-user-prev").click()
    page.wait_for_timeout(400)
    assert page.evaluate(
        """() => {
            const users = [...document.querySelectorAll('#chat-timeline-track .is-user')];
            return $('#chat-timeline-track .is-active') === users[0];
        }"""
    )

    page.evaluate("() => addTimelineEntry('user_message', 'mine-3')")
    assert re.findall(r"\d+", page.locator("#chat-user-count").text_content() or "") == ["3"]
    page.evaluate("() => $('#chat [data-test-label=\"mine-3\"]').remove()")
    assert re.findall(r"\d+", page.locator("#chat-user-count").text_content() or "") == ["2"]
    assert "_tagChatTimelineNode(el, type, ts);" in chat_source
    page.close()


def test_chat_timeline_marker_height_tracks_message_height(
    dashboard_browser: Browser,
):
    """Полоса справа — миникарта: высота метки = доля высоты её сообщения.

    Жалоба юзера 04.09: «из-за длины сообщений не совпадает справа эта штука».
    Огромный отчёт с таблицей и короткая строка давали одинаковые прямоугольники —
    `flex: 1 1 1px` не зависел от сообщения вовсе, а `max-height: 7px` рубил рост.
    Меряем ОТРИСОВАННУЮ высоту через getBoundingClientRect, а не класс и не длину текста.
    """
    root = Path(__file__).parent.parent
    page = dashboard_browser.new_page(viewport={"width": 900, "height": 700})
    _set_harness_document(
        page,
        """
        <div style="position:relative;width:520px;height:600px">
          <div id="chat" style="height:100%;overflow-y:auto"></div>
          <aside id="chat-timeline" class="chat-timeline">
            <div class="chat-timeline-user-nav">
              <button id="chat-user-prev">↑</button><span id="chat-user-count"></span>
              <button id="chat-user-next">↓</button>
            </div>
            <div id="chat-timeline-track" class="chat-timeline-track"></div>
          </aside>
          <button id="chat-jump-latest"></button>
        </div>
        """
    )
    page.add_style_tag(path=str(root / "app/static/css/style.css"))
    _load_i18n(page)
    for script in ("theme.js", "utils.js", "live-activity.js", "chat.js", "app.js"):
        page.add_script_tag(path=str(root / "app/static/js" / script))
    page.add_script_tag(
        content="""
        window.addSized = (label, px) => {
            const node = document.createElement('div');
            node.style.cssText = `height:${px}px;flex:0 0 ${px}px`;
            node.dataset.testLabel = label;
            node.textContent = label;
            _tagChatTimelineNode(node, 'assistant', '2026-08-11T10:00:00Z');
            $('#chat').appendChild(node);
            return node;
        };
        window.setSized = (label, px) => {
            const node = [...$('#chat').children]
                .find(child => child.dataset.testLabel === label);
            node.style.cssText = `height:${px}px;flex:0 0 ${px}px`;
        };
        // Ждём КАДРАМИ, а не временем. Четырёх хватает по порядку шагов кадра, и меньше
        // нельзя: ResizeObserver доставляется ПОСЛЕ фазы rAF, поэтому запланированный им
        // пересчёт приземляется на кадр позже обычной цепочки rAF. На двух кадрах проба
        // читала прошлые высоты и врала «рост не доехал» при живом пересчёте.
        window.settled = (frames = 4) => new Promise(resolve => {
            const tick = left => left
                ? requestAnimationFrame(() => tick(left - 1))
                : resolve(measure());
            tick(frames);
        });
        window.measure = () => {
            const track = $('#chat-timeline-track');
            const chat = $('#chat');
            const trackRect = track.getBoundingClientRect();
            const rows = [...chat.children].map(node => {
                const marker = node._chatTimelineMarker.getBoundingClientRect();
                return {
                    label: node.dataset.testLabel,
                    node: node.getBoundingClientRect().height,
                    marker: marker.height,
                    top: marker.top - trackRect.top,
                    bottom: marker.bottom - trackRect.top,
                };
            });
            return {rows, track: trackRect.height, scrollHeight: chat.scrollHeight};
        };
        addSized('short', 50);
        addSized('tall', 250);
        addSized('mid', 100);
        initChatTimeline();
        """,
    )

    def shares(state):
        total = sum(row["marker"] for row in state["rows"])
        return {row["label"]: row["marker"] / total for row in state["rows"]}

    def expected(state):
        total = sum(row["node"] for row in state["rows"])
        return {row["label"]: row["node"] / total for row in state["rows"]}

    first = page.evaluate("() => settled()")
    got, want = shares(first), expected(first)
    assert got["tall"] > got["mid"] > got["short"], (
        f"метки не отражают высоту сообщений: {first['rows']}"
    )
    for label in want:
        assert abs(got[label] - want[label]) < 0.05, (
            f"{label}: доля метки {got[label]:.3f} против доли сообщения "
            f"{want[label]:.3f}; все метки — {first['rows']}"
        )

    # Сообщение выросло (раскрыли / догрузилась картинка) — полоса обязана пересчитаться.
    page.evaluate("() => setSized('short', 600)")
    grown = page.evaluate("() => settled()")
    got, want = shares(grown), expected(grown)
    assert got["short"] > got["tall"], (
        f"рост сообщения не доехал до полосы: {grown['rows']}"
    )
    for label in want:
        assert abs(got[label] - want[label]) < 0.05, (
            f"после роста {label}: {got[label]:.3f} против {want[label]:.3f}; "
            f"все метки — {grown['rows']}"
        )

    # V-1329 maps the entire scroll height to the track, even for one very tall message.
    page.evaluate("() => setSized('short', 12000)")
    huge = page.evaluate("() => settled()")
    for row in huge["rows"]:
        scaled_height = row["node"] / huge["scrollHeight"] * huge["track"]
        assert row["marker"] == pytest.approx(scaled_height, abs=2), huge
        assert row["marker"] >= 2, huge
        assert 0 <= row["top"] < row["bottom"] <= huge["track"], huge
    markers = page.locator("#chat-timeline-track .chat-timeline-marker")
    for index, label in ((1, "tall"), (2, "mid")):
        marker = markers.nth(index)
        marker.click()
        expect(marker).to_have_class(re.compile(r"\bis-active\b"))
        assert page.evaluate(
            "label => document.querySelector(`[data-test-label='${label}']`)._chatTimelineMarker"
            " === document.querySelector('#chat-timeline-track .is-active')",
            label,
        )
    assert sum(row["marker"] for row in huge["rows"]) <= huge["track"] + 1, (
        f"метки не поместились в дорожку и обрезаны: {huge}"
    )
    page.close()


def test_chat_timeline_navigates_final_agent_answers_only(
    dashboard_browser: Browser,
    request,
):
    page = dashboard_browser.new_page(viewport={"width": 900, "height": 700})
    request.addfinalizer(page.close)
    page.set_default_timeout(8000)
    _route_frontend_sources(page)
    page.route(
        "**/api/orchestrators**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body="[]",
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof _recomputeChatTimelineFinals === 'function'", timeout=8000)
    page.wait_for_selector('#chat-final-nav', state='attached', timeout=8000)
    page.evaluate("""() => {
        selectedAgent = null;
        _chatLoadController?.abort();
        _chatLoadGeneration += 1;
        _chatLoading = false;
        _chatSnapshotReady = false;
        if (eventSource) {
            eventSource.close();
            eventSource = null;
        }
        document.querySelector('#chat').replaceChildren();
    }""")
    page.evaluate("""() => {
        window.addTimelineEntry = (type, label) => {
            addChatEntry(type, label, null, null, {});
            const node = document.querySelector('#chat > :last-child');
            node.dataset.testLabel = label;
            return node;
        };
    }""")

    long_text = "ответ " + "x" * 240
    page.evaluate(
        """longText => {
            addTimelineEntry('user_message', 'question');
            addTimelineEntry('text', longText + '-first');
            addTimelineEntry('text', longText + '-last');
        }""",
        long_text,
    )
    page.wait_for_function("""() => {
        const last = document.querySelector('#chat [data-test-label$="-last"]');
        const first = document.querySelector('#chat [data-test-label$="-first"]');
        return last?.dataset.chatNavKind === 'final'
            && first?.dataset.chatNavKind === 'agent'
            && document.querySelectorAll('#chat-timeline-track .is-final').length === 1;
    }""", timeout=8000)
    assert page.locator('#chat [data-test-label$="-last"]').get_attribute('data-chat-nav-kind') == 'final'
    assert page.locator('#chat [data-test-label$="-first"]').get_attribute('data-chat-nav-kind') == 'agent'

    # A later answer in the same turn replaces the provisional final marker.
    page.evaluate("longText => addTimelineEntry('text', longText + '-continued')", long_text)
    page.wait_for_function(
        "() => document.querySelector('[data-test-label$=\"-continued\"]')?.dataset.chatNavKind === 'final'",
        timeout=8000,
    )
    assert page.locator('#chat-timeline-track .is-final').count() == 1
    assert page.locator('#chat [data-test-label$="-last"]').get_attribute('data-chat-nav-kind') == 'agent'

    # A short final reply is the latest text, but is intentionally not navigable.
    page.evaluate("() => addTimelineEntry('user_message', 'next-question')")
    page.evaluate("() => addTimelineEntry('text', 'коротко')")
    page.wait_for_function(
        "() => document.querySelector('#chat-final-count')?.textContent.match(/\\d+/)?.[0] === '1'",
        timeout=8000,
    )
    assert page.locator('#chat [data-test-label="коротко"]').get_attribute('data-chat-nav-kind') == 'agent'

    # Live stream supersedes the previous turn's provisional candidate and is
    # promoted to the final marker when its authoritative text row arrives.
    page.evaluate("() => addTimelineEntry('user_message', 'stream-question')")
    page.evaluate(
        """longText => {
            addChatEntry('stream', longText + '-partial', null, null, {});
            document.querySelector('#chat > :last-child').dataset.testLabel = 'streaming';
        }""",
        long_text,
    )
    page.wait_for_timeout(100)
    assert page.locator('#chat [data-test-label="streaming"]').get_attribute('data-chat-nav-kind') == 'agent'
    page.evaluate("longText => addChatEntry('text', longText + '-complete', null, null, {})", long_text)
    page.wait_for_function(
        "() => document.querySelector('[data-test-label=\"streaming\"]')?.dataset.chatNavKind === 'final'",
        timeout=8000,
    )
    page.wait_for_function(
        "() => document.querySelector('#chat-final-count')?.textContent.match(/\\d+/)?.[0] === '2'",
        timeout=8000,
    )
    assert re.findall(r"\d+", page.locator('#chat-final-count').text_content() or "") == ["2"]

    # Prepending an older history page recomputes its own turn without changing
    # the final markers already visible below it.
    page.evaluate(
        """longText => {
            const anchor = $('#chat').firstElementChild;
            addChatEntry('text', longText + '-old-answer', null, anchor, {});
            const oldAnswer = anchor.previousElementSibling;
            oldAnswer.dataset.testLabel = 'old-answer';
            addChatEntry('user_message', 'old-question', null, oldAnswer, {});
            oldAnswer.previousElementSibling.dataset.testLabel = 'old-question';
        }""",
        long_text,
    )
    page.wait_for_function(
        "() => document.querySelector('#chat-final-count')?.textContent.match(/\\d+/)?.[0] === '3'",
        timeout=8000,
    )

    page.locator('#chat-final-next').click()
    page.wait_for_timeout(100)
    assert page.locator('#chat-timeline-track .is-active').get_attribute('aria-label')
    assert page.locator('#chat-timeline-track .is-final').first.evaluate(
        "el => getComputedStyle(el).backgroundColor"
    ) == "rgb(52, 211, 153)"
    assert page.locator('#chat-final-prev').get_attribute('aria-label')


def test_codex_successful_mcp_startup_status_is_hidden(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        addChatEntry('status', 'codex mcp orchestra: starting');
        addChatEntry('status', 'codex mcp orchestra: ready');
    }""")

    expect(page.locator("#chat").locator("text=codex mcp")).to_have_count(0)
    page.close()


def test_native_codex_compact_renders_one_result_badge(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        addChatEntry(
            'status',
            'compact started (native Codex, context 70%, thread=thread-secret)'
        );
        addChatEntry(
            'status',
            'compact done (native Codex): 70% → 29%, thread=thread-secret'
        );
    }""")

    badges = page.locator("#chat").locator("text=Codex context compacted natively")
    expect(badges).to_have_count(1)
    expect(badges).to_contain_text("70% → 29%")
    expect(page.locator("#chat")).not_to_contain_text("thread-secret")
    page.close()


def test_subagent_lifecycle_updates_one_existing_card(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        const payload = {subagent_id: 'sub-1'};
        addChatEntry('subagent_start', 'Research | id=sub-1 | type=agent', null, null, payload);
        addChatEntry(
            'subagent_progress',
            'Research | id=sub-1 | tool=Bash | tokens=1200',
            null, null, payload,
        );
    }""")

    card = page.locator('#chat [data-subagent-id="sub-1"]')
    expect(card).to_have_count(1)
    expect(card.locator('.sa-progress')).to_have_text('⏳ using Bash | 1.2k tokens')

    page.evaluate("""() => addChatEntry(
        'subagent_end',
        'Research | completed summary | id=sub-1 | status=completed',
        null, null, {subagent_id: 'sub-1'},
    )""")
    expect(card).to_have_count(1)
    expect(card).to_contain_text('Sub-agent done: "Research"')
    expect(card).to_contain_text('completed summary')
    expect(card.locator('.sa-progress')).to_have_count(0)
    page.close()


def test_codex_web_search_renders_queries_without_transport_json(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        addChatEntry(
            'tool',
            'WebSearch: {"query":"","action":null,"_codex_item_id":"web-1"}',
            null,
            null,
            {tool_use_id: 'web-1'}
        );
        addChatEntry(
            'tool_result',
            JSON.stringify({
                query: 'AOSP official documentation',
                action: {
                    type: 'search',
                    query: null,
                    queries: [
                        'site:source.android.com AOSP CDD official',
                        'site:source.android.com CTS compatibility official',
                        'site:developer.android.com Play Integrity official',
                    ],
                },
                status: 'completed',
            }),
            null,
            null,
            {tool_use_id: 'web-1'}
        );
    }""")

    page.evaluate("expandFixtureToolSteps()")
    card = page.locator("#chat .codex-tool-card")
    expect(card).to_have_count(1)
    expect(card.locator(".codex-tool-title")).to_have_text("Web search")
    expect(card.locator(".codex-search-query")).to_have_count(3)
    expect(card.locator(".codex-tool-state")).to_have_text("done")
    text = card.inner_text()
    assert '"action"' not in text
    assert '"queries"' not in text
    page.close()


@pytest.mark.browser
@pytest.mark.parametrize("model,displayed", [
    (None, "claude-sonnet-5-6[1m]"),
    ("claude-sonnet-5-5[1m]", "claude-sonnet-5-5[1m]"),
    ("hub-claude-sonnet-5-5", "hub-claude-sonnet-5-5"),
])
def test_spawn_worker_card_defaults_missing_model_but_keeps_saved_id(browser: Browser, model, displayed):
    scripts = Path(__file__).parent.parent / "app/static/js"
    page = browser.new_page()
    try:
        page.route("**/*", lambda route: route.abort())
        _set_harness_document(page, '<div id="card"></div>')
        _load_i18n(page)
        for script in ("theme.js", "utils.js", "tool-renderers.js", "live-activity.js", "chat.js", "app.js"):
            page.add_script_tag(path=str(scripts / script))
        page.evaluate("""model => {
            const payload = {name: 'sample-worker'};
            if (model) payload.model = model;
            _renderFullToolCall(`mcp__orchestra__spawn_worker: ${JSON.stringify(payload)}`, {}, $('#card'));
        }""", model)
        expect(page.locator("#card .ds-model")).to_have_attribute("title", displayed)
    finally:
        page.close()


def test_codex_spawn_worker_renders_task_model_and_completion(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    payload = {
        "name": "mobile-os-strategy",
        "role": "full-cycle",
        "model": "gpt-6-luna",
        "task": "Research an AOSP-first product strategy.",
        "description": "Mobile OS strategy",
        "system_prompt": "Detailed instructions. " * 200,
        "_codex_item_id": "spawn-1",
    }
    page.evaluate(
        """([payload]) => {
            addChatEntry(
                'tool',
                `mcp__orchestra__spawn_worker: ${JSON.stringify(payload)}`,
                null,
                null,
                {tool_use_id: 'spawn-1'}
            );
            addChatEntry(
                'tool_result',
                "Worker 'mobile-os-strategy' spawned. Model: gpt-6-luna. Task sent.",
                null,
                null,
                {tool_use_id: 'spawn-1'}
            );
        }""",
        [payload],
    )

    card = page.locator("#chat .codex-tool-card")
    expect(card).to_have_count(1)
    expect(card.locator(".codex-tool-title")).to_have_text(
        "mobile-os-strategy spawned"
    )
    expect(card.locator(".codex-tool-state")).to_have_text("done")
    expect(card).to_contain_text("GPT-6 Luna")
    expect(card).to_contain_text("Research an AOSP-first product strategy.")
    assert '"system_prompt"' not in card.inner_text()
    page.close()


def test_codex_file_change_renders_structured_kind(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    page.evaluate("""() => {
        addChatEntry(
            'tool',
            JSON.stringify({
                changes: [{
                    path: '/tmp/project/example.js',
                    kind: {type: 'update', move_path: null},
                    diff: '@@ -1 +1 @@\\n-old\\n+new\\n',
                }],
                _codex_item_id: 'change-1',
            }).replace(/^/, 'FileChange: '),
            null,
            null,
            {tool_use_id: 'change-1'}
        );
    }""")

    page.evaluate("expandFixtureToolSteps()")
    card = page.locator("#chat .codex-tool-card")
    expect(card.locator(".codex-change-kind")).to_have_text("update")
    expect(card).not_to_contain_text("[object Object]")
    expect(card).to_contain_text("+new")
    page.close()


def test_codex_view_image_retries_after_initial_load_failure(
    dashboard_browser: Browser, tmp_path: Path,
):
    page = _open_tool_fixture_page(dashboard_browser)
    image_path = tmp_path / "sample.png"
    shutil.copyfile(Path(__file__).parents[1] / "docs/dashboard-real.png", image_path)
    requests = 0

    def fail_first_image_request(route):
        nonlocal requests
        requests += 1
        if requests == 1:
            route.fulfill(status=404)
        else:
            route.continue_()

    page.route("**/api/files/raw?**", fail_first_image_request)
    page.evaluate(
        """([imagePath]) => {
            addChatEntry(
                'tool',
                `ViewImage: ${JSON.stringify({
                    file_path: imagePath,
                    _codex_item_id: 'image-1',
                })}`,
                null,
                null,
                {tool_use_id: 'image-1'}
            );
        }""",
        [str(image_path)],
    )

    image = page.locator("#chat .codex-tool-image")
    expect(image).to_have_class("codex-tool-image codex-tool-image-error")
    page.evaluate(
        """([imagePath]) => {
            addChatEntry(
                'tool_result',
                JSON.stringify({status: 'viewed', file_path: imagePath}),
                null,
                null,
                {tool_use_id: 'image-1'}
            );
        }""",
        [str(image_path)],
    )

    page.wait_for_function(
        "() => document.querySelector('#chat .codex-tool-image')?.naturalWidth > 0"
    )
    assert image.evaluate("(img) => img.naturalWidth") > 0
    assert requests == 2
    expect(image).not_to_have_class("codex-tool-image-error")
    page.close()


def test_truncated_read_image_restores_full_log_when_source_file_is_gone(
    dashboard_browser: Browser,
):
    page = _open_tool_correlation_page(dashboard_browser, False)
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    requests = {"file": 0, "log": []}

    def missing_source(route):
        requests["file"] += 1
        route.fulfill(status=404)

    def full_log(route):
        log_id = int(route.request.url.rsplit("/", 1)[-1])
        requests["log"].append(log_id)
        image_data = png + " " * 20 if log_id == 42 else "A" * 120
        route.fulfill(
            status=200,
            content_type="application/json",
            json={
                "id": log_id,
                "type": "tool_result",
                "content": (
                    "{'type': 'image', 'source': {'type': 'base64', 'data': '"
                    + image_data
                    + "', 'media_type': 'image/png'}}"
                ),
            },
        )

    page.route("**/api/files/raw?**", missing_source)
    page.route(re.compile(r".*/api/logs/\d+$"), full_log)
    page.evaluate(
        """() => {
            addChatEntry(
                'tool',
                'Read: {"file_path":"/tmp/already-gone.png"}',
                null, null, {tool_use_id: 'read-1'}
            );
            expandFixtureToolSteps();
            addChatEntry(
                'tool_result',
                "{'type': 'image', 'source': {'type': 'base64', 'data': 'cut",
                null, null,
                {id: 42, trunc: 50000, tool_use_id: 'read-1'}
            );
        }"""
    )

    page.wait_for_timeout(1000)
    state = page.evaluate(
        """() => ({
            html: $('#chat').innerHTML,
            src: $('#chat img')?.src,
            width: $('#chat img')?.naturalWidth,
        })"""
    )
    image = page.locator("#chat img")
    assert state["width"] == 1, (state, requests)
    assert image.evaluate("img => [img.naturalWidth, img.naturalHeight]") == [1, 1]
    expect(page.locator("#chat")).not_to_contain_text("[Image result]")
    assert requests == {"file": 1, "log": [42]}

    page.evaluate(
        """() => {
            _resetChatFrameState();
            document.querySelector('#chat').innerHTML = '';
            addChatEntry(
                'tool',
                'Read: {"file_path":"/tmp/already-gone.png"}',
                null, null, {tool_use_id: 'read-2'}
            );
            expandFixtureToolSteps();
            addChatEntry(
                'tool_result',
                "{'type': 'image', 'source': {'type': 'base64', 'data': '"
                    + 'A'.repeat(120) + "', 'media_type': 'image/png'}}",
                null, null, {id: 42, tool_use_id: 'read-2'}
            );
        }"""
    )
    page.wait_for_function("() => $('#chat img')?.naturalWidth === 1")
    assert requests == {"file": 2, "log": [42, 42]}

    page.evaluate(
        """() => {
            _resetChatFrameState();
            document.querySelector('#chat').innerHTML = '';
            addChatEntry(
                'tool',
                'Read: {"file_path":"/tmp/already-gone.png"}',
                null, null, {tool_use_id: 'read-3'}
            );
            expandFixtureToolSteps();
            addChatEntry(
                'tool_result',
                "{'type': 'image', 'source': {'type': 'base64', 'data': 'cut",
                null, null, {id: 43, trunc: 50000, tool_use_id: 'read-3'}
            );
        }"""
    )
    expect(page.locator("#chat")).to_contain_text("Image unavailable")
    assert page.locator("#chat img").count() == 0
    assert requests == {"file": 3, "log": [42, 42, 43]}
    page.close()


def test_image_generation_history_restores_full_result_and_survives_chat_reentry(
    dashboard_browser: Browser,
    request,
):
    page = _open_tool_correlation_page(dashboard_browser, compact_mode=False)
    request.addfinalizer(page.close)

    filler = [
        {"id": i, "session_id": "sid-a", "type": "text", "content": f"row-{i}",
         "ts": "2026-08-24T08:00:00+00:00"}
        for i in range(1, 39)
    ]
    call = {
        "id": 39,
        "session_id": "sid-a",
        "type": "tool",
        "tool_name": "ImageGeneration",
        "tool_use_id": "image-1",
        "content": 'ImageGeneration: {"status":"in_progress","_codex_item_id":"image-1"}',
        "ts": "2026-08-24T08:02:36+00:00",
    }
    stale = {
        "id": 40,
        "session_id": "sid-a",
        "type": "tool_result",
        "tool_name": "ImageGeneration",
        "tool_use_id": "image-1",
        "content": '{"result":"AAAA',
        "trunc": 2_200_000,
        "ts": "2026-08-24T08:03:04+00:00",
    }
    full_row = {
        **stale,
        "content": json.dumps({
            "result": "AAAA",
            "status": "completed",
            "saved_path": "/tmp/generated-product.png",
            "revised_prompt": "Exact product on a warm neutral marketplace background",
        }),
    }
    full_row.pop("trunc")

    state = page.evaluate(
        """async ({historyRows, fullRow}) => {
            if (_chatLoadController) {
                _chatLoadController.abort();
                _chatLoadGeneration += 1;
            }
            if (eventSource) { eventSource.close(); eventSource = null; }
            selectedAgent = 'agent-a';
            currentScope = '/scope-a';
            window.compactMode = false;
            window.__imageHistoryFetches = 0;
            window.__imageLogFetches = 0;
            _fetchHistory = async () => {
                window.__imageHistoryFetches += 1;
                return historyRows;
            };
            api = async (path) => {
                if (path === '/api/logs/40') {
                    window.__imageLogFetches += 1;
                    return fullRow;
                }
                throw new Error(`unexpected API ${path}`);
            };
            connectSSE = () => {};

            await _showChatFor('agent-a', '/scope-a');
            await new Promise(resolve => setTimeout(resolve, 0));
            const first = {
                prompt: document.querySelector('.codex-image-prompt')?.textContent || '',
                src: document.querySelector('.codex-tool-image')?.getAttribute('src') || '',
                title: document.querySelector('[data-tool-raw-name="ImageGeneration"] .flex.items-center')?.textContent || '',
            };

            document.querySelector('#chat').replaceChildren();
            selectedAgent = 'agent-b';
            _renderHistory('agent-b', [{id: 41, session_id: 'sid-b', type: 'text', content: 'other chat'}]);
            document.querySelector('#chat').replaceChildren();
            selectedAgent = 'agent-a';
            await _showChatFor('agent-a', '/scope-a');
            await new Promise(resolve => setTimeout(resolve, 0));
            return {
                historyFetches: window.__imageHistoryFetches,
                logFetches: window.__imageLogFetches,
                first,
                prompt: document.querySelector('.codex-image-prompt')?.textContent || '',
                src: document.querySelector('.codex-tool-image')?.getAttribute('src') || '',
                title: document.querySelector('[data-tool-raw-name="ImageGeneration"] .flex.items-center')?.textContent || '',
            };
        }""",
        {
            "historyRows": filler + [call, stale],
            "fullRow": full_row,
        },
    )
    assert state["historyFetches"] == 2
    assert state["logFetches"] == 2
    for rendered in (state["first"], state):
        assert rendered["prompt"] == (
            "Exact product on a warm neutral marketplace background"
        )
        assert "generated-product.png" in rendered["src"]
        assert "Image generated" in rendered["title"]


def _open_chat_snapshot_page(browser: Browser) -> Page:
    page = _open_tool_correlation_page(browser, compact_mode=False)
    page.evaluate("""() => {
        selectedAgent = 'fe-orch';
        currentScope = '/tmp/fe-scope';
    }""")
    return page


def _chat_snapshot_rows(prefix: str, start: int, count: int) -> list[dict]:
    return [
        {
            "id": index,
            "session_id": "fe-orch-id",
            "type": "text",
            "content": f"{prefix}-{index}",
            "ts": "2026-08-27T08:00:00+00:00",
        }
        for index in range(start, start + count)
    ]


def test_new_worker_initial_snapshot_requests_and_renders_last_100_rows(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    rows = _chat_snapshot_rows("fresh", 401, 100)
    state = page.evaluate("""async rows => {
        let requestedUrl = '';
        const originalApi = api;
        const originalConnectSSE = connectSSE;
        api = async url => {
            requestedUrl = url;
            return rows;
        };
        connectSSE = () => {};
        selectedAgent = 'fresh-worker';
        try {
            await _showChatFor('fresh-worker', '/tmp/fe-scope');
        } finally {
            api = originalApi;
            connectSSE = originalConnectSSE;
        }
        const query = new URL(requestedUrl, location.href).searchParams;
        return {
            limit: query.get('limit'),
            maxBytes: query.get('max_bytes'),
            cap: query.get('cap'),
            nodes: document.querySelectorAll('#chat [data-chat-log-id]').length,
            first: document.querySelector('#chat [data-chat-log-id]')?.dataset.chatLogId,
            last: document.querySelector('#chat [data-chat-log-id]:last-of-type')?.dataset.chatLogId,
        };
    }""", rows)
    page.close()

    assert state == {
        "limit": "100",
        "maxBytes": None,
        "cap": "16384",
        "nodes": 100,
        "first": "401",
        "last": "500",
    }


def test_authoritative_snapshot_has_no_post_paint_history_staircase(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    current_rows = _chat_snapshot_rows("server", 41, 100)
    state = page.evaluate("""async ({currentRows}) => {
        window.__historyFetches404 = 0;
        window.__staircase404 = 0;
        window.__streamDone404 = false;
        window.__firstRenderDone404 = false;
        const chat = document.querySelector('#chat');
        const observer = new MutationObserver(records => {
            if (window.__firstRenderDone404) {
                window.__staircase404 += records.reduce(
                    (count, record) => count + record.addedNodes.length, 0
                );
            }
        });
        observer.observe(chat, {childList: true});
        _fetchHistory = async () => {
            window.__historyFetches404++;
            return currentRows;
        };
        window.EventSource = class FreshnessEventSource404 {
            constructor(url) {
                const after = Number(new URL(url, location.href).searchParams.get('after_id'));
                if (after < currentRows[currentRows.length - 1].id) {
                    currentRows.forEach((row, index) => setTimeout(() => {
                        this.onmessage?.({data: JSON.stringify(row)});
                        if (index === currentRows.length - 1) window.__streamDone404 = true;
                    }, 0));
                } else {
                    window.__streamDone404 = true;
                }
                this.readyState = 1;
            }
            close() { this.readyState = 2; }
        };
        await _showChatFor('fe-orch', '/tmp/fe-scope');
        window.__firstRenderDone404 = true;
        await new Promise(resolve => {
            const check = () => window.__streamDone404 ? resolve() : setTimeout(check, 0);
            check();
        });
        observer.disconnect();
        return {
            historyFetches: window.__historyFetches404,
            staircase: window.__staircase404,
            text: chat.textContent,
        };
    }""", {"currentRows": current_rows})
    page.close()

    assert state["historyFetches"] == 1
    assert "server-140" in state["text"]
    assert state["staircase"] == 0


def test_chat_open_waits_for_authoritative_snapshot_and_paints_once(
    dashboard_browser: Browser,
):
    """A cached tail must never be presented as the current chat while the network catches up."""
    page = _open_chat_snapshot_page(dashboard_browser)
    current_rows = _chat_snapshot_rows("current", 101, 40)
    state = page.evaluate("""async ({currentRows}) => {
        let releaseHistory;
        const historyGate = new Promise(resolve => { releaseHistory = resolve; });
        window.__historyFetchesFresh = 0;
        window.__streamAfterFresh = null;
        document.querySelector('#chat').textContent = 'stale-visible-before-click';
        _fetchHistory = async () => {
            window.__historyFetchesFresh += 1;
            await historyGate;
            return currentRows;
        };
        connectSSE = () => {
            window.__streamAfterFresh = chatLogs[selectedAgent]?.lastId || 0;
        };

        const pending = _showChatFor('fe-orch', '/tmp/fe-scope');
        await new Promise(resolve => setTimeout(resolve, 0));
        const during = document.querySelector('#chat').textContent;
        releaseHistory();
        await pending;
        return {
            historyFetches: window.__historyFetchesFresh,
            during,
            finalText: document.querySelector('#chat').textContent,
            streamAfter: window.__streamAfterFresh,
        };
    }""", {"currentRows": current_rows})
    page.close()

    assert state["historyFetches"] == 1
    assert "stale-" not in state["during"]
    assert "stale-" not in state["finalText"]
    assert "current-140" in state["finalText"]
    assert state["streamAfter"] == 140


def test_rapid_chat_switch_aborts_old_snapshot_before_render(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    state = page.evaluate("""async () => {
        let resolveA;
        let resolveB;
        let abortedA = false;
        const rows = name => [{
            id: name === 'agent-a' ? 10 : 20,
            session_id: `sid-${name}`,
            type: 'text',
            content: `fresh-${name}`,
            ts: '2026-08-28T08:00:00+00:00',
        }];
        _fetchHistory = (name, scope, signal) => new Promise((resolve, reject) => {
            if (name === 'agent-a') resolveA = () => resolve(rows(name));
            else resolveB = () => resolve(rows(name));
            signal?.addEventListener('abort', () => {
                if (name === 'agent-a') abortedA = true;
                reject(signal.reason || new DOMException('aborted', 'AbortError'));
            }, {once: true});
        });
        const streams = [];
        connectSSE = () => streams.push(selectedAgent);

        selectedAgent = 'agent-a';
        const first = _showChatFor('agent-a', '/tmp/fe-scope');
        await new Promise(resolve => setTimeout(resolve, 0));
        selectedAgent = 'agent-b';
        const second = _showChatFor('agent-b', '/tmp/fe-scope');
        await new Promise(resolve => setTimeout(resolve, 0));
        resolveB();
        await second;
        resolveA?.();
        await Promise.allSettled([first]);
        return {
            abortedA,
            streams,
            text: document.querySelector('#chat').textContent,
        };
    }""")
    page.close()

    assert state["abortedA"] is True
    assert state["streams"] == ["agent-b"]
    assert "fresh-agent-b" in state["text"]
    assert "fresh-agent-a" not in state["text"]


def test_selecting_worker_does_not_refresh_whole_sidebar(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    state = page.evaluate("""async () => {
        let refreshes = 0;
        let contexts = 0;
        refreshSessions = async () => { refreshes += 1; };
        fetchAgentContext = async () => { contexts += 1; };
        _showChatFor = async () => true;
        currentSessions = [{
            id: 'fe-worker-id', name: 'fe-worker', scope: '/tmp/fe-scope',
            status: 'idle', model: 'claude-opus-5[1m]', role: 'worker',
            cost_usd: 0, branch: 'main',
        }];
        selectedAgent = 'fe-orch';
        await selectAgent('fe-worker');
        return {refreshes, contexts};
    }""")
    page.close()

    assert state == {"refreshes": 0, "contexts": 1}


def test_chat_expanding_one_message_keeps_neighbor_state(
    dashboard_browser: Browser,
):
    page = _open_tool_fixture_page(dashboard_browser)
    long_body = "line\n" * 60
    page.evaluate(
        """({body}) => {
            addChatEntry('tool', `LegacyTool: ${JSON.stringify({body: body + '-first'})}`,
                         null, null, {tool_use_id: 'tool-first'});
            addChatEntry('tool_result', body + '-result-first', null, null,
                         {tool_use_id: 'tool-first'});
            addChatEntry('tool', `LegacyTool: ${JSON.stringify({body: body + '-second'})}`,
                         null, null, {tool_use_id: 'tool-second'});
            addChatEntry('tool_result', body + '-result-second', null, null,
                         {tool_use_id: 'tool-second'});
        }""",
        {"body": long_body},
    )
    # V-1403: ordinary tools collapse by default; expand activity group & step rows to inspect cards.
    for toggle in page.locator("#chat .t3-activity-toggle").all():
        toggle.click()
    for step_btn in page.locator("#chat .t3-step-header").all():
        step_btn.click()
    tools = page.locator("#chat .chat-tool")
    expect(tools).to_have_count(2)
    before = tools.evaluate_all(
        """nodes => nodes.map(node => ({
            tool: node.querySelector('.tool-body')?.textContent,
            result: node.querySelector('.result-body')?.innerHTML,
        }))"""
    )
    tools.first.click()
    after = tools.evaluate_all(
        """nodes => nodes.map(node => ({
            tool: node.querySelector('.tool-body')?.textContent,
            result: node.querySelector('.result-body')?.innerHTML,
        }))"""
    )
    page.close()

    assert after[0] != before[0]
    assert after[1] == before[1]


def test_truncated_image_generation_history_recovers_without_server_restart(
    dashboard_browser: Browser,
):
    page = dashboard_browser.new_page()
    _route_frontend_sources(page)
    requests: list[int] = []
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))

    def full_log(route):
        requests.append(42)
        route.fulfill(
            status=200,
            content_type="application/json",
            json={
                "id": 42,
                "session_id": "sid-a",
                "type": "tool_result",
                "tool_name": "ImageGeneration",
                "tool_use_id": "image-42",
                "content": json.dumps({
                    "result": "AAAA",
                    "status": "completed",
                    "saved_path": "/tmp/generated-hot.png",
                    "revised_prompt": "Exact item, clear use case, matching prior marketplace style",
                }),
            },
        )

    page.route(re.compile(r".*/api/logs/42$"), full_log)
    page.route(
        "**/api/files/raw?**",
        lambda route: route.fulfill(
            status=200,
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="16" height="12"/>',
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function(
        "() => typeof selectedAgent !== 'undefined' && selectedAgent !== null"
    )
    page.evaluate(
        """() => {
            if (eventSource) { eventSource.close(); eventSource = null; }
            selectedAgent = null;
            window.compactMode = false;
            document.querySelector('#chat').replaceChildren();
            addChatEntry(
                'tool',
                'ImageGeneration: {"status":"in_progress","_codex_item_id":"image-42"}',
                null, null, {id: 41, tool_use_id: 'image-42'}
            );
            addChatEntry(
                'tool_result', '{"result":"AAAA', null, null,
                {id: 42, trunc: 2200000, tool_use_id: 'image-42', tool_name: 'ImageGeneration'}
            );
        }"""
    )

    page.wait_for_timeout(1000)
    state = page.evaluate(
        """() => ({
            prompt: document.querySelector('.codex-image-prompt')?.textContent || '',
            src: document.querySelector('.codex-tool-image')?.getAttribute('src') || '',
            header: document.querySelector('[data-tool-raw-name] .flex.items-center')?.textContent || '',
            html: document.querySelector('#chat').innerHTML,
        })"""
    )
    assert "clear use case" in state["prompt"], (state, requests, page_errors)
    expect(page.locator("#chat")).to_contain_text("✅ Image generated")
    expect(page.locator("#chat .codex-image-prompt")).to_contain_text(
        "matching prior marketplace style"
    )
    assert "generated-hot.png" in state["src"]
    assert requests == [42]
    page.close()


# Красный и на main: #365 (26.08) заменил синхронный путь «ждём расшифровку → вставляем
# в поле → жмём отправить» на «стоп → сообщение улетает сразу, расшифровка догоняет».
# Тест ждёт вставки текста в поле ввода, которой в новом контракте не происходит.
# Переписывать под новый контракт — отдельная задача; блокировать чужие мержи он не должен.
@pytest.mark.skip(reason="проверяет синхронный голосовой ввод, отменённый в #365")
def test_mobile_voice_input_records_transcribes_and_cancels(dashboard_browser: Browser, request):
    root = Path(__file__).parent.parent
    app_source = (root / "app/static/js/app.js").read_text()
    css_source = (root / "app/static/css/style.css").read_text()
    context = dashboard_browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=3,
    )
    request.addfinalizer(context.close)
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    requests = {"transcribe": 0, "send": 0, "body": b"", "content_type": ""}
    fake_media_script = """() => {
            window.__voiceTrackStops = 0;
            window.__voiceGetUserMediaCalls = 0;
            Object.defineProperty(navigator, 'mediaDevices', {
                configurable: true,
                value: {getUserMedia: async () => {
                    window.__voiceGetUserMediaCalls++;
                    return {getTracks: () => [{stop: () => window.__voiceTrackStops++}]};
                }},
            });
            class FakeRecorder {
                static isTypeSupported(type) {
                    return type === 'audio/mp4;codecs=mp4a.40.2';
                }
                constructor(_stream, options = {}) {
                    this.mimeType = options.mimeType || 'audio/mp4';
                    this.state = 'inactive';
                    this.listeners = {};
                    window.__voiceRecorderMimes.push(this.mimeType);
                }
                addEventListener(type, callback) { this.listeners[type] = callback; }
                start() { this.state = 'recording'; }
                stop() {
                    this.state = 'inactive';
                    setTimeout(() => {
                        this.listeners.dataavailable?.({data: new Blob(['recorded'], {type: this.mimeType})});
                        this.listeners.stop?.();
                    }, 80);
                }
            }
            class FakeAudioContext {
                createMediaStreamSource() { return {connect: () => {}}; }
                createAnalyser() {
                    return {
                        fftSize: 256,
                        getByteTimeDomainData: values => {
                            values.fill(128);
                            values[0] = 255;
                        },
                    };
                }
                close() { return Promise.resolve(); }
            }
            Object.defineProperty(window, 'MediaRecorder', {configurable: true, value: FakeRecorder});
            Object.defineProperty(window, 'AudioContext', {configurable: true, value: FakeAudioContext});
        }"""

    def transcribe(route):
        requests["transcribe"] += 1
        requests["body"] = route.request.post_data_buffer or b""
        requests["content_type"] = route.request.headers.get("content-type", "")
        route.fulfill(
            status=200,
            content_type="application/json",
            json={"text": "Надиктованный текст"},
        )

    def unexpected_send(route):
        requests["send"] += 1
        route.fulfill(status=500, content_type="application/json", json={"error": "unexpected"})

    page.route("**/api/transcribe", transcribe)
    page.route("**/api/sessions/*/send", unexpected_send)
    page.route(
        "**/static/js/app.js*",
        lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=app_source,
        ),
    )
    page.route(
        "**/static/css/style.css*",
        lambda route: route.fulfill(
            status=200, content_type="text/css", body=css_source,
        ),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof initVoiceInput === 'function'")
    page.evaluate("window.__voiceRecorderMimes = []")
    page.evaluate(fake_media_script)
    expect(page.locator("#voice-btn")).to_be_visible()

    page.locator("#voice-btn").click()
    page.wait_for_timeout(500)
    state = page.locator("#voice-controls").get_attribute("data-state")
    assert state == "recording", (state, page.locator("#voice-error").text_content(), page_errors)
    page.wait_for_timeout(1100)
    minutes, seconds = map(int, page.locator("#voice-timer").text_content().split(":"))
    assert 1 <= minutes * 60 + seconds < 10
    assert float(page.locator("#voice-level").evaluate(
        "node => node.style.getPropertyValue('--voice-level')"
    )) > 1
    assert page.evaluate("window.__voiceRecorderMimes[0]") == "audio/mp4;codecs=mp4a.40.2"

    with page.expect_response("**/api/transcribe", timeout=5000) as transcribe_response:
        page.locator("#voice-btn").click()
    response = transcribe_response.value
    assert response.status == 200
    assert response.json()["text"] == "Надиктованный текст"
    assert page.evaluate("window.__voiceGetUserMediaCalls") == 1
    assert requests["transcribe"] == 1
    assert requests["send"] == 0
    assert "multipart/form-data; boundary=" in requests["content_type"]
    assert b'filename="voice.m4a"' in requests["body"]
    assert page.evaluate("window.__voiceTrackStops") == 1

    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.locator("#voice-cancel-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'idle'")
    assert requests["transcribe"] == 1
    assert page.evaluate("window.__voiceTrackStops") == 2

    page.evaluate(
        """() => Object.defineProperty(navigator, 'mediaDevices', {
            configurable: true,
            value: {getUserMedia: async () => { throw new DOMException('denied', 'NotAllowedError'); }},
        })"""
    )
    page.locator("#voice-btn").click()
    expect(page.locator("#voice-error")).to_contain_text("Доступ к микрофону запрещён")


@pytest.fixture(scope="module")
def voice_fake_mic_browser(dashboard_browser: Browser):
    """Chromium's real MediaRecorder and IndexedDB with its built-in fake microphone."""
    browser = dashboard_browser.browser_type.launch(args=[
        "--use-fake-device-for-media-stream",
        "--use-fake-ui-for-media-stream",
    ])
    yield browser
    browser.close()


@pytest.fixture
def voice_test_page(voice_fake_mic_browser: Browser):
    contexts = []

    def open_page(
        init_script: str | None = None,
        viewport: dict | None = None,
        is_mobile: bool = False,
    ):
        context = voice_fake_mic_browser.new_context(
            viewport=viewport or {"width": 1280, "height": 800},
            is_mobile=is_mobile,
            has_touch=is_mobile,
            device_scale_factor=2 if is_mobile else 1,
        )
        contexts.append(context)
        page = context.new_page()
        if init_script:
            page.add_init_script(init_script)
        _route_frontend_sources(page)
        root = Path(__file__).resolve().parent.parent
        chat_source = (root / "app/static/js/chat.js").read_text()
        page.route("**/static/js/chat.js*", lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=chat_source,
        ))
        _goto_dashboard(page)
        page.wait_for_function("() => typeof startVoiceInput === 'function' && $('#voice-btn')")
        page.wait_for_function("() => Boolean(selectedAgent && currentScope)")
        return page

    yield open_page
    for context in contexts:
        context.close()


def _voice_screenshot(page: Page, name: str):
    path = Path(__file__).resolve().parent.parent / ".orchestra/tasks/V-860/screenshots"
    path.mkdir(parents=True, exist_ok=True)
    row = page.locator("#chat-input").evaluate("el => el.parentElement.getBoundingClientRect().toJSON()")
    panel = page.locator("#voice-draft").bounding_box()
    bottom = panel["y"] + panel["height"] if panel else row["y"] + row["height"]
    page.screenshot(path=str(path / f"{name}.png"), clip={
        "x": row["x"], "y": max(0, row["y"] - 8), "width": row["width"],
        "height": bottom - row["y"] + 16,
    })


def _voice_v874_screenshot(page: Page, name: str):
    path = Path(__file__).resolve().parent.parent / ".orchestra/tasks/V-874/screenshots"
    path.mkdir(parents=True, exist_ok=True)
    row = page.locator("#chat-input").evaluate("el => el.parentElement.getBoundingClientRect().toJSON()")
    chip = page.locator("#voice-draft").bounding_box()
    viewport = page.viewport_size
    x = max(0, row["x"])
    y = max(0, chip["y"] - 6)
    right = min(viewport["width"], row["x"] + row["width"])
    bottom = min(viewport["height"], row["y"] + row["height"] + 6)
    page.screenshot(path=str(path / f"{name}.png"), clip={
        "x": x, "y": y, "width": right - x, "height": bottom - y,
    })


def test_dashboard_voice_appends_transcript_and_sends_once(
    voice_test_page,
):
    page = voice_test_page()
    sends = []

    def send(route):
        sends.append({
            "url": route.request.url,
            "body": json.loads(route.request.post_data or "{}"),
        })
        route.fulfill(status=200, content_type="application/json", json={"ok": True})

    page.route("**/api/sessions/*/send", send)
    page.route("**/api/transcribe", lambda route: route.fulfill(
        status=200, content_type="application/json", json={"text": "spoken words"},
    ))
    page.locator("#chat-input").fill("already typed")
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.evaluate("""() => {
        window.__voiceStateTransitions = [];
        const panel = document.querySelector('#voice-draft');
        new MutationObserver(records => {
            const states = records.map(record => record.oldValue).filter(Boolean);
            states.push(panel.dataset.state);
            for (const state of states) {
                if (window.__voiceStateTransitions.at(-1) !== state) window.__voiceStateTransitions.push(state);
            }
        }).observe(panel, {attributes: true, attributeOldValue: true, attributeFilter: ['data-state']});
    }""")
    _voice_screenshot(page, "recording")
    page.wait_for_timeout(1200)
    with page.expect_response("**/api/sessions/*/send") as send_response:
        with page.expect_response("**/api/transcribe"):
            page.locator("#voice-btn").click()
    assert send_response.value.status == 200
    page.wait_for_function("() => $('#voice-draft')?.hidden")
    states = page.evaluate("window.__voiceStateTransitions")
    assert "uploading" in states and "transcribing" in states, states
    assert page.locator("#chat-input").input_value() == ""
    assert len(sends) == 1
    assert sends[0]["url"].endswith(f"/api/sessions/{page.evaluate('selectedAgent')}/send")
    assert sends[0]["body"]["message"] == "already typed\n\n🎙 Voice transcription:\nspoken words"
    assert sends[0]["body"]["scope"] == page.evaluate("currentScope")


def test_dashboard_voice_recording_survives_reload(voice_test_page):
    page = voice_test_page()
    page.wait_for_function("() => document.querySelectorAll('#agent-list .agent-item').length >= 2")
    original_agent = page.evaluate("selectedAgent")
    other_agent = page.locator("#agent-list .agent-item").evaluate_all(
        "(nodes, current) => nodes.map(node => node.dataset.agentName).find(name => name !== current)",
        original_agent,
    )
    request_bodies = []
    sends = []

    def transcribe(route):
        request_bodies.append(route.request.post_data_buffer or b"")
        route.fulfill(status=200, content_type="application/json", json={"text": "recovered words"})

    def send(route):
        sends.append({"url": route.request.url, "body": json.loads(route.request.post_data or "{}")})
        route.fulfill(status=200, content_type="application/json", json={"ok": True})

    page.route("**/api/transcribe", transcribe)
    page.route("**/api/sessions/*/send", send)
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.wait_for_timeout(1800)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_function("() => $('#voice-draft') && !$('#voice-draft').hidden", timeout=10000)
    expect(page.locator("#voice-draft-label")).to_contain_text("Voice recording recovered")
    assert page.evaluate("() => _voiceDraftBlob?.size || 0") > 0
    _voice_screenshot(page, "recording-recovered-after-reload")
    page.evaluate("name => { void selectAgent(name); }", other_agent)
    page.wait_for_function("name => selectedAgent === name", arg=other_agent)
    with page.expect_response("**/api/sessions/*/send"):
        with page.expect_response("**/api/transcribe"):
            page.locator("#voice-retry-btn").click()
    page.wait_for_function("() => $('#voice-draft')?.hidden")
    expect(page.locator("#chat-input")).to_have_value("")
    assert len(sends) == 1
    assert sends[0]["url"].endswith(f"/api/sessions/{original_agent}/send")
    assert sends[0]["body"]["message"] == "🎙 Voice transcription:\nrecovered words"
    assert f'name="session_name"\r\n\r\n{original_agent}'.encode() in request_bodies[0]
    page.evaluate("name => { void selectAgent(name); }", original_agent)
    page.wait_for_function("name => selectedAgent === name", arg=original_agent)
    expect(page.locator("#chat-input")).to_have_value("")


def test_dashboard_voice_transcription_failure_keeps_retryable_recording(
    voice_test_page,
):
    page = voice_test_page()
    attempts = 0
    sends = []

    def transcribe(route):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            route.fulfill(status=502, content_type="application/json", json={"error": "transcription unavailable"})
        else:
            route.fulfill(status=200, content_type="application/json", json={"text": "retried words"})

    def send(route):
        sends.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", json={"ok": True})

    page.route("**/api/transcribe", transcribe)
    page.route("**/api/sessions/*/send", send)
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.wait_for_timeout(1200)
    with page.expect_response("**/api/transcribe"):
        page.locator("#voice-btn").click()
    expect(page.locator("#voice-draft-label")).to_contain_text("Transcription failed")
    expect(page.locator("#voice-retry-btn")).to_be_visible()
    expect(page.locator("#voice-delete-btn")).to_be_visible()
    assert page.evaluate("() => _voiceDraftBlob?.size || 0") > 0
    _voice_screenshot(page, "transcription-error-retry-available")
    with page.expect_response("**/api/sessions/*/send"):
        with page.expect_response("**/api/transcribe"):
            page.locator("#voice-retry-btn").click()
    expect(page.locator("#chat-input")).to_have_value("")
    assert attempts == 2
    assert len(sends) == 1
    assert sends[0]["message"] == "🎙 Voice transcription:\nretried words"


def test_dashboard_voice_transcribes_when_indexeddb_is_unavailable(
    voice_test_page,
):
    page = voice_test_page("""
        Object.defineProperty(window, 'indexedDB', {
            configurable: true,
            value: {open() { throw new DOMException('storage blocked', 'SecurityError'); }},
        });
    """)
    page.route("**/api/transcribe", lambda route: route.fulfill(
        status=200, content_type="application/json", json={"text": "spoken without storage"},
    ))
    sends = []

    def send(route):
        sends.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", json={"ok": True})

    page.route("**/api/sessions/*/send", send)
    assert page.evaluate("() => indexedDB.open.toString().includes('storage blocked')")
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    expect(page.locator("#voice-error")).to_be_visible()
    page.wait_for_timeout(1200)
    with page.expect_response("**/api/sessions/*/send"):
        with page.expect_response("**/api/transcribe"):
            page.locator("#voice-btn").click()
    expect(page.locator("#chat-input")).to_have_value("")
    assert len(sends) == 1
    assert sends[0]["message"] == "🎙 Voice transcription:\nspoken without storage"


def test_dashboard_voice_transcript_stays_with_recording_agent_when_selection_changes(
    voice_test_page,
):
    page = voice_test_page()
    page.wait_for_function("() => document.querySelectorAll('#agent-list .agent-item').length >= 2")
    original_agent = page.evaluate("selectedAgent")
    other_agent = page.locator("#agent-list .agent-item").evaluate_all(
        "(nodes, current) => nodes.map(node => node.dataset.agentName).find(name => name !== current)",
        original_agent,
    )
    assert other_agent
    page.locator("#chat-input").fill("draft for original agent")
    pending_route = None
    request_bodies = []
    sends = []

    def transcribe(route):
        nonlocal pending_route
        pending_route = route
        request_bodies.append(route.request.post_data_buffer or b"")

    def send(route):
        sends.append({"url": route.request.url, "body": json.loads(route.request.post_data or "{}")})
        route.fulfill(status=200, content_type="application/json", json={"ok": True})

    page.route("**/api/transcribe", transcribe)
    page.route("**/api/sessions/*/send", send)
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.wait_for_timeout(1200)
    with page.expect_request("**/api/transcribe"):
        page.locator("#voice-btn").click()
    try:
        page.wait_for_function(
            "() => $('#voice-controls')?.dataset.state === 'uploading'", timeout=5000,
        )
        page.evaluate("name => { void selectAgent(name); }", other_agent)
        page.wait_for_function("name => selectedAgent === name", arg=other_agent, timeout=5000)
        assert pending_route is not None
        with page.expect_response("**/api/sessions/*/send") as send_response:
            with page.expect_response("**/api/transcribe"):
                pending_route.fulfill(
                    status=200, content_type="application/json",
                    json={"text": "original agent transcript"},
                )
        assert send_response.value.status == 200
        request_body = request_bodies[0]
    finally:
        if pending_route is not None:
            try:
                pending_route.abort()
            except Exception:
                pass
    page.wait_for_function("() => $('#voice-draft')?.hidden", timeout=10000)
    expect(page.locator("#chat-input")).to_have_value("")
    page.evaluate("name => { void selectAgent(name); }", original_agent)
    page.wait_for_function("name => selectedAgent === name", arg=original_agent)
    expect(page.locator("#chat-input")).to_have_value("")
    assert f'name="session_name"\r\n\r\n{original_agent}'.encode() in request_body
    assert len(sends) == 1
    assert sends[0]["url"].endswith(f"/api/sessions/{original_agent}/send")
    assert sends[0]["body"]["message"] == "draft for original agent\n\n🎙 Voice transcription:\noriginal agent transcript"


@pytest.mark.parametrize(("name", "viewport", "is_mobile"), [
    ("desktop", {"width": 1280, "height": 800}, False),
    ("phone", {"width": 390, "height": 844}, True),
])
def test_dashboard_voice_status_is_compact_above_input(
    voice_test_page, name, viewport, is_mobile,
):
    page = voice_test_page(viewport=viewport, is_mobile=is_mobile)
    pending_send = None

    def transcribe(route):
        route.fulfill(status=200, content_type="application/json", json={"text": "compact words"})

    def send(route):
        nonlocal pending_send
        pending_send = route

    page.route("**/api/transcribe", transcribe)
    page.route("**/api/sessions/*/send", send)
    page.locator("#voice-btn").click()
    page.wait_for_function("() => $('#voice-controls')?.dataset.state === 'recording'")
    page.wait_for_timeout(1200)
    with page.expect_request("**/api/sessions/*/send"):
        with page.expect_response("**/api/transcribe"):
            page.locator("#voice-btn").click()
    try:
        page.wait_for_function("() => $('#voice-draft')?.dataset.state === 'sending'")
        chip = page.locator("#voice-draft").bounding_box()
        row = page.locator("#chat-input").evaluate("el => el.parentElement.getBoundingClientRect().toJSON()")
        assert chip and chip["height"] <= 38, chip
        assert chip["y"] + chip["height"] <= row["y"]
        assert chip["width"] <= row["width"] + 2
        assert page.locator("#voice-progress").get_attribute("role") == "progressbar"
        _voice_v874_screenshot(page, f"{name}-sending-chip")
        assert pending_send is not None
        with page.expect_response("**/api/sessions/*/send"):
            pending_send.fulfill(status=200, content_type="application/json", json={"ok": True})
    finally:
        if pending_send is not None:
            try:
                pending_send.abort()
            except Exception:
                pass
    page.wait_for_function("() => $('#voice-draft')?.hidden")


# ─────────────────────────────────────────────────────────────────────────────
# #197 — интерфейс переживает канал, где часть запросов не доходит
# ─────────────────────────────────────────────────────────────────────────────

_LOSSY_SCOPE = "/tmp/fe-scope"
_LOSSY_SESSIONS = [
    {
        "id": "fe-orch-id", "name": "fe-orch", "scope": _LOSSY_SCOPE, "status": "idle",
        "model": "claude-opus-5[1m]", "role": "orchestrator", "cost_usd": 1.25,
        "branch": "main", "is_orchestrator": True,
    },
    {
        "id": "fe-worker-id", "name": "fe-worker", "scope": _LOSSY_SCOPE, "status": "idle",
        "model": "claude-opus-5[1m]", "role": "worker", "cost_usd": 0.5,
        "branch": "task-197/fe-worker", "parent_name": "fe-orch",
    },
]
_LOSSY_STATS = {"active": 0, "total_sessions": 2, "total_cost_usd": 1.75}
_LOSSY_ORCHS = [
    {"id": "fe-orch-id", "name": "fe-orch", "scope": _LOSSY_SCOPE, "status": "idle"},
]
_LOSSY_USAGE = {
    "anthropic": {
        "five_hour": {"utilization": 41, "resets_at": None},
        "seven_day": {"utilization": 62, "resets_at": None},
    },
    "codex": {}, "grok": None, "orchestra": {}, "voice_cost_usd": 0.0,
    "subscription_cost": "",
}


def _lossy_payload(path: str):
    """Тело ответа для путей первой загрузки. Неизвестный путь — пустой объект."""
    if path == "/api/sessions":
        return _LOSSY_SESSIONS
    if path == "/api/stats":
        return _LOSSY_STATS
    if path == "/api/orchestrators":
        return _LOSSY_ORCHS
    if path == "/api/usage":
        return _LOSSY_USAGE
    if path == "/api/models":
        return {"models": [{"id": "claude-opus-5-5[1m]", "name": "Opus 5.5"}],
                "proxy_connected": True}
    if path == "/api/logs/sync":
        return {"logs": [], "max_log_id": 0, "live_sessions": []}
    if path.endswith("/context"):
        return {"percentage": 12, "total_tokens": 1200, "max_tokens": 10000}
    if path.endswith("/logs"):
        return []
    return {}


def _install_lossy_api(page: Page, drop: dict):
    """Маршрут /api/: `drop['on']` — множество путей, которые НЕ доходят.

    Недошедший запрос эмулируется `route.abort()` — это TypeError в fetch, ровно то,
    что видит браузер при обрыве TLS-хендшейка (ТСПУ роняет ~17% коннектов). Ответ
    сервера с ошибкой — это ДРУГОЕ состояние, и в этом тесте оно не проверяется.
    """
    def api_route(route):
        path = route.request.url.split("?")[0].split("/api")[-1]
        path = "/api" + path
        if path.endswith("/stream"):
            route.fulfill(status=200, content_type="text/event-stream", body="")
            return
        if path in drop["on"]:
            drop.setdefault("dropped", []).append(path)
            route.abort()
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_lossy_payload(path)),
        )

    page.route(re.compile(r"/api/"), api_route)


def test_dashboard_survives_lossy_channel_from_snapshot(dashboard_browser: Browser):
    """Пункт 2 #197: недошедший запрос показывает прошлые данные, а не пустоту.

    Два захода в ОДНОМ browser context — иначе localStorage не переживает перезагрузку
    и снимок проверять было бы негде. Первый заход всё получает и сохраняет снимок,
    второй теряет ровно те запросы, из которых строится интерфейс.
    """
    context = dashboard_browser.new_context()
    try:
        warm = context.new_page()
        drop = {"on": set()}
        _install_lossy_api(warm, drop)
        _route_frontend_sources(warm)
        _goto_dashboard(warm)
        warm.wait_for_function("() => typeof snapshotSave === 'function'")
        # Положительный контроль: без него «снимок пуст» и «снимок не читается»
        # выглядели бы одинаково зелёными на сломанном кеше.
        warm.wait_for_function(
            "() => document.querySelectorAll('#agent-list .agent-item').length >= 2",
            timeout=8000,
        )
        warm.wait_for_function("() => !!snapshotLoad('usage')", timeout=8000)
        warm.wait_for_function(
            f"() => !!snapshotLoad('sessions:{_LOSSY_SCOPE}')", timeout=8000
        )
        saved = warm.evaluate(
            """() => Object.keys(localStorage)
                .filter(k => k.startsWith('orchestra_snapshot:'))"""
        )
        warm.close()

        assert saved, "первый заход обязан сохранить хоть один снимок"

        cold = context.new_page()
        lossy = {"on": {"/api/sessions", "/api/stats", "/api/usage", "/api/orchestrators"}}
        _install_lossy_api(cold, lossy)
        _route_frontend_sources(cold)
        _goto_dashboard(cold)
        cold.wait_for_function("() => typeof snapshotLoad === 'function'")

        cold.wait_for_function(
            "() => document.querySelectorAll('#agent-list .agent-item').length >= 2",
            timeout=15000,
        )
        cold.wait_for_function(
            "() => (document.querySelector('#usage-bar')?.innerText || '').includes('5h')",
            timeout=15000,
        )
        state = cold.evaluate(
            """() => ({
                agents: document.querySelectorAll('#agent-list .agent-item').length,
                usageText: document.querySelector('#usage-bar')?.innerText || '',
                statsText: document.querySelector('#stats-line')?.innerText || '',
                tabs: document.querySelectorAll('#orch-tabs [data-scope]').length,
                notice: document.querySelector('#connection-banner')?.innerText || '',
                phase: document.querySelector('#connection-banner')?.dataset.phase || '',
                detail: document.querySelector('#connection-banner .connection-detail')?.innerText || '',
                usageUnavailable:
                    (document.querySelector('#usage-bar')?.innerText || '')
                        .includes('Usage unavailable'),
            })"""
        )
        cold.close()
    finally:
        context.close()

    assert lossy["dropped"], "тест обязан реально ронять запросы, иначе он ничего не мерит"
    # Главное утверждение задачи: панели заполнены, хотя ни один из этих запросов не дошёл.
    assert state["agents"] >= 2, f"список агентов пуст на потерянном канале: {state}"
    assert not state["usageUnavailable"], f"usage показал пустоту вместо снимка: {state}"
    assert "5h" in state["usageText"], f"usage не восстановлен из снимка: {state}"
    assert "2" in state["statsText"], f"stats не восстановлен из снимка: {state}"
    # Честность: данные показаны, но помечены как несвежие с меткой времени.
    assert state["phase"] in {"offline", "degraded", "recovering"}, f"нет пометки о кеше: {state}"
    assert state["detail"], f"нет причины состояния канала: {state}"
    assert "sessions:" in state["notice"] or "usage:" in state["notice"], (
        f"нет источника сохранённых данных: {state}"
    )


def test_dashboard_shows_error_class_when_nothing_cached(dashboard_browser: Browser):
    """Пункт 5 #197: нечего показать — назови ПРИЧИНУ, а не молчи.

    Отдельный context: пустой localStorage — это и есть проверяемое условие.
    """
    context = dashboard_browser.new_context()
    try:
        page = context.new_page()
        lossy = {"on": {"/api/sessions", "/api/stats", "/api/orchestrators"}}
        _install_lossy_api(page, lossy)
        _route_frontend_sources(page)
        _goto_dashboard(page)
        page.wait_for_function("() => typeof snapshotLoad === 'function'")
        page.wait_for_function(
            "() => document.querySelector('#connection-banner')?.dataset.phase === 'offline'",
            timeout=15000,
        )
        notice = page.evaluate(
            "() => ({phase: document.querySelector('#connection-banner').dataset.phase, "
            "detail: document.querySelector('#connection-banner .connection-detail')?.innerText || ''})"
        )
        page.close()
    finally:
        context.close()

    assert notice["phase"] == "offline"
    assert notice["detail"]


def test_api_retry_spaces_attempts_with_jitter():
    """Пункт 1 #197: повторы не идут вплотную — иначе все три попадают в одно окно потерь."""
    source = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
    body = source.split("async function api(url, opts = {})", 1)[1].split(
        "// === Rate Limit Banner", 1,
    )[0]

    assert "_API_RETRY_JITTER_MS" in body, "между попытками нет джиттера"
    assert "Math.random()" in body, "пауза обязана быть случайной, иначе она не разносит попытки"
    assert "await new Promise" in body, "пауза должна реально ждать, а не только считаться"


def test_chat_request_uses_reserved_slot_ahead_of_background_gets(
    dashboard_browser: Browser,
):
    page = _open_chat_snapshot_page(dashboard_browser)
    state = page.evaluate("""async () => {
        for (const key of [..._pollers.keys()]) _pollStop(key);
        if (eventSource) { eventSource.close(); eventSource = null; }
        refreshController?.abort();
        const deadline = performance.now() + 5000;
        while (_apiActiveGets !== 0 && performance.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, 10));
        }
        if (_apiActiveGets !== 0) throw new Error(`active GETs never drained: ${_apiActiveGets}`);

        const originalFetch = window.fetch;
        const gates = new Map();
        window.fetch = url => new Promise(resolve => gates.set(String(url), resolve));
        const requests = [1, 2, 3].map(i => api(`/test/background-${i}`));
        await new Promise(resolve => setTimeout(resolve, 0));
        const fourthBackground = api('/test/background-4');
        const chat = api('/test/chat', {priority: 'critical'});
        await new Promise(resolve => setTimeout(resolve, 0));
        const beforeRelease = [...gates.keys()];

        for (const resolve of [...gates.values()]) {
            resolve(new Response('{}', {status: 200, headers: {'content-type': 'application/json'}}));
        }
        const queuedDeadline = performance.now() + 1000;
        while (!gates.has('/test/background-4') && performance.now() < queuedDeadline) {
            await new Promise(resolve => setTimeout(resolve, 0));
        }
        const queued = gates.get('/test/background-4');
        if (!queued) throw new Error('background request was never released');
        queued(new Response('{}', {status: 200, headers: {'content-type': 'application/json'}}));
        await Promise.all([...requests, fourthBackground, chat]);
        window.fetch = originalFetch;
        return {beforeRelease};
    }""")
    page.close()

    assert "/test/chat" in state["beforeRelease"]
    assert "/test/background-4" not in state["beforeRelease"]


def test_video_preview_controls_autohide_while_playing(
    dashboard_browser: Browser, tmp_path
):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required to build a real video fixture")
    clip = tmp_path / "clip.webm"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
         "testsrc=size=640x360:rate=10:duration=8", "-c:v", "libvpx", "-b:v", "200k", str(clip)],
        check=True,
    )
    body = clip.read_bytes()
    page = dashboard_browser.new_page(viewport={"width": 1000, "height": 700})
    _route_frontend_sources(page)
    page.route(
        "**/api/files/raw*",
        lambda route: route.fulfill(status=200, content_type="video/webm", body=body),
    )
    _goto_dashboard(page)
    page.wait_for_function("() => typeof openFilePreview === 'function'")
    page.evaluate("openFilePreview('/tmp/clip.webm')")
    video = page.locator("#file-preview-content video")
    expect(video).to_have_count(1)
    page.wait_for_function("() => document.querySelector('#file-preview-content video').readyState >= 2")
    controls = "() => document.querySelector('#file-preview-content video').controls"

    assert page.evaluate(controls) is True  # paused: visible
    page.evaluate("document.querySelector('#file-preview-content video').muted = true")
    page.evaluate("document.querySelector('#file-preview-content video').play()")
    page.mouse.move(500, 300)
    assert page.evaluate(controls) is True
    page.screenshot(path=".orchestra/tasks/V-994/before-controls-visible.png")

    page.wait_for_function(f"({controls})() === false", timeout=4000)
    assert page.evaluate("getComputedStyle(document.querySelector('#file-preview-content video')).cursor") == "none"
    page.screenshot(path=".orchestra/tasks/V-994/after-controls-hidden.png")

    page.mouse.move(520, 310)
    assert page.evaluate(controls) is True  # mouse move reveals
    page.wait_for_function(f"({controls})() === false", timeout=4000)
    page.evaluate("document.querySelector('#file-preview-content video').dispatchEvent(new Event('touchstart'))")
    assert page.evaluate(controls) is True  # tap reveals

    page.evaluate("document.querySelector('#file-preview-content video').pause()")
    page.wait_for_timeout(2600)
    assert page.evaluate(controls) is True  # paused stays visible
    page.close()


# === V-1322: T3-style sidebar, Actions dropdown, connection banner and reload bugs ===

_V1322_SHOTS = Path(__file__).resolve().parent.parent / ".orchestra/tasks/V-1322"


def test_v1322_sidebar_collapses_and_persists(dashboard_browser: Browser):
    context = dashboard_browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    _pin_english(page)
    _goto_dashboard(page)
    expect(page.locator("#orch-sidebar #orch-tabs")).to_be_visible()
    expect(page.locator("#orch-sidebar #new-orch-btn")).to_be_visible()
    assert page.locator("#orch-sidebar #lang-switch").count() == 1
    assert page.locator("#orch-sidebar #stats-line").count() == 1
    _V1322_SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(_V1322_SHOTS / "desktop-1440.png"))
    chat_before = page.locator("#chat").bounding_box()["width"]
    page.click("#sidebar-toggle")
    expect(page.locator("#orch-sidebar")).to_be_hidden()
    assert page.evaluate("localStorage.getItem('orchestra_sidebar_collapsed')") == "1"
    page.click("#inspector-toggle")
    expect(page.locator("#right-panel")).to_be_hidden()
    chat_after = page.locator("#chat").bounding_box()["width"]
    assert chat_after > chat_before
    assert chat_after / 1440 >= 0.5
    page.screenshot(path=str(_V1322_SHOTS / "collapsed-sidebar-1440.png"))
    page.reload()
    page.wait_for_selector("#agent-list", state="attached")
    expect(page.locator("#orch-sidebar")).to_be_hidden()
    expect(page.locator("#right-panel")).to_be_hidden()
    page.click("#sidebar-toggle")
    expect(page.locator("#orch-sidebar")).to_be_visible()
    context.close()


def test_v1322_actions_dropdown_has_labels_and_descriptions(dashboard_browser: Browser):
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    _pin_english(page)
    _goto_dashboard(page)
    page.evaluate("document.querySelectorAll('#actions-menu .action-icon').forEach(b => b.classList.remove('hidden'))")
    expect(page.locator("#actions-menu")).to_be_hidden()
    page.click("#actions-menu-btn")
    expect(page.locator("#actions-menu")).to_be_visible()
    rows = page.locator("#actions-menu .action-row")
    assert rows.count() >= 5
    for i in range(rows.count()):
        assert rows.nth(i).locator("b").inner_text().strip()
        assert rows.nth(i).locator("small").inner_text().strip()
    for btn_id in ("compact-btn", "restart-cli-btn", "clear-session-btn", "view-prompt-btn", "subagents-btn"):
        assert page.locator(f"#actions-menu #{btn_id}").count() == 1
    page.keyboard.press("Escape")
    expect(page.locator("#actions-menu")).to_be_hidden()
    page.close()


def test_v1322_slow_responses_do_not_flash_unstable_banner(dashboard_browser: Browser):
    page = dashboard_browser.new_page()
    _pin_english(page)
    _goto_dashboard(page)
    state = page.evaluate("""() => {
        Connection.resetForTest();
        const t = new DOMException('signal timed out', 'TimeoutError');
        Connection.fail('/api/models', t); Connection.fail('/api/models', t);
        const early = Connection.state.phase;
        Connection.ok('/api/models');
        Connection.fail('/api/models', t);
        const afterOk = Connection.state.phase;
        Connection.fail('/api/models', t); Connection.fail('/api/models', t);
        return {early, afterOk, sustained: Connection.state.phase};
    }""")
    assert state["early"] == "online"
    assert state["afterOk"] == "online"
    assert state["sustained"] == "degraded"
    page.evaluate("Connection.ok('/api/models')")
    expect(page.locator("#connection-banner")).to_be_hidden()
    page.close()


def test_v1322_generation_header_never_reloads_page(dashboard_browser: Browser):
    page = dashboard_browser.new_page()
    _pin_english(page)
    _goto_dashboard(page)
    page.evaluate("window.__v1322_marker = 'alive'; Connection.resetForTest();")

    def headers(gen, started=""):
        return ("({headers: {get: n => ({'X-Orchestra-Generation': '%s', 'X-Orchestra-Started-At': '%s'})[n] || null}})"
                % (gen, started))

    started = datetime.now(timezone.utc).isoformat()
    page.evaluate(
        "() => { Connection.state.generation = '';"
        " try { localStorage.removeItem('orchestra_server_generation'); } catch (e) {}"
        f" Connection.observe({headers('g1', started)}, '/api/models'); }}"
    )
    assert page.evaluate("Connection.state.phase") == "online"  # first visit is not a restart
    page.evaluate(f"Connection.observe({headers('g2')}, '/api/models'); Connection.observe({headers('g3')}, '/api/models')")
    assert page.evaluate("window.__v1322_marker") == "alive"  # no location.reload happened
    page.close()


def test_v1322_quota_pill_click_opens_focused_popover(dashboard_browser: Browser):
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    _pin_english(page)
    _goto_dashboard(page)
    page.evaluate("""() => {
        _usageData = {anthropic: {five_hour: {utilization: 12, resets_at: new Date(Date.now()+3600e3).toISOString(), window_minutes: 300},
                                   seven_day: {utilization: 30, resets_at: new Date(Date.now()+86400e3).toISOString(), window_minutes: 10080}},
                      codex: {}, orchestra: {}};
        renderUsageBar();
    }""")
    chip = page.locator('[data-usage-compact-provider="claude"]')
    expect(chip).to_be_visible()
    assert chip.evaluate("el => getComputedStyle(el).cursor") == "pointer"
    chip.click()
    popover = page.locator("#usage-popover")
    expect(popover).to_be_visible()
    assert popover.get_attribute("data-focus") == "claude"
    expect(popover.locator('[data-usage-provider="claude"].usage-provider-focused')).to_have_count(1)
    chip.click()  # second click on the same pill closes it
    expect(popover).to_have_count(0)
    chip.click()
    expect(page.locator("#usage-popover")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#usage-popover")).to_have_count(0)
    page.close()


def test_v1322_gate_chip_inline_and_answers_toggle_in_settings(dashboard_browser: Browser):
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    _pin_english(page)
    _goto_dashboard(page)
    page.evaluate("""() => {
        _usageData = {anthropic: {}, codex: {}, orchestra: {}};
        renderUsageBar();
    }""")
    chip = page.locator('#usage-bar [data-usage-compact-provider="gate"]')
    expect(chip).to_be_visible()
    expect(page.locator("#quota-lines")).to_be_hidden()  # no separate allowance row
    chip.click()
    expect(page.locator("#quota-lines.ql-popover-open")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#quota-lines")).to_be_hidden()
    assert page.locator("#sidebar-controls #chat-answers-toggle").count() == 1
    page.close()
