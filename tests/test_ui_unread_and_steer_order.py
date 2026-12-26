"""Playwright Chromium regression tests for V-1520:
1. Sidebar orchestrator unread highlight fires ONLY on genuinely new visible replies,
   never on service/status/tool/thinking/turn_end activity or trailing server last_log_id.
2. Mid-turn steer / queued user messages & notices stay strictly below live streaming bubbles
   in exact chronological order, without duplicating or losing text.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Browser, Page, expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401


def _open_v1520_harness(
    browser: Browser,
    *,
    orchestrators: list[dict],
    sessions_by_scope: dict[str, list[dict]],
    logs_by_key: dict[tuple[str, str], list[dict]],
    lang: str = "ru",
) -> tuple[Page, dict, list[str], list[str]]:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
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
        "context": context,
    }

    page.add_init_script(
        f"""
        (() => {{
            window.__ORCH_LANG__ = {json.dumps(lang)};
            try {{
                if (!sessionStorage.getItem('__v1520_inited')) {{
                    sessionStorage.setItem('__v1520_inited', '1');
                    localStorage.removeItem('orchestra_unread_scopes_v1');
                    localStorage.removeItem('orchestra_seen_activity_v1');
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
    page.wait_for_selector("#orch-tabs .orch-tab", timeout=15000)
    return page, state, console_errors, page_errors


def _base_orchs() -> list[dict]:
    return [
        {
            "id": "sess-alpha",
            "name": "alpha-orch",
            "scope": "/tmp/proj-a",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "test-model",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.1,
            "last_turn_ts": "2026-12-14T10:00:00Z",
            "last_assistant_log_id": 102,
            "last_log_id": 108,
            "total_turns": 3,
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "sess-beta",
            "name": "beta-orch",
            "scope": "/tmp/proj-b",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "test-model",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.05,
            "last_turn_ts": "2026-12-14T10:00:00Z",
            "last_assistant_log_id": 50,
            "last_log_id": 52,
            "total_turns": 2,
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "sess-gamma",
            "name": "gamma-orch",
            "scope": "/tmp/proj-c",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "test-model",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.0,
            "last_turn_ts": "2026-12-14T09:50:00Z",
            "last_assistant_log_id": None,
            "last_log_id": 10,
            "total_turns": 1,
            "cache_ttl_seconds": 3600,
        },
    ]


def _base_sessions() -> dict[str, list[dict]]:
    return {
        "/tmp/proj-a": [
            {
                "id": "sess-alpha",
                "name": "alpha-orch",
                "scope": "/tmp/proj-a",
                "status": "idle",
                "model": "test-model",
                "role": "orchestrator",
                "is_orchestrator": True,
            }
        ],
        "/tmp/proj-b": [
            {
                "id": "sess-beta",
                "name": "beta-orch",
                "scope": "/tmp/proj-b",
                "status": "idle",
                "model": "test-model",
                "role": "orchestrator",
                "is_orchestrator": True,
            }
        ],
        "/tmp/proj-c": [
            {
                "id": "sess-gamma",
                "name": "gamma-orch",
                "scope": "/tmp/proj-c",
                "status": "idle",
                "model": "test-model",
                "role": "orchestrator",
                "is_orchestrator": True,
            }
        ],
    }


def _base_logs() -> dict[tuple[str, str], list[dict]]:
    return {
        ("/tmp/proj-a", "alpha-orch"): [
            {
                "id": 101,
                "session_id": "sess-alpha",
                "type": "user_message",
                "origin": "user",
                "origin_detail": {"senders": ["owner"], "subtype": "dashboard"},
                "content": "Check alpha status",
                "ts": "2026-12-14T09:59:00Z",
            },
            {
                "id": 102,
                "session_id": "sess-alpha",
                "type": "text",
                "content": "Alpha looks clean.",
                "ts": "2026-12-14T09:59:30Z",
            },
            {
                "id": 103,
                "session_id": "sess-alpha",
                "type": "tool",
                "content": 'run_command: {"CommandLine": "true"}',
                "tool_use_id": "call-alpha-1",
                "ts": "2026-12-14T09:59:40Z",
            },
            {
                "id": 104,
                "session_id": "sess-alpha",
                "type": "tool_result",
                "content": "ok",
                "tool_use_id": "call-alpha-1",
                "ts": "2026-12-14T09:59:45Z",
            },
            {
                "id": 105,
                "session_id": "sess-alpha",
                "type": "status",
                "content": "turn ended (end_turn)",
                "ts": "2026-12-14T10:00:00Z",
            },
        ],
        ("/tmp/proj-b", "beta-orch"): [
            {
                "id": 50,
                "session_id": "sess-beta",
                "type": "text",
                "content": "Beta ready.",
                "ts": "2026-12-14T10:00:00Z",
            }
        ],
        ("/tmp/proj-c", "gamma-orch"): [
            {
                "id": 10,
                "session_id": "sess-gamma",
                "type": "status",
                "content": "turn ended (silent)",
                "ts": "2026-12-14T09:50:00Z",
            }
        ],
    }


@pytest.mark.parametrize("entry_point", ["marker", "poll"])
def test_sub_orchestrator_activity_never_changes_parent_unread_state(
    dashboard_browser: Browser, entry_point: str,
):
    orchestrators = _base_orchs()[:2]
    parent = orchestrators[0]
    scope = parent["scope"]
    sessions = _base_sessions()
    logs = _base_logs()
    logs[(scope, "parent-orch")] = logs.pop((scope, parent["name"]))
    parent["name"] = sessions[scope][0]["name"] = "parent-orch"
    sub = {
        **parent,
        "id": "sess-sub",
        "name": "sub-orch",
        "parent_name": "parent-orch",
        "last_assistant_log_id": 900,
        "last_log_id": 901,
        "last_turn_ts": "2026-12-14T10:30:00Z",
        "total_turns": 20,
    }
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser, orchestrators=orchestrators, sessions_by_scope=sessions, logs_by_key=logs,
    )
    try:
        expect(page.locator("#chat")).to_contain_text("Alpha looks clean.")
        parent_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="parent-orch"]')
        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        expect(page.locator("#chat")).to_contain_text("Beta ready.")
        if entry_point == "poll":
            state["orchestrators"] = [*orchestrators, sub]
            page.evaluate("""() => {
                const markUnreadTurns = _markUnreadTurns;
                window.polledOrchNames = [];
                _markUnreadTurns = (previous, current) => {
                    window.polledOrchNames.push(current.map(o => o.name));
                    markUnreadTurns(previous, current);
                };
            }""")

        for selected in (False, True):
            if selected:
                parent_tab.click()
                expect(page.locator("#chat")).to_contain_text("Alpha looks clean.")
            page.wait_for_function("() => !document.querySelector('#chat').inert")
            result = page.evaluate("""async ({entryPoint, sub}) => {
                const {scope} = sub;
                if (entryPoint === 'poll') {
                    _orchFreshAt = 0;
                    await refreshSessions({force: true});
                } else {
                    _markUnreadTurns(orchData, [sub]);
                }
                const seen = _loadSeenActivity()[scope];
                return {
                    active: currentScope === scope,
                    unread: _unreadTabs.has(scope),
                    seen: [seen.lastAssistantLogId, seen.lastLogId, seen.lastTurnTs, seen.totalTurns],
                    polled: window.polledOrchNames?.at(-1) ?? null,
                };
            }""", {"entryPoint": entry_point, "sub": sub})
            assert result == {
                "active": selected,
                "unread": False,
                "seen": [parent[key] for key in (
                    "last_assistant_log_id", "last_log_id", "last_turn_ts", "total_turns",
                )],
                "polled": ["parent-orch", "beta-orch"] if entry_point == "poll" else None,
            }
            expect(parent_tab).to_have_attribute("data-unread", "0")
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()


def test_formatContext_distinguishes_omitted_unknown_estimated_and_reported_cache(
    dashboard_browser: Browser,
):
    page, state, _, _ = _open_v1520_harness(
        dashboard_browser, orchestrators=_base_orchs(), sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(), lang="en",
    )
    try:
        assert page.evaluate("""() => {
            const usage = { percentage: 1, total_tokens: 1200, max_tokens: 100000 };
            return [
                {},
                { cache_hit: null, cache_hit_accuracy: 'unknown' },
                { cache_hit_accuracy: 'unknown' },
                { cache_hit: 84.6, cache_hit_accuracy: 'estimated' },
                { cache_hit: 92.34, cache_hit_accuracy: 'reported' },
                { cache_hit: 0 },
                { cache_hit: Infinity },
            ].map(cache => formatContext({ ...usage, ...cache }));
        }""") == [
            "1% (1k/100k)",
            "1% (1k/100k) · cache —",
            "1% (1k/100k) · cache —",
            "1% (1k/100k) · cache ≈85% est",
            "1% (1k/100k) · cache 92.34%",
            "1% (1k/100k) · cache 0.00%",
            "1% (1k/100k)",
        ]
    finally:
        state["context"].close()


@pytest.mark.parametrize("lang,label,short_label", [
    ("ru", "Antigravity сжал контекст", "Сжатие"),
    ("en", "Antigravity compacted context", "Compacted"),
])
def test_hidden_compact_status_renders_localized_badge_without_unread(
    dashboard_browser: Browser, lang: str, label: str, short_label: str,
):
    orchestrators = _base_orchs()
    parent = orchestrators[0]
    logs = _base_logs()
    reset = {"detected": True, "kind": "hidden_autocompact", "prev_pct": 49.3, "new_pct": 5.5}
    history_text = "Antigravity compacted context" if lang == "ru" else "Antigravity сжал контекст"
    status = {
        "id": 100,
        "type": "status",
        "session_id": "sess-alpha",
        "ts": "2026-12-14T09:58:24Z",
        "content": f"🗜 {history_text}: 49.3% → 5.5%",
        "origin": "platform",
        "origin_detail": {"subtype": "hidden_autocompact", "senders": ["Antigravity"], "ref": json.dumps(reset)},
    }
    logs[(parent["scope"], parent["name"])].insert(0, status)
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser, orchestrators=orchestrators, sessions_by_scope=_base_sessions(),
        logs_by_key=logs, lang=lang,
    )
    try:
        badges = page.locator("#chat .chat-hidden-compact-banner")
        expect(badges).to_have_count(1)
        first = badges.first
        capsule = first.locator(".chat-hidden-compact-capsule")
        time = capsule.locator(".chat-time")
        full_label = f"{label} · 49.3% → 5.5%"
        history_time = page.evaluate("(ts) => _formatChatTime(new Date(ts), true)", status["ts"])
        expect(capsule).to_have_attribute("title", full_label)
        expect(capsule).to_have_accessible_name(full_label)
        expect(capsule.locator(".chat-hidden-compact-label")).to_have_text(label)
        expect(capsule.locator(".chat-hidden-compact-values")).to_have_text("· 49.3% → 5.5%")
        expect(capsule.locator(".chat-hidden-compact-short-label")).to_be_hidden()
        expect(capsule.locator("svg[viewBox] path")).to_have_count(1)
        expect(capsule.locator("svg")).to_have_attribute("aria-hidden", "true")
        expect(capsule.locator("svg")).to_have_attribute("stroke", "currentColor")
        expect(capsule).to_have_css("white-space", "nowrap")
        expect(capsule).to_have_css("align-items", "baseline")
        expect(time).to_have_text(history_time)
        expect(time).to_have_css("margin-top", "0px")
        expect(time).to_have_css("font-variant-numeric", "tabular-nums")
        message_time = page.locator("#chat .chat-bot .chat-time").first
        expect(message_time).to_have_css("margin-top", "4px")
        expect(message_time).to_have_css("font-size", "9px")
        assert first.evaluate("""row => {
            const rules = ['::before', '::after'].map(pseudo => getComputedStyle(row, pseudo));
            const height = row.firstElementChild.getBoundingClientRect().height;
            return getComputedStyle(row).display === 'flex'
                && height >= 24 && height <= 28
                && rules.every(style => style.content === '""' && style.height === '1px'
                    && style.backgroundImage.startsWith('linear-gradient('));
        }""")

        older = {**status, "id": 99, "ts": "2026-12-14T09:57:11Z", "origin_detail": None}
        page.route(
            lambda url: parse_qs(urlparse(url).query).get("before_id") == ["100"],
            lambda route: route.fulfill(json=[older]),
        )
        page.evaluate("() => loadMoreLogs()")
        expect(badges).to_have_count(1)
        expect(first).to_have_attribute("data-status-count", "2")
        expect(capsule.locator(".status-repeat-count + .chat-time")).to_have_text(history_time)
        expect(first.locator(".chat-time")).to_have_count(1)

        page.wait_for_function("() => window.__sseSources.some(source => !source._closed && source.onmessage)")
        page.evaluate("""() => {
            const status = { session_id: 'sess-alpha', type: 'status', ts: '2026-12-14T10:02:00Z' };
            const compact = { ...status, id: 110, content: 'Context reduced',
                context_reset: { detected: true, prev_pct: 53.6, new_pct: 0 } };
            window.__emitSse(compact);
            const repeat = { ...compact, id: 111, ts: '2026-12-14T10:02:34Z' };
            window.__emitSse(repeat);
            window.__emitSse(repeat);
            window.__emitSse({ ...status, id: 112, content: '🗜️ Context size unavailable <b>unknown</b> while reconstructing the previous session state',
                kind: 'hidden_autocompact' });
            window.__emitSse({ ...status, id: 113, content: '🗜️ Antigravity compacted context' });
        }""")
        expect(badges).to_have_count(4)
        live = badges.nth(1)
        live_capsule = live.locator(".chat-hidden-compact-capsule")
        expect(live_capsule).to_have_accessible_name(f"{label} · 53.6% → 0%")
        expect(live.locator(".status-repeat-count")).to_have_text("×2")
        expect(live.locator(".chat-time")).to_have_count(1)
        expect(live.locator(".chat-time")).to_have_text(
            page.evaluate("() => _formatChatTime(new Date('2026-12-14T10:02:34Z'), true)")
        )
        unknown = badges.nth(2)
        unknown_text = "Context size unavailable <b>unknown</b> while reconstructing the previous session state"
        expect(unknown.locator(".chat-hidden-compact-label")).to_have_text(unknown_text)
        expect(unknown.locator(".chat-hidden-compact-capsule")).to_have_accessible_name(unknown_text)
        expect(badges.nth(2).locator("b")).to_have_count(0)
        expect(badges.nth(3).locator(".chat-hidden-compact-label")).to_have_text(label)
        assert all("🗜" not in text for text in badges.all_text_contents())

        page.set_viewport_size({"width": 320, "height": 720})
        expect(live_capsule.locator(".chat-hidden-compact-label")).to_be_hidden()
        expect(live_capsule.locator(".chat-hidden-compact-short-label")).to_be_visible()
        expect(live_capsule.locator(".chat-hidden-compact-short-label")).to_have_text(short_label)
        expect(live_capsule).to_have_accessible_name(f"{label} · 53.6% → 0%")
        expect(live_capsule.locator(".chat-hidden-compact-short-label")).to_have_attribute("aria-hidden", "true")
        clipped = badges.evaluate_all("""rows => rows.flatMap(row => {
            const capsule = row.firstElementChild;
            const box = capsule.getBoundingClientRect();
            if (row.scrollWidth > row.clientWidth || box.right > innerWidth) return [capsule.title];
            const text = [...capsule.querySelectorAll('span')].filter(el => el.getClientRects().length);
            return text.filter(el => {
                const range = document.createRange();
                range.selectNodeContents(el);
                const rects = [...range.getClientRects()];
                const canEllipsize = el.matches('.chat-hidden-compact-label');
                return new Set(rects.map(rect => rect.top)).size !== 1
                    || (!canEllipsize && el.scrollWidth > el.clientWidth)
                    || el.getBoundingClientRect().right >= box.right;
            }).map(el => el.textContent);
        })""")
        assert clipped == []
        assert unknown.locator(".chat-hidden-compact-label").evaluate("el => el.scrollWidth > el.clientWidth")
        page.set_viewport_size({"width": 1440, "height": 900})

        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        expect(page.locator("#chat")).to_contain_text("Beta ready.")
        state["orchestrators"] = [
            {**parent, "last_log_id": 114, "last_turn_ts": "2026-12-14T10:03:00Z"}, *orchestrators[1:],
        ]
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')).to_have_attribute("data-unread", "0")
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()


def test_bug1_trailing_service_logs_and_higher_last_log_id_never_mark_unread_on_switch(
    dashboard_browser: Browser,
):
    """Bug 1a/1b: trailing service logs (`tool`, `tool_result`, `thinking`, `status`, `turn_end`)
    and a higher server `last_log_id` must NOT turn an orchestrator tab white/unread upon switching
    chats, polling `/api/orchestrators`, or reloading."""
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser,
        orchestrators=_base_orchs(),
        sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(),
    )
    try:
        page.wait_for_selector("#chat .chat-bot")
        # Seen entry for alpha must already cover server last_log_id (108) >= DOM lastId (105)
        seen_alpha = page.evaluate(
            "() => JSON.parse(localStorage.getItem('orchestra_seen_activity_v1') || '{}')['/tmp/proj-a']"
        )
        assert seen_alpha is not None
        assert seen_alpha["lastLogId"] >= 108, seen_alpha
        assert seen_alpha["lastAssistantLogId"] == 102, seen_alpha

        # Switch to beta-orch
        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        page.wait_for_function("() => currentScope === '/tmp/proj-b' && selectedAgent === 'beta-orch'")

        # Simulate silent/service activity on alpha-orch (running -> idle, last_log_id 108->120,
        # total_turns 3->4, last_turn_ts advanced, while last_assistant_log_id stays 102!)
        running_orchs = [dict(o) for o in state["orchestrators"]]
        for o in running_orchs:
            if o["name"] == "alpha-orch":
                o["status"] = "running"
                o["any_running"] = True
                o["last_log_id"] = 115
            if o["name"] == "gamma-orch":
                o["status"] = "running"
                o["any_running"] = True
                o["last_log_id"] = 18
        state["orchestrators"] = running_orchs
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")

        idle_service_orchs = [dict(o) for o in running_orchs]
        for o in idle_service_orchs:
            if o["name"] == "alpha-orch":
                o["status"] = "idle"
                o["any_running"] = False
                o["last_log_id"] = 120
                o["total_turns"] = 4
                o["last_turn_ts"] = "2026-12-14T10:15:00Z"
                o["last_assistant_log_id"] = 102  # NO new visible message!
            if o["name"] == "gamma-orch":
                o["status"] = "idle"
                o["any_running"] = False
                o["last_log_id"] = 22
                o["total_turns"] = 2
                o["last_turn_ts"] = "2026-12-14T10:15:00Z"
                o["last_assistant_log_id"] = None  # Still zero visible messages!
        state["orchestrators"] = idle_service_orchs
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")

        alpha_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')
        gamma_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="gamma-orch"]')
        expect(alpha_tab).to_have_attribute("data-unread", "0")
        expect(gamma_tab).to_have_attribute("data-unread", "0")

        colors = page.evaluate("""() => {
            const read = name => {
                const el = document.querySelector(`#orch-tabs .orch-tab[data-orch-name="${name}"]`);
                return {
                    isUnread: el.classList.contains('is-unread'),
                    color: getComputedStyle(el).color,
                };
            };
            return { alpha: read('alpha-orch'), gamma: read('gamma-orch') };
        }""")
        assert colors["alpha"]["isUnread"] is False and colors["alpha"]["color"] != "rgb(255, 255, 255)", colors
        assert colors["gamma"]["isUnread"] is False and colors["gamma"]["color"] != "rgb(255, 255, 255)", colors

        # Reload page: neither alpha nor gamma may falsely turn white/unread
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')).to_have_attribute("data-unread", "0")
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="gamma-orch"]')).to_have_attribute("data-unread", "0")

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()


def test_bug1_live_sse_read_reply_and_genuine_unselected_reply_lifecycle(
    dashboard_browser: Browser,
):
    """Bug 1:
    - Reading a live SSE reply + trailing service logs on alpha-orch and switching to beta-orch
      must NOT falsely highlight alpha-orch white on the next `/api/orchestrators` poll.
    - A genuine NEW visible reply on unselected alpha-orch DOES highlight alpha-orch bright white,
      and opening alpha-orch clears it permanently (including after switching away and reloading)."""
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser,
        orchestrators=_base_orchs(),
        sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(),
    )
    try:
        page.wait_for_selector("#chat .chat-bot")
        page.wait_for_function("() => window.__sseSources.length > 0")

        # 1. Live reply + trailing service events arrive over SSE while owner is viewing alpha-orch
        page.evaluate("""() => {
            window.__emitSse({
                id: 200, session_id: 'sess-alpha', type: 'text',
                content: 'Live reply already read by owner.',
                ts: '2026-12-14T10:20:00Z', agent_status: 'running',
            });
            window.__emitSse({
                id: 201, session_id: 'sess-alpha', type: 'thinking',
                content: 'post-check thought', ts: '2026-12-14T10:20:01Z',
            });
            window.__emitSse({
                id: 202, session_id: 'sess-alpha', type: 'status',
                content: 'turn ended (end_turn)', ts: '2026-12-14T10:20:02Z',
                agent_status: 'idle',
            });
        }""")
        expect(page.locator("#chat")).to_contain_text("Live reply already read by owner.")

        # Switch to beta-orch BEFORE /api/orchestrators has polled the new server values!
        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        page.wait_for_function("() => currentScope === '/tmp/proj-b' && selectedAgent === 'beta-orch'")

        # Now /api/orchestrators returns the server state matching what the owner just read live
        synced_orchs = [dict(o) for o in state["orchestrators"]]
        for o in synced_orchs:
            if o["name"] == "alpha-orch":
                o["status"] = "idle"
                o["last_assistant_log_id"] = 200
                o["last_log_id"] = 202
                o["total_turns"] = 4
                o["last_turn_ts"] = "2026-12-14T10:20:02Z"
        state["orchestrators"] = synced_orchs
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")

        alpha_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')
        expect(alpha_tab).to_have_attribute("data-unread", "0")

        # 2. Now alpha-orch posts a GENUINELY NEW visible reply (id=300) while owner is on beta-orch
        state["logs_by_key"][("/tmp/proj-a", "alpha-orch")] = list(
            state["logs_by_key"][("/tmp/proj-a", "alpha-orch")]
        ) + [
            {
                "id": 300,
                "session_id": "sess-alpha",
                "type": "text",
                "content": "Brand new reply while you were in beta.",
                "ts": "2026-12-14T10:30:00Z",
            },
            {
                "id": 301,
                "session_id": "sess-alpha",
                "type": "status",
                "content": "turn ended (end_turn)",
                "ts": "2026-12-14T10:30:01Z",
            },
        ]
        new_reply_orchs = [dict(o) for o in synced_orchs]
        for o in new_reply_orchs:
            if o["name"] == "alpha-orch":
                o["status"] = "idle"
                o["last_assistant_log_id"] = 300
                o["last_log_id"] = 301
                o["total_turns"] = 5
                o["last_turn_ts"] = "2026-12-14T10:30:01Z"
        state["orchestrators"] = new_reply_orchs
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")

        # Must turn bright white + unread!
        expect(alpha_tab).to_have_attribute("data-unread", "1", timeout=5000)
        alpha_style = page.evaluate("""() => {
            const tab = document.querySelector('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]');
            const dot = tab.querySelector('.tab-dot');
            return {
                isUnread: tab.classList.contains('is-unread'),
                color: getComputedStyle(tab).color,
                dotStatus: dot?.dataset.status || '',
            };
        }""")
        assert alpha_style == {
            "isUnread": True,
            "color": "rgb(255, 255, 255)",
            "dotStatus": "ready",
        }, alpha_style

        # 3. Opening alpha-orch clears unread permanently (stays cleared after switch + reload)
        alpha_tab.click()
        page.wait_for_function("() => currentScope === '/tmp/proj-a' && selectedAgent === 'alpha-orch'")
        expect(page.locator("#chat")).to_contain_text("Brand new reply while you were in beta.")
        expect(alpha_tab).to_have_attribute("data-unread", "0")

        page.locator('#orch-tabs .orch-tab[data-orch-name="beta-orch"]').click()
        page.wait_for_function("() => currentScope === '/tmp/proj-b' && selectedAgent === 'beta-orch'")
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")
        expect(alpha_tab).to_have_attribute("data-unread", "0")

        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="alpha-orch"]')).to_have_attribute("data-unread", "0")

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()


