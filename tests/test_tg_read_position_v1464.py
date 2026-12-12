"""Playwright Chromium tests for V-1464: Telegram-style read position & unread divider everywhere."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Browser, Page, expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401


def _make_text_rows(
    session_id: str,
    start_id: int,
    count: int,
    *,
    prefix: str = "Message",
    paragraphs: int = 3,
) -> list[dict]:
    rows = []
    body_pad = "\n\n".join(
        f"Paragraph {p} of detailed context so each bubble has real vertical height."
        for p in range(1, paragraphs + 1)
    )
    for i in range(count):
        log_id = start_id + i
        is_user = i % 3 == 0
        row = {
            "id": log_id,
            "session_id": session_id,
            "ts": f"2026-12-12T10:{(i // 60) % 60:02d}:{i % 60:02d}Z",
            "type": "user_message" if is_user else "text",
            "content": f"{prefix} #{log_id}\n\n{body_pad}",
        }
        if is_user:
            row["origin"] = "user"
            row["origin_detail"] = {"senders": ["owner"]}
        rows.append(row)
    return rows


def _make_harness(
    browser: Browser,
    *,
    lang: str = "ru",
    orchestrators: list[dict],
    sessions_by_scope: dict[str, list[dict]],
    logs_by_key: dict[tuple[str, str], list[dict]],
    initial_receipts: dict[str, int] | None = None,
) -> tuple[Page, dict, list[str], list[str]]:
    """Open real dashboard with deterministic mocked API/SSE state and real localStorage."""
    page = browser.new_page(viewport={"width": 1280, "height": 760})
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    state = {
        "orchestrators": orchestrators,
        "sessions_by_scope": sessions_by_scope,
        "logs_by_key": logs_by_key,
        "log_fetches": [],
    }

    receipts_json = json.dumps(initial_receipts) if initial_receipts is not None else "null"
    page.add_init_script(
        f"""
        (() => {{
            window.__ORCH_LANG__ = {json.dumps(lang)};
            try {{
                if (!sessionStorage.getItem('__v1464_seeded')) {{
                    sessionStorage.setItem('__v1464_seeded', '1');
                    localStorage.removeItem('orchestraChatReadReceipts');
                    localStorage.removeItem('lastOrchScope');
                    localStorage.removeItem('lastOrchName');
                    const seeded = {receipts_json};
                    if (seeded) {{
                        localStorage.setItem('orchestraChatReadReceipts', JSON.stringify(seeded));
                    }}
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
            state["log_fetches"].append((scope, agent, parsed.query))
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
        route.continue_()

    page.route("**/api/**", _route_api)
    page.goto(f"{tf._DASHBOARD_ORIGIN}/", wait_until="domcontentloaded")
    page.wait_for_selector("#chat", timeout=15000)
    return page, state, console_errors, page_errors


def _wait_chat_loaded(page: Page, expected_agent: str, expected_last_id: int) -> None:
    page.wait_for_function(
        """([agent, lastId]) => {
            const chat = document.querySelector('#chat');
            return typeof selectedAgent !== 'undefined'
                && selectedAgent === agent
                && typeof _chatSnapshotReady !== 'undefined'
                && _chatSnapshotReady === true
                && Boolean(chat && chat.querySelector(`[data-chat-log-id="${lastId}"]`));
        }""",
        arg=[expected_agent, expected_last_id],
        timeout=10000,
    )
    # Allow two animation frames for _afterPaint & read-frontier rAF to settle.
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _chat_metrics(page: Page) -> dict:
    return page.evaluate(
        """() => {
            const chat = $('#chat');
            const bounds = chat.getBoundingClientRect();
            const divider = chat.querySelector(':scope > .chat-unread-divider');
            const nextNode = divider ? divider.nextElementSibling : null;
            const prevNode = divider ? _prevVisibleChatNode(divider) : null;
            const btn = $('#chat-jump-latest');
            const badge = btn ? btn.querySelector('.chat-jump-badge') : null;
            const key = _chatPositionKey();
            const lastRead = _chatReadReceipt(key);
            const visibleIds = [...chat.querySelectorAll(':scope > [data-chat-log-id]')]
                .filter(n => {
                    const r = n.getBoundingClientRect();
                    return r.height > 0 && r.top < bounds.bottom - 1 && r.bottom > bounds.top + 1;
                })
                .map(n => Number(n.dataset.chatLogId));
            const belowUnreadIds = [...chat.querySelectorAll(':scope > [data-chat-log-id]')]
                .filter(n => {
                    const r = n.getBoundingClientRect();
                    const id = Number(n.dataset.chatLogId);
                    return r.height > 0 && r.top >= bounds.bottom - 1 && (lastRead === null || id > lastRead);
                })
                .map(n => Number(n.dataset.chatLogId));
            return {
                key,
                lastRead,
                scrollTop: chat.scrollTop,
                scrollHeight: chat.scrollHeight,
                clientHeight: chat.clientHeight,
                gapFromBottom: chat.scrollHeight - chat.scrollTop - chat.clientHeight,
                chatFollow: _chatFollow,
                hasDivider: Boolean(divider),
                dividerText: divider ? divider.textContent.trim() : '',
                dividerOlderThanWindow: divider ? divider.dataset.olderThanWindow === '1' : false,
                dividerTopRel: divider ? divider.getBoundingClientRect().top - bounds.top : null,
                firstUnreadId: nextNode ? Number(nextNode.dataset.chatLogId) : null,
                prevReadId: prevNode ? Number(prevNode.dataset.chatLogId) : null,
                jumpHidden: btn ? btn.classList.contains('hidden') : true,
                jumpHasUnread: btn ? btn.classList.contains('has-unread') : false,
                jumpUnreadCount: btn ? Number(btn.dataset.unreadCount || 0) : 0,
                jumpBadgeText: badge ? badge.textContent.trim() : '',
                visibleIds,
                belowUnreadCount: belowUnreadIds.length,
            };
        }"""
    )


def test_v1464_orchestrator_switch_with_unread_messages_and_badge(dashboard_browser: Browser):
    """Switch away from orch-alpha after reading up to #110 -> #111..#125 arrive -> switch back ->
    divider right before #111, scrolled to boundary (NOT bottom!), and jump button shows unread count."""
    scope_a = "/proj/alpha"
    scope_b = "/proj/beta"
    orchs = [
        {"id": "sa", "name": "alpha-orchestrator", "scope": scope_a, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
        {"id": "sb", "name": "beta-orchestrator", "scope": scope_b, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    sessions = {
        scope_a: [orchs[0]],
        scope_b: [orchs[1]],
    }
    logs = {
        (scope_a, "alpha-orchestrator"): _make_text_rows("sa", 101, 10, prefix="Alpha"),
        (scope_b, "beta-orchestrator"): _make_text_rows("sb", 201, 8, prefix="Beta"),
    }
    page, state, console_errors, page_errors = _make_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=orchs,
        sessions_by_scope=sessions,
        logs_by_key=logs,
    )
    try:
        _wait_chat_loaded(page, "alpha-orchestrator", 110)
        initial = _chat_metrics(page)
        # First-ever open: opens at bottom and records #110 as lastReadLogId.
        assert initial["gapFromBottom"] <= 4
        assert initial["hasDivider"] is False
        assert initial["jumpHidden"] is True
        assert initial["lastRead"] == 110

        # Switch to beta-orchestrator.
        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orchestrator"]').click()
        _wait_chat_loaded(page, "beta-orchestrator", 208)

        # 15 new messages (#111..#125) arrive in alpha-orchestrator while user is on beta.
        # Note: deliberately do NOT set _unreadTabs — restore must work regardless of _unreadTabs!
        state["logs_by_key"][(scope_a, "alpha-orchestrator")] = _make_text_rows("sa", 101, 25, prefix="Alpha")

        # Switch back to alpha-orchestrator.
        page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orchestrator"]').click()
        _wait_chat_loaded(page, "alpha-orchestrator", 125)

        after = _chat_metrics(page)
        assert after["hasDivider"] is True
        assert after["dividerText"] == "Непрочитанные сообщения"
        assert after["firstUnreadId"] == 111
        assert after["prevReadId"] == 110
        # Positioned at the unread boundary, NOT jumped to bottom!
        assert after["gapFromBottom"] > 200
        assert after["chatFollow"] is False
        assert 110 in after["visibleIds"] or 111 in after["visibleIds"]
        assert 0 <= after["dividerTopRel"] < after["clientHeight"] * 0.65
        # Scroll-to-bottom button visible with accurate unread count badge.
        assert after["jumpHidden"] is False
        assert after["jumpHasUnread"] is True
        assert after["jumpUnreadCount"] == after["belowUnreadCount"] > 0
        assert after["jumpBadgeText"] == str(after["jumpUnreadCount"])

        # Scroll partway down -> unread badge decreases dynamically.
        prev_unread = after["jumpUnreadCount"]
        page.evaluate(
            """() => {
                const chat = $('#chat');
                chat.dispatchEvent(new Event('wheel'));
                chat.scrollTop += 450;
            }"""
        )
        page.wait_for_function(
            """prev => Number($('#chat-jump-latest').dataset.unreadCount || 0) < prev""",
            arg=prev_unread,
            timeout=5000,
        )
        mid = _chat_metrics(page)
        assert 0 < mid["jumpUnreadCount"] < prev_unread
        assert mid["lastRead"] > 110 and mid["lastRead"] < 125

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_v1464_worker_and_suborchestrator_read_position_and_noise_exclusion(dashboard_browser: Browser):
    """Workers and sub-orchestrators save & restore read position just like top orchestrators,
    and collapsed T3 noise groups do not count as unread message bubbles."""
    scope = "/proj/main"
    orchs = [
        {"id": "so", "name": "main-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    worker_a = {"id": "sw1", "name": "worker-alpha", "scope": scope, "status": "idle", "role": "worker", "model": "hub-gemini-4-neon"}
    sub_orch = {"id": "ss1", "name": "sub-cto", "scope": scope, "status": "idle", "role": "orchestrator", "parent_name": "main-orchestrator", "model": "gpt-6.3-astra"}
    sessions = {scope: [orchs[0], sub_orch, worker_a]}
    logs = {
        (scope, "main-orchestrator"): _make_text_rows("so", 301, 6, prefix="Main"),
        (scope, "worker-alpha"): _make_text_rows("sw1", 401, 10, prefix="WorkerA"),
        (scope, "sub-cto"): _make_text_rows("ss1", 501, 10, prefix="SubCTO"),
    }
    page, state, console_errors, page_errors = _make_harness(
        dashboard_browser,
        lang="en",
        orchestrators=orchs,
        sessions_by_scope=sessions,
        logs_by_key=logs,
    )
    try:
        _wait_chat_loaded(page, "main-orchestrator", 306)
        page.wait_for_selector('[data-agent-name="worker-alpha"]', timeout=10000)

        # Open worker-alpha and read up to #410.
        page.locator('[data-agent-name="worker-alpha"]').click()
        _wait_chat_loaded(page, "worker-alpha", 410)
        assert _chat_metrics(page)["lastRead"] == 410

        # Open sub-cto and read up to #510.
        page.locator('[data-agent-name="sub-cto"]').click()
        _wait_chat_loaded(page, "sub-cto", 510)
        assert _chat_metrics(page)["lastRead"] == 510

        # Switch back to main-orchestrator while new messages + collapsed tool noise arrive on both.
        page.locator('[data-agent-name="main-orchestrator"]').click()
        _wait_chat_loaded(page, "main-orchestrator", 306)

        noise_rows = [
            {"id": 411, "session_id": "sw1", "ts": "2026-12-12T11:00:01Z", "type": "thinking", "content": "Internal reasoning"},
            {"id": 412, "session_id": "sw1", "ts": "2026-12-12T11:00:02Z", "type": "tool", "content": 'Bash: {"command":"ls"}', "tool_use_id": "t412"},
            {"id": 413, "session_id": "sw1", "ts": "2026-12-12T11:00:03Z", "type": "tool_result", "content": "ok", "tool_use_id": "t412"},
        ]
        state["logs_by_key"][(scope, "worker-alpha")] = (
            _make_text_rows("sw1", 401, 10, prefix="WorkerA")
            + noise_rows
            + _make_text_rows("sw1", 414, 14, prefix="WorkerA")
        )
        state["logs_by_key"][(scope, "sub-cto")] = _make_text_rows("ss1", 501, 24, prefix="SubCTO")

        # Re-open worker-alpha -> divider sits before first visible bubble #414 (skipping collapsed noise!).
        page.locator('[data-agent-name="worker-alpha"]').click()
        _wait_chat_loaded(page, "worker-alpha", 427)
        w_state = _chat_metrics(page)
        assert w_state["hasDivider"] is True
        assert w_state["dividerText"] == "Unread messages"
        assert w_state["firstUnreadId"] == 414
        assert w_state["gapFromBottom"] > 200
        assert w_state["jumpHidden"] is False
        assert w_state["jumpUnreadCount"] > 0

        # Re-open sub-cto -> divider sits before #511 and does not jump to bottom.
        page.locator('[data-agent-name="sub-cto"]').click()
        _wait_chat_loaded(page, "sub-cto", 524)
        s_state = _chat_metrics(page)
        assert s_state["hasDivider"] is True
        assert s_state["dividerText"] == "Unread messages"
        assert s_state["firstUnreadId"] == 511
        assert s_state["gapFromBottom"] > 200
        assert s_state["jumpHidden"] is False
        assert s_state["jumpUnreadCount"] > 0

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_v1464_read_to_bottom_reopen_and_full_page_reload(dashboard_browser: Browser):
    """Reading down to bottom clears badge & updates localStorage; switch away/back AND full page reload
    open cleanly at bottom with no stale divider; new messages after reload restore at boundary."""
    scope_a = "/proj/reload-a"
    scope_b = "/proj/reload-b"
    orchs = [
        {"id": "ra", "name": "reload-a-orchestrator", "scope": scope_a, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
        {"id": "rb", "name": "reload-b-orchestrator", "scope": scope_b, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    sessions = {scope_a: [orchs[0]], scope_b: [orchs[1]]}
    logs = {
        (scope_a, "reload-a-orchestrator"): _make_text_rows("ra", 601, 24, prefix="ReloadA"),
        (scope_b, "reload-b-orchestrator"): _make_text_rows("rb", 701, 6, prefix="ReloadB"),
    }
    page, state, console_errors, page_errors = _make_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=orchs,
        sessions_by_scope=sessions,
        logs_by_key=logs,
        initial_receipts={f"{scope_a}\u0000reload-a-orchestrator": 608},
    )
    try:
        _wait_chat_loaded(page, "reload-a-orchestrator", 624)

        reloaded = _chat_metrics(page)
        assert reloaded["hasDivider"] is True
        assert reloaded["firstUnreadId"] == 609
        assert reloaded["gapFromBottom"] > 200
        assert reloaded["jumpHidden"] is False
        assert reloaded["jumpUnreadCount"] > 0

        # Click scroll-to-bottom button to read all the way down.
        page.locator("#chat-jump-latest").click()
        page.wait_for_function(
            """() => {
                const chat = $('#chat');
                const btn = $('#chat-jump-latest');
                return chat.scrollHeight - chat.scrollTop - chat.clientHeight <= 4
                    && btn.classList.contains('hidden')
                    && _chatReadReceipt(_chatPositionKey()) === 624;
            }""",
            timeout=5000,
        )

        # Switch away and back -> opens cleanly at bottom with NO stale divider.
        page.locator('#orch-tabs .orch-tab[data-orch-name="reload-b-orchestrator"]').click()
        _wait_chat_loaded(page, "reload-b-orchestrator", 706)
        page.locator('#orch-tabs .orch-tab[data-orch-name="reload-a-orchestrator"]').click()
        _wait_chat_loaded(page, "reload-a-orchestrator", 624)

        reopened = _chat_metrics(page)
        assert reopened["hasDivider"] is False
        assert reopened["gapFromBottom"] <= 4
        assert reopened["jumpHidden"] is True
        assert reopened["lastRead"] == 624

        # Full page reload with 0 new messages -> opens cleanly at bottom with no divider.
        page.reload(wait_until="domcontentloaded")
        _wait_chat_loaded(page, "reload-a-orchestrator", 624)
        after_reload_clean = _chat_metrics(page)
        assert after_reload_clean["hasDivider"] is False
        assert after_reload_clean["gapFromBottom"] <= 4
        assert after_reload_clean["jumpHidden"] is True

        # Now new messages arrive before another reload -> reload opens right at the new unread boundary!
        state["logs_by_key"][(scope_a, "reload-a-orchestrator")] = _make_text_rows("ra", 601, 40, prefix="ReloadA")
        page.reload(wait_until="domcontentloaded")
        _wait_chat_loaded(page, "reload-a-orchestrator", 640)
        after_reload_unread = _chat_metrics(page)
        assert after_reload_unread["hasDivider"] is True
        assert after_reload_unread["firstUnreadId"] == 625
        assert after_reload_unread["gapFromBottom"] > 200
        assert after_reload_unread["jumpUnreadCount"] > 0

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_v1464_scrolled_up_and_hidden_tab_sse_never_hijack_scroll_or_last_read(dashboard_browser: Browser):
    """While scrolled up reading unread messages (or when tab is hidden), incoming live SSE messages
    MUST NOT hijack scroll position or advance lastReadLogId; unread counter increments accurately."""
    scope = "/proj/sse"
    orchs = [
        {"id": "ss", "name": "sse-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    sessions = {scope: [orchs[0]]}
    logs = {
        (scope, "sse-orchestrator"): _make_text_rows("ss", 801, 24, prefix="SSE"),
    }
    page, _state, console_errors, page_errors = _make_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=orchs,
        sessions_by_scope=sessions,
        logs_by_key=logs,
        initial_receipts={f"{scope}\u0000sse-orchestrator": 805},
    )
    try:
        _wait_chat_loaded(page, "sse-orchestrator", 824)

        before = _chat_metrics(page)
        assert before["hasDivider"] is True
        assert before["firstUnreadId"] == 806
        assert before["gapFromBottom"] > 200
        saved_scroll_top = before["scrollTop"]
        saved_last_read = before["lastRead"]
        saved_unread_count = before["jumpUnreadCount"]
        assert saved_last_read < 824
        assert saved_unread_count > 0

        # Deliver two new live SSE messages (one regular text, one ACP durable text) while scrolled up.
        page.evaluate(
            """() => {
                window.__emitSse({
                    id: 825,
                    session_id: 'ss',
                    type: 'text',
                    ts: '2026-12-12T12:00:01Z',
                    content: 'Live SSE reply #825\\n\\nExtra paragraph for height.',
                });
                window.__emitSse({
                    id: 826,
                    session_id: 'ss',
                    type: 'text',
                    event_id: 'acp:ss:1:1',
                    ts: '2026-12-12T12:00:02Z',
                    content: 'Live ACP reply #826\\n\\nExtra paragraph for height.',
                });
            }"""
        )
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

        after_sse = _chat_metrics(page)
        assert after_sse["scrollTop"] == pytest.approx(saved_scroll_top, abs=2)
        assert after_sse["lastRead"] == saved_last_read
        assert after_sse["jumpUnreadCount"] == saved_unread_count + 2
        assert after_sse["chatFollow"] is False

        # Now scroll to bottom so user is caught up at #826, then hide the tab (visibilityState='hidden').
        page.locator("#chat-jump-latest").click()
        page.wait_for_function("() => _chatReadReceipt(_chatPositionKey()) === 826", timeout=5000)

        page.evaluate(
            """() => {
                Object.defineProperty(document, 'visibilityState', {
                    configurable: true,
                    get: () => 'hidden',
                });
                document.dispatchEvent(new Event('visibilitychange'));
                // Send 4 long SSE messages while the tab is hidden.
                for (let id = 827; id <= 830; id++) {
                    window.__emitSse({
                        id,
                        session_id: 'ss',
                        type: 'text',
                        ts: `2026-12-12T12:01:0${id - 826}Z`,
                        content: `Hidden-tab message #${id}\\n\\n` + Array(6).fill('Hidden tab body paragraph.').join('\\n\\n'),
                    });
                }
            }"""
        )
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

        hidden_state = _chat_metrics(page)
        # While hidden, lastReadLogId MUST NOT advance past 826 and scroll MUST NOT hijack to bottom!
        assert hidden_state["lastRead"] == 826
        assert hidden_state["gapFromBottom"] > 100
        assert hidden_state["jumpUnreadCount"] > 0

        # Restore visibility -> user sees the unread badge without having lost their place.
        page.evaluate(
            """() => {
                Object.defineProperty(document, 'visibilityState', {
                    configurable: true,
                    get: () => 'visible',
                });
                document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        restored_visible = _chat_metrics(page)
        assert restored_visible["lastRead"] < 830
        assert restored_visible["jumpHidden"] is False
        assert restored_visible["jumpUnreadCount"] > 0

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()


def test_v1464_last_read_older_than_loaded_window_and_bounded_storage(dashboard_browser: Browser):
    """When stored lastReadLogId is older than the earliest loaded message in the #V-1430 window,
    show the localized top-of-window divider, position at top (NO extra fetch!), and enforce bounded localStorage."""
    scope = "/proj/window"
    orchs = [
        {"id": "sw", "name": "win-orchestrator", "scope": scope, "status": "idle", "role": "orchestrator", "model": "gpt-6.3-astra"},
    ]
    sessions = {scope: [orchs[0]]}
    # Loaded window starts at id=1500..1524 (lastRead=500 is far older than window).
    logs = {
        (scope, "win-orchestrator"): _make_text_rows("sw", 1500, 25, prefix="Window"),
    }
    page, state, console_errors, page_errors = _make_harness(
        dashboard_browser,
        lang="ru",
        orchestrators=orchs,
        sessions_by_scope=sessions,
        logs_by_key=logs,
        initial_receipts={f"{scope}\u0000win-orchestrator": 500},
    )
    try:
        _wait_chat_loaded(page, "win-orchestrator", 1524)

        win = _chat_metrics(page)
        # Exactly 1 snapshot fetch — no cascading history fetches!
        assert len(state["log_fetches"]) == 1
        assert win["hasDivider"] is True
        assert win["dividerOlderThanWindow"] is True
        assert win["dividerText"] == "Непрочитанные сообщения (выше загруженного окна)"
        assert win["firstUnreadId"] == 1500
        # Positioned cleanly at the top of the loaded window, NOT bottom!
        assert win["scrollTop"] == 0
        assert win["gapFromBottom"] > 200
        assert win["chatFollow"] is False
        assert win["jumpHidden"] is False
        assert win["jumpUnreadCount"] > 0

        # Bounded localStorage cap: inserting 300 keys must evict oldest and stay <= _CHAT_READ_RECEIPTS_MAX.
        cap_check = page.evaluate(
            """() => {
                for (let i = 1; i <= 300; i++) {
                    _saveChatReadReceipt(`/scope/cap\\u0000agent-${i}`, i * 10);
                }
                const stored = JSON.parse(localStorage.getItem(_CHAT_READ_RECEIPTS_KEY) || '{}');
                const keys = Object.keys(stored);
                return {
                    count: keys.length,
                    cap: _CHAT_READ_RECEIPTS_MAX,
                    hasNewest: stored['/scope/cap\\u0000agent-300'] === 3000,
                    hasOldestEvicted: !('/scope/cap\\u0000agent-1' in stored),
                };
            }"""
        )
        assert cap_check["count"] <= cap_check["cap"]
        assert cap_check["hasNewest"] is True
        assert cap_check["hasOldestEvicted"] is True

        assert console_errors == []
        assert page_errors == []
    finally:
        page.close()
