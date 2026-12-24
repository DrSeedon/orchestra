"""Interleavings at the merge reservation, Git commit and recovery boundaries."""

from unittest.mock import AsyncMock, Mock

import pytest

from app import db, deps, merge_operations as ops, tm, workspace
from app.routes import sessions
from tests.task_seeds import create_task
from tests.test_merge_contract_lifecycle import COMPLETE, _admit, _head, bound, runtime


HANDOFF = dict(merge_schema_version=2, task_outcome="complete", next_task_id="43")


@pytest.fixture
def handoff(bound):
    with db._conn() as conn:
        create_task(conn, "sample", "Next", par_number=43)
    return bound


def _tasks():
    with db._conn() as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT status,worker_session_id FROM tm_tasks ORDER BY par_number"
        )]


def _runs():
    with db._conn() as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT task_id,status,terminal_operation_id FROM review_receipts "
            "WHERE subject_kind='task_run' ORDER BY task_id"
        )]


@pytest.mark.asyncio
async def test_external_lifecycle_writes_cannot_consume_either_reservation(handoff, monkeypatch):
    save = ops.save_prepared_finalization
    checked = []

    def competing_writes(key, payload):
        save(key, payload)
        for ref in ("42", "43"):
            for status in ("cancelled", "done", "in_progress", "new"):
                with pytest.raises(ValueError, match="reserved"):
                    tm.api_update_task(ref, project="sample", status=status)
            identity = tm.resolve_scoped_task_identity(handoff["scope"], ref)
            with pytest.raises(ValueError, match="reserved"):
                tm.api_update_task_if_current(identity, status="in_progress", worker_session_id="other")
            checked.append(ref)
        with db._conn() as conn, pytest.raises(ValueError, match="reserved"):
            tm.release_session_task_binding(conn, "worker")
        assert _runs() == [("42", "requested", "")]
        tm.api_update_task("42", project="sample", title="Edited without changing acceptance")

    monkeypatch.setattr(ops, "save_prepared_finalization", competing_writes)
    key = await _admit(handoff, **HANDOFF)
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert checked == ["42", "43"]
    assert result["operation_state"] == "SUCCEEDED", result
    assert _tasks() == [("done", None), ("in_progress", "worker")]
    assert _runs() == [("42", "completed", key), ("43", "requested", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.parametrize("change", [
    "UPDATE tm_tasks SET status='cancelled' WHERE par_number=42",
    "UPDATE tm_tasks SET status='cancelled' WHERE par_number=43",
    "UPDATE tm_tasks SET worker_session_id='other' WHERE par_number=42",
    "UPDATE tm_tasks SET worker_session_id='other' WHERE par_number=43",
    "UPDATE sessions SET task_id='44' WHERE id='worker'",
    "UPDATE review_receipts SET receipt_id='replacement' WHERE subject_kind='task_run'",
    "UPDATE tm_task_reservations SET operation_id='other' WHERE kind='assign'",
])
async def test_drift_never_closes_or_reassigns(handoff, monkeypatch, change, landed):
    before = _head(handoff["scope"])
    hook = "checkpoint_merge_commit" if landed else "save_prepared_finalization"
    original = getattr(ops, hook)
    observed = []

    def drift(*args):
        original(*args)
        with db._conn() as conn:
            assert conn.execute(change).rowcount == 1
        observed.append(_tasks())

    monkeypatch.setattr(ops, hook, drift)
    key = await _admit(handoff, **HANDOFF)
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED", result
    assert result["commit_point"] == ("REACHED" if landed else "NOT_REACHED")
    assert result["operation_state"] == ("PARTIAL" if landed else "FAILED")
    assert (_head(handoff["scope"]) != before) == landed
    assert observed == [_tasks()]
    assert _runs() == [("42", "requested", "")]
    deps.manager.remove.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source,stable_id,snapshot,allowed", [
    ("legacy", "opaque-label", "", True),
    ("legacy_inflight", "", "", True),
    ("canonical", "other", "git-task:other@old", False),
    ("canonical", "", "", False),
    ("legacy", "other", "git-task:other@old", False),
])
async def test_merge_run_identity(bound, source, stable_id, snapshot, allowed):
    with db._conn() as conn:
        conn.execute(
            "UPDATE review_receipts SET task_source=?, task_stable_id=?, task_snapshot_ref=? "
            "WHERE subject_kind='task_run'", (source, stable_id, snapshot),
        )
    key = await _admit(bound, **COMPLETE)
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    if allowed:
        assert result["operation_state"] == "SUCCEEDED", result
        assert _runs() == [("42", "completed", key)]
    else:
        assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED", result
        assert result["commit_point"] == "NOT_REACHED"
        assert _runs() == [("42", "requested", "")]


