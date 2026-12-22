"""Durable direct delivery across the native Codex turn-settling boundary."""

import asyncio
import socket
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import db, deps, message_deliveries
from app.backend_codex import CodexBackend
from app.events import MessageProvenance
from app.manager import SessionManager
from app.session import AgentSession
from app.session_state import AgentStatus, DeliveryDeferred


THREAD = "synthetic-thread"
SEED = "Seed turn"
MESSAGES = ("First message", "Second message", "Third message")
DELIVERY_IDS = tuple(str(UUID(int=index)) for index in range(1, 4))


def _receipts(session):
    with db._conn() as connection:
        return connection.execute(
            """SELECT delivery_id, state, user_log_id FROM message_deliveries
               WHERE target_session_id=? ORDER BY accept_seq""",
            (session.id,),
        ).fetchall()


def _accept_messages(session):
    for delivery_id, message in zip(DELIVERY_IDS, MESSAGES, strict=True):
        resource, status = message_deliveries.accept_message_delivery_now(
            delivery_id=delivery_id,
            source_scope=session.scope,
            source_name="sender",
            target_session_id=session.id,
            target_name=session.name,
            target_scope=session.scope,
            target_generation=f"session={session.id}|task=|branch=|needs_switch=0",
            message=message,
            rendered_message=message,
            message_kind="urgent",
            provenance=MessageProvenance("agent", ("sender",), "direct_message", delivery_id),
        )
        assert status == 202
        assert resource["delivery_state"] == "QUEUED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deferred_index", "wake_before_repark"),
    [(None, False), (0, False), (1, False), (2, False), (0, True)],
    ids=["immediate-steer", "first", "second", "third", "wake-before-repark"],
)
async def test_delivery_drains_after_native_codex_settles(
    tmp_path, monkeypatch, deferred_index, wake_before_repark,
):
    def reject_network(*args, **kwargs):
        pytest.fail("The synthetic Codex transport must never open a socket")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deliveries.sqlite")
    db.init_db()

    manager = SessionManager()
    monkeypatch.setattr(deps, "manager", manager)
    session = AgentSession(
        id="delivery-settle-target",
        name="target",
        scope=str(tmp_path),
        cwd=str(tmp_path),
        model="gpt-6.2-sol",
        backend_type="codex",
        role="orchestrator",
        created_at=datetime.now(timezone.utc),
        branch="",
    )
    manager.sessions[session.id] = session
    db.save_session(session._to_db_dict())
    backend = CodexBackend(model=session.model, cwd=session.cwd)
    backend._thread_id = THREAD
    backend._proc = SimpleNamespace(returncode=None)
    session._backend = backend

    async def verify_synthetic_transport():
        return None

    async def reject_connect():
        pytest.fail("The test already supplied a synthetic Codex transport")

    rpc_calls = []
    starts = []

    async def request(method, params):
        assert len(rpc_calls) < 1 + len(MESSAGES), "Duplicate native submission"
        assert params["threadId"] == THREAD
        (item,) = params["input"]
        rpc_calls.append((method, item["text"], params.get("expectedTurnId")))
        if method == "turn/start":
            turn_id = f"turn-{len(starts) + 1}"
            starts.append(turn_id)
            return {"turn": {"id": turn_id}}
        assert method == "turn/steer"
        return {}

    monkeypatch.setattr(backend, "_verify_access", verify_synthetic_transport)
    monkeypatch.setattr(backend, "connect", reject_connect)
    monkeypatch.setattr(backend, "_request", request)

    def complete(turn_id):
        backend._route_notification({
            "method": "turn/completed",
            "params": {"threadId": THREAD, "turn": {"id": turn_id, "status": "completed"}},
        })

    settling = asyncio.Event()
    release_settle = asyncio.Event()
    submit_attempts = []
    deferrals = []
    prepared_log_ids = {}
    native_send = backend.send
    settle_turn_mailbox = session._turns.settle_turn_mailbox

    async def pause_settle(event):
        if event.metadata["event_id"] == "turn-1" and deferred_index is not None:
            assert event.metadata["ok"] and backend.turn_settling
            settling.set()
            await release_settle.wait()
        await settle_turn_mailbox(event)

    async def send_at_native_boundary(message):
        if message == SEED:
            return await native_send(message)
        index = MESSAGES.index(message)
        submit_attempts.append(message)
        assert submit_attempts.count(message) <= 1 + (index == deferred_index)
        receipt = _receipts(session)[index]
        assert receipt["state"] == "DISPATCHING" and receipt["user_log_id"] is not None
        assert prepared_log_ids.setdefault(message, receipt["user_log_id"]) == receipt["user_log_id"]
        if index != deferred_index or deferrals:
            return await native_send(message)

        assert backend.active_turn_id == "turn-1" and not backend.turn_settling
        original_listener = session._listen_task
        complete("turn-1")
        await settling.wait()
        try:
            await native_send(message)
        except DeliveryDeferred as error:
            assert str(error) == "Codex turn is settling; queue this message"
            deferrals.append(message)
            if wake_before_repark:
                # Let the real listener publish its wake while the receipt's
                # first runner still owns the DISPATCHING head.
                release_settle.set()
                await asyncio.shield(original_listener)
                assert session.status == AgentStatus.IDLE
                assert _receipts(session)[index]["state"] == "DISPATCHING"
            raise
        pytest.fail("Native Codex send accepted input while the turn was settling")

    monkeypatch.setattr(backend, "send", send_at_native_boundary)
    monkeypatch.setattr(session._turns, "settle_turn_mailbox", pause_settle)

    existing_tasks = asyncio.all_tasks()
    try:
        async with asyncio.timeout(5):
            owner = MessageProvenance("user", ("user",), "direct_message")
            await session.send(SEED, provenance=owner)
            initial_listener = session._listen_task
            _accept_messages(session)
            first_runner = message_deliveries._target_runner_tasks[session.id]
            await asyncio.wait({first_runner})

            if deferred_index is not None:
                deferred_message = MESSAGES[deferred_index]
                assert deferrals == [deferred_message]
                if not wake_before_repark:
                    assert not initial_listener.done() and backend.turn_settling
                    assert [call[1] for call in rpc_calls] == [SEED, *MESSAGES[:deferred_index]]
                    release_settle.set()
                await asyncio.shield(initial_listener)
                # Allow done callbacks to re-arm the runner. The test only
                # delivers the terminal event and never asks for another run.
                await asyncio.sleep(0)
                resumed = message_deliveries._target_runner_tasks.get(session.id)
                if resumed is not None:
                    await asyncio.wait({resumed})

            receipts = _receipts(session)
            assert [row["delivery_id"] for row in receipts] == list(DELIVERY_IDS)
            assert [row["state"] for row in receipts] == ["SUBMITTED"] * len(MESSAGES)
            assert [row["user_log_id"] for row in receipts] == [
                prepared_log_ids[message] for message in MESSAGES
            ]
            expected = [("turn/start", SEED, None)]
            for index, message in enumerate(MESSAGES):
                if index == deferred_index:
                    expected.append(("turn/start", message, None))
                else:
                    turn = "turn-2" if deferred_index is not None and index > deferred_index else "turn-1"
                    expected.append(("turn/steer", message, turn))
            assert rpc_calls == expected

            complete(starts[-1])
            await asyncio.shield(session._listen_task)
            await asyncio.gather(*session._log_futures)
            chat = [log for log in db.get_logs(session.id) if log["type"] == "user_message"]
            assert [log["content"] for log in chat] == [SEED, *MESSAGES]
            assert [log["id"] for log in chat[1:]] == [row["user_log_id"] for row in receipts]
            assert rpc_calls == expected
    finally:
        release_settle.set()
        tasks = asyncio.all_tasks() - existing_tasks
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        if session._log_futures:
            await asyncio.wait(session._log_futures, timeout=1)
