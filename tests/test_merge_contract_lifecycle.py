"""Bound merge admission, contract interleavings and durable replay with local Git."""

import asyncio
import json
import subprocess
import threading
import uuid
from unittest.mock import AsyncMock

import pytest

from app import acceptance, db, deps, merge_operations as ops, merge_test_gate, tm, workspace
from tests.task_seeds import create_task
from tests.test_task_runtime import runtime
from tests.test_task_tracker_integration import (
    _commit_file, _make_git_scope, _prepare_merge, _save_worker,
)


def _head(repo):
    return subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip()


@pytest.fixture
def bound(runtime, tmp_path, monkeypatch):
    from app.routes import sessions

    repo = _make_git_scope(monkeypatch, tmp_path)
    scope = str(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sample.py").write_text("def test_sample(): pass\n")
    _commit_file(scope, "pytest.ini", "[pytest]\n")
    actor = dict(session_id="parent", name="parent", scope=scope, role="orchestrator")
    with db._conn() as conn:
        tm.ensure_project(conn, "sample", scope=scope)
        task = create_task(
            conn, "sample", "Sample", status="in_progress", par_number=42,
            acceptance_command="python -m pytest", acceptance_manifest=["tests", "pytest.ini"],
            acceptance_required=True, acceptance_actor=actor,
        )
        conn.execute("UPDATE tm_tasks SET worker_session_id='worker' WHERE id=?", (task["id"],))
    tree = workspace.create_worktree(scope, "worker", task_id="42")
    head = _commit_file(tree.path, "feature.txt", "#42: deliver sample")
    _save_worker(session_id="worker", task_id="42", scope=scope, worktree_path=tree.path, branch=tree.branch)
    _prepare_merge(monkeypatch, session_id="worker", scope=scope)
    with db._conn() as conn:
        tm._open_task_run_for_task(conn, task, "worker")
    monkeypatch.setattr(deps, "manager", sessions.manager)
    monkeypatch.setattr(deps.manager, "remove", AsyncMock())
    monkeypatch.setattr(ops, "ensure_operation_runner", lambda _: None)
    monkeypatch.setattr(acceptance, "evaluate_pinned_oracle", lambda *_: {"status": "passed"})
    monkeypatch.setattr(merge_test_gate, "evaluate_test_gate", lambda *a, **kw: {"status": "passed"})
    return dict(
        name="worker", scope=scope, operation_id=str(uuid.uuid4()), expected_head=head,
        accepting_actor="parent", acceptance_note="Reviewed the current change and test results.",
    )


def _edit(scope):
    return tm.api_update_task(
        "42", project="sample", acceptance_command="python -m pytest -q",
        acceptance_actor=dict(session_id="parent", name="parent", scope=scope, role="orchestrator"),
    )


def _import_change(runtime):
    # Simulate another canonical writer. The same oracle revision must still fail
    # the digest comparison even when an upstream edit omitted its increment.
    task = runtime.store.get("sample", "42")
    runtime.store.update(
        "sample", "42", expected_revision=task["revision"],
        acceptance={**task["acceptance"], "command": "python -m pytest -v"},
    )


def _assert_open():
    assert tm.api_get_task("42", "sample")["status"] == "in_progress"
    with db._conn() as conn:
        assert conn.execute(
            "SELECT status FROM review_receipts WHERE subject_kind='task_run'"
        ).fetchone()[0] == "requested"
    assert db.get_session("worker")["task_id"] == "42"
    deps.manager.remove.assert_not_awaited()


async def _admit(bound, **extra):
    result, status = await ops.accept_merge_operation(**bound, **extra)
    assert status == 202, result
    return result["operation_id"]


COMPLETE = dict(task_outcome="complete", merge_schema_version=2, auto_archive=True)


@pytest.mark.asyncio
async def test_omitted_outcome_may_only_continue(bound):
    before = _head(bound["scope"])
    for extra in ({"auto_archive": True}, {"next_task_id": "43"}, {"task_outcome": "complete"}):
        refused, status = await ops.accept_merge_operation(**bound, **extra)
        assert status == 400 and refused["error"]["code"] == "TASK_OUTCOME_REQUIRED"
        assert not ops.get_operation_record(bound["operation_id"])
    key = await _admit(bound)
    assert await _admit(bound) == key
    record = ops.get_operation_record(key)
    assert "task_outcome" not in record["request"]
    assert record["accepted_admission"]["task_outcome"] == "continue"
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["finalization"]["outcome"] == "continue"
    assert _head(bound["scope"]) != before
    _assert_open()
    _edit(bound["scope"])  # continue releases its reservation


@pytest.mark.asyncio
async def test_legacy_replay_preserves_hash_and_blocks_unfinalized_archive(bound):
    request = ops.normalize_request(
        name=bound["name"], scope=bound["scope"], auto_archive=True,
        expected_head=bound["expected_head"], acceptance_note=bound["acceptance_note"],
    )
    key = bound["operation_id"]
    ops.accept_operation_snapshot(operation_id=key, request=request, accepted=ops._session_snapshot("worker"))
    assert await _admit(bound, auto_archive=True) == key
    record = ops.get_operation_record(key)
    assert record["request"] == request
    success = dict(operation_state="SUCCEEDED", commit_point="REACHED", git={"status": "SUCCEEDED"})
    assert not ops._can_auto_archive(record, success)
    assert not ops._can_auto_archive(record, {**success, "finalization": {"stage": "APPLIED", "outcome": "continue"}})
    applied = {**success, "finalization": {"stage": "APPLIED"}}
    archive = await ops._auto_archive_after_merge(record, applied)
    assert archive["status"] == "FAILED"
    _assert_open()


@pytest.mark.asyncio
async def test_queued_operation_does_not_run_superseded_verifier(bound, monkeypatch):
    key = await _admit(bound, **COMPLETE)
    _edit(bound["scope"])
    monkeypatch.setattr(acceptance, "evaluate_pinned_oracle", lambda *_: pytest.fail("stale verifier"))
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["operation_state"] == "FAILED"
    assert "acceptance contract" in result["error"]["message"]
    _assert_open()


@pytest.mark.asyncio
async def test_edit_during_verification_refuses_integration(bound, monkeypatch):
    before = _head(bound["scope"])
    entered, resume = threading.Event(), threading.Event()

    def verify(*_):
        entered.set()
        assert resume.wait(5)
        return {"status": "passed"}

    monkeypatch.setattr(acceptance, "evaluate_pinned_oracle", verify)
    key = await _admit(bound, **COMPLETE)
    runner = asyncio.create_task(ops._run_operation(key))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.to_thread(_edit, bound["scope"])
    finally:
        resume.set()
        await runner
    result = ops.get_operation_result(key)
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED", result
    assert result["commit_point"] == "NOT_REACHED"
    assert result["admission"]["contract"]["revision"] == 1
    assert acceptance.task_oracle_for_session("worker")["contract"]["revision"] == 2
    assert _head(bound["scope"]) == before
    _assert_open()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "continue"])
