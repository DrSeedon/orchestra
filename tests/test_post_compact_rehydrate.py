"""One-shot recovery after provider compaction and the passive dashboard hint."""

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
import pytest_asyncio

from app import db, mailbox, message_deliveries, timers
from app.bg_jobs import BgJobManager
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.manager import SessionManager
from app.session import AgentSession, AgentStatus
from tests.test_antigravity_acp import stand  # noqa: F401
from tests.test_antigravity_acp_r2 import real_session  # noqa: F401
from tests.test_frontend import _goto_dashboard, _route_frontend_sources, dashboard_browser  # noqa: F401


USER = MessageProvenance("user", ("operator",))
MANUAL = MessageProvenance("user", ("operator",), "manual_compact")
RESET = {
    "detected": True, "kind": "hidden_autocompact", "prev_pct": 48.5, "new_pct": 16.2,
    "prev_tokens": 485000, "new_tokens": 162000, "session_id": "native",
}
PAYLOAD = {
    "before_pct": 48.5, "after_pct": 16.2, "before_tokens": 485000,
    "after_tokens": 162000, "session_id": "native",
}
KEY = "session_post_compact_rehydrate:synthetic"
NOTE = "[Orchestra platform note: Antigravity automatically compacted context"
MARKER = "Post-compact reminder: re-read AGENTS.md and STATE.md"


@pytest_asyncio.fixture
async def sessions(tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    created = []

    def make(model="antigravity/gemini-4-neon-medium"):
        session = AgentSession(
            id="synthetic", name="synthetic", scope=str(tmp_path), cwd=str(tmp_path),
            backend_type="antigravity", model=model, role="orchestrator", is_orchestrator=True,
            system_prompt="Current project rules", session_id="native",
        )
        session._log = Mock()
        session._persist = Mock()

        async def submit(message, *, before_submit=None, on_submitted=None):
            assert isinstance(message.provenance, MessageProvenance)
            if before_submit is not None:
                await before_submit()
            if on_submitted is not None:
                on_submitted()

        async def events():
            yield AgentEvent(type="text", content="Task state and decisions")
            yield AgentEvent(type="turn_end", metadata={
                "ok": True, "session_id": "fresh" if session._compact_ack_event else "native",
                "stop_reason": "end_turn", "num_turns": 1,
            })

        backend = SimpleNamespace(
            send=AsyncMock(side_effect=submit), wait_for_submission=AsyncMock(),
            connect=AsyncMock(), disconnect=AsyncMock(), events=events,
        )
        session._backend = backend
        session._make_backend = Mock(return_value=backend)
        created.append(session)
        return session

    yield make
    for session in created:
        await session.abort_unpublished()


def hidden_compact(session, **overrides):
    event = AgentEvent(type="turn_end", metadata={"context_reset": {**RESET, **overrides}})
    with patch.object(session._turns, "handle_turn_end"):
        session._handle_event(event)


async def send(session, text, provenance=USER):
    await session.send(text, provenance=provenance)
    wire = await finish_turn(session)
    assert session.status == AgentStatus.IDLE
    return wire


async def finish_turn(session):
    await asyncio.wait_for(session._listen_task, 3)
    return session._backend.send.await_args.args[0]


def marker_count(session):
    return session._log.call_args_list.count(call("status", MARKER))


async def assert_consumed_once(session):
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)
    assert marker_count(session) == 1
    assert (await send(session, "later")).text == "later"
    assert marker_count(session) == 1


def register_session(session):
    db.save_session(session._to_db_dict())
    manager = SessionManager()
    manager.sessions[session.id] = session
    return manager


def register_job(session, job_type):
    now = datetime.now(timezone.utc)
    job_id = f"synthetic-{job_type}"
    db.bg_save_job({
        "id": job_id, "type": job_type, "message": "inspect result",
        "config": json.dumps({"_creator_session_id": session.id}),
        "target_session_id": session.id, "target_name": session.name,
        "target_scope": session.scope, "created_by_name": session.name,
        "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "status": "active", "trigger_at": None, "last_output": "",
    })
    return job_id


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["antigravity/gemini-4-neon-medium", "hub-gemini-4-neon"])
async def test_hidden_compact_only_records_pending_reminder(sessions, model):
    session = sessions(model)
    assert session.backend_type == "antigravity"
    with patch.object(session, "send") as submit, patch.object(session, "compact") as compact:
        session._handle_event(AgentEvent(type="turn_end", metadata={
            "ok": True, "stop_reason": "end_turn", "context_reset": RESET,
        }))
        await asyncio.sleep(0)
        submit.assert_not_called()
        compact.assert_not_called()
    session._backend.send.assert_not_called()
    assert not session._pending_messages
    assert marker_count(session) == 0
    assert session._pending_post_compact_rehydrate == json.loads(db.kv_get(KEY)) == PAYLOAD
    restarted = sessions(model)
    assert restarted._pending_post_compact_rehydrate is None
    assert restarted._get_pending_post_compact_rehydrate() == PAYLOAD
    assert restarted._pending_post_compact_rehydrate == PAYLOAD


