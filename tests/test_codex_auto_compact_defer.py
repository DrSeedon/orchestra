"""Automatic Codex compaction at native turn and transport boundaries, offline."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.backend_codex import CodexBackend
from app.events import MessageProvenance
from app.session import AgentSession, AgentStatus
from tests.test_codex_compact_delivery_1150 import usage
from tests.test_codex_compact_state import THREAD, compact, h, make_session, offline, start, terminal


@pytest.fixture
def session(h, monkeypatch):
    monkeypatch.setenv("AUTO_COMPACT_ENABLED", "1")
    monkeypatch.setattr("app.checklists.set_clock", Mock())
    s = make_session(h)
    s._spawn_bg = h.task
    s._last_context.update(known=True, total_tokens=80000, percentage=80)
    h.backend._model_context_window = 100000
    return s


def errors(s):
    return [c.args[1] for c in s._log.call_args_list if c.args[0] == "error"]


def assert_skipped(s, h):
    assert not errors(s)
    assert h.outgoing.empty()
    assert not (s._overflow_compact_scheduled or s._compacting)
    assert not h.backend.compact_pending
    assert s._codex_pre_limit_retry_at == 0
    assert s._last_context["total_tokens"] == 80000


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["active", "starting", "closed", "dead", "uninitialized",
                                       "closing", "detached", "reader_failed", "writer_closed"])
async def test_busy_or_unavailable_pre_limit(session, h, condition):
    b = h.backend
    if condition == "active":
        b._active_turn_id = "older"
    elif condition == "starting":
        b._starting_user_turn = []
    elif condition == "closed":
        b._stdout_closed = True
    elif condition == "dead":
        b._proc.returncode = 1
    elif condition == "uninitialized":
        b._thread_id = None
    elif condition == "closing":
        b._disconnecting = True
    elif condition == "detached":
        b._detached = True
    elif condition == "reader_failed":
        b._reader_failure = OSError("pipe")
    else:
        b._proc.stdin.is_closing = lambda: True
    session._turns.schedule_context_compaction(80)
    if h.tasks:
        await h.result(h.tasks[-1])
    assert_skipped(session, h)
    b._verify_access.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["timer", "critical", "before_send"])
async def test_recheck_after_access(session, h, trigger):
    async def close():
        h.backend._stdout_closed = True

    h.backend._verify_access.side_effect = close
    if trigger == "timer":
        session._precompact_timer = {"backend": "codex", "min_context_pct": 30}
        await session._fire_precompact_timer()
    elif trigger == "critical":
        await session._auto_compact(delay_seconds=0)
    else:
        assert session._turns._compact_codex_before_limit(before_send=True)
        await h.result(h.tasks[-1])
        session._wake_durable_message_deliveries.assert_called_once()
    h.backend._verify_access.assert_awaited_once()
    assert_skipped(session, h)


@pytest.mark.asyncio
@pytest.mark.parametrize("relay", [False, True])
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("critical", [False, True])
async def test_runner_ack_after_turn_end_precedes_compact(
    session, h, relay, stop, critical, monkeypatch, tmp_path,
):
    s, b = session, h.backend
    if relay:
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
        monkeypatch.setenv("T3_VPS_ROOT", str(tmp_path))
        s.model = "hub-gpt-6.3-astra"
        b._relay_spec = CodexBackend(s.model, str(tmp_path))._relay_spec
        assert b._relay_spec
    s.status = AgentStatus.RUNNING
    if critical:
        # The generic critical threshold can precede the configured native limit.
        b._loaded_context_window = 200000
        s._last_context["auto_compact_threshold"] = 80000
    s._turns.settle_turn_mailbox = AsyncMock()
    b._active_turn_id = "user-turn"
    b._pending_runner_ack = ("user-turn", 1, None)
    held, release = asyncio.Event(), asyncio.Event()

    async def ack(*args, **kwargs):
        held.set()
        await release.wait()

    async def write(data, **kwargs):
        b._proc.stdin.write(data)

    b._active_runner_turn_id = "user-turn"
    b._remote_proc = SimpleNamespace(
        ack=ack, write=write, returncode=None, consume_stdout_line=lambda _: (None, None, None),
    )

    def handle(event):
        if event.type == "turn_end":
            s.status = AgentStatus.IDLE
            s._turns.schedule_context_compaction(80)

    s._handle_event = handle
    s._listen_task = h.task(s._turn_event_loop())
    await h.deliver(terminal(turn="user-turn"))
    await asyncio.wait_for(held.wait(), 0.5)
    assert b.turn_settling and h.outgoing.empty()
    assert not errors(s)
    if stop:
        await asyncio.wait_for(s.interrupt(), 0.5)
    release.set()
    await h.result(s._listen_task)
    if stop:
        await h.result(h.tasks[-1])
        assert_skipped(s, h)
        return
    assert not errors(s)
    request = await h.request("thread/compact/start")
    await h.ack(request)
    await h.deliver(start(), usage(), compact(), terminal())
    await h.result(h.tasks[-1])
    assert s._last_context["total_tokens"] == 1200
    assert not (s._compacting or s._overflow_compact_scheduled)
    assert h.outgoing.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["active", "starting", "stop", "thread", "transport", "context",
                                    "new_turn", "backend", "draining", "last_tick"])
async def test_stale_after_admission_never_submits(session, h, change, monkeypatch):
    s, b = session, h.backend

    async def verify():
        if change == "active":
            b._active_turn_id = "next"
        elif change == "starting":
            b._starting_user_turn = []
        elif change == "stop":
            await s.interrupt()
        elif change == "thread":
            b._thread_id = "another-thread"
        elif change == "transport":
            b._transport_generation += 1
        elif change == "context":
            b._context_generation += 1
        elif change == "new_turn":
            s._turn_gen += 1
        elif change == "backend":
            s._backend = None
        elif change == "draining":
            monkeypatch.setattr("app.session._is_draining", lambda: True)
        else:
            asyncio.get_running_loop().call_soon(setattr, b, "_stdout_closed", True)

    b._verify_access.side_effect = verify
    s._turns.schedule_context_compaction(80)
    await h.result(h.tasks[-1])
    assert_skipped(s, h)
    s._wake_durable_message_deliveries.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["closed", "active", "cold"])
async def test_critical_and_timer_skip_without_connecting(session, h, condition):
    s = session
    if condition == "cold":
        s._backend = None
    elif condition == "active":
        h.backend._active_turn_id = "existing-turn"
    else:
        h.backend._stdout_closed = True
    s._last_context["known"] = False  # pre-limit measurement unavailable
    s._turns.schedule_context_compaction(96)
    await h.result(h.tasks[-1])
    s._last_context["known"] = True
    s._precompact_timer = {"backend": "codex", "min_context_pct": 30}
    await s._fire_precompact_timer()
    s._ensure_backend.assert_not_awaited()
    assert_skipped(s, h)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["closed", "active"])
async def test_manual_remains_an_explicit_failure(session, h, condition):
    if condition == "closed":
        h.backend._stdout_closed = True
    else:
        h.backend._active_turn_id = "user"
    result = await session.compact()
    assert not result["ok"] and result["mode"] == "native"
    assert result["error"] and errors(session)
    assert h.outgoing.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["denial", "rpc", "eof"])
async def test_real_failures_are_reported(session, h, failure):
    if failure == "denial":
        h.backend._verify_access.side_effect = PermissionError("access denied")
    session._turns.schedule_context_compaction(80)
    task = h.tasks[-1]
    if failure != "denial":
        request = await h.request("thread/compact/start")
        if failure == "rpc":
            await h.deliver({"id": request, "error": {
                "code": -32000, "message": "cannot compact Codex context during an active turn",
            }})
        else:
            h.stream.feed_eof()
    await h.result(task)
    assert errors(session)
    assert session._codex_pre_limit_retry_at > 0
    assert not h.backend.compact_pending
    assert not (session._overflow_compact_scheduled or session._compacting)


@pytest.mark.asyncio
async def test_unresolved_owner_survives_automatic_trigger(session, h):
    task = h.task(session.compact())
    request = await h.request("thread/compact/start")
    await h.ack(request)
    await h.deliver(start())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.backend.compact_pending
    session._turns.schedule_context_compaction(80)
    assert not session._overflow_compact_scheduled
    assert h.outgoing.empty()
    await h.deliver(usage(), compact(), terminal())
    assert session._last_context["total_tokens"] == 1200


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_closed_before_send_resumes_once_without_compact_loop(session, h, monkeypatch, queued):
    from app.live_broker import broker
    monkeypatch.setattr(broker, "publish", Mock())
    monkeypatch.setattr("app.timers.cancel_for_owner_reply", lambda *a, **kw: 0)
    s, b = session, h.backend
    s._is_orchestrator = True
    s._notify_scope_running = AsyncMock()
    s._attach_pending_facts = lambda message: (message, [])
    s._ensure_backend = AgentSession._ensure_backend.__get__(s)
    s._turn_event_loop = AsyncMock()
    s._on_task_done = Mock()
    delivery = SimpleNamespace(allow_running=True, before_submit=AsyncMock(), mark_submitted=AsyncMock(),
                               delivery_id="receipt")
    provenance = MessageProvenance(origin="user", senders=("user",))

    async def reconnect():
        assert b.session_id == THREAD
        b._stdout_closed = False

    b.connect = AsyncMock(side_effect=reconnect)
    if queued:
        await s.send("queued", provenance=provenance)
        assert s._overflow_compact_scheduled and s._pending_messages == ["queued"]
        task = h.tasks[-1]
        b._stdout_closed = True
        await h.result(task)
        assert not s._overflow_compact_scheduled
        s._wake_durable_message_deliveries.assert_called_once()
        flushes = [t for t in h.tasks if "_flush_pending" in t.get_coro().__qualname__]
        assert len(flushes) == 1
        sending = flushes[0]
    else:
        b._stdout_closed = True
        sending = h.task(s.send("receipt", provenance=provenance, delivery=delivery))
    request = await h.request("turn/start")
    await h.ack(request, {"turn": {"id": "next"}})
    await h.result(sending)
    await h.result(s._listen_task)
    if not queued:
        delivery.mark_submitted.assert_awaited_once_with(provider_ref="next")
        s._wake_durable_message_deliveries.assert_not_called()
    b.connect.assert_awaited_once()
    assert not s._pending_messages and h.outgoing.empty()
    assert not (s._overflow_compact_scheduled or s._compacting or s._codex_pre_limit_retry_at)


@pytest.mark.asyncio
async def test_decline_wakes_after_current_delivery_runner_exits(session, h, monkeypatch):
    from app import message_deliveries

    s = session
    s._wake_durable_message_deliveries = AgentSession._wake_durable_message_deliveries.__get__(s)
    release = asyncio.Event()
    runner = h.task(release.wait())
    monkeypatch.setattr(message_deliveries, "_target_runner_tasks", {s.id: runner})
    wake = Mock()
    monkeypatch.setattr(message_deliveries, "ensure_target_runner", wake)
    s._turns._compact_codex_before_limit(before_send=True)
    h.backend._stdout_closed = True
    await h.result(h.tasks[-1])
    assert_skipped(s, h)
    wake.assert_not_called()
    release.set()
    await h.result(runner)
    wake.assert_called_once_with(s.id)
    s._turns._compact_codex_before_limit(before_send=True)
    assert not s._overflow_compact_scheduled


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [False, True])
async def test_closed_pipe_before_process_exit_reconnects_same_thread_on_send(h, monkeypatch, writer):
    b = h.backend
    if writer:
        b._proc.stdin.is_closing = lambda: True
    else:
        b._stdout_closed = True
    b._disconnect_direct = AsyncMock()
    b._build_env = Mock(return_value={})
    b._codex_command = Mock(return_value=["offline"])
    b._use_runner = Mock(return_value=False)
    b.new_child_pipes = Mock(return_value=(None,) * 4)
    b._read_stdout = b._drain_stderr = b._notify = AsyncMock()
    b._request = AsyncMock(side_effect=[
        {}, {"thread": {"id": THREAD}}, {}, {"turn": {"id": "next"}},
    ])
    b.connect = b._connect_unlocked
    monkeypatch.setattr("app.backend_codex.RuntimeProcessGroup.create", lambda **kw: (None, "offline"))
    monkeypatch.setattr("app.agent_cgroups.agent_process_options", lambda *args: {})
    fresh = SimpleNamespace(returncode=None, stdin=object(), stdout=asyncio.StreamReader())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=fresh))
    await b.send("continue")
    b._disconnect_direct.assert_awaited_once()
    calls = b._request.await_args_list
    assert [c.args[0] for c in calls] == [
        "initialize", "thread/resume", "config/mcpServer/reload", "turn/start",
    ]
    assert calls[1].args[1]["threadId"] == calls[3].args[1]["threadId"] == THREAD


@pytest.mark.asyncio
async def test_new_generation_before_scheduled_start(session, h):
    session._turns.schedule_context_compaction(80)
    session._turn_gen += 1
    await h.result(h.tasks[-1])
    assert_skipped(session, h)
    h.backend._verify_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_before_send_preserves_steer(session, h, monkeypatch):
    monkeypatch.setattr("app.timers.cancel_for_owner_reply", lambda *a, **kw: 0)
    s, b = session, h.backend
    s.status = AgentStatus.RUNNING
    s._is_orchestrator = True
    b._active_turn_id = "live"
    provenance = MessageProvenance(origin="user", senders=("user",))
    delivery = SimpleNamespace(allow_running=True, before_submit=AsyncMock(), mark_submitted=AsyncMock(),
                               delivery_id="steer", message_kind="direct")
    sending = h.task(s.send("steer", provenance=provenance, delivery=delivery))
    request = await h.request("turn/steer")
    await h.ack(request, {"turnId": "live"})
    await h.result(sending)
    delivery.mark_submitted.assert_awaited_once()
    assert not s._pending_messages
    assert_skipped(s, h)


@pytest.mark.asyncio
async def test_settlement_timeout_releases_barrier_and_flushes_on_close(session, h, monkeypatch):
    s, b = session, h.backend
    release = asyncio.Event()
    s._listen_task = h.task(release.wait())
    b._events_active = True
    s._pending_messages = ["waiting"]
    s._flush_pending = AsyncMock()

    async def timeout(tasks, *, timeout):
        assert tasks == {s._listen_task} and 0 < timeout <= 5
        return set(), tasks

    monkeypatch.setattr(asyncio, "wait", timeout)
    s._turns.schedule_context_compaction(80)
    await h.result(h.tasks[-1])
    assert_skipped(s, h)
    assert not s._listen_task.cancelled()
    s._flush_pending.assert_not_called()
    b._events_active = False
    release.set()
    await h.result(s._listen_task)
    await h.result(h.tasks[-1])
    s._flush_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_autocompact_cannot_publish_after_transport_replacement(session, h):
    session._turns.schedule_context_compaction(80)
    task = h.tasks[-1]
    request = await h.request("thread/compact/start")
    await h.ack(request)
    await h.deliver(start())
    # Advance the transport after the reader resolves the caller's result.
    h.backend._compact_future.add_done_callback(
        lambda _: setattr(h.backend, "_transport_generation", 1),
    )
    h.stream.feed_data(b"".join(
        (json.dumps(item) + "\n").encode() for item in (usage(), compact(), terminal())
    ))
    await h.result(task)
    assert errors(session)
    assert not session._compacting and not session._overflow_compact_scheduled
    assert session._last_context["total_tokens"] == 80000
    assert not session._codex_pre_limit_retry_at


@pytest.mark.asyncio
async def test_cancel_before_first_step_releases_delivery_barrier(session, h):
    session._turns._compact_codex_before_limit(before_send=True)
    task = h.tasks[-1]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_skipped(session, h)
    session._wake_durable_message_deliveries.assert_called_once()
