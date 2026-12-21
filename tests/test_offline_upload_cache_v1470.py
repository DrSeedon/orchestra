"""Playwright Chromium E2E tests for V-1470: Telegram-style offline upload/send queue & bounded offline chat snapshot."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Browser, Page, expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401

# 1x1 PNG (valid minimal image bytes)
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _make_rows(session_id: str, start_id: int, count: int, *, prefix: str = "Msg") -> list[dict]:
    rows = []
    for i in range(count):
        log_id = start_id + i
        is_user = i % 2 == 0
        row = {
            "id": log_id,
            "session_id": session_id,
            "ts": f"2026-12-12T10:00:{i % 60:02d}Z",
            "type": "user_message" if is_user else "text",
            "content": f"{prefix} #{log_id}",
        }
        if is_user:
            row["origin"] = "user"
            row["origin_detail"] = {"senders": ["owner"]}
        rows.append(row)
    return rows


def _open_v1470_harness(
    browser: Browser,
    *,
    lang: str = "ru",
    orchestrators: list[dict],
    sessions_by_scope: dict[str, list[dict]],
    logs_by_key: dict[tuple[str, str], list[dict]],
    clear_storage: bool = True,
) -> tuple[Page, dict, list[str], list[str]]:
    context = browser.new_context(viewport={"width": 1280, "height": 760})
    page = context.new_page()
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    state: dict = {
        "orchestrators": orchestrators,
        "sessions_by_scope": sessions_by_scope,
        "logs_by_key": logs_by_key,
        "upload_mode": "ok",  # "ok" | "abort" | "503" | "413" | "proxy413" | "hold"
        "upload_calls": 0,
        "upload_response": {"path": "/data/uploads/wifi123.png", "url": "/uploads/wifi123.png"},
        "send_mode": "ok",  # "ok" | "abort" | "503" | "400"
        "send_requests": [],
        "send_echo_sse": True,
        "logs_mode": "ok",  # "ok" | "abort" | "delay"
        "logs_delay_gate": None,
        "logs_fetches": 0,
        "next_log_id": 500,
        "context": context,
    }

    page.add_init_script(
        f"""
        (() => {{
            window.__ORCH_LANG__ = {json.dumps(lang)};
            window.__idbOpenCalls = [];
            if (window.indexedDB && typeof window.indexedDB.open === 'function') {{
                const origOpen = window.indexedDB.open.bind(window.indexedDB);
                window.indexedDB.open = function(name, ...rest) {{
                    window.__idbOpenCalls.push(String(name || ''));
                    return origOpen(name, ...rest);
                }};
            }}
            try {{
                if ({json.dumps(clear_storage)} && !sessionStorage.getItem('__v1470_cleared')) {{
                    sessionStorage.setItem('__v1470_cleared', '1');
                    localStorage.removeItem('orchestraChatOfflineSnapshots');
                    localStorage.removeItem('orchestraChatReadReceipts');
                    localStorage.removeItem('lastOrchScope');
                    localStorage.removeItem('lastOrchName');
                }}
            }} catch {{}}
            window.__sseSources = [];
            window.__emitSse = (payload) => {{
                const active = window.__sseSources.filter(s => !s._closed);
                const data = JSON.stringify(payload);
                for (const src of active) {{
                    if (typeof src.onmessage === 'function') {{
                        src.onmessage({{ data }});
                    }}
                }}
            }};
            window.EventSource = class MockEventSource {{
                constructor(url) {{
                    this.url = url;
                    this.readyState = 1;
                    this._closed = false;
                    window.__sseSources.push(this);
                    setTimeout(() => {{
                        if (!this._closed && typeof this.onopen === 'function') this.onopen({{}});
                    }}, 0);
                }}
                close() {{
                    this._closed = true;
                    this.readyState = 2;
                }}
            }};
        }})();
        """
    )

    def _route_api(route):
        parsed = urlparse(route.request.url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        headers = {"Content-Type": "application/json"}

        if path == "/api/upload":
            state["upload_calls"] += 1
            mode = state["upload_mode"]
            if mode == "abort":
                route.abort("failed")
                return
            if mode == "503":
                route.fulfill(status=503, headers=headers, body=json.dumps({"error": "upstream unavailable"}))
                return
            if mode == "413":
                route.fulfill(status=413, json={"error": "file too large (max 2000 MB)"})
                return
            if mode == "proxy413":
                route.fulfill(status=413, content_type="text/html", body="<h1>413 Request Entity Too Large</h1>")
                return
            if mode == "hold":
                state["held_upload"] = route
                return
            route.fulfill(status=200, headers=headers, body=json.dumps(state["upload_response"]))
            return

        if path.startswith("/api/sessions/") and path.endswith("/send"):
            agent = path.split("/")[3]
            raw_body = route.request.post_data or "{}"
            try:
                body = json.loads(raw_body)
            except Exception:
                body = {}
            mode = state["send_mode"]
            if mode == "abort":
                route.abort("failed")
                return
            if mode == "503":
                route.fulfill(status=503, headers=headers, body=json.dumps({"error": "service unavailable"}))
                return
            if mode == "400":
                route.fulfill(status=400, headers=headers, body=json.dumps({"error": "bad request"}))
                return
            state["send_requests"].append({"agent": agent, "body": body})
            route.fulfill(status=200, headers=headers, body=json.dumps({"ok": True}))
            return

        if path == "/api/orchestrators":
            route.fulfill(status=200, headers=headers, body=json.dumps(state["orchestrators"]))
            return

        if path == "/api/sessions":
            scope = (qs.get("scope") or [""])[0]
            rows = state["sessions_by_scope"].get(scope, [])
            route.fulfill(status=200, headers=headers, body=json.dumps(rows))
            return

        if path.startswith("/api/sessions/") and path.endswith("/logs"):
            agent = path.split("/")[3]
            scope = (qs.get("scope") or [""])[0]
            state["logs_fetches"] += 1
            mode = state["logs_mode"]
            if mode == "abort":
                route.abort("failed")
                return
            if mode == "503":
                route.fulfill(status=503, headers=headers, body=json.dumps({"error": "bad gateway"}))
                return
            rows = state["logs_by_key"].get((scope, agent), [])
            route.fulfill(status=200, headers=headers, body=json.dumps(rows))
            return

        if path == "/api/models":
            route.fulfill(status=200, headers=headers, body=json.dumps({"models": [], "scope_policies": {}}))
            return
        if path in ("/api/stats", "/api/usage", "/api/quotas", "/api/restart/pending"):
            route.fulfill(status=200, headers=headers, body=json.dumps({}))
            return
        if path.startswith("/api/owner-activity") or path.startswith("/api/tasks") or path.startswith("/api/jobs"):
            route.fulfill(status=200, headers=headers, body=json.dumps([]))
            return
        if path.startswith("/uploads/") or path.startswith("/api/files/raw"):
            route.fulfill(
                status=200,
                headers={"Content-Type": "image/png"},
                body=base64.b64decode(_TINY_PNG_B64),
            )
            return
        route.continue_()

    page.route("**/api/**", _route_api)
    page.route("**/uploads/**", _route_api)
    page.goto(f"{tf._DASHBOARD_ORIGIN}/", wait_until="domcontentloaded")
    page.wait_for_selector("#chat", timeout=15000)
    return page, state, console_errors, page_errors


def _wait_chat_ready(page: Page, agent: str, last_id: int) -> None:
    page.wait_for_function(
        """([a, id]) => typeof selectedAgent !== 'undefined'
            && selectedAgent === a
            && typeof _chatSnapshotReady !== 'undefined'
            && _chatSnapshotReady === true
            && Boolean(document.querySelector(`#chat [data-chat-log-id="${id}"]`))""",
        arg=[agent, last_id],
        timeout=10000,
    )


def test_v1470_upload_queue_retries_without_red_error_and_recovers_on_online(dashboard_browser: Browser):
    """Transient upload error keeps local preview with waiting-for-network badge (NO red Upload failed),
    exposes cancel/retry buttons, recovers on online; hard 413 shows error without infinite loop; cancel stops retries."""
    scope = "/proj/alpha"
    orch = {"id": "sa", "name": "alpha-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"}
    page, state, _, page_errors = _open_v1470_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=[orch],
        sessions_by_scope={scope: [orch]},
        logs_by_key={(scope, "alpha-orchestrator"): _make_rows("sa", 101, 4)},
    )
    try:
        _wait_chat_ready(page, "alpha-orchestrator", 104)

        # 1) Transient network failure on paste/attach: preview stays, NO red Upload failed toast.
        state["upload_mode"] = "abort"
        page.evaluate(
            """(b64) => {
                const raw = atob(b64);
                const bytes = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
                const file = new File([bytes], 'flaky-shot.png', {type: 'image/png'});
                window.__up1 = _uploadToChat(file, 'flaky-shot.png');
            }""",
            _TINY_PNG_B64,
        )
        card = page.locator(".upload-file-card").first
        expect(card).to_be_visible(timeout=5000)
        expect(card).to_have_attribute("data-upload-status", "waiting_network", timeout=5000)
        expect(card.locator("img.paste-preview-image")).to_be_visible()
        expect(card.locator(".upload-progress-text")).to_contain_text("Жду сеть")
        expect(card.locator(".upload-file-retry")).to_be_visible()
        expect(card.locator(".upload-file-remove")).to_be_visible()
        # No red Upload failed banner above input!
        expect(page.locator("#chat-drop-error")).to_have_count(0)

        # Unblock upload and fire online -> auto-uploads cleanly!
        state["upload_mode"] = "ok"
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        expect(card).to_have_attribute("data-upload-status", "uploaded", timeout=5000)
        expect(card.locator(".upload-file-retry")).to_be_hidden()
        assert "/data/uploads/wifi123.png" in page.locator("#chat-input").input_value()

        # Clear composer before next sub-case
        page.evaluate("() => { $('#chat-input').value = ''; clearPastePreview(); }")

        # 2) Cancel on waiting upload removes card and stops retries even when online fires.
        state["upload_mode"] = "503"
        calls_before_cancel = state["upload_calls"]
        page.evaluate(
            """(b64) => {
                const raw = atob(b64);
                const bytes = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
                const file = new File([bytes], 'cancel-me.png', {type: 'image/png'});
                window.__upCancel = _uploadToChat(file, 'cancel-me.png');
            }""",
            _TINY_PNG_B64,
        )
        cancel_card = page.locator(".upload-file-card").first
        expect(cancel_card).to_have_attribute("data-upload-status", "waiting_network", timeout=5000)
        cancel_card.locator(".upload-file-remove").click()
        expect(page.locator(".upload-file-card")).to_have_count(0)
        calls_after_cancel = state["upload_calls"]
        assert calls_after_cancel > calls_before_cancel
        state["upload_mode"] = "ok"
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        page.wait_for_timeout(150)
        assert state["upload_calls"] == calls_after_cancel

        # 3) Hard 413 client error: shows clear error state, no infinite loop!
        state["upload_mode"] = "413"
        calls_before_413 = state["upload_calls"]
        page.evaluate(
            """() => {
                const file = new File(['heavy'], 'huge.zip', {type: 'application/zip'});
                window.__up413 = _uploadToChat(file, 'huge.zip');
            }"""
        )
        err_card = page.locator(".upload-file-card").first
        expect(err_card).to_have_attribute("data-upload-status", "error", timeout=5000)
        expect(err_card).to_have_class(re.compile(r"is-error"))
        expect(err_card.locator(".upload-file-remove")).to_be_visible()
        # Even if online fires, hard 4xx must not auto-retry infinitely.
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        page.wait_for_timeout(150)
        assert state["upload_calls"] == calls_before_413 + 1
        assert page_errors == []
    finally:
        state["context"].close()


@pytest.mark.parametrize(("lang", "mode", "message"), [
    ("ru", "proxy413", "Файл слишком большой — лимит 500 МБ"),
    ("en", "413", "File is too large — limit 2000 MB"),
])
def test_upload_413_is_local_to_card_and_chat(dashboard_browser: Browser, lang, mode, message):
    alpha = {"id": "sa", "name": "alpha", "scope": "/alpha", "status": "idle", "role": "orchestrator"}
    worker = {**alpha, "id": "sw", "name": "worker", "role": "worker"}
    beta = {**alpha, "id": "sb", "name": "beta", "scope": "/beta"}
    page, state, _, errors = _open_v1470_harness(
        dashboard_browser, lang=lang, orchestrators=[alpha, beta],
        sessions_by_scope={"/alpha": [alpha, worker], "/beta": [beta]},
        logs_by_key={
            (s["scope"], s["name"]): _make_rows(s["id"], start, 2)
            for s, start in [(alpha, 101), (worker, 201), (beta, 301)]
        },
    )
    banner = page.locator("#chat-drop-error")
    cards = page.locator(".upload-file-card")

    def attach(name):
        page.locator("#chat-attachments").set_input_files(
            {"name": name, "mimeType": "video/mp4", "buffer": b"mock video"}
        )

    def assert_clear():
        assert banner.count() == 0
        assert cards.count() == 0

    try:
        _wait_chat_ready(page, "alpha", 102)
        state["upload_mode"] = mode
        attach("first.mp4")
        expect(banner).to_contain_text(message)
        expect(cards.locator(".upload-progress-text")).to_contain_text(message)
        expect(cards.locator(".upload-file-retry")).to_be_hidden()
        page.evaluate("() => { window.dispatchEvent(new Event('online')); window._retryOfflineQueues(); }")
        assert page.evaluate("() => _uploadItems.every(u => u.status === 'error' && !u.retryTimer)")
        assert state["upload_calls"] == 1
        cards.locator(".upload-file-remove").click()
        assert_clear()
        assert page.evaluate("() => window._offlineQueuesSnapshot().uploads") == []
        page.evaluate("() => selectAgent('worker')")
        _wait_chat_ready(page, "worker", 202)
        assert_clear()

        attach("second.mp4")
        expect(banner).to_contain_text("second.mp4")
        attach("third.mp4")
        expect(banner).to_contain_text("third.mp4")
        cards.first.locator(".upload-file-remove").click()
        assert "second.mp4" not in banner.inner_text()
        assert "third.mp4" in banner.inner_text()
        page.evaluate("() => { void selectAgent('alpha'); }")
        assert_clear()
        _wait_chat_ready(page, "alpha", 102)
        assert_clear()

        attach("fourth.mp4")
        expect(banner).to_contain_text(message)
        page.evaluate("() => selectOrchestrator('beta', '/beta')")
        assert_clear()
        _wait_chat_ready(page, "beta", 302)
        assert_clear()
        attach("fifth.mp4")
        expect(banner).to_contain_text(message)
        page.locator("#chat-input").fill("text only")
        page.evaluate("() => sendChat()")
        assert_clear()
        assert [r["body"]["message"] for r in state["send_requests"]] == ["text only"]
        assert state["upload_calls"] == 5
        assert errors == []
    finally:
        state["context"].close()


def test_late_413_does_not_follow_chat_switch_or_retry_on_reconnect(dashboard_browser: Browser):
    alpha = {"id": "sa", "name": "alpha", "scope": "/alpha", "status": "idle", "role": "orchestrator"}
    beta = {**alpha, "id": "sb", "name": "beta", "scope": "/beta"}
    page, state, _, errors = _open_v1470_harness(
        dashboard_browser, orchestrators=[alpha, beta],
        sessions_by_scope={"/alpha": [alpha], "/beta": [beta]},
        logs_by_key={("/alpha", "alpha"): _make_rows("sa", 101, 2), ("/beta", "beta"): _make_rows("sb", 201, 2)},
    )
    try:
        _wait_chat_ready(page, "alpha", 102)
        state["upload_mode"] = "hold"
        page.evaluate("""() => {
            window.pendingUpload = _uploadToChat(new File(['video'], 'late.mp4'), 'late.mp4');
        }""")
        expect(page.locator(".upload-file-card")).to_be_visible()
        page.evaluate("() => selectOrchestrator('beta', '/beta')")
        _wait_chat_ready(page, "beta", 202)
        page.evaluate("() => Object.defineProperty(navigator, 'onLine', {value: false, configurable: true})")
        state["held_upload"].fulfill(status=413, body="")
        page.evaluate("() => window.pendingUpload")
        page.evaluate("() => { delete navigator.onLine; window._retryOfflineQueues(); }")
        expect(page.locator("#chat-drop-error, .upload-file-card")).to_have_count(0)
        page.evaluate("() => selectOrchestrator('alpha', '/alpha')")
        _wait_chat_ready(page, "alpha", 102)
        expect(page.locator("#chat-drop-error")).to_contain_text("500 МБ")
        page.evaluate("() => clearPastePreview()")
        expect(page.locator("#chat-drop-error, .upload-file-card")).to_have_count(0)
        assert state["upload_calls"] == 1

        # A send can claim the upload before its response arrives. The error
        # then belongs to that pending message, never to the next composer.
        state["upload_mode"] = "413"
        page.evaluate("""() => {
            _uploadToChat(new File(['video'], 'queued.mp4'), 'queued.mp4');
            return sendChat();
        }""")
        pending = page.locator("#chat .chat-pending-queued")
        expect(pending).to_contain_text("2000 МБ")
        expect(pending.locator(".chat-pending-retry")).to_be_hidden()
        expect(page.locator("#chat-drop-error")).to_have_count(0)
        page.evaluate("() => window._retryOfflineQueues()")
        pending.locator(".chat-pending-cancel").click()
        page.locator("#chat-input").fill("unrelated message")
        page.evaluate("() => sendChat()")
        assert [r["body"]["message"] for r in state["send_requests"]] == ["unrelated message"]
        assert state["upload_calls"] == 2
        assert errors == []
    finally:
        state["context"].close()


def test_v1470_pending_send_queue_photo_and_text_recovers_once_and_reconciles(dashboard_browser: Browser):
    """Sending text + queued photo while offline renders pending bubble immediately,
    auto-uploads and sends ONCE on reconnect (0 duplicates!), reconciles on SSE echo,
    supports cancel before delivery, and isolates queues per (scope, agent)."""
    scope_a = "/proj/alpha"
    scope_b = "/proj/beta"
    orchs = [
        {"id": "sa", "name": "alpha-orchestrator", "scope": scope_a, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
        {"id": "sb", "name": "beta-orchestrator", "scope": scope_b, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    page, state, _, page_errors = _open_v1470_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=orchs,
        sessions_by_scope={scope_a: [orchs[0]], scope_b: [orchs[1]]},
        logs_by_key={
            (scope_a, "alpha-orchestrator"): _make_rows("sa", 101, 4, prefix="Alpha"),
            (scope_b, "beta-orchestrator"): _make_rows("sb", 201, 3, prefix="Beta"),
        },
    )
    try:
        _wait_chat_ready(page, "alpha-orchestrator", 104)

        # Simulate broken network on upload + send
        state["upload_mode"] = "abort"
        state["send_mode"] = "abort"

        page.evaluate(
            """(b64) => {
                const raw = atob(b64);
                const bytes = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
                const file = new File([bytes], 'uni-wifi.png', {type: 'image/png'});
                _uploadToChat(file, 'uni-wifi.png');
            }""",
            _TINY_PNG_B64,
        )
        expect(page.locator(".upload-file-card")).to_have_attribute("data-upload-status", "waiting_network", timeout=5000)

        # Type text and click Send while attachment is waiting for network
        page.locator("#chat-input").fill("Проверь скрин с вайфая")
        page.locator("#send-btn").click()

        # Composer cleared immediately; pending user bubble rendered with text + local photo preview + waiting badge
        assert page.locator("#chat-input").input_value() == ""
        expect(page.locator("#paste-preview")).to_have_count(0)
        pending = page.locator("#chat .chat-pending-queued")
        expect(pending).to_have_count(1)
        expect(pending).to_contain_text("Проверь скрин с вайфая")
        expect(pending.locator(".chat-pending-thumb img")).to_be_visible()
        expect(pending.locator(".chat-pending-badge")).to_contain_text("Жду сеть")
        expect(pending.locator(".chat-pending-cancel")).to_be_visible()
        assert state["send_requests"] == []

        # Restore network and hammer multiple simultaneous recovery signals -> MUST send ONCE!
        state["upload_mode"] = "ok"
        state["send_mode"] = "ok"
        page.evaluate(
            """() => {
                window.dispatchEvent(new Event('online'));
                window._retryOfflineQueues();
                window._retryOfflineQueues();
            }"""
        )
        page.wait_for_function(
            "() => window._offlineQueuesSnapshot().sends.every(s => s.sent === true)",
            timeout=6000,
        )
        page.wait_for_timeout(150)
        assert len(state["send_requests"]) == 1, f"Expected exactly 1 send, got {state['send_requests']}"
        sent_req = state["send_requests"][0]
        assert sent_req["agent"] == "alpha-orchestrator"
        assert sent_req["body"]["scope"] == scope_a
        assert sent_req["body"]["message"] == "Проверь скрин с вайфая\n/data/uploads/wifi123.png"

        # SSE echoes canonical user_message -> pending bubble reconciles cleanly with ZERO duplicates!
        page.evaluate(
            """(msg) => {
                window.__emitSse({
                    id: 105,
                    session_id: 'sa',
                    type: 'user_message',
                    content: msg,
                    ts: '2026-12-12T10:05:00Z',
                    origin: 'user',
                    origin_detail: { senders: ['owner'] },
                });
            }""",
            sent_req["body"]["message"],
        )
        expect(page.locator("#chat .chat-pending-queued")).to_have_count(0, timeout=5000)
        matching_user_bubbles = page.locator('#chat .chat-user:has-text("Проверь скрин с вайфая")')
        expect(matching_user_bubbles).to_have_count(1)
        expect(page.locator('#chat [data-chat-log-id="105"]')).to_have_count(1)

        # Cancel queued message before delivery -> 0 send requests after reconnect!
        state["send_mode"] = "503"
        page.locator("#chat-input").fill("Отмени меня до доставки")
        page.locator("#send-btn").click()
        cancel_pending = page.locator('#chat .chat-pending-queued:has-text("Отмени меня до доставки")')
        expect(cancel_pending).to_have_count(1, timeout=5000)
        cancel_pending.locator(".chat-pending-cancel").click()
        expect(page.locator("#chat .chat-pending-queued")).to_have_count(0)
        state["send_mode"] = "ok"
        page.evaluate("() => window._retryOfflineQueues()")
        page.wait_for_timeout(150)
        assert len(state["send_requests"]) == 1

        # Cross-session isolation: queue in Alpha while offline -> switch to Beta -> restore -> sends ONLY to Alpha!
        state["send_mode"] = "503"
        page.locator("#chat-input").fill("Только для Альфы")
        page.locator("#send-btn").click()
        expect(page.locator('#chat .chat-pending-queued:has-text("Только для Альфы")')).to_have_count(1, timeout=5000)

        page.evaluate(f"() => selectOrchestrator('beta-orchestrator', {json.dumps(scope_b)})")
        _wait_chat_ready(page, "beta-orchestrator", 203)
        expect(page.locator('#chat .chat-pending-queued')).to_have_count(0)

        state["send_mode"] = "ok"
        page.evaluate("() => window._retryOfflineQueues()")
        page.wait_for_function(
            "() => window._offlineQueuesSnapshot().sends.every(s => s.sent === true)",
            timeout=6000,
        )
        assert len(state["send_requests"]) == 2
        second_req = state["send_requests"][1]
        assert second_req["agent"] == "alpha-orchestrator"
        assert second_req["body"]["scope"] == scope_a
        assert second_req["body"]["message"] == "Только для Альфы"
        # Beta's DOM must remain completely untouched
        assert "Только для Альфы" not in page.locator("#chat").inner_text()
        assert page_errors == []
    finally:
        state["context"].close()


def test_v1470_offline_chat_snapshot_fallback_and_authoritative_refresh(dashboard_browser: Browser):
    """Offline / failed / stalled (>8s) /logs renders bounded offline snapshot + subtle banner
    instead of blank 'Ожидаю восстановления'; online refresh replaces it cleanly and preserves V-1464 read receipts."""
    scope = "/proj/alpha"
    orch = {"id": "sa", "name": "alpha-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"}
    initial_rows = [
        *_make_rows("sa", 101, 6, prefix="CachedHistory"),
        {
            "id": 107,
            "session_id": "sa",
            "ts": "2026-12-12T10:01:00Z",
            "type": "tool",
            "tool_name": "Bash",
            "content": 'Bash: {"command":"echo huge-tool-dump"}',
        },
        {
            "id": 108,
            "session_id": "sa",
            "ts": "2026-12-12T10:01:05Z",
            "type": "text",
            "content": "Visible reply with leaked token sk-testSecretValue1234567890abcdef",
        },
    ]
    page, state, _, page_errors = _open_v1470_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=[orch],
        sessions_by_scope={scope: [orch]},
        logs_by_key={(scope, "alpha-orchestrator"): initial_rows},
    )
    try:
        _wait_chat_ready(page, "alpha-orchestrator", 108)
        # Online normal load -> zero offline banner
        expect(page.locator("#chat-offline-banner")).to_have_count(0)

        # Verify bounded offline snapshot saved in localStorage: excludes tool dumps & scrubs secret tokens!
        saved_snap = page.evaluate(
            f"() => window.ChatOfflineSnapshot.load({json.dumps(scope)}, 'alpha-orchestrator')"
        )
        assert saved_snap is not None
        saved_types = [r["type"] for r in saved_snap["rows"]]
        assert "tool" not in saved_types
        assert any("CachedHistory #106" in r["content"] for r in saved_snap["rows"])
        serialized_snap = json.dumps(saved_snap)
        assert "sk-testSecretValue1234567890abcdef" not in serialized_snap
        assert "[REDACTED]" in serialized_snap

        # Record read receipt at #108 (V-1464)
        page.evaluate("() => { $('#chat').scrollTop = $('#chat').scrollHeight; _captureChatReadFrontier(); }")
        assert page.evaluate("() => _chatReadReceipt(_chatPositionKey())") == 108

        # 1) Never wipe already-rendered chat DOM on reconnect failure!
        state["logs_mode"] = "abort"
        page.evaluate("() => _showChatFor('alpha-orchestrator', '/proj/alpha', {preserveExisting: true})")
        expect(page.locator("#chat-offline-banner")).to_be_visible(timeout=6000)
        expect(page.locator("#chat-offline-banner")).to_contain_text("Офлайн-снимок")
        assert "CachedHistory #106" in page.locator("#chat").inner_text()
        assert "Ожидаю восстановления" not in page.locator("#chat").inner_text()

        # 2) Full reload while /logs fails -> immediately renders bounded offline snapshot + subtle banner (NOT blank)!
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#chat", timeout=15000)
        expect(page.locator("#chat-offline-banner")).to_be_visible(timeout=8000)
        expect(page.locator("#chat-offline-banner")).to_contain_text("Офлайн-снимок · обновлю при подключении")
        expect(page.locator("#chat")).to_contain_text("CachedHistory #106")
        assert "Ожидаю восстановления" not in page.locator("#chat").inner_text()
        assert page.evaluate("() => $('#chat').dataset.offlineSnapshot") == "1"

        # 3) Restore network with a new unread server message #109 -> replaces snapshot cleanly, hides banner, preserves V-1464!
        fresh_rows = [
            *initial_rows,
            {
                "id": 109,
                "session_id": "sa",
                "ts": "2026-12-12T10:02:00Z",
                "type": "text",
                "content": "Fresh authoritative server reply #109",
            },
        ]
        state["logs_by_key"][(scope, "alpha-orchestrator")] = fresh_rows
        state["logs_mode"] = "ok"
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        _wait_chat_ready(page, "alpha-orchestrator", 109)
        expect(page.locator("#chat-offline-banner")).to_be_hidden(timeout=5000)
        expect(page.locator("#chat")).to_contain_text("Fresh authoritative server reply #109")
        assert page.evaluate("() => $('#chat').dataset.offlineSnapshot || ''") == ""
        # V-1464 unread divider preserved cleanly right before #109!
        divider = page.locator("#chat > .chat-unread-divider")
        expect(divider).to_have_count(1)
        next_id = page.evaluate("() => Number(document.querySelector('#chat > .chat-unread-divider')?.nextElementSibling?.dataset?.chatLogId || 0)")
        assert next_id == 109

        # 4) Ordinary online latency must not flash the offline banner. A genuine
        # stall still shows the cached reply until authoritative history arrives.
        slow_res = page.evaluate(
            """async () => {
                let releaseLogs;
                const gate = new Promise(resolve => { releaseLogs = resolve; });
                const origFetchHistory = _fetchHistory;
                _fetchHistory = async () => {
                    await gate;
                    return [{
                        id: 110,
                        session_id: 'sa',
                        ts: '2026-12-12T10:03:00Z',
                        type: 'text',
                        content: 'Slow network finally arrived #110',
                    }];
                };
                try {
                    const p = _showChatFor('alpha-orchestrator', '/proj/alpha');
                    await new Promise(r => setTimeout(r, 80));
                    const at80ms = {
                        offlineFlag: $('#chat').dataset.offlineSnapshot || '',
                        bannerHidden: !document.getElementById('chat-offline-banner') || document.getElementById('chat-offline-banner').classList.contains('hidden'),
                        hasLoadState: Boolean($('#chat').querySelector('.chat-load-state')),
                    };
                    await new Promise(r => setTimeout(r, 520));
                    const snapshotState = () => ({
                        offlineFlag: $('#chat').dataset.offlineSnapshot || '',
                        bannerVisible: Boolean(document.getElementById('chat-offline-banner') && !document.getElementById('chat-offline-banner').classList.contains('hidden')),
                        hasCachedMsg: $('#chat').textContent.includes('Fresh authoritative server reply #109'),
                    });
                    const at600ms = snapshotState();
                    await new Promise(r => setTimeout(r, 7900));
                    const at8500ms = snapshotState();
                    releaseLogs();
                    await p;
                    const afterResolve = {
                        offlineFlag: $('#chat').dataset.offlineSnapshot || '',
                        bannerHidden: !document.getElementById('chat-offline-banner') || document.getElementById('chat-offline-banner').classList.contains('hidden'),
                        hasFreshMsg: $('#chat').textContent.includes('Slow network finally arrived #110'),
                    };
                    return { at80ms, at600ms, at8500ms, afterResolve };
                } finally {
                    _fetchHistory = origFetchHistory;
                }
            }"""
        )
        assert slow_res["at80ms"] == {"offlineFlag": "", "bannerHidden": True, "hasLoadState": True}
        assert slow_res["at600ms"] == {"offlineFlag": "", "bannerVisible": False, "hasCachedMsg": False}
        assert slow_res["at8500ms"] == {"offlineFlag": "1", "bannerVisible": True, "hasCachedMsg": True}
        assert slow_res["afterResolve"] == {"offlineFlag": "", "bannerHidden": True, "hasFreshMsg": True}
        assert page_errors == []
    finally:
        state["context"].close()


def test_v1470_offline_snapshot_bounds_lru_budget_and_zero_indexeddb(dashboard_browser: Browser):
    """Enforces <=20 LRU sessions, <=30 messages/session, <=1500 chars/entry, <=450KB byte budget,
    graceful QuotaExceededError eviction, and 0 IndexedDB usage for chat snapshots."""
    scope = "/proj/bounds"
    orch = {"id": "sb", "name": "bounds-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"}
    page, state, _, page_errors = _open_v1470_harness(
        dashboard_browser,
        lang="en",
        orchestrators=[orch],
        sessions_by_scope={scope: [orch]},
        logs_by_key={(scope, "bounds-orchestrator"): _make_rows("sb", 1, 3)},
    )
    try:
        _wait_chat_ready(page, "bounds-orchestrator", 3)

        metrics = page.evaluate(
            """() => {
                const snap = window.ChatOfflineSnapshot;
                snap.clear();

                // 1) LRU cap: insert 25 sessions -> max 20 retained, oldest 5 evicted
                for (let s = 1; s <= 25; s++) {
                    const rows = [{ id: s, type: 'text', content: 'session ' + s, ts: '2026-12-12T10:00:00Z' }];
                    // Ensure strictly increasing updatedAt
                    const store = snap.readStore();
                    const key = `/lru/${s}\u0000agent-${s}`;
                    store[key] = { scope: `/lru/${s}`, agent: `agent-${s}`, updatedAt: 1000 + s, rows };
                    localStorage.setItem(snap.KEY, JSON.stringify(store));
                }
                snap.save('/lru/26', 'agent-26', [{ id: 26, type: 'text', content: 'newest', ts: '2026-12-12T10:00:00Z' }]);
                const afterLru = snap.readStore();
                const lruKeys = Object.keys(afterLru);
                const oldestEvicted = !Object.prototype.hasOwnProperty.call(afterLru, '/lru/1\u0000agent-1')
                    && !Object.prototype.hasOwnProperty.call(afterLru, '/lru/6\u0000agent-6');
                const newestKept = Object.prototype.hasOwnProperty.call(afterLru, '/lru/26\u0000agent-26');

                // 2) Message count cap (<=30) & content truncation (<=1500 chars)
                snap.clear();
                const manyRows = [];
                for (let i = 1; i <= 50; i++) {
                    manyRows.push({
                        id: i,
                        type: i % 2 === 0 ? 'text' : 'user_message',
                        content: `row-${i}-` + 'X'.repeat(2500),
                        ts: '2026-12-12T10:00:00Z',
                    });
                }
                snap.save('/cap', 'cap-agent', manyRows);
                const capEntry = snap.load('/cap', 'cap-agent');
                const maxLen = Math.max(...capEntry.rows.map(r => r.content.length));

                // 3) Total byte budget (<= 450 KB): try storing 20 sessions * 30 msgs * 1500 chars (~900 KB raw)
                snap.clear();
                const bigRows = Array.from({length: 30}, (_, i) => ({
                    id: i + 1,
                    type: 'text',
                    content: `big-${i}-` + 'A'.repeat(1600),
                    ts: '2026-12-12T10:00:00Z',
                }));
                for (let s = 1; s <= 20; s++) {
                    snap.save(`/budget/${s}`, `b-${s}`, bigRows);
                }
                const rawBudget = localStorage.getItem(snap.KEY) || '';
                const budgetBytes = new TextEncoder().encode(rawBudget).length;
                const budgetSessions = Object.keys(snap.readStore()).length;

                // 4) Graceful QuotaExceededError eviction (never throws)
                const origSetItem = Storage.prototype.setItem;
                let attempts = 0;
                let threw = false;
                Storage.prototype.setItem = function(k, v) {
                    if (k === snap.KEY) {
                        attempts += 1;
                        if (attempts <= 2) {
                            const err = new DOMException('quota exceeded', 'QuotaExceededError');
                            throw err;
                        }
                    }
                    return origSetItem.call(this, k, v);
                };
                try {
                    snap.save('/quota', 'q-agent', [{ id: 1, type: 'text', content: 'fits after evict', ts: '' }]);
                } catch {
                    threw = true;
                } finally {
                    Storage.prototype.setItem = origSetItem;
                }
                const quotaKept = Boolean(snap.load('/quota', 'q-agent'));

                return {
                    lruCount: lruKeys.length,
                    oldestEvicted,
                    newestKept,
                    capMsgCount: capEntry.rows.length,
                    capFirstId: capEntry.rows[0].id,
                    capLastId: capEntry.rows[capEntry.rows.length - 1].id,
                    maxLen,
                    budgetBytes,
                    budgetSessions,
                    quotaAttempts: attempts,
                    quotaThrew: threw,
                    quotaKept,
                    idbOpens: window.__idbOpenCalls.filter(n => !n.includes('voice')),
                };
            }"""
        )

        assert metrics["lruCount"] == 20
        assert metrics["oldestEvicted"] is True
        assert metrics["newestKept"] is True
        assert metrics["capMsgCount"] == 30
        assert metrics["capFirstId"] == 21
        assert metrics["capLastId"] == 50
        assert metrics["maxLen"] <= 1500
        assert metrics["budgetBytes"] <= 450 * 1024
        assert 1 <= metrics["budgetSessions"] < 20
        assert metrics["quotaAttempts"] >= 3
        assert metrics["quotaThrew"] is False
        assert metrics["quotaKept"] is True
        assert metrics["idbOpens"] == []

        # Static contract check: 0 IndexedDB usage in offline snapshot implementation
        app_js = (Path(__file__).parent.parent / "app/static/js/app.js").read_text()
        snap_section = app_js.split("_CHAT_OFFLINE_SNAPSHOTS_KEY", 1)[1].split("async function onOrchestratorChange", 1)[0]
        snap_no_comments = re.sub(r"//[^\n]*", "", snap_section)
        assert "indexedDB" not in snap_no_comments
        assert page_errors == []
    finally:
        state["context"].close()
