"""Restart delivery, archival and workflow cleanup share the immutable session id."""

import asyncio
import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app import db, initial_deliveries, manager, message_deliveries, restart_inbox
from app.events import MessageProvenance
from app.session import AgentSession, AgentStatus


@pytest.fixture
def worker(tmp_path, monkeypatch):
    db.init_db()
    tree = tmp_path / "tree"
    tree.mkdir()
    session = AgentSession(id="child", name="child", scope=str(tmp_path), cwd=str(tmp_path),
                           worktree_path=str(tree), branch="", model="claude-sonnet-5-5[1m]")
    session.status = AgentStatus.INTERRUPTED
    db.save_session(session._to_db_dict())
    monkeypatch.setattr(manager.SessionManager, "reconcile_live_colors", Mock())
    monkeypatch.setattr(manager.SessionManager, "_signal_restart_cut_turns", Mock(return_value=True))
    monkeypatch.setattr(manager, "list_latest_runtime_handoffs", lambda: [])
    monkeypatch.setattr(message_deliveries, "ensure_target_runner", Mock())
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", Mock())
    return session


def pending_cut():
    with db._conn() as c:
        return bool(c.execute("SELECT 1 FROM restart_cut_turns WHERE session_id='child'").fetchone())


async def queue(worker, delivery_id=None):
    delivery_id = delivery_id or str(uuid.uuid4())
    await message_deliveries.accept_message_delivery(
        delivery_id=delivery_id, source_scope=worker.scope, source_name="user",
        target_session_id=worker.id, target_scope=worker.scope, target_name=worker.name,
        target_generation="session=child|task=|branch=|needs_switch=0",
        message="request", rendered_message="request",
        provenance=MessageProvenance("user", ("user",)),
    )
    return delivery_id


@pytest.mark.asyncio
async def test_archive_cancels_only_undispatched_work_and_fences_late_persistence(worker):
    with db._conn() as c:
        c.execute("INSERT INTO restart_cut_turns VALUES ('child')")
    db.save_restart_orchestra_wake({"session_id": worker.id})
    restart_inbox.enqueue(worker.id, "pending")
    restart_inbox.enqueue("other", "unrelated")
    direct = await queue(worker)
    message_deliveries.prepare_message_delivery(direct)
    initial = str(uuid.uuid4())
    await initial_deliveries.accept_initial_delivery(
        delivery_id=initial, session_id=worker.id, worker_name=worker.name, scope=worker.scope,
        sender="parent", message="task", provenance=MessageProvenance("agent", ("parent",)))
    worker._persist()
    db.archive_session(worker.id)
    await worker._drain_persist()
    assert db.get_session(worker.id)["status"] == "archived"
    assert not pending_cut() and db.get_restart_orchestra_wake() is None
    assert [r["session_id"] for r in restart_inbox.pending()] == ["other"]
    await queue(worker, direct)
    assert message_deliveries._row(direct)["state"] == "FAILED_BEFORE_SUBMIT"
    assert initial_deliveries.get_initial_delivery(initial, worker.scope)["delivery_state"] == "FAILED_BEFORE_SUBMIT"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["archived", "worktree_path", "cwd"])
async def test_startup_and_inbox_reject_stale_target(worker, reason, tmp_path):
    mgr = manager.SessionManager()
    mgr._load_from_db = AsyncMock()
    with db._conn() as c:
        if reason == "archived":
            c.execute("UPDATE sessions SET status='archived'")
        else:
            c.execute(f"UPDATE sessions SET {reason}=?", (str(tmp_path / "missing"),))
    restart_inbox.enqueue(worker.id, "pending")
    await mgr.auto_resume_all()
    assert await restart_inbox.deliver_pending(mgr) == 0
    mgr._load_from_db.assert_not_called()
    message_deliveries.ensure_target_runner.assert_not_called()
    assert not pending_cut() and not restart_inbox.pending()


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", [False, True])
@pytest.mark.parametrize("reason", ["archived", "removed", "deleted"])
async def test_delayed_restart_rechecks_identity_and_directory(worker, monkeypatch, wake, reason):
    mgr = manager.SessionManager()
    tasks = []
    monkeypatch.setattr(manager, "spawn_supervised", lambda coro, label: tasks.append(coro))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    if wake:
        db.save_restart_orchestra_wake({"session_id": worker.id})

    async def load(*args, **kwargs):
        mgr.sessions[worker.id] = worker
        return worker
    mgr._load_from_db = load
    mgr.send = AsyncMock()
    await mgr.auto_resume_all()
    assert len(tasks) == 1
    restart_inbox.enqueue(worker.id, "pending")
    if reason == "archived":
        db.archive_session(worker.id)
    elif reason == "removed":
        mgr.sessions.pop(worker.id)
    else:
        Path(worker.worktree_path).rmdir()
    await tasks[0]
    mgr.send.assert_not_called()
    assert not restart_inbox.pending() and not pending_cut()
    assert db.get_restart_orchestra_wake() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["archived", "deleted"])