@pytest.mark.asyncio
async def test_relay_dashboard_turn_receives_note_once(sessions):
    session = sessions("hub-gemini-4-neon")
    hidden_compact(session)
    dashboard = MessageProvenance("unknown", ("dashboard",), "dashboard")
    wire = await send(session, "question", dashboard)
    assert wire.text.startswith(NOTE) and wire.provenance == dashboard
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_cron_receipt_dispatch_consumes_note_once(sessions, monkeypatch):
    session = sessions()
    manager = register_session(session)
    jobs = BgJobManager()
    jobs.set_session_manager(manager)
    job_id = register_job(session, "cron")
    # Dispatch the accepted receipt explicitly so the test owns its runner.
    monkeypatch.setattr(message_deliveries, "ensure_target_runner", Mock())
    monkeypatch.setattr("app.report_holds.ensure_runner", Mock())
    hidden_compact(session)
    fire_at = datetime.now(timezone.utc)
    await jobs._fire_cron(job_id, "scheduled work", session.name, session.scope, fire_at=fire_at)
    delivery_id = jobs._cron_delivery_id(job_id, fire_at)
    raw = "[Cron job fired] scheduled work"
    assert message_deliveries._row(delivery_id)["rendered_message"] == raw
    assert db.kv_get(KEY) and marker_count(session) == 0
    await message_deliveries.run_message_delivery(delivery_id, manager)
    wire = await finish_turn(session)
    assert wire.text.startswith(NOTE) and wire.text.endswith(f"\n\n{raw}")
    assert wire.provenance == MessageProvenance("background_task", (job_id,), "cron", job_id)
    receipt = message_deliveries._row(delivery_id)
    assert receipt["state"] == "SUBMITTED"
    assert receipt["message"] == receipt["rendered_message"] == raw
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_background_job_completion_dispatch_consumes_note_once(sessions):
    session = sessions()
    jobs = BgJobManager()
    jobs.set_session_manager(register_session(session))
    job_id = register_job(session, "run")
    hidden_compact(session)
    await jobs._finish_run(job_id, 0, "synthetic output", "work done", session.name, session.scope, None, "")
    wire = await finish_turn(session)
    provenance = MessageProvenance("background_task", (job_id,), "completed", job_id)
    assert wire.text.startswith(NOTE) and wire.text.endswith("\nsynthetic output")
    assert wire.provenance == provenance and wire.event_id == f"bgjob:v1:{job_id}:completed"
    raw = "[Background job completed] work done\nExit code: 0\n\nOutput (last 3000 chars):\nsynthetic output"
    session._log.assert_any_call("user_message", raw, event_id=wire.event_id, provenance=provenance)
    assert db.bg_get_job(job_id)["status"] == "triggered"
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_timer_wake_dispatch_consumes_note_once(sessions):
    session = sessions()
    manager = register_session(session)
    hidden_compact(session)
    timer = timers.set_timer(session.name, session.scope, "timer work", delay_seconds=1, idempotency_key="wake")
    assert await timers.tick_timers(manager, now=timer["next_due_at"] + 1) == 1
    wire = await finish_turn(session)
    provenance = MessageProvenance("background_task", ("timer",), "timer", timer["id"])
    assert wire.text.startswith(NOTE) and wire.text.endswith("\n\n[from:timer] timer work")
    assert wire.provenance == provenance
    session._log.assert_any_call("user_message", "[from:timer] timer work", event_id="", provenance=provenance)
    assert not mailbox.pending(session.name, session.scope)
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_unverified_timer_cannot_consume_reminder(sessions):
    session = sessions()
    hidden_compact(session)
    provenance = MessageProvenance("background_task", ("timer",), "timer", "unknown-timer")
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        await session.send("unverified timer", provenance=provenance)
    session._backend.send.assert_not_awaited()
    assert marker_count(session) == 0 and json.loads(db.kv_get(KEY)) == PAYLOAD
    assert (await send(session, "authorized work")).text.startswith(NOTE)
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_mailbox_redelivery_dispatch_consumes_note_once(sessions):
    session = sessions()
    register_session(session)
    job_id = register_job(session, "run")
    assert db.bg_claim_trigger(job_id)
    db.bg_finish_trigger(job_id)
    provenance = MessageProvenance("background_task", (job_id,), "codex_turn_end_hold", job_id, "completed")
    row_id = mailbox.enqueue(session.name, session.scope, job_id, "resume work", provenance=provenance)
    assert mailbox.claim(session.name, session.scope)[0]["id"] == row_id
    mailbox.release_claim([row_id])
    hidden_compact(session)
    await session._turns._deliver_mailbox(None)
    wire = await finish_turn(session)
    assert wire.text.startswith(NOTE) and wire.text.endswith(f"\n\n[from:{job_id}] resume work")
    assert wire.provenance == provenance
    assert not mailbox.pending(session.name, session.scope)
    assert all(c.args[0] != "user_message" for c in session._log.call_args_list)
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_agent_dispatch_consumes_note_once(sessions):
    session = sessions()
    manager = register_session(session)
    child = {**session._to_db_dict(), "id": "child", "name": "child", "parent_id": session.id,
             "is_orchestrator": False, "role": "worker"}
    db.save_session(child)
    provenance = MessageProvenance("agent", ("child",), "http_send")
    hidden_compact(session)
    await manager.send(session.id, "child result", provenance=provenance)
    wire = await finish_turn(session)
    assert wire.text.startswith(NOTE) and wire.text.endswith("\n\nchild result")
    assert wire.provenance == provenance
    await assert_consumed_once(session)


