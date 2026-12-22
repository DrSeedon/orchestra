"""Offline checks for turn-end deferrals and ownership of the queued receipt."""

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import db, fan_barrier, message_deliveries as deliveries, report_holds
from app.events import MessageProvenance
from app.session_state import AgentStatus, DeliveryDeferred


SETTLING = "Codex turn is settling; queue this message"
ENDING = "Antigravity turn is ending; delivery deferred"
DETACHED = "ACP backend detached for web restart"
SOURCE = MessageProvenance(origin="agent", senders=("source",))


@pytest.fixture
def accept(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "fifo.db")
    monkeypatch.setattr(report_holds, "ensure_runner", lambda: None)
    db.init_db()
    db.save_session(dict(
        id="target", name="target", scope="scope", cwd=str(tmp_path), model="gpt-6-luna",
        system_prompt="", status="idle", session_id=None, cost_usd=0.0, worktree_path="",
        branch="", is_orchestrator=False, color="", created_at=datetime.now(timezone.utc).isoformat(),
        finished_at=None,
    ))

    def enqueue(**options):
        key = str(uuid.uuid4())
        _, status = deliveries.accept_message_delivery_now(
            delivery_id=key, source_session_id="source", source_name="source", source_scope="scope",
            target_session_id="target", target_name="target", target_scope="scope",
            target_generation="generation", message=key, rendered_message=key, wake=False,
            provenance=SOURCE, **options,
        )
        assert status == 202
        return key

    return enqueue


@pytest.mark.asyncio
@pytest.mark.parametrize("prelogged", [True, False])
async def test_idle_retry_is_bounded_and_cancel_only_clears_owned_log(accept, prelogged):
    key = accept(chat_logged=prelogged)
    if prelogged:
        db.add_log("target", datetime.now(timezone.utc), "user_message", key, provenance=SOURCE)
    attempts = []

    async def defer(target, message, *, delivery, **kwargs):
        attempts.append(deliveries._row(key)["user_log_id"])
        assert len(attempts) <= 2
        await delivery.before_submit()
        error = DeliveryDeferred(SETTLING)
        await delivery.mark_unknown(error)
        raise error

    manager = SimpleNamespace(send_message_delivery=defer, sessions={
        "target": SimpleNamespace(status=AgentStatus.IDLE),
    })
    deliveries.ensure_target_runner("target", manager)
    assert not await deliveries._target_runner_tasks["target"]
    await asyncio.sleep(0)
    assert "target" not in deliveries._target_runner_tasks
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert deliveries.cancel_message_delivery(key, "other")[1] == 404
    assert deliveries._row(key)["state"] == "QUEUED"
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM logs WHERE type='user_message'").fetchone()[0] == 1
    assert deliveries.cancel_message_delivery(key, "source")[1] == 200
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM logs WHERE type='user_message'").fetchone()[0] == int(prelogged)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [ENDING, DETACHED])
async def test_acp_deferral_only_before_callback(accept, reason):
    key = accept()

    async def defer(*args, **kwargs):
        raise DeliveryDeferred(reason)

    manager = SimpleNamespace(send_message_delivery=defer)
    assert not await deliveries.run_target_message_deliveries("target", manager)
    assert deliveries._row(key)["state"] == "QUEUED"
    deliveries.prepare_message_delivery(key)
    deliveries.mark_message_delivery_dispatching(key)
    outcome = deliveries.mark_message_delivery_unknown(key, DeliveryDeferred(reason))
    assert outcome["delivery_state"] == "DELIVERY_UNKNOWN"


@pytest.mark.asyncio
async def test_wrapped_error_cannot_become_proof_on_restart(accept):
    key = accept()
    deliveries.prepare_message_delivery(key)
    deliveries.mark_message_delivery_dispatching(key)
    error = DeliveryDeferred(SETTLING)
    error.__cause__ = TimeoutError("missing acknowledgement")
    assert deliveries.mark_message_delivery_unknown(key, error)["delivery_state"] == "DELIVERY_UNKNOWN"
    assert await deliveries.recover_message_deliveries(target_session_id="target") == 1
    assert deliveries._row(key)["state"] == "DELIVERY_UNKNOWN_ORPHANED"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_released_manifest_has_one_owner_even_after_deadline(accept, cancel):
    fan_barrier.open_fan("fan", "target", "scope", ["source"], deadline_seconds=0)
    key = accept(message_kind="done")
    calls = []

    async def send(target, message, *, delivery, **kwargs):
        await delivery.before_submit()
        calls.append(message)
        if len(calls) == 1:
            raise DeliveryDeferred(SETTLING)
        assert not fan_barrier._release_deadline("fan")
        await delivery.mark_submitted()

    session = SimpleNamespace(status=AgentStatus.RUNNING if cancel else AgentStatus.IDLE)
    manager = SimpleNamespace(send_message_delivery=send, sessions={"target": session})
    if cancel:
        assert not await deliveries.run_target_message_deliveries("target", manager)
        assert deliveries.cancel_message_delivery(key, "source")[1] == 200
    assert await deliveries.run_target_message_deliveries("target", manager)
    assert deliveries._row(key)["state"] == ("CANCELLED" if cancel else "SUBMITTED")
    assert calls == [fan_barrier.manifest_text("fan")] * (1 if cancel else 2)
    assert fan_barrier.is_released("fan")
    assert not fan_barrier._release_deadline("fan")
