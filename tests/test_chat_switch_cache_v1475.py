"""Chromium contracts for warm chat frames and full-body history projections."""

import json
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect

from tests.test_auto_backfill_empty_chat_v1471 import (
    _make_conversation_rows,
    _make_tool_tail_rows,
    _open_v1471_harness,
    _wait_snapshot_ready,
)
from tests.test_frontend import dashboard_browser

pytestmark = pytest.mark.browser
SCOPE = "/proj/warm"
PREFIX = "начало " + "a " * 8185
PREFIX += "x" * (16383 - len(PREFIX.encode()))
FULL = PREFIX + "😀" + " text" * 9000
FULL += "x" * (60 * 1024 - len(FULL.encode()) - 10) + " ENDMARKER"


def _row(log_id, acp=False):
    row = dict(id=log_id, session_id="sid-a", type="text", ts="2026-12-12T12:15:00Z", content=FULL)
    if acp:
        row["event_id"] = "acp:s:t:3"
    return row


def _cap(row):
    return dict(row, content=row["content"].encode()[:16384].decode(errors="ignore"), trunc=len(row["content"].encode()))


@pytest.fixture
def warm(dashboard_browser):
    opened = []

    def open_page(rows):
        agents = [dict(id="sid-" + name, name=name, scope=SCOPE, status="idle", model="hub-astra",
                       role="orchestrator" if name == "a" else "worker", is_orchestrator=name == "a")
                  for name in "abcdefghijk"]
        logs = {(SCOPE, agent["name"]): _make_conversation_rows(agent["id"], 10, 4) for agent in agents}
        logs[SCOPE, "a"] = rows
        controls = {"status": 200, "requests": [], "logs": logs, "detail": []}

        def respond(route, record, paginate):
            name = record["agent"]
            tag = '"' + name + '"'
            conditional = route.request.headers.get("if-none-match")
            controls["requests"].append((name, conditional))
            status = controls["status"] if name == "a" else 200
            data = paginate(SCOPE, name, parse_qs(record["query"])) if status == 200 else []
            route.fulfill(status=status, headers={"ETag": tag, "Content-Type": "application/json"},
                          body=json.dumps(data) if status != 304 else "")
            return True

        page, state, _, errors = _open_v1471_harness(
            dashboard_browser, lang="en", orchestrators=agents[:1], sessions_by_scope={SCOPE: agents},
            logs_by_key=logs, custom_logs_handler=respond,
        )
        opened.append((state["context"], errors))
        _wait_snapshot_ready(page, "a")
        page.evaluate("""() => {
            window.oldPanel = $('#chat');
            window.oldRow = oldPanel.querySelector('[data-chat-log-id]');
            const render = renderRichMarkdown, load = _renderChatLoadState;
            window.oldParses = window.loaders = 0;
            renderRichMarkdown = text => {
                if (text.includes('начало')) oldParses++;
                return render(text);
            };
            _renderChatLoadState = (...args) => { if (selectedAgent === 'a') loaders++; return load(...args); };
            window.liveSources = () => __sseSources.filter(source => !source._closed).map(source => source.url);
            window.back = () => {
                window.returning = selectAgent('a');
                return [$('#chat') === oldPanel, $('#chat').inert, $('#chat').getAttribute('aria-busy'),
                    !!$('#chat').querySelector('.chat-load-state'), liveSources().length];
            };
        }""")
        page.on("request", lambda request: controls["detail"].append(request.url) if "/api/logs/" in request.url else None)
        return page, controls

    yield open_page
    for context, errors in opened:
        context.close()
        assert not errors


@pytest.mark.parametrize("acp", [False, True])
def test_atomic_expand_retry_and_copy(warm, acp):
    full = _row(101, acp)
    page, controls = warm([_cap(full)])
    button = page.locator("#chat .trunc-load")
    expect(button).to_be_visible()
    page.evaluate("""() => {
        window.stamp = oldRow.querySelector('.chat-time');
        Object.defineProperty(navigator, 'clipboard', {value: {writeText: text => window.copied = text}});
    }""")
    page.route("**/api/logs/101", lambda route: route.fulfill(status=500, body="fail"))
    button.click()
    expect(button).to_contain_text("try again")
    expect(button).to_be_enabled()
    expect(page.locator("#chat")).to_contain_text("начало")
    page.route("**/api/logs/101", lambda route: route.fulfill(json=full))
    page.evaluate("() => { const btn = oldRow.querySelector('.trunc-load'); btn.click(); btn.click(); }")
    expect(button).to_have_count(0)
    assert page.evaluate("""() => {
        oldRow.querySelector('.copy-btn').click();
        return oldRow === $('#chat [data-chat-log-id="101"]') && oldRow.contains(stamp)
            && oldRow.textContent.includes('ENDMARKER') && _renderedLogIds.has(101)
            && (!oldRow.dataset.segmentId || _acpSegments.get(oldRow.dataset.segmentId).content === copied);
    }""")
    assert page.evaluate("copied") == full["content"]
    assert len(controls["detail"]) == 2
    page.evaluate("() => selectAgent('b')")
    page.evaluate("() => selectAgent('c')")
    page.evaluate("() => selectAgent('a')")
    expect(page.locator("#chat")).to_contain_text("ENDMARKER")
    assert page.evaluate("!JSON.stringify(ChatOfflineSnapshot.readStore()).includes('ENDMARKER')")
    assert len(controls["detail"]) == 2