@pytest.mark.asyncio
async def test_resumed_turn_gets_note_once_without_changing_user_log_or_prompt_hash(sessions):
    hidden_compact(sessions())
    session = sessions()
    session._current_prompt = session.system_prompt
    session._backend = None  # Reconnect to the same native thread.
    wire = await send(session, "first question")
    assert isinstance(wire, InjectedMessage) and wire.provenance == USER
    assert wire.text.startswith(NOTE) and wire.text.endswith("]\n\nfirst question")
    assert all(part in wire.text for part in ("48.5% → 16.2%", "AGENTS.md", "STATE.md"))
    assert "As your first step, before taking any task actions or replying" in wire.text
    assert "AGENTS.md and STATE.md when present in your working directory" in wire.text
    assert "rules that apply to the current task" in wire.text
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)
    assert session._current_prompt == session.system_prompt == "Current project rules"
    state = json.loads(db.kv_get(f"session_prompt_state:{session.id}"))
    assert state["prompt_hash"] == hashlib.sha256(session.system_prompt.encode()).hexdigest()
    assert (await send(session, "second question")).text == "second question"
    assert marker_count(session) == 1
    assert [call.args[1] for call in session._log.call_args_list
            if call.args[0] == "user_message"] == ["first question", "second question"]


@pytest.mark.asyncio
async def test_rejected_send_keeps_reminder_for_retry(sessions):
    session = sessions()
    hidden_compact(session)
    backend = session._backend
    submit = backend.send.side_effect
    backend.send.side_effect = RuntimeError("submission rejected")
    with pytest.raises(RuntimeError, match="submission rejected"):
        await session.send("retry me", provenance=USER)
    assert backend.send.await_args.args[0].text.startswith(NOTE)
    assert session._pending_post_compact_rehydrate == json.loads(db.kv_get(KEY)) == PAYLOAD
    assert marker_count(session) == 0
    backend.send.side_effect = submit
    assert (await send(session, "retry me")).text.startswith(NOTE)
    await assert_consumed_once(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("subtype", ["compact", "manual_compact"])
async def test_missing_percentages_and_excluded_compaction_prompt(sessions, subtype):
    session = sessions()
    hidden_compact(session, prev_pct=None, new_pct=None, session_id=None)
    assert json.loads(db.kv_get(KEY))["session_id"] == session.session_id
    compact = MessageProvenance("user", ("operator",), subtype)
    assert (await send(session, "manual request", compact)).text == "manual request"
    assert db.kv_get(KEY) and marker_count(session) == 0
    assert (await send(session, "next")).text.startswith(NOTE + ". ")
    await assert_consumed_once(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["antigravity/gemini-4-neon-medium", "hub-gemini-4-neon"])
async def test_queued_input_consumes_once(sessions, model):
    session = sessions(model)
    jobs = BgJobManager()
    jobs.set_session_manager(register_session(session))
    job_id = register_job(session, "run")
    provenance = MessageProvenance("background_task", (job_id,), "completed", job_id)
    raw = "[Background job completed] queued work"
    session._compacting = True
    await jobs._trigger(job_id, "queued work", session.name, session.scope)
    session._compacting = False
    assert session._pending_messages == [raw] and not session._pending_owner_initiated_turn
    session._backend.send.assert_not_awaited()
    hidden_compact(session)
    await session._flush_pending()
    wire = await finish_turn(session)
    assert wire.text.startswith(NOTE) and wire.text.endswith(f"\n\n{raw}")
    assert wire.provenance == provenance
    session._log.assert_any_call("user_message", raw, event_id=f"bgjob:v1:{job_id}:completed", provenance=provenance)
    await assert_consumed_once(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "flush"])
