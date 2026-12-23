"""Exercise durable delivery across Codex JSON-RPC turn/steer races."""

import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app import db, deps, mailbox, message_deliveries as deliveries
from app.backend_codex import CodexBackend, CodexProtocolError
from app.events import MessageProvenance
from app.manager import SessionManager
from app.session import AgentSession, AgentStatus


SOURCE = "synthetic-source"
TARGET = "synthetic-target"
THREAD = "synthetic-thread"
OLD_TURN = "synthetic-old-turn"
NEW_TURN = "synthetic-new-turn"
FIRST = "00000000-0000-4000-8000-000000000001"
SECOND = "00000000-0000-4000-8000-000000000002"
THIRD = "00000000-0000-4000-8000-000000000003"
STALE_STEER = {"code": -32600, "message": "no active turn to steer"}
TIMEOUT = 5


class ProviderPipe:
    """In-memory app-server stdin/stdout with manually ordered frames."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.requests = asyncio.Queue()
        self.inputs = []

    def write(self, data):
        request = json.loads(data)
        self.inputs.append(request)
        self.requests.put_nowait(request)

    async def drain(self):
        pass

    async def expect(self, method, message, *, turn=None):
        request = await asyncio.wait_for(self.requests.get(), TIMEOUT)
        assert request["method"] == method
        assert request["params"]["threadId"] == THREAD
        assert request["params"]["input"] == [{"type": "text", "text": message}]
        assert request["params"].get("expectedTurnId") == turn
        return request["id"]

    def feed(self, frame):
        self.stdout.feed_data((json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode())

    def complete(self, turn):
        self.feed({"method": "turn/completed", "params": {
            "threadId": THREAD, "turn": {"id": turn, "status": "completed", "items": []},
        }})


def receipt(delivery_id):
    return deliveries.get_message_delivery(delivery_id, SOURCE)


def user_logs():
    with db._conn() as connection:
        return [
            tuple(row) for row in connection.execute(
                "SELECT id, content FROM logs WHERE session_id=? AND type='user_message' ORDER BY id",
                (TARGET,),
            )
        ]


def runner():
    return deliveries._target_runner_tasks[TARGET]


async def finish(task):
    return await asyncio.wait_for(asyncio.shield(task), TIMEOUT)


@pytest_asyncio.fixture
async def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "receipts.sqlite")
    db.init_db()
    project = tmp_path / "project"
    subprocess.run(["git", "init", "--quiet", str(project)], check=True)
    manager = SessionManager()
    monkeypatch.setattr(deps, "manager", manager)
    # Failure notices are persisted normally. The synthetic source is a sink.
    monkeypatch.setattr(manager, "send", AsyncMock())
    target = AgentSession(
        id=TARGET, name=TARGET, scope=str(project), cwd=str(project),
        model="gpt-6-luna", backend_type="codex", status=AgentStatus.RUNNING,
        session_id=THREAD, branch="",
    )
    target._prompt_injected = True
    manager.sessions[TARGET] = target
    record = target._to_db_dict()
    db.save_session(record)
    db.save_session(dict(record, id=SOURCE, name=SOURCE))

    provider = ProviderPipe()
    backend = CodexBackend(model=target.model, cwd=target.cwd)
    backend._thread_id = THREAD
    backend._active_turn_id = OLD_TURN
    backend._proc = SimpleNamespace(
        stdin=provider, stdout=provider.stdout, returncode=None, wait=AsyncMock(return_value=0),
    )
    # This app-server is already connected to the synthetic pipes.
    monkeypatch.setattr(backend, "_verify_access", AsyncMock())
    monkeypatch.setattr(
        backend, "connect", AsyncMock(side_effect=AssertionError("unexpected provider connection")),
    )
    target._backend = backend
    reader = asyncio.create_task(backend._read_stdout())

    def accept(delivery_id, *, message_kind=None):
        result, status = deliveries.accept_message_delivery_now(
            delivery_id=delivery_id, source_session_id=SOURCE, source_name=SOURCE,
            source_scope=target.scope, target_session_id=TARGET, target_name=TARGET,
            target_scope=target.scope, target_generation=f"session={TARGET}|task=|branch=|needs_switch=0",
            message=delivery_id, rendered_message=delivery_id, message_kind=message_kind,
            provenance=MessageProvenance(
                origin="agent", senders=(SOURCE,), subtype="direct_message", ref=delivery_id,
            ),
        )
        assert status == 202
        return result

    def listen():
        target._listen_task = asyncio.create_task(target._turn_event_loop())
        target._listen_task.add_done_callback(target._on_task_done)
        return target._listen_task

    try:
        yield SimpleNamespace(
            target=target, backend=backend, provider=provider, accept=accept, listen=listen,
            notify_source=manager.send,
        )
    finally:
        backend._proc.returncode = 0
        # A failed assertion may leave the owned send awaiting an RPC reply.
        provider.stdout.feed_eof()
        await finish(reader)
        tasks = [
            deliveries._target_runner_tasks.get(TARGET), target._listen_task,
            *target._background_tasks,
        ]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)
        if target._persist_task is not None:
            await finish(target._persist_task)


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["before-rejection", "after-rejection", "no-listener"])
async def test_stale_steer_retries_the_fifo_head_once_after_settling(harness, completion):
    h = harness
    old_listener = h.listen() if completion != "no-listener" else None
    h.accept(FIRST)
    h.accept(SECOND)
    first_runner = runner()
    steer_id = await h.provider.expect("turn/steer", FIRST, turn=OLD_TURN)
    [(first_log_id, _)] = user_logs()
    assert receipt(FIRST)["delivery_state"] == "DISPATCHING"
    assert receipt(SECOND)["delivery_state"] == "QUEUED"

    if completion == "before-rejection":
        h.provider.complete(OLD_TURN)
        await finish(old_listener)
        assert h.target.status == AgentStatus.IDLE
        assert receipt(FIRST)["delivery_state"] == "DISPATCHING"
        assert h.provider.requests.empty()

    h.provider.feed({"id": steer_id, "error": STALE_STEER})
    if completion == "after-rejection":
        assert await finish(first_runner) is False
        assert h.backend.turn_settling
        assert not old_listener.done()
        assert receipt(FIRST)["delivery_state"] == "QUEUED"
        assert receipt(SECOND)["delivery_state"] == "QUEUED"
        assert user_logs() == [(first_log_id, FIRST)]
        assert h.provider.requests.empty()
        h.provider.complete(OLD_TURN)
        await finish(old_listener)

    start_id = await h.provider.expect("turn/start", FIRST)
    assert h.target.status == AgentStatus.RUNNING
    assert receipt(SECOND)["delivery_state"] == "QUEUED"
    assert user_logs() == [(first_log_id, FIRST)]
    h.provider.feed({"id": start_id, "result": {"turn": {"id": NEW_TURN}}})
    next_id = await h.provider.expect("turn/steer", SECOND, turn=NEW_TURN)
    h.provider.feed({"id": next_id, "result": {"turnId": NEW_TURN}})
    assert await finish(runner()) is True
    for delivery_id in (FIRST, SECOND):
        assert receipt(delivery_id)["delivery_state"] == "SUBMITTED"
        assert receipt(delivery_id)["provider_ref"] == NEW_TURN
    assert receipt(FIRST)["error"] is None
    assert h.accept(FIRST)["delivery_state"] == "SUBMITTED"
    assert h.accept(SECOND)["delivery_state"] == "SUBMITTED"
    new_listener = h.target._listen_task
    assert new_listener is not None and new_listener is not old_listener and not new_listener.done()
    h.provider.complete(NEW_TURN)
    await finish(new_listener)
    assert h.target.status == AgentStatus.IDLE
    assert h.backend.active_turn_id is None
    assert TARGET not in deliveries._target_runner_tasks
    assert len(h.provider.inputs) == 3
    second_log_id = deliveries._row(SECOND)["user_log_id"]
    assert user_logs() == [(first_log_id, FIRST), (second_log_id, SECOND)]
    assert deliveries._row(FIRST)["user_log_id"] == first_log_id
    assert deliveries._failure_notice(FIRST) is None
    h.notify_source.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["before-rejection", "after-rejection", "no-listener"])
async def test_stale_held_flush_starts_a_listened_turn_before_urgent_receipts(harness, completion):
    h = harness
    h.target.role = "orchestrator"
    h.target._turn_start = asyncio.get_running_loop().time()
    db.save_session(h.target._to_db_dict())
    old_listener = h.listen() if completion != "no-listener" else None
    h.accept(FIRST)
    h.accept(SECOND, message_kind="urgent")
    h.accept(THIRD, message_kind="urgent")
    initial_runner = runner()
    held_input = f"[from:{SOURCE}] {FIRST}"
    flush_id = await h.provider.expect("turn/steer", held_input, turn=OLD_TURN)
    assert receipt(FIRST)["delivery_state"] == "WAITING_NEXT_TURN"
    assert receipt(SECOND)["delivery_state"] == "PREPARING"
    assert receipt(THIRD)["delivery_state"] == "QUEUED"
    assert mailbox.count_turn_end_holds(TARGET, h.target.scope) == 0
    [first_log, second_log] = user_logs()

    if completion == "before-rejection":
        h.provider.complete(OLD_TURN)
        await finish(old_listener)
        assert h.provider.requests.empty()

    h.provider.feed({"id": flush_id, "error": STALE_STEER})
    if completion == "after-rejection":
        assert await finish(initial_runner) is False
        assert h.backend.turn_settling
        assert not old_listener.done()
        assert receipt(FIRST)["delivery_state"] == "WAITING_NEXT_TURN"
        assert receipt(SECOND)["delivery_state"] == "QUEUED"
        assert receipt(THIRD)["delivery_state"] == "QUEUED"
        assert mailbox.count_turn_end_holds(TARGET, h.target.scope) == 1
        assert user_logs() == [first_log, second_log]
        assert h.provider.requests.empty()
        h.provider.complete(OLD_TURN)
        await finish(old_listener)

    start_id = await h.provider.expect("turn/start", held_input)
    assert receipt(FIRST)["delivery_state"] == "WAITING_NEXT_TURN"
    assert receipt(SECOND)["delivery_state"] == "QUEUED"
    assert receipt(THIRD)["delivery_state"] == "QUEUED"
    h.provider.feed({"id": start_id, "result": {"turn": {"id": NEW_TURN}}})

    urgent_id = await h.provider.expect("turn/steer", SECOND, turn=NEW_TURN)
    listener = h.target._listen_task
    assert listener is not None and listener is not old_listener and not listener.done()
    assert receipt(FIRST)["delivery_state"] == "SUBMITTED"
    h.provider.feed({"id": urgent_id, "result": {"turnId": NEW_TURN}})
    last_id = await h.provider.expect("turn/steer", THIRD, turn=NEW_TURN)
    assert h.target._listen_task is listener
    h.provider.feed({"id": last_id, "result": {"turnId": NEW_TURN}})
    assert await finish(runner())
    h.provider.complete(NEW_TURN)
    await finish(listener)

    assert h.target.status == AgentStatus.IDLE
    assert TARGET not in deliveries._target_runner_tasks
    assert len(h.provider.inputs) == 4
    assert [receipt(key)["delivery_state"] for key in (FIRST, SECOND, THIRD)] == ["SUBMITTED"] * 3
    assert [receipt(key)["provider_ref"] for key in (FIRST, SECOND, THIRD)] == [NEW_TURN] * 3
    assert user_logs() == [first_log, second_log, (deliveries._row(THIRD)["user_log_id"], THIRD)]
    with db._conn() as connection:
        rows = connection.execute(
            "SELECT body, delivered_at IS NOT NULL FROM mailbox WHERE recipient=? AND scope=?",
            (TARGET, h.target.scope),
        ).fetchall()
    assert [tuple(row) for row in rows] == [(FIRST, 1)]
    h.notify_source.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    {"code": 400, "message": "bad request"},
    {"code": 401, "message": "unauthorized"},
    {"code": 403, "message": "forbidden"},
    {"code": -32602, "message": "invalid params"},
], ids=["bad-request", "unauthorized", "forbidden", "invalid-params"])
async def test_explicit_steer_refusals_remain_terminal_and_release_the_fifo(harness, error):
    h = harness
    h.accept(FIRST)
    h.accept(SECOND)
    active_runner = runner()
    steer_id = await h.provider.expect("turn/steer", FIRST, turn=OLD_TURN)
    h.provider.feed({"id": steer_id, "error": error})
    next_request = asyncio.create_task(h.provider.expect("turn/steer", SECOND, turn=OLD_TURN))
    try:
        done, _ = await asyncio.wait(
            (active_runner, next_request), return_when=asyncio.FIRST_COMPLETED, timeout=TIMEOUT,
        )
        # A true refusal releases the next receipt while the old turn is still active.
        assert receipt(FIRST)["delivery_state"] == "FAILED_BEFORE_SUBMIT"
        assert done == {next_request}
        h.provider.feed({"id": next_request.result(), "result": {"turnId": OLD_TURN}})
    finally:
        if not next_request.done():
            next_request.cancel()
        await asyncio.gather(next_request, return_exceptions=True)
    assert await finish(active_runner)
    failure = receipt(FIRST)["error"]
    assert failure["code"] == "PROVIDER_REJECTED"
    assert failure["outcome_unknown"] is False
    assert receipt(SECOND)["delivery_state"] == "SUBMITTED"
    assert [content for _, content in user_logs()] == [SECOND]
    assert len(h.provider.inputs) == 2
    h.notify_source.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    {"code": -32603, "message": STALE_STEER["message"]},
    {"code": -32600, "message": STALE_STEER["message"] + "; acceptance unknown"},
], ids=["wrong-code", "different-message"])
async def test_ambiguous_steer_errors_still_block_the_fifo(harness, error):
    h = harness
    old_listener = h.listen()
    h.accept(FIRST)
    h.accept(SECOND)
    active_runner = runner()
    steer_id = await h.provider.expect("turn/steer", FIRST, turn=OLD_TURN)
    before = user_logs()
    h.provider.feed({"id": steer_id, "error": error})
    with pytest.raises(CodexProtocolError):
        await finish(active_runner)
    assert receipt(FIRST)["delivery_state"] == "DELIVERY_UNKNOWN"
    assert receipt(FIRST)["error"]["outcome_unknown"] is True
    h.provider.complete(OLD_TURN)
    await finish(old_listener)
    assert h.target.status == AgentStatus.IDLE
    assert h.accept(FIRST)["delivery_state"] == "DELIVERY_UNKNOWN"
    assert receipt(SECOND)["delivery_state"] == "QUEUED"
    assert TARGET not in deliveries._target_runner_tasks
    assert len(h.provider.inputs) == 1
    assert user_logs() == before


@pytest.mark.asyncio
async def test_normal_steer_submits_into_the_existing_turn_without_replay(harness):
    h = harness
    old_listener = h.listen()
    h.accept(FIRST)
    active_runner = runner()
    steer_id = await h.provider.expect("turn/steer", FIRST, turn=OLD_TURN)
    before = user_logs()
    h.provider.feed({"id": steer_id, "result": {"turnId": OLD_TURN}})
    assert await finish(active_runner)
    assert receipt(FIRST)["delivery_state"] == "SUBMITTED"
    assert receipt(FIRST)["provider_ref"] == OLD_TURN
    h.provider.complete(OLD_TURN)
    await finish(old_listener)
    assert h.accept(FIRST)["delivery_state"] == "SUBMITTED"
    assert TARGET not in deliveries._target_runner_tasks
    assert len(h.provider.inputs) == 1
    assert user_logs() == before
