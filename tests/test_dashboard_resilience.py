"""Offline regression checks for dashboard latency under streaming writes."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request, Response

from app import db
from app.backend_codex import CodexBackend
from app.routes import system


@pytest.mark.asyncio
async def test_progress_commits_off_loop_before_ack_and_reuses_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "frames.db")
    db.init_db()
    backend = CodexBackend(model="gpt-6-luna", cwd=str(tmp_path))
    backend.app_session_id = "session"
    backend._has_db_session = True
    backend._active_runner_turn_id = "turn"
    db.runtime_attachment_upsert("session", "runner_jsonrpc", "turn", "active", {})
    original = db._conn
    opens = []
    writes = []

    def traced(*args, **kwargs):
        opens.append(threading.get_ident())
        connection = original(*args, **kwargs)
        connection.set_trace_callback(lambda sql: writes.append((threading.get_ident(), sql)))
        return connection

    durable = []

    async def ack(seq, *, turn_id):
        # The transport suppresses ACK exceptions. Assert outside this callback.
        with original() as conn:
            durable.append(tuple(conn.execute(
                """SELECT r.seq, json_extract(a.payload_json, '$.after_seq')
                   FROM runtime_event_receipts r JOIN runtime_attachments a USING(turn_ref)
                   WHERE r.turn_ref=? AND r.seq=?""", (turn_id, seq)
            ).fetchone()))

    backend._remote_proc = SimpleNamespace(
        proc_id="p", client=SimpleNamespace(socket_path="test"), ack=AsyncMock(side_effect=ack)
    )
    monkeypatch.setattr(db, "_conn", traced)
    for seq in range(1, 7):
        await backend._commit_runner_events({"seq": seq, "turn_id": "turn"}, [], {"n": seq})
    assert backend._remote_proc.ack.await_count == 6
    assert durable == [(n, n) for n in range(1, 7)]
    assert writes and all(tid != threading.get_ident() for tid, _ in writes)
    assert len(opens) == 1
    assert sum(sql == "BEGIN IMMEDIATE" for _, sql in writes) == 6
    with pytest.raises(db.RuntimeReceiptConflictError):
        await backend._commit_runner_events({"seq": 6, "turn_id": "turn"}, [], {"n": 7})
    assert backend._remote_proc.ack.await_count == 6


@pytest.mark.asyncio
async def test_model_and_project_filesystem_reads_off_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude/projects").mkdir(parents=True)
    reads = []

    def record(value):
        reads.append(threading.get_ident())
        return value

    monkeypatch.setattr(system, "_build_path_map", lambda: record({}))
    monkeypatch.setattr(system, "build_id", lambda: record("build"))
    assert await system.list_projects() == []
    assert (await system.head_models()).headers["X-Orchestra-Build"] == "build"
    response = Response()
    assert "models" in await system.list_models(response)
    assert response.headers["X-Orchestra-Build"] == "build"
    assert len(reads) == 3 and threading.get_ident() not in reads


@pytest.mark.asyncio
async def test_dashboard_usage_does_not_wait_for_busy_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "usage.db")
    db.init_db()
    monkeypatch.setenv("OWNER_MODE", "1")
    monkeypatch.setenv("ORCHESTRA_DISABLED_PROVIDERS", "claude,codex,grok,antigravity,harness")
    gate = asyncio.Event()

    async def hold(**kw):
        await gate.wait()

    refresh = AsyncMock(side_effect=hold)
    monkeypatch.setattr(system, "_refresh_antigravity_usage", refresh)
    try:
        for headers in ([], [(b"x-usage-projection", b"header")]):
            request = Request({"type": "http", "headers": headers})
            async with asyncio.timeout(1):
                data = await system.get_usage(request=request)
            assert ("agents" in data["orchestra"]) == (not headers)
        assert refresh.await_count == 1
    finally:
        gate.set()
        if task := getattr(system, "_dashboard_refresh", None):
            await task


@pytest.mark.asyncio
async def test_cookie_validation_runs_off_loop_and_honors_revocation(monkeypatch):
    from app import auth, main

    monkeypatch.setenv("DASHBOARD_USER", "sample")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "sample")
    db.init_db()
    cookie = auth.create_session("sample")
    caller = threading.get_ident()
    checks = []

    def validate(token):
        checks.append(threading.get_ident())
        return auth.validate_session(token)

    monkeypatch.setattr(main, "validate_session", validate)
    middleware = main.AuthMiddleware(main.app)
    request = Request({
        "type": "http", "method": "GET", "path": "/api/models",
        "headers": [(b"cookie", f"session={cookie}".encode())],
    })
    handler = AsyncMock(return_value=Response(status_code=200))
    assert (await middleware.dispatch(request, handler)).status_code == 200
    auth.revoke_session(cookie)
    assert (await middleware.dispatch(request, handler)).status_code == 401
    assert len(checks) == 2 and caller not in checks
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_progress_rollback_replay_and_detach(monkeypatch, tmp_path):
    import sqlite3

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "replay.db")
    db.init_db()
    db.runtime_attachment_upsert("session", "runner_jsonrpc", "turn", "active", {"after_seq": 0})

    async def frame(n):
        return await db.commit_runner_frame(
            "turn", n, f"event-{n}", f"hash-{n}", None, ("session", {"after_seq": n}),
        )

    with db._conn() as conn:
        conn.execute("""CREATE TRIGGER reject_progress BEFORE UPDATE ON runtime_attachments
                        BEGIN SELECT RAISE(ABORT, 'progress failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="progress failed"):
        await frame(1)
    with db._conn() as conn:
        assert not conn.execute("SELECT 1 FROM runtime_event_receipts").fetchone()
        conn.execute("DROP TRIGGER reject_progress")
    assert (await frame(1))["status"] == "committed"
    assert (await frame(2))["status"] == "committed"
    assert (await frame(1))["status"] == "duplicate"
    assert db.runtime_attachment_get("session")["payload"]["after_seq"] == 2
    db.runtime_attachment_upsert("session", "runner_jsonrpc", "turn", "detached", {"after_seq": 2})
    await frame(3)
    assert db.runtime_attachment_get("session")["payload"]["after_seq"] == 2
    db.runtime_attachment_upsert("session", "runner_jsonrpc", "next", "active", {"after_seq": 0})
    await frame(4)
    assert db.runtime_attachment_get("session")["turn_ref"] == "next"
    db.runtime_attachment_delete("session")
    await frame(5)
    assert db.runtime_attachment_get("session") is None
    await db.close_receipt_writer()
