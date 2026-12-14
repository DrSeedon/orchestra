"""Fresh first-frame history and full detail delivery on agent switches."""
import gzip
import json
import threading
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from app import db
from app.routes import sessions
from tests.test_frontend import _open_tool_correlation_page, dashboard_browser  # noqa: F401


def _rows(name, role="worker"):
    args = {"file_path": "src/answer.py", "new_string": "new body " * 150}
    data = [
        ("user_message", "question", None, None, None),
        ("tool", "Edit: " + json.dumps(args), "edit1", "Edit", args),
        ("tool_result", "edit output " * 180 + "END", "edit1", "Edit", None),
        ("thinking", "thought " * 150, None, None, None),
        ("tool", "Read: {}", "read1", "Read", None),
        ("tool_result", '{"type":"image","data":"' + "A" * 800 + '"}', "read1", "Read", None),
        ("tool", 'mcp__orchestra__send_message: {"to":"peer","message":"hi"}', "msg", None, None),
        ("tool_result", "delivered " * 180, "msg", None, None),
        ("tool", 'mcp__orchestra__spawn_worker: {"name":"peer","task":"check"}', "spawn", None, None),
        ("tool_result", "started " * 180, "spawn", None, None),
        ("tool_result", "orphan " * 180, "unknown", None, None),
        ("status", 'EVENT_RAW {"id":12}', None, None, None),
        ("error", "error " * 400, None, None, None),
        ("text", "reply " * 400, None, None, None),
    ]
    with db._conn() as conn:
        conn.execute("""INSERT INTO sessions(id,name,cwd,scope,model,created_at,role,is_orchestrator)
                        VALUES (?,?,'/test','/test','gpt-6.2-sol','2026-12-10',?,?)""",
                     (name, name, role, role != 'worker'))
        conn.executemany("""INSERT INTO logs(session_id,type,content,tool_use_id,tool_name,tool_raw_input_json,ts)
                          VALUES (?,?,?,?,?,?,'2026-12-10T12:00:00Z')""",
                         ((name, kind, content, call, tool, json.dumps(raw) if raw else None)
                          for kind, content, call, tool, raw in data))


@pytest.mark.parametrize(("name", "role"), [
    ("cog-second-brain-orchestrator", "orchestrator"), ("katya-work-orchestrator", "orchestrator"),
    ("studio-alpha-orchestrator", "orchestrator"), ("nested-orchestrator", "sub-orchestrator"),
    ("heavy-worker", "worker"),
])
def test_snapshot_revalidation_and_full_detail_across_agents(name, role):
    db.init_db()
    _rows(name, role)
    app = FastAPI()
    app.include_router(sessions.router)
    with TestClient(app) as client:
        url = f"/api/sessions/{name}/logs?scope=/test&before_id=100000&limit=100&cap=16384"
        original = client.get(url).json()
        response = client.get(url + "&compact_tools=1")
        compact = response.json()
        assert len(compact) == len(original) == 14
        assert [row["id"] for row in compact] == [row["id"] for row in original]
        assert [row["id"] for row in compact if row.get("history_deferred")] == [2, 3, 4]
        assert "src/answer.py" in compact[1]["content"] and "new body" not in compact[1]["content"]
        assert len(compact[2]["content"]) == 128 and "END" not in compact[2]["content"]
        assert compact[3]["content"] == original[3]["content"][:256]
        assert compact[4:] == original[4:]
        assert compact[-3]["status_hidden"] is True
        assert "new body" in original[1]["content"] and original[2]["content"].endswith("END")
        for idx in (1, 2, 3):
            assert client.get(f"/api/logs/{compact[idx]['id']}").json() == original[idx]
        assert response.headers["cache-control"] == "no-store"
        conditional = {"If-None-Match": response.headers["etag"]}
        validated = client.get(url + "&compact_tools=1", headers=conditional)
        assert validated.status_code == 304 and validated.content == b""
        assert client.get(url, headers=conditional).status_code == 200
        assert client.get(url + "&compact_tools=1", headers={
            **conditional, "Accept-Encoding": "identity",
        }).status_code == 304
        forward = f"/api/sessions/{name}/logs?scope=/test&after_id=1&limit=2&compact_tools=1"
        assert client.get(forward).json() == original[1:3]
        with db._conn() as conn:
            conn.execute("INSERT INTO logs(session_id,type,content,ts) VALUES (?,'text','fresh','2026-12-11')",
                         (name,))
        changed = client.get(url + "&compact_tools=1", headers=conditional)
        assert changed.status_code == 200 and changed.json()[-1]["content"] == "fresh"


