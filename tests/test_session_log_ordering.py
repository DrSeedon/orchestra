"""Real SQLite journal, SSE and workflow confirmation with controlled writer ordering."""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import db, session as sessions
from app.events import AgentEvent
from app.live_broker import broker
from app.routes import sessions as routes
from app.session import AgentSession, AgentStatus
from tests.test_workflow_candidates import ANSWER, PATH, site

pytestmark = pytest.mark.asyncio


def terminal(reason="end_turn"):
    return AgentEvent("turn_end", metadata={
        "ok": reason == "end_turn", "stop_reason": reason, "num_turns": 1,
    })


@pytest.fixture
def worker(tmp_path, monkeypatch):
    s = AgentSession(id="child", name="child", scope=str(tmp_path), cwd=str(tmp_path))
    db.init_db()
    if not db.get_session(s.id):
        db.save_session(s._to_db_dict())
    s.status = AgentStatus.RUNNING
    s._turns.bump_turn_gen()
    s._wake_durable_message_deliveries = lambda: None
    s._hibernate.schedule = lambda: None
    s._spawn_bg = lambda coro: coro.close()
    s._turns.after_turn_idle_actions = lambda *a, **kw: None
    monkeypatch.setattr("app.bg_jobs.bg_manager", None)
    monkeypatch.setattr(routes.manager, "get_session_id", lambda *a: s.id)
    monkeypatch.setattr(routes.manager, "get", lambda sid: s)
    return s


class Gate:
    """Hold one writer before INSERT. A second worker can finish any overtaking writes."""

    def __init__(self, monkeypatch, pool):
        loop = asyncio.get_running_loop()
        main = threading.get_ident()
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.kind = "text"
        self.committed = []
        self.pool = pool
        original = sessions.add_log

        def write(sid, ts, kind, content, *args, **kwargs):
            assert threading.get_ident() != main
            label = "end" if content.startswith("turn ended (") else kind
            if sid == "child" and label == self.kind:
                loop.call_soon_threadsafe(self.started.set)
                assert self.release.wait(5)
            row_id = original(sid, ts, kind, content, *args, **kwargs)
            if sid == "child":
                self.committed.append(label)
            return row_id

        monkeypatch.setattr(sessions, "add_log", write)
        monkeypatch.setattr(sessions, "_db_executor", lambda: pool)

    async def fence(self):
        await asyncio.wait_for(self.started.wait(), 2)
        # With one worker held, the other visits this sentinel only after all
        # operations already submitted to the pool. No timing/sleep assumption.
        await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(self.pool, int), 2)


@pytest_asyncio.fixture
async def gate(monkeypatch):
    with ThreadPoolExecutor(max_workers=2) as pool:
        gate = Gate(monkeypatch, pool)
        try:
            yield gate
        finally:
            gate.release.set()


async def run_turn(s, gate, events, *, persistent=False, cancel=False, other=None):
    handled = asyncio.Event()
    handle = s._handle_event
    observed = []

    def dispatch(event):
        result = handle(event)
        if event.type == "turn_end":
            handled.set()
        return result

    async def stream():
        for event in events:
            yield event

    def snapshot(*args):
        observed.append((s.status, list(gate.committed)))

    s._handle_event = dispatch
    s._backend = SimpleNamespace(events=stream)
    s._persist = snapshot
    listener = asyncio.create_task(s._persistent_event_loop() if persistent else s._turn_event_loop())
    try:
        await asyncio.wait_for(handled.wait(), 2)
        await gate.fence()
        if other is not None:
            other._log("text", "independent")
            await asyncio.wait_for(other._await_log_futures(), 2)
            assert db.get_logs(other.id)[-1]["content"] == "independent"
        if cancel:
            listener.cancel()
            await asyncio.sleep(0)
        pending = s.status, s._turn_finished_event.is_set(), list(gate.committed)
    finally:
        gate.release.set()
        await asyncio.wait_for(listener, 3)
        await s._await_log_futures()
        await s._drain_persist()
    assert not s._log_futures
    return pending, observed