async def test_reservation_blocks_edits_and_rechecks_at_git_boundary(bound, runtime, monkeypatch, outcome):
    before = _head(bound["scope"])
    save = ops.save_prepared_finalization

    def prepare(key, payload):
        save(key, payload)
        with pytest.raises(ValueError, match="reserved"):
            _edit(bound["scope"])
        _import_change(runtime)

    monkeypatch.setattr(ops, "save_prepared_finalization", prepare)
    key = await _admit(bound, merge_schema_version=2, task_outcome=outcome)
    await ops._run_operation(key)
    record = ops.get_operation_record(key)
    assert record["result"]["error"]["code"] == "MERGE_CONTRACT_CHANGED", record["result"]
    assert record["commit_point"] == "NOT_REACHED"
    assert _head(bound["scope"]) == before
    with db._conn() as conn:
        assert not conn.execute("SELECT * FROM tm_task_reservations").fetchall()
    _assert_open()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", [False, True])
async def test_landed_contract_drift_retains_integration_without_closing(bound, runtime, monkeypatch, recovery):
    before = _head(bound["scope"])
    checkpoint = ops.checkpoint_merge_commit

    def landed(key, payload):
        checkpoint(key, payload)
        _import_change(runtime)

    monkeypatch.setattr(ops, "checkpoint_merge_commit", landed)
    key = await _admit(bound, **COMPLETE)
    await ops._run_operation(key)
    landed_head = _head(bound["scope"])
    assert landed_head != before
    if recovery:
        # Restart at the durable checkpoint, before the final result was written.
        with db._conn() as conn:
            conn.execute(
                "UPDATE merge_operations SET state='RUNNING', result_json=? WHERE operation_id=?",
                (json.dumps(ops._base_result(key, "RUNNING")), key),
            )
        assert ops.recover_orphan_operations() == [key]
        await ops._run_operation(key)
    record = ops.get_operation_record(key)
    journal = json.loads(record["finalization_json"])
    assert journal["contract"] == record["accepted_admission"]["contract"]
    assert len(journal["contract"]["digest"]) == 64
    result = record["result"]
    assert result["operation_state"] == "PARTIAL", result
    assert result["commit_point"] == "REACHED"
    assert result["git"]["target_after"] == landed_head
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED"
    assert result["next_action"]["code"] == "REVERIFY_TASK"
    assert not result["retryable"]
    replay, status = await ops.accept_merge_operation(**bound, **COMPLETE)
    assert status == 200 and replay == result
    assert _head(bound["scope"]) == landed_head
    _assert_open()


