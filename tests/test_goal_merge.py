"""Offline v2 merge admission through the durable operation and real Git boundary."""

import json
from pathlib import Path
import subprocess

import pytest

from app import acceptance, db, goal_writer, merge_operations as ops, merge_test_gate
from app import task_verification as verification
from app.task_store import _bytes
from tests.test_merge_contract_lifecycle import _head, bound, runtime


def _seed(runtime, **changes):
    # Simulate an existing canonical v2 record. Do not activate the writer.
    path = runtime.store._path(runtime.store.get("sample", "42"))
    record = json.loads(path.read_text())
    record["acceptance"].update(changes)
    runtime.store._commit_files({path: _bytes(record)}, "Import fixture")
    runtime.refresh()


@pytest.fixture
def goal(bound, runtime, monkeypatch):
    scope = bound["scope"]
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='parent' WHERE id='worker'")
        conn.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,role,is_orchestrator,created_at)
                        VALUES ('parent','parent',?,'','synthetic','idle','orchestrator',1,'now')""",
                     (scope,))
    blob = subprocess.check_output(["git", "rev-parse", "main:tests/test_sample.py"],
                                   text=True, cwd=scope).strip()
    _seed(runtime, version=2, env="default", criterion="Preserve the result", base_sha=_head(scope),
          pinned_inputs={"tests/test_sample.py": blob}, absent_at_base=[], required=False)
    monkeypatch.setattr(goal_writer, "enabled", lambda: True)

    def unexpected(*args, **kwargs):
        pytest.fail("the merge runner must never execute a v2 acceptance command")

    for name in ("pin_task_oracle", "evaluate_pinned_oracle", "evaluate_for_merge", "run_command"):
        monkeypatch.setattr(acceptance, name, unexpected)
    return bound


def _submit(monkeypatch, *, submit=True, provenance="pinned", evidence="red_green"):
    def evaluate(*, acceptance, worker_head, **kwargs):
        invariant = evidence == "invariant"
        return dict(status="passed", reason="", candidate_status="passed", exit_code=0,
                    base_status="passed" if invariant else "failed", base_exit_code=0 if invariant else 1,
                    provenance=provenance, evidence=evidence, worker_head=worker_head,
                    base_sha=acceptance["base_sha"])

    monkeypatch.setattr(verification, "_evaluate", evaluate)
    key = verification._admit("parent", "worker", submit)[0]["operation_id"]
    assert verification._execute(key)
    assert verification.read("parent", key)["state"] == "completed"
    return key


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["passed", "author_tested", "invariant", "declared"])
async def test_goal_proof_survives_merge_and_replay(goal, runtime, monkeypatch, label):
    if label == "author_tested":
        _seed(runtime, absent_at_base=["tests/test_new.py"])
    elif label == "declared":
        _seed(runtime, command="", manifest_paths=[], pinned_inputs={})
    elif label == "passed":
        _seed(runtime, required=True)
    key = None
    if label != "declared":
        key = _submit(monkeypatch, provenance="author_tested" if label == "author_tested" else "pinned",
                      evidence="invariant" if label == "invariant" else "red_green")
    with pytest.raises(acceptance.AcceptanceCommandError, match="compatible verifier"):
        acceptance.task_oracle_for_session("worker")
    request = dict(goal, task_outcome="complete", merge_schema_version=2)
    result, status = await ops.accept_merge_operation(**request)
    assert status == 202, result
    operation = goal["operation_id"]
    pinned = ops.get_operation_record(operation)["accepted_admission"]["oracle"]
    assert "command" not in pinned and "criterion" not in pinned
    await ops._run_operation(operation)
    result = ops.get_operation_result(operation)
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["finalization"]["goal"] == pinned
    assert result["acceptance"]["check_status"] == label
    assert result["acceptance"]["independent"] is (label == "passed")
    assert result["acceptance"].get("receipt_id") == key
    assert result["admission"]["oracle"]["status"] == label
    assert (await ops.accept_merge_operation(**request)) == (result, 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "disabled", "missing", "advisory", "parent", "run", "stable_id", "head", "dirty",
    "failed", "revision", "required_author", "required_invariant", "invalid_declaration",
])
async def test_refused_before_queue(goal, runtime, monkeypatch, reason):
    before = _head(goal["scope"])
    if reason == "required_author":
        _seed(runtime, required=True, absent_at_base=["tests/test_new.py"])
    elif reason == "required_invariant":
        _seed(runtime, required=True)
    elif reason == "invalid_declaration":
        _seed(runtime, command="", criterion="")
    if reason not in {"missing", "invalid_declaration"}:
        _submit(monkeypatch, submit=reason != "advisory",
                provenance="author_tested" if reason == "required_author" else "pinned",
                evidence="invariant" if reason == "required_invariant" else "red_green")
    if reason == "disabled":
        monkeypatch.setattr(goal_writer, "enabled", lambda: False)
    elif reason == "dirty":
        Path(db.get_session("worker")["worktree_path"], "untracked").touch()
    elif reason == "revision":
        _seed(runtime, criterion="Revised without a revision bump")
    else:
        changes = {
            "parent": "requested_by_session_id='other'", "run": "task_run_id='other'",
            "stable_id": "task_stable_id='other'", "head": "worker_head='other'",
            "failed": "verdict_value='failed'",
        }
        if reason in changes:
            with db._conn() as conn:
                conn.execute(f"UPDATE review_receipts SET {changes[reason]} WHERE mode='gate_verify'")
    result, status = await ops.accept_merge_operation(**goal)
    assert status == 409 and result["commit_point"] == "NOT_REACHED"
    assert not ops.get_operation_record(goal["operation_id"])
    assert _head(goal["scope"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "prepared"])
async def test_identical_replacement_receipt_cannot_take_over(goal, monkeypatch, phase):
    key = _submit(monkeypatch)
    before = _head(goal["scope"])
    result, status = await ops.accept_merge_operation(**goal)
    assert status == 202, result

    def replace_evidence():
        with db._conn() as conn:
            row = dict(conn.execute("SELECT * FROM review_receipts WHERE receipt_id=?", (key,)).fetchone())
            row["receipt_id"] = "b" * 32
            row["artifact_path"] = "verification/" + row["receipt_id"]
            conn.execute(f"INSERT INTO review_receipts ({','.join(row)}) VALUES "
                         f"({','.join('?' for _ in row)})", tuple(row.values()))
            conn.execute("INSERT INTO task_verifications SELECT ?,tree_id,result FROM task_verifications "
                         "WHERE operation_id=?", (row["receipt_id"], key))

    if phase == "queued":
        replace_evidence()
    else:
        save = ops.save_prepared_finalization

        def prepare(operation_id, payload):
            save(operation_id, payload)
            replace_evidence()

        monkeypatch.setattr(ops, "save_prepared_finalization", prepare)
    await ops._run_operation(goal["operation_id"])
    result = ops.get_operation_result(goal["operation_id"])
    assert result["operation_state"] == "FAILED", result
    assert result["commit_point"] == "NOT_REACHED"
    assert result["error"]["code"] == (
        "SESSION_IDENTITY_CHANGED" if phase == "queued" else "MERGE_CONTRACT_CHANGED"
    )
    assert _head(goal["scope"]) == before
    with db._conn() as conn:
        assert not conn.execute("SELECT * FROM tm_task_reservations").fetchall()


@pytest.mark.asyncio
async def test_required_still_requires_mapped_gate(goal, runtime, monkeypatch):
    before = _head(goal["scope"])
    _seed(runtime, required=True)
    _submit(monkeypatch)
    monkeypatch.setattr(merge_test_gate, "evaluate_test_gate", lambda *a, **kw: {"status": "skipped"})
    result, status = await ops.accept_merge_operation(**goal)
    assert status == 202, result
    await ops._run_operation(goal["operation_id"])
    result = ops.get_operation_result(goal["operation_id"])
    assert result["error"]["code"] == "TEST_GATE_INCONCLUSIVE"
    assert result["commit_point"] == "NOT_REACHED" and _head(goal["scope"]) == before


@pytest.mark.asyncio
async def test_nested_behavior_still_requires_authoritative_goal(goal, monkeypatch):
    subprocess.run(["git", "branch", "topic"], cwd=goal["scope"], check=True)
    monkeypatch.setattr(merge_test_gate, "changed_paths", lambda *a, **kw: ["app/feature.py"])
    _submit(monkeypatch)
    result, status = await ops.accept_merge_operation(**goal, target="topic")
    assert status == 409 and result["error"]["code"] == "ORACLE_MISSING"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_commit_checkpoint_recovery_preserves_receipt(goal, monkeypatch, changed):
    from app.routes import sessions

    async def interrupted(payload):
        raise RuntimeError("interrupted after checkpoint")

    receipt = _submit(monkeypatch, evidence="invariant")
    operation = goal["operation_id"]
    result, status = await ops.accept_merge_operation(**goal)
    assert status == 202, result
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "apply_merge_finalization", interrupted)
        await ops._run_operation(operation)
    record = ops.get_operation_record(operation)
    assert record["commit_point"] == "REACHED" and record["finalization_stage"] == "PENDING"
    landed = _head(goal["scope"])
    payload = json.loads(record["finalization_json"])
    if changed:
        payload["goal"]["gate"]["receipt_id"] = "c" * 32
    with db._conn() as conn:
        conn.execute("UPDATE merge_operations SET state='RUNNING',result_json=?,finalization_json=? "
                     "WHERE operation_id=?", (json.dumps(ops._base_result(operation, "RUNNING")),
                                             json.dumps(payload), operation))
    assert ops.recover_orphan_operations() == [operation]
    await ops._run_operation(operation)
    result = ops.get_operation_result(operation)
    assert result["commit_point"] == "REACHED" and _head(goal["scope"]) == landed
    if changed:
        assert result["operation_state"] == "PARTIAL"
        assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED"
    else:
        assert result["operation_state"] == "SUCCEEDED", result
        assert result["acceptance"]["receipt_id"] == receipt
        assert result["acceptance"]["check_status"] == "invariant"
        assert result["admission"]["oracle"]["status"] == "invariant"
        assert result["acceptance"]["independent"] is False