def test_ambiguous_pairs_errors_acp_and_fenced_reasoning_keep_canonical_detail():
    long_text = "a readable line " * 120
    call = {"type": "tool", "content": "Read: {}", "tool_use_id": "id"}
    result = {"type": "tool_result", "content": long_text, "tool_use_id": "id"}
    for rows in [
        [call, result, {**call, "content": "mcp__orchestra__send_message: {}"}],
        [call, {**result, "tool_name": "ImageGeneration"}],
        [call, {**result, "content": long_text + "<tool_use_error>failed</tool_use_error>"}],
        [{**call, "tool_use_id": None}, {**result, "tool_use_id": None}],
        [{"type": "thinking", "event_id": "acp:part-1", "content": long_text}],
        [{"type": "thinking", "content": "```" + long_text + "``` actual preview"}],
    ]:
        compact = deepcopy(rows)
        sessions._compact_chat_tools(compact)
        assert compact == rows


@pytest.mark.asyncio
async def test_history_select_annotation_and_single_encoding_run_off_loop(monkeypatch):
    loop_thread = threading.get_ident()
    calls = []

    def spy(fn):
        def measured(*args, **kwargs):
            calls.append(fn.__name__)
            assert threading.get_ident() != loop_thread
            return fn(*args, **kwargs)
        return measured

    db.init_db()
    _rows("agent")
    monkeypatch.setattr(sessions, "get_logs_before", spy(sessions.get_logs_before))
    monkeypatch.setattr(sessions, "annotate_user_message", spy(sessions.annotate_user_message))
    monkeypatch.setattr(sessions, "json", SimpleNamespace(dumps=spy(json.dumps)))
    monkeypatch.setattr(sessions, "gzip", SimpleNamespace(compress=spy(gzip.compress)))
    request = SimpleNamespace(headers={"accept-encoding": "gzip"})
    response = await sessions.get_session_logs("agent", request, "/test", before_id=100)
    assert type(response) is sessions.Response
    assert response.headers["content-encoding"] == "gzip"
    assert len(json.loads(gzip.decompress(response.body))) == 14
    assert calls.count("compress") == 1
    assert calls.count("get_logs_before") == calls.count("dumps") == 1
    assert calls.count("annotate_user_message") == 14


def test_last_turn_lookup_preserves_timestamp_order_and_scope():
    db.init_db()
    for name in ("selected", "other", "empty"):
        _rows(name)
    with db._conn() as conn:
        for name, date in (("selected", "2026-12-10"), ("selected", "2026-10-10"), ("other", "2026-12-11")):
            conn.execute("INSERT INTO logs(session_id,type,content,ts) VALUES (?,'status','turn ended',?)",
                         (name, date))
    assert db.get_last_turn_map(["empty", "selected", "selected"]) == {"selected": "2026-12-10"}


def test_scoped_report_counts_only_resolve_each_relevant_worker_once(monkeypatch):
    from app import report_holds, turn_signals

    db.init_db()
    turn_signals.ensure_schema()
    for name in ("local", "boss", "worker"):
        _rows(name)
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='boss' WHERE id='worker'")
        conn.executemany("""INSERT INTO turn_signals(signal_key,worker_session_id,worker_name,scope,
                          turn_ok,last_error,created_at) VALUES (?,'worker','worker','/test',1,'QuotaGateError: fixture',0)""",
                         [(str(i),) for i in range(10)])
    lookups = []
    original = db.get_session

    def counted(sid):
        lookups.append(sid)
        return original(sid)

    monkeypatch.setattr(db, "get_session", counted)
    assert report_holds.status_map(["local"]) == {}
    assert lookups == []
    assert report_holds.status_map(["worker"])["worker"]["count"] == 10
    assert lookups == ["worker", "boss"]


