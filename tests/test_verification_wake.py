"""Verification mailbox delivery through the native interactive admission path."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from app import db, deps, mailbox, models, task_verification, work_review
from app.antigravity_acp import ensure_interactive_input, is_consumer_model
from app.backend_antigravity import AntigravityBackend
from app.events import InjectedMessage, MessageProvenance
from app.manager import SessionManager
from app.session import AgentSession
from app.session_state import AgentStatus


class OfflineTransport(AntigravityBackend):
    """Stop at transport dispatch, after AntigravityBackend.send checks the DB target."""

    async def connect(self):
        raise AssertionError("offline test must not connect")

    async def _run(self, message, **kwargs):
        self.sent.append(message)
        self._settle_submission()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("template") / "events.sqlite"
    db.init_db(path)
    return path


@pytest_asyncio.fixture(params=["agy-neon", "agy-sonnet"])
async def recipient(request, tmp_path, monkeypatch, template):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "events.sqlite")
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db.DB_PATH))
    with db._conn(template) as source, db._conn() as target:
        source.backup(target)
    model = models.resolve_model(request.param)
    assert is_consumer_model(model)
    worker = request.param == "agy-sonnet"
    session = AgentSession(
        id="w" if worker else "p", name="worker" if worker else "parent",
        scope=str(tmp_path), cwd=str(tmp_path), model=model,
        role="worker" if worker else "orchestrator", backend_type=models.backend_for_model(model),
    )
    backend = OfflineTransport(SimpleNamespace(
        model=model, cwd=session.cwd, system_prompt="", mcp_servers={}, context_limit=100000,
        resume_session_id=None, profile="", effort=None,
    ))
    backend.app_session_id = session.id
    backend._owner = object()
    backend.sent = []
    session._backend = backend
    monkeypatch.setitem(deps.manager.sessions, session.id, session)
    try:
        yield session
    finally:
        if session._listen_task:
            session._listen_task.cancel()
            await asyncio.gather(session._listen_task, return_exceptions=True)
        if session._persist_task:
            await session._persist_task
        await session._drain_handoff_log_writes()


@pytest.fixture
def operation(recipient):
    scope = recipient.scope
    oracle = dict(version=2, revision=1, criterion="example", required=False,
                  base_sha="b" * 40, manifest_paths=[], absent_at_base=[], pinned_inputs={})
    with db._conn() as conn:
        conn.execute("INSERT INTO tm_projects(id,name,scope,created_at) VALUES('p','example',?,'now')",
                     (scope,))
        conn.executemany(
            """INSERT INTO sessions(id,name,role,is_orchestrator,scope,cwd,model,status,created_at,task_id)
               VALUES(?,?,?,?,?,?,?,'idle','now',?)""",
            [("w", "worker", "worker", 0, scope, scope, recipient.model, "V-1"),
             ("p", "parent", "orchestrator", 1, scope, scope, recipient.model, "")],
        )
        conn.execute("""INSERT INTO tm_tasks(project_id,par_number,ref_prefix,stable_id,task_revision,title,
                        status,worker_session_id,created_at,updated_at,acceptance_command,acceptance_oracle_json)
                        VALUES ('p',1,'V','stable','r1','example','in_progress','w','now','now','check',?)""",
                     (json.dumps(oracle),))
    run = db.task_run_receipt_open(session_id="w", worker_name="worker", scope=scope,
                                   task_id="V-1", task_stable_id="stable", task_snapshot_ref="snapshot")
    key = uuid4().hex
    mode = "gate_verify" if recipient.is_orchestrator else "advisory_check"
    db.review_receipt_reserve(dict(
        receipt_id=key, runtime="oracle", reviewer_model="", model_source="unknown",
        session_id="w", worker_name="worker", scope=scope, task_id="V-1", task_source="canonical",
        artifact_path=f"verification/{key}", job_id=key, usage_event_id="", mode=mode,
        verification_kind=mode, subject_kind="implementation", task_stable_id="stable",
        task_run_id=run["receipt_id"], task_revision="r1", contract_revision=1,
        contract_digest=work_review.contract_digest(dict(oracle, command="check")),
        candidate_digest="a" * 64, worker_head="a" * 40,
        requested_by_session_id=recipient.id, requested_by_worker=recipient.name,
    ))
    with db._conn() as conn:
        conn.execute("INSERT INTO task_verifications(operation_id,tree_id) VALUES(?,?)", (key, "c" * 40))
        conn.execute("INSERT INTO task_verification_watchers VALUES(?,?)", (key, recipient.id))
    return key


def finish(key):
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return task_verification._terminal(
            conn, task_verification._operation(conn, key), dict(status="passed", reason=""),
        )


def assert_sent(session, key, outcome="completed (passed)"):
    assert session._backend.sent == [
        f"[from:verification] Verification {key} {outcome}. "
        f"Read current evidence with verify_task(operation_id='{key}')."
    ]
    assert mailbox.pending(session.name, session.scope) == []


@pytest.mark.asyncio
async def test_idle_wake_and_duplicate(recipient, operation):
    targets = finish(operation)
    assert targets == [(recipient.name, recipient.scope)]
    assert finish(operation) == []
    await asyncio.gather(task_verification._wake(targets), task_verification._wake(targets))
    assert_sent(recipient, operation)
    await mailbox.recover_event_wakes(deps.manager)
    assert_sent(recipient, operation)


@pytest.mark.asyncio
async def test_busy_recipient_drains_at_turn_end(recipient, operation):
    recipient.status = AgentStatus.RUNNING
    await task_verification._wake(finish(operation))
    assert not recipient._backend.sent
    row, = mailbox.pending(recipient.name, recipient.scope)
    assert row["claimed_at"] is None
    recipient.status = AgentStatus.IDLE
    recipient._turns.after_turn_idle_actions(0, allow_precompact=False)
    await asyncio.gather(*recipient._background_tasks)
    assert_sent(recipient, operation)


@pytest.mark.asyncio
async def test_restart_after_drain_reclaims_interrupted_wake(recipient, operation):
    draining = SessionManager()
    draining.sessions[recipient.id] = recipient
    draining.drain.begin_committing()
    assert task_verification._recover() == [(recipient.name, recipient.scope)]
    assert not await mailbox.wake_recipient(recipient.name, recipient.scope, manager=draining)
    assert task_verification._recover() == []
    db.init_db()
    reopened = SessionManager()
    reopened.sessions[recipient.id] = recipient
    recipient.status = AgentStatus.WAITING
    await mailbox.recover_event_wakes(reopened)
    assert_sent(recipient, operation, "interrupted (inconclusive)")


def refused(session, provenance, **kwargs):
    model = session["model"] if isinstance(session, dict) else session.model
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        ensure_interactive_input(model, provenance, target_session=session, **kwargs)


@pytest.mark.asyncio
async def test_exact_claim_is_required_and_cannot_be_reused(recipient, operation):
    finish(operation)
    target = db.get_session(recipient.id)
    plain = MessageProvenance("platform", ("verification",), "inbox_event", operation)
    refused(recipient, plain)
    row, = mailbox.claim(recipient.name, recipient.scope)
    claim = row["provenance"]
    ensure_interactive_input(recipient.model, claim, target_session=target)
    refused(recipient, plain)
    refused(recipient, claim, allow_child_agent=False)
    for field in ("name", "scope", "id"):
        refused({**target, field: "elsewhere"}, claim)
    assert not await mailbox.wake_recipient(recipient.name, recipient.scope, coalesce_delay_s=0)
    with db._conn() as conn:
        conn.execute("UPDATE mailbox SET claimed_at=0 WHERE id=?", (row["id"],))
    refused(recipient, claim)
    await mailbox.recover_event_wakes(deps.manager)
    assert_sent(recipient, operation)
    refused(recipient, claim)


@pytest.mark.asyncio
async def test_unrelated_rows_cannot_borrow_a_valid_wake(recipient, operation):
    plain = MessageProvenance("platform", ("verification",), "inbox_event", operation)
    mailbox.enqueue(recipient.name, recipient.scope, "verification", "wrong key", provenance=plain)
    mailbox.enqueue(recipient.name, recipient.scope, "external", "other",
                    provenance=MessageProvenance("platform", ("external",), "inbox_event"))
    assert not await mailbox.wake_recipient(recipient.name, recipient.scope, coalesce_delay_s=0)
    finish(operation)
    assert await mailbox.wake_recipient(recipient.name, recipient.scope, coalesce_delay_s=0)
    assert_sent(recipient, operation)
    with db._conn() as conn:
        assert [bool(row[0]) for row in conn.execute(
            "SELECT claimed_at FROM mailbox ORDER BY id"
        )] == [False, False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    "UPDATE sessions SET status='archived'",
    "UPDATE sessions SET status='closed'",
    "UPDATE sessions SET id=id || '-replacement'",
    "UPDATE sessions SET name=name || '-renamed'",
    "UPDATE sessions SET scope='elsewhere'",
    "UPDATE task_verification_watchers SET session_id='other'",
    "UPDATE task_verifications SET result=NULL",
    "UPDATE task_verifications SET result='{}'",
    "UPDATE review_receipts SET status='requested' WHERE runtime='oracle'",
    "UPDATE review_receipts SET job_id='other' WHERE runtime='oracle'",
    "UPDATE review_receipts SET scope='elsewhere' WHERE runtime='oracle'",
    "UPDATE mailbox SET sender='other'",
    "UPDATE mailbox SET body='other'",
    "UPDATE mailbox SET idempotency_key='other'",
    "UPDATE mailbox SET origin_detail=json_set(origin_detail,'$.ref','other')",
    "UPDATE mailbox SET origin_detail=json_set(origin_detail,'$.senders[0]','other')",
    "UPDATE mailbox SET origin_detail=json_set(origin_detail,'$.subtype','other')",
])
async def test_invalid_binding_blocks_selection_and_admission(recipient, operation, mutation):
    finish(operation)
    with db._conn() as conn:
        conn.execute(mutation)
    assert not await mailbox.wake_recipient(recipient.name, recipient.scope, coalesce_delay_s=0)
    row, = mailbox.claim(recipient.name, recipient.scope)
    refused(recipient, row["provenance"])
    assert not recipient._backend.sent


@pytest.mark.asyncio
async def test_old_delivery_cannot_quarantine_a_reclaimed_event(recipient, operation):
    finish(operation)
    stale = mailbox.claim(recipient.name, recipient.scope)
    mailbox.release_claim([stale[0]["id"]])
    current = mailbox.claim(recipient.name, recipient.scope)
    await recipient._turns._deliver_mailbox(stale)
    assert not recipient._backend.sent
    await recipient._turns._deliver_mailbox(current)
    assert_sent(recipient, operation)


@pytest.mark.asyncio
async def test_backend_rechecks_the_actual_row_before_transport(recipient, operation):
    finish(operation)
    row, = mailbox.claim(recipient.name, recipient.scope)
    claim = row["provenance"]
    ensure_interactive_input(recipient.model, claim, target_session=recipient)
    message = InjectedMessage(mailbox.format_event_batch([row]), claim, "")
    with db._conn() as conn:
        conn.execute("UPDATE mailbox SET body='changed' WHERE id=?", (row["id"],))
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        await recipient._backend.send(message)
    with db._conn() as conn:
        conn.execute("UPDATE mailbox SET body=? WHERE id=?", (row["body"], row["id"]))
    mailbox.mark_delivered([row["id"]])
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        await recipient._backend.send(message)
    assert recipient._backend._task is None
