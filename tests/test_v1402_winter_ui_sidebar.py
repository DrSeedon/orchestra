"""V-1402: T3 Code-style orchestrator sidebar, SVG status icons, localStorage unread persistence,
3-mode Winter Theme switcher (winter-town / winter-pines / classic), and fast minimap scroll + pill fit.
"""

import json
import os
from pathlib import Path

from playwright.sync_api import Browser, expect

from tests.test_frontend import _goto_dashboard, _pin_english, dashboard_browser  # noqa: F401

QA_DIR = Path(__file__).resolve().parents[1] / ".orchestra/private/winter-ui-qa"
CAPTURE = os.environ.get("V1402_CAPTURE") == "1"


def _sample_orchestrators(turn_map=None):
    t = {
        "/proj/orchestra": "2026-12-09T08:10:00Z",
        "/proj/seedon": "2026-12-09T08:12:00Z",
        "/proj/katya": "2026-12-09T08:15:00Z",
        "/proj/kesha": "2026-12-09T08:05:00Z",
        "/proj/vpn": "2026-12-09T07:45:00Z",
        "/proj/broken": "2026-12-09T07:10:00Z",
    }
    if turn_map:
        t.update(turn_map)
    return [
        {
            "id": "orch-1",
            "name": "Orchestra-orchestrator",
            "scope": "/proj/orchestra",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "hub-gemini-4-neon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.42,
            "last_turn_ts": t["/proj/orchestra"],
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-2",
            "name": "seedon-orchestrator",
            "scope": "/proj/seedon",
            "status": "running",
            "any_running": True,
            "any_waiting": False,
            "model": "hub-gpt-6.2-sol",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 1.15,
            "last_turn_ts": t["/proj/seedon"],
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-3",
            "name": "katya-work-orchestrator",
            "scope": "/proj/katya",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "hub-gemini-4-carbon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.28,
            "last_turn_ts": t["/proj/katya"],
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-4",
            "name": "kesha-tg-bot-orchestrator",
            "scope": "/proj/kesha",
            "status": "idle",
            "any_running": False,
            "any_waiting": True,
            "model": "gpt-6-luna",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.09,
            "last_turn_ts": t["/proj/kesha"],
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-5",
            "name": "VPN-orchestrator",
            "scope": "/proj/vpn",
            "status": "idle",
            "any_running": False,
            "any_waiting": False,
            "model": "claude-sonnet-5-5",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.05,
            "last_turn_ts": t["/proj/vpn"],
            "cache_ttl_seconds": 3600,
        },
        {
            "id": "orch-6",
            "name": "broken-worktree-orchestrator",
            "scope": "/proj/broken",
            "status": "broken",
            "any_running": False,
            "any_waiting": False,
            "model": "hub-gpt-6.2-astra",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.00,
            "last_turn_ts": t["/proj/broken"],
            "cache_ttl_seconds": 3600,
        },
    ]


def _sample_sessions(scope: str):
    orch_name = next(
        (o["name"] for o in _sample_orchestrators() if o["scope"] == scope),
        "Orchestra-orchestrator",
    )
    return [
        {
            "id": "sess-orch",
            "name": orch_name,
            "scope": scope,
            "status": "idle",
            "model": "hub-gemini-4-neon",
            "role": "orchestrator",
            "is_orchestrator": True,
            "cost_usd": 0.42,
            "context_pct": 38,
            "branch": "main",
            "last_turn_ts": "2026-12-09T08:10:00Z",
        },
        {
            "id": "sess-w1",
            "name": "hubneon-winter-ui",
            "scope": scope,
            "status": "running",
            "model": "hub-gemini-4-neon",
            "role": "worker",
            "is_orchestrator": False,
            "cost_usd": 0.14,
            "context_pct": 24,
            "branch": "task-V-1402/hubneon-winter-ui",
            "last_turn_ts": "2026-12-09T08:14:00Z",
        },
        {
            "id": "sess-w2",
            "name": "luna-watch",
            "scope": scope,
            "status": "waiting",
            "model": "gpt-6-luna",
            "role": "worker",
            "is_orchestrator": False,
            "cost_usd": 0.03,
            "context_pct": 12,
            "branch": "main",
            "last_turn_ts": "2026-12-09T08:02:00Z",
        },
    ]


