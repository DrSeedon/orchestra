"""Browser coverage for independent panel failures and primary data recovery."""

from tests.test_frontend import _goto_dashboard, dashboard_browser  # noqa: F401
from tests.test_ui_perf_and_p16 import _build_heavy_logs, _install_switch_routes


def test_secondary_failures_preserve_live_chat_and_stats(dashboard_browser):
    page = dashboard_browser.new_page()
    try:
        rows = _build_heavy_logs("sess-a", turns=1)
        _install_switch_routes(page, logs_a=rows, logs_b=rows)
        _goto_dashboard(page, language="en")
        page.wait_for_function("() => _chatSnapshotReady && $('#stats-line').textContent.includes('2 active')")
        result = page.evaluate("""async () => {
            for (const timer of _pollTimers.values()) clearTimeout(timer);
            _pollTimers.clear();
            Connection.resetForTest();
            const before = _chatLoadGeneration;
            const real = window.fetch, calls = {};
            window.fetch = (url, opts) => {
                if (!['/api/models', '/api/projects', '/api/usage'].includes(url)) return real(url, opts);
                const key = (opts.method || 'GET') + url;
                calls[key] = (calls[key] || 0) + 1;
                return Promise.reject(new DOMException('timeout', 'TimeoutError'));
            };
            for (let i=0; i<3; i++) await Connection.heartbeat();
            const heartbeat = Connection.state.phase;
            await Promise.allSettled(['/api/models','/api/projects','/api/usage'].map(url => api(url)));
            Connection.stale('usage', Date.now());
            const phase = Connection.state.phase;
            await refreshSessions({force: true});
            return {heartbeat, phase, calls, after: Connection.state.phase,
                sameChat: before === _chatLoadGeneration && !$('#chat').dataset.offlineSnapshot,
                stats: $('#stats-line').textContent, hidden: $('#connection-banner').classList.contains('hidden')};
        }""")
        assert result["heartbeat"] == result["phase"] == result["after"] == "online", result
        assert result["hidden"] and result["sameChat"] and "2 active" in result["stats"]
        for url in ("/api/models", "/api/projects", "/api/usage"):
            assert 2 <= result["calls"]["GET" + url] <= 3

        # A late chart response must not erase a real stream failure.
        assert page.evaluate("""() => {
            Connection.resetForTest();
            const stream = '/api/sessions/demo/stream';
            Connection.fail(stream, new TypeError('down'));
            Connection.ok('/api/usage/history?hours=1');
            const pending = Connection.state.failures.has(stream);
            Connection.ok(stream);
            return pending && !Connection.state.failures.size && Connection.state.phase === 'online';
        }""")
        assert page.evaluate("""() => {
            renderRestartPendingBanner({pending:true, state:'soft_drain', remaining_s:30});
            const reply = new Response('{}', {headers:{'X-Orchestra-Restarting':'0'}});
            Connection.observe(reply, '/api/sessions?scope=current');
            return window._hasActiveRestartPendingBanner();
        }""")
    finally:
        page.close()


def test_wake_and_reconnected_stream_replace_stale_zero(dashboard_browser):
    page = dashboard_browser.new_page()
    try:
        page.add_init_script("""window.EventSource = class {
            constructor(url) { this.url = url; }
            close() {}
        }""")
        rows = _build_heavy_logs("sess-a", turns=1)
        _install_switch_routes(page, logs_a=rows, logs_b=rows)
        _goto_dashboard(page, language="en")
        page.wait_for_function("() => _chatSnapshotReady && !refreshInProgress && $('#stats-line').textContent.includes('2 active')")
        page.evaluate("""() => {
            window.staleStats = () => {
                for (const timer of _pollTimers.values()) clearTimeout(timer);
                _pollTimers.clear();
                Connection.resetForTest();
                _renderSessionsAndStats(currentSessions, {active:0, total_sessions:135, total_cost_usd:0});
                Connection.stale('sessions', Date.now() - 60000);
                Connection.stale('usage', Date.now() - 60000);
                return $('#stats-line').textContent;
            };
        }""")
        for event in ("visibilitychange", "online", "stream"):
            assert "0 active" in page.evaluate("staleStats()")
            page.evaluate("""event => {
                if (event === 'stream') {
                    eventSource.onerror();
                    connectSSE();
                    eventSource.onopen();
                } else {
                    // Simulate a pre-sleep poll that has not settled yet.
                    refreshInProgress = true;
                    (event === 'online' ? window : document).dispatchEvent(new Event(event));
                }
            }""", event)
            page.wait_for_function("""() => !refreshInProgress && Connection.state.phase === 'online'
                && $('#stats-line').textContent.includes('2 active')
                && $('#connection-banner').classList.contains('hidden')""", timeout=2500)

        # A browser can wake with an offline fallback already mounted and
        # a suspended history request still holding the old controller.
        page.evaluate("""() => {
            _closeEventSource();
            _chatLoading = true;
            _chatSnapshotReady = false;
            $('#chat').dataset.offlineSnapshot = '1';
            _showChatOfflineBanner(true);
            window.dispatchEvent(new Event('online'));
        }""")
        page.wait_for_function("""() => _chatSnapshotReady && !!eventSource
            && !$('#chat').dataset.offlineSnapshot
            && $('#chat-offline-banner').classList.contains('hidden')""", timeout=5000)
    finally:
        page.close()
