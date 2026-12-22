"""Tests for Zero-Downtime Step 1 PR-1E:
1. Draft-preserving Reload/Later UI banner on X-Orchestra-Build change (sessionStorage persistence).
2. Per-build "Later" dismissal (no nag for same buildId, re-shows on newer buildId, zero forced reload).
3. X-Orchestra-Drain header parsing (soft_drain, committing, open) + smooth live countdown,
   parked count badge, committing state without flicker, and zero false disconnect banner flicker.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Browser, expect

from tests.test_frontend import (  # noqa: F401
    _goto_dashboard,
    _route_frontend_sources,
    dashboard_browser,
)
from tests.test_v1402_winter_ui_sidebar import _sample_orchestrators, _sample_sessions


def _install_pr1e_routes(
    page,
    *,
    build_state: dict | None = None,
    drain_state: dict | None = None,
    pending_payload: dict | None = None,
    send_handler=None,
):
    """Install mocked dashboard routes serving worktree static assets (app.js, connection.js, style.css)."""
    orchs = _sample_orchestrators()
    _route_frontend_sources(page)
    conn_source = (Path(__file__).parent.parent / "app/static/js/connection.js").read_text()
    page.route(
        "**/static/js/connection.js*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/javascript",
            body=conn_source,
        ),
    )

    def _extra_headers() -> dict[str, str]:
        hdrs: dict[str, str] = {"X-Orchestra-Restarting": "0"}
        if build_state and build_state.get("build"):
            hdrs["X-Orchestra-Build"] = str(build_state["build"])
        if drain_state:
            if "restarting" in drain_state:
                hdrs["X-Orchestra-Restarting"] = str(drain_state["restarting"])
            if drain_state.get("header") is not None:
                hdrs["X-Orchestra-Drain"] = str(drain_state["header"])
        return hdrs

    page.route(
        "**/api/orchestrators",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps(orchs),
        ),
    )
    page.route(
        "**/api/sessions?*",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps(
                _sample_sessions(
                    parse_qs(urlsplit(r.request.url).query).get("scope", ["/proj/orchestra"])[0]
                )
            ),
        ),
    )

    def handle_stats(route):
        payload = {"active": 2, "total_sessions": 6, "total_cost_usd": 1.99}
        if pending_payload is not None:
            payload["restart_pending"] = dict(pending_payload)
        route.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps(payload),
        )

    page.route("**/api/stats?*", handle_stats)
    page.route(
        "**/api/models",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps({"models": [], "disabled_providers": []}),
        ),
    )
    page.route(
        "**/api/restart/pending",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps(pending_payload if pending_payload is not None else {"pending": False, "state": "open"}),
        ),
    )
    page.route(
        "**/api/usage",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body=json.dumps({"anthropic": {}, "codex": {}, "orchestra": {}}),
        ),
    )
    page.route(
        "**/api/usage/quota-map",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            headers=_extra_headers(),
            body='{"buckets":[]}',
        ),
    )
    page.route(
        "**/api/files?*",
        lambda r: r.fulfill(status=200, content_type="application/json", body="[]"),
    )
    page.route(
        "**/api/sessions/*/stream?*",
        lambda r: r.fulfill(status=200, content_type="text/event-stream", body=": keepalive\n\n"),
    )
    page.route(
        "**/api/sessions/*/logs?*",
        lambda r: r.fulfill(status=200, content_type="application/json", body="[]"),
    )
    if send_handler is not None:
        page.route("**/api/sessions/*/send", send_handler)
    else:
        page.route(
            "**/api/sessions/*/send",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                headers=_extra_headers(),
                body='{"ok": true}',
            ),
        )


def test_composer_waits_for_first_target_and_keeps_edits_during_history_load(dashboard_browser: Browser):
    page = dashboard_browser.new_page()
    try:
        held = []
        page.route("**/api/orchestrators", lambda route: held.append(route), times=1)
        history = "**/api/sessions/fe-orch/logs?*"
        page.route(history, lambda route: held.append(route), times=1)
        with page.expect_request("**/api/orchestrators"):
            _goto_dashboard(page)

        composer = page.locator("#chat-input")
        assert page.evaluate("() => !selectedAgent && !currentScope")
        expect(composer).to_be_disabled()
        page.evaluate("""() => {
            _setStoredDraft('/tmp/fe-scope', 'fe-orch', {text: 'saved'});
            _setStoredDraft('/other', 'fe-orch', {text: 'unrelated'});
        }""")

        with page.expect_request(history):
            held.pop().continue_()
        page.wait_for_function("() => selectedAgent === 'fe-orch' && currentScope === '/tmp/fe-scope'")
        expect(composer).to_be_editable()
        expect(composer).to_have_value("saved")
        composer.press("End")
        page.keyboard.type(" hello-snow")
        held.pop().continue_()
        page.wait_for_function("() => _chatSnapshotReady")
        expect(composer).to_have_value("saved hello-snow")

        page.reload(wait_until="domcontentloaded")
        expect(composer).to_have_value("saved hello-snow")
        assert page.evaluate("() => _readDraftStore()[_draftStorageKey('/other', 'fe-orch')].text") == "unrelated"
    finally:
        page.close()


def test_pr1e_draft_survives_build_change_reload_and_clears_after_send(dashboard_browser: Browser):
    """Unsent composer drafts survive X-Orchestra-Build change + clicking Reload via sessionStorage,
    and clear cleanly after send or manual emptying.
    """
    build_state = {"build": ""}
    sent_bodies: list[dict] = []
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        def handle_send(route):
            sent_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(status=200, content_type="application/json", body='{"ok": true}')

        _install_pr1e_routes(page, build_state=build_state, send_handler=handle_send)
        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        # Mark current JS execution context so any unexpected forced reload would wipe it
        page.evaluate("() => { window.__pr1eMarker = 'alive-before-reload'; }")

        # Type unsent draft on Orchestra-orchestrator
        chat_input = page.locator("#chat-input")
        chat_input.fill("Черновик для Orchestra — не терять при обновлении!")
        # Switch to seedon-orchestrator and leave a second unsent draft there too
        page.locator('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]').click()
        page.wait_for_function("() => selectedAgent === 'seedon-orchestrator'")
        chat_input.fill("Второй черновик для Seedon")
        # Switch back to Orchestra-orchestrator -> first draft is still there
        page.locator('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]').click()
        page.wait_for_function("() => selectedAgent === 'Orchestra-orchestrator'")
        expect(chat_input).to_have_value("Черновик для Orchestra — не терять при обновлении!")

        # Server serves a new X-Orchestra-Build header on heartbeat
        build_state["build"] = "pr1e-new-build-001"
        page.evaluate("() => Connection.heartbeat()")

        banner = page.locator("#build-reload-banner")
        expect(banner).to_be_visible(timeout=5000)
        expect(banner).to_have_attribute("data-build", "pr1e-new-build-001")
        expect(banner.locator("#build-reload-btn")).to_have_text("Обновить")
        expect(banner.locator("#build-later-btn")).to_have_text("Позже")

        # Verify NO forced reload occurred and banner sits cleanly before #usage-bar in document order
        placement = page.evaluate("""() => {
            const b = document.getElementById('build-reload-banner');
            const u = document.getElementById('usage-bar');
            const mq = document.getElementById('mobile-quotas');
            const children = [...document.body.children];
            const beforeUsageBar = Boolean(
                b && u && (b.compareDocumentPosition(u) & Node.DOCUMENT_POSITION_FOLLOWING)
            );
            const beforeMobileQuotas = !mq || (children.indexOf(b) > -1 && children.indexOf(b) < children.indexOf(mq));
            return {
                marker: window.__pr1eMarker,
                draftNow: document.getElementById('chat-input').value,
                beforeUsageBar: beforeUsageBar && beforeMobileQuotas,
            };
        }""")
        assert placement["marker"] == "alive-before-reload"
        assert placement["draftNow"] == "Черновик для Orchestra — не терять при обновлении!"
        assert placement["beforeUsageBar"] is True, placement

        # Click "Обновить" -> real page reload preserves drafts via sessionStorage
        with page.expect_navigation(wait_until="domcontentloaded"):
            banner.locator("#build-reload-btn").click()

        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => selectedAgent === 'Orchestra-orchestrator'")

        # Marker is gone (real reload happened), AND unsent draft is restored verbatim!
        assert page.evaluate("() => window.__pr1eMarker || null") is None
        expect(page.locator("#chat-input")).to_have_value("Черновик для Orchestra — не терять при обновлении!")

        # Verify second scope's draft also survived reload in sessionStorage
        page.locator('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]').click()
        page.wait_for_function("() => selectedAgent === 'seedon-orchestrator'")
        expect(page.locator("#chat-input")).to_have_value("Второй черновик для Seedon")

        # Switch back to Orchestra-orchestrator and SEND -> clears its entry from sessionStorage
        page.locator('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]').click()
        page.wait_for_function("() => selectedAgent === 'Orchestra-orchestrator'")
        page.locator("#send-btn").click()
        page.wait_for_function("() => document.getElementById('chat-input').value === ''", timeout=5000)
        page.wait_for_function(
            """() => {
                const raw = sessionStorage.getItem('orchestra_composer_drafts_v1');
                if (!raw) return true;
                const parsed = JSON.parse(raw);
                return !Object.keys(parsed).some(k => k.endsWith('\\u0000Orchestra-orchestrator'));
            }""",
            timeout=5000,
        )
        assert len(sent_bodies) == 1
        assert sent_bodies[0]["message"] == "Черновик для Orchestra — не терять при обновлении!"

        # Seedon's unsent draft is still intact; manually emptying it removes storage key completely
        page.locator('#orch-tabs .orch-tab[data-orch-name="seedon-orchestrator"]').click()
        page.wait_for_function("() => selectedAgent === 'seedon-orchestrator'")
        expect(page.locator("#chat-input")).to_have_value("Второй черновик для Seedon")
        page.locator("#chat-input").fill("")
        page.wait_for_function(
            "() => sessionStorage.getItem('orchestra_composer_drafts_v1') === null",
            timeout=5000,
        )
    finally:
        page.close()


def test_pr1e_later_dismisses_per_build_and_reshows_on_newer_build(dashboard_browser: Browser):
    """Clicking Later suppresses banner for that exact buildId (even with empty composer, never force-reloads)
    and re-shows cleanly when a subsequent newer buildId arrives.
    """
    build_state = {"build": ""}
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_pr1e_routes(page, build_state=build_state)
        _goto_dashboard(page, language="en")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        # Ensure composer is completely empty — must STILL show Reload/Later banner, NEVER force-reload
        expect(page.locator("#chat-input")).to_have_value("")
        page.evaluate("() => { window.__pr1eStayAlive = 42; }")

        build_state["build"] = "build-alpha-1"
        page.evaluate("() => Connection.heartbeat()")

        banner = page.locator("#build-reload-banner")
        expect(banner).to_be_visible(timeout=5000)
        expect(banner).to_have_attribute("data-build", "build-alpha-1")
        expect(banner.locator("#build-reload-btn")).to_have_text("Reload")
        expect(banner.locator("#build-later-btn")).to_have_text("Later")
        assert page.evaluate("() => window.__pr1eStayAlive") == 42

        # Dismiss for build-alpha-1
        banner.locator("#build-later-btn").click()
        expect(banner).to_be_hidden()

        # Repeated heartbeat with SAME build-alpha-1 must NOT nag again
        page.evaluate("() => Connection.heartbeat()")
        page.wait_for_timeout(150)
        expect(banner).to_be_hidden()

        # Newer build-beta-2 arrives -> banner re-appears cleanly
        build_state["build"] = "build-beta-2"
        page.evaluate("() => Connection.heartbeat()")
        expect(banner).to_be_visible(timeout=5000)
        expect(banner).to_have_attribute("data-build", "build-beta-2")
        assert page.evaluate("() => window.__pr1eStayAlive") == 42
    finally:
        page.close()


def test_pr1e_drain_header_countdown_parked_committing_and_no_disconnect_flicker(
    dashboard_browser: Browser,
):
    """X-Orchestra-Drain header parsing (soft_drain, committing, open) updates #restart-pending-banner
    with smooth countdown + parked count + non-flickering committing state and zero disconnect flicker.
    """
    drain_state = {"header": None, "restarting": "0"}
    pending_payload = {"pending": False, "state": "open"}
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_pr1e_routes(page, drain_state=drain_state, pending_payload=pending_payload)
        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        # 1. Unit contract check on Connection.parseDrainHeader across live PR-1B & spec formats
        parsed = page.evaluate("""() => ({
            pr1bSoft: Connection.parseDrainHeader('state=soft_drain;remaining_s=85'),
            pr1bCommit: Connection.parseDrainHeader('state=committing;remaining_s=0'),
            pr1bOpen: Connection.parseDrainHeader('state=open'),
            specSoft: Connection.parseDrainHeader('soft_drain;remaining=42'),
            specShort: Connection.parseDrainHeader('soft;remaining=72;busy=3'),
            specCommit: Connection.parseDrainHeader('committing'),
            specOpen: Connection.parseDrainHeader('open'),
            empty: Connection.parseDrainHeader(''),
        })""")
        assert parsed["pr1bSoft"]["state"] == "soft_drain" and parsed["pr1bSoft"]["remainingS"] == 85
        assert parsed["pr1bCommit"]["state"] == "committing" and parsed["pr1bCommit"]["remainingS"] == 0
        assert parsed["pr1bOpen"]["state"] == "open"
        assert parsed["specSoft"]["state"] == "soft_drain" and parsed["specSoft"]["remainingS"] == 42
        assert (
            parsed["specShort"]["state"] == "soft_drain"
            and parsed["specShort"]["remainingS"] == 72
            and parsed["specShort"]["busyCount"] == 3
        )
        assert parsed["specCommit"]["state"] == "committing" and parsed["specCommit"]["remainingS"] == 0
        assert parsed["specOpen"]["state"] == "open"
        assert parsed["empty"] is None

        # 2. Watch #connection-banner for any false disconnect flicker during drain lifecycle
        page.evaluate("""() => {
            Connection.resetForTest();
            Connection.set('online');
            window.__connBannerFlashed = false;
            const cb = document.getElementById('connection-banner');
            window.__connObs = new MutationObserver(() => {
                if (!cb.classList.contains('hidden')) window.__connBannerFlashed = true;
            });
            window.__connObs.observe(cb, {attributes: true, attributeFilter: ['class', 'data-phase']});
        }""")

        # 3. Enter SOFT_DRAIN via X-Orchestra-Drain header + /api/restart/pending detail
        pending_payload.clear()
        pending_payload.update(
            {
                "pending": True,
                "state": "soft_drain",
                "drain_id": "d-pr1e-001",
                "mode": "graceful",
                "remaining_s": 45,
                "requested_by": "Orchestra-orchestrator",
                "waiting_on": ["worker-alpha"],
                "parked": {"deliveries": 2, "mailbox": 1, "initial": 0, "restart_inbox": 0},
                "committing": False,
            }
        )
        drain_state["header"] = "state=soft_drain;remaining_s=45"
        page.evaluate("() => Connection.heartbeat()")

        banner = page.locator("#restart-pending-banner")
        expect(banner).to_be_visible(timeout=5000)
        expect(banner).to_have_attribute("data-drain-state", "soft_drain")
        expect(banner.locator("#restart-countdown-badge")).to_contain_text("осталось ~")
        expect(banner.locator("#restart-parked-badge")).to_have_text("в очереди: 3")
        expect(banner).to_contain_text("worker-alpha")
        expect(banner.locator("#cancel-restart-btn")).to_have_text("Отменить рестарт")

        # Verify smooth countdown ticks down in place WITHOUT rebuilding #cancel-restart-btn
        tick_check = page.evaluate("""async () => {
            const btnRef = document.getElementById('cancel-restart-btn');
            const badge = document.getElementById('restart-countdown-badge');
            const firstText = badge ? badge.textContent : '';
            const firstNum = Number((firstText.match(/\\d+/) || [0])[0]);
            const deadline = Date.now() + 3000;
            let secondText = firstText;
            let secondNum = firstNum;
            while (Date.now() < deadline && secondNum >= firstNum) {
                await new Promise(r => setTimeout(r, 150));
                secondText = badge ? badge.textContent : '';
                secondNum = Number((secondText.match(/\\d+/) || [0])[0]);
            }
            return {
                sameButtonNode: document.getElementById('cancel-restart-btn') === btnRef,
                firstText,
                secondText,
                tickedDown: secondNum < firstNum,
            };
        }""")
        assert tick_check["sameButtonNode"] is True, tick_check
        assert tick_check["tickedDown"] is True, tick_check

        # 4. Transition to COMMITTING -> shows "Перезапуск…", hides Cancel & countdown, zero flicker
        pending_payload.update({"state": "committing", "committing": True, "remaining_s": 0})
        drain_state["header"] = "state=committing;remaining_s=0"
        page.evaluate("() => Connection.heartbeat()")

        expect(banner).to_be_visible(timeout=5000)
        expect(banner).to_have_attribute("data-drain-state", "committing")
        expect(banner).to_contain_text("Перезапуск…")
        expect(banner.locator("#cancel-restart-btn")).to_have_count(0)
        expect(banner.locator("#restart-countdown-badge")).to_have_count(0)

        # 5. Reopen via explicit `open` header -> banner hides cleanly
        pending_payload.clear()
        pending_payload.update({"pending": False, "state": "open"})
        drain_state["header"] = "open"
        page.evaluate("() => Connection.heartbeat()")
        expect(banner).to_be_hidden(timeout=5000)

        # 6. Enter soft_drain again, then reopen via header ABSENCE + X-Orchestra-Restarting: 0
        drain_state["header"] = "soft_drain;remaining=20"
        page.evaluate("() => Connection.heartbeat()")
        expect(banner).to_be_visible(timeout=5000)
        drain_state["header"] = None
        drain_state["restarting"] = "0"
        page.evaluate("() => Connection.heartbeat()")
        expect(banner).to_be_hidden(timeout=5000)

        # Zero false #connection-banner flicker across the entire drain lifecycle!
        conn_check = page.evaluate("""() => {
            window.__connObs?.disconnect();
            return {
                flashed: window.__connBannerFlashed,
                phase: Connection.state.phase,
            };
        }""")
        assert conn_check["flashed"] is False, conn_check
        assert conn_check["phase"] == "online", conn_check
    finally:
        page.close()


def test_pr1e_en_drain_labels_and_parked_send_clears_draft(dashboard_browser: Browser):
    """English drain banner labels (~XXs left, N queued, Restarting…) and HTTP 202 parked send clears draft."""
    drain_state = {"header": "state=soft_drain;remaining_s=30", "restarting": "0"}
    pending_payload = {
        "pending": True,
        "state": "soft_drain",
        "drain_id": "d-pr1e-en",
        "mode": "drain_then_force",
        "remaining_s": 30,
        "waiting_on": ["worker-en-1"],
        "parked": {"deliveries": 2, "mailbox": 0, "initial": 0, "restart_inbox": 0},
        "committing": False,
    }
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        def handle_parked_send(route):
            route.fulfill(
                status=202,
                content_type="application/json",
                headers={"X-Orchestra-Drain": "state=soft_drain;remaining_s=28", "X-Orchestra-Restarting": "0"},
                body='{"ok": true, "parked": true, "delivery_id": "deliv-parked-1"}',
            )

        _install_pr1e_routes(
            page,
            drain_state=drain_state,
            pending_payload=pending_payload,
            send_handler=handle_parked_send,
        )
        _goto_dashboard(page, language="en")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => selectedAgent === 'Orchestra-orchestrator'")

        banner = page.locator("#restart-pending-banner")
        expect(banner).to_be_visible(timeout=5000)
        expect(banner.locator("#restart-countdown-badge")).to_contain_text("s left")
        expect(banner.locator("#restart-parked-badge")).to_have_text("2 queued")
        expect(banner.locator("#cancel-restart-btn")).to_have_text("Cancel restart")

        # Typing and sending during SOFT_DRAIN (202 parked) clears the sessionStorage draft cleanly
        page.locator("#chat-input").fill("Parked message during soft drain")
        page.wait_for_function(
            "() => Boolean(sessionStorage.getItem('orchestra_composer_drafts_v1'))",
            timeout=5000,
        )
        page.locator("#send-btn").click()
        page.wait_for_function(
            "() => document.getElementById('chat-input').value === '' && sessionStorage.getItem('orchestra_composer_drafts_v1') === null",
            timeout=5000,
        )

        # Committing English label
        drain_state["header"] = "committing"
        pending_payload.update({"state": "committing", "committing": True, "remaining_s": 0})
        page.evaluate("() => Connection.heartbeat()")
        expect(banner).to_contain_text("Restarting…")
        expect(banner.locator("#cancel-restart-btn")).to_have_count(0)
    finally:
        page.close()


def test_stuck_zero_restart_and_degraded_stats_banners_self_heal_without_reload(
    dashboard_browser: Browser,
):
    """Regression test for post-outage stuck dashboard banners:
    When SOFT_DRAIN came from /api/stats JSON (without X-Orchestra-Drain header),
    then the server timed out leaving #restart-pending-banner stuck at ~0s and
    #connection-banner stuck in degraded '/api/stats ... Показано сохранённое: сессии · расход',
    both banners MUST self-heal automatically once the server responds 200 OK — without manual F5.
    """
    drain_state = {"header": None, "restarting": "0"}
    pending_payload: dict = {"pending": False, "state": "open"}
    outage = {"down": False}
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_pr1e_routes(page, drain_state=drain_state, pending_payload=pending_payload)

        # Override /api/stats, /api/usage, /api/restart/pending so we can toggle an outage cleanly
        def handle_stats(route):
            if outage["down"]:
                route.fulfill(status=503, content_type="application/json", body='{"detail":"unavailable"}')
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={"X-Orchestra-Restarting": "0"},
                body=json.dumps(
                    {
                        "active": 2,
                        "total_sessions": 6,
                        "total_cost_usd": 1.99,
                        "restart_pending": dict(pending_payload),
                    }
                ),
            )

        def handle_pending(route):
            if outage["down"]:
                route.fulfill(status=503, content_type="application/json", body='{"detail":"unavailable"}')
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={"X-Orchestra-Restarting": "0"},
                body=json.dumps(pending_payload),
            )

        def handle_usage(route):
            if outage["down"]:
                route.fulfill(status=503, content_type="application/json", body='{"detail":"unavailable"}')
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={"X-Orchestra-Restarting": "0"},
                body=json.dumps({"anthropic": {}, "codex": {}, "orchestra": {}}),
            )

        def handle_models(route):
            if outage["down"]:
                route.fulfill(status=503, content_type="application/json", body='{"detail":"unavailable"}')
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                headers={"X-Orchestra-Restarting": "0"},
                body=json.dumps({"models": [], "disabled_providers": []}),
            )

        page.route("**/api/stats?*", handle_stats)
        page.route("**/api/restart/pending", handle_pending)
        page.route("**/api/usage", handle_usage)
        page.route("**/api/models", handle_models)

        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")
        page.evaluate("() => { window.__noReloadMarker = 'same-document'; }")

        # 1. Server enters SOFT_DRAIN via /api/stats JSON ONLY (no X-Orchestra-Drain header!)
        pending_payload.clear()
        pending_payload.update(
            {
                "pending": True,
                "state": "soft_drain",
                "drain_id": "d-stuck-0s",
                "mode": "graceful",
                "remaining_s": 1,
                "requested_by": "Orchestra-orchestrator",
                "waiting_on": ["comfy-image-orchestrator-vps", "studio-alpha-orchestrator"],
                "parked": {"deliveries": 19, "mailbox": 0, "initial": 0, "restart_inbox": 0},
                "committing": False,
            }
        )
        page.evaluate("() => refreshSessions({force: true})")

        restart_banner = page.locator("#restart-pending-banner")
        expect(restart_banner).to_be_visible(timeout=5000)
        expect(restart_banner.locator("#restart-parked-badge")).to_have_text("в очереди: 19")
        expect(restart_banner).to_contain_text("comfy-image-orchestrator-vps")
        assert page.evaluate("() => Connection.drain.seenHeader") is False

        # 2. Outage hits: server stops responding, poll backoff grows, stale/degraded state appears,
        #    and countdown reaches ~0с.
        outage["down"] = True
        page.evaluate("""() => {
            const oldTs = Date.now() - 10 * 60 * 1000;
            Connection.stale('sessions', oldTs);
            Connection.stale('usage', oldTs);
            Connection.fail('/api/stats', new DOMException('signal timed out', 'TimeoutError'), 3);
            Connection.fail('/api/sessions/old-agent/stream', new TypeError('SSE disconnected'), 1);
            if (typeof _pollFailures !== 'undefined') _pollFailures.set('sessions', 6);
        }""")

        conn_banner = page.locator("#connection-banner")
        expect(conn_banner).to_be_visible(timeout=5000)
        expect(conn_banner).to_have_attribute("data-phase", "degraded")
        expect(conn_banner).to_contain_text("/api/stats")
        expect(restart_banner.locator("#restart-countdown-badge")).to_contain_text("0с", timeout=4000)

        # 3. Server comes back healthy (200 OK, pending: false, state: open, NO X-Orchestra-Drain header).
        #    Only the automatic heartbeat fires — NO manual page reload!
        outage["down"] = False
        pending_payload.clear()
        pending_payload.update({"pending": False, "state": "open"})
        page.evaluate("() => Connection.heartbeat()")

        # 4. Both stuck banners must self-heal automatically on the SAME document (zero manual F5).
        expect(restart_banner).to_be_hidden(timeout=5000)
        page.wait_for_function(
            """() => (
                Connection.state.phase === 'online'
                && Connection.state.failures.size === 0
                && Connection.state.stale.size === 0
            )""",
            timeout=5000,
        )
        expect(conn_banner).to_be_hidden(timeout=7000)

        after = page.evaluate("""() => ({
            marker: window.__noReloadMarker,
            phase: Connection.state.phase,
            failures: [...Connection.state.failures.keys()],
            stale: [...Connection.state.stale.keys()],
            pollFailures: typeof _pollFailures !== 'undefined' ? _pollFailures.size : -1,
            restartBannerHidden: document.getElementById('restart-pending-banner')?.classList.contains('hidden'),
        })""")
        assert after["marker"] == "same-document", after
        assert after["phase"] == "online", after
        assert after["failures"] == [], after
        assert after["stale"] == [], after
        assert after["pollFailures"] == 0, after
        assert after["restartBannerHidden"] is True, after

        # 5. Also verify: even without any X-Orchestra-Restarting header change, a countdown hitting ~0s
        #    proactively re-checks /api/restart/pending and clears the banner once pending=false.
        pending_payload.clear()
        pending_payload.update(
            {
                "pending": True,
                "state": "soft_drain",
                "drain_id": "d-zero-recheck",
                "mode": "graceful",
                "remaining_s": 1,
                "waiting_on": ["worker-z"],
                "parked": {"deliveries": 1, "mailbox": 0, "initial": 0, "restart_inbox": 0},
                "committing": False,
            }
        )
        page.evaluate("() => renderRestartPendingBanner({pending: true, state: 'soft_drain', drain_id: 'd-zero-recheck', remaining_s: 1, waiting_on: ['worker-z']})")
        expect(restart_banner).to_be_visible(timeout=5000)
        pending_payload.clear()
        pending_payload.update({"pending": False, "state": "open"})
        # Within ~1-2s the countdown ticks to 0 and triggers checkPendingRestart(), auto-hiding the banner
        expect(restart_banner).to_be_hidden(timeout=5000)
    finally:
        page.close()


def test_restart_cluster_collapses_into_one_quiet_row_and_keeps_real_errors_visible(
    dashboard_browser: Browser,
):
    """Exact katya-work-orchestrator planned-restart sequence folds into ONE quiet collapsible
    `.t3-restart-cluster` row (zero scary red banners); real errors in ordinary turns stay red.
    """
    logs = [
        {
            "id": 100,
            "ts": "2026-12-09T15:43:18Z",
            "type": "tool",
            "content": 'read_file: {"Path": "/tmp/contact_m11.png"}',
        },
        {
            "id": 101,
            "ts": "2026-12-09T15:43:19Z",
            "type": "system",
            "content": (
                "[system] рестарт: дренаж 0.0 с, разорвано ходов: 8. "
                "Твой ход прерван; сессия восстановится после запуска."
            ),
        },
        {
            "id": 102,
            "ts": "2026-12-09T15:43:19Z",
            "type": "tool_result",
            "content": "Showing binary file of type image/png",
        },
        {
            "id": 103,
            "ts": "2026-12-09T15:43:20Z",
            "type": "status",
            "content": "⏹️ stopped (server shutdown)",
        },
        {
            "id": 104,
            "ts": "2026-12-09T15:43:22Z",
            "type": "error",
            "content": "turn FAILED: interrupted",
        },
        {
            "id": 105,
            "ts": "2026-12-09T15:43:22Z",
            "type": "status",
            "content": "turn ended (interrupt, 0 turns, стоимость хода недоступна: ctx:44%)",
        },
        {
            "id": 106,
            "ts": "2026-12-09T15:43:45Z",
            "type": "user_message",
            "content": "[system] Orchestra server restarted while your turn was running.",
            "origin": "system",
            "origin_detail": {"senders": ["system"], "subtype": "restart", "ref": ""},
        },
        {
            "id": 107,
            "ts": "2026-12-09T15:43:45Z",
            "type": "status",
            "content": "prompt updated → 530cdd0b",
        },
        {
            "id": 108,
            "ts": "2026-12-09T15:44:47Z",
            "type": "error",
            "content": "Antigravity ACP failure: ACP setup request timed out",
        },
        {
            "id": 109,
            "ts": "2026-12-09T15:44:48Z",
            "type": "status",
            "content": (
                "context unknown (Antigravity did not report current-context semantics); "
                "automatic compaction skipped"
            ),
        },
        {
            "id": 110,
            "ts": "2026-12-09T15:44:48Z",
            "type": "error",
            "content": "turn FAILED: protocol",
        },
        {
            "id": 111,
            "ts": "2026-12-09T15:44:48Z",
            "type": "status",
            "content": "turn ended (error, 0 turns, стоимость хода недоступна: ACP не подтвердил дельту )",
        },
        {
            "id": 112,
            "ts": "2026-12-09T15:46:10Z",
            "type": "text",
            "content": "Готово, продолжаю работу после рестарта!",
        },
    ]
    page = dashboard_browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        _install_pr1e_routes(page)
        chat_src = (Path(__file__).parent.parent / "app/static/js/chat.js").read_text()
        css_src = (Path(__file__).parent.parent / "app/static/css/chat-t3.css").read_text()
        page.route(
            "**/static/js/chat.js*",
            lambda r: r.fulfill(status=200, content_type="application/javascript", body=chat_src),
        )
        page.route(
            "**/static/css/chat-t3.css*",
            lambda r: r.fulfill(status=200, content_type="text/css", body=css_src),
        )
        page.route(
            "**/api/sessions/*/logs?*",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(logs),
            ),
        )

        _goto_dashboard(page, language="ru")
        page.wait_for_selector('#orch-tabs .orch-tab[data-orch-name="Orchestra-orchestrator"]')
        page.wait_for_function("() => document.querySelector('#chat')?.getAttribute('aria-busy') === 'false'")

        clusters = page.locator("#chat .t3-restart-cluster")
        expect(clusters).to_have_count(1, timeout=5000)
        cluster = clusters.first
        expect(cluster).to_have_attribute("data-expanded", "0")
        expect(cluster).to_have_attribute("data-t3-sealed", "1")
        expect(cluster.locator(".t3-activity-label")).to_have_text("Перезапуск сервера · сессия восстановлена")
        expect(cluster.locator(".t3-restart-body")).to_be_hidden()

        # Zero terrifying red errors leaked from the restart cluster
        expect(page.locator("#chat .text-red-400")).to_have_count(0)
        expect(page.locator("#chat")).to_contain_text("Готово, продолжаю работу после рестарта!")

        # Expanding reveals all folded technical details cleanly
        cluster.locator(".t3-restart-toggle").click()
        expect(cluster).to_have_attribute("data-expanded", "1")
        body = cluster.locator(".t3-restart-body")
        expect(body).to_be_visible()
        expect(body).to_contain_text("stopped (server shutdown)")
        expect(body).to_contain_text("turn FAILED: interrupted")
        expect(body).to_contain_text("ACP setup request timed out")
        expect(body).to_contain_text("turn FAILED: protocol")

        # Real errors in a NORMAL turn (after the cluster sealed) MUST stay visible in red!
        page.evaluate("""() => {
            addChatEntry('error', 'Antigravity ACP failure: ACP setup request timed out', '2026-12-09T15:50:00Z', null, {id: 201});
            addChatEntry('error', 'Antigravity ACP failure: 429 quota exceeded', '2026-12-09T15:50:05Z', null, {id: 202});
        }""")
        red_errors = page.locator("#chat .text-red-400")
        expect(red_errors).to_have_count(2, timeout=5000)
        expect(red_errors.nth(0)).to_contain_text("ACP setup request timed out")
        expect(red_errors.nth(1)).to_contain_text("429 quota exceeded")
    finally:
        page.close()