def _sample_chat_logs():
    rows = [
        {
            "id": 101,
            "session_id": "sess-orch",
            "type": "user_message",
            "origin": "user",
            "origin_detail": {"senders": ["user"], "subtype": "dashboard"},
            "content": "Проверь туннель на VPS и покажи статус сервисов в зимней теме",
            "ts": "2026-12-09T08:08:00Z",
        },
        {
            "id": 102,
            "session_id": "sess-orch",
            "type": "assistant",
            "content": (
                "Готово — проверил конфиг `ssh orchestra-vps`, сервисы `orchestra.service` и "
                "`kesha-bot-vps.service` работают стабильно.\n\n"
                "| Сервис | Статус | Память |\n"
                "| --- | --- | --- |\n"
                "| `orchestra.service` | active | 412 MB |\n"
                "| `kesha-bot-vps.service` | active | 128 MB |\n\n"
                "```bash\n"
                "systemctl is-active orchestra.service\n"
                "git rev-parse --short HEAD\n"
                "```\n\n"
                "Все проверки прошли чисто, можно катить обновление."
            ),
            "ts": "2026-12-09T08:09:12Z",
        },
    ]
    # Add 16 more short assistant final turns so the green minimap capsule renders `🏁 17`
    for idx in range(16):
        rows.append(
            {
                "id": 103 + idx * 2,
                "session_id": "sess-orch",
                "type": "user_message",
                "origin": "user",
                "origin_detail": {"senders": ["user"], "subtype": "dashboard"},
                "content": f"Шаг {idx + 2}: проверь `worker-{idx + 1}`",
                "ts": f"2026-12-09T08:{10 + idx // 2:02d}:{(idx % 2) * 30:02d}Z",
            }
        )
        rows.append(
            {
                "id": 104 + idx * 2,
                "session_id": "sess-orch",
                "type": "assistant",
                "content": (
                    f"Проверил `worker-{idx + 1}` в изолированном контуре: статус `idle`, "
                    f"все целевые тесты прошли без регрессий, ветка синхронизирована с актуальным "
                    f"состоянием репозитория, журналы чистые, утечек памяти и зависших процессов не "
                    f"выявлено, замечаний и блокировок не обнаружено — можно продолжать деплой."
                ),
                "ts": f"2026-12-09T08:{10 + idx // 2:02d}:{(idx % 2) * 30 + 10:02d}Z",
            }
        )
    return rows


def _install_mock_routes(page, state):
    def handle_orchs(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(state["orchs"]),
        )

    def handle_sessions(route):
        url = route.request.url
        scope = "/proj/orchestra"
        if "scope=" in url:
            from urllib.parse import parse_qs, urlsplit
            scope = parse_qs(urlsplit(url).query).get("scope", [scope])[0]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_sample_sessions(scope)),
        )

    def handle_stats(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"active": 2, "total_sessions": 6, "total_cost_usd": 1.99}),
        )

    def handle_logs(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(state["logs"]),
        )

    def handle_stream(route):
        route.fulfill(status=200, content_type="text/event-stream", body=": keepalive\n\n")

    page.route("**/api/orchestrators", handle_orchs)
    page.route("**/api/sessions?*", handle_sessions)
    page.route("**/api/stats?*", handle_stats)
    page.route("**/api/sessions/*/logs?*", handle_logs)
    page.route("**/api/sessions/*/stream?*", handle_stream)


