"""Tests for V-1413: orchestrator switch perf + lazy T3 rendering + flat step details,
no top-banner flicker, P1-6 stopAgent() reliability, and pending idle-restart banner/API.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    _pin_english,
    _route_frontend_sources,
    dashboard_browser,
)
from tests.test_v1402_winter_ui_sidebar import _sample_orchestrators, _sample_sessions
from tests.test_v1403_chat_t3_collapse import _open_t3_chat_page

QA_DIR = Path(__file__).resolve().parents[1] / ".orchestra/private/winter-ui-qa"
CAPTURE = os.environ.get("V1413_CAPTURE") == "1"


def _build_heavy_logs(session_id: str, turns: int = 8, start_id: int = 2000) -> list[dict]:
    rows: list[dict] = []
    lid = start_id
    old_s = "\n".join(f"def fn_{i}(a): return a + {i}" for i in range(25))
    new_s = "\n".join(f"def fn_{i}(a, b=1): return (a + {i}) * b" for i in range(25))
    for t in range(turns):
        rows.append({
            "id": lid, "session_id": session_id, "type": "user_message",
            "origin": "user", "origin_detail": {"senders": ["user"], "subtype": "dashboard"},
            "content": f"Turn {t+1}: check files and patch",
            "ts": f"2026-12-09T11:{10+t:02d}:00Z",
        }); lid += 1
        rows.append({
            "id": lid, "session_id": session_id, "type": "thinking",
            "content": f"Thinking through turn {t+1}: inspect `app/mod_{t}.py` and verify diff.",
            "ts": f"2026-12-09T11:{10+t:02d}:02Z",
        }); lid += 1
        for k in range(2):
            tid = f"{session_id}-edit-{t}-{k}"
            rows.append({
                "id": lid, "session_id": session_id, "type": "tool", "tool_use_id": tid,
                "content": "Edit: " + json.dumps({"file_path": f"app/mod_{t}_{k}.py", "old_string": old_s, "new_string": new_s}),
                "ts": f"2026-12-09T11:{10+t:02d}:{5+k*2:02d}Z",
            }); lid += 1
            rows.append({
                "id": lid, "session_id": session_id, "type": "tool_result", "tool_use_id": tid,
                "content": f"Edited app/mod_{t}_{k}.py",
                "ts": f"2026-12-09T11:{10+t:02d}:{6+k*2:02d}Z",
            }); lid += 1
        tid_b = f"{session_id}-bash-{t}"
        rows.append({
            "id": lid, "session_id": session_id, "type": "tool", "tool_use_id": tid_b,
            "content": "Bash: " + json.dumps({"command": f"pytest tests/test_{t}.py", "description": f"Run test_{t}"}),
            "ts": f"2026-12-09T11:{10+t:02d}:12Z",
        }); lid += 1
        rows.append({
            "id": lid, "session_id": session_id, "type": "tool_result", "tool_use_id": tid_b,
            "content": f"12 passed in 0.{t+1}s",
            "ts": f"2026-12-09T11:{10+t:02d}:14Z",
        }); lid += 1
        rows.append({
            "id": lid, "session_id": session_id, "type": "text",
            "content": f"Completed turn **{t+1}** cleanly.",
            "ts": f"2026-12-09T11:{10+t:02d}:20Z",
        }); lid += 1
    return rows


def _install_switch_routes(page, *, logs_a, logs_b, extra_tracker=None, stats_extra=None):
    orchs = _sample_orchestrators()
    _route_frontend_sources(page)
    page.route("**/api/orchestrators", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps(orchs),
    ))
    page.route("**/api/sessions?*", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body=json.dumps(_sample_sessions(parse_qs(urlsplit(r.request.url).query).get("scope", ["/proj/orchestra"])[0])),
    ))

    def handle_stats(route):
        payload = {"active": 2, "total_sessions": 6, "total_cost_usd": 1.99}
        if callable(stats_extra):
            payload.update(stats_extra())
        elif isinstance(stats_extra, dict):
            payload.update(stats_extra)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    page.route("**/api/stats?*", handle_stats)
    page.route("**/api/usage", lambda r: r.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"anthropic": {}, "codex": {}, "orchestra": {}}),
    ))
    page.route("**/api/usage/quota-map", lambda r: r.fulfill(
        status=200, content_type="application/json", body='{"buckets":[]}',
    ))
    page.route("**/api/files?*", lambda r: (
        extra_tracker.append(r.request.url) if extra_tracker is not None else None,
        r.fulfill(status=200, content_type="application/json", body="[]"),
    ))
    page.route("**/api/sessions/*/stream?*", lambda r: r.fulfill(
        status=200, content_type="text/event-stream", body=": keepalive\n\n",
    ))

    def handle_logs(route):
        scope = parse_qs(urlsplit(route.request.url).query).get("scope", [""])[0]
        rows = logs_b if scope == "/proj/seedon" else logs_a
        route.fulfill(status=200, content_type="application/json", body=json.dumps(rows))

    page.route("**/api/sessions/*/logs?*", handle_logs)


def test_v1413_lazy_t3_rendering_and_fast_orchestrator_switch(dashboard_browser: Browser):
    """Collapsed T3 groups must NOT build heavy tool/diff/thinking DOM until expanded,
    must render accurately on click, and must not fire spurious /api/files requests on switch.
    """
    logs_a = _build_heavy_logs("sess-a", turns=8, start_id=2000)
    logs_b = _build_heavy_logs("sess-b", turns=8, start_id=6000)
    files_reqs: list[str] = []
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_switch_routes(page, logs_a=logs_a, logs_b=logs_b, extra_tracker=files_reqs)
        _goto_dashboard(page, language="en")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        page.evaluate("""() => {
            window.__diffCalls = 0;
            if (typeof diff_match_patch === 'function') {
                const orig = diff_match_patch.prototype.diff_main;
                diff_match_patch.prototype.diff_main = function(...args) {
                    window.__diffCalls++;
                    return orig.apply(this, args);
                };
            }
        }""")
        files_reqs.clear()

        page.locator('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]').click()
        page.wait_for_function(
            "() => document.querySelector('#chat')?.dataset.agent === 'seedon-orchestrator' "
            "&& document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'"
        )

        # Zero spurious /api/files fetches when Projects tab is active
        assert files_reqs == [], f"spurious /api/files on switch: {files_reqs}"

        # Collapsed T3 groups have zero materialized tool/thinking cards and zero diff_match_patch calls!
        collapsed = page.evaluate("""() => ({
            groups: document.querySelectorAll('#chat > .t3-activity-group').length,
            materializedTools: document.querySelectorAll('#chat .t3-activity-group .chat-tool').length,
            materializedThinking: document.querySelectorAll('#chat .t3-activity-group .codex-thinking-card').length,
            diffCalls: window.__diffCalls,
        })""")
        assert collapsed["groups"] == 8
        assert collapsed["materializedTools"] == 0, collapsed
        assert collapsed["materializedThinking"] == 0, collapsed
        assert collapsed["diffCalls"] == 0, collapsed

        # Click first group -> still only lightweight step rows, zero diffs yet
        first_group = page.locator("#chat > .t3-activity-group").first
        first_group.locator(".t3-activity-toggle").click()
        expect(first_group).to_have_attribute("data-expanded", "1")
        assert page.evaluate("() => window.__diffCalls") == 0

        # Click the 'Changed 2 files' step row -> materializes Edit diffs on demand!
        edit_row = first_group.locator('.t3-step-row[data-step-kind="edit"]')
        edit_row.locator(".t3-step-header").click()
        expect(edit_row).to_have_attribute("data-step-open", "1")
        expect(edit_row.locator(".t3-step-details")).to_be_visible()
        expect(edit_row.locator('[data-tool-use-id="sess-b-edit-0-0"]')).to_be_visible()
        expect(edit_row.locator(".t3-step-details")).to_contain_text("def fn_0")
        assert page.evaluate("() => window.__diffCalls") > 0

        # Click the Bash step row -> materializes command card AND its paired tool_result!
        cmd_row = first_group.locator('.t3-step-row[data-step-kind="command"]')
        cmd_row.locator(".t3-step-header").click()
        expect(cmd_row.locator(".t3-step-details")).to_contain_text("12 passed in 0.1s")

        # Click the 'Thinking' step row -> materializes reasoning lazily & hides duplicate header
        think_row = first_group.locator('.t3-step-row[data-step-kind="thinking"]')
        think_row.locator(".t3-step-header").click()
        expect(think_row.locator(".t3-step-details")).to_contain_text("Thinking through turn 1")
        expect(think_row.locator(".codex-activity-header")).to_be_hidden()
    finally:
        page.close()


def test_v1413_flat_step_details_no_duplicate_headers_or_legacy_purple_boxes(dashboard_browser: Browser):
    """Owner screenshot fix: inside .t3-step-details, thinking and orchestra tools render flat
    in the Winter/T3 palette with no duplicate headers and no blue/indigo/purple card borders.
    """
    page = _open_t3_chat_page(dashboard_browser, language="ru")
    try:
        page.set_viewport_size({"width": 1280, "height": 840})
        page.evaluate("""() => {
            document.documentElement.dataset.theme = 'winter-town';
            addChatEntry('user_message', 'Проверь воркера и закрой ветку', '2026-12-09T16:06:50Z', null, {
                id: 51001, origin: 'user', origin_detail: {senders: ['user']},
            });
            addChatEntry('thinking',
                'Static asset auto-reloading appears fully functional through file modification tracking, bypassing python restart requirements.\\n\\n'
                + 'Template files are confirmed live on disk, meaning UI changes require no restart.',
                '2026-12-09T16:06:52Z', null, {id: 51002});
            addChatEntry('tool',
                'mcp__orchestra__worker_wip: ' + JSON.stringify({
                    name: 'hubneon-restart-arch-research',
                    toolSummary: 'Check WIP of completed restart architecture research worker',
                }),
                '2026-12-09T16:06:55Z', null, {id: 51003, tool_use_id: 'flat-wip-1'});
            addChatEntry('tool_result',
                'Merge readiness: {"worker_dirty": false, "target_dirty": false, "unmerged_commits": 1}',
                '2026-12-09T16:06:56Z', null, {id: 51004, tool_use_id: 'flat-wip-1'});
            addChatEntry('tool',
                'mcp__orchestra__kill_worker: ' + JSON.stringify({
                    name: 'hubneon-restart-arch-research',
                }),
                '2026-12-09T16:06:58Z', null, {id: 51005, tool_use_id: 'flat-kill-1'});
            addChatEntry('tool_result',
                "Worker 'hubneon-restart-arch-research' stopped and archived.",
                '2026-12-09T16:06:59Z', null, {id: 51006, tool_use_id: 'flat-kill-1'});
            addChatEntry('text', 'Воркер проверен и аккуратно закрыт.', '2026-12-09T16:07:02Z', null, {id: 51007});
        }""")

        group = page.locator("#chat > .t3-activity-group")
        group.locator(".t3-activity-toggle").click()
        rows = group.locator(".t3-step-row")
        expect(rows).to_have_count(3)

        # Open all three steps: Thinking, worker_wip, kill_worker
        for idx in range(3):
            rows.nth(idx).locator(".t3-step-header").click()

        styles = page.evaluate("""() => {
            const thinkCard = document.querySelector('.t3-step-details .codex-thinking-card');
            const thinkHdr = thinkCard?.querySelector('.codex-activity-header');
            const wipCard = document.querySelector('[data-tool-use-id="flat-wip-1"]');
            const wipTitlePart = wipCard?.querySelector('.tool-card-title-part');
            const wipField = wipCard?.querySelector('.tool-argument-field');
            const killCard = document.querySelector('[data-tool-use-id="flat-kill-1"]');
            const killHdr = killCard?.querySelector('.flex.items-center');
            return {
                thinkBorderLeft: thinkCard ? getComputedStyle(thinkCard).borderLeftWidth : null,
                thinkHdrDisplay: thinkHdr ? getComputedStyle(thinkHdr).display : null,
                wipBorderLeft: wipCard ? getComputedStyle(wipCard).borderLeftWidth : null,
                wipBg: wipCard ? getComputedStyle(wipCard).backgroundColor : null,
                wipTitleDisplay: wipTitlePart ? getComputedStyle(wipTitlePart).display : null,
                wipFieldBorderColor: wipField ? getComputedStyle(wipField).borderLeftColor : null,
                killSummaryDisplay: killHdr ? getComputedStyle(killHdr).display : null,
                killText: killCard?.textContent || '',
            };
        }""")

        assert styles["thinkBorderLeft"] == "0px", styles
        assert styles["thinkHdrDisplay"] == "none", styles
        assert styles["wipBorderLeft"] == "0px", styles
        assert styles["wipBg"] == "rgba(0, 0, 0, 0)", styles
        assert styles["wipTitleDisplay"] == "none", styles
        # No purple border on Orchestra argument field inside .t3-step-details
        assert "167, 139, 250" not in (styles["wipFieldBorderColor"] or ""), styles
        # kill_worker result summary remains visible (not hidden as duplicate header)
        assert styles["killSummaryDisplay"] != "none", styles
        assert "hubneon-restart-arch-research" in styles["killText"]

        if CAPTURE:
            QA_DIR.mkdir(parents=True, exist_ok=True)
            group.screenshot(path=str(QA_DIR / "step-details-flat.png"))
    finally:
        page.close()


def test_v1413_no_top_banner_flicker_on_switch_or_transient_reconnect(dashboard_browser: Browser):
    """Task 2: orchestrator switch & transient SSE/poll failures (<1.5s) must NEVER flash #connection-banner,
    and transient /api/usage/quota-map errors must not clear existing #usage-bar chips.
    """
    logs_a = _build_heavy_logs("sess-a", turns=2, start_id=3000)
    logs_b = _build_heavy_logs("sess-b", turns=2, start_id=7000)
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_switch_routes(page, logs_a=logs_a, logs_b=logs_b)
        _goto_dashboard(page, language="en")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        # 1. Monitor #connection-banner visibility during orchestrator switch + transient SSE failure < 1.5s
        result = page.evaluate("""async () => {
            Connection.resetForTest();
            Connection.set('online');
            let bannerFlashed = false;
            const banner = document.getElementById('connection-banner');
            const obs = new MutationObserver(() => {
                if (!banner.classList.contains('hidden')) bannerFlashed = true;
            });
            obs.observe(banner, {attributes: true, attributeFilter: ['class', 'data-phase']});

            // Simulate intentional switch suppression
            Connection.beginSwitch(1500);
            Connection.fail('/api/sessions/orch/stream', new TypeError('SSE disconnected'), 1);
            await new Promise(r => setTimeout(r, 150));

            // Clear switch window, then simulate a transient < 1.5s network blip that recovers in 300ms
            Connection.resetForTest();
            Connection.set('online');
            Connection.fail('/api/sessions/orch/stream', new TypeError('SSE disconnected'), 1);
            await new Promise(r => setTimeout(r, 300));
            const phaseDuringBlip = Connection.state.phase;
            Connection.ok('/api/sessions/orch/stream');
            await new Promise(r => setTimeout(r, 1500));
            obs.disconnect();
            return {
                bannerFlashed,
                phaseDuringBlip,
                finalPhase: Connection.state.phase,
                hiddenNow: banner.classList.contains('hidden'),
            };
        }""")
        assert result["bannerFlashed"] is False, result
        assert result["phaseDuringBlip"] == "online", result
        assert result["finalPhase"] == "online", result
        assert result["hiddenNow"] is True, result

        # 2. Sustained single-attempt failure (>1.7s without any server OK) DOES show banner
        sustained = page.evaluate("""async () => {
            // Pause background pollers & SSE reconnects so mock 200 OKs don't clear the simulated outage.
            if (typeof _closeEventSource === 'function') _closeEventSource();
            if (typeof _chatLoadGeneration !== 'undefined') _chatLoadGeneration += 1;
            if (typeof _pollTimers !== 'undefined') {
                for (const t of _pollTimers.values()) clearTimeout(t);
                _pollTimers.clear();
            }
            Connection.resetForTest();
            Connection.set('online');
            Connection.fail('/api/models', new TypeError('Failed to fetch'), 1);
            await new Promise(r => setTimeout(r, 1850));
            const banner = document.getElementById('connection-banner');
            return {
                phase: Connection.state.phase,
                visible: !banner.classList.contains('hidden'),
            };
        }""")
        assert sustained["phase"] == "offline", sustained
        assert sustained["visible"] is True, sustained
    finally:
        page.close()


def test_v1413_stop_agent_retry_error_toast_and_button_recovery(dashboard_browser: Browser):
    """Task 3 (P1-6): stopAgent() retries once on transient 5xx, shows error toast with Retry on failure,
    and always re-enables/syncs #stop-btn in finally.
    """
    logs_a = _build_heavy_logs("sess-a", turns=1, start_id=4000)
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    interrupt_calls: list[int] = []
    mode = {"behavior": "flaky_then_ok"}

    try:
        _install_switch_routes(page, logs_a=logs_a, logs_b=logs_a)

        def handle_interrupt(route):
            interrupt_calls.append(1)
            if mode["behavior"] == "flaky_then_ok" and len(interrupt_calls) == 1:
                route.fulfill(status=503, content_type="application/json", body='{"error":"transient"}')
                return
            if mode["behavior"] == "always_500":
                route.fulfill(status=500, content_type="application/json", body='{"error":"backend failure"}')
                return
            route.fulfill(status=200, content_type="application/json", body='{"ok":true}')

        page.route("**/api/sessions/*/interrupt", handle_interrupt)
        _goto_dashboard(page, language="en")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        # Make selected agent appear running so #stop-btn is visible
        page.evaluate("""() => {
            selectedAgent = 'Orchestra-orchestrator';
            currentScope = '/proj/orchestra';
            currentSessions = [{name: 'Orchestra-orchestrator', scope: '/proj/orchestra', status: 'running'}];
            updateStopButton('running');
        }""")
        stop_btn = page.locator("#stop-btn")
        expect(stop_btn).to_be_visible()

        # Case 1: Transient 503 on 1st attempt -> automatic 2nd attempt succeeds, zero error toast, button re-enabled
        stop_btn.click()
        page.wait_for_function("() => !_stopAgentInFlight", timeout=5000)
        assert len(interrupt_calls) == 2, f"expected 1 automatic retry, got {len(interrupt_calls)}"
        expect(page.locator("#stop-error-toast")).to_have_count(0)
        assert stop_btn.is_disabled() is False

        # Case 2: Persistent 500 -> retries once (total +2 calls), shows error toast with Retry button, recovers #stop-btn
        interrupt_calls.clear()
        mode["behavior"] = "always_500"
        page.evaluate("""() => {
            currentSessions = [{name: 'Orchestra-orchestrator', scope: '/proj/orchestra', status: 'running'}];
            updateStopButton('running');
        }""")
        stop_btn.click()
        expect(page.locator("#stop-error-toast")).to_be_visible(timeout=5000)
        assert len(interrupt_calls) == 2
        expect(page.locator("#stop-error-toast")).to_contain_text("Failed to stop")
        expect(page.locator("#stop-error-toast .stop-error-toast-retry")).to_be_visible()
        assert stop_btn.is_disabled() is False
        assert stop_btn.inner_text().strip() == "Stop"

        # Clicking Retry on the toast retries stopAgent() and succeeds when backend recovers
        mode["behavior"] = "ok"
        interrupt_calls.clear()
        page.locator("#stop-error-toast .stop-error-toast-retry").click()
        page.wait_for_function("() => !_stopAgentInFlight && !document.getElementById('stop-error-toast')", timeout=5000)
        assert len(interrupt_calls) == 1
    finally:
        page.close()


def test_v1413_pending_restart_api_and_cancel_idempotency(monkeypatch):
    """Backend contract for GET /api/restart/pending, POST /api/restart/cancel, and /api/stats restart_pending."""
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.restart_drain import DrainController, DrainState
    from app.routes import system

    mini_app = FastAPI()
    mini_app.include_router(system.router)
    client = TestClient(mini_app)

    fake_mgr = SimpleNamespace(
        sessions={},
        stats=lambda _scope=None: {"active": 2, "total_sessions": 3, "total_cost_usd": 0.5},
    )
    drain = DrainController(fake_mgr)
    fake_mgr.drain = drain
    monkeypatch.setattr(system, "manager", fake_mgr)

    r_idle = client.get("/api/restart/pending")
    assert r_idle.status_code == 200
    idle_resp = r_idle.json()
    for k, v in {
        "pending": False,
        "requested_by": None,
        "waiting_on": [],
        "started_at": None,
        "reason": "",
        "committing": False,
        "state": "open",
        "drain_id": None,
        "mode": None,
        "target": "web",
        "deadline_at": None,
        "remaining_s": None,
        "busy": [],
    }.items():
        assert idle_resp[k] == v
    assert isinstance(idle_resp["parked"], dict)
    assert isinstance(idle_resp["process"], dict)
    assert {"pid", "generation", "started_at", "code_rev"} <= set(idle_resp["process"])

    # Cancel when nothing pending is idempotent
    r_cancel_none = client.post("/api/restart/cancel")
    assert r_cancel_none.status_code == 200
    assert r_cancel_none.json() == {"ok": True, "cancelled": False, "status": "none", "state": "open"}

    # Arm a pending soft-drain with a stub waiter task implementing done()/cancel()
    class _StubTask:
        def __init__(self):
            self.cancelled = False

        def done(self):
            return self.cancelled

        def cancel(self):
            self.cancelled = True
            return True

    stub_task = _StubTask()
    fake_mgr.sessions = {
        "w1": SimpleNamespace(id="w1", name="worker-alpha", status="running", is_busy=True, is_orchestrator=False, backend_type="codex"),
        "w2": SimpleNamespace(id="w2", name="worker-beta", status="running", is_busy=True, is_orchestrator=False, backend_type="claude"),
    }
    drain._state = DrainState.SOFT_DRAIN
    drain._drain_id = "testdrain001"
    drain._mode = "graceful"
    drain._requested_by = "Orchestra-orchestrator"
    drain._reason = "V-1413 deploy"
    drain._started_at = "2026-12-09T10:00:00+00:00"
    drain._deadline_at = "2026-12-09T10:01:30+00:00"
    drain._waiter_task = stub_task  # type: ignore[assignment]

    r_active = client.get("/api/restart/pending")
    assert r_active.status_code == 200
    active_resp = r_active.json()
    assert active_resp["pending"] is True
    assert active_resp["requested_by"] == "Orchestra-orchestrator"
    assert active_resp["waiting_on"] == ["worker-alpha", "worker-beta"]
    assert active_resp["started_at"] == "2026-12-09T10:00:00+00:00"
    assert active_resp["reason"] == "V-1413 deploy"
    assert active_resp["committing"] is False
    assert active_resp["state"] == "soft_drain"
    assert active_resp["drain_id"] == "testdrain001"
    assert active_resp["mode"] == "graceful"
    assert [b["session"] for b in active_resp["busy"]] == ["worker-alpha", "worker-beta"]

    # /api/stats also includes restart_pending
    r_stats = client.get("/api/stats")
    assert r_stats.status_code == 200
    stats_resp = r_stats.json()
    assert stats_resp["restart_pending"]["pending"] is True
    assert stats_resp["restart_pending"]["waiting_on"] == ["worker-alpha", "worker-beta"]
    assert stats_resp["restart_pending"]["state"] == "soft_drain"

    # Cancel pending restart -> cancels task and clears state
    r_cancel_ok = client.post("/api/restart/cancel")
    assert r_cancel_ok.status_code == 200
    cancel_body = r_cancel_ok.json()
    assert cancel_body["ok"] is True
    assert cancel_body["cancelled"] is True
    assert cancel_body["status"] == "cancelled"
    assert cancel_body["state"] == "open"
    assert drain.state is DrainState.OPEN
    assert stub_task.cancelled is True

    # Repeat cancel is idempotent
    assert client.post("/api/restart/cancel").json() == {
        "ok": True,
        "cancelled": False,
        "status": "none",
        "state": "open",
    }


def test_v1413_pending_restart_banner_visibility_and_cancel_click(dashboard_browser: Browser):
    """Task 3 (P1-6): #restart-pending-banner displays when restart is pending and hides after cancel click."""
    logs_a = _build_heavy_logs("sess-a", turns=1, start_id=4500)
    pending_state = {
        "pending": True,
        "requested_by": "Orchestra-orchestrator",
        "waiting_on": ["hubneon-worker-1", "hubsol-worker-2"],
        "started_at": "2026-12-09T10:00:00+00:00",
        "reason": "Deploy UI perf",
        "committing": False,
    }
    cancel_hits: list[int] = []
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_switch_routes(
            page,
            logs_a=logs_a,
            logs_b=logs_a,
            stats_extra=lambda: {"restart_pending": dict(pending_state)},
        )
        page.route("**/api/restart/pending", lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps(pending_state),
        ))

        def handle_cancel(route):
            cancel_hits.append(1)
            pending_state["pending"] = False
            pending_state["waiting_on"] = []
            route.fulfill(status=200, content_type="application/json", body='{"ok":true,"cancelled":true,"status":"cancelled"}')

        page.route("**/api/restart/cancel", handle_cancel)

        _goto_dashboard(page, language="ru")
        banner = page.locator("#restart-pending-banner")
        expect(banner).to_be_visible(timeout=10000)
        expect(banner).to_contain_text("hubneon-worker-1, hubsol-worker-2")
        expect(banner.locator("#cancel-restart-btn")).to_have_text("Отменить рестарт")

        # Click Cancel -> calls POST /api/restart/cancel and hides banner cleanly
        banner.locator("#cancel-restart-btn").click()
        expect(banner).to_be_hidden(timeout=5000)
        assert len(cancel_hits) == 1
    finally:
        page.close()


