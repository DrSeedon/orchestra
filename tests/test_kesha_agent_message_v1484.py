"""Regression tests for V-1484: render incoming Kesha messages as inter-agent rows."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_v1403_chat_t3_collapse import _open_t3_chat_page

ROOT = Path(__file__).resolve().parents[1]
CHAT_JS = ROOT / "app/static/js/chat.js"

KESHA_HINT_BLOCK = (
    "[Инструкция ответа Кеше: автопуш ходов для оркестраторов отключён. "
    "Когда будет готов итоговый результат именно по ЭТОМУ запросу Кеши, "
    "отправь Кеше СТРОГО ОДИН финальный ответ командой:\n"
    "/home/exampleuser/orchestra/.venv/bin/python /home/exampleuser/orchestra/scripts/reply_kesha.py "
    "--sender Orchestra-orchestrator --message \"<итоговый ответ>\"]"
)


def _open_kesha_chat_page(
    browser: Browser,
    *,
    language: str = "en",
) -> tuple[Page, list[str], list[str]]:
    page = _open_t3_chat_page(browser, language=language)
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.evaluate("""() => {
        selectedAgent = 'Orchestra-orchestrator';
        if (typeof _destroyChatTimeline === 'function') _destroyChatTimeline();
        const track = document.querySelector('#chat-timeline-track');
        if (track) track.innerHTML = '';
        if (typeof initChatTimeline === 'function') initChatTimeline();
    }""")
    return page, console_errors, page_errors


def test_v1484_node_helper_is_kesha_incoming_message_matrix():
    """Pure Node/JS unit check of _isKeshaIncomingMessage covering provenance and legacy fallback."""
    script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(CHAT_JS))}, 'utf8');
const match = src.match(/const _KESHA_LEGACY_REPLY_HINT_RE =[\\s\\S]*?\\nfunction _isKeshaIncomingMessage\\([\\s\\S]*?\\n\\}}/);
if (!match) throw new Error('_isKeshaIncomingMessage not found in chat.js');
const ctx = vm.createContext({{}});
vm.runInContext(match[0], ctx);
const fn = ctx._isKeshaIncomingMessage;
const hint = {json.dumps(KESHA_HINT_BLOCK)};

const cases = [
    ['kesha_handoff', fn('user', {{senders: ['kesha'], subtype: 'kesha_handoff'}}, ['kesha'], 'Hi', false), true],
    ['kesha_worker', fn('user', {{senders: ['kesha'], subtype: 'kesha_worker'}}, ['kesha'], 'Hi', false), true],
    ['sender_kesha_only', fn('user', {{senders: ['Kesha']}}, ['Kesha'], 'Hi', false), true],
    ['owner_dashboard_quoting_kesha_prose', fn('user', {{senders: ['user'], subtype: 'dashboard'}}, ['user'], hint + '\\nOwner comment after quote', false), false],
    ['owner_dashboard_quoting_kesha_exact_end', fn('user', {{senders: ['user'], subtype: 'dashboard'}}, ['user'], 'Look at this:\\n' + hint, false), false],
    ['owner_telegram_normal', fn('user', {{senders: ['user'], subtype: 'telegram'}}, ['user'], 'Check status', false), false],
    ['user_multiple_senders_including_kesha', fn('user', {{senders: ['user', 'kesha']}}, ['user', 'kesha'], 'Hi', false), false],
    ['legacy_unknown_strict_end', fn('unknown', null, ['unknown'], 'Task from Kesha\\n\\n' + hint + '   \\n', false), true],
    ['legacy_unknown_prose_after_bracket', fn('unknown', null, ['unknown'], 'Quote:\\n' + hint + '\\nExtra owner note', false), false],
    ['legacy_unknown_dashboard_flag', fn('unknown', {{senders: ['dashboard'], subtype: 'dashboard'}}, ['unknown'], 'Task\\n\\n' + hint, true), false],
    ['agent_origin_untouched', fn('agent', {{senders: ['worker-a']}}, ['worker-a'], 'Done', false), false],
];

for (const [label, actual, expected] of cases) {{
    if (actual !== expected) {{
        throw new Error(`Case ${{label}}: expected ${{expected}}, got ${{actual}}`);
    }}
}}
console.log(JSON.stringify({{ok: true, count: cases.length}}));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["count"] == 11


def test_v1484_kesha_handoff_renders_as_incoming_agent_and_expands(
    dashboard_browser: Browser,
):
    """Real kesha_handoff renders as .t3-inter-agent.t3-ia-in, expands with markdown + Agent label, not counted in Me."""
    page, console_errors, page_errors = _open_kesha_chat_page(dashboard_browser, language="en")
    try:
        content = (
            "Проверь **статус** `orchestra.service` на VPS.\n\n"
            + KESHA_HINT_BLOCK
        )
        page.evaluate(
            """([msg]) => {
                addChatEntry('user_message', msg, '2026-12-12T08:15:00Z', null, {
                    id: 148401,
                    origin: 'user',
                    origin_detail: {senders: ['kesha'], subtype: 'kesha_handoff'},
                });
                if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
            }""",
            [content],
        )

        row = page.locator("#chat > .t3-inter-agent.t3-ia-in")
        expect(row).to_have_count(1)
        expect(page.locator("#chat > .chat-user")).to_have_count(0)
        expect(row).to_have_attribute("data-from", "kesha")
        expect(row).to_have_attribute("data-origin", "agent")
        expect(row).to_have_attribute("data-chat-inter-agent", "in")
        expect(row).to_have_attribute("data-expanded", "0")
        expect(row.locator(".t3-ia-peer")).to_have_text("kesha")
        expect(row.locator(".t3-ia-body")).to_be_hidden()

        # Timeline classifies it as worker (not user / Me)
        expect(page.locator("#chat-user-count")).to_have_text("Me 0")
        expect(page.locator("#chat-timeline-track .is-user")).to_have_count(0)
        expect(page.locator("#chat-timeline-track .is-worker")).to_have_count(1)

        # Click expands cleanly with full markdown + Agent: kesha -> selectedAgent label
        row.locator(".t3-ia-header").click()
        expect(row).to_have_attribute("data-expanded", "1")
        expect(row.locator(".t3-ia-body")).to_be_visible()
        expect(row.locator(".t3-ia-body-meta")).to_have_text(
            "Agent: kesha → Orchestra-orchestrator"
        )
        expect(row.locator(".t3-ia-body .markdown-body strong")).to_have_text("статус")
        expect(row.locator(".t3-ia-body .markdown-body code")).to_have_text("orchestra.service")
        assert "Инструкция ответа Кеше" in row.locator(".t3-ia-body .markdown-body").inner_text()

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


def test_v1484_kesha_worker_and_legacy_unknown_render_as_incoming_agent(
    dashboard_browser: Browser,
):
    """Both kesha_worker and legacy pre-provenance Kesha messages render as .t3-inter-agent.t3-ia-in."""
    page, console_errors, page_errors = _open_kesha_chat_page(dashboard_browser, language="en")
    try:
        worker_msg = "Собери отчёт по логам за час.\n\n" + KESHA_HINT_BLOCK
        legacy_msg = "Старый запрос до provenance.\n\n" + KESHA_HINT_BLOCK
        page.evaluate(
            """([wMsg, lMsg]) => {
                addChatEntry('user_message', wMsg, '2026-12-12T08:16:00Z', null, {
                    id: 148402,
                    origin: 'user',
                    origin_detail: {senders: ['kesha'], subtype: 'kesha_worker'},
                });
                addChatEntry('user_message', lMsg, '2026-12-12T08:17:00Z', null, {
                    id: 148403,
                    origin: 'unknown',
                });
                if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
            }""",
            [worker_msg, legacy_msg],
        )

        rows = page.locator("#chat > .t3-inter-agent.t3-ia-in")
        expect(rows).to_have_count(2)
        expect(page.locator("#chat > .chat-user")).to_have_count(0)
        for i in range(2):
            expect(rows.nth(i)).to_have_attribute("data-from", "kesha")
            expect(rows.nth(i)).to_have_attribute("data-origin", "agent")
            expect(rows.nth(i).locator(".t3-ia-peer")).to_have_text("kesha")

        expect(page.locator("#chat-user-count")).to_have_text("Me 0")
        expect(page.locator("#chat-timeline-track .is-user")).to_have_count(0)
        expect(page.locator("#chat-timeline-track .is-worker")).to_have_count(2)

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


def test_v1484_owner_messages_and_quoted_kesha_blocks_stay_chat_user(
    dashboard_browser: Browser,
):
    """Owner dashboard messages quoting Kesha's block and normal user messages MUST remain .chat-user."""
    page, console_errors, page_errors = _open_kesha_chat_page(dashboard_browser, language="en")
    try:
        quoted_with_prose = (
            "Посмотри вот этот кусок от Кеши:\n\n"
            + KESHA_HINT_BLOCK
            + "\n\nНадо рендерить это как агента, а не как юзера."
        )
        quoted_exact_end = "Скопировал дословно:\n\n" + KESHA_HINT_BLOCK
        normal_user = "Обычное сообщение владельца без цитат."

        page.evaluate(
            """([qProse, qEnd, norm]) => {
                addChatEntry('user_message', qProse, '2026-12-12T08:18:00Z', null, {
                    id: 148404,
                    origin: 'user',
                    origin_detail: {senders: ['user'], subtype: 'dashboard'},
                });
                addChatEntry('user_message', qEnd, '2026-12-12T08:19:00Z', null, {
                    id: 148405,
                    origin: 'user',
                    origin_detail: {senders: ['user'], subtype: 'dashboard'},
                });
                addChatEntry('user_message', norm, '2026-12-12T08:20:00Z', null, {
                    id: 148406,
                    origin: 'user',
                    origin_detail: {senders: ['user']},
                });
                if (typeof _syncChatTimelineControls === 'function') _syncChatTimelineControls();
            }""",
            [quoted_with_prose, quoted_exact_end, normal_user],
        )

        user_bubbles = page.locator("#chat > .chat-user")
        expect(user_bubbles).to_have_count(3)
        expect(page.locator("#chat > .t3-inter-agent")).to_have_count(0)
        for i in range(3):
            assert user_bubbles.nth(i).get_attribute("data-from") is None
            assert "ml-16" in (user_bubbles.nth(i).get_attribute("class") or "")

        expect(page.locator("#chat-user-count")).to_have_text("Me 3")
        expect(page.locator("#chat-timeline-track .is-user")).to_have_count(3)
        expect(page.locator("#chat-timeline-track .is-worker")).to_have_count(0)

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()