def test_aborted_detail_never_updates_parked_frame(warm):
    full = _row(101)
    page, _ = warm([_cap(full)])
    page.evaluate("""() => {
        const originalApi = api;
        api = (path, opts) => path === '/api/logs/101'
            ? new Promise(resolve => { window.release = resolve; window.detailSignal = opts.signal; })
            : originalApi(path, opts);
        oldRow.querySelector('.trunc-load').click();
    }""")
    page.evaluate("() => selectAgent('b')")
    page.evaluate("row => release(row)", full)
    assert page.evaluate("detailSignal.aborted && !oldRow.textContent.includes('ENDMARKER')")
    page.evaluate("() => selectAgent('a')")
    expect(page.locator("#chat .trunc-load")).to_be_enabled()
    assert page.evaluate("$('#chat') === oldPanel && !oldPanel._snapshot.fullById.size")


def test_live_full_to_capped_200_then_304_without_reparse(warm):
    rows = _make_conversation_rows("sid-a", 101, 4)
    page, controls = warm(rows)
    page.evaluate("row => __emitSse(row)", _row(110))
    page.evaluate("""() => {
        window.liveRow = $('#chat [data-chat-log-id="110"]');
        oldParses = 0;
    }""")
    rows.append(_cap(_row(110)))
    for status in (200, 304):
        controls["status"] = status
        padding = page.evaluate("getComputedStyle(oldPanel).paddingRight")
        page.evaluate("() => selectAgent('b')")
        assert page.evaluate("getComputedStyle(oldPanel).paddingRight") == padding
        assert page.evaluate("""() => oldPanel.isConnected && oldPanel.inert && !oldPanel.id
            && oldPanel.getAttribute('aria-hidden') === 'true' && getComputedStyle(oldPanel).opacity === '0'
            && getComputedStyle(oldPanel).pointerEvents === 'none' && oldPanel.clientHeight > 0""")
        assert page.evaluate("back()") == [True, True, "true", False, 0]
        assert page.evaluate("""liveRow === $('#chat [data-chat-log-id="110"]') && liveRow.textContent.includes('ENDMARKER')""")
        page.evaluate("returning")
        assert controls["requests"][-1] == ("a", '"a"')
        assert page.evaluate("""() => liveRow === $('#chat [data-chat-log-id="110"]')
            && oldPanel._snapshot.wireTail.at(-1).trunc === 61440 && !oldPanel.inert
            && oldParses === 0 && loaders === 0 && liveSources().length === 1
            && liveSources()[0].endsWith('after_id=110')""")
    assert not controls["detail"]


@pytest.mark.parametrize("status", [200, 304])
def test_reader_scroll_and_preview_isolation(warm, status):
    rows = _make_conversation_rows("sid-a", 101, 40, paragraphs=3)
    page, controls = warm(rows)
    page.evaluate("""() => {
        oldPanel.dispatchEvent(new WheelEvent('wheel'));
        oldPanel.scrollTop = 320;
        oldPanel.dispatchEvent(new Event('scroll'));
    }""")
    page.evaluate("() => selectAgent('b')")
    controls["status"] = status
    if status == 200:
        rows.extend(_make_conversation_rows("sid-a", 151, 3))
    assert page.evaluate("""() => {
        const original = _saveChatReadReceipt;
        window.captures = 0;
        _saveChatReadReceipt = (...args) => { if ($('#chat').inert) captures++; original(...args); };
        const state = back();
        _captureChatReadFrontier();
        return state;
    }""") == [True, True, "true", False, 0]
    page.evaluate("returning")
    _wait_snapshot_ready(page, "a")
    assert page.evaluate("""() => [oldPanel.scrollTop, oldPanel.contains(oldRow), captures, loaders,
        oldPanel.querySelectorAll('[data-chat-log-id]').length, liveSources().length]""") == [320, True, 0, 0, len(rows), 1]
    assert page.evaluate("liveSources()[0]").endswith(f"after_id={rows[-1]['id']}")