@pytest.mark.parametrize("compact", [False, True])
def test_expand_hydrates_once_and_partial_failure_is_retryable(dashboard_browser, compact):
    page = _open_tool_correlation_page(dashboard_browser, compact)
    try:
        page.evaluate("""() => {
            resetChatTransientState();
            currentScope = '/tmp/fe-scope';
            selectedAgent = 'busy-worker';
            const common = {session_id:'w', ts:'2026-12-10T12:00:00Z', tool_use_id:'row-1430'};
            const call = {...common, id:7001, type:'tool', tool_name:'Bash', content:'Bash: {"command":"echo value"}'};
            const result = {...common, id:7002, type:'tool_result', content:'complete terminal output'};
            window.reads = [];
            const originalApi = api;
            api = async (url, opts) => {
                if (/\\/logs\\?/.test(url)) return [
                    {...call, history_deferred:true},
                    {...result, content:'short', history_deferred:true},
                    {...common, id:7003, type:'text', content:'finished'},
                ];
                if (!url.startsWith('/api/logs/')) return originalApi(url, opts);
                reads.push(url);
                if (url.endsWith('7001')) return call;
                if (reads.filter(s => s.endsWith('7002')).length === 1) throw Error('fixture retry');
                return result;
            };
            connectSSE = () => { window.cursor = chatLogs[selectedAgent].lastId; };
            return _showChatFor(selectedAgent, currentScope);
        }""")
        group = page.locator("#chat > .t3-activity-group")
        expect(group).to_have_count(1)
        assert page.evaluate("window.cursor") == 7003
        assert group.locator(".t3-step-row, .chat-tool").count() == 0
        group.locator(".t3-activity-toggle").click()
        step = group.locator(".t3-step-row")
        assert "Ran" in step.inner_text() or "echo value" in step.inner_text()
        assert page.evaluate("reads") == []
        step.locator(".t3-step-header").click()
        retry = step.get_by_role("button", name="failed (Error) — try again")
        expect(retry).to_be_enabled()
        retry.click()
        card = step.locator('[data-tool-use-id="row-1430"]')
        expect(card).to_be_visible()
        if compact:
            expect(card).to_have_attribute("data-result-content", "complete terminal output")
        else:
            expect(card).to_contain_text("complete terminal output")
        step.locator(".t3-step-header").click()
        step.locator(".t3-step-header").click()
        expect(card).to_be_visible()
        assert page.evaluate("reads") == ["/api/logs/7001", "/api/logs/7002", "/api/logs/7002"]
    finally:
        page.close()


def test_deferred_thinking_reentry_waits_for_server_304(dashboard_browser):
    page = _open_tool_correlation_page(dashboard_browser, False)
    try:
        page.evaluate("""async () => {
            resetChatTransientState();
            selectedAgent = 'reader';
            currentScope = '/tmp/fe-scope';
            const row = {id:8001, session_id:'w', ts:'2026-12-10T12:00:00Z',
                type:'thinking', content:'safe prefix', history_deferred:true};
            window.validations = [];
            window.fullReads = 0;
            const originalApi = api;
            api = async (url, opts) => {
                if (url === '/api/logs/8001') { fullReads++; return {...row, history_deferred:false, content:'full thought ending'}; }
                if (!url.startsWith('/api/sessions/reader/logs?')) return originalApi(url, opts);
                validations.push(opts.headers['If-None-Match'] || '');
                opts.onResponse({headers: new Headers({ETag:'"fixture"'})});
                if (validations.length === 1) return [row];
                return new Promise(resolve => { window.validate = () => resolve(null); });
            };
            connectSSE = () => {};
            await _showChatFor(selectedAgent, currentScope);
        }""")
        group = page.locator("#chat .t3-activity-group")
        group.locator(".t3-activity-toggle").click()
        assert page.evaluate("fullReads") == 0
        group.locator(".t3-step-header").click()
        expect(group.locator(".codex-activity-body")).to_contain_text("full thought ending")
        expect(group.locator(".codex-activity-body")).to_be_visible()
        page.evaluate("""() => {
            window.reentry = _showChatFor(selectedAgent, currentScope);
        }""")
        expect(page.locator("#chat")).to_have_attribute("aria-busy", "true")
        assert group.count() == 0 and page.evaluate("validations") == ["", '"fixture"']
        page.evaluate("() => { validate(); return reentry; }")
        expect(group).to_have_count(1)
        assert page.evaluate("fullReads") == 1
        assert group.locator(".codex-thinking-card").count() == 0
    finally:
        page.close()


