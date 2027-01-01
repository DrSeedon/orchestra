"""Compaction must never write private instructions to the rollback transcript."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from claude_agent_sdk import ClaudeSDKClient
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from app import agentic_compact, db
from app.backend_claude import ClaudeBackend, _RunnerClaudeSDKClient
from app.claude_relay_transport import RelayClaudeSDKClient
from app.events import AgentEvent, MessageProvenance
from app.models import HUB_OPUS_MODEL
from app.session import AgentSession
from tests.test_claude_isolated_profiles import OPUS, PROFILE, PROFILE_OPUS, iso  # noqa: F401


pytestmark = pytest.mark.asyncio
OLD = "00000000-0000-4000-8000-000000000001"
FORK = "00000000-0000-4000-8000-000000000002"
NEW = "00000000-0000-4000-8000-000000000003"
USER = MessageProvenance("user", ("user",))
ORIGINAL = b'{"text":"continue the original task"}\n'


@pytest.fixture
def case(tmp_path, monkeypatch, iso, isolated_hub_env, configured_hub):
    iso.personal_disabled(False)
    assert not iso.write({PROFILE: iso.cfg(allow_agents=True, allow_dashboard=True)})["errors"]
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setenv("AGENTIC_COMPACT_ENABLED", "1")
    monkeypatch.setenv("AGENTIC_COMPACT_TIMEOUT", "5")
    monkeypatch.delenv("ORCHESTRA_COMPACT_SHADOW_ENABLED", raising=False)
    monkeypatch.setattr("app.session._claude_subscription_limit_active", lambda: False)
    db.init_db()
    s = AgentSession(
        id="test", name="test", scope=str(tmp_path), cwd=str(tmp_path), model=HUB_OPUS_MODEL,
        backend_type="claude", session_id=OLD, _last_cost=4.0, _last_cost_cached=2.0,
        _context_cost=3.0, cost_usd=7.0, system_prompt="Resume the task.",
    )
    s._hibernate.schedule = Mock()
    s._wake_durable_message_deliveries = Mock()
    s._refresh_skills = AsyncMock()
    s.on_idle = AsyncMock()
    db.save_session(s._to_db_dict())
    db.add_log(s.id, s.created_at, "user_message", "Continue the original task.", provenance=USER)
    return s


def argv(client):
    return SubprocessCLITransport(prompt="", options=client.options)._build_command()


def transcript(client, sid):
    root = Path(client.options.env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return root / "projects" / "test" / f"{sid}.jsonl"


@pytest.mark.parametrize(("model", "runner", "kind"), [
    (OPUS, False, ClaudeSDKClient), (OPUS, True, _RunnerClaudeSDKClient),
    (HUB_OPUS_MODEL, False, RelayClaudeSDKClient), (PROFILE_OPUS, False, RelayClaudeSDKClient),
])
async def test_cli_fork_resumes_only_in_effective_config_dir(case, monkeypatch, model, runner, kind):
    case.model = model
    if runner:
        monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "claude")
    backend = case._make_backend(resume_session_id=OLD, fork_session=True)
    try:
        client = backend._make_client()
        assert type(client) is kind
        assert client.options.resume == OLD and client.options.fork_session is True
        # Stop each real transport at the command builder, before any process starts.
        command = []
        build = SubprocessCLITransport._build_command

        def capture(transport):
            command.extend(build(transport))
            raise RuntimeError("captured command")

        monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
        monkeypatch.setattr(SubprocessCLITransport, "_build_command", capture)
        with pytest.raises(RuntimeError, match="captured command"):
            await client.connect()
        assert f"--resume={OLD}" in command and "--fork-session" in command
        path = transcript(client, OLD)
        if model != OPUS:
            assert not path.is_relative_to(Path.home() / ".claude")
            personal = Path.home() / ".claude" / "projects" / "test" / path.name
            personal.parent.mkdir(parents=True)
            personal.write_bytes(ORIGINAL)
            assert not backend._resume_transcript_exists()
        path.parent.mkdir(parents=True)
        path.write_bytes(ORIGINAL)
        assert backend._resume_transcript_exists()
    finally:
        await backend.disconnect()


async def test_fork_guards(case):
    with pytest.raises(ValueError):
        case._make_backend(force_fresh=True, fork_session=True)
    with pytest.raises(ValueError):
        case._make_backend(model_override="gpt-5.6-sol", fork_session=True)
    backend = ClaudeBackend(OPUS, case.cwd, fork_session=True)
    try:
        assert "--fork-session" not in argv(backend._make_client())
    finally:
        await backend.disconnect()


async def test_missing_transcript_cannot_start_blank_fork(case):
    backend = case._make_backend(fork_session=True)
    backend._launch_client = AsyncMock()
    with pytest.raises(RuntimeError, match="transcript"):
        await backend.connect()
    backend._launch_client.assert_not_awaited()
    assert backend.session_id == OLD


async def test_transcript_lost_during_connect_never_retries_fresh(case):
    backend = case._make_backend(fork_session=True)
    backend._resume_transcript_exists = Mock(side_effect=[True, False])
    backend._launch_client = AsyncMock(side_effect=RuntimeError("resume failed"))
    with pytest.raises(RuntimeError, match="transcript"):
        await backend.connect()
    backend._launch_client.assert_awaited_once()
    assert backend.resume_failed and backend.session_id == OLD


@pytest.fixture
def stream(case, monkeypatch):
    """Simulate CLI file writes using the actual SDK options and persistent stream."""
    state = SimpleNamespace(clients=[], phases=[], snapshots=[], reject="", reply="ACK",
                            resume_failed=False, costs=[0.1, 0.3, 0.6])

    async def connect(backend):
        client = backend._make_client()
        client.disconnect = AsyncMock()
        client.inbox = asyncio.Queue()
        client.sid = FORK if client.options.fork_session else client.options.resume or NEW
        backend._client = client
        backend.resume_failed = state.resume_failed
        state.clients.append(client)

    async def send(backend, message):
        client = backend._client
        if message.startswith("[PREVIOUS CONTEXT SUMMARY"):
            phase = "ack"
        elif message.endswith("Ordinary request"):
            phase = "normal"
        else:
            phase = ("draft", "audit", "final")[len(state.phases)]
        state.phases.append(phase)
        state.snapshots.append((case.session_id, case._last_cost, case._last_cost_cached,
                                case._context_cost, case.cost_usd))
        with transcript(client, client.sid).open("a") as out:
            print(json.dumps({"text": message}), file=out)
        if phase == "ack":
            client.inbox.put_nowait(AgentEvent("status", metadata={"session_id": client.sid}))
        if state.reject == phase:
            client.inbox.put_nowait(AgentEvent("provider_limit", metadata={"status": "rejected"}))
            return
        backend._session_id = client.sid
        text = state.reply if phase == "ack" else "Task summary"
        cost = 0.2 if phase == "ack" else 4.5 if phase == "normal" else state.costs[len(state.phases) - 1]
        client.inbox.put_nowait(AgentEvent("text", text))
        client.inbox.put_nowait(AgentEvent("turn_end", metadata={
            "ok": phase != "ack" or state.reply != "failed", "stop_reason": "end_turn",
            "num_turns": 1, "session_id": client.sid,
            "provider_cost_cumulative": True, "cost_usd": cost, "cost_unaccounted": cost is None,
            "cached_cost_is_delta": True, "cost_usd_cached": 0.01, "input_tokens": 10,
        }))

    async def events(backend):
        while True:
            yield await backend._client.inbox.get()

    monkeypatch.setattr(ClaudeBackend, "connect", connect)
    monkeypatch.setattr(ClaudeBackend, "send", send)
    monkeypatch.setattr(ClaudeBackend, "events", events)
    return state


async def run_compact(s, stream):
    s._backend = s._make_backend()
    await s._backend.connect()
    old = transcript(stream.clients[0], OLD)
    old.parent.mkdir(parents=True)
    old.write_bytes(ORIGINAL)
    try:
        result = await asyncio.wait_for(s.compact(), 4)
        await s._drain_persist()
        await s._await_log_futures()
        assert old.read_bytes() == ORIGINAL
        stream.clients[0].disconnect.assert_awaited_once()
        fork = stream.clients[1]
        assert fork.options.resume == OLD and "--fork-session" in argv(fork)
        fork.disconnect.assert_awaited_once()
        if not result["ok"]:
            assert s._backend is None
        assert not list(agentic_compact.sandbox_root().glob("compact-*"))
        return result
    finally:
        await s._disconnect_backend()


@pytest.mark.parametrize("model", [OPUS, PROFILE_OPUS, HUB_OPUS_MODEL])
async def test_commit_archives_clean_transcript_and_bills_only_fork_deltas(case, stream, model):
    case.model = model
    db.save_session(case._to_db_dict())
    result = await run_compact(case, stream)
    assert result["ok"] and stream.phases == ["draft", "audit", "final", "ack"]
    assert stream.snapshots == [(OLD, 4, 2, 3, pytest.approx(value)) for value in (7, 7.1, 7.3, 7.6)]
    assert case.session_id == NEW and case.session_id_history[-1]["session_id"] == OLD
    assert case._last_cost == case._context_cost == 0.2
    assert case.cost_usd == pytest.approx(7.8)
    assert case.cost_usd_cached == pytest.approx(0.04)
    assert case.total_input_tokens == 40
    ack = stream.clients[2]
    assert not ack.options.resume and "--fork-session" not in argv(ack)


@pytest.mark.parametrize(("reject", "phases", "bill"), [
    ("audit", ["draft", "audit"], 0.1),
    ("final", ["draft", "audit", "final"], 0.3),
    ("", ["draft", "audit", "final", "ack"], 0.8),
])
async def test_rollback_resumes_original_with_its_own_cost_baseline(case, stream, reject, phases, bill):
    stream.reject = reject
    stream.reply = "bad acknowledgement"
    result = await run_compact(case, stream)
    assert not result["ok"] and stream.phases == phases
    assert result["error"] == ("provider limit during compact audit" if reject else "ack_bad_reply")
    finish, = [e for row in db.get_logs(case.id) if row["type"] == "compact_event"
               and (e := json.loads(row["content"]))["action"] == "finish"]
    assert finish["status"] == "rolled_back" and finish["cost_usd"] == bill
    row = db.get_session(case.id)
    assert case.session_id == row["session_id"] == OLD
    assert row["cost_usd"] == pytest.approx(7 + bill)
    assert not case.session_id_history and not case._compacting
    assert (case._last_cost, case._last_cost_cached, case._context_cost) == (4, 2, 3)
    assert case.cost_usd == pytest.approx(7 + bill)
    try:
        await case.send("Ordinary request", provenance=USER)
        assert await asyncio.wait_for(case.wait_for_turn_completion(), 2)
        normal = stream.clients[-1]
        assert normal.options.resume == OLD and "--fork-session" not in argv(normal)
        assert "compaction" not in transcript(normal, OLD).read_text()
        assert case.cost_usd == pytest.approx(7.5 + bill)
    finally:
        await case._disconnect_backend()
        await case._drain_persist()
        await case._await_log_futures()


@pytest.mark.parametrize("model", [OPUS, PROFILE_OPUS])
async def test_failed_regular_ack_does_not_replace_original_baseline(case, stream, model):
    case.model = model
    db.save_session(case._to_db_dict())
    stream.reply = "failed"
    result = await run_compact(case, stream)
    assert not result["ok"] and not case.session_id_history
    assert case.session_id == db.get_session(case.id)["session_id"] == OLD
    assert (case._last_cost, case._last_cost_cached, case._context_cost) == (4, 2, 3)
    assert case.cost_usd == pytest.approx(7.8)


async def test_resume_failure_never_submits_draft(case, stream):
    stream.resume_failed = True
    result = await run_compact(case, stream)
    assert not result["ok"] and not stream.phases and case.session_id == OLD


async def test_draft_retry_starts_another_fork_and_a_new_counter(case, stream, monkeypatch):
    send = ClaudeBackend.send
    sleep = asyncio.sleep

    async def skip_backoff(seconds, *args, **kwargs):
        return await sleep(0 if seconds == 30 else seconds, *args, **kwargs)

    async def fail_once(backend, message):
        if len(stream.clients) == 2:
            backend._client.inbox.put_nowait(AgentEvent("turn_end", metadata={
                "ok": False, "session_id": FORK, "cost_usd": 0.4,
            }))
            return
        await send(backend, message)

    monkeypatch.setattr(ClaudeBackend, "send", fail_once)
    monkeypatch.setattr(asyncio, "sleep", skip_backoff)
    result = await run_compact(case, stream)
    assert result["ok"] and len(stream.clients) == 4
    second = stream.clients[2]
    assert second.options.resume == OLD and second.options.fork_session
    second.disconnect.assert_awaited_once()
    assert case.cost_usd == pytest.approx(7 + 0.4 + 0.6 + 0.2)


async def test_missing_audit_cost_reconciles_on_final_without_changing_original(case, stream):
    stream.costs[1] = None
    stream.reply = "bad acknowledgement"
    result = await run_compact(case, stream)
    assert not result["ok"] and case.cost_usd == pytest.approx(7.8)
    assert (case._last_cost, case._last_cost_cached, case._context_cost) == (4, 2, 3)


async def test_in_place_acp_rollback_marks_only_next_submitted_prompt(case):
    case.model = "antigravity/gemini-4-carbon-medium"
    case.backend_type = "antigravity"
    case.is_orchestrator = True
    db.save_session(case._to_db_dict())
    messages = []

    async def send(message, *, on_submitted=None):
        messages.append(message.text)
        if on_submitted:
            on_submitted()

    async def events():
        if len(messages) == 1:
            yield AgentEvent("provider_limit", metadata={"status": "rejected"})
        yield AgentEvent("turn_end", metadata={"session_id": OLD, "ok": True, "num_turns": 1})

    backend = SimpleNamespace(send=send, events=events, disconnect=AsyncMock(), resume_failed=False)
    case._backend = backend
    case._ensure_backend = AsyncMock(return_value=backend)
    result = await case.compact(provenance=USER)
    assert not result["ok"] and case.session_id == OLD
    case._backend = backend
    try:
        for text in ("Continue", "Next"):
            await case.send(text, provenance=USER)
            await asyncio.wait_for(case._listen_task, 2)
        _, first, second = messages
        assert "compaction" in first and first.endswith("Continue")
        assert "compaction" not in second and second.endswith("Next")
    finally:
        await case._disconnect_backend()
        await case._drain_persist()
        await case._await_log_futures()
