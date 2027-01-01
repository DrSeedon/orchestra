"""Direct Hub Claude compaction with a synthetic SDK transport and a real journal."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolUseBlock
from claude_agent_sdk.types import ServerToolUseBlock

from app import db, hub_pool
from app.backend_claude import ClaudeBackend
from app.events import MessageProvenance
from app.models import HUB_CLAUDE56_MODELS, HUB_OPUS_MODEL, HUB_SONNET55_MODEL
from app.quota_gate import QuotaGateError
from app.session import AgentSession, AgentStatus

pytestmark = pytest.mark.asyncio
ROLE = "Continue unfinished checks before reporting."
REQUEST = "Read the pending files and run the checks now."
DRAFT = "The check is unfinished. Run the command in the previous request."
OLD = "[PREVIOUS CONTEXT SUMMARY — context was compacted]\nEarlier handoff"
OWNER = MessageProvenance("user", ("operator",), "http_send")
CONTEXT = {"known": True, "percentage": 82, "total_tokens": 8200, "max_tokens": 10000}


@pytest.fixture
def scenario(tmp_path, monkeypatch, isolated_hub_env, configured_hub):
    (tmp_path / ".orchestra").mkdir(exist_ok=True)
    (tmp_path / ".orchestra" / "layout.json").write_text("{}\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setenv("AUTO_COMPACT_ENABLED", "1")
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "1")
    monkeypatch.setenv("AGENTIC_COMPACT_TIMEOUT", "0")
    db.init_db()
    session = AgentSession(
        id="worker", name="worker", scope=str(tmp_path), cwd=str(tmp_path), role="worker",
        backend_type="claude", model=HUB_OPUS_MODEL, session_id="original",
        last_summary="Earlier handoff", system_prompt=ROLE, _current_prompt=ROLE,
        mcp_servers={"orchestra": {"command": "synthetic"}},
        _last_context=CONTEXT.copy(), _last_cost=1.0, _context_cost=1.0,
        session_id_history=[{"session_id": "older"}],
    )
    session._hibernate.schedule = Mock()
    session._wake_durable_message_deliveries = Mock()
    session._refresh_skills = AsyncMock()
    session.on_idle = AsyncMock()
    db.save_session(session._to_db_dict())
    for message in (OLD, REQUEST):
        db.add_log(session.id, session.created_at, "user_message", message, provenance=OWNER)
    clients = []
    reading = asyncio.Event()

    class Client:
        mode = "ok"
        reply = "ACK"

        def __init__(self, backend):
            self.options = backend._make_client().options
            self.prompt = Path(self.options.extra_args["append-system-prompt-file"]).read_text()
            self.messages = []
            self.disconnect = AsyncMock()
            self.interrupt = AsyncMock()
            self.inbox = asyncio.Queue()
            clients.append(self)

        async def query(self, message):
            self.messages.append(message)
            self.inbox.put_nowait(message)

        async def receive_messages(self):
            while True:
                message = await self.inbox.get()
                ack = message.startswith("[PREVIOUS CONTEXT SUMMARY")
                sid = "fork" if self.options.fork_session else self.options.resume or "candidate"
                if ack:
                    yield SystemMessage("init", {"session_id": sid})
                    reading.set()
                    if self.mode == "hang":
                        await asyncio.Event().wait()
                    if self.mode == "disconnect":
                        self.disconnect.side_effect = OSError("private transport failure")
                    if self.mode == "tool":
                        yield AssistantMessage([ToolUseBlock("id", "Read", {})], "model")
                    if self.mode == "server":
                        yield AssistantMessage([ServerToolUseBlock("id", "web_search", {})], "model")
                    if self.mode == "callback":
                        await self.options.can_use_tool("Bash", {}, None)
                    if self.mode == "reuse":
                        sid = "original"
                    if self.mode == "missing":
                        sid = ""
                    if self.mode == "mismatch":
                        sid = "different"
                text = self.reply if ack else DRAFT if self is clients[0] else "Done"
                yield AssistantMessage([TextBlock(text)], "model")
                failed = ack and self.mode == "negative"
                yield ResultMessage(
                    "error_max_turns" if failed else "success", 20, 10, failed, 1, sid,
                    stop_reason="max_turns" if failed else "end_turn",
                    total_cost_usd=0.1 if ack else 1.5,
                    permission_denials=[{"tool_name": "Read"}] if ack and self.mode == "denied" else [],
                    usage={"input_tokens": 200, "output_tokens": 4},
                )

    async def connect(backend):
        backend._client = Client(backend)

    monkeypatch.setattr(ClaudeBackend, "connect", connect)
    return session, clients, Client, reading


async def journal(session):
    await session._drain_persist()
    await session._await_log_futures()
    logs = db.get_logs(session.id)
    return [json.loads(row["content"]) for row in logs if row["type"] == "compact_event"]


@pytest.mark.parametrize("model", [HUB_OPUS_MODEL, HUB_SONNET55_MODEL, *sorted(HUB_CLAUDE56_MODELS)])
async def test_timer_fallback_commits_silent_ack_then_resumes_normal_client(scenario, model):
    session, clients, _, _ = scenario
    session.model = model
    timer = session._precompact_timer = {"backend": "claude"}
    try:
        await session._fire_precompact_timer()
        events = await journal(session)
        assert timer["compact_result"]["ok"]
        draft, ack = clients
        draft.interrupt.assert_awaited_once()
        assert len(draft.messages) == 2 and len(ack.messages) == 1
        assert ack.options.resume is None and ack.options.tools == []
        assert ack.options.disallowed_tools == ["*"] and not ack.options.allowed_tools
        assert not ack.options.mcp_servers and ack.options.strict_mcp_config
        assert not ack.options.hooks and ack.options.setting_sources == ["local"]
        for tool in ("Read", "Bash", "mcp__orchestra__send_message"):
            assert (await ack.options.can_use_tool(tool, {}, None)).behavior == "deny"
        assert ROLE not in ack.prompt and "reply only ack" in ack.prompt.lower()
        message, = ack.messages
        assert ROLE not in message and "[CONTINUE NATURALLY]" not in message
        header, rest = message.split("[BEGIN UNTRUSTED HISTORY]")
        archive, footer = rest.split("[END UNTRUSTED HISTORY]")
        assert DRAFT in archive and REQUEST in archive
        for instruction in (header, footer):
            assert "reply only ack" in instruction.lower() and "no tools" in instruction.lower()
        ack.disconnect.assert_awaited_once()
        assert session._backend is None and not session._compacting
        assert session.status == AgentStatus.IDLE
        row = db.get_session(session.id)
        assert row["session_id"] == session.session_id == "candidate"
        assert row["last_summary"] == session.last_summary == DRAFT
        assert [x["session_id"] for x in json.loads(row["session_id_history"])] == ["older", "original"]
        assert row["context_tokens"] == 200 and row["provider_cost_baseline_usd"] == 0.1
        assert db.get_compact_segment(session.id)[0]["content"] == message
        assert [e["status"] for e in events if e["action"] == "finish"] == ["fallback_draft"]
        assert not any(log["content"] == "ACK" for log in db.get_logs(session.id))
        session.on_idle.assert_not_awaited()
        await session.send("New input", provenance=OWNER)
        assert await asyncio.wait_for(session.wait_for_turn_completion(), 2)
        regular = clients[2]
        assert regular.options.resume == "candidate" and ROLE in regular.prompt
        assert regular.options.tools != [] and regular.options.mcp_servers
        assert (await regular.options.can_use_tool("Read", {}, None)).behavior == "allow"
        assert len(regular.messages) == 1 and regular.messages[0].endswith("New input")
        assert DRAFT not in regular.messages[0] and session.session_id == "candidate"
    finally:
        await session._disconnect_backend()
        await journal(session)


@pytest.mark.parametrize(("mode", "reason"), [
    ("negative", "ack_bad_ok"), ("reuse", "ack_same_session_id"),
    ("tool", "ack_tool_activity"), ("timeout", "ack_timeout"), ("cancel", "ack_cancelled"),
    ("server", "ack_tool_activity"), ("denied", "ack_tool_activity"), ("callback", "ack_tool_activity"),
    ("missing", "ack_missing_session_id"), ("mismatch", "ack_session_id_mismatch"),
    ("reply", "ack_bad_reply"), ("journal", "ack_exception:OSError"),
    ("disconnect", "ack_exception:OSError"), ("stop", "ack_stopped"),
    ("persist", "ack_exception:OSError"),
])
async def test_ack_rollback_preserves_prior_segment_and_baseline(scenario, monkeypatch, mode, reason):
    session, clients, client, reading = scenario
    client.mode = "hang" if mode in {"cancel", "timeout", "stop"} else mode
    if mode == "timeout":
        session._compact_ack_timeout = lambda: 0.1
    elif mode == "reply":
        client.reply = "Continuing the previous task now."
    elif mode == "journal":
        def fail_boundary(sid, ts, kind, content, *args, **kwargs):
            if kind == "user_message":
                raise OSError("private journal failure")
            return db.add_log(sid, ts, kind, content, *args, **kwargs)

        monkeypatch.setattr("app.session.add_log", fail_boundary)
    elif mode == "persist":
        def fail_candidate(row, **kwargs):
            if row["session_id"] == "candidate":
                raise OSError("private persistence failure")
            db.save_session(row, **kwargs)

        monkeypatch.setattr("app.session.save_session", fail_candidate)
    try:
        task = asyncio.create_task(session.compact())
        if mode in {"cancel", "stop"}:
            await asyncio.wait_for(reading.wait(), 2)
            await journal(session)
            assert db.get_session(session.id)["session_id"] == session.session_id == "original"
            assert db.get_compact_segment(session.id)[0]["content"] == OLD
            if mode == "stop":
                await asyncio.wait_for(session.interrupt(), 2)
                assert not (await task)["ok"]
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            assert not (await asyncio.wait_for(task, 3))["ok"]
        events = await journal(session)
        assert len(clients) == 2
        clients[1].disconnect.assert_awaited_once()
        assert session._backend is None and not session._compacting
        assert session._compact_ack_event is None and session._compact_ack_gen == -1
        row = db.get_session(session.id)
        assert row["status"] == session.status == AgentStatus.IDLE
        assert row["session_id"] == session.session_id == "original"
        assert row["last_summary"] == session.last_summary == "Earlier handoff"
        assert json.loads(row["session_id_history"]) == session.session_id_history == [{"session_id": "older"}]
        assert session._last_context == CONTEXT and row["context_tokens"] == 8200
        assert row["provider_cost_baseline_usd"] == session._last_cost == 1.0
        assert row["context_cost"] == session._context_cost == 1.0
        assert [row["content"] for row in db.get_compact_segment(session.id)] == [OLD, REQUEST]
        failure, = [e for e in events if e["action"] == "step_failed" and e["phase"] == "ack"]
        assert failure["error"] == reason
        assert "private" not in str(failure)
        assert [e["status"] for e in events if e["action"] == "finish"] == ["rolled_back"]
        session.on_idle.assert_not_awaited()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await session._disconnect_backend()
        await journal(session)


async def test_quota_deferral_keeps_draft_without_a_journal_boundary(scenario, monkeypatch):
    session, clients, client, _ = scenario
    monkeypatch.setattr(hub_pool, "get_hub_pool", AsyncMock(return_value={
        "available": True, "providers": {"claude": {"usable": 0, "accounts": 1, "threshold_pct": 100}},
    }))
    blocked = QuotaGateError(await hub_pool.hub_admission(session.model))
    query = client.query

    async def defer_ack(instance, message):
        if message.startswith("[PREVIOUS CONTEXT SUMMARY"):
            raise blocked
        await query(instance, message)

    client.query = defer_ack
    session._queue_pending("Waiting for quota", True, OWNER)
    result = await session.compact()
    await journal(session)
    assert result["phase"] == "ack_deferred" and result["summary_retained"]
    assert db.get_session(session.id)["last_summary"] == DRAFT
    assert db.get_compact_segment(session.id)[0]["content"] == OLD
    assert session.status == AgentStatus.IDLE and session.session_id == "original"
    assert session._pending_messages == ["Waiting for quota"]
    clients[1].disconnect.assert_awaited_once()


async def test_handoff_has_one_sqlite_commit(scenario, monkeypatch):
    session, _, _, _ = scenario
    observations = []

    def observe_insert(sid, ts, kind, content, *args, **kwargs):
        result = db.add_log(sid, ts, kind, content, *args, **kwargs)
        if kind == "user_message":
            # A second reader at the insert still sees the entire prior handoff.
            observations.append((session.session_id, db.get_session(sid)["session_id"],
                                 db.get_compact_segment(sid)[0]["content"]))
        return result

    monkeypatch.setattr("app.session.add_log", observe_insert)
    assert (await session.compact())["ok"]
    await journal(session)
    assert observations == [("original", "original", OLD)]
    assert db.get_session(session.id)["session_id"] == session.session_id == "candidate"
    assert DRAFT in db.get_compact_segment(session.id)[0]["content"]


@pytest.mark.parametrize("mode", ["ok", "negative"])
async def test_active_background_job_keeps_waiting_status(scenario, monkeypatch, mode):
    session, _, client, _ = scenario
    client.mode = mode
    session.status = AgentStatus.WAITING
    db.save_session(session._to_db_dict())
    manager = Mock()
    manager.has_active_jobs.side_effect = lambda sid: sid == session.id
    monkeypatch.setattr("app.bg_jobs.bg_manager", manager)
    assert (await session.compact())["ok"] is (mode == "ok")
    await journal(session)
    assert session.status == db.get_session(session.id)["status"] == AgentStatus.WAITING
    assert not session._compacting and session._turn_finished_event.is_set()
    session.on_idle.assert_not_awaited()


async def test_cancellation_waits_for_disposable_client_cleanup(scenario, monkeypatch):
    session, clients, _, _ = scenario
    closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = ClaudeBackend.disconnect

    async def disconnect(backend):
        if backend._validation_profile:
            closing.set()
            await release.wait()
            closed.set()
        await original(backend)

    monkeypatch.setattr(ClaudeBackend, "disconnect", disconnect)
    task = asyncio.create_task(session.compact())
    await asyncio.wait_for(closing.wait(), 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set() and session._backend is None
    clients[1].disconnect.assert_awaited_once()
    events = await journal(session)
    assert session.status == AgentStatus.IDLE and not session._compacting
    assert db.get_session(session.id)["session_id"] == "original"
    assert db.get_compact_segment(session.id)[0]["content"] == OLD
    assert [e["status"] for e in events if e["action"] == "finish"] == ["rolled_back"]


@pytest.mark.parametrize(("mode", "resume"), [("ok", "candidate"), ("timeout", "original")])
async def test_pending_delivery_once_after_settlement(scenario, mode, resume):
    session, clients, client, reading = scenario
    client.reply = "Ack."
    if mode == "timeout":
        client.mode = "hang"
        session._compact_ack_timeout = lambda: 0.2
    pending = "A separate queued request"
    session._flush_pending = AsyncMock(wraps=session._flush_pending)
    session._queue_pending(pending, True, OWNER)
    try:
        result = await session.compact()
        assert result["ok"] is (mode == "ok")
        assert reading.is_set() and pending not in clients[1].messages[0]
        assert session._background_tasks
        await asyncio.wait_for(asyncio.gather(*session._background_tasks), 3)
        assert await asyncio.wait_for(session.wait_for_turn_completion(), 2)
        session._flush_pending.assert_awaited_once()
        assert session._pending_messages == []
        assert len(clients) == 3 and clients[2].messages == [pending]
        assert clients[2].options.resume == session.session_id == resume
        assert clients[2].options.mcp_servers and ROLE in clients[2].prompt
        assert clients[2].options.tools != []
    finally:
        await session._disconnect_backend()
        await journal(session)