def test_snapshot_pins_newest_and_tracks_real_group_in_minimap(dashboard_browser):
    page = _open_tool_correlation_page(dashboard_browser, False)
    try:
        state = page.evaluate("""async () => {
            resetChatTransientState();
            selectedAgent = 'timeline-worker';
            currentScope = '/tmp/fe-scope';
            const rows = [];
            for (let turn = 0; turn < 12; turn++) {
                const id = 9000 + turn * 3;
                rows.push(
                    {id, type:'text', content:Array(10).fill('A paragraph.').join('\\n\\n')},
                    {id:id+1, type:'tool', content:'Bash: {"command":"echo value"}', tool_use_id:'t'+id},
                    {id:id+2, type:'tool_result', content:'result', tool_use_id:'t'+id},
                );
            }
            _renderHistory(selectedAgent, rows);
            const chat = $('#chat');
            _saveChatReadReceipt(_chatPositionKey(), 9014);
            _prepareChatAnchorRestore(true);
            _restoreChatAnchor(_chatPositionKey());
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const group = chat.querySelector('.t3-activity-group');
            return {
                overflow:chat.scrollHeight > chat.clientHeight,
                gap:chat.scrollHeight-chat.clientHeight-chat.scrollTop,
                firstUnread: Number(chat.querySelector('.chat-unread-divider').nextElementSibling.dataset.chatLogId),
                jumpHidden:$('#chat-jump-latest').classList.contains('hidden'),
                unreadBadge: Number($('#chat-jump-latest').dataset.unreadCount || 0),
                groups:chat.querySelectorAll('.t3-activity-group').length,
                groupMarker:group._chatTimelineMarker?.classList.contains('is-tool'),
                markers:$('#chat-timeline-track').querySelectorAll('.chat-timeline-marker').length,
                entries:chat.querySelectorAll(':scope > [data-chat-nav-kind]').length,
            };
        }""")
        assert state["overflow"] and state["gap"] > 2 and not state["jumpHidden"]
        assert state["firstUnread"] == 9015
        assert state["unreadBadge"] > 0
        assert state["groups"] == 12 and state["groupMarker"]
        assert state["markers"] == state["entries"]
    finally:
        page.close()


def test_available_history_slot_dispatches_before_sidebar_work_for_both_pickers(dashboard_browser):
    page = _open_tool_correlation_page(dashboard_browser, False)
    try:
        order = page.evaluate("""async () => {
            const order = [], fetchActual = window.fetch, originalInfo = updateAgentInfo;
            window.fetch = (url, opts) => {
                if (/\\/logs\\?/.test(url)) {
                    order.push('fetch:'+selectedAgent);
                    return Promise.resolve(new Response('[]', {headers:{'Content-Type':'application/json'}}));
                }
                return fetchActual(url, opts);
            };
            window.OrchestraOwnerActivity = {noteActivity: () => {}, setScope: () => order.push('presence')};
            updateAgentInfo = session => { order.push('info'); originalInfo(session); };
            connectSSE = () => {};
            refreshSessions = async () => {};
            await onOrchestratorChange();
            const top = selectedAgent;
            currentSessions = [{id:'child',name:'child',scope:currentScope,role:'worker',
                status:'idle', model:'gpt-6.2-sol', cost_usd:0}];
            await selectAgent('child');
            return {order, top};
        }""")
        events = order["order"]
        assert events.index("fetch:" + order["top"]) < events.index("presence") < events.index("info")
        assert events.index("fetch:child") < len(events) - 1 and events[-1] == "info"
    finally:
        page.close()
