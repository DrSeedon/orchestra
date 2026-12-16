"""Real dashboard refresh, DOM, SSE and dwell timers. Only synthetic browser responses."""
import pytest

import tests.test_frontend as tf
from tests.test_frontend import dashboard_browser  # noqa: F401
from tests.test_tg_read_ack_frontend import (
    BETA, _click_scope, _expected, _jump, _pending, _ready, _row, open_reader,  # noqa: F401
)

pytestmark = pytest.mark.browser


def test_inbox_white_tab_scope_and_dwell_no_echo_then_new_local_ack(open_reader):
    page, (_, calls, _, _, _, csrf) = open_reader()
    _jump(page)
    _pending(page, 12)
    page.evaluate("""() => {
        _saveSeenActivity({'/example/beta': {lastLogId: 16, lastAssistantLogId: 16}});
        _unreadTabs.add('/unrelated');
        window.renderInbox = (latest, remote, id = 'beta') => {
            _renderOrchestrators(orchData.map(o => o.name === 'alpha'
                ? {...o, last_assistant_log_id: 12, tg_read_log_id: 12}
                : {...o, id, last_assistant_log_id: latest, tg_read_log_id: remote, any_running: true}));
        };
        renderInbox(20, 19);
    }""")
    tab = page.locator('#orch-tabs .orch-tab[data-orch-name="beta"]')
    assert tab.get_attribute("data-unread") == "1"
    assert tab.locator(".tab-dot").get_attribute("data-status") == "ready"
    assert page.evaluate("_tgReadPending === null")
    for args in ("20, 0", "20, true", "19, 19", "20, 20, 'retired'"):
        page.evaluate(f"renderInbox({args})")
        assert tab.get_attribute("data-unread") == "1"
    page.evaluate("renderInbox(20, 19)")
    anchors = page.evaluate("_chatReadReceipts()")
    page.evaluate("renderInbox(20, 20)")
    assert page.evaluate("_chatReadReceipts()") == anchors
    assert tab.get_attribute("data-unread") == "0"
    assert tab.locator(".tab-dot").get_attribute("data-status") == "running"
    assert page.evaluate("_unreadTabs.has('/unrelated')")
    assert page.evaluate("_loadSeenActivity()['/example/beta'].lastLogId") == 20
    assert page.evaluate("_loadSeenActivity()['/example/beta'].lastAssistantLogId") == 20
    page.evaluate("renderInbox(20, 20); _updateTgReadAck()")
    page.wait_for_timeout(2100)
    _click_scope(page, "beta")
    _ready(page, "beta")
    _jump(page)
    page.wait_for_timeout(2100)
    assert not calls and not csrf
    with page.expect_response("**/api/sessions/beta/read-ack", timeout=8000):
        page.evaluate("row => emitRow(row)", _row("beta", 21))
        _jump(page)
    assert calls == [_expected("beta", BETA, 21)]


def test_both_list_paths_signal_only_active_visible_owner(open_reader):
    page, (_, calls, *_) = open_reader(enabled=False)
    headers = []
    agents = page.evaluate("orchData")

    def get_list(route):
        headers.append(route.request.headers.get("x-dashboard-active"))
        route.fulfill(json=agents)

    def enable_poll(route):
        response = route.fetch()
        html = response.text().replace("<head>", '<head><meta name="tg-read-poll" content="enabled">', 1)
        route.fulfill(response=response, body=html)

    page.route("**/api/orchestrators", get_list)
    page.evaluate("_loadOrchestratorsNow()")
    assert headers == [None]
    page.route(tf._DASHBOARD_ORIGIN + "/", enable_poll)
    page.reload(wait_until="domcontentloaded")
    _ready(page, "alpha")
    assert headers[-1] == "1"
    page.evaluate("setTestVisibility('hidden'); _loadOrchestratorsNow()")
    assert headers[-1] is None
    page.evaluate("setTestFocus(false); setTestVisibility('visible'); _loadOrchestratorsNow()")
    assert headers[-1] is None
    page.evaluate("setTestFocus(true); _orchFreshAt = 0; refreshSessions({force: true})")
    assert headers[-1] == "1"
    assert not calls