def test_v1484_kesha_incoming_never_clears_pending_dashboard_send(
    dashboard_browser: Browser,
):
    """An incoming Kesha user_message containing the same substring must NOT reconcile a pending dashboard user send."""
    page, console_errors, page_errors = _open_kesha_chat_page(dashboard_browser, language="en")
    try:
        result = page.evaluate(
            """([hint]) => {
                const pendingItem = {
                    id: 'v1484-pending-1',
                    scope: '/home/exampleuser/orchestra',
                    agent: 'Orchestra-orchestrator',
                    text: 'статус',
                    finalMessage: 'статус',
                    attachments: [],
                    sending: false,
                    sent: true,
                    reconciled: false,
                    cancelled: false,
                    status: 'sent',
                    bubble: null,
                    retryTimer: null,
                };
                _pendingSendQueue.push(pendingItem);
                try {
                    const keshaRow = {
                        type: 'user_message',
                        content: 'Проверь статус сервера\\n\\n' + hint,
                        origin: 'user',
                        origin_detail: {senders: ['kesha'], subtype: 'kesha_handoff'},
                    };
                    const matchedOnEcho = _reconcilePendingSendOnEcho(
                        pendingItem.scope,
                        pendingItem.agent,
                        keshaRow,
                    );
                    const stillPendingAfterEcho = !pendingItem.reconciled;

                    _reconcileAndMountPendingSendsForChat(
                        pendingItem.scope,
                        pendingItem.agent,
                        [keshaRow],
                    );
                    const stillPendingAfterHistory = !pendingItem.reconciled;

                    const ownerRow = {
                        type: 'user_message',
                        content: 'статус',
                        origin: 'user',
                        origin_detail: {senders: ['user'], subtype: 'dashboard'},
                    };
                    const matchedOnOwner = _reconcilePendingSendOnEcho(
                        pendingItem.scope,
                        pendingItem.agent,
                        ownerRow,
                    );
                    const reconciledAfterOwner = Boolean(pendingItem.reconciled);
                    return {
                        matchedOnEcho,
                        stillPendingAfterEcho,
                        stillPendingAfterHistory,
                        matchedOnOwner,
                        reconciledAfterOwner,
                    };
                } finally {
                    const idx = _pendingSendQueue.indexOf(pendingItem);
                    if (idx !== -1) _pendingSendQueue.splice(idx, 1);
                    if (pendingItem.bubble) pendingItem.bubble.remove();
                }
            }""",
            [KESHA_HINT_BLOCK],
        )
        assert result == {
            "matchedOnEcho": False,
            "stillPendingAfterEcho": True,
            "stillPendingAfterHistory": True,
            "matchedOnOwner": True,
            "reconciledAfterOwner": True,
        }
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
    finally:
        page.close()
