"""Offline recovery through the real compact, ACK reader and session store."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

from app import auth, db, hub_workspace
from app.events import AgentEvent, InjectedMessage, MessageProvenance
from app.session import AgentSession, AgentStatus

pytestmark = pytest.mark.asyncio
OPERATOR = MessageProvenance("user", ("operator",), "manual_compact")
LOCAL = "antigravity/gemini-4-neon-medium"
GEMINI = "hub-gemini-4-neon"
HUB = "hub-gpt-6.2-sol"
CONTEXT = {"percentage": 82, "total_tokens": 8200, "max_tokens": 10000, "known": True}
REQUEST = "Check the queue ordering and keep duplicate messages in arrival order."
REPLY = "The ordering check passed. The duplicate delivery case is still open."
PENDING = "After recovery run the new delivery test."
SUMMARY = (
    "Queue ordering is verified. Duplicate deliveries still need a regression test. "
    "Keep the original arrival sequence and check that both entries survive a restart."
)
BLOB = "QUJD" * 512


def end(native_id, reason="end_turn", *, ok=True, event_id=None):
    return AgentEvent("turn_end", metadata={
        "ok": ok, "stop_reason": reason, "session_id": native_id, "event_id": event_id or native_id,
        "context_known": True, "context_tokens": 100, "max_tokens": 10000, "cost_usd": 0,
    })


def oversized():
    return [
        AgentEvent("text", "Discard this incomplete draft."),
        AgentEvent("error", "synthetic provider body"),
        end("rejected", "request_too_large", ok=False),
    ]


def recovered():
    return [AgentEvent("text", SUMMARY), end("scratch")]


def deny_hub(tmp_path):
    (tmp_path / "accounts.json").write_text(json.dumps({
        "scope_policies": {str(tmp_path): {"deny_hub": True}},
    }))


class Backend:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.sent = []
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()
        self.interrupt = AsyncMock(return_value=True)
        self.reading = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def send(self, message):
        self.sent.append(message)

    async def events(self):
        self.reading.set()
        await self.resume.wait()
        for event in self.turns.pop(0):
            yield event


@pytest.fixture
def make_case(tmp_path, monkeypatch, isolated_hub_env, configured_hub):
    db.init_db()
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "0")
    monkeypatch.delenv("ORCHESTRA_COMPACT_SHADOW_ENABLED", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "antigravity")
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(tmp_path / "projects.json"))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(hub_workspace, "DATA_DIR", tmp_path / "data")
    (tmp_path / "src").mkdir()

    def make(model=HUB, *, runtime=None, pending=False, journal=True):
        session = AgentSession(
            id="compact-test", name="example", cwd=str(tmp_path), scope=str(tmp_path),
            backend_type=runtime or ("hub" if model == HUB else "antigravity"),
            model=model, parent_name="parent", session_id="original", last_summary="Prior work",
            owned_dirs=["src"] if model == HUB else [],
            mcp_servers={"example": {"command": "offline-only"}},
        )
        session._last_context = CONTEXT.copy()
        session.on_idle = AsyncMock()
        session._hibernate.schedule = Mock()
        db.save_session(session._to_db_dict())
        if journal:
            db.add_log(session.id, session.created_at, "user_message",
                       f"{REQUEST}\ndata:image/png;base64,{BLOB}", provenance=OPERATOR)
            db.add_log(session.id, session.created_at, "text", REPLY)
        db.add_log(session.id, session.created_at, "tool_result", "excluded output " + BLOB)
        if pending:
            db.add_log(session.id, session.created_at, "user_message", PENDING, provenance=OPERATOR)
            session._queue_pending(PENDING, True, OPERATOR)
        original = session._backend = Backend(oversized())
        scratch = Backend(recovered())
        ack = Backend([end("confirmed")])
        build = Mock(side_effect=[scratch, ack])
        monkeypatch.setattr("app.session.build_backend", build)
        return session, original, scratch, ack, build

    return make


async def compact(session):
    try:
        return await asyncio.wait_for(session.compact(provenance=OPERATOR), timeout=5)
    finally:
        await session._drain_persist()
        await session._await_log_futures()


def assert_restored(session):
    row = db.get_session(session.id)
    assert session.status == AgentStatus.IDLE and not session._compacting
    assert session.session_id == row["session_id"] == "original"
    assert session.last_summary == row["last_summary"] == "Prior work"
    assert session.session_id_history == json.loads(row["session_id_history"]) == []
    assert session._last_context == CONTEXT
    assert "HTTP 413" in session.to_dict()["runtime_error"]


@pytest.mark.parametrize(("model", "phase"), [
    (LOCAL, "draft"), (HUB, "audit"), (GEMINI, "preflag"),
])
async def test_recover_then_commit_only_the_fresh_ack(make_case, monkeypatch, model, phase):
    session, original, scratch, ack, build = make_case(model)
    if phase == "audit":
        monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "1")
        original.turns.insert(0, [AgentEvent("text", "Obsolete draft"), end("original")])
    elif phase == "preflag":
        session._record_request_too_large()

    result = await compact(session)

    assert result["ok"] is True, result
    assert len(original.sent) == {"draft": 1, "audit": 2, "preflag": 0}[phase]
    assert build.call_count == 2
    for call in build.call_args_list:
        runtime, context = call.args
        assert runtime == session.backend_type and context.model == model
        assert context.scope == session.scope and context.cwd == session.cwd
        assert context.profile == session.profile and context.resume_session_id is None
    scratch_context, ack_context = (call.args[1] for call in build.call_args_list)
    assert not scratch_context.mcp_servers and scratch_context.hub_bridge is None
    assert scratch.app_session_id != session.id
    assert ack_context.mcp_servers == session.mcp_servers and "example" in session.mcp_servers
    assert ack.app_session_id == session.id
    original.disconnect.assert_awaited()
    scratch.disconnect.assert_awaited()
    assert session._backend is ack
    assert len(scratch.sent) == len(ack.sent) == 1
    for message in (scratch.sent[0], ack.sent[0]):
        if session.backend_type == "antigravity":
            assert isinstance(message, InjectedMessage) and message.provenance == OPERATOR
        assert REQUEST in message and REPLY in message
        assert BLOB[:64] not in message and "data:image/" not in message
        assert "excluded output" not in message and "synthetic provider body" not in message
    assert SUMMARY in ack.sent[0]
    assert session.to_dict()["runtime_error"] is None
    assert session.status == AgentStatus.IDLE and not session._compacting
    row = db.get_session(session.id)
    assert session.session_id == row["session_id"] == "confirmed"
    assert result["summary"] == session.last_summary == row["last_summary"] == SUMMARY
    assert json.loads(row["session_id_history"]) == session.session_id_history
    assert [entry["session_id"] for entry in session.session_id_history] == ["original"]
    assert session.session_id_history[0]["context_pct"] == 82
    assert any(BLOB in log["content"] for log in db.get_logs(session.id) if log["type"] == "user_message")


@pytest.mark.parametrize("actual_413", [False, True])
async def test_tool_output_alone_cannot_start_recovery(make_case, actual_413):
    session, original, _, ack, build = make_case(journal=False)
    if not actual_413:
        session._record_request_too_large()
        original.turns = [[AgentEvent("text", "Ordinary draft"), end("original")]]
        build.side_effect = [ack]
    result = await compact(session)
    assert len(original.sent) == 1
    if actual_413:
        assert not result["ok"]
        build.assert_not_called()
        assert_restored(session)
    else:
        assert result["ok"] and result["summary"] == "Ordinary draft"
        assert build.call_count == len(ack.sent) == 1


@pytest.mark.parametrize("events", [
    [AgentEvent("text", "  "), end("scratch")],
    [AgentEvent("text", SUMMARY)],
    [AgentEvent("text", SUMMARY), end("scratch", "interrupted")],
    [AgentEvent("tool_use", "read_file"), *recovered()],
    [AgentEvent("error", "transport failed"), *recovered()],
    [AgentEvent("text", "Queue entry. " * 3000), end("scratch")],
    [AgentEvent("text", SUMMARY), end("original")],
], ids=["empty", "no-terminal", "interrupted", "tool", "error", "oversized", "resumed"])
async def test_invalid_scratch_never_retries_or_releases_pending(make_case, events):
    session, original, scratch, ack, build = make_case(pending=True)
    scratch.turns = [events]
    session._flush_pending = AsyncMock()

    result = await compact(session)

    assert not result["ok"]
    assert len(original.sent) == len(scratch.sent) == build.call_count == 1
    assert not ack.sent and PENDING not in scratch.sent[0]
    scratch.disconnect.assert_awaited()
    session._flush_pending.assert_not_called()
    assert session._pending_messages == [PENDING]
    assert_restored(session)


@pytest.mark.parametrize(("phase", "events"), [
    ("scratch", oversized()),
    ("ack", oversized()),
    ("ack", [AgentEvent("error", "synthetic provider body"), end("rejected")]),
    ("ack", [end("rejected", "interrupted")]),
    ("ack", [end("scratch")]),
], ids=["scratch-413", "ack-413", "ack-error", "ack-interrupted", "ack-reused"])
async def test_failure_keeps_queue_until_explicit_retry(make_case, phase, events):
    session, original, scratch, ack, build = make_case()
    # Keep REQUEST outside the 12k ACK tail. A rejected preamble must never
    # become a journal boundary that hides the original task on retry.
    db.add_log(session.id, session.created_at, "text", "Inspected a queue entry. " * 600)
    db.add_log(session.id, session.created_at, "text", "Last batch inspected.")
    db.add_log(session.id, session.created_at, "user_message", PENDING, provenance=OPERATOR)
    session._queue_pending(PENDING, True, OPERATOR)
    failed = scratch if phase == "scratch" else ack
    failed.turns = [events]
    session._flush_pending = AsyncMock(wraps=session._flush_pending)

    assert not (await compact(session))["ok"]
    first_builds = 1 if phase == "scratch" else 2
    assert build.call_count == first_builds and len(original.sent) == 1
    assert len(scratch.sent) == 1 and len(ack.sent) == first_builds - 1
    assert session._pending_messages == [PENDING]
    session._flush_pending.assert_not_called()
    assert_restored(session)
    assert await session._run_scheduled_compact() == {"ok": False, "deferred": True}

    retry = Backend(recovered())
    confirmed = Backend([end("confirmed")], [end("confirmed", event_id="followup")])
    build.side_effect = [retry, confirmed]
    assert (await compact(session))["ok"]
    await asyncio.wait_for(asyncio.gather(*session._background_tasks), timeout=5)
    await asyncio.wait_for(session._listen_task, timeout=5)
    await session._drain_persist()
    await session._await_log_futures()
    assert len(original.sent) == len(retry.sent) == 1 and build.call_count == first_builds + 2
    assert REQUEST in scratch.sent[0] and REQUEST in retry.sent[0]
    if phase == "ack":
        assert REQUEST not in ack.sent[0]
    for message in (*scratch.sent, *ack.sent, retry.sent[0], confirmed.sent[0]):
        assert PENDING not in message
    assert confirmed.sent[1:] == [PENDING] and not session._pending_messages
    assert session.to_dict()["runtime_error"] is None
    assert [entry["session_id"] for entry in session.session_id_history] == ["original"]


@pytest.mark.parametrize("action", ["cancel", "stop"])
@pytest.mark.parametrize("phase", ["scratch", "ack"])
async def test_abort_while_recovery_is_reading(make_case, action, phase):
    session, original, scratch, ack, build = make_case(pending=True)
    session._flush_pending = AsyncMock()
    blocked = scratch if phase == "scratch" else ack
    blocked.resume.clear()
    task = asyncio.create_task(compact(session))
    reading = asyncio.create_task(blocked.reading.wait())
    try:
        done, _ = await asyncio.wait(
            [task, reading], timeout=5, return_when=asyncio.FIRST_COMPLETED,
        )
        assert reading in done and not task.done()
        assert session.session_id == db.get_session(session.id)["session_id"] == "original"
        if action == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(session.interrupt(), timeout=2)
            blocked.resume.set()
            assert not (await task)["ok"]
    finally:
        blocked.resume.set()
        reading.cancel()
        await asyncio.gather(task, reading, return_exceptions=True)
    assert len(original.sent) == len(scratch.sent) == 1
    assert len(ack.sent) == int(phase == "ack") and build.call_count == 1 + len(ack.sent)
    blocked.disconnect.assert_awaited()
    session._flush_pending.assert_not_called()
    assert session._pending_messages == [PENDING]
    assert_restored(session)


async def test_large_journal_stays_bounded_on_local_route(make_case, tmp_path):
    session, _, scratch, ack, build = make_case(LOCAL)
    deny_hub(tmp_path)
    for batch in range(20):
        db.add_log(session.id, session.created_at, "text", f"Batch {batch}. " + "Проверено. " * 800)
    db.add_log(session.id, session.created_at, "user_message", "Verify the last batch.", provenance=OPERATOR)
    assert (await compact(session))["ok"]
    assert build.call_count == 2 and all(call.args[1].model == LOCAL for call in build.call_args_list)
    for message in (scratch.sent[0], ack.sent[0]):
        assert "Verify the last batch." in message
        assert len(str(message).encode()) <= 120_000


@pytest.mark.parametrize("model", [GEMINI, HUB])
async def test_deny_hub_cannot_fall_back_to_another_route(make_case, tmp_path, model):
    session, original, scratch, ack, build = make_case(model)
    deny_hub(tmp_path)
    session._record_request_too_large()
    assert not (await compact(session))["ok"]
    assert not original.sent and not scratch.sent and not ack.sent
    build.assert_not_called()
    assert_restored(session)


async def test_scope_revocation_during_connect_prevents_journal_dispatch(make_case, tmp_path):
    session, original, scratch, ack, build = make_case(GEMINI)
    scratch.connect.side_effect = lambda: deny_hub(tmp_path)
    assert not (await compact(session))["ok"]
    scratch.connect.assert_awaited_once()
    scratch.disconnect.assert_awaited()
    assert len(original.sent) == build.call_count == 1
    assert not scratch.sent and not ack.sent
    assert_restored(session)


async def test_unrelated_runtime_keeps_terminal_disposition(make_case):
    session, original, _, _, build = make_case("grok-4.6", runtime="grok")
    assert not (await compact(session))["ok"]
    assert len(original.sent) == 1
    build.assert_not_called()
    assert_restored(session)


async def test_local_recovery_requires_interactive_input(make_case, monkeypatch):
    from app.routes import sessions

    session, original, scratch, ack, build = make_case(LOCAL)
    session._record_request_too_large()
    result = await session.compact()
    await session._await_log_futures()
    assert not result["ok"] and "antigravity_interactive_only" in result["error"]
    assert not original.sent
    build.assert_not_called()
    assert_restored(session)

    # Exercise the dashboard's provenance handoff with an isolated operator session.
    monkeypatch.setattr(sessions.manager, "ensure_loaded", AsyncMock(return_value=session))
    monkeypatch.setenv("DASHBOARD_USER", "operator")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-only")
    cookie = f"session={auth.create_session('operator')}".encode()
    request = Request({"type": "http", "headers": [(b"cookie", cookie)]})
    result = await asyncio.wait_for(sessions.compact_session(
        session.name, sessions.ScopeRequest(scope=session.scope), request,
    ), timeout=5)
    await session._await_log_futures()
    assert result["ok"] and not original.sent
    assert scratch.sent[0].provenance == ack.sent[0].provenance == OPERATOR
