"""Playwright Chromium E2E tests for V-1471: bounded auto-backfill when newest 100 rows are tool-only."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Browser, Page, expect

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401


def _make_conversation_rows(
    session_id: str,
    start_id: int,
    count: int,
    *,
    prefix: str = "Reply",
    paragraphs: int = 1,
) -> list[dict]:
    rows = []
    pad = ""
    if paragraphs > 1:
        pad = "\n\n" + "\n\n".join(
            f"Context paragraph {p} to give real vertical height to the message bubble."
            for p in range(1, paragraphs + 1)
        )
    for i in range(count):
        log_id = start_id + i
        is_user = i % 2 == 0
        row = {
            "id": log_id,
            "session_id": session_id,
            "ts": f"2026-12-12T12:{(i // 60) % 60:02d}:{i % 60:02d}Z",
            "type": "user_message" if is_user else "text",
            "content": f"{prefix} #{log_id}{pad}",
        }
        if is_user:
            row["origin"] = "user"
            row["origin_detail"] = {"senders": ["owner"]}
        rows.append(row)
    return rows


def _make_tool_tail_rows(
    session_id: str,
    start_id: int,
    count: int,
) -> list[dict]:
    """Generate consecutive tool / tool_result / thinking rows mimicking a busy running turn."""
    rows = []
    for i in range(count):
        log_id = start_id + i
        mod = i % 5
        ts = f"2026-12-12T12:4{(i // 60) % 10}:{i % 60:02d}Z"
        if mod in (0, 2):
            tool_use_id = f"tu-{log_id}"
            rows.append(
                {
                    "id": log_id,
                    "session_id": session_id,
                    "ts": ts,
                    "type": "tool",
                    "tool_name": "Read",
                    "tool_use_id": tool_use_id,
                    "content": json.dumps({"file_path": f"/proj/file_{log_id}.py"}),
                }
            )
        elif mod in (1, 3):
            rows.append(
                {
                    "id": log_id,
                    "session_id": session_id,
                    "ts": ts,
                    "type": "tool_result",
                    "tool_name": "Read",
                    "tool_use_id": f"tu-{log_id - 1}",
                    "content": f"ok line {log_id}",
                }
            )
        else:
            rows.append(
                {
                    "id": log_id,
                    "session_id": session_id,
                    "ts": ts,
                    "type": "thinking",
                    "content": f"Analyzing step {log_id} before next tool call...",
                }
            )
    return rows


def _open_v1471_harness(
    browser: Browser,
    *,
    lang: str = "ru",
    orchestrators: list[dict],
    sessions_by_scope: dict[str, list[dict]],
    logs_by_key: dict[tuple[str, str], list[dict]],
    initial_receipts: dict[str, int] | None = None,
    custom_logs_handler=None,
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
        "log_requests": [],
        "context": context,
    }

    receipts_json = json.dumps(initial_receipts) if initial_receipts is not None else "null"
    page.add_init_script(
        f"""
        (() => {{
            window.__ORCH_LANG__ = {json.dumps(lang)};
            try {{
                if (!sessionStorage.getItem('__v1471_seeded')) {{
                    sessionStorage.setItem('__v1471_seeded', '1');
                    localStorage.removeItem('orchestraChatOfflineSnapshots');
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

    def _paginated_logs(scope: str, agent: str, qs: dict[str, list[str]]) -> list[dict]:
        all_rows = state["logs_by_key"].get((scope, agent), [])
        before_id = int((qs.get("before_id") or [str(2**31 - 1)])[0])
        limit = int((qs.get("limit") or ["100"])[0])
        filtered = [r for r in all_rows if r["id"] < before_id]
        return filtered[-limit:] if limit > 0 else []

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
            req_rec = {
                "scope": scope,
                "agent": agent,
                "before_id": int((qs.get("before_id") or ["0"])[0]),
                "limit": int((qs.get("limit") or ["0"])[0]),
                "compact_tools": (qs.get("compact_tools") or [""])[0],
                "cap": (qs.get("cap") or [""])[0],
                "query": parsed.query,
            }
            state["log_requests"].append(req_rec)
            if custom_logs_handler is not None:
                handled = custom_logs_handler(route, req_rec, _paginated_logs)
                if handled:
                    return
            rows = _paginated_logs(scope, agent, qs)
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


def _wait_snapshot_ready(page: Page, expected_agent: str) -> None:
    page.wait_for_function(
        """(agent) => typeof selectedAgent !== 'undefined'
            && selectedAgent === agent
            && typeof _chatSnapshotReady !== 'undefined'
            && _chatSnapshotReady === true""",
        arg=expected_agent,
        timeout=10000,
    )
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


@pytest.mark.browser
def test_tool_heavy_tail_auto_backfills_and_renders_visible_messages(dashboard_browser: Browser):
    """Exact reproduction of studio-alpha-orchestrator: 250 tool/thinking rows at tail, 5 text rows before them."""
    scope = "/proj/studio-alpha"
    # Session A: has older history before the 5 visible messages -> hasMore should be True (#load-more-btn visible).
    # ids 1..50 (older tools) + ids 51..55 (5 visible text/user messages) + ids 56..305 (250 tool/thinking rows)
    rows_with_older = (
        _make_tool_tail_rows("mc-a", 1, 50)
        + _make_conversation_rows("mc-a", 51, 5, prefix="StudioMsg")
        + _make_tool_tail_rows("mc-a", 56, 250)
    )
    # Session B: starts right at id 1 (5 visible text/user messages + 250 tool/thinking rows, no older history).
    rows_at_start = (
        _make_conversation_rows("mc-b", 1, 5, prefix="StartMsg")
        + _make_tool_tail_rows("mc-b", 6, 250)
    )

    page, state, _console_errors, page_errors = _open_v1471_harness(
        dashboard_browser,
        orchestrators=[
            {"name": "studio-alpha-orchestrator", "scope": scope, "status": "running", "model": "hub-gemini-4-neon"},
        ],
        sessions_by_scope={
            scope: [
                {"name": "studio-alpha-orchestrator", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": True},
                {"name": "worker-start", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": False},
            ],
        },
        logs_by_key={
            (scope, "studio-alpha-orchestrator"): rows_with_older,
            (scope, "worker-start"): rows_at_start,
        },
    )
    try:
        _wait_snapshot_ready(page, "studio-alpha-orchestrator")

        # Initial page (limit=100: ids 206..305) has 0 visible text -> 1 backfill page (before_id=206, limit=200: ids 6..205)
        # finds all 5 visible messages (ids 51..55) and stops immediately!
        mc_reqs = [r for r in state["log_requests"] if r["agent"] == "studio-alpha-orchestrator"]
        assert len(mc_reqs) == 2, mc_reqs
        assert mc_reqs[0]["limit"] == 100
        assert mc_reqs[1]["before_id"] == 206
        assert mc_reqs[1]["limit"] == 200
        assert mc_reqs[1]["compact_tools"] == "1"

        # All 5 conversation messages AND both collapsed activity groups (ids 6..50 before & ids 56..305 after) are rendered!
        for msg_id in range(51, 56):
            expect(page.locator("#chat")).to_contain_text(f"StudioMsg #{msg_id}")
        expect(page.locator("#chat > .t3-activity-group")).to_have_count(2)
        # Because ids 1..5 still exist before id 6 (full 200-row backfill page), #load-more-btn MUST be visible!
        expect(page.locator("#load-more-btn")).to_be_visible()
        first_id = page.evaluate("() => chatLogs['studio-alpha-orchestrator']?.firstId")
        assert first_id == 6

        # Clicking #load-more-btn fetches strictly before the auto-backfilled window (before_id=6).
        page.click("#load-more-btn")
        page.wait_for_function(
            "() => !document.querySelector('#load-more-btn')",
            timeout=5000,
        )
        mc_reqs_after = [r for r in state["log_requests"] if r["agent"] == "studio-alpha-orchestrator"]
        assert len(mc_reqs_after) == 3
        assert mc_reqs_after[2]["before_id"] == 6

        # Now open worker-start whose history ends inside backfill page 1 (155 rows < 200 -> hasMore=False).
        page.evaluate("() => selectAgent('worker-start')")
        _wait_snapshot_ready(page, "worker-start")

        ws_reqs = [r for r in state["log_requests"] if r["agent"] == "worker-start"]
        assert len(ws_reqs) == 2, ws_reqs
        assert ws_reqs[0]["limit"] == 100
        assert ws_reqs[1]["before_id"] == 156
        assert ws_reqs[1]["limit"] == 200

        for msg_id in range(1, 6):
            expect(page.locator("#chat")).to_contain_text(f"StartMsg #{msg_id}")
        expect(page.locator("#chat > .t3-activity-group")).to_have_count(1)
        # Reached very start of history -> #load-more-btn MUST be hidden!
        expect(page.locator("#load-more-btn")).to_have_count(0)
        assert page_errors == []
    finally:
        state["context"].close()


@pytest.mark.browser
def test_normal_session_makes_exact_single_request_zero_backfill(dashboard_browser: Browser):
    """#V-1430 speed preservation: normal session with >=3 visible messages in newest 100 makes exactly 1 /logs request."""
    scope = "/proj/normal"
    # 200 total rows; newest 100 rows (101..200) have 10 visible text/user messages + 90 tool rows.
    rows = (
        _make_conversation_rows("norm", 1, 100, prefix="Older")
        + _make_conversation_rows("norm", 101, 10, prefix="Fresh")
        + _make_tool_tail_rows("norm", 111, 90)
    )
    page, state, _console_errors, page_errors = _open_v1471_harness(
        dashboard_browser,
        orchestrators=[
            {"name": "normal-orch", "scope": scope, "status": "idle", "model": "hub-gemini-4-neon"},
        ],
        sessions_by_scope={
            scope: [
                {"name": "normal-orch", "status": "idle", "model": "hub-gemini-4-neon", "is_orchestrator": True},
            ],
        },
        logs_by_key={(scope, "normal-orch"): rows},
    )
    try:
        _wait_snapshot_ready(page, "normal-orch")

        reqs = [r for r in state["log_requests"] if r["agent"] == "normal-orch"]
        assert len(reqs) == 1, f"Expected exact 1 /logs request, got {reqs}"
        assert reqs[0]["limit"] == 100
        expect(page.locator("#chat")).to_contain_text("Fresh #101")
        expect(page.locator("#chat")).to_contain_text("Fresh #110")
        expect(page.locator("#load-more-btn")).to_be_visible()
        assert page_errors == []
    finally:
        state["context"].close()


@pytest.mark.browser
def test_all_tools_session_respects_5_page_cap_and_soft_fail_guards(dashboard_browser: Browser):
    """1500 tool rows with 0 text stops cleanly after 5 backfill pages; transient error & non-progressing IDs fail soft."""
    scope = "/proj/tools-only"
    all_tools = _make_tool_tail_rows("tools-only", 1, 1500)
    transient_tools = _make_tool_tail_rows("transient-only", 1, 300)
    stuck_tools = _make_tool_tail_rows("stuck-only", 101, 100)

    def _custom_handler(route, req_rec, default_paginate):
        headers = {"Content-Type": "application/json"}
        if req_rec["agent"] == "worker-transient" and req_rec["before_id"] < 2**30:
            # Simulate transient 503 on backfill page 1 after page 0 already succeeded.
            route.fulfill(status=503, headers=headers, body=json.dumps({"error": "temporary overload"}))
            return True
        if req_rec["agent"] == "worker-stuck" and req_rec["before_id"] < 2**30:
            # Misbehaving backend returns same IDs >= oldestId -> infinite-loop guard must stop immediately.
            route.fulfill(status=200, headers=headers, body=json.dumps(stuck_tools))
            return True
        return False

    page, state, _console_errors, page_errors = _open_v1471_harness(
        dashboard_browser,
        orchestrators=[
            {"name": "tools-orch", "scope": scope, "status": "running", "model": "hub-gemini-4-neon"},
        ],
        sessions_by_scope={
            scope: [
                {"name": "tools-orch", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": True},
                {"name": "worker-transient", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": False},
                {"name": "worker-stuck", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": False},
            ],
        },
        logs_by_key={
            (scope, "tools-orch"): all_tools,
            (scope, "worker-transient"): transient_tools,
            (scope, "worker-stuck"): stuck_tools,
        },
        custom_logs_handler=_custom_handler,
    )
    try:
        # 1) 1500 tool rows -> initial (100) + 5 backfill pages (5 * 200) = 6 requests total (ids 401..1500).
        _wait_snapshot_ready(page, "tools-orch")
        reqs = [r for r in state["log_requests"] if r["agent"] == "tools-orch"]
        assert len(reqs) == 6, f"Expected 1 initial + 5 backfill requests, got {len(reqs)}: {reqs}"
        assert [r["limit"] for r in reqs] == [100, 200, 200, 200, 200, 200]
        assert [r["before_id"] for r in reqs[1:]] == [1401, 1201, 1001, 801, 601]
        # Older rows (1..400) still exist -> #load-more-btn stays visible.
        expect(page.locator("#load-more-btn")).to_be_visible()
        expect(page.locator("#chat > .t3-activity-group")).to_have_count(1)
        assert page.evaluate("() => chatLogs['tools-orch']?.firstId") == 401

        # 2) Transient 503 on backfill page 1 -> fail soft, render page 0 cleanly (no .chat-load-error!).
        page.evaluate("() => selectAgent('worker-transient')")
        _wait_snapshot_ready(page, "worker-transient")
        expect(page.locator("#chat .chat-load-error")).to_have_count(0)
        expect(page.locator("#chat > .t3-activity-group")).to_have_count(1)
        expect(page.locator("#load-more-btn")).to_be_visible()

        # 3) Non-progressing minId >= oldestId -> infinite-loop guard stops after 1 backfill attempt.
        page.evaluate("() => selectAgent('worker-stuck')")
        _wait_snapshot_ready(page, "worker-stuck")
        stuck_reqs = [r for r in state["log_requests"] if r["agent"] == "worker-stuck"]
        assert len(stuck_reqs) == 2, stuck_reqs
        expect(page.locator("#load-more-btn")).to_have_count(0)
        assert page_errors == []
    finally:
        state["context"].close()


@pytest.mark.browser
def test_rapid_session_switch_during_backfill_aborts_cleanly(dashboard_browser: Browser):
    """Switching sessions while backfill page 1 is in flight aborts cleanly with 0 cross-session contamination."""
    scope = "/proj/switch"
    heavy_rows = (
        _make_conversation_rows("heavy", 1, 5, prefix="HEAVY_CONTAMINATION")
        + _make_tool_tail_rows("heavy", 6, 250)
    )
    clean_rows = _make_conversation_rows("clean", 1, 8, prefix="CleanTarget")

    page, state, _console_errors, page_errors = _open_v1471_harness(
        dashboard_browser,
        orchestrators=[
            {"name": "clean-orch", "scope": scope, "status": "idle", "model": "hub-gemini-4-neon"},
        ],
        sessions_by_scope={
            scope: [
                {"name": "clean-orch", "status": "idle", "model": "hub-gemini-4-neon", "is_orchestrator": True},
                {"name": "heavy-worker", "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": False},
            ],
        },
        logs_by_key={
            (scope, "clean-orch"): clean_rows,
            (scope, "heavy-worker"): heavy_rows,
        },
    )
    try:
        _wait_snapshot_ready(page, "clean-orch")

        # Install a deterministic fetch gate for heavy-worker's backfill page 1 (limit=200),
        # switch to heavy-worker, wait until backfill page 1 is in flight, then immediately
        # switch back to clean-orch before releasing the held backfill promise.
        res = page.evaluate(
            """async () => {
                const origFetch = window.fetch.bind(window);
                let releaseBackfill = null;
                let backfillStartedResolve = null;
                const backfillStarted = new Promise(r => { backfillStartedResolve = r; });
                const backfillGate = new Promise(r => { releaseBackfill = r; });
                let backfillAborted = false;
                let backfillUrls = [];

                window.fetch = (input, init) => {
                    const url = typeof input === 'string' ? input : (input?.url || '');
                    if (url.includes('/api/sessions/heavy-worker/logs') && url.includes('limit=200')) {
                        backfillUrls.push(url);
                        backfillStartedResolve();
                        return new Promise((resolve, reject) => {
                            const sig = init?.signal;
                            const onAbort = () => {
                                backfillAborted = true;
                                reject(sig?.reason || new DOMException('Aborted', 'AbortError'));
                            };
                            if (sig?.aborted) {
                                onAbort();
                                return;
                            }
                            sig?.addEventListener('abort', onAbort, { once: true });
                            backfillGate.then(() => {
                                if (sig?.aborted) return;
                                origFetch(input, init).then(resolve, reject);
                            });
                        });
                    }
                    return origFetch(input, init);
                };

                try {
                    const heavyPromise = selectAgent('heavy-worker');
                    await backfillStarted;
                    const cleanPromise = selectAgent('clean-orch');
                    releaseBackfill();
                    await Promise.allSettled([heavyPromise, cleanPromise]);
                    await new Promise(r => setTimeout(r, 120));
                    return {
                        backfillAborted,
                        backfillUrls,
                        agent: $('#chat')?.dataset?.agent || '',
                        text: $('#chat')?.innerText || '',
                        snap: window.ChatOfflineSnapshot.load('/proj/switch', 'clean-orch'),
                        heavySnap: window.ChatOfflineSnapshot.load('/proj/switch', 'heavy-worker'),
                    };
                } finally {
                    window.fetch = origFetch;
                }
            }"""
        )

        assert len(res["backfillUrls"]) == 1, res["backfillUrls"]
        assert res["backfillAborted"] is True
        assert res["agent"] == "clean-orch"
        assert "CleanTarget #1" in res["text"]
        assert "CleanTarget #8" in res["text"]
        assert "HEAVY_CONTAMINATION" not in res["text"]
        assert res["snap"] is not None
        assert all("HEAVY_CONTAMINATION" not in r["content"] for r in res["snap"]["rows"])
        assert res["heavySnap"] is None
        assert page_errors == []
    finally:
        state["context"].close()


@pytest.mark.browser
def test_v1464_read_position_and_v1470_offline_snapshot_on_backfilled_session(dashboard_browser: Browser):
    """#V-1464 unread divider & #V-1470 offline snapshot work seamlessly on an auto-backfilled tool-heavy session."""
    scope = "/proj/integrated"
    agent = "busy-orch"
    # 10 tall visible messages (ids 1..10) followed by 250 consecutive tool/thinking rows (ids 11..260).
    rows = (
        _make_conversation_rows("busy", 1, 10, prefix="Dialog", paragraphs=3)
        + _make_tool_tail_rows("busy", 11, 250)
    )
    receipt_key = f"{scope}\u0000{agent}"

    page, state, _console_errors, page_errors = _open_v1471_harness(
        dashboard_browser,
        orchestrators=[
            {"name": agent, "scope": scope, "status": "running", "model": "hub-gemini-4-neon"},
        ],
        sessions_by_scope={
            scope: [
                {"name": agent, "status": "running", "model": "hub-gemini-4-neon", "is_orchestrator": True},
            ],
        },
        logs_by_key={(scope, agent): rows},
        # User previously read up to message #5; messages #6..#10 are unread before the 250 tool rows!
        initial_receipts={receipt_key: 5},
    )
    try:
        _wait_snapshot_ready(page, agent)

        # Backfill fetched ids 1..260 (page 0: 161..260, backfill 1: 1..160).
        reqs = [r for r in state["log_requests"] if r["agent"] == agent]
        assert len(reqs) == 2, reqs

        # 1) #V-1464 unread divider appears ONCE right before message #6!
        divider = page.locator("#chat > .chat-unread-divider")
        expect(divider).to_have_count(1)
        next_id = page.evaluate(
            "() => Number(document.querySelector('#chat > .chat-unread-divider')?.nextElementSibling?.dataset?.chatLogId || 0)"
        )
        assert next_id == 6

        # 2) #V-1470 offline snapshot contains the real visible text/user messages (NOT empty!).
        snap = page.evaluate("([s, a]) => window.ChatOfflineSnapshot.load(s, a)", [scope, agent])
        assert snap is not None, "Expected ChatOfflineSnapshot to save backfilled conversation messages"
        snap_ids = [r["id"] for r in snap["rows"]]
        assert snap_ids == list(range(1, 11)), snap_ids

        # 3) Live SSE message arriving while running appends cleanly without trimming backfilled messages.
        page.evaluate(
            """() => window.__emitSse({
                id: 261,
                session_id: 'busy',
                ts: '2026-12-12T12:50:00Z',
                type: 'text',
                content: 'Live final reply #261',
            })"""
        )
        expect(page.locator("#chat")).to_contain_text("Live final reply #261")
        expect(page.locator("#chat")).to_contain_text("Dialog #1")
        expect(page.locator("#chat")).to_contain_text("Dialog #10")
        assert page_errors == []
    finally:
        state["context"].close()