async def test_reminder_waits_for_actual_write(sessions, queued):
    session = sessions()
    backend = session._backend
    submit = backend.send.side_effect
    write = asyncio.Event()
    callback = None

    async def defer(message, *, on_submitted=None):
        nonlocal callback
        callback = on_submitted

    async def events():
        await write.wait()
        async for event in original_events():
            yield event

    original_events = backend.events
    backend.events = events
    backend.send.side_effect = defer
    hidden_compact(session)
    if queued:
        session._compacting = True
        await session.send("work", provenance=USER)
        session._compacting = False
        await session._flush_pending()
    else:
        await session.send("work", provenance=USER)
    assert backend.send.await_args.args[0].text.startswith(NOTE)
    assert marker_count(session) == 0 and json.loads(db.kv_get(KEY)) == PAYLOAD
    callback()
    assert marker_count(session) == 1 and not db.kv_get(KEY)
    write.set()
    await finish_turn(session)
    backend.send.side_effect = submit
    await assert_consumed_once(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True], ids=["direct", "flush"])
async def test_native_prewrite_decline_preserves_note_and_journal(real_session, stand, queued):
    session = real_session
    key = f"session_post_compact_rehydrate:{session.id}"
    hidden_compact(session)
    stand.egress.side_effect = RuntimeError("synthetic preflight denial")
    if queued:
        session._compacting = True
        await session.send("declined work", provenance=USER)
        session._compacting = False
        await session._flush_pending()
    else:
        await session.send("declined work", provenance=USER)
    await asyncio.wait_for(session._listen_task, 3)
    assert db.kv_get(key)
    assert not any(row["method"] == "session/prompt" for row in stand.trace())
    stand.egress.side_effect = None
    await session.send("retry work", provenance=USER)
    await asyncio.wait_for(session._listen_task, 3)
    await session.send("later work", provenance=USER)
    await asyncio.wait_for(session._listen_task, 3)
    await asyncio.wait_for(asyncio.shield(session._acp_log_tail), 3)
    assert not db.kv_get(key)
    prompts = [row["text"] for row in stand.trace() if row["method"] == "prompt_start"]
    assert len(prompts) == 2 and NOTE in prompts[0] and NOTE not in prompts[1]
    logs = db.get_logs_forward(session.id)
    assert [row["content"] for row in logs if row["type"] == "user_message"] == [
        "declined work", "retry work", "later work",
    ]
    markers = [row for row in logs if row["type"] == "status" and row["content"] == MARKER]
    assert len(markers) == 1
    assert markers[0]["id"] < next(row["id"] for row in logs if row["type"] == "text" and "retry work" in row["content"])


@pytest.mark.asyncio
async def test_newer_reset_during_submission_survives_ack(sessions):
    session = sessions()
    hidden_compact(session)

    submit = session._backend.send.side_effect

    async def reset_again(message, *, on_submitted):
        hidden_compact(session, prev_pct=51)
        await submit(message, on_submitted=on_submitted)

    session._backend.send.side_effect = reset_again
    assert "48.5%" in (await send(session, "first")).text
    assert json.loads(db.kv_get(KEY))["before_pct"] == 51
    assert marker_count(session) == 1
    session._backend.send.side_effect = submit
    assert "51%" in (await send(session, "second")).text
    assert not db.kv_get(KEY)
    assert marker_count(session) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ok", [True, False])