@pytest.mark.asyncio
async def test_matching_contract_completes_and_archives_after_commit_link(bound):
    key = await _admit(bound, **COMPLETE)
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["finalization"]["contract"] == result["admission"]["contract"]
    assert result["finalization"]["stage"] == "APPLIED"
    assert tm.api_get_task("42", "sample")["status"] == "done"
    deps.manager.remove.assert_awaited_once_with("worker", force=False)


@pytest.mark.asyncio
async def test_explicit_task_id_with_continue_gives_clear_unpersisted_refusal(bound):
    refused, status = await ops.accept_merge_operation(
        **bound,
        task_id="42",
        task_outcome="continue",
        merge_schema_version=2,
        auto_archive=False,
    )
    assert status == 400
    assert refused["error"]["code"] == "TASK_OUTCOME_REQUIRED"
    assert refused["commit_point"] == "NOT_REACHED"
    msg = refused["error"]["message"].lower()
    assert "task_id" in msg
    assert "omit task_id" in msg
    assert "continue" in msg
    assert refused["next_action"]["code"] != "CHECK_SAME_OPERATION"
    assert refused["next_action"]["code"] == "FIX_REQUEST_THEN_NEW_OPERATION"
    assert not ops.get_operation_record(bound["operation_id"])


@pytest.mark.asyncio
async def test_preaccept_refusals_do_not_emit_check_same_operation(bound):
    cases = [
        (
            {**bound, "auto_archive": True, "task_outcome": "continue", "merge_schema_version": 2},
            400,
            "INVALID_AUTO_ARCHIVE",
        ),
        (
            {**bound, "expected_head": "0" * 40},
            409,
            "WORK_HEAD_CHANGED",
        ),
        (
            {**bound, "name": "nonexistent-worker"},
            404,
            "SESSION_NOT_FOUND",
        ),
        (
            {**bound, "auto_archive": True},
            400,
            "TASK_OUTCOME_REQUIRED",
        ),
    ]
    for kwargs, expected_status, expected_code in cases:
        refused, status = await ops.accept_merge_operation(**kwargs)
        assert status == expected_status, (expected_code, status, refused)
        assert refused["error"]["code"] == expected_code
        assert refused["commit_point"] == "NOT_REACHED"
        assert refused["next_action"]["code"] != "CHECK_SAME_OPERATION"
        expected_action = (
            "FIX_REQUEST_THEN_NEW_OPERATION"
            if expected_code == "TASK_OUTCOME_REQUIRED"
            else "FIX_INPUT_THEN_NEW_OPERATION"
        )
        assert refused["next_action"]["code"] == expected_action
        assert not ops.get_operation_record(bound["operation_id"])

    assert ops._base_result(bound["operation_id"], "RUNNING")["next_action"]["code"] == "CHECK_SAME_OPERATION"


@pytest.mark.asyncio
async def test_continue_with_omitted_task_id_still_succeeds(bound):
    before = _head(bound["scope"])
    key = await _admit(bound, task_outcome="continue", merge_schema_version=2)
    record = ops.get_operation_record(key)
    assert record["accepted_admission"]["task_outcome"] == "continue"
    assert ops.claim_operation(key, "owner") is True
    assert ops.get_operation_result(key)["next_action"]["code"] == "CHECK_SAME_OPERATION"
    with db._conn() as conn:
        conn.execute("UPDATE merge_operations SET state='PENDING', owner_token='' WHERE operation_id=?", (key,))
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["finalization"]["outcome"] == "continue"
    assert _head(bound["scope"]) != before
    _assert_open()
