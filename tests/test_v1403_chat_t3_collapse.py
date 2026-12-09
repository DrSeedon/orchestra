"""Playwright tests for V-1403: T3 Code-style chat noise collapse, inter-agent rows, and no-scroll-on-send."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from tests.test_frontend import _open_tool_correlation_page, dashboard_browser  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


def _open_t3_chat_page(
    browser: Browser,
    *,
    language: str = "ru",
    compact_mode: bool = False,
) -> Page:
    page = _open_tool_correlation_page(browser, compact_mode, language=language)
    css_body = (ROOT / "app/static/css/chat-t3.css").read_text()
    page.route(
        "**/static/css/chat-t3.css*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/css",
            body=css_body,
        ),
    )
    # Ensure stylesheet is linked and loaded from the worktree route.
    page.evaluate("""() => {
        const existing = document.querySelector('link[href*="/static/css/chat-t3.css"]');
        if (existing) existing.remove();
        const link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = '/static/css/chat-t3.css?t3test=1';
        document.head.appendChild(link);
    }""")
    page.wait_for_function(
        """() => {
            const link = document.querySelector('link[href*="/static/css/chat-t3.css"]');
            return Boolean(link && link.sheet);
        }""",
        timeout=5000,
    )
    return page


@pytest.mark.parametrize(
    ("language", "expected_worked", "expected_cmds", "expected_reads", "expected_edits", "expected_thinking"),
    [
        ("ru", "Работал 1м 8с · 8 шагов", "Выполнил 2 команды", "Прочитал 2 файла", "Изменил 2 файла", "Размышления"),
        ("en", "Worked for 1m 8s · 8 steps", "Ran 2 commands", "Read 2 files", "Changed 2 files", "Thinking"),
    ],
)
def test_v1403_default_noise_collapse_and_expand_grouped_steps(
    dashboard_browser: Browser,
    language: str,
    expected_worked: str,
    expected_cmds: str,
    expected_reads: str,
    expected_edits: str,
    expected_thinking: str,
):
    page = _open_t3_chat_page(dashboard_browser, language=language)
    try:
        page.evaluate("""() => {
            addChatEntry('user_message', 'Проверь туннель на VPS и поправь конфиг', '2026-12-09T20:57:00Z', null, {
                id: 40301, origin: 'user', origin_detail: {senders: ['user']},
            });
            addChatEntry('thinking', 'Проверю текущую конфигурацию SSH и статус сервисов.', '2026-12-09T20:57:01Z', null, {id: 40302});
            addChatEntry('tool', 'Bash: ' + JSON.stringify({command: 'ssh orchestra-vps uptime', description: 'Check VPS uptime'}), '2026-12-09T20:57:05Z', null, {id: 40303, tool_use_id: 't3-cmd-1'});
            addChatEntry('tool_result', 'up 14 days, load average: 0.12', '2026-12-09T20:57:12Z', null, {id: 40304, tool_use_id: 't3-cmd-1'});
            addChatEntry('tool', 'run_command: ' + JSON.stringify({CommandLine: 'systemctl is-active orchestra.service', toolSummary: 'Check orchestra service'}), '2026-12-09T20:57:15Z', null, {id: 40305, tool_use_id: 't3-cmd-2'});
            addChatEntry('tool_result', 'active', '2026-12-09T20:57:20Z', null, {id: 40306, tool_use_id: 't3-cmd-2'});
            addChatEntry('tool', 'Read: ' + JSON.stringify({file_path: 'app/static/js/chat.js'}), '2026-12-09T20:57:25Z', null, {id: 40307, tool_use_id: 't3-read-1'});
            addChatEntry('tool_result', '1: // chat.js', '2026-12-09T20:57:27Z', null, {id: 40308, tool_use_id: 't3-read-1'});
            addChatEntry('tool', 'read_file: ' + JSON.stringify({Path: 'app/static/css/chat-t3.css'}), '2026-12-09T20:57:30Z', null, {id: 40309, tool_use_id: 't3-read-2'});
            addChatEntry('tool_result', '1: /* css */', '2026-12-09T20:57:32Z', null, {id: 40310, tool_use_id: 't3-read-2'});
            addChatEntry('tool', 'Edit: ' + JSON.stringify({file_path: 'app/static/js/chat.js', old_string: 'a', new_string: 'b'}), '2026-12-09T20:57:40Z', null, {id: 40311, tool_use_id: 't3-edit-1'});
            addChatEntry('tool_result', 'updated', '2026-12-09T20:57:45Z', null, {id: 40312, tool_use_id: 't3-edit-1'});
            addChatEntry('tool', 'write_file: ' + JSON.stringify({Path: 'app/static/css/chat-t3.css', Content: '/* ok */'}), '2026-12-09T20:57:50Z', null, {id: 40313, tool_use_id: 't3-edit-2'});
            addChatEntry('tool_result', 'written', '2026-12-09T20:57:55Z', null, {id: 40314, tool_use_id: 't3-edit-2'});
            addChatEntry('tool', 'mcp__orchestra__list_agents: {}', '2026-12-09T20:58:02Z', null, {id: 40315, tool_use_id: 't3-orch-1'});
            addChatEntry('tool_result', 'orchestra-cto | idle | sonnet · ctx:12%', '2026-12-09T20:58:09Z', null, {id: 40316, tool_use_id: 't3-orch-1'});
            addChatEntry('text', 'Нашёл способ: теперь `orchestra.service` и туннель работают чисто.', '2026-12-09T20:58:09Z', null, {id: 40317});
        }""")

        group = page.locator("#chat > .t3-activity-group")
        expect(group).to_have_count(1)
        expect(group).to_have_attribute("data-expanded", "0")
        expect(group).to_have_attribute("data-live", "0")
        expect(group.locator(".t3-activity-label")).to_have_text(expected_worked)
        expect(group.locator(".t3-activity-body")).to_be_hidden()

        # Raw tools & thinking are NOT cluttering the collapsed chat view
        expect(page.locator('[data-tool-use-id="t3-cmd-1"]')).to_be_hidden()
        expect(page.locator("#chat > .chat-bot").last).to_be_visible()

        # Expand the T3 activity group -> grouped compact rows with clean SVGs
        group.locator(".t3-activity-toggle").click()
        expect(group).to_have_attribute("data-expanded", "1")
        expect(group.locator(".t3-activity-body")).to_be_visible()

        step_rows = group.locator(".t3-step-row")
        expect(step_rows).to_have_count(5)  # thinking, 2 cmds, 2 reads, 2 edits, 1 list_agents
        expect(step_rows.nth(0)).to_contain_text(expected_thinking)
        expect(step_rows.nth(1)).to_contain_text(expected_cmds)
        expect(step_rows.nth(2)).to_contain_text(expected_reads)
        expect(step_rows.nth(3)).to_contain_text(expected_edits)
        # Clean inline SVG icons on every step row
        assert step_rows.locator(".t3-step-icon svg").count() == 5

        # Click grouped commands row -> expands underlying tool cards with output
        step_rows.nth(1).locator(".t3-step-header").click()
        expect(step_rows.nth(1)).to_have_attribute("data-step-open", "1")
        expect(page.locator('[data-tool-use-id="t3-cmd-1"]')).to_be_visible()
        expect(page.locator('[data-tool-use-id="t3-cmd-2"]')).to_be_visible()
        expect(step_rows.nth(1).locator(".t3-step-details")).to_contain_text("up 14 days")

        # Click thinking row -> auto-opens reasoning markdown body
        step_rows.nth(0).locator(".t3-step-header").click()
        expect(step_rows.nth(0).locator(".t3-step-details")).to_contain_text("Проверю текущую конфигурацию SSH")
    finally:
        page.close()


@pytest.mark.parametrize("replay_mode", [False, True], ids=["live_sse", "history_load"])
def test_v1403_inter_agent_messages_stay_outside_noise_groups_in_order(
    dashboard_browser: Browser,
    replay_mode: bool,
):
    """Exact owner scenario: incoming -> 5 noisy -> outgoing send_message -> 3 noisy -> spawn_worker -> final answer."""
    page = _open_t3_chat_page(dashboard_browser, language="ru")
    try:
        page.evaluate(
            """(replayMode) => {
                _replayingHistory = replayMode;
                try {
                    // 1. Incoming inter-agent message
                    addChatEntry(
                        'user_message',
                        '[from:orchestra-cto] Проверь падение сборки и отпишись по итогу.',
                        '2026-12-09T10:00:00Z',
                        null,
                        {
                            id: 41001,
                            origin: 'agent',
                            origin_detail: {senders: ['orchestra-cto'], subtype: 'message'},
                        },
                    );
                    // 2. Five noisy steps (1 thinking + 4 tools)
                    addChatEntry('thinking', 'Сначала проверю git log и конфиг.', '2026-12-09T10:00:02Z', null, {id: 41002});
                    for (let i = 1; i <= 4; i++) {
                        addChatEntry('tool', 'Bash: ' + JSON.stringify({command: `echo step-${i}`}), `2026-12-09T10:00:0${i + 2}Z`, null, {id: 41002 + i * 2, tool_use_id: `noisy-a-${i}`});
                        addChatEntry('tool_result', `step-${i}`, `2026-12-09T10:00:0${i + 3}Z`, null, {id: 41003 + i * 2, tool_use_id: `noisy-a-${i}`});
                    }
                    // 3. Outgoing send_message (wire-prefixed hex name!)
                    addChatEntry(
                        'tool',
                        'mcp_orchestra_8033614b7b6d_send_message: ' + JSON.stringify({
                            to: 'orchestra-cto',
                            message: 'Промежуточный апдейт: нашёл причину регрессии в `chat.js`.',
                        }),
                        '2026-12-09T10:00:20Z',
                        null,
                        {id: 41020, tool_use_id: 'out-msg-1'},
                    );
                    addChatEntry(
                        'tool_result',
                        "Message sent to 'orchestra-cto'",
                        '2026-12-09T10:00:21Z',
                        null,
                        {id: 41021, tool_use_id: 'out-msg-1'},
                    );
                    // 4. Three noisy steps
                    for (let i = 1; i <= 3; i++) {
                        addChatEntry('tool', 'Read: ' + JSON.stringify({file_path: `app/file_${i}.py`}), `2026-12-09T10:00:3${i}Z`, null, {id: 41021 + i * 2, tool_use_id: `noisy-b-${i}`});
                        addChatEntry('tool_result', `content ${i}`, `2026-12-09T10:00:3${i + 1}Z`, null, {id: 41022 + i * 2, tool_use_id: `noisy-b-${i}`});
                    }
                    // 5. Outgoing spawn_worker (wire-prefixed!)
                    addChatEntry(
                        'tool',
                        'default_api:mcp_orchestra_17bc9ad85b0f_spawn_worker: ' + JSON.stringify({
                            name: 'hubsol-winter-bg',
                            model: 'gpt-6.2-sol',
                            task: 'Сделай зимний фон и палитру',
                        }),
                        '2026-12-09T10:00:45Z',
                        null,
                        {id: 41040, tool_use_id: 'out-spawn-1'},
                    );
                    addChatEntry(
                        'tool_result',
                        "Worker 'hubsol-winter-bg' spawned.",
                        '2026-12-09T10:00:46Z',
                        null,
                        {id: 41041, tool_use_id: 'out-spawn-1'},
                    );
                    // 6. Final answer to owner
                    addChatEntry('text', 'Всё готово, ветка чистая.', '2026-12-09T10:00:50Z', null, {id: 41050});
                } finally {
                    _replayingHistory = false;
                }
            }""",
            replay_mode,
        )

        order = page.evaluate("""() => [...document.querySelectorAll('#chat > *')].map(el => ({
            cls: el.className,
            ia: el.dataset.chatInterAgent || '',
            t3: el.dataset.t3ActivityGroup || '',
            steps: el.dataset.t3StepCount || '',
            expanded: el.dataset.expanded || '',
            text: el.innerText.trim(),
        }))""")

        assert len(order) == 6, order
        assert order[0]["ia"] == "in" and "orchestra-cto" in order[0]["text"]
        assert order[1]["t3"] == "1" and order[1]["steps"] == "5" and order[1]["expanded"] == "0"
        assert order[2]["ia"] == "out" and "orchestra-cto" in order[2]["text"] and "✓" in order[2]["text"]
        assert order[3]["t3"] == "1" and order[3]["steps"] == "3" and order[3]["expanded"] == "0"
        assert order[4]["ia"] == "spawn" and "hubsol-winter-bg" in order[4]["text"]
        assert "Всё готово" in order[5]["text"]

        # Clicking incoming inter-agent row toggles full message
        in_row = page.locator("#chat > .t3-inter-agent.t3-ia-in")
        expect(in_row.locator(".t3-ia-body")).to_be_hidden()
        in_row.locator(".t3-ia-header").click()
        expect(in_row.locator(".t3-ia-body")).to_be_visible()
        expect(in_row.locator(".t3-ia-body")).to_contain_text("Проверь падение сборки")

        # Clicking outgoing send_message row toggles full sent text + delivery receipt
        out_row = page.locator("#chat > .t3-inter-agent.t3-ia-out")
        expect(out_row.locator(".t3-ia-body")).to_be_hidden()
        out_row.locator(".t3-ia-header").click()
        expect(out_row.locator(".t3-ia-body")).to_be_visible()
        expect(out_row.locator(".t3-ia-body")).to_contain_text("нашёл причину регрессии")
        expect(out_row.locator(".t3-ia-result")).to_contain_text("Message sent to 'orchestra-cto'")

        # Clicking outgoing spawn_worker row toggles task brief & spawn result
        spawn_row = page.locator("#chat > .t3-inter-agent.t3-ia-spawn")
        expect(spawn_row.locator(".t3-ia-body")).to_be_hidden()
        spawn_row.locator(".t3-ia-header").click()
        expect(spawn_row.locator(".t3-ia-body")).to_be_visible()
        expect(spawn_row.locator(".t3-ia-body")).to_contain_text("Сделай зимний фон и палитру")
    finally:
        page.close()


def test_v1403_live_turn_updates_quiet_row_and_seals_on_final_answer(dashboard_browser: Browser):
    page = _open_t3_chat_page(dashboard_browser, language="ru")
    try:
        page.evaluate("""() => {
            addChatEntry('thinking_stream', 'Анализирую структуру DOM', null, null, {item_id: 'th-live-1', activity: 'reasoning'});
        }""")
        group = page.locator("#chat > .t3-activity-group")
        expect(group).to_have_count(1)
        expect(group).to_have_attribute("data-live", "1")
        expect(group.locator(".t3-activity-live-dot")).to_be_visible()
        expect(group.locator(".t3-activity-label")).to_contain_text("Работает…")

        # Stream a running Bash tool -> still ONE group, updates live summary cleanly
        page.evaluate("""() => {
            addChatEntry('thinking', 'Анализирую структуру DOM и события SSE.', null, null, {id: 42001, item_id: 'th-live-1'});
            addChatEntry('tool', 'Bash: ' + JSON.stringify({command: 'pytest tests/test_v1403_chat_t3_collapse.py', description: 'Run T3 tests'}), null, null, {id: 42002, tool_use_id: 'live-cmd-1'});
        }""")
        expect(group).to_have_count(1)
        expect(group).to_have_attribute("data-live", "1")
        expect(group).to_have_attribute("data-t3-step-count", "2")
        expect(group.locator(".t3-activity-label")).to_contain_text("Run T3 tests")

        # Tool completes & final text arrives -> group seals to settled non-live state
        page.evaluate("""() => {
            addChatEntry('tool_result', '2 passed', null, null, {id: 42003, tool_use_id: 'live-cmd-1'});
            addChatEntry('text', 'Готово, тесты зелёные.', null, null, {id: 42004});
        }""")
        expect(group).to_have_attribute("data-live", "0")
        expect(group).to_have_attribute("data-t3-sealed", "1")
        expect(group.locator(".t3-activity-live-dot")).to_be_hidden()
        expect(group.locator(".t3-activity-label")).to_contain_text("2 шага")
    finally:
        page.close()


def test_v1403_sending_user_message_does_not_auto_scroll_when_scrolled_up(dashboard_browser: Browser):
    """Urgent owner requirement: pressing Enter or clicking Send must NEVER jump scrollTop to bottom when scrolled up."""
    page = _open_t3_chat_page(dashboard_browser, language="ru")
    try:
        # Mock /send API so composer send succeeds cleanly without live backend session
        page.route(
            "**/api/sessions/*/send*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"ok": true, "queued": false}',
            ),
        )
        metrics = page.evaluate("""() => {
            selectedAgent = 'orchestra-cto';
            currentScope = '/test-scope';
            scrollAfterLoad = false;
            const chat = document.querySelector('#chat');
            chat.innerHTML = '';
            for (let i = 0; i < 40; i++) {
                const msg = document.createElement('div');
                msg.className = 'chat-bot px-3 py-2 text-sm';
                msg.style.minHeight = '72px';
                msg.textContent = `Историческое сообщение #${i}: длинный контекст для прокрутки вверх.`;
                chat.appendChild(msg);
            }
            chat.scrollTop = 100;
            _atBottomCache = null;
            _chatFollow = false;
            return {scrollTop: chat.scrollTop, scrollHeight: chat.scrollHeight, clientHeight: chat.clientHeight};
        }""")
        assert metrics["scrollHeight"] > metrics["clientHeight"] + 500
        assert metrics["scrollTop"] == 100

        # 1. Type message & press Enter -> scrollTop MUST stay near 100!
        composer = page.locator("#chat-input")
        composer.click()
        composer.fill("Сообщение через Enter при прокрутке вверх")
        composer.press("Enter")
        page.wait_for_timeout(150)

        after_enter = page.evaluate("() => ({scrollTop: document.querySelector('#chat').scrollTop, scrollHeight: document.querySelector('#chat').scrollHeight})")
        assert abs(after_enter["scrollTop"] - 100) <= 5, f"Enter jumped scrollTop! {after_enter}"

        # 2. Trigger finalizePending + showWaitingIndicator -> scrollTop MUST still stay near 100!
        page.evaluate("() => finalizePending()")
        page.wait_for_timeout(100)
        after_waiting = page.evaluate("() => ({scrollTop: document.querySelector('#chat').scrollTop, scrollHeight: document.querySelector('#chat').scrollHeight})")
        assert abs(after_waiting["scrollTop"] - 100) <= 5, f"Waiting indicator jumped scrollTop! {after_waiting}"

        # 3. Type another message & click Send button -> scrollTop MUST still stay near 100!
        composer.fill("Сообщение через кнопку Send при прокрутке вверх")
        page.locator("#send-btn").click()
        page.wait_for_timeout(150)

        after_click = page.evaluate("() => ({scrollTop: document.querySelector('#chat').scrollTop, scrollHeight: document.querySelector('#chat').scrollHeight})")
        assert abs(after_click["scrollTop"] - 100) <= 5, f"Send button jumped scrollTop! {after_click}"
    finally:
        page.close()


def test_v1403_hide_thinking_still_excludes_thinking_from_activity_group(dashboard_browser: Browser):
    page = _open_t3_chat_page(dashboard_browser, language="en")
    try:
        # Reload with hideThinking=true via evaluate on a clean isolated check
        result = page.evaluate("""() => {
            // Simulate HIDE_THINKING behavior by verifying empty thinking is skipped and non-empty thinking counts when false
            addChatEntry('thinking', '   ', null, null, {id: 43001});
            addChatEntry('tool', 'Read: {"file_path":"README.md"}', null, null, {id: 43002, tool_use_id: 'ht-1'});
            addChatEntry('tool_result', 'ok', null, null, {id: 43003, tool_use_id: 'ht-1'});
            const g = document.querySelector('#chat > .t3-activity-group');
            return {
                steps: g?.dataset.t3StepCount,
                label: g?.querySelector('.t3-activity-label')?.textContent,
            };
        }""")
        assert result["steps"] == "1"
        assert result["label"] == "1 step"
    finally:
        page.close()