async def test_manual_compact_discards_only_on_success(sessions, ok):
    session = sessions()
    hidden_compact(session)
    backend = session._backend
    if not ok:
        backend.send.side_effect = RuntimeError("summary rejected")
    result = await asyncio.wait_for(session.compact(provenance=MANUAL), 5)
    assert result["ok"] is ok, result
    assert backend.send.await_count == (2 if ok else 1)
    assert all(NOTE not in call.args[0].text for call in backend.send.await_args_list)
    assert marker_count(session) == 0
    assert session._pending_post_compact_rehydrate == (None if ok else PAYLOAD)
    assert json.loads(db.kv_get(KEY) or "null") == (None if ok else PAYLOAD)


@pytest.mark.asyncio
async def test_clear_session_discards_uncached_flag(sessions, monkeypatch):
    from app.routes import sessions as routes

    hidden_compact(sessions())
    session = sessions()
    monkeypatch.setattr(routes.manager, "ensure_loaded", AsyncMock(return_value=session))
    result = await routes.clear_session(session.name, routes.ScopeRequest(scope=session.scope))
    assert result["ok"] and not session.session_id
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)


@pytest.mark.asyncio
async def test_ignore_unconfirmed_or_manual_resets(sessions):
    session = sessions()
    hidden_compact(session, detected=False)
    session._compacting = True
    hidden_compact(session)
    session._compacting = False
    session.backend_type = "claude"
    hidden_compact(session)
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)


@pytest.mark.parametrize("language", ["en", "ru"])
def test_dashboard_hint_threshold_render_and_cached_switch(dashboard_browser, language):
    page = dashboard_browser.new_page()
    try:
        _route_frontend_sources(page)
        _goto_dashboard(page, language)
        page.wait_for_selector("#ai-context", state="attached")
        flags = page.evaluate("""() => {
            const direct = {backend_type: 'antigravity'};
            const relay = {model: 'hub-gemini-4-neon'};
            const hint = (percentage, session, known) =>
                !!_antigravityCompactHint({percentage, known}, session);
            return [
                ...[direct, relay, {model: 'antigravity/gemini-4-neon-medium'}].map(session =>
                    [hint(37, session), hint(37.9, session), hint(38, session),
                     hint(42, session), hint(42, session, false)]),
                ['claude', 'codex'].map(backend_type => hint(42, {backend_type})),
            ];
        }""")
        assert flags == [[False, False, True, True, False]] * 3 + [[False, False]]
        rendered = page.evaluate("""async () => {
            const session = {name: selectedAgent, scope: currentScope, model: 'hub-gemini-4-neon'};
            const other = {...session, name: 'other', model: 'codex'};
            const oldApi = api, oldSessions = currentSessions;
            const read = () => {
                const badge = document.querySelector('#ai-context + .ai-context-compact-hint');
                return [document.querySelector('#ai-context').textContent,
                        badge?.textContent, badge?.title,
                        document.querySelectorAll('.ai-context-compact-hint').length];
            };
            try {
                currentSessions = [session, other];
                api = async () => ({percentage: 42, total_tokens: 42000, max_tokens: 100000});
                await _fetchAgentContextNow(session.name, currentScope);
                const fresh = read();
                await _fetchAgentContextNow(other.name, currentScope);
                updateAgentInfo(other);
                const away = read();
                updateAgentInfo(session);
                updateAgentInfo(session);
                const cached = read();
                setContextDisplay('unchanged', null);
                return [fresh, away, cached, read()];
            } finally {
                api = oldApi;
                currentSessions = oldSessions;
            }
        }""")
        fresh, away, cached, cleared = rendered
        assert fresh == cached
        assert fresh[0] == "42% (42k/100k)" and fresh[3] == 1
        assert fresh[1] == ("~скоро авто-компакт" if language == "ru" else "~auto-compact soon")
        assert "45–50%" in fresh[2]
        assert ("заранее" if language == "ru" else "manual compact") in fresh[2]
        assert away == [fresh[0], None, None, 0]
        assert cleared == ["unchanged", None, None, 0]
    finally:
        page.close()