@pytest.mark.parametrize("fault", [401, 403, 404, "session", "regress", "edit", "empty", "gap"])
def test_untrusted_or_discontinuous_history_never_promotes(warm, fault):
    rows = _make_conversation_rows("sid-a", 101, 4)
    page, controls = warm(rows)
    page.evaluate("() => selectAgent('b')")
    if isinstance(fault, int):
        controls["status"] = fault
    elif fault == "session":
        rows[:] = _make_conversation_rows("replacement", 101, 4, prefix="replacement")
    elif fault == "regress":
        rows.pop()
    elif fault == "edit":
        rows[-1]["content"] = "edited"
    elif fault == "empty":
        rows.clear()
    else:
        rows[:] = _make_conversation_rows("sid-a", 501, 100)
    page.evaluate("() => selectAgent('a')")
    assert page.evaluate("!oldRow.isConnected && !$('#chat').inert")
    if isinstance(fault, int):
        assert page.evaluate("!liveSources().length && !_lookupChatSnapshot(currentScope, 'a') && !ChatOfflineSnapshot.load(currentScope, 'a')")
        expect(page.locator('#chat .chat-load-state')).to_be_visible()
        if fault == 401:
            assert page.evaluate("!_parkedChat && !_chatCacheBytes && !_chatHistorySnapshots.size")
    else:
        assert page.evaluate("chatLogs.a.lastId") == (rows[-1]["id"] if rows else 0)
        if rows:
            expect(page.locator("#chat")).to_contain_text(rows[-1]["content"])


def test_logout_aborts_unconfirmed_preview_and_rejects_late_history(warm):
    page, _ = warm([_row(101)])
    page.evaluate("() => selectAgent('b')")
    assert page.evaluate("""async row => {
        const epoch = _chatAuthEpoch;
        const originalApi = api;
        let release;
        api = (path, opts) => path.includes('/a/logs?')
            ? new Promise(resolve => { release = resolve; }) : originalApi(path, opts);
        back();
        const signal = _chatLoadController.signal;
        const logout = $('#logout-btn');
        logout.onclick = null;
        logout.click();
        release([row]);
        await returning;
        return signal.aborted && _chatAuthEpoch === epoch + 1 && !_parkedChat && !oldRow.isConnected
            && !_chatCacheBytes && !_chatHistorySnapshots.size && !liveSources().length
            && !Object.keys(ChatOfflineSnapshot.readStore()).length && !$('#chat').inert;
    }""", _row(101))


def test_tool_backfill_bounded_slots_eviction_and_logout(warm):
    rows = _make_conversation_rows("sid-a", 1, 4) + _make_tool_tail_rows("sid-a", 5, 160)
    page, controls = warm(rows)
    assert controls["requests"].count(("a", None)) == 2
    page.evaluate("() => selectAgent('b')")
    page.evaluate("() => selectAgent('a')")
    assert len([name for name, _ in controls["requests"] if name == "a"]) == 3
    assert page.evaluate("$('#chat') === oldPanel && oldPanel.contains(oldRow)")
    assert page.evaluate("""async () => {
        for (const name of 'babababababcdefghijk') {
            await selectAgent(name);
            if (liveSources().length !== 1 || document.querySelectorAll('#chat').length !== 1
                || document.querySelectorAll('.chat-scroller').length > 2 || _chatHistorySnapshots.size > 8
                || _chatCacheBytes > 8388608 || _parkedChat?.chat.querySelector('[id]')
                || !_parkedChat?.chat._positionController.signal.aborted) return false;
        }
        const evicted = !_lookupChatSnapshot(currentScope, 'a') && !oldPanel.isConnected;
        _parkedChat.entry.inactiveAt -= 300001;
        _expireChatSnapshots();
        if (_parkedChat) return false;
        _resetChatAuth();
        return evicted && !_chatCacheBytes && !_chatHistorySnapshots.size && !liveSources().length;
    }""")