async def test_dispatch_rechecks_live_target_before_provider(worker, reason):
    mgr = manager.SessionManager()
    worker.status = AgentStatus.IDLE
    mgr.sessions[worker.id] = worker
    worker.send = AsyncMock()
    direct = await queue(worker)
    restart_inbox.enqueue(worker.id, "pending")
    if reason == "archived":
        with db._conn() as c:
            c.execute("UPDATE sessions SET status='archived'")
    else:
        Path(worker.worktree_path).rmdir()
    assert await message_deliveries.run_target_message_deliveries(worker.id, mgr)
    worker.send.assert_not_called()
    assert not restart_inbox.pending()
    row = message_deliveries._row(direct)
    assert row["state"] == "FAILED_BEFORE_SUBMIT"
    assert json.loads(row["error_json"])["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["archived", "deleted"])
async def test_backend_refresh_cannot_spawn_after_target_retired(worker, reason):
    from app.session_state import TargetUnavailable

    worker._restart_recovery_turn = True
    worker._make_backend = Mock()
    worker._refresh_skills = AsyncMock()

    async def retire():
        if reason == "archived":
            db.archive_session(worker.id)
        else:
            Path(worker.worktree_path).rmdir()
    worker._refresh_codex_project_doc = retire
    with pytest.raises(TargetUnavailable, match="session_archived|worktree_missing"):
        await worker._ensure_backend()
    worker._make_backend.assert_not_called()


@pytest.mark.asyncio
async def test_cold_initial_delivery_cannot_fall_back_to_scope(worker, monkeypatch):
    from app import initial_delivery_events

    mgr = manager.SessionManager()
    make_backend = Mock()
    monkeypatch.setattr(AgentSession, "_make_backend", make_backend)
    monkeypatch.setattr(initial_delivery_events, "ensure_runner", Mock())
    delivery_id = str(uuid.uuid4())
    await initial_deliveries.accept_initial_delivery(
        delivery_id=delivery_id, session_id=worker.id, worker_name=worker.name, scope=worker.scope,
        sender="parent", message="task", provenance=MessageProvenance("agent", ("parent",)))
    Path(worker.worktree_path).rmdir()
    await initial_deliveries.run_initial_delivery(delivery_id, manager=mgr)
    make_backend.assert_not_called()
    assert worker.id not in mgr.sessions
    receipt = initial_deliveries.get_initial_delivery(delivery_id, worker.scope)
    assert receipt["delivery_state"] == "FAILED_BEFORE_SUBMIT"
    assert receipt["error"]["code"] == "WORKTREE_MISSING"
    assert receipt["next_action"]["retryable"] is False


@pytest.mark.asyncio
async def test_delivery_waiting_on_archive_cannot_reopen_worker(worker, monkeypatch):
    from app.bg_jobs import bg_manager

    mgr = manager.SessionManager()
    mgr.sessions[worker.id] = worker
    worker.status = AgentStatus.IDLE
    worker.send = AsyncMock()
    monkeypatch.setattr(manager, "_archive_hub_workspaces", AsyncMock())
    monkeypatch.setattr(bg_manager, "cancel_by_session", AsyncMock())
    monkeypatch.setattr(manager, "remove_worktree", lambda scope, tree: Path(tree).rmdir())
    disconnecting, release = asyncio.Event(), asyncio.Event()

    async def disconnect():
        disconnecting.set()
        await release.wait()

    worker._disconnect_backend = disconnect
    direct = await queue(worker)
    restart_inbox.enqueue(worker.id, "pending")
    removal = asyncio.create_task(mgr.remove(worker.id))
    await asyncio.wait_for(disconnecting.wait(), 2)
    delivery = asyncio.create_task(message_deliveries.run_target_message_deliveries(worker.id, mgr))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(removal, delivery)
    assert db.get_session(worker.id)["status"] == "archived"
    assert not Path(worker.worktree_path).exists()
    assert not restart_inbox.pending()
    assert message_deliveries._row(direct)["state"] == "FAILED_BEFORE_SUBMIT"
    worker.send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["archived", "deleted", "live_archived"])
async def test_inbox_drain_rechecks_after_startup(worker, reason):
    mgr = manager.SessionManager()
    restart_inbox.enqueue(worker.id, "pending")
    if reason == "archived":
        with db._conn() as c:
            c.execute("UPDATE sessions SET status='archived'")
    elif reason == "deleted":
        Path(worker.worktree_path).rmdir()
    else:
        mgr.sessions[worker.id] = {"status": "archived"}
    assert await restart_inbox.deliver_pending(mgr) == 0
    assert not restart_inbox.pending()
    message_deliveries.ensure_target_runner.assert_not_called()
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM message_deliveries").fetchone()[0] == 0