async def test_delayed_reply_precedes_end_in_sqlite_sse_and_candidate(site, worker, gate, monkeypatch):
    cleared = []
    monkeypatch.setattr(broker, "clear_live", lambda sid: cleared.append(list(gate.committed)))
    pending, observed = await run_turn(worker, gate, [AgentEvent("text", ANSWER), terminal()])
    with db._conn() as connection:
        anchor, = connection.execute("SELECT user_log_id FROM initial_deliveries").fetchone()
    rows = db.get_logs(worker.id, after_id=anchor)
    text_id = next(r["id"] for r in rows if r["type"] == "text")
    end_id = next(r["id"] for r in rows if r["content"].startswith("turn ended ("))
    response = await site.client.post(PATH, json=site.claim)
    assert (text_id < end_id, response.status_code) == (True, 200), (text_id, end_id, response.text)
    assert pending == (AgentStatus.RUNNING, False, [])
    assert cleared and all(snapshot[0] == "text" and snapshot[-1] == "end" for snapshot in cleared)
    assert observed[-1] == (AgentStatus.IDLE, gate.committed)
    assert worker._turn_finished_event.is_set()

    request = SimpleNamespace(is_disconnected=AsyncMock(side_effect=[False, True]))
    stream = await routes.stream_session_logs(site.name, site.scope, request, after_id=anchor)
    frames = [json.loads(line.removeprefix("data: ")) async for line in stream.body_iterator]
    assert [row["id"] for row in frames if row.get("id") in (text_id, end_id)] == [text_id, end_id]


@pytest.mark.parametrize("persistent", [False, True])
async def test_fifo_burst_and_independent_session(worker, gate, persistent):
    gate.kind = "thinking"
    call = {"tool_use_id": "call", "tool_name": "read"}
    events = [AgentEvent("thinking", "plan"), AgentEvent("tool_use", "read", metadata=call),
              AgentEvent("tool_result", "done", metadata=call), AgentEvent("text", ANSWER), terminal()]
    other = AgentSession(id="owner", name="parent", cwd=worker.cwd, scope=worker.scope)
    db.save_session(other._to_db_dict())
    pending, _ = await run_turn(worker, gate, events, persistent=persistent, other=other)
    assert pending == (AgentStatus.RUNNING, False, [])
    assert [k for k in gate.committed if k != "status"] == ["thinking", "tool", "tool_result", "text", "end"]


@pytest.mark.parametrize("reason,cancel", [("provider_error", False), ("cancelled", False), ("end_turn", True)])
async def test_terminal_commit_before_idle_even_on_error_or_cancellation(worker, gate, reason, cancel):
    gate.kind = "end"
    pending, observed = await run_turn(worker, gate, [AgentEvent("text", ANSWER), terminal(reason)], cancel=cancel)
    assert pending[0:2] == (AgentStatus.RUNNING, False)
    assert pending[2][0] == "text" and "end" not in pending[2]
    assert observed == [(AgentStatus.IDLE, gate.committed)]
    assert gate.committed[-1] == "end"


async def test_lock_retry_keeps_its_slot_and_permanent_loss_blocks_success(worker, monkeypatch):
    original = sessions.add_log
    attempts = []

    def write(sid, ts, kind, content, *args, **kwargs):
        attempts.append(kind)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        if kind == "thinking":
            raise RuntimeError("disk unavailable")
        return original(sid, ts, kind, content, *args, **kwargs)

    monkeypatch.setattr(sessions, "add_log", write)
    worker._handle_event(AgentEvent("text", "first"))
    worker._handle_event(AgentEvent("thinking", "lost"))
    worker._handle_event(AgentEvent("text", "second"))
    worker._handle_event(terminal())
    await worker._await_log_futures()
    await worker._drain_persist()
    assert attempts[:4] == ["text", "text", "thinking", "text"]
    assert worker.status == AgentStatus.INTERRUPTED
    assert not any(row["content"].startswith("turn ended (") for row in db.get_logs(worker.id))
    assert [row["content"] for row in db.get_logs(worker.id) if row["type"] == "text"] == ["first", "second"]
    worker._turns.bump_turn_gen()
    worker.status = AgentStatus.RUNNING
    worker._handle_event(AgentEvent("text", "recovered"))
    worker._handle_event(terminal())
    await worker._await_log_futures()
    await worker._drain_persist()
    assert worker.status == AgentStatus.IDLE
    assert db.get_logs(worker.id)[-1]["content"].startswith("turn ended (")


