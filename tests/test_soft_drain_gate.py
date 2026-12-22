"""PR-1B Zero-Downtime Step 1 — Honest Soft-Drain Gate & Chaos 1 tests."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from app import (
    bg_jobs,
    db,
    deps,
    dreaming,
    initial_deliveries,
    mailbox,
    main as app_main,
    message_deliveries as deliveries,
    quota_queue,
    restart_drain,
    tg_bridge,
    timers,
)
from app.events import InjectedMessage, MessageProvenance
from app.manager import SessionManager
from app.restart_drain import (
    DrainController,
    DrainState,
    DrainingRefused,
    NS_DRAIN,
    Parked,
    admit_execution,
    backend_survives,
    park_execution,
)
from app.routes import sessions as session_routes, system as system_routes
from app.session import AgentSession
from app.session_state import AgentStatus
from tests.test_session import _MockBackend


USER_PROV = MessageProvenance(origin="user", senders=("user",), subtype="dashboard")
AGENT_PROV = MessageProvenance(origin="agent", senders=("peer-1",), subtype="direct_message")


def _make_session(
    tmp_path: Path,
    *,
    sid: str,
    name: str,
    role: str = "worker",
    is_orchestrator: bool = False,
    model: str = "hub-gpt-6.2-sol",
    status: AgentStatus = AgentStatus.IDLE,
) -> AgentSession:
    scope = str(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    db.save_session(
        dict(
            id=sid,
            name=name,
            scope=scope,
            cwd=scope,
            model=model,
            system_prompt="",
            status=status.value,
            session_id=f"native-{sid}",
            cost_usd=0.0,
            worktree_path="",
            branch="main",
            base_branch="main",
            needs_switch=0,
            task_id="",
            role=role,
            is_orchestrator=is_orchestrator,
            color="",
            created_at=now,
            finished_at=None,
            parent_name="",
        )
    )
    session = AgentSession(
        id=sid,
        name=name,
        scope=scope,
        cwd=scope,
        model=model,
        role=role,
        is_orchestrator=is_orchestrator,
        pipeline="default",
    )
    session.session_id = f"native-{sid}"
    session.status = status
    return session


# ── 1. AST Allowlist Contract Test ──

# Audited provider-execution call sites across app/**/*.py.
# Any new `backend.send(` / `_backend.send(` or `_start_turn_state(` site outside this
# allowlist MUST be audited against PR-1B's Unified Admission Table (`admit_execution`).
_AUDITED_PROVIDER_CALL_SITES: dict[tuple[str, str, str], int] = {
    ("app/eval_admission.py", "managed_call.run", "backend.send"): 1,
    ("app/session.py", "AgentSession.send", "backend.send"): 5,
    ("app/session.py", "AgentSession.send", "_start_turn_state"): 1,
    ("app/session.py", "AgentSession._flush_pending", "_start_turn_state"): 1,
    ("app/session.py", "AgentSession._flush_pending", "backend.send"): 1,
    ("app/session.py", "AgentSession._agentic_audit_summary.run_pass", "backend.send"): 1,
    ("app/session.py", "AgentSession.compact.start_summary_turn", "backend.send"): 1,
    # Scratch and recovery ACK are reserved compaction substeps. Recheck after connect and at deferred ACP submission.
    ("app/session.py", "AgentSession.compact.send_recovery", "backend.send"): 1,
    ("app/session.py", "AgentSession.compact.start_ack_turn", "_start_turn_state"): 1,
    ("app/session.py", "AgentSession.compact.start_ack_turn", "backend.send"): 1,
    ("app/session_hibernate.py", "HibernateManager.heartbeat_loop", "_backend.send"): 1,
    ("app/session_turns.py", "TurnManager.steer_turn_end_holds", "backend.send"): 1,
}


class _CallSiteCollector(ast.NodeVisitor):
    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.stack: list[str] = []
        self.counts: dict[tuple[str, str, str], int] = {}
        self.admit_scopes: set[tuple[str, str]] = set()

    def _visit_scope(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node, node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        qual = ".".join(self.stack) or "<module>"
        if isinstance(node.func, ast.Name) and node.func.id == "admit_execution":
            self.admit_scopes.add((self.relpath, qual))
        elif isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "admit_execution":
                self.admit_scopes.add((self.relpath, qual))
            elif attr == "_start_turn_state":
                key = (self.relpath, qual, "_start_turn_state")
                self.counts[key] = self.counts.get(key, 0) + 1
            elif attr == "send":
                val = node.func.value
                val_name = getattr(val, "id", None) or getattr(val, "attr", None)
                if val_name in ("backend", "_backend"):
                    key = (self.relpath, qual, f"{val_name}.send")
                    self.counts[key] = self.counts.get(key, 0) + 1
        self.generic_visit(node)


def test_ast_allowlist_for_provider_starts_and_sends():
    app_root = Path(__file__).resolve().parent.parent / "app"
    observed: dict[tuple[str, str, str], int] = {}
    admit_scopes: set[tuple[str, str]] = set()

    for py_file in sorted(app_root.rglob("*.py")):
        relpath = py_file.relative_to(app_root.parent).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=relpath)
        collector = _CallSiteCollector(relpath)
        collector.visit(tree)
        for key, count in collector.counts.items():
            observed[key] = observed.get(key, 0) + count
        admit_scopes |= collector.admit_scopes

    unexpected = set(observed) - set(_AUDITED_PROVIDER_CALL_SITES)
    missing = set(_AUDITED_PROVIDER_CALL_SITES) - set(observed)
    assert not unexpected, (
        f"Unaudited backend.send / _start_turn_state call site(s) detected: {sorted(unexpected)}"
    )
    assert not missing, f"Stale allowlist entries no longer present: {sorted(missing)}"
    assert observed == _AUDITED_PROVIDER_CALL_SITES

    # Every enclosing function with a provider start/send MUST call admit_execution.
    for relpath, qual, _kind in _AUDITED_PROVIDER_CALL_SITES:
        assert (relpath, qual) in admit_scopes, (
            f"Provider start/send scope {(relpath, qual)} is missing admit_execution()"
        )


# ── 2. Unified Admission & Zero-Leak Parking Test ──


@pytest.mark.asyncio
async def test_soft_drain_parks_every_ingress_with_zero_new_starts_and_resumes_all(
    tmp_path, monkeypatch,
):
    db.init_db()
    mgr = SessionManager()
    monkeypatch.setattr(deps, "manager", mgr)
    monkeypatch.setattr(session_routes, "manager", mgr)
    monkeypatch.setattr(system_routes, "manager", mgr)
    monkeypatch.setattr(tg_bridge, "_manager", mgr)
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(deliveries, "_target_runner_tasks", {})
    monkeypatch.setattr(deliveries, "_target_delivery_locks", {})
    monkeypatch.setattr(initial_deliveries, "_runner_tasks", {})
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda *a, **kw: None)
    monkeypatch.setattr(app_main, "_mutating_admission_open", True)
    monkeypatch.setattr(app_main, "schedule_restart_inbox_drain", MagicMock())

    idle_session = _make_session(tmp_path, sid="s-idle", name="worker-idle", status=AgentStatus.IDLE)
    running_holder = _make_session(
        tmp_path, sid="s-holder", name="holder-busy", status=AgentStatus.RUNNING,
    )
    mgr.sessions[idle_session.id] = idle_session
    mgr.sessions[running_holder.id] = running_holder

    # Mock backend for idle_session so post-reopen replay executes cleanly and records turns.
    replayed_texts: list[str] = []

    class _RecordingBackend(_MockBackend):
        async def send(self, message, **kwargs):
            text = message.text if isinstance(message, InjectedMessage) else str(message)
            replayed_texts.append(text)
            await super().send(text)
            self.finish()

    backend = _RecordingBackend()
    monkeypatch.setattr(idle_session, "_make_backend", lambda *a, **kw: backend)
    monkeypatch.setattr(idle_session, "_auto_switch_before_delivery", AsyncMock(), raising=False)
    monkeypatch.setattr(mgr, "_auto_switch_before_delivery", AsyncMock())
    monkeypatch.setattr(mgr, "ensure_loaded", AsyncMock(return_value=idle_session))
    monkeypatch.setattr(mgr, "ensure_loaded_by_id", AsyncMock(return_value=idle_session))

    # Seal into SOFT_DRAIN (holder-busy keeps it open in SOFT_DRAIN).
    commit_cb = AsyncMock(return_value={"ok": True})
    armed = mgr.drain.arm_soft_drain(
        reason="ingress flood test",
        mode="graceful",
        drain_timeout_s=60,
        requested_by="Orchestra-orchestrator",
        on_commit=commit_cb,
    )
    assert armed["state"] == DrainState.SOFT_DRAIN.value
    assert mgr.drain.provider_starts == {"new": 0, "substep": 0}
    assert backend_survives(idle_session, "web") is False

    # (A) Keyed message_deliveries (direct_message — NOT cron!): must park as QUEUED, never FAILED_BEFORE_SUBMIT.
    did_direct = str(uuid.uuid4())
    res_direct, st_direct = await deliveries.accept_message_delivery(
        delivery_id=did_direct,
        source_session_id="src-1",
        source_principal="mcp:src-1",
        source_name="peer-1",
        source_scope=str(tmp_path),
        target_session_id=idle_session.id,
        target_name=idle_session.name,
        target_scope=str(tmp_path),
        target_generation=restart_drain._session_generation(idle_session),
        message="keyed direct during soft drain",
        rendered_message="[from:peer-1] keyed direct during soft drain",
        provenance=AGENT_PROV,
    )
    assert st_direct == 202
    task = deliveries._target_runner_tasks.get(idle_session.id)
    if task is not None:
        await asyncio.wait_for(task, timeout=2)
    assert deliveries._row(did_direct)["state"] == "QUEUED"

    # (B) Dashboard POST /api/sessions/{name}/send -> HTTP 202 {"parked": true, "delivery_id": ...} + X-Orchestra-Drain.
    mini_app = FastAPI()
    mini_app.include_router(session_routes.router)
    mini_app.add_middleware(app_main.RequestCensusMiddleware)
    monkeypatch.setattr(app_main, "manager", mgr)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mini_app), base_url="http://test",
    ) as client:
        resp = await client.post(
            f"/api/sessions/{idle_session.name}/send",
            json={"message": "dashboard msg during drain", "scope": str(tmp_path), "channel": "dashboard"},
        )
    assert resp.status_code == 202
    dash_body = resp.json()
    assert dash_body["ok"] is True and dash_body["parked"] is True and dash_body["delivery_id"]
    assert "x-orchestra-drain" in resp.headers
    assert resp.headers["x-orchestra-drain"].startswith("state=soft_drain;remaining_s=")
    did_dash = dash_body["delivery_id"]
    assert deliveries._row(did_dash)["state"] == "QUEUED"

    # (C) Telegram ingress during SOFT_DRAIN -> parks cleanly & replies short waiting notice.
    tg_replies: list[tuple[int, str]] = []
    monkeypatch.setattr(tg_bridge, "bot", object())
    monkeypatch.setattr(
        tg_bridge,
        "_tg_send_safe",
        AsyncMock(side_effect=lambda cid, text, **kw: tg_replies.append((cid, text))),
    )
    tg_msg = SimpleNamespace(chat=SimpleNamespace(id=777), message_id=42, message_thread_id=None)
    await tg_bridge._flush_batch(idle_session.id, [(tg_msg, "tg hello during soft drain", None)])
    assert tg_replies == [(777, "⏳ принято, доставлю после рестарта")]
    did_tg = str(uuid.uuid5(NS_DRAIN, "tg:777:42"))
    assert deliveries._row(did_tg)["state"] == "QUEUED"
    # Repeat with same TG update/message_id deduplicates cleanly (no second row).
    await tg_bridge._flush_batch(idle_session.id, [(tg_msg, "tg hello during soft drain", None)])
    assert deliveries._row(did_tg)["state"] == "QUEUED"

    # (D) bg_jobs completion during SOFT_DRAIN -> parks with uuid5(bg:job_id:completed) BEFORE bg_finish_trigger.
    bg = bg_jobs.BgJobManager()
    bg.set_session_manager(mgr)
    job_id = "bgjob-soft-1"
    now_iso = datetime.now(timezone.utc).isoformat()
    db.bg_save_job(
        {
            "id": job_id,
            "type": "run",
            "config": '{"command": "echo ok"}',
            "message": "check build",
            "target_session_id": idle_session.id,
            "target_name": idle_session.name,
            "target_scope": str(tmp_path),
            "created_by_name": idle_session.name,
            "status": "active",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "trigger_at": None,
            "created_at": now_iso,
            "last_output": "",
        }
    )
    await bg._trigger(job_id, "check build", idle_session.name, str(tmp_path), output="BUILD OK")
    did_bg = str(uuid.uuid5(NS_DRAIN, f"bg:{job_id}:completed"))
    assert deliveries._row(did_bg)["state"] == "QUEUED"
    assert db.bg_get_job(job_id)["status"] == "triggered"

    # (E) Timers & mailbox.wake_recipient -> row inserted, wake suppressed BEFORE claim().
    timers.set_timer(
        idle_session.name,
        str(tmp_path),
        "timer ping during drain",
        idempotency_key="drain-ping",
        kind="follow_up",
        due_at=datetime.now(timezone.utc).timestamp() - 5,
    )
    fired = await timers.tick_timers(mgr)
    assert fired == 1
    woke = await mailbox.wake_recipient(idle_session.name, str(tmp_path), manager=mgr, coalesce_delay_s=0.0)
    assert woke is False
    mb_rows = mailbox.pending(idle_session.name, str(tmp_path))
    assert len(mb_rows) == 1 and mb_rows[0]["claimed_at"] is None

    # (F) _flush_pending -> parks with chat_logged=True (pre-logged once -> no duplicate bubble on replay).
    idle_session._log("user_message", "already logged pending text", provenance=USER_PROV)
    idle_session._pending_messages = ["already logged pending text"]
    idle_session._pending_owner_initiated_turn = True
    await idle_session._flush_pending()
    assert idle_session._pending_messages == []

    # (G) _auto_continue, _rate_limit_retry, _retry_after_server_error -> all park durably!
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))
    await idle_session._auto_continue(idle_session._turn_gen)
    await idle_session._rate_limit_retry(0, idle_session._turn_gen)
    await idle_session._retry_after_server_error(0, idle_session._turn_gen)
    monkeypatch.setattr(asyncio, "sleep", orig_sleep)

    # (H) New compaction refused cleanly (0 starts, _compacting stays False).
    compact_res = await idle_session.compact()
    assert compact_res["ok"] is False
    assert idle_session._compacting is False

    # (I) Initial delivery for a newly spawned worker stays QUEUED (never FAILED_BEFORE_SUBMIT).
    fresh_worker = _make_session(tmp_path, sid="s-fresh", name="worker-fresh", status=AgentStatus.IDLE)
    fresh_backend = _RecordingBackend()
    monkeypatch.setattr(fresh_worker, "_make_backend", lambda *a, **kw: fresh_backend)
    mgr.sessions[fresh_worker.id] = fresh_worker
    monkeypatch.setattr(
        mgr,
        "ensure_loaded_by_id",
        AsyncMock(side_effect=lambda sid: mgr.sessions.get(sid)),
    )
    did_init = str(uuid.uuid4())
    await initial_deliveries.accept_initial_delivery(
        delivery_id=did_init,
        session_id=fresh_worker.id,
        worker_name=fresh_worker.name,
        scope=str(tmp_path),
        sender="Orchestra-orchestrator",
        message="initial task during drain",
        provenance=AGENT_PROV,
    )
    await initial_deliveries.run_initial_delivery(did_init, manager=mgr)
    assert initial_deliveries._delivery_payload(did_init)["state"] == "QUEUED"

    # (J) quota_queue & dreaming start nothing during SOFT_DRAIN.
    assert await quota_queue.release_waiting() == 0
    dream_res = dreaming.run_dreaming_pass(mgr)
    assert dream_res["skipped_draining"] is True

    # (K) eval_admission gate refuses new starts.
    with pytest.raises(DrainingRefused):
        admit_execution(SimpleNamespace(name="eval:run-1"), kind="new", manager=mgr)

    # INVARIANT CHECKS DURING SOFT_DRAIN:
    assert mgr.drain.provider_starts["new"] == 0
    assert replayed_texts == []
    assert idle_session.status is AgentStatus.IDLE
    with db._conn() as conn:
        failed_msg = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state='FAILED_BEFORE_SUBMIT'"
        ).fetchone()[0]
        failed_init = conn.execute(
            "SELECT COUNT(*) FROM initial_deliveries WHERE state='FAILED_BEFORE_SUBMIT'"
        ).fetchone()[0]
        queued_msg = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state='QUEUED'"
        ).fetchone()[0]
    assert failed_msg == 0
    assert failed_init == 0
    assert queued_msg >= 8  # direct + dash + tg + bg + flush_pending + 3 retries/continues

    # Now cancel SOFT_DRAIN -> re-arms ALL durable queues and drains 100% cleanly!
    cancel_res = mgr.drain.cancel()
    assert cancel_res["cancelled"] is True and cancel_res["state"] == DrainState.OPEN.value
    commit_cb.assert_not_awaited()

    # Wait for message delivery runner, initial delivery runner, and mailbox wake to finish.
    for _ in range(200):
        await asyncio.sleep(0.05)
        with db._conn() as conn:
            still_queued_msg = conn.execute(
                "SELECT COUNT(*) FROM message_deliveries WHERE state IN ('QUEUED','PREPARING','DISPATCHING')"
            ).fetchone()[0]
            still_queued_init = conn.execute(
                "SELECT COUNT(*) FROM initial_deliveries WHERE state IN ('QUEUED','PREPARING','DISPATCHING')"
            ).fetchone()[0]
        still_mb = mailbox.pending(idle_session.name, str(tmp_path))
        if still_queued_msg == 0 and still_queued_init == 0 and not still_mb:
            break
        # If idle_session is idle with a queued message, ensure runner catches up cleanly.
        if idle_session.status is AgentStatus.IDLE and still_queued_msg > 0:
            deliveries.ensure_target_runner(idle_session.id, manager=mgr)

    with db._conn() as conn:
        states = [
            r[0]
            for r in conn.execute("SELECT state FROM message_deliveries").fetchall()
        ]
        init_state = conn.execute(
            "SELECT state FROM initial_deliveries WHERE delivery_id=?", (did_init,),
        ).fetchone()[0]
        # Verify chat_logged=True parked pending message produced ZERO duplicate user bubbles!
        dup_pending = conn.execute(
            "SELECT COUNT(*) FROM logs WHERE session_id=? AND type='user_message' AND content=?",
            (idle_session.id, "already logged pending text"),
        ).fetchone()[0]

    assert all(st == "SUBMITTED" for st in states), f"unexpected states: {states}"
    assert init_state == "SUBMITTED"
    assert not mailbox.pending(idle_session.name, str(tmp_path))
    assert dup_pending == 1, f"expected 1 user bubble for chat_logged=True message, got {dup_pending}"


# ── 3. Same-Turn Steer, Bounded Substep, and HTTP Open Test ──


@pytest.mark.asyncio
async def test_soft_drain_keeps_same_turn_steer_substeps_and_mcp_http_open(tmp_path, monkeypatch):
    db.init_db()
    mgr = SessionManager()
    monkeypatch.setattr(deps, "manager", mgr)
    monkeypatch.setattr(app_main, "manager", mgr)
    monkeypatch.setattr(session_routes, "manager", mgr)
    monkeypatch.setattr(system_routes, "manager", mgr)
    monkeypatch.setattr(app_main, "_mutating_admission_open", True)

    running = _make_session(
        tmp_path, sid="s-run", name="worker-running", model="gpt-6.2-sol", status=AgentStatus.RUNNING,
    )
    steered_payloads: list[str] = []
    fake_backend = SimpleNamespace(
        active_turn_id="turn-42",
        deferred_interrupt_pending=False,
        send=AsyncMock(side_effect=lambda payload, **kw: steered_payloads.append(str(payload))),
    )
    running._backend = fake_backend
    running._turn_start = asyncio.get_running_loop().time()
    mgr.sessions[running.id] = running
    monkeypatch.setattr(mgr, "_auto_switch_before_delivery", AsyncMock())
    monkeypatch.setattr(mgr, "ensure_loaded", AsyncMock(return_value=running))
    monkeypatch.setattr(running, "_ensure_backend", AsyncMock(return_value=fake_backend))

    # Arm SOFT_DRAIN (HTTP mutating admission stays OPEN!).
    mgr.drain.arm_soft_drain(
        reason="keep steers open",
        mode="graceful",
        drain_timeout_s=60,
        on_commit=AsyncMock(return_value={"ok": True}),
    )
    assert app_main.mutating_admission_open() is True

    # Class B substep PASSES in SOFT_DRAIN.
    admit_execution(running, kind="substep", manager=mgr)
    # Class N new start REFUSES in SOFT_DRAIN.
    with pytest.raises(DrainingRefused):
        admit_execution(running, kind="new", manager=mgr)

    # HTTP routes stay open in SOFT_DRAIN: both mutating MCP-style POSTs and same-turn steers!
    probe = FastAPI()
    probe.include_router(session_routes.router)
    probe.include_router(system_routes.router)

    @probe.post("/api/mcp/probe-mutation")
    async def _probe_mutation():
        return {"ok": True, "mutated": True}

    probe.add_middleware(app_main.RequestCensusMiddleware)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=probe), base_url="http://test",
    ) as client:
        # Mutating MCP call passes (200, NEVER 503!) and carries X-Orchestra-Drain header.
        r_mcp = await client.post("/api/mcp/probe-mutation", json={})
        assert r_mcp.status_code == 200
        assert r_mcp.headers["x-orchestra-drain"].startswith("state=soft_drain;remaining_s=")

        # Same-turn steer into RUNNING session passes (200, NOT 202 parked, NOT 503!).
        r_steer = await client.post(
            f"/api/sessions/{running.name}/send",
            json={"message": "mid-turn steer", "scope": str(tmp_path), "channel": "dashboard"},
        )
        assert r_steer.status_code == 200
        assert r_steer.json().get("parked") is not True
        assert any("mid-turn steer" in p for p in steered_payloads)
        assert mgr.drain.provider_starts["new"] == 0

        # Transition to COMMITTING -> mutating HTTP now returns 503 restart_pending,
        # substeps are refused, and control routes still answer 200!
        mgr.begin_drain()
        app_main.close_mutating_admission()
        try:
            with pytest.raises(DrainingRefused):
                admit_execution(running, kind="substep", manager=mgr)

            r_503 = await client.post("/api/mcp/probe-mutation", json={})
            assert r_503.status_code == 503
            assert r_503.json()["error"]["code"] == "restart_pending"
            assert r_503.headers["x-orchestra-drain"] == "state=committing;remaining_s=0"

            r_cancel = await client.post("/api/restart/cancel")
            assert r_cancel.status_code == 200
            assert r_cancel.json()["cancelled"] is False
            assert r_cancel.json()["state"] == "committing"
        finally:
            mgr.end_drain()
            app_main.open_mutating_admission()


# ── 4. Chaos 1: 12-Project Starvation Stress Test ──


@pytest.mark.asyncio
async def test_chaos1_12_project_starvation_commits_immediately_zero_cuts(tmp_path, monkeypatch):
    """12 sessions firing 0.5s turns every 0.4s + cron + TG; soft-drain must NEVER livelock."""
    db.init_db()
    mgr = SessionManager()
    monkeypatch.setattr(deps, "manager", mgr)
    monkeypatch.setattr(system_routes, "manager", mgr)
    monkeypatch.setattr(tg_bridge, "_manager", mgr)
    monkeypatch.setattr(bg_jobs, "bg_manager", None)
    monkeypatch.setattr(deliveries, "_target_runner_tasks", {})
    monkeypatch.setattr(deliveries, "_target_delivery_locks", {})
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda *a, **kw: None)
    monkeypatch.setattr(app_main, "_mutating_admission_open", True)
    monkeypatch.setattr(app_main, "schedule_restart_inbox_drain", MagicMock())
    monkeypatch.setattr(mgr, "_auto_switch_before_delivery", AsyncMock())

    max_turn_s = 0.5
    sessions: list[AgentSession] = []
    active_turn_tasks: list[asyncio.Task] = []
    turn_finish_times: list[float] = []

    for i in range(12):
        s = _make_session(
            tmp_path,
            sid=f"chaos-{i:02d}",
            name=f"proj-{i:02d}-orch",
            role="orchestrator",
            is_orchestrator=True,
        )
        mgr.sessions[s.id] = s
        sessions.append(s)
        # Staggered durations: first 6 finish early (0.15s) and get flooded while
        # the remaining 6 are still finishing their 0.5s turns.
        dur = 0.15 if i < 6 else max_turn_s

        def _make_timed_backend(*args, _sess=s, _dur=dur, **kwargs):
            class _TimedBackend(_MockBackend):
                async def send(self, message, **kwargs):
                    await super().send(str(message))

                    async def _complete():
                        await asyncio.sleep(_dur)
                        self.finish()
                        turn_finish_times.append(asyncio.get_running_loop().time())

                    t = asyncio.create_task(_complete())
                    active_turn_tasks.append(t)

            return _TimedBackend()

        monkeypatch.setattr(s, "_make_backend", _make_timed_backend)

    # Start overlapping 0.5s turns across all 12 sessions BEFORE sealing.
    await asyncio.gather(
        *(mgr.send(s.id, f"initial-work-{idx}", provenance=USER_PROV) for idx, s in enumerate(sessions))
    )

    committed_event = asyncio.Event()
    commit_records: list[dict] = []

    async def _on_commit(drain_id: str, remaining_busy: list[dict], wake_req: dict | None) -> dict:
        cut_names = [s.name for s in mgr.sessions.values() if s.is_busy]
        commit_records.append(
            {
                "drain_id": drain_id,
                "remaining_busy": remaining_busy,
                "cut_names": cut_names,
                "committed_mono": asyncio.get_running_loop().time(),
            }
        )
        committed_event.set()
        return {"ok": True, "cut_names": cut_names}

    # Arm graceful soft-drain right in the middle of the 12-session storm!
    seal_mono = asyncio.get_running_loop().time()
    armed = mgr.drain.arm_soft_drain(
        reason="Chaos 1 starvation test",
        mode="graceful",
        drain_timeout_s=30,
        requested_by="Orchestra-orchestrator",
        on_commit=_on_commit,
    )
    assert armed["state"] == DrainState.SOFT_DRAIN.value

    # Flood overlapping 0.4s-cadence sends, cron deliveries, and TG messages during SOFT_DRAIN!
    parked_ids: list[str] = []
    stop_flood = asyncio.Event()
    monkeypatch.setattr(tg_bridge, "bot", None)

    async def _flood_loop():
        tick = 0
        while not stop_flood.is_set():
            tick += 1
            for s in sessions:
                if s.status is AgentStatus.IDLE:
                    res = await mgr.send(
                        s.id,
                        f"storm-{tick}-{s.name}",
                        provenance=USER_PROV,
                        origin_key=f"chaos:{tick}:{s.id}",
                    )
                    if isinstance(res, Parked):
                        parked_ids.append(res.delivery_id)
            # Also flood a keyed cron delivery + a TG batch during SOFT_DRAIN.
            cron_did = str(uuid.uuid5(NS_DRAIN, f"chaos-cron:{tick}"))
            await deliveries.accept_message_delivery(
                delivery_id=cron_did,
                source_principal="platform:cron",
                source_scope=str(tmp_path),
                target_session_id=sessions[0].id,
                target_name=sessions[0].name,
                target_scope=str(tmp_path),
                target_generation=restart_drain._session_generation(sessions[0]),
                message=f"[Cron job fired] tick {tick}",
                rendered_message=f"[Cron job fired] tick {tick}",
                message_kind="background_task",
                provenance=MessageProvenance("background_task", ("cron-1",), "cron", "cron-1"),
            )
            parked_ids.append(cron_did)
            tg_msg = SimpleNamespace(chat=SimpleNamespace(id=999), message_id=1000 + tick, message_thread_id=None)
            if sessions[1].status is AgentStatus.IDLE:
                await tg_bridge._flush_batch(sessions[1].id, [(tg_msg, f"tg storm {tick}", None)])
            await asyncio.sleep(0.2)

    flood_task = asyncio.create_task(_flood_loop())
    try:
        await asyncio.wait_for(committed_event.wait(), timeout=5.0)
    finally:
        stop_flood.set()
        await asyncio.gather(flood_task, return_exceptions=True)

    assert len(commit_records) == 1
    elapsed = commit_records[0]["committed_mono"] - seal_mono
    assert elapsed <= max_turn_s + 1.5, (
        f"soft-drain took {elapsed:.3f}s (expected <= {max_turn_s + 1.5:.3f}s)"
    )
    if turn_finish_times:
        wake_lag = commit_records[0]["committed_mono"] - max(turn_finish_times)
        assert wake_lag <= 0.6, f"event-driven commit wake lag {wake_lag:.3f}s > 0.6s"
    assert commit_records[0]["cut_names"] == []
    assert commit_records[0]["remaining_busy"] == []
    assert mgr.drain.provider_starts["new"] == 0

    with db._conn() as conn:
        failed_count = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state='FAILED_BEFORE_SUBMIT'"
        ).fetchone()[0]
        queued_before_reopen = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state='QUEUED'"
        ).fetchone()[0]
    assert failed_count == 0
    assert queued_before_reopen > 0

    # Fast backend for post-reopen drain so all parked rows submit quickly.
    for s in sessions:
        def _fast_backend(*args, **kwargs):
            class _Fast(_MockBackend):
                async def send(self, message, **kwargs):
                    await super().send(str(message))
                    self.finish()
            return _Fast()
        monkeypatch.setattr(s, "_make_backend", _fast_backend)

    # Reopen drain -> 100% of parked QUEUED deliveries drain cleanly!
    mgr.end_drain()
    for _ in range(200):
        await asyncio.sleep(0.05)
        with db._conn() as conn:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM message_deliveries WHERE state IN ('QUEUED','PREPARING','DISPATCHING')"
            ).fetchone()[0]
        if remaining == 0:
            break
    with db._conn() as conn:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state IN ('QUEUED','PREPARING','DISPATCHING')"
        ).fetchone()[0]
        failed_after = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE state='FAILED_BEFORE_SUBMIT'"
        ).fetchone()[0]
    assert remaining == 0 and failed_after == 0
    await asyncio.gather(*active_turn_tasks, return_exceptions=True)


# ── 5. Deadline, Mode, and CAS Race Tests ──


@pytest.mark.asyncio
async def test_graceful_timeout_fails_open_rearms_queues_and_reports_holders(tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setattr(restart_drain, "MIN_DRAIN_TIMEOUT_S", 0.05)
    mgr = SessionManager()
    monkeypatch.setattr(deps, "manager", mgr)
    monkeypatch.setattr(system_routes, "manager", mgr)
    monkeypatch.setattr(deliveries, "_target_runner_tasks", {})
    monkeypatch.setattr(deliveries, "_target_delivery_locks", {})
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda *a, **kw: None)
    monkeypatch.setattr(app_main, "_mutating_admission_open", True)
    monkeypatch.setattr(app_main, "schedule_restart_inbox_drain", MagicMock())

    stuck = _make_session(tmp_path, sid="s-stuck", name="stuck-worker", status=AgentStatus.RUNNING)
    stuck._turn_start = asyncio.get_running_loop().time() - 12.0
    requester = _make_session(
        tmp_path, sid="s-root", name="Orchestra-orchestrator", role="orchestrator",
        is_orchestrator=True, status=AgentStatus.IDLE,
    )
    mgr.sessions[stuck.id] = stuck
    mgr.sessions[requester.id] = requester

    notified_texts: list[str] = []
    orig_send = mgr.send

    async def _capture_send(sid, msg, **kw):
        if sid == requester.id and kw.get("provenance") and kw["provenance"].subtype == "restart_drain_timeout":
            notified_texts.append(str(msg))
            return None
        return await orig_send(sid, msg, **kw)

    monkeypatch.setattr(mgr, "send", _capture_send)

    # Park a delivery during SOFT_DRAIN and verify timeout re-arms it.
    resumed_event = asyncio.Event()

    async def _fast_idle_send(msg, **kw):
        delivery = kw.get("delivery")
        if delivery is not None:
            await delivery.before_submit()
            await delivery.mark_submitted("post-timeout-turn")
        resumed_event.set()

    monkeypatch.setattr(requester, "send", _fast_idle_send)
    monkeypatch.setattr(mgr, "_auto_switch_before_delivery", AsyncMock())

    commit_cb = AsyncMock(return_value={"ok": True})
    timeout_done = asyncio.Event()

    async def _on_timeout(info: dict) -> None:
        await system_routes._notify_drain_timeout(info)
        timeout_done.set()

    armed = mgr.drain.arm_soft_drain(
        reason="graceful timeout test",
        mode="graceful",
        drain_timeout_s=0.1,
        requested_by=requester.name,
        wake_request={"session_id": requester.id, "session_name": requester.name, "scope": str(tmp_path), "reason": "graceful timeout test"},
        on_commit=commit_cb,
        on_timeout_open=_on_timeout,
    )
    assert armed["state"] == DrainState.SOFT_DRAIN.value

    parked = await park_execution(
        requester, "queued while graceful drain waits", provenance=USER_PROV, chat_logged=False,
    )
    assert deliveries._row(parked.delivery_id)["state"] == "QUEUED"

    await asyncio.wait_for(timeout_done.wait(), timeout=5.0)
    assert mgr.drain.state is DrainState.OPEN
    commit_cb.assert_not_awaited()
    status = mgr.drain.status_payload()
    assert status["last_outcome"]["result"] == "timed_out_open"
    assert [h["session"] for h in status["last_outcome"]["holders"]] == ["stuck-worker"]
    assert status["last_outcome"]["holders"][0]["turn_age_s"] >= 10.0
    assert notified_texts and "stuck-worker" in notified_texts[0]

    # Parked delivery was resumed automatically when graceful drain failed open.
    await asyncio.wait_for(resumed_event.wait(), timeout=5.0)
    for _ in range(100):
        if deliveries._row(parked.delivery_id)["state"] == "SUBMITTED":
            break
        await asyncio.sleep(0.02)
    assert deliveries._row(parked.delivery_id)["state"] == "SUBMITTED"


@pytest.mark.asyncio
async def test_drain_then_force_timeout_cuts_only_remaining_busy(tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setattr(restart_drain, "MIN_DRAIN_TIMEOUT_S", 0.05)
    mgr = SessionManager()
    settled = _make_session(tmp_path, sid="s-ok", name="finishing-worker", status=AgentStatus.RUNNING)
    stuck = _make_session(tmp_path, sid="s-stuck", name="stuck-worker", status=AgentStatus.RUNNING)
    mgr.sessions[settled.id] = settled
    mgr.sessions[stuck.id] = stuck

    committed = asyncio.Event()
    recorded_cuts: list[list[str]] = []

    async def _on_commit(drain_id: str, remaining_busy: list[dict], wake_req: dict | None) -> dict:
        recorded_cuts.append([b["session"] for b in remaining_busy])
        committed.set()
        return {"ok": True}

    mgr.drain.arm_soft_drain(
        reason="drain_then_force test",
        mode="drain_then_force",
        drain_timeout_s=0.3,
        on_commit=_on_commit,
    )
    # First worker finishes BEFORE deadline D; second remains stuck past D.
    await asyncio.sleep(0.03)
    settled.status = AgentStatus.IDLE
    mgr.drain.notify_settled()

    await asyncio.wait_for(committed.wait(), timeout=5.0)
    assert mgr.drain.state is DrainState.COMMITTING
    assert recorded_cuts == [["stuck-worker"]]
    assert mgr.drain.status_payload()["last_outcome"]["result"] == "committed_forced_after_timeout"
    assert mgr.drain.status_payload()["last_outcome"]["cut_names"] == ["stuck-worker"]
    mgr.drain.reset_to_open()


@pytest.mark.asyncio
async def test_cancel_during_soft_drain_vs_committing_cas_race(tmp_path):
    db.init_db()
    mgr = SessionManager()
    worker = _make_session(tmp_path, sid="s-w", name="worker-race", status=AgentStatus.RUNNING)
    mgr.sessions[worker.id] = worker

    commit_entered = asyncio.Event()
    commit_release = asyncio.Event()

    async def _slow_commit(drain_id: str, remaining_busy: list[dict], wake_req: dict | None) -> dict:
        commit_entered.set()
        await commit_release.wait()
        return {"ok": True}

    mgr.drain.arm_soft_drain(reason="race", mode="graceful", drain_timeout_s=60, on_commit=_slow_commit)
    assert mgr.drain.state is DrainState.SOFT_DRAIN

    # Settle worker -> CAS transitions SOFT_DRAIN -> COMMITTING immediately.
    worker.status = AgentStatus.IDLE
    mgr.drain.notify_settled()
    await asyncio.wait_for(commit_entered.wait(), timeout=3.0)
    assert mgr.drain.state is DrainState.COMMITTING

    # Cancel arriving during COMMITTING MUST fail closed (cancelled=False, state="committing").
    cancel_res = mgr.drain.cancel()
    assert cancel_res["cancelled"] is False
    assert cancel_res["state"] == DrainState.COMMITTING.value
    assert cancel_res["status"] == "committing"
    assert mgr.drain.state is DrainState.COMMITTING

    commit_release.set()
    if mgr.drain.waiter_task is not None:
        await asyncio.wait_for(mgr.drain.waiter_task, timeout=3.0)
    mgr.drain.reset_to_open()


@pytest.mark.asyncio
async def test_restart_cancel_authorization_and_api_restart_modes(tmp_path, monkeypatch):
    db.init_db()
    mgr = SessionManager()
    monkeypatch.setattr(deps, "manager", mgr)
    monkeypatch.setattr(system_routes, "manager", mgr)
    monkeypatch.setattr(
        system_routes,
        "_restart_wake_actor",
        lambda req: {"id": "root", "name": "Orchestra-orchestrator", "scope": str(tmp_path)}
        if req.headers.get("x-orchestra-session-id") == "root"
        else None,
    )
    worker = _make_session(tmp_path, sid="w1", name="busy-worker", status=AgentStatus.RUNNING)
    mgr.sessions[worker.id] = worker

    probe = FastAPI()
    probe.include_router(system_routes.router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=probe), base_url="http://test",
        ) as client:
            # Operator arms soft drain via POST /api/restart with explicit mode + drain_timeout_s.
            r_arm = await client.post(
                "/api/restart",
                json={"mode": "graceful", "drain_timeout_s": 60, "reason": "operator soft drain"},
            )
            assert r_arm.status_code == 200
            assert r_arm.json()["state"] == "soft_drain"

            # Non-root worker cannot cancel via POST /api/restart/cancel -> 403.
            r_forbid = await client.post(
                "/api/restart/cancel",
                headers={"x-orchestra-session-id": "ordinary-worker"},
            )
            assert r_forbid.status_code == 403
            assert mgr.drain.state is DrainState.SOFT_DRAIN

            # Root orchestrator proof CAN cancel -> 200 cancelled=True.
            r_ok = await client.post(
                "/api/restart/cancel",
                headers={"x-orchestra-session-id": "root"},
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["cancelled"] is True
            assert mgr.drain.state is DrainState.OPEN

            # Invalid mode rejected cleanly with 400.
            r_bad = await client.post("/api/restart", json={"mode": "bogus"})
            assert r_bad.status_code == 400
    finally:
        mgr.drain.reset_to_open()