@pytest.mark.asyncio
async def test_replaced_run_during_verification_is_not_reaccepted(bound, monkeypatch):
    from app import acceptance

    def replace(*args):
        with db._conn() as conn:
            conn.execute("UPDATE review_receipts SET receipt_id='replacement' WHERE subject_kind='task_run'")
        return {"status": "passed"}

    before = _head(bound["scope"])
    monkeypatch.setattr(acceptance, "evaluate_pinned_oracle", replace)
    key = await _admit(bound, **COMPLETE)
    await ops._run_operation(key)
    result = ops.get_operation_result(key)
    assert result["commit_point"] == "NOT_REACHED"
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED"
    assert _head(bound["scope"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["persist", "persist_after_switch", "switch", "link"])
async def test_recovery_reports_applied_stages_once(handoff, monkeypatch, failure):
    next_task = failure in {"persist_after_switch", "switch"}
    extra = HANDOFF if next_task else COMPLETE
    key = await _admit(handoff, **extra)
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "apply_merge_finalization", AsyncMock(side_effect=RuntimeError("crash")))
        await ops._run_operation(key)
    assert ops.get_operation_record(key)["finalization_stage"] == "PENDING"
    landed = _head(handoff["scope"])
    _, status = await ops.accept_merge_operation(**handoff, **extra)
    assert status == 202

    switch = Mock(wraps=workspace.switch_worktree_branch)
    monkeypatch.setattr(workspace, "switch_worktree_branch", switch)
    if failure == "switch":
        switch.return_value = {"ok": False, "error": "switch refused"}
    elif failure == "link":
        monkeypatch.setattr(tm, "link_commits_to_task", lambda *a: {"ok": False, "error": "link failed"})
    else:
        monkeypatch.setattr(sessions.manager, "persist_lifecycle", AsyncMock(side_effect=OSError("busy")))
    await ops._run_operation(key)
    record = ops.get_operation_record(key)
    result = record["result"]
    assert record["commit_point"] == "REACHED"
    assert record["finalization_stage"] == "APPLIED"
    assert result["retryable"] is False
    if failure == "switch":
        assert result["operation_state"] == "SUCCEEDED"
        assert result["next_task"]["status"] == "FAILED"
        assert any(w["code"] == "NEXT_TASK_FAILED" for w in result["warnings"])
        assert db.get_session("worker")["needs_switch"]
    else:
        assert result["operation_state"] == "PARTIAL", result
        if failure == "link":
            assert result["error"]["code"] == "TASK_LINK_PARTIAL"
        else:
            assert result["error"]["code"] == "LIFECYCLE_FAILED"
            assert result["lifecycle"]["status"] == "FAILED"
    deps.manager.remove.assert_not_awaited()
    replay, status = await ops.accept_merge_operation(**handoff, **extra)
    assert status == 200 and replay == result
    assert switch.call_count == int(next_task)
    assert _head(handoff["scope"]) == landed
    assert _runs() == [("42", "completed", key)] + ([("43", "requested", "")] if next_task else [])


@pytest.mark.asyncio
async def test_restart_after_handoff_preserves_commit_without_second_switch(handoff, monkeypatch):
    key = await _admit(handoff, **HANDOFF)
    switch = Mock(wraps=workspace.switch_worktree_branch)
    monkeypatch.setattr(workspace, "switch_worktree_branch", switch)
    with monkeypatch.context() as patch:
        # Simulate losing the final response after switching branches.
        patch.setattr(ops, "finish_operation", lambda *args: False)
        await ops._run_operation(key)
    record = ops.get_operation_record(key)
    assert record["state"] == "RUNNING"
    assert record["finalization_stage"] == "APPLIED"
    assert ops.recover_orphan_operations() == []
    result = ops.get_operation_result(key)
    assert result["operation_state"] == "PARTIAL"
    assert result["commit_point"] == "REACHED"
    assert result["error"]["code"] == "LIFECYCLE_FAILED"
    assert not result["retryable"]
    assert _runs() == [("42", "completed", key), ("43", "requested", "")]
    switch.assert_called_once()


@pytest.mark.asyncio
async def test_foreign_journal_cannot_consume_reservations(handoff, monkeypatch):
    key = await _admit(handoff, **HANDOFF)
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "apply_merge_finalization", AsyncMock(side_effect=RuntimeError("crash")))
        await ops._run_operation(key)
    record = ops.get_operation_record(key)
    result = await ops._resume_finalization({**record, "operation_id": "foreign"})
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED"
    assert _tasks() == [("in_progress", "worker"), ("new", None)]
    assert _runs() == [("42", "requested", "")]
    assert ops.get_operation_record(key)["finalization_stage"] == "PENDING"


def test_continue_holds_the_current_assignment_until_owner_release(bound):
    identity = tm.resolve_scoped_task_identity(bound["scope"], "42")
    payload = tm.prepare_merge_finalization(
        scope=bound["scope"], session_id="worker", project_id="sample", outcome="continue",
        task=identity, next_task=None, operation_id=bound["operation_id"],
    )
    with pytest.raises(ValueError, match="reserved"):
        tm.api_update_task("42", project="sample", status="cancelled")
    with pytest.raises(tm.MergeContractChanged):
        tm.finalize_merge_outcome({**payload, "operation_id": "foreign"})
    tm.check_merge_reservation(payload)
    tm.release_merge_finalization(payload)
    tm.api_update_task("42", project="sample", status="cancelled")
    assert _runs() == [("42", "interrupted", "")]
