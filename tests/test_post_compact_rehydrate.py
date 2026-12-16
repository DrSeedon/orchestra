"""One-shot recovery after provider compaction and the passive dashboard hint."""

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from app import db
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.session import AgentSession, AgentStatus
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

        async def events():
            yield AgentEvent(type="text", content="Task state and decisions")
            yield AgentEvent(type="turn_end", metadata={
                "ok": True, "session_id": "fresh" if session._compact_ack_event else "native",
                "stop_reason": "end_turn", "num_turns": 1,
            })

        backend = SimpleNamespace(
            send=AsyncMock(), connect=AsyncMock(), disconnect=AsyncMock(), events=events,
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
    await asyncio.wait_for(session._listen_task, 3)
    assert session.status == AgentStatus.IDLE
    return session._backend.send.await_args.args[0]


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
    assert session._pending_post_compact_rehydrate == json.loads(db.kv_get(KEY)) == PAYLOAD
    restarted = sessions(model)
    assert restarted._pending_post_compact_rehydrate is None
    assert restarted._get_pending_post_compact_rehydrate() == PAYLOAD
    assert restarted._pending_post_compact_rehydrate == PAYLOAD


@pytest.mark.asyncio
async def test_relay_reserves_note_for_incoming_dashboard_message(sessions):
    session = sessions("hub-gemini-4-neon")
    hidden_compact(session)
    background = MessageProvenance("background_task", ("scheduler",), "timer")
    assert session._attach_post_compact_rehydrate("timer", [background]) == ("timer", None)
    dashboard = MessageProvenance("unknown", ("dashboard",), "dashboard")
    wire = await send(session, "question", dashboard)
    assert wire.text.startswith(NOTE) and wire.provenance == dashboard
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)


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
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)
    assert session._current_prompt == session.system_prompt == "Current project rules"
    state = json.loads(db.kv_get(f"session_prompt_state:{session.id}"))
    assert state["prompt_hash"] == hashlib.sha256(session.system_prompt.encode()).hexdigest()
    assert (await send(session, "second question")).text == "second question"
    assert [call.args[1] for call in session._log.call_args_list
            if call.args[0] == "user_message"] == ["first question", "second question"]


@pytest.mark.asyncio
async def test_rejected_send_keeps_reminder_for_retry(sessions):
    session = sessions()
    hidden_compact(session)
    backend = session._backend
    backend.send.side_effect = RuntimeError("submission rejected")
    with pytest.raises(RuntimeError, match="submission rejected"):
        await session.send("retry me", provenance=USER)
    assert backend.send.await_args.args[0].text.startswith(NOTE)
    assert session._pending_post_compact_rehydrate == json.loads(db.kv_get(KEY)) == PAYLOAD
    backend.send.side_effect = None
    assert (await send(session, "retry me")).text.startswith(NOTE)
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)


@pytest.mark.asyncio
async def test_missing_percentages_and_manual_prompt(sessions):
    session = sessions()
    hidden_compact(session, prev_pct=None, new_pct=None, session_id=None)
    assert json.loads(db.kv_get(KEY))["session_id"] == session.session_id
    assert (await send(session, "manual request", MANUAL)).text == "manual request"
    assert db.kv_get(KEY)
    assert (await send(session, "next")).text.startswith(NOTE + ". ")


@pytest.mark.asyncio
async def test_queued_input_consumes_once(sessions):
    session = sessions()
    session._queue_pending("queued question", True, USER)
    hidden_compact(session)
    await session._flush_pending()
    await session._listen_task
    wire = session._backend.send.await_args.args[0]
    assert wire.text.startswith(NOTE) and wire.text.endswith("\n\nqueued question")
    assert session._pending_post_compact_rehydrate is None and not db.kv_get(KEY)
    assert (await send(session, "later")).text == "later"


@pytest.mark.asyncio
async def test_newer_reset_during_submission_survives_ack(sessions):
    session = sessions()
    hidden_compact(session)

    async def reset_again(message):
        hidden_compact(session, prev_pct=51)

    session._backend.send.side_effect = reset_again
    assert "48.5%" in (await send(session, "first")).text
    assert json.loads(db.kv_get(KEY))["before_pct"] == 51
    session._backend.send.side_effect = None
    assert "51%" in (await send(session, "second")).text
    assert not db.kv_get(KEY)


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