def test_sidebar_states_svg_icons_unread_reload_and_3_themes(dashboard_browser: Browser):  # noqa: F811
    state = {"orchs": _sample_orchestrators(), "logs": _sample_chat_logs()[:2]}
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_mock_routes(page, state)
        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')

        # Pre-seed katya-work as unread (finished turn while Orchestra is active) and reload
        page.evaluate("""() => {
            localStorage.setItem('lastOrchScope', '/proj/orchestra');
            localStorage.setItem('lastOrchName', 'Orchestra-orchestrator');
            localStorage.setItem('orchestra_unread_scopes_v1', JSON.stringify(['/proj/katya']));
            localStorage.setItem('orchestra_seen_activity_v1', JSON.stringify({
                '/proj/orchestra': {lastTurnTs: '2026-12-09T08:10:00Z', lastLogId: 102, seenAt: Date.now()},
                '/proj/seedon': {lastTurnTs: '2026-12-09T08:12:00Z', lastLogId: null, seenAt: Date.now()},
                '/proj/katya': {lastTurnTs: '2026-12-09T08:00:00Z', lastLogId: null, seenAt: Date.now()},
                '/proj/kesha': {lastTurnTs: '2026-12-09T08:05:00Z', lastLogId: null, seenAt: Date.now()},
                '/proj/vpn': {lastTurnTs: '2026-12-09T07:45:00Z', lastLogId: null, seenAt: Date.now()},
                '/proj/broken': {lastTurnTs: '2026-12-09T07:10:00Z', lastLogId: null, seenAt: Date.now()},
            }));
        }""")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')
        page.wait_for_selector("#chat .chat-bot")

        # 1. Default theme is winter-town, zero FOUC, CSS tokens applied
        theme_info = page.evaluate("""() => {
            const root = document.documentElement;
            const cs = getComputedStyle(root);
            return {
                attr: root.dataset.theme,
                bg: cs.getPropertyValue('--bg').trim(),
                bgImg: cs.getPropertyValue('--winter-bg-image').trim(),
                redDots: document.querySelectorAll('.tab-unread').length,
            };
        }""")
        assert theme_info["attr"] == "winter-town"
        assert theme_info["bg"] == "#0b1215"
        assert "winter-town.webp" in theme_info["bgImg"]
        assert theme_info["redDots"] == 0

        # 2. Verify ALL sidebar states: right-aligned SVG icons, zero emojis, exact title color machine
        sidebar_check = page.evaluate("""() => {
            const rows = {};
            for (const tab of document.querySelectorAll('#orch-tabs .orch-tab')) {
                const name = tab.dataset.orchName;
                const label = tab.querySelector('.orch-tab-label');
                const dot = tab.querySelector('.tab-dot');
                const svg = dot?.querySelector('svg');
                const tabRect = tab.getBoundingClientRect();
                const labelRect = label.getBoundingClientRect();
                const dotRect = dot.getBoundingClientRect();
                const cs = getComputedStyle(tab);
                rows[name] = {
                    active: tab.classList.contains('active'),
                    unread: tab.classList.contains('is-unread'),
                    dataUnread: tab.dataset.unread,
                    orchState: tab.dataset.orchState,
                    dotStatus: dot.dataset.status,
                    svgIcon: svg?.dataset.statusIcon || '',
                    dotText: dot.textContent.trim(),
                    color: cs.color,
                    fontWeight: Number(cs.fontWeight),
                    iconOnRight: dotRect.left > labelRect.left && dotRect.right <= tabRect.right + 1,
                    redDots: tab.querySelectorAll('.tab-unread').length,
                };
            }
            return rows;
        }""")
        # Unread katya-work: bright white (#ffffff), bold 600, emerald ready SVG on right, 0 red dots
        katya = sidebar_check["katya-work-orchestrator"]
        assert katya["unread"] is True and katya["dataUnread"] == "1"
        assert katya["dotStatus"] == "ready" and katya["svgIcon"] == "ready"
        assert katya["color"] == "rgb(255, 255, 255)"
        assert katya["fontWeight"] >= 550
        assert katya["iconOnRight"] is True
        assert katya["dotText"] == "" and katya["redDots"] == 0

        # Running seedon: muted gray, running spinner SVG on right
        seedon = sidebar_check["seedon-orchestrator"]
        assert seedon["unread"] is False
        assert seedon["dotStatus"] == "running" and seedon["svgIcon"] == "running"
        assert seedon["color"] != "rgb(255, 255, 255)"
        assert seedon["iconOnRight"] is True and seedon["dotText"] == ""

        # Waiting read kesha: muted gray, waiting clock SVG on right
        kesha = sidebar_check["kesha-tg-bot-orchestrator"]
        assert kesha["unread"] is False
        assert kesha["dotStatus"] == "waiting" and kesha["svgIcon"] == "waiting"
        assert kesha["color"] != "rgb(255, 255, 255)"
        assert kesha["iconOnRight"] is True

        # Idle read VPN: muted gray, quiet idle SVG on right
        vpn = sidebar_check["VPN-orchestrator"]
        assert vpn["unread"] is False
        assert vpn["dotStatus"] == "idle" and vpn["svgIcon"] == "idle"
        assert vpn["color"] != "rgb(255, 255, 255)"
        assert vpn["iconOnRight"] is True

        # Active Orchestra: active highlight
        orch = sidebar_check["Orchestra-orchestrator"]
        assert orch["active"] is True and orch["unread"] is False
        assert orch["iconOnRight"] is True

        # Broken worktree: broken triangle SVG
        broken = sidebar_check["broken-worktree-orchestrator"]
        assert broken["dotStatus"] == "broken" and broken["svgIcon"] == "broken"
        assert broken["iconOnRight"] is True

        # Agent list badges & inspector status also use custom SVGs with zero emojis
        agent_svgs = page.evaluate("""() => ({
            agentBadges: [...document.querySelectorAll('#agent-list .agent-status')].map(el => ({
                status: el.dataset.status,
                hasSvg: !!el.querySelector('svg'),
                text: el.innerText.trim(),
            })),
            aiHasSvg: !!document.querySelector('#ai-status svg'),
        })""")
        assert len(agent_svgs["agentBadges"]) >= 2
        assert all(b["hasSvg"] and "⚡" not in b["text"] and "☕" not in b["text"] and "📆" not in b["text"]
                   for b in agent_svgs["agentBadges"])
        assert agent_svgs["aiHasSvg"] is True

        if CAPTURE:
            QA_DIR.mkdir(parents=True, exist_ok=True)
            page.locator("#orch-sidebar").screenshot(path=str(QA_DIR / "sidebar-states.png"))
            page.screenshot(path=str(QA_DIR / "dashboard-winter-town.png"))

        # 3. Switch to winter-pines via Settings 3-way switcher & verify persistence + CSS token
        page.locator("#settings-btn").click()
        expect(page.locator("#theme-switcher")).to_be_visible()
        page.locator('#theme-switcher button[data-theme-choice="winter-pines"]').click()
        pines_info = page.evaluate("""() => ({
            attr: document.documentElement.dataset.theme,
            stored: localStorage.getItem('orchestra_theme'),
            bgImg: getComputedStyle(document.documentElement).getPropertyValue('--winter-bg-image').trim(),
        })""")
        assert pines_info["attr"] == "winter-pines"
        assert pines_info["stored"] == "winter-pines"
        assert "winter-pines.webp" in pines_info["bgImg"]
        page.keyboard.press("Escape")
        if CAPTURE:
            page.screenshot(path=str(QA_DIR / "dashboard-winter-pines.png"))

        # 4. Switch to classic via header #theme-toggle & verify persistence + CSS token cache cleared
        page.locator("#theme-toggle").click()
        classic_info = page.evaluate("""() => ({
            attr: document.documentElement.dataset.theme,
            stored: localStorage.getItem('orchestra_theme'),
            bg: getComputedStyle(document.documentElement).getPropertyValue('--bg').trim(),
            tokenBg: cssToken('--bg'),
        })""")
        assert classic_info["attr"] == "classic"
        assert classic_info["stored"] == "classic"
        assert classic_info["bg"] == "#0a0e17"
        assert classic_info["tokenBg"] == "#0a0e17"
        if CAPTURE:
            page.screenshot(path=str(QA_DIR / "dashboard-classic.png"))

        # Legacy 'winter' in localStorage normalizes cleanly to 'winter-town'
        page.evaluate("() => localStorage.setItem('orchestra_theme', 'winter')")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')
        assert page.evaluate("() => document.documentElement.dataset.theme") == "winter-town"

        # 5. Reload persistence check for unread state:
        # After reload, katya-work is STILL unread (white + emerald check)!
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"].is-unread').count() == 1
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"] .tab-dot[data-status="ready"]').count() == 1

        # Click katya-work -> clears unread immediately & saves seenActivity
        page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]').click()
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')).to_have_class(
            __import__("re").compile(r"\bactive\b")
        )
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"].is-unread').count() == 0
        stored_after_click = page.evaluate("""() => ({
            unread: JSON.parse(localStorage.getItem('orchestra_unread_scopes_v1') || '[]'),
            seen: JSON.parse(localStorage.getItem('orchestra_seen_activity_v1') || '{}'),
        })""")
        assert "/proj/katya" not in stored_after_click["unread"]
        assert stored_after_click["seen"]["/proj/katya"]["lastTurnTs"] == "2026-12-09T08:15:00Z"

        # Switch back to Orchestra -> katya-work is now read (muted gray, idle icon)
        page.locator('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]').click()
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"].is-unread').count() == 0
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"] .tab-dot[data-status="idle"]').count() == 1

        # Second reload -> katya-work STAYS muted gray (read)!
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"].is-unread').count() == 0
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"] .tab-dot[data-status="idle"]').count() == 1

        # 6. Simulate a new turn finishing on VPN while browser tab was closed, then reload -> VPN lights up white + emerald check!
        state["orchs"] = _sample_orchestrators({"/proj/vpn": "2026-12-09T08:40:00Z"})
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"].is-unread').count() == 1
        assert page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"] .tab-dot[data-status="ready"]').count() == 1
        assert page.locator(".tab-unread").count() == 0
    finally:
        page.close()


