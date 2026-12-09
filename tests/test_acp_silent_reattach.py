"""PR-2C offline chaos & contract tests: Antigravity silent reattach, idempotent runtime sink,
backend_survives in DrainController, and data/.web-writer.lock flock fence.

Runs 100% offline (`ORCHESTRA_ACP_OFFLINE=1`) with zero real Google/network calls.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from app import acp_mux, backend_antigravity, db, main as app_main
from app.acp_mux_client import AcpMuxClient
from app.backend_antigravity import AntigravityBackend, _frame_payload_hash
from app.events import InjectedMessage, MessageProvenance
from app.manager import SessionManager
from app.models import get_model_spec
from app.restart_drain import DrainController, DrainState, backend_survives
from app.runtime_registry import BackendBuildContext
from app.session import AgentSession
from app.session_state import AgentStatus
from tests import test_acp_mux_v2_daemon_v1349 as mux_fixtures
from tests.test_acp_mux_v2_daemon_v1349 import MODEL, listener, vendor  # noqa: F401


def _init_isolated_db(tmp_path: Path, monkeypatch) -> Path:
    db_path = tmp_path / "orchestra.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    db.init_db(db_path)
    return db_path


def _create_db_session(
    *,
    sid: str,
    name: str,
    scope: str,
    cwd: str,
    model: str = f"antigravity/{MODEL}",
    status: str = "idle",
) -> dict:
    row = {
        "id": sid,
        "name": name,
        "role": "worker",
        "scope": scope,
        "cwd": cwd,
        "model": model,
        "system_prompt": "",
        "backend_type": "antigravity",
        "status": status,
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": "",
        "is_orchestrator": False,
        "color": "",
        "profile": "personal",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
    }
    db.save_session(row)
    return row


def _make_agent_session(
    tmp_path: Path,
    home: Path,
    *,
    sid: str = "sess-acp-1",
    name: str = "acp-worker",
) -> AgentSession:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid=sid, name=name, scope=str(work), cwd=str(work))
    session = AgentSession(
        id=sid,
        name=name,
        role="worker",
        scope=str(work),
        cwd=str(work),
        model=f"antigravity/{MODEL}",
        backend_type="antigravity",
        profile="personal",
        status=AgentStatus.IDLE,
    )
    return session


USER_PROV = MessageProvenance("user", ("owner",), "dashboard", "owner")


def _orch_mcp_servers(sid: str) -> dict:
    return {
        "orchestra": {
            "command": sys.executable,
            "args": ["-m", "app.mcp_stdio"],
            "env": {"ORCHESTRA_SESSION_ID": sid},
        }
    }


def _make_standalone_backend(home: Path, cwd: Path, *, app_sid: str) -> AntigravityBackend:
    spec = get_model_spec(f"antigravity/{MODEL}")
    ctx = BackendBuildContext(
        model=f"antigravity/{MODEL}",
        provider="antigravity",
        cwd=str(cwd),
        system_prompt="",
        mcp_servers=_orch_mcp_servers(app_sid),
        resume_session_id=None,
        is_orchestrator=False,
        scope=str(cwd),
        pipeline="default",
        role="worker",
        profile="personal",
        effort=None,
        context_limit=spec.context_length,
    )
    backend = AntigravityBackend(ctx)
    backend.home = home
    backend.app_session_id = app_sid
    return backend


# ── 1. Idempotent Runtime Sink & Conflicting payload_hash Fence ──


def test_runtime_sink_schema_migration_add_log_and_turn_usage_idempotency(tmp_path, monkeypatch):
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    _create_db_session(sid="s-sink", name="sink-worker", scope=str(work), cwd=str(work))

    # Re-running init_db() on an existing v3 DB must remain idempotent.
    db.init_db(db_path)

    with db._conn(db_path) as c:
        indexes = {
            row[0]
            for row in c.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        tables = {
            row[0]
            for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        tu_cols = {row[1] for row in c.execute("PRAGMA table_info(turn_usage)").fetchall()}
    assert "idx_logs_runtime_event" in indexes
    assert "idx_turn_usage_runtime_ref" in indexes
    assert "runtime_event_receipts" in tables
    assert "runtime_turn_ref" in tu_cols

    # add_log with rt:* event_id uses INSERT OR IGNORE and returns the same row id on replay.
    ts = datetime.now(timezone.utc)
    id1 = db.add_log("s-sink", ts, "text", "first copy", event_id="rt:acp:step-1:1")
    id2 = db.add_log("s-sink", ts, "text", "duplicate copy", event_id="rt:acp:step-1:1")
    assert id1 == id2

    # Non-rt: empty event_id rows remain unconstrained (legacy compatibility).
    leg1 = db.add_log("s-sink", ts, "status", "status a", event_id="")
    leg2 = db.add_log("s-sink", ts, "status", "status b", event_id="")
    assert leg1 != leg2

    with db._conn(db_path) as c:
        rt_rows = c.execute(
            "SELECT id, content FROM logs WHERE session_id=? AND event_id=?",
            ("s-sink", "rt:acp:step-1:1"),
        ).fetchall()
    assert len(rt_rows) == 1
    assert rt_rows[0]["content"] == "first copy"

    # turn_usage_add / add_turn_usage dedupes by runtime_turn_ref even when event_id differs!
    ok1 = db.add_turn_usage(
        event_id="ev-first",
        session_id="s-sink",
        scope=str(work),
        runtime="antigravity",
        model=f"antigravity/{MODEL}",
        ok=True,
        stop_reason="end_turn",
        cost_usd=0.05,
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=20,
        cache_create_tokens=0,
        runtime_turn_ref="rt:acp:step-1",
    )
    ok2 = db.turn_usage_add(
        event_id="ev-replay-different-id",
        session_id="s-sink",
        scope=str(work),
        runtime="antigravity",
        model=f"antigravity/{MODEL}",
        ok=True,
        stop_reason="end_turn",
        cost_usd=0.05,
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=20,
        cache_create_tokens=0,
        runtime_turn_ref="rt:acp:step-1",
    )
    assert ok1 is True
    assert ok2 is False
    with db._conn(db_path) as c:
        tu_count = c.execute(
            "SELECT COUNT(*) FROM turn_usage WHERE runtime_turn_ref=?",
            ("rt:acp:step-1",),
        ).fetchone()[0]
        meas_count = c.execute("SELECT COUNT(*) FROM turn_usage_measurements").fetchone()[0]
    assert tu_count == 1
    assert meas_count == 1


def test_conflicting_payload_hash_fence_raises_and_leaves_db_unchanged(tmp_path, monkeypatch):
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    _create_db_session(sid="s-fence", name="fence-worker", scope=str(work), cwd=str(work))

    turn_ref = "step-fence:0"
    event_id = f"rt:acp:{turn_ref}:1"
    payload_a = {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Read file"}
    hash_a = _frame_payload_hash(payload_a)
    payload_b = {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "MUTATED"}
    hash_b = _frame_payload_hash(payload_b)
    assert hash_a != hash_b

    r1 = db.commit_runtime_event_receipt(
        turn_ref,
        1,
        event_id,
        hash_a,
        log_kwargs={
            "session_id": "s-fence",
            "type": "tool",
            "content": "Read file",
            "event_id": event_id,
        },
    )
    assert r1["status"] == "committed"
    assert isinstance(r1["log_id"], int)
    assert db.runtime_event_last_seq(turn_ref) == 1

    # Idempotent replay with identical payload_hash -> duplicate no-op, 0 extra log rows.
    r2 = db.commit_runtime_event_receipt(
        turn_ref,
        1,
        event_id,
        hash_a,
        log_kwargs={
            "session_id": "s-fence",
            "type": "tool",
            "content": "Read file",
            "event_id": event_id,
        },
    )
    assert r2["status"] == "duplicate"
    assert r2["log_id"] == r1["log_id"]

    # Divergent payload_hash for same (turn_ref, seq) -> fail closed with RuntimeReceiptConflictError!
    with pytest.raises(db.RuntimeReceiptConflictError) as exc_info:
        db.commit_runtime_event_receipt(
            turn_ref,
            1,
            event_id,
            hash_b,
            log_kwargs={
                "session_id": "s-fence",
                "type": "tool",
                "content": "MUTATED",
                "event_id": event_id,
            },
        )
    assert exc_info.value.turn_ref == turn_ref
    assert exc_info.value.seq == 1
    assert exc_info.value.expected_hash == hash_a
    assert exc_info.value.actual_hash == hash_b

    with db._conn(db_path) as c:
        receipts = c.execute(
            "SELECT * FROM runtime_event_receipts WHERE turn_ref=?",
            (turn_ref,),
        ).fetchall()
        logs = c.execute(
            "SELECT * FROM logs WHERE session_id=? AND event_id LIKE 'rt:%'",
            ("s-fence",),
        ).fetchall()
    assert len(receipts) == 1
    assert receipts[0]["payload_hash"] == hash_a
    assert len(logs) == 1
    assert logs[0]["content"] == "Read file"


# ── 2. Double-Restart During Replay (Offline Real Mux v2.1 Chaos Test) ──


@pytest.mark.asyncio
async def test_double_restart_during_replay_exact_once_logs_usage_and_post_commit_ack(
    vendor, tmp_path, monkeypatch
):
    """Stream seq 1..3 -> detach (restart #1) -> reattach, replay seq 4..5, detach AGAIN
    before step/ack (restart #2) -> reattach again -> finish step -> verify exact 1 copy
    of every log row, exact 1 turn_usage row (runtime_turn_ref), and step/ack after commit.
    """
    fake, home = vendor
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_ACP_DETACH_GRACE_S", "120")
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile="": home)

    # Control all updates deterministically (start with 0 auto-emitted updates on prompt).
    monkeypatch.setattr(mux_fixtures, "UPDATES", [])
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid="s-dbl", name="double-restart-worker", scope=str(work), cwd=str(work))

    async with listener(home, "orchestra"):
        checker = AcpMuxClient(home)
        await checker.connect()
        try:
            # ── Generation 1 (Web #1): start turn, receive seq 1..3, then detach ──
            s1 = AgentSession(
                id="s-dbl",
                name="double-restart-worker",
                role="worker",
                scope=str(work),
                cwd=str(work),
                model=f"antigravity/{MODEL}",
                backend_type="antigravity",
                profile="personal",
                mcp_servers=_orch_mcp_servers("s-dbl"),
            )
            await s1.send(
                "run double-restart chaos",
                provenance=USER_PROV,
            )
            assert s1.status == AgentStatus.RUNNING
            b1 = s1._backend
            assert isinstance(b1, AntigravityBackend)
            await asyncio.wait_for(b1.wait_for_submission(), timeout=3.0)
            native_sid = b1.session_id
            step_id = b1._active_step_id
            assert step_id
            owner = acp_mux.cached_profile(home)

            att1 = db.runtime_attachment_get("s-dbl")
            assert att1 is not None
            assert att1["runtime_kind"] == "acp_mux"
            assert att1["turn_ref"] == step_id

            # Emit seq 1..3: tool_call, tool_call_update (completed), agent_message_chunk.
            owner.listeners[native_sid]({
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-1",
                "title": "Read alpha",
                "kind": "read",
                "status": "in_progress",
            })
            owner.listeners[native_sid]({
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "alpha-ok"}}],
            })
            owner.listeners[native_sid]({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "part-one "},
            })

            # Wait for Web #1 to commit seq 1..3 receipts.
            for _ in range(100):
                if db.runtime_event_last_seq(step_id) >= 3:
                    break
                await asyncio.sleep(0.02)
            assert db.runtime_event_last_seq(step_id) == 3

            # Restart #1: graceful web stop detaches instead of cancelling!
            assert backend_survives(s1, target="web") is True
            await s1.stop()
            assert fake.cancelled.empty()
            for _ in range(50):
                active = await checker.list_active()
                if active["runs"] and active["runs"][0]["state"] == "detached":
                    break
                await asyncio.sleep(0.02)
            assert len(active["runs"]) == 1
            assert active["runs"][0]["state"] == "detached"
            assert active["runs"][0]["stepId"] == step_id
            assert db.runtime_attachment_get("s-dbl") is not None

            # While web is down (#1), mux receives seq 4..5!
            owner.listeners[native_sid]({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "part-two "},
            })
            owner.listeners[native_sid]({
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-2",
                "title": "Read beta",
                "kind": "read",
                "status": "in_progress",
            })

            # ── Generation 2 (Web #2): reattach, replay seq 4..5, detach AGAIN before step/ack ──
            s2 = AgentSession(
                id="s-dbl",
                name="double-restart-worker",
                role="worker",
                scope=str(work),
                cwd=str(work),
                model=f"antigravity/{MODEL}",
                backend_type="antigravity",
                profile="personal",
                mcp_servers=_orch_mcp_servers("s-dbl"),
            )
            att_for_s2 = db.runtime_attachment_get("s-dbl")
            assert att_for_s2 is not None
            res2 = await s2.reattach_turn(att_for_s2, probe_timeout_s=3.0)
            assert res2["reattached"] is True
            assert s2.status == AgentStatus.RUNNING

            # Wait until Web #2 commits seq 4 and 5 (flushing "part-one part-two " + tc-2!).
            for _ in range(100):
                if db.runtime_event_last_seq(step_id) >= 5:
                    break
                await asyncio.sleep(0.02)
            assert db.runtime_event_last_seq(step_id) == 5

            # Restart #2 MID-REPLAY (before terminal and before step/ack)!
            # Also deliberately keep an older after_seq=2 on the attachment row to prove
            # replaying already-committed seq 3..5 causes ZERO duplicates!
            assert backend_survives(s2, target="web") is True
            await s2.stop()
            assert fake.cancelled.empty()
            att_stale = db.runtime_attachment_get("s-dbl")
            assert att_stale is not None
            stale_payload = {**att_stale["payload"], "after_seq": 2}
            db.runtime_attachment_upsert("s-dbl", "acp_mux", step_id, "detached", stale_payload)

            for _ in range(50):
                active2 = await checker.list_active()
                if active2["runs"] and active2["runs"][0]["state"] == "detached":
                    break
                await asyncio.sleep(0.02)
            assert len(active2["runs"]) == 1
            assert active2["runs"][0]["state"] == "detached"

            # Emit seq 6..7 and finish step on fake ACP while Web #2 is down!
            owner.listeners[native_sid]({
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-2",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "beta-ok"}}],
            })
            owner.listeners[native_sid]({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "final-answer"},
            })
            fake.finish(native_sid, "end_turn")

            # Wait for mux to record terminal state (unacked!).
            for _ in range(50):
                active3 = await checker.list_active()
                if active3["runs"] and active3["runs"][0]["state"] == "terminal":
                    break
                await asyncio.sleep(0.02)
            assert len(active3["runs"]) == 1
            assert active3["runs"][0]["state"] == "terminal"

            # ── Generation 3 (Web #3): reattach with stale after_seq=2, finish, ack! ──
            s3 = AgentSession(
                id="s-dbl",
                name="double-restart-worker",
                role="worker",
                scope=str(work),
                cwd=str(work),
                model=f"antigravity/{MODEL}",
                backend_type="antigravity",
                profile="personal",
                mcp_servers=_orch_mcp_servers("s-dbl"),
            )
            att_for_s3 = db.runtime_attachment_get("s-dbl")
            assert att_for_s3 is not None
            res3 = await s3.reattach_turn(att_for_s3, probe_timeout_s=3.0)
            assert res3["reattached"] is True
            assert s3._listen_task is not None
            await asyncio.wait_for(s3._listen_task, timeout=5.0)
            assert s3.status == AgentStatus.IDLE

            # Verify step/ack was sent after terminal commit (mux released the terminal run!).
            active_after = await checker.list_active()
            assert active_after["runs"] == []

            # Verify runtime_attachments cleared!
            assert db.runtime_attachment_get("s-dbl") is None

            # Verify EXACT 1 copy of every rt:acp:* log row and NO lost text/tools!
            with db._conn(db_path) as c:
                rt_logs = [
                    dict(r)
                    for r in c.execute(
                        "SELECT id, type, content, event_id FROM logs "
                        "WHERE session_id=? AND event_id LIKE 'rt:%' ORDER BY id ASC",
                        ("s-dbl",),
                    ).fetchall()
                ]
                dup_events = c.execute(
                    "SELECT event_id, COUNT(*) AS cnt FROM logs "
                    "WHERE session_id=? AND event_id LIKE 'rt:%' "
                    "GROUP BY event_id HAVING cnt > 1",
                    ("s-dbl",),
                ).fetchall()
                tu_rows = [
                    dict(r)
                    for r in c.execute(
                        "SELECT event_id, runtime_turn_ref, ok, stop_reason FROM turn_usage WHERE session_id=?",
                        ("s-dbl",),
                    ).fetchall()
                ]
                receipt_seqs = [
                    r[0]
                    for r in c.execute(
                        "SELECT seq FROM runtime_event_receipts WHERE turn_ref=? ORDER BY seq ASC",
                        (step_id,),
                    ).fetchall()
                ]

            assert dup_events == []
            assert receipt_seqs == [1, 2, 3, 4, 5, 6, 7]
            # Expect: tc-1 tool_use (seq 1), tc-1 tool_result (seq 2), flushed text "part-one part-two " (seq 3),
            # tc-2 tool_use (seq 5), tc-2 tool_result (seq 6), trailing text "final-answer" (seq 7).
            content_rt_logs = [r for r in rt_logs if not r["event_id"].endswith(":turn_end")]
            rt_by_eid = {r["event_id"]: r for r in content_rt_logs}
            assert len(content_rt_logs) == 6
            assert rt_by_eid[f"rt:acp:{step_id}:1"]["type"] == "tool"
            assert rt_by_eid[f"rt:acp:{step_id}:2"]["type"] == "tool_result"
            assert rt_by_eid[f"rt:acp:{step_id}:3"]["type"] == "text"
            assert rt_by_eid[f"rt:acp:{step_id}:3"]["content"] == "part-one part-two "
            assert rt_by_eid[f"rt:acp:{step_id}:5"]["type"] == "tool"
            assert rt_by_eid[f"rt:acp:{step_id}:6"]["type"] == "tool_result"
            assert rt_by_eid[f"rt:acp:{step_id}:7"]["type"] == "text"
            assert rt_by_eid[f"rt:acp:{step_id}:7"]["content"] == "final-answer"

            # Verify EXACT 1 turn_usage row with runtime_turn_ref!
            assert len(tu_rows) == 1
            assert tu_rows[0]["runtime_turn_ref"] == f"rt:acp:{step_id}"
            assert tu_rows[0]["ok"] == 1
            assert tu_rows[0]["stop_reason"] == "end_turn"
            assert fake.starts == 1
        finally:
            await checker.disconnect()


# ── 3. Steer-During-Downtime-Becomes-Steer ──


@pytest.mark.asyncio
async def test_steer_during_downtime_hits_reattached_running_turn_as_steer(
    vendor, tmp_path, monkeypatch
):
    """Web detaches while ACP turn is live -> a queued message delivery arrives during
    downtime -> boot runs auto_resume_all() -> reattaches ACP turn as RUNNING FIRST ->
    delivery routes as a steer to the reattached RUNNING turn (NOT a new turn).
    """
    fake, home = vendor
    db_path = _init_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_ACP_DETACH_GRACE_S", "120")
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile="": home)

    monkeypatch.setattr(
        mux_fixtures,
        "UPDATES",
        [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working..."}}],
    )
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid="s-steer", name="steer-acp-worker", scope=str(work), cwd=str(work))

    async with listener(home, "orchestra"):
        # Generation 1: start live ACP turn and detach cleanly.
        s1 = AgentSession(
            id="s-steer",
            name="steer-acp-worker",
            role="worker",
            scope=str(work),
            cwd=str(work),
            branch="",
            model=f"antigravity/{MODEL}",
            backend_type="antigravity",
            profile="personal",
            mcp_servers=_orch_mcp_servers("s-steer"),
        )
        await s1.send("initial work", provenance=USER_PROV)
        b1 = s1._backend
        assert isinstance(b1, AntigravityBackend)
        await asyncio.wait_for(b1.wait_for_submission(), timeout=3.0)
        native_sid = b1.session_id
        step_id = b1._active_step_id
        assert s1.status == AgentStatus.RUNNING

        await s1.stop()
        await s1._drain_persist()
        assert fake.cancelled.empty()

        # During web downtime: enqueue a durable message delivery targeting s-steer!
        from app import deps, message_deliveries, restart_drain

        delivery_id = str(uuid.uuid4())
        resource, status_code = await message_deliveries.accept_message_delivery(
            delivery_id=delivery_id,
            source_session_id=None,
            source_principal="owner:dashboard",
            source_name="owner",
            source_scope=str(work),
            target_session_id="s-steer",
            target_name="steer-acp-worker",
            target_scope=str(work),
            target_task_id="",
            target_generation=restart_drain._session_generation(s1),
            message="steer arriving during web downtime",
            rendered_message="steer arriving during web downtime",
            wake=False,
            provenance=USER_PROV,
        )
        assert status_code == 202
        assert resource["delivery_state"] == "QUEUED"

        # Generation 2: fresh SessionManager boots -> auto_resume_all() runs FIRST!
        mgr = SessionManager()
        monkeypatch.setattr(deps, "manager", mgr)
        monkeypatch.setattr(message_deliveries, "manager", mgr, raising=False)
        await mgr.auto_resume_all()

        assert "s-steer" in mgr.sessions
        s2 = mgr.sessions["s-steer"]
        assert mgr._last_reattach_outcomes["s-steer"]["reattached"] is True
        assert s2.status == AgentStatus.RUNNING
        assert s2._restart_cut_pending is False

        # Now drain message_deliveries (as lifespan does AFTER auto_resume_all()):
        delivery_task = asyncio.create_task(message_deliveries.run_message_delivery(delivery_id))

        # The reattached turn receives the steer via soft cancel -> finish cancelled step ->
        # follow-up steered prompt is sent on the SAME session!
        cancelled_method, cancelled_sid = await asyncio.wait_for(fake.cancelled.get(), timeout=5.0)
        assert cancelled_method == "session/cancel"
        assert cancelled_sid == native_sid
        fake.finish(native_sid, "cancelled")

        # Wait for the steered delivery to be marked SUBMITTED!
        await asyncio.wait_for(delivery_task, timeout=5.0)
        deliv_row = message_deliveries._row(delivery_id)
        assert deliv_row is not None
        assert deliv_row["state"] == "SUBMITTED"

        # Finish the steered step cleanly!
        fake.finish(native_sid, "end_turn")
        assert s2._listen_task is not None
        await asyncio.wait_for(s2._listen_task, timeout=5.0)
        assert s2.status == AgentStatus.IDLE

        # Verify steer semantics:
        # 1) Exact 1 session/new (same native conversation, NOT a new turn!)
        # 2) Exact 2 session/prompt (initial + steered follow-up)
        # 3) Status log records "message steered into active Antigravity turn"
        # 4) Zero V-919 restart cut notices!
        prompt_reqs = [p for m, p in fake.requests if m == "session/prompt"]
        assert len(prompt_reqs) == 2
        assert "steer arriving during web downtime" in json.dumps(prompt_reqs[1])
        assert [m for m, _ in fake.requests].count("session/new") == 1

        pending_futures = list(s2._log_futures)
        if pending_futures:
            await asyncio.gather(*pending_futures, return_exceptions=True)

        with db._conn(db_path) as c:
            status_logs = [
                r["content"]
                for r in c.execute(
                    "SELECT content FROM logs WHERE session_id=? AND type='status'",
                    ("s-steer",),
                ).fetchall()
            ]
            cut_rows = c.execute(
                "SELECT session_id FROM restart_cut_turns WHERE session_id=?",
                ("s-steer",),
            ).fetchall()
        assert any("message steered into active Antigravity turn" in msg for msg in status_logs)
        assert cut_rows == []


# ── 4. backend_survives in DrainController ──


@pytest.mark.asyncio
async def test_drain_controller_backend_survives_and_kill_switches(vendor, tmp_path, monkeypatch):
    """Surviving ACP session (detach_grace_s=120, target='web') commits SOFT_DRAIN immediately
    with cut_names=[] and surviving=[name], calling backend.detach() without cancelling.
    detach_grace_s=0 or target='all' keeps it in busy/waiting_on!
    """
    fake, home = vendor
    _init_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_ACP_DETACH_GRACE_S", "120")
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile="": home)

    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid="s-drain", name="surviving-acp", scope=str(work), cwd=str(work))

    async with listener(home, "orchestra"):
        session = AgentSession(
            id="s-drain",
            name="surviving-acp",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model=f"antigravity/{MODEL}",
            backend_type="antigravity",
            profile="personal",
            mcp_servers=_orch_mcp_servers("s-drain"),
        )
        await session.send("long running turn", provenance=USER_PROV)
        backend = session._backend
        assert isinstance(backend, AntigravityBackend)
        await asyncio.wait_for(backend.wait_for_submission(), timeout=3.0)
        native_sid = backend.session_id

        # Positive survival check for target='web'
        assert backend_survives(session, target="web") is True
        # Non-web targets MUST return False
        assert backend_survives(session, target="all") is False
        assert backend_survives(session, target="mux") is False
        # In-process compaction MUST return False
        session._compacting = True
        assert backend_survives(session, target="web") is False
        session._compacting = False

        # Kill-switch ORCHESTRA_ACP_DETACH_GRACE_S=0 MUST keep session in busy!
        mgr = SimpleNamespace(sessions={"s-drain": session})
        drain_zero = DrainController(mgr)
        with monkeypatch.context() as mp:
            mp.setenv("ORCHESTRA_ACP_DETACH_GRACE_S", "0")
            assert backend_survives(session, target="web") is False
            committed_zero = asyncio.Event()

            async def _on_commit_zero(drain_id, remaining, wake_req):
                committed_zero.set()
                return {"ok": True}

            res_zero = drain_zero.arm_soft_drain(
                reason="kill-switch test",
                mode="graceful",
                drain_timeout_s=10,
                target="web",
                on_commit=_on_commit_zero,
            )
            assert res_zero["busy_agents"] == ["surviving-acp"]
            assert res_zero["surviving"] == []
            st_zero = drain_zero.status_payload()
            assert st_zero["waiting_on"] == ["surviving-acp"]
            assert [b["session"] for b in st_zero["busy"]] == ["surviving-acp"]
            assert st_zero["surviving"] == []
            await asyncio.sleep(0.05)
            assert not committed_zero.is_set()
            assert drain_zero.state is DrainState.SOFT_DRAIN
            drain_zero.cancel()

        # target="all" MUST also keep session in busy!
        drain_all = DrainController(mgr)
        committed_all = asyncio.Event()

        async def _on_commit_all(drain_id, remaining, wake_req):
            committed_all.set()
            return {"ok": True}

        res_all = drain_all.arm_soft_drain(
            reason="all-target test",
            mode="graceful",
            drain_timeout_s=10,
            target="all",
            on_commit=_on_commit_all,
        )
        assert res_all["busy_agents"] == ["surviving-acp"]
        assert res_all["surviving"] == []
        await asyncio.sleep(0.05)
        assert not committed_all.is_set()
        drain_all.cancel()

        # target="web" with detach_grace_s=120 MUST commit IMMEDIATELY with cut_names=[] & surviving=[name],
        # calling backend.detach() without cancelling the mux step!
        drain_web = DrainController(mgr)
        committed_web = asyncio.Event()
        commit_remaining: list = []

        async def _on_commit_web(drain_id, remaining, wake_req):
            commit_remaining.extend(remaining)
            committed_web.set()
            return {"ok": True}

        res_web = drain_web.arm_soft_drain(
            reason="web-restart test",
            mode="graceful",
            drain_timeout_s=10,
            target="web",
            on_commit=_on_commit_web,
        )
        assert res_web["busy_agents"] == []
        assert res_web["surviving"] == ["surviving-acp"]
        await asyncio.wait_for(committed_web.wait(), timeout=2.0)
        assert drain_web.state is DrainState.COMMITTING
        assert commit_remaining == []
        st_web = drain_web.status_payload()
        assert st_web["waiting_on"] == []
        assert st_web["busy"] == []
        assert st_web["surviving"] == ["surviving-acp"]
        assert st_web["last_outcome"]["result"] == "committed"
        assert st_web["last_outcome"]["cut_names"] == []
        assert st_web["last_outcome"]["surviving"] == ["surviving-acp"]
        assert backend._detached is True
        assert fake.cancelled.empty()

        # Confirm mux still holds the detached step cleanly.
        checker = AcpMuxClient(home)
        await checker.connect()
        try:
            for _ in range(50):
                active = await checker.list_active()
                if active["runs"] and active["runs"][0]["state"] == "detached":
                    break
                await asyncio.sleep(0.02)
            assert len(active["runs"]) == 1
            assert active["runs"][0]["state"] == "detached"
            fake.finish(native_sid, "end_turn")
        finally:
            await checker.disconnect()


# ── 5. Web-Writer flock Fence + Authoritative Absent Cleanup + Conflict Fail-Closed ──


def test_web_writer_flock_fails_fast_and_releases_cleanly(tmp_path):
    lock_path = tmp_path / ".web-writer.lock"
    h1 = app_main.acquire_web_writer_lock(lock_path)
    try:
        assert lock_path.is_file()
        assert f"pid={os.getpid()}" in lock_path.read_text(encoding="utf-8")

        # Second in-process open fd fails fast with WebWriterLockError (subclass of RuntimeError).
        with pytest.raises(app_main.WebWriterLockError) as exc_info:
            app_main.acquire_web_writer_lock(lock_path)
        assert isinstance(exc_info.value, RuntimeError)
        assert isinstance(exc_info.value.__cause__, BlockingIOError)

        # Cross-process flock check proves OS-level enforcement AND O_CLOEXEC isolation!
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, sys; "
                    "f = open(sys.argv[1], 'r+'); "
                    "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)"
                ),
                str(lock_path),
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert probe.returncode != 0
        assert "BlockingIOError" in probe.stderr
    finally:
        app_main.release_web_writer_lock(h1)

    # Immediately after release, acquisition succeeds again.
    h2 = app_main.acquire_web_writer_lock(lock_path)
    try:
        assert h2 is not None
    finally:
        app_main.release_web_writer_lock(h2)


@pytest.mark.asyncio
async def test_reattach_clears_attachment_when_mux_list_active_reports_absent(
    vendor, tmp_path, monkeypatch
):
    _, home = vendor
    _init_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile="": home)

    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid="s-absent", name="absent-acp", scope=str(work), cwd=str(work))
    db.runtime_attachment_upsert(
        "s-absent",
        "acp_mux",
        "missing-step:0",
        "detached",
        {
            "step_id": "missing-step:0",
            "app_session_id": "s-absent",
            "mux_home": str(home),
            "after_seq": 0,
        },
    )

    async with listener(home, "orchestra"):
        session = AgentSession(
            id="s-absent",
            name="absent-acp",
            role="worker",
            scope=str(work),
            cwd=str(work),
            model=f"antigravity/{MODEL}",
            backend_type="antigravity",
            profile="personal",
        )
        att = db.runtime_attachment_get("s-absent")
        assert att is not None
        res = await session.reattach_turn(att, probe_timeout_s=3.0)
        assert res["reattached"] is False
        assert res["status"] == "absent"
        assert db.runtime_attachment_get("s-absent") is None


@pytest.mark.asyncio
async def test_reattach_receipt_conflict_fails_closed_without_step_ack(
    vendor, tmp_path, monkeypatch
):
    fake, home = vendor
    _init_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCHESTRA_EXTERNAL_ACP_MUX", "1")
    monkeypatch.setenv("ORCHESTRA_ACP_DETACH_GRACE_S", "120")
    monkeypatch.setenv("ORCHESTRA_ACP_OFFLINE", "1")
    monkeypatch.setattr(backend_antigravity, "canonical_profile", lambda profile="": home)

    monkeypatch.setattr(mux_fixtures, "UPDATES", [])
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _create_db_session(sid="s-conf", name="conflict-acp", scope=str(work), cwd=str(work))

    async with listener(home, "orchestra"):
        b1 = _make_standalone_backend(home, work, app_sid="s-conf")
        await b1.connect()
        await b1.send(InjectedMessage("start", USER_PROV, ""))
        await asyncio.wait_for(b1.wait_for_submission(), timeout=3.0)
        native_sid = b1.session_id
        step_id = b1._active_step_id
        owner = acp_mux.cached_profile(home)

        # Detach before emitting seq 1.
        assert await b1.detach() is True

        # Pre-seed a conflicting payload_hash for (step_id, 1) in runtime_event_receipts.
        db.commit_runtime_event_receipt(
            step_id,
            1,
            f"rt:acp:{step_id}:1",
            "0" * 64,
            log_kwargs={
                "session_id": "s-conf",
                "type": "text",
                "content": "preexisting-original",
                "event_id": f"rt:acp:{step_id}:1",
            },
        )

        # Emit seq 1 with a different payload and finish step.
        owner.listeners[native_sid]({
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "divergent-payload"},
        })
        fake.finish(native_sid, "end_turn")

        b2 = _make_standalone_backend(home, work, app_sid="s-conf")
        att = db.runtime_attachment_get("s-conf")
        assert att is not None
        res = await b2.reattach(att, after_seq=0, probe_timeout_s=3.0)
        assert res["reattached"] is True
        events = [ev async for ev in b2.events()]
        assert isinstance(b2._last_reattach_error, db.RuntimeReceiptConflictError)
        assert any(ev.type == "error" and "conflict" in ev.content.lower() for ev in events)

        # Mux MUST NOT have received step/ack (terminal run stays retained in listActive!).
        checker = AcpMuxClient(home)
        await checker.connect()
        try:
            active = await checker.list_active()
            assert len(active["runs"]) == 1
            assert active["runs"][0]["stepId"] == step_id
        finally:
            await checker.disconnect()
            await b2.disconnect()
