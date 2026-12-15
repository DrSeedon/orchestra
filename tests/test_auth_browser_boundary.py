import hashlib
import hmac
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth import BrowserBoundaryMiddleware, create_session


@pytest.fixture
def dashboard(monkeypatch):
    from app.db import init_db
    from app.main import app

    monkeypatch.setenv("DASHBOARD_USER", "operator")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-password")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-internal-token")
    init_db()
    return TestClient(app, base_url="https://dashboard.example.test")


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/sessions"),
        ("POST", "/api/sessions"),
        ("GET", "/api/sessions/sample/stream"),
        ("GET", "/uploads/sample.txt"),
        ("GET", "/charts/sample.png"),
        ("POST", "/login"),
        ("POST", "/logout"),
    ],
)
def test_cross_site_requests_rejected_before_credentials_or_route(dashboard, method, path):
    response = dashboard.request(method, path, headers={
        "Sec-Fetch-Site": "cross-site", "Authorization": "Bearer test-internal-token",
    })
    assert response.status_code == 403
    assert response.json() == {"error": "cross_origin_request"}


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": ""},
        {"Origin": "null"},
        {"Origin": "https://foreign.example.test"},
        {"Origin": "http://dashboard.example.test", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "https://dashboard.example.test:8443"},
        {"Origin": "https://dashboard.example.test/path"},
        [("Origin", "https://dashboard.example.test"), ("Origin", "https://foreign.example.test")],
    ],
)
def test_api_rejects_mismatched_origins_and_metadata(dashboard, headers):
    response = dashboard.get("/api/sessions", headers=headers)
    assert response.status_code == 403
    assert response.json() == {"error": "cross_origin_request"}


def test_same_origin_none_and_headerless_credentials(dashboard, monkeypatch):
    from app.mcp_proof import WORKFLOW_ID_HEADER, WORKFLOW_TOKEN_HEADER
    from app.routes import workflows

    dashboard.cookies.set("session", create_session("operator"))
    for headers in (
        {"Sec-Fetch-Site": "same-origin", "Origin": "https://DASHBOARD.example.test:443"},
        {"Sec-Fetch-Site": "none"},
        {"Origin": "https://dashboard.example.test"},
    ):
        assert dashboard.get("/api/sessions", headers=headers).status_code == 200
    dashboard.cookies.clear()
    assert dashboard.get("/api/sessions").status_code == 401
    assert dashboard.get("/api/sessions", headers={"Authorization": "Bearer test-internal-token"}).status_code == 200

    authorize = AsyncMock()
    monkeypatch.setattr(workflows, "authorize", authorize)
    assert dashboard.get("/api/sessions", headers={
        WORKFLOW_ID_HEADER: "sample", WORKFLOW_TOKEN_HEADER: "test-grant",
    }).status_code == 200
    authorize.assert_awaited_once()


@pytest.mark.parametrize(
    "origin,status",
    [("https://dashboard.example.test:443", 200), ("https://example.test", 200),
     ("https://ignored.example.test", 403), ("http://example.test", 403)],
)
def test_reverse_proxy_accepts_host_and_first_forwarded_host(dashboard, origin, status):
    response = dashboard.get("http://dashboard.example.test/api/sessions", headers={
        "Authorization": "Bearer test-internal-token",
        "X-Forwarded-Host": " EXAMPLE.test:443, ignored.example.test",
        "X-Forwarded-Proto": " HTTPS, http",
        "Origin": origin,
        "Sec-Fetch-Site": "same-origin",
    })
    assert response.status_code == status


def test_navigation_and_public_routes(dashboard, monkeypatch):
    navigation = {
        "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
    }
    response = dashboard.get("/", headers=navigation, follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/login"
    response = dashboard.get("/", headers={**navigation, "Sec-Fetch-Dest": "iframe"})
    assert response.status_code == 403
    assert dashboard.get("/login", headers=navigation).status_code == 200
    assert dashboard.get("/static/favicon.svg", headers=navigation).status_code == 200

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test-webhook-secret")
    signature = hmac.new(b"test-webhook-secret", b"{}", hashlib.sha256).hexdigest()
    response = dashboard.post("/api/webhook/github", content=b"{}", headers={
        "X-Hub-Signature-256": f"sha256={signature}", "X-GitHub-Event": "ping",
        "Sec-Fetch-Site": "cross-site", "Origin": "null",
    })
    assert response.json() == {"ok": True, "skipped": "ping"}


@pytest.fixture
def streaming_app():
    app = FastAPI()
    app.add_middleware(BrowserBoundaryMiddleware)

    @app.get("/api/events")
    async def events():
        return StreamingResponse(iter([b"data: ready\n\n"]), media_type="text/event-stream")

    @app.websocket("/api/ws")
    async def websocket(socket: WebSocket):
        await socket.accept()
        await socket.send_text("ready")

    return TestClient(app, base_url="https://dashboard.example.test")


@pytest.mark.parametrize(
    "headers",
    [{}, {"Sec-Fetch-Site": "none"}, {"Sec-Fetch-Site": "same-origin", "Origin": "https://dashboard.example.test"}],
)
def test_stream_and_websocket_accept_allowed_requests(streaming_app, headers):
    response = streaming_app.get("/api/events", headers=headers)
    assert response.status_code == 200
    assert response.text == "data: ready\n\n"
    with streaming_app.websocket_connect("wss://dashboard.example.test/api/ws", headers=headers) as socket:
        assert socket.receive_text() == "ready"


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "null"},
        {"Origin": "https://foreign.example.test"},
    ],
)
def test_websocket_rejects_before_accept(streaming_app, headers):
    with pytest.raises(WebSocketDisconnect) as exc, streaming_app.websocket_connect("/api/ws", headers=headers):
        pytest.fail("A disallowed WebSocket handshake must never reach the handler")
    assert exc.value.code == 1008