def test_minimap_pill_fit_and_fast_smooth_scroll(dashboard_browser: Browser):  # noqa: F811
    state = {"orchs": _sample_orchestrators(), "logs": _sample_chat_logs()}
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_mock_routes(page, state)
        _goto_dashboard(page, language="ru")
        page.wait_for_function("""() => {
            const chat = document.querySelector('#chat');
            return chat && chat.scrollHeight > chat.clientHeight + 100
                && document.querySelectorAll('#chat-timeline-track .is-final').length >= 17
                && !document.querySelector('#chat-final-nav')?.classList.contains('hidden');
        }""")

        # Check green final capsule (`↑ 🏁 17 ↓`) and user capsule (`↑ Я 17 ↓`) strictly inside rounded border
        pill_geometry = page.evaluate("""() => {
            const check = sel => {
                const pill = document.querySelector(sel);
                const pr = pill.getBoundingClientRect();
                const kids = [...pill.children].map(c => {
                    const r = c.getBoundingClientRect();
                    return {
                        tag: c.tagName,
                        text: c.textContent.trim(),
                        leftOk: r.left >= pr.left - 0.5,
                        rightOk: r.right <= pr.right + 0.5,
                        overflowX: c.scrollWidth > c.clientWidth + 1,
                    };
                });
                return {text: pill.innerText.trim(), width: pr.width, kids};
            };
            const res17 = {
                final17: check('#chat-final-nav'),
                user17: check('.chat-timeline-user-nav:not(.is-final-nav):not(.is-notify-nav)'),
            };
            // Also verify 3-digit counter (123) stays strictly inside pill
            document.querySelector('#chat-final-count').textContent = '🏁 123';
            res17.final123 = check('#chat-final-nav');
            document.querySelector('#chat-final-count').textContent = '🏁 17';
            return res17;
        }""")
        for key in ("final17", "user17", "final123"):
            for kid in pill_geometry[key]["kids"]:
                assert kid["leftOk"] and kid["rightOk"], (key, pill_geometry[key])
        if CAPTURE:
            QA_DIR.mkdir(parents=True, exist_ok=True)
            page.locator("#chat-timeline").screenshot(path=str(QA_DIR / "minimap-pills.png"))

        # Verify #chat-final-prev uses custom fast ease-out scroll (~160ms) to reach target
        scroll_perf = page.evaluate("""() => new Promise(resolve => {
            const chat = $('#chat');
            chat.scrollTop = 0;
            const origRaf = window.requestAnimationFrame;
            const origCancel = window.cancelAnimationFrame;
            let frames = 0;
            document.querySelector('#chat-final-prev').click();
            const activeStarted = _chatFastScrollRaf !== 0;
            const poll = () => {
                frames++;
                if (_chatFastScrollRaf === 0) {
                    resolve({
                        activeStarted,
                        frames,
                        scrollTop: chat.scrollTop,
                        maxTop: chat.scrollHeight - chat.clientHeight,
                    });
                } else {
                    origRaf(poll);
                }
            };
            origRaf(poll);
        })""")
        assert scroll_perf["activeStarted"] is True
        assert abs(scroll_perf["scrollTop"] - scroll_perf["maxTop"]) <= 2, scroll_perf

        # Deterministic check of the 160ms cubic ease-out curve: at t=80ms (50%), progress = 1 - 0.5^3 = 87.5%
        curve = page.evaluate("""() => {
            const chat = $('#chat');
            chat.scrollTop = 0;
            const maxTop = chat.scrollHeight - chat.clientHeight;
            let queued = null;
            const origRaf = window.requestAnimationFrame;
            const origNow = performance.now.bind(performance);
            let fakeNow = 1000;
            performance.now = () => fakeNow;
            window.requestAnimationFrame = cb => { queued = cb; return 4242; };
            try {
                _fastSmoothScrollChat(chat, maxTop, 160);
                fakeNow = 1080;
                queued(fakeNow);
                const half = chat.scrollTop / maxTop;
                const stillRunning = _chatFastScrollRaf !== 0;
                fakeNow = 1160;
                queued(fakeNow);
                const end = chat.scrollTop / maxTop;
                const finished = _chatFastScrollRaf === 0;
                return {half, stillRunning, end, finished};
            } finally {
                window.requestAnimationFrame = origRaf;
                performance.now = origNow;
                _chatFastScrollRaf = 0;
            }
        }""")
        assert abs(curve["half"] - 0.875) < 0.02, curve
        assert curve["stillRunning"] is True
        assert abs(curve["end"] - 1.0) < 0.001, curve
        assert curve["finished"] is True

        # Verify wheel immediately cancels an active fast scroll animation
        cancelled = page.evaluate("""() => {
            const chat = $('#chat');
            _fastSmoothScrollChat(chat, 0, 500);
            const activeBefore = _chatFastScrollRaf !== 0;
            chat.dispatchEvent(new WheelEvent('wheel', {deltaY: 40}));
            const activeAfter = _chatFastScrollRaf !== 0;
            return {activeBefore, activeAfter};
        }""")
        assert cancelled == {"activeBefore": True, "activeAfter": False}
    finally:
        page.close()