def test_stalled_preview_queue_echo_and_late_validation(warm):
    rows = _make_conversation_rows("sid-a", 101, 4)
    page, _ = warm(rows)
    page.evaluate("""() => {
        window.queued = _enqueuePendingSend({scope: currentScope, agent: 'a', text: 'still queued'});
        queued.sent = true;
        queued.finalMessage = queued.text;
    }""")
    page.evaluate("() => selectAgent('b')")
    rows.append(dict(rows[0], id=105, content="still queued"))
    page.evaluate("""() => {
        // Leaving the confirmed chat records its seen frontier. The stalled
        // preview must preserve the state recorded after that transition.
        window.initialSeen = JSON.stringify(_loadSeenActivity());
        const originalApi = api;
        api = (path, opts) => {
            if (!path.includes('/a/logs?')) return originalApi(path, opts);
            api = originalApi;
            return new Promise(resolve => { window.release = resolve; });
        };
        back();
    }""")
    page.wait_for_timeout(610)
    preview = page.evaluate("""() => ({
        retained: oldPanel.contains(oldRow), inert: oldPanel.inert,
        offline: Boolean(oldPanel.dataset.offlineSnapshot),
        seenUnchanged: initialSeen === JSON.stringify(_loadSeenActivity()),
        sources: liveSources().length,
        queued: Boolean(oldPanel.querySelector('.chat-pending-queued')),
    })""")
    assert preview == {
        "retained": True, "inert": True, "offline": False, "seenUnchanged": True,
        "sources": 0, "queued": False,
    }
    page.evaluate("() => selectAgent('b')")
    page.evaluate("() => selectAgent('a')")
    page.evaluate("() => { release([]); return returning; }")
    assert page.evaluate("""() => queued.reconciled && !_pendingSendQueue.length && chatLogs.a.lastId === 105
        && liveSources().length === 1 && !$('#chat .chat-pending-queued')""")
    expect(page.locator('#chat [data-chat-log-id="105"]')).to_contain_text("still queued")


def test_revalidation_failure_keeps_inert_full_preview_then_recovers(warm):
    page, controls = warm([_row(101)])
    page.evaluate("() => selectAgent('b')")
    controls["status"] = 500
    page.evaluate("() => selectAgent('a')")
    assert page.evaluate("""oldPanel.inert && oldPanel.contains(oldRow) && oldRow.textContent.includes('ENDMARKER')
        && !liveSources().length && !oldParses && !loaders""")
    controls["status"] = 304
    page.evaluate("() => _showChatFor('a', currentScope, {preserveExisting:true})")
    assert page.evaluate("!oldPanel.inert && oldPanel.contains(oldRow) && !oldParses && liveSources().length === 1")


def test_unknown_identity_or_live_partial_or_oversize_never_parks(warm):
    page, _ = warm([_row(101)])
    assert page.evaluate("""async () => {
        for (const fault of ['oversize', 'partial', 'approval', 'unknown']) {
            const panel = $('#chat');
            if (fault === 'oversize') panel.insertAdjacentHTML('beforeend', '<i></i>'.repeat(16001));
            if (fault === 'partial') __emitSse({type:'stream', content:'partial', item_id:'acp:s:t:5'});
            if (fault === 'approval') panel.insertAdjacentHTML('beforeend', '<div class="native-request-card"></div>');
            if (fault === 'unknown') delete _sessionIds[_chatPositionKey()];
            await selectAgent('b');
            if (_parkedChat?.entry.agent === 'a') return false;
            await selectAgent('a');
        }
        return true;
    }""")


def test_utf8_identity_guards_and_ram_limits(warm):
    page, _ = warm([_row(101)])
    assert page.evaluate("""row => {
        const entry = oldPanel._snapshot;
        const matches = data => _chatProjection(entry, data).content.endsWith('ENDMARKER');
        if (!matches(row) || [ {id: 102}, {type: 'thinking'}, {session_id:'other'}, {trunc: 65536},
                {content: 'x'+row.content.slice(1)}, {content:row.content.slice(0,-5)} ]
            .some(change => matches({...row,...change}))) return false;
        for (let index = 0; index < 12; ++index) {
            const name = 'mem-'+index;
            const data = [{id:1,session_id:name,type:'text',content:'ю'.repeat(360000)}];
            _commitChatSnapshot('/mem', name, data, {wireTail:data,etag:name,hasMore:false});
            const sum = [..._chatHistorySnapshots.values()].reduce((sum,item) => sum+item.bytes,0);
            if (sum !== _chatCacheBytes || sum > 8388608 || _chatHistorySnapshots.size > 8) return false;
        }
        const tooBig = [{id:1,session_id:'huge',type:'text',content:'ю'.repeat(1100000)}];
        return !_commitChatSnapshot('/mem','huge',tooBig,{wireTail:tooBig,etag:'huge'})
            && !_lookupChatSnapshot('/mem','mem-0') && _lookupChatSnapshot('/mem','mem-11').bytes <= 2097152;
    }""", _cap(_row(101)))