@pytest.mark.parametrize("lang,waiting,settling", [
    ("ru", "Ждём завершения", "Агент завершает работу с инструментами"),
    ("en", "Waiting for", "while the tool batch settles"),
])
def test_queued_tool_status_in_history_and_live_chat(dashboard_browser, lang, waiting, settling):
    logs = _base_logs()
    status = {
        "id": 100, "session_id": "sess-alpha", "type": "status", "ts": "2026-12-14T09:58:24Z",
        "content": "message accepted and queued — waiting for run_command (pytest), read_file",
    }
    logs[("/tmp/proj-a", "alpha-orch")].insert(0, status)
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser, orchestrators=_base_orchs(), sessions_by_scope=_base_sessions(),
        logs_by_key=logs, lang=lang,
    )
    try:
        expect(page.locator("#chat")).to_contain_text(f"{waiting} run_command (pytest), read_file")
        page.evaluate("""() => {
            addChatEntry('stream', 'Before queue', null, null, {});
            addChatEntry('status', 'message accepted and queued — waiting for run_command (git) ×2',
                         '2026-12-14T11:00:01Z', null, {id: 9101});
            addChatEntry('status', 'message accepted and queued',
                         '2026-12-14T11:00:02Z', null, {id: 9102});
        }""")
        rows = page.locator("#chat > *").all_inner_texts()
        assert "Before queue" in rows[-3]
        assert f"{waiting} run_command (git) ×2" in rows[-2]
        assert settling in rows[-1]
        assert not console_errors and not page_errors
    finally:
        state["context"].close()