@pytest.mark.parametrize("compact_mode", [False, True], ids=["normal", "compact"])
def test_v1413_orphan_tool_result_and_runaway_guard_json_fold_into_t3_group(
    dashboard_browser: Browser,
    compact_mode: bool,
):
    """Owner screenshot 186dcbd24027.webp regression:
    1. Standalone / orphan tool_result ('Showing binary file of type image/png') must NEVER leak
       outside .t3-activity-group as a visible row in #chat.
    2. runaway_guard JSON notices (root_orchestrator_soft_limit / turn_wrap_up_warned / guard JSON)
       must fold into .t3-activity-group without splitting it and without dumping raw JSON.
    """
    page = _open_t3_chat_page(dashboard_browser, language="ru", compact_mode=compact_mode)
    try:
        page.evaluate("""() => {
            addChatEntry('user_message', 'Сделай скрин и проверь дашборд', '2026-12-09T16:49:00Z', null, {
                id: 52001, origin: 'user', origin_detail: {senders: ['user']},
            });
            addChatEntry('tool', 'read_file: ' + JSON.stringify({Path: 'app/static/css/style.css'}), '2026-12-09T16:49:05Z', null, {
                id: 52002, tool_use_id: 'read-css-1',
            });
            addChatEntry('tool_result', 'ok', '2026-12-09T16:49:06Z', null, {
                id: 52003, tool_use_id: 'read-css-1',
            });
            // Leak 1: orphan ACP binary read_file tool_result without matching call
            addChatEntry(
                'tool_result',
                'Showing binary file of type image/png',
                '2026-12-09T16:49:52Z',
                null,
                {id: 52004, tool_use_id: 'acp:12345678-1234-1234-1234-123456789abc:0123456789abcdef0123456789abcdef:call_bin_1'},
            );
            // Leak 2: historical root_orchestrator_soft_limit & runaway_guard notices mid-turn
            // (owner decision 2026-12-10: completely hidden from visible chat feed without splitting the group)
            addChatEntry(
                'root_orchestrator_soft_limit',
                JSON.stringify({
                    message: 'Ход корневого оркестратора затянулся. Передай продолжение CTO или воркеру и ответь владельцу.',
                    tools: 10,
                    elapsed_seconds: 120.001,
                }),
                '2026-12-09T16:51:32Z',
                null,
                {id: 52005},
            );
            addChatEntry(
                'runaway_guard',
                JSON.stringify({
                    message: 'runaway_guard telemetry notice',
                    elapsed_seconds: 125.0,
                }),
                '2026-12-09T16:51:35Z',
                null,
                {id: 52015},
            );
            // Leak 2b: turn_wrap_up_warned (85% hard limit) stays folded cleanly inside .t3-activity-group
            addChatEntry(
                'turn_wrap_up_warned',
                JSON.stringify({
                    message: 'Достигнуто 85% лимита хода. Прекрати новые правки и верни структурированный итог.',
                    calls_remaining: 37,
                    seconds_remaining: 540.2,
                }),
                '2026-12-09T16:51:40Z',
                null,
                {id: 52006},
            );
            // Subsequent thinking in the SAME turn must stay in the SAME single activity group
            addChatEntry('thinking', 'Передаю задачу воркеру и отвечаю кратко.', '2026-12-09T16:51:45Z', null, {
                id: 52007,
            });
            addChatEntry('text', 'Готово, передал продолжение воркеру.', '2026-12-09T16:52:00Z', null, {
                id: 52008,
            });
        }""")

        # Exactly 3 top-level items: user_message, ONE unified .t3-activity-group, final assistant text!
        top_children = page.evaluate("""() => [...document.querySelectorAll('#chat > *')].map(el => ({
            cls: el.className,
            t3: el.dataset.t3ActivityGroup || '',
            steps: el.dataset.t3StepCount || '',
            text: el.innerText.trim(),
        }))""")
        assert len(top_children) == 3, top_children
        assert top_children[1]["t3"] == "1" and top_children[1]["steps"] == "4", top_children
        assert "Готово, передал продолжение воркеру." in top_children[2]["text"]

        # Collapsed chat text contains ZERO leaked orphan tool_result, soft-limit, or raw guard JSON!
        collapsed_chat_text = page.locator("#chat").inner_text()
        assert "Showing binary file of type image/png" not in collapsed_chat_text
        assert "Результат инструмента" not in collapsed_chat_text
        assert "elapsed_seconds" not in collapsed_chat_text
        assert "Ход корневого оркестратора затянулся" not in collapsed_chat_text
        assert "runaway_guard telemetry notice" not in collapsed_chat_text

        # Expanding the activity group reveals ONLY turn_wrap_up_warned (1 guard row);
        # historical root_orchestrator_soft_limit and runaway_guard remain completely hidden!
        group = page.locator("#chat > .t3-activity-group")
        group.locator(".t3-activity-toggle").click()
        expanded_chat_text = page.locator("#chat").inner_text()
        assert "Ход корневого оркестратора затянулся" not in expanded_chat_text
        assert "runaway_guard telemetry notice" not in expanded_chat_text
        guard_rows = group.locator('.t3-step-row[data-step-kind="guard"]')
        expect(guard_rows).to_have_count(1)
        guard_rows.first.locator(".t3-step-header").click()
        expect(guard_rows.first.locator(".t3-step-details")).to_contain_text(
            "Достигнуто 85% лимита хода"
        )
        expect(guard_rows.first.locator(".t3-step-details")).to_contain_text("осталось вызовов: 37")
        assert '"calls_remaining"' not in guard_rows.first.locator(".t3-step-details").inner_text()
    finally:
        page.close()