async def test_cancelled_observer_and_shutdown_leave_writes_intact(worker, gate, monkeypatch):
    from app import deps, limit_wake

    monkeypatch.setattr(deps.manager, "sessions", {worker.id: worker})
    worker._log("text", ANSWER)
    try:
        await gate.fence()
        observer = asyncio.create_task(limit_wake._drain_pending_session_writes())
        await asyncio.sleep(0)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        stop = asyncio.create_task(worker.stop())
        await asyncio.sleep(0)
        assert not stop.done()
        assert not worker._turn_finished_event.is_set()
    finally:
        gate.release.set()
    await asyncio.wait_for(stop, 2)
    await worker._drain_persist()
    assert gate.committed == ["text", "status"]
    assert not worker._log_futures
    assert worker.status == AgentStatus.INTERRUPTED


async def test_flush_timeout_never_publishes_idle_or_cancels_the_writer(worker, gate, monkeypatch):
    monkeypatch.setattr(sessions, "_LOG_FUTURES_DRAIN_BUDGET_S", 0.05)
    async def stream():
        yield AgentEvent("text", ANSWER)
        await gate.started.wait()
        yield terminal()

    worker._backend = SimpleNamespace(events=stream)
    try:
        await asyncio.wait_for(worker._turn_event_loop(), 2)
        assert worker.status == AgentStatus.INTERRUPTED
        assert not gate.committed
    finally:
        gate.release.set()
    await asyncio.wait_for(asyncio.gather(*worker._log_futures), 2)
    await worker._drain_persist()
    assert not worker._log_futures
    assert gate.committed[0] == "text"
    assert worker.status == AgentStatus.INTERRUPTED


async def test_new_input_cannot_steer_into_a_committing_turn(worker, gate, monkeypatch):
    from app.events import MessageProvenance

    gate.kind = "end"
    worker._handle_event(AgentEvent("text", ANSWER))
    worker._handle_event(terminal())
    # Stop at the admission boundary, before any new provider could be launched.
    seen = []

    def admission():
        seen.append(worker.status)
        raise RuntimeError("synthetic admission stop")

    monkeypatch.setattr(worker, "_check_persistent_deadline", admission)
    try:
        await gate.fence()
        send = asyncio.create_task(worker.send("next", provenance=MessageProvenance("user", ("user",))))
        await asyncio.sleep(0)
        pending = not send.done()
    finally:
        gate.release.set()
    with pytest.raises(RuntimeError, match="synthetic admission stop"):
        await asyncio.wait_for(send, 2)
    await worker._drain_persist()
    assert pending and seen == [AgentStatus.IDLE]


async def test_turn_status_clock_takes_no_write_lock_on_event_loop(worker, monkeypatch):
    from app import checklists

    loop_thread = threading.get_ident()
    calls = []
    original = checklists.set_clock

    def trace(*args, **kwargs):
        calls.append((args[2], threading.get_ident()))
        original(*args, **kwargs)

    monkeypatch.setattr(checklists, "set_clock", trace)
    worker._handle_event(terminal())
    await worker._await_log_futures()
    await worker._drain_persist()
    assert calls and all(not active and tid != loop_thread for active, tid in calls)