def test_bug2_mid_turn_steer_and_queued_messages_stay_below_live_stream(
    dashboard_browser: Browser,
):
    """Bug 2: sending 2 mid-turn steer/queued messages while the agent is streaming must NEVER
    insert user bubbles or queued notices above the live stream bubble, and subsequent agent
    output must render cleanly below without duplicating text."""
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser,
        orchestrators=_base_orchs(),
        sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(),
    )
    try:
        page.wait_for_selector("#chat .chat-bot")

        rows = page.evaluate("""() => {
            resetChatTransientState();
            const chat = document.querySelector('#chat');
            chat.replaceChildren();

            // 1. Agent starts streaming part 1
            addChatEntry('stream', 'Checking part one of the report...', null, null, {});

            // 2. User sends mid-turn steer message #1 (pending bubble) + server queued notice
            pendingUserMsgs = ['First mid-turn steer'];
            showPendingBubble();
            finalizePending();
            addChatEntry(
                'status',
                'message accepted and queued until the current tool batch finishes',
                '2026-12-14T11:00:01Z',
                null,
                {id: 9001},
            );

            // 3. User sends mid-turn steer message #2 (queued pending send bubble) + queued notice
            _mountPendingSendBubble({
                id: 'qmsg-test-2',
                scope: currentScope,
                agent: selectedAgent,
                afterTurn: false,
                text: 'Second mid-turn steer',
                attachments: [],
                status: 'sending',
                sending: true,
                sent: false,
                cancelled: false,
                reconciled: false,
            });
            addChatEntry(
                'status',
                'message accepted and queued until the current tool batch finishes',
                '2026-12-14T11:00:02Z',
                null,
                {id: 9002},
            );

            // 4. Subsequent agent streaming & final durable text arrive after both steers
            addChatEntry('stream', 'Handled both follow-up messages cleanly.', null, null, {});
            addChatEntry(
                'text',
                'Handled both follow-up messages cleanly.',
                '2026-12-14T11:00:05Z',
                null,
                {id: 9003},
            );

            return [...chat.children].map(el => ({
                isBot: el.classList.contains('chat-bot'),
                isUser: el.classList.contains('chat-user'),
                isStreaming: el.classList.contains('streaming'),
                hasCursor: Boolean(el.querySelector('.typing-cursor')),
                text: el.innerText.trim(),
            }));
        }""")

        assert len(rows) == 6, rows
        # Strict chronological order:
        # [0] sealed stream part 1 -> [1] user 1 -> [2] queued 1 -> [3] user 2 -> [4] queued 2 -> [5] agent reply 2
        assert rows[0]["isBot"] is True and rows[0]["isStreaming"] is False and rows[0]["hasCursor"] is False
        assert "Checking part one of the report..." in rows[0]["text"]
        assert rows[1]["isUser"] is True and "First mid-turn steer" in rows[1]["text"]
        assert "message accepted and queued" in rows[2]["text"]
        assert rows[3]["isUser"] is True and "Second mid-turn steer" in rows[3]["text"]
        assert "message accepted and queued" in rows[4]["text"]
        assert rows[5]["isBot"] is True and rows[5]["isStreaming"] is False
        assert "Handled both follow-up messages cleanly." in rows[5]["text"]
        # Zero duplication of part 1 text in the subsequent reply
        assert "Checking part one" not in rows[5]["text"]

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()


