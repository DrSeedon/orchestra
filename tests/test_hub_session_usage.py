"""Offline session accounting across native Hub relay and T3 terminals."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db
from app.backend_antigravity import AntigravityBackend
from app.backend_codex import CodexBackend
from app.backend_grok import GrokBackend
from app.backend_hub import HubBackend
from app.manager import SessionManager
from app.models import execution_backend_for_model
from app.session import AgentSession
from app.usage_analytics import session_usage
from app.usage_contract import AggregateUsage


@pytest.fixture
def worker(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex,grok,antigravity")
    monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path / "relay"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "usage.db")
    db.init_db()

    def create(model):
        session = AgentSession(
            id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
            model=model, backend_type=execution_backend_for_model(model),
        )
        db.save_session(session._to_db_dict())
        session._spawn_bg = lambda coro: coro.close()
        session._log = lambda *a, **kw: None
        session._hibernate.schedule = lambda: None
        session._submit_db_write = lambda operation, *a, **kw: operation(*a, **kw)
        session._persist = lambda: db.save_session(session._to_db_dict(), preserve_archive=True)
        return session

    return create


@pytest.mark.parametrize("model", ["hub-gpt-6.3-astra", "hub-gpt-6.2-sol", "hub-grok-4.7"])
def test_direct_terminal_count_is_independent_of_model_calls_and_survives_restore(worker, model):
    s = worker(model)
    stale = s._to_db_dict()
    if s.backend_type == "codex":
        backend = CodexBackend(model, s.cwd)
        backend._record_total(dict(inputTokens=55, outputTokens=3))
        backend._record_total(dict(inputTokens=100, cachedInputTokens=70, outputTokens=10))
        event = backend._turn_completed({"id": "turn", "status": "completed"})[-1]
    else:
        assert s.backend_type == "grok"
        backend = GrokBackend(model, s.cwd)
        backend._active_prompts = 1
        backend._turn_completed({"promptId": "p", "usage": dict(
            inputTokens=100, cachedReadTokens=70, outputTokens=10, modelCalls=3,
        )})
        event, = backend._finish_prompt("p", "end_turn")
        assert backend._finish_prompt("p", "end_turn") == []
    assert event.metadata["num_turns"] == 1
    s._turns.handle_turn_end(event)
    s._turns.handle_turn_end(event)
    assert (s.total_turns, s.total_input_tokens, s.total_cache_read_tokens) == (1, 100, 70)
    db.save_session(stale, preserve_archive=True)
    restored = SessionManager._hydrate_row(db.get_session(s.id))
    assert (restored.total_turns, restored.total_input_tokens, restored.total_cache_read_tokens) == (1, 100, 70)
    usage = session_usage(s.id, s.scope)
    assert usage["recorded_turns"] == usage["measured_turns"] == 1
    assert (usage["accuracy"], usage["prompt_total"], usage["fresh_input"]) == ("reported", 100, 30)


def test_native_terminal_without_measurement_counts_but_transport_failure_does_not(worker):
    s = worker("hub-gpt-6.3-astra")
    backend = CodexBackend(s.model, s.cwd)
    assert not backend._convert_notification({"method": "_process/exited"})[-1].metadata.get("num_turns")
    for tid, status in (("t1", "interrupted"), ("t2", "completed")):
        event = backend._turn_completed({"id": tid, "status": status})[-1]
        s._turns.handle_turn_end(event)
    assert s.total_turns == 2
    usage = session_usage(s.id, s.scope)
    assert usage["unknown_turns"] == 2 and usage["prompt_total"] is None


@pytest.mark.asyncio
async def test_warm_acp_estimate_visible_in_scoped_detail_without_changing_fresh_input(worker, monkeypatch):
    from app.routes import sessions

    s = worker("hub-gemini-4-neon")
    assert s.backend_type == "antigravity"
    backend = AntigravityBackend(SimpleNamespace(
        model=s.model, cwd=s.cwd, resume_session_id="native", context_limit=100000,
        mcp_servers={}, system_prompt="",
    ))
    backend._last_usage_sid = backend.session_id
    backend._last_turn_completed_at = 100
    backend._turn_started_ts = 110
    backend._usage_steps = [100, 120]
    backend._turn_tool_calls = 1
    backend._reply_start = 0
    event = backend._end(ok=True, reason="end_turn", terminal={})
    s._turns.handle_turn_end(event)
    assert s.total_input_tokens == s.cost_usd == 0
    assert s.total_cache_read_tokens == 220
    monkeypatch.setattr(sessions.manager, "get_by_name", lambda name, scope: s)
    assert "normalized_usage" not in await sessions.get_session(s.name, s.scope)
    info = await sessions.get_session(s.name, s.scope, include_usage=True)
    assert info["total_input_tokens"] == 0
    usage = info["normalized_usage"]
    assert (usage["accuracy"], usage["prompt_total"], usage["fresh_input"]) == ("estimated", 220, 0)
    assert session_usage(s.id, "/elsewhere")["prompt_total"] is None
    request = SimpleNamespace(
        headers={}, state=SimpleNamespace(workflow_run={"id": "run"}, workflow_worker={"session_id": "other"}),
    )
    denied = await sessions.get_session(s.name, s.scope, request, include_usage=True)
    assert denied.status_code == 403


def test_t3_keeps_turn_count_and_inclusive_input(worker, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    s = worker("hub-gpt-6.2-sol")
    assert s.backend_type == "hub"
    event = HubBackend(s.model, s.cwd)._turn_end(True, "end_turn", "", {
        "input_tokens": 65, "cache_read_tokens": 60, "cache_create_tokens": 5,
        "output_tokens": 20, "accuracy": "reported",
    })
    s._turns.handle_turn_end(event)
    assert s.total_turns == 1
    assert session_usage(s.id, s.scope)["prompt_total"] == s.total_input_tokens == 65


@pytest.mark.parametrize("invalid", [
    None, "{", "[]", '{"accuracy":[]}', '{"accuracy":"unknown"}',
    '{"accuracy":"reported","fresh_input":1,"cache_read":1,"cache_write":0,"prompt_total":1,"output":0}',
    '{"accuracy":"reported","fresh_input":true,"cache_read":0,"cache_write":0,"prompt_total":1,"output":0}',
])
def test_partial_history_is_unknown_and_never_reconstructed_from_session_totals(worker, invalid):
    s = worker("hub-gpt-6.3-astra")
    assert session_usage(s.id, s.scope)["prompt_total"] is None
    for event_id in ("first", "second"):
        db.turn_usage_add(
            session_id=s.id, scope=s.scope, model=s.model, runtime=s.backend_type, event_id=event_id,
            cost_usd=0, input_tokens=50, output_tokens=10, cache_read_tokens=20, cache_create_tokens=0,
            ok=True, stop_reason="end_turn",
            normalized_usage=AggregateUsage.normalized(
                input_tokens=50, input_includes_cache=True, output_tokens=10, cache_read_tokens=20,
            ).derived(),
        )
    with db._conn() as conn:
        if invalid is None:
            conn.execute("DELETE FROM turn_usage_measurements WHERE event_id='second'")
        else:
            conn.execute("UPDATE turn_usage_measurements SET normalized_json=? WHERE event_id='second'", (invalid,))
    usage = session_usage(s.id, s.scope)
    assert usage["unknown_turns"] == 1 and usage["accuracy"] == "unknown"
    assert usage["prompt_total"] is None and usage["observed_totals"]["prompt_total"] == 50
    assert db.get_session(s.id)["total_turns"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("already_recorded", [True, False])
async def test_runner_terminal_recovery_before_and_after_usage_commit(worker, already_recorded):
    from app.session_state import AgentStatus

    s = worker("hub-gpt-6.3-astra")
    backend = CodexBackend(s.model, s.cwd)
    backend._active_runner_turn_id = "ref"
    event = backend._tag_runner_terminal_events(backend._turn_completed({
        "id": "native", "status": "completed", "usage": {"input_tokens": 130, "output_tokens": 5},
    }))[-1]
    if already_recorded:
        # Simulate interruption after the usage transaction but before the
        # coalesced idle snapshot or the runner ACK.
        s._persist = lambda: None
        s._turns.handle_turn_end(event)
    restored = SessionManager._hydrate_row(db.get_session(s.id))
    assert restored.total_turns == int(already_recorded)
    restored._backend = SimpleNamespace(reattach_turn_from_runner=AsyncMock(return_value={"reattached": True}))
    restored._log = lambda *a, **kw: None
    restored._spawn_bg = lambda coro: coro.close()
    restored._hibernate.schedule = lambda: None
    restored.status = AgentStatus.IDLE

    async def replay():
        restored._turns.handle_turn_end(event)

    restored._turn_event_loop = replay
    result = await restored.reattach_turn({"runtime_kind": "runner_jsonrpc", "turn_ref": "ref"})
    assert result["reattached"]
    await restored._listen_task
    await restored._await_log_futures()
    await restored._drain_persist()
    saved = db.get_session(s.id)
    assert saved["total_turns"] == restored.total_turns == 1
    assert saved["total_input_tokens"] == restored.total_input_tokens == 130
    assert session_usage(s.id, s.scope)["recorded_turns"] == 1


def test_session_coverage_distinguishes_reported_estimated_and_unknown_after_switch(worker):
    s = worker("hub-gemini-4-neon")
    for event_id, model, input_tokens, accuracy in [
        ("one", "hub-gpt-6.2-sol", 0, "reported"),
        ("two", s.model, 80, "estimated"),
        ("three", s.model, 0, "estimated"),
    ]:
        db.turn_usage_add(
            session_id=s.id, scope=s.scope, model=model, runtime=execution_backend_for_model(model),
            event_id=event_id, ok=True, stop_reason="end_turn", cost_usd=0, input_tokens=input_tokens,
            output_tokens=5, cache_read_tokens=0, cache_create_tokens=0,
            normalized_usage=AggregateUsage.normalized(
                input_tokens=input_tokens, output_tokens=5, accuracy=accuracy,
            ).derived(),
        )
    usage = session_usage(s.id, s.scope)
    assert usage["recorded_turns"] == 3
    assert usage["estimated_turns"] == usage["reported_turns"] == usage["unknown_turns"] == 1
    assert usage["observed_totals"]["prompt_total"] == 80
    assert usage["prompt_total"] is None