def test_fast_idle_to_idle_reply_and_child_running_unread_white_highlight(dashboard_browser: Browser):  # noqa: F811
    """Owner bugfix (09.12, refined 14.12 V-1520):
    1. Fast reply between polls (`idle -> idle` with `last_assistant_log_id` advancing,
       even if `last_turn_ts` is unchanged) immediately turns the orchestrator bright white + green check.
    2. An orchestrator that finished replying (`status='idle'`, new `last_assistant_log_id`) lights up
       bright white + green check even while a background child worker is still running (`any_running=True`).
    3. An orchestrator that is itself `running` (`status='running'`) stays muted gray + spinner.
    4. Clicking the unread tab marks it seen (persists `lastAssistantLogId`/`totalTurns` in localStorage)
       and turns it muted gray again (including across F5 reload).
    """
    base_orchs = _sample_orchestrators()
    for idx, o in enumerate(base_orchs):
        o["last_assistant_log_id"] = 100 + idx * 10
        o["total_turns"] = 3
    state = {"orchs": [dict(o) for o in base_orchs], "logs": _sample_chat_logs()}

    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_mock_routes(page, state)
        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')

        # Initial load: VPN and katya are read (muted gray); seedon is running (muted gray + spinner).
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')).not_to_have_class(
            __import__("re").compile(r"\bis-unread\b")
        )
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')).not_to_have_class(
            __import__("re").compile(r"\bis-unread\b")
        )

        # 1. Fast idle->idle turn on VPN (status stays 'idle', last_turn_ts unchanged, ONLY last_assistant_log_id advances)
        #    AND fast idle->idle reply on katya while a child worker is running (any_running=True)!
        #    AND seedon stays status='running' even with newer last_assistant_log_id -> must STAY muted gray!
        next_orchs = [dict(o) for o in base_orchs]
        for o in next_orchs:
            if o["name"] == "VPN-orchestrator":
                o["last_assistant_log_id"] = 505  # bumped, status stayed 'idle', last_turn_ts unchanged
            elif o["name"] == "katya-work-orchestrator":
                o["last_assistant_log_id"] = 520  # real visible reply while child worker still running
                o["total_turns"] = 4
                o["any_running"] = True
            elif o["name"] == "seedon-orchestrator":
                o["status"] = "running"
                o["any_running"] = True
                o["last_assistant_log_id"] = 999
        state["orchs"] = next_orchs

        # Trigger normal poll refresh (_orchFreshAt = 0 forces /api/orchestrators fetch)
        page.evaluate("() => { _orchFreshAt = 0; return refreshSessions({force: true}); }")

        vpn_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')
        katya_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')
        seedon_tab = page.locator('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]')

        expect(vpn_tab).to_have_attribute("data-unread", "1", timeout=5000)
        expect(katya_tab).to_have_attribute("data-unread", "1", timeout=5000)
        expect(seedon_tab).to_have_attribute("data-unread", "0", timeout=5000)

        styles = page.evaluate("""() => {
            const pick = name => {
                const tab = document.querySelector(`#orch-tabs .orch-tab[data-orch-name="${name}"]`);
                const dot = tab.querySelector('.tab-dot');
                const cs = getComputedStyle(tab);
                return {
                    unread: tab.classList.contains('is-unread'),
                    color: cs.color,
                    weight: Number(cs.fontWeight),
                    dotStatus: dot.dataset.status,
                };
            };
            return {
                vpn: pick('VPN-orchestrator'),
                katya: pick('katya-work-orchestrator'),
                seedon: pick('seedon-orchestrator'),
            };
        }""")
        # Both VPN (idle->idle) and katya (idle + child running) glow bright white + emerald ready check!
        assert styles["vpn"]["unread"] is True and styles["vpn"]["color"] == "rgb(255, 255, 255)"
        assert styles["vpn"]["weight"] >= 550 and styles["vpn"]["dotStatus"] == "ready"
        assert styles["katya"]["unread"] is True and styles["katya"]["color"] == "rgb(255, 255, 255)"
        assert styles["katya"]["weight"] >= 550 and styles["katya"]["dotStatus"] == "ready"
        # Running seedon stays muted gray + running spinner!
        assert styles["seedon"]["unread"] is False and styles["seedon"]["color"] != "rgb(255, 255, 255)"
        assert styles["seedon"]["dotStatus"] == "running"

        # 2. Survives F5 reload while still unread!
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')).to_have_attribute("data-unread", "1")
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="katya-work-orchestrator"]')).to_have_attribute("data-unread", "1")

        # 3. Click VPN -> clears unread, persists lastAssistantLogId=505, turns muted gray after switching away + reload!
        page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]').click()
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')).to_have_attribute("data-unread", "0")
        seen_vpn = page.evaluate("() => JSON.parse(localStorage.getItem('orchestra_seen_activity_v1') || '{}')['/proj/vpn']")
        assert seen_vpn["lastAssistantLogId"] == 505
        page.locator('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]').click()
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')).to_have_attribute("data-unread", "0")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')
        expect(page.locator('#orch-tabs .orch-tab[data-orch-name="VPN-orchestrator"]')).to_have_attribute("data-unread", "0")
    finally:
        page.close()