def test_bug2_cumulative_text_exact_match_empty_placeholder_and_acp_chronology(
    dashboard_browser: Browser,
):
    """Bug 2 edge cases:
    A) Cumulative final `text` (part1 + part2) does not duplicate part1 below the user steer.
    B) Matching durable `text` for sealed part1 stamps it in place with zero duplicate bubble.
    C) Empty whitespace `stream` placeholder is dropped cleanly before a user message.
    D) Live ACP stream segment (`acp:s:t:1`) seals above incoming `user_message` + `status` + `system`."""
    page, state, console_errors, page_errors = _open_v1520_harness(
        dashboard_browser,
        orchestrators=_base_orchs(),
        sessions_by_scope=_base_sessions(),
        logs_by_key=_base_logs(),
    )
    try:
        page.wait_for_selector("#chat .chat-bot")

        results = page.evaluate("""() => {
            const chat = document.querySelector('#chat');
            const snap = () => [...chat.children].map(el => ({
                isBot: el.classList.contains('chat-bot'),
                isUser: el.classList.contains('chat-user'),
                isStreaming: el.classList.contains('streaming'),
                segId: el.dataset.segmentId || '',
                logId: el.dataset.chatLogId || '',
                text: el.innerText.trim(),
            }));

            // Case A: cumulative text payload after steer
            resetChatTransientState();
            chat.replaceChildren();
            addChatEntry('stream', 'Part one. ', null, null, {});
            addChatEntry('user_message', 'Steer A', '2026-12-14T11:10:01Z', null, {
                id: 9101, origin: 'user', origin_detail: {senders: ['owner'], subtype: 'dashboard'},
            });
            addChatEntry('status', 'message accepted and queued until the current tool batch finishes', '2026-12-14T11:10:02Z', null, {id: 9102});
            addChatEntry('stream', 'Part two after steer.', null, null, {});
            addChatEntry('text', 'Part one. Part two after steer.', '2026-12-14T11:10:03Z', null, {id: 9103});
            const caseA = snap();

            // Case B: durable text matching sealed part1 with no new stream
            resetChatTransientState();
            chat.replaceChildren();
            addChatEntry('stream', 'Sealed fragment only', null, null, {});
            addChatEntry('user_message', 'Steer B', '2026-12-14T11:11:01Z', null, {
                id: 9201, origin: 'user', origin_detail: {senders: ['owner'], subtype: 'dashboard'},
            });
            addChatEntry('text', 'Sealed fragment only', '2026-12-14T11:11:02Z', null, {id: 9202});
            const caseB = snap();

            // Case C: empty placeholder stream dropped cleanly
            resetChatTransientState();
            chat.replaceChildren();
            addChatEntry('stream', '   ', null, null, {});
            addChatEntry('user_message', 'User after empty stream', '2026-12-14T11:12:01Z', null, {
                id: 9301, origin: 'user', origin_detail: {senders: ['owner'], subtype: 'dashboard'},
            });
            addChatEntry('stream', 'Real reply below', null, null, {});
            addChatEntry('text', 'Real reply below', '2026-12-14T11:12:02Z', null, {id: 9302});
            const caseC = snap();

            // Case D: ACP live text segment + mid-turn user_message + status + system + next ACP segment
            resetChatTransientState();
            chat.replaceChildren();
            addChatEntry('stream', 'ACP segment one', null, null, {item_id: 'acp:s:t:1'});
            addChatEntry('user_message', 'ACP steer message', '2026-12-14T11:13:01Z', null, {
                id: 9401, origin: 'user', origin_detail: {senders: ['owner'], subtype: 'dashboard'},
            });
            addChatEntry('status', 'message accepted and queued until the current tool batch finishes', '2026-12-14T11:13:02Z', null, {id: 9402});
            addChatEntry('system', 'Queued notice', '2026-12-14T11:13:03Z', null, {id: 9403});
            addChatEntry('text', 'ACP segment one', '2026-12-14T11:13:04Z', null, {id: 9404, event_id: 'acp:s:t:1'});
            addChatEntry('stream', 'ACP segment two', null, null, {item_id: 'acp:s:t:2'});
            addChatEntry('text', 'ACP segment two', '2026-12-14T11:13:05Z', null, {id: 9405, event_id: 'acp:s:t:2'});
            const caseD = snap();

            return { caseA, caseB, caseC, caseD };
        }""")

        # Case A: [Part one., Steer A, queued, Part two after steer.] with no Part one duplication
        case_a = results["caseA"]
        assert len(case_a) == 4, case_a
        assert case_a[0]["isBot"] and "Part one." in case_a[0]["text"]
        assert case_a[1]["isUser"] and "Steer A" in case_a[1]["text"]
        assert "message accepted and queued" in case_a[2]["text"]
        assert case_a[3]["isBot"] and "Part two after steer." in case_a[3]["text"]
        assert "Part one." not in case_a[3]["text"]

        # Case B: [Sealed fragment only (stamped id=9202), Steer B] — no duplicate bubble!
        case_b = results["caseB"]
        assert len(case_b) == 2, case_b
        assert case_b[0]["isBot"] and "Sealed fragment only" in case_b[0]["text"] and case_b[0]["logId"] == "9202"
        assert case_b[1]["isUser"] and "Steer B" in case_b[1]["text"]

        # Case C: [User after empty stream, Real reply below] — empty placeholder dropped!
        case_c = results["caseC"]
        assert len(case_c) == 2, case_c
        assert case_c[0]["isUser"] and "User after empty stream" in case_c[0]["text"]
        assert case_c[1]["isBot"] and "Real reply below" in case_c[1]["text"]

        # Case D: [ACP seg 1, ACP steer, queued, system notice, ACP seg 2]
        case_d = results["caseD"]
        assert len(case_d) == 5, case_d
        assert case_d[0]["segId"] == "acp:s:t:1" and "ACP segment one" in case_d[0]["text"]
        assert case_d[1]["isUser"] and "ACP steer message" in case_d[1]["text"]
        assert "message accepted and queued" in case_d[2]["text"]
        assert "Queued notice" in case_d[3]["text"]
        assert case_d[4]["segId"] == "acp:s:t:2" and "ACP segment two" in case_d[4]["text"]

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        state["context"].close()
