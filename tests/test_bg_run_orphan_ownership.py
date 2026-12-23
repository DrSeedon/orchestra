"""A stale process observer must leave the restart verdict to recovery."""

import asyncio
import os
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import bg_jobs, db


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["restore", "retry", "cancel", "external"])
async def test_run_observer_finishes_before_orphan_verdict(tmp_path, monkeypatch, case):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.db")
    db.init_db()
    session = SimpleNamespace(id="target", last_task_sender="", parent_name="")
    manager = SimpleNamespace(ensure_loaded_by_id=AsyncMock(return_value=session), send=AsyncMock())
    old, new = bg_jobs.BgJobManager(), bg_jobs.BgJobManager()
    old.set_session_manager(manager)
    new.set_session_manager(manager)
    recorded = asyncio.Event()
    wait_run = old._wait_run

    async def observing(*args):
        recorded.set()
        await wait_run(*args)

    monkeypatch.setattr(old, "_wait_run", observing)
    job = await old.create("run", {"command": "exec sleep 60"}, "job",
                           session.id, "worker", "/test", "worker")
    jid = job["id"]
    observer = old._tasks[jid]
    try:
        await asyncio.wait_for(recorded.wait(), 10)
        proc = old._procs[jid]
        if case == "external":
            os.killpg(proc.pid, signal.SIGTERM)
            await asyncio.wait_for(observer, 10)
            manager.send.assert_awaited_once()
            assert "exit code -15" in manager.send.await_args.args[1].text
            assert db.bg_get_job(jid)["status"] == "failed"
            return

        # A legacy row still identifies the process group but has no result files.
        with db._conn() as conn:
            conn.execute(
                "UPDATE bg_jobs SET config=json_remove(config,'$._process.out','$._process.rc') "
                "WHERE id=?", (jid,),
            )
        reap = bg_jobs._reap_orphan_run

        async def reap_before_verdict(process):
            fate = await reap(process)
            await asyncio.wait_for(observer, 10)
            assert proc.returncode == -signal.SIGTERM
            assert db.bg_get_job(jid)["status"] == "active"
            manager.send.assert_not_awaited()
            if case == "retry":
                raise asyncio.CancelledError
            if case == "cancel":
                assert await new.cancel(jid) == {"ok": True}
            return fate

        monkeypatch.setattr(bg_jobs, "_reap_orphan_run", reap_before_verdict)
        if case == "retry":
            with pytest.raises(asyncio.CancelledError):
                await new.restore_from_db()
            monkeypatch.setattr(bg_jobs, "_reap_orphan_run", reap)
        await new.restore_from_db()
        await new.restore_from_db()
        manager.send.assert_awaited_once()
        message = manager.send.await_args.args[1]
        assert message.provenance.subtype == "interrupted"
        assert "INTERRUPTED" in message.text
        detail = {"restore": "остановлен", "retry": "уже нет", "cancel": "Отменён"}
        assert detail[case] in message.text
        assert db.bg_get_job(jid)["status"] == ("cancelled" if case == "cancel" else "failed")
    finally:
        if not observer.done():
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
