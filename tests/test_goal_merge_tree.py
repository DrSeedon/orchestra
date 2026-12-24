"""Exercise submitted tree identity through the merge journal and real Git."""

import json
import subprocess
from uuid import uuid4

import pytest

from app import db, merge_operations as ops
from tests.test_goal_merge import _seed, _submit, bound, goal, runtime
from tests.test_merge_contract_lifecycle import _assert_open, _head
from tests.test_task_tracker_integration import _commit_file


def _git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


async def _run(request):
    result, status = await ops.accept_merge_operation(
        **request, task_outcome="complete", merge_schema_version=2,
    )
    assert status == 202, result
    await ops._run_operation(request["operation_id"])
    return ops.get_operation_record(request["operation_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [True, False])
async def test_diverged_target_requires_verification_of_combined_tree(goal, runtime, monkeypatch, required):
    repo, worker = goal["scope"], goal["expected_head"]
    if required:
        _seed(runtime, required=True)
    # The target has already advanced when the parent submits and admits the merge.
    target = _commit_file(repo, "upstream.txt", "Shared change")
    combined = _git(repo, "merge-tree", "--write-tree", target, worker)
    submitted = _git(repo, "rev-parse", f"{worker}^{{tree}}")
    assert combined != submitted
    receipt = _submit(monkeypatch, evidence="red_green" if required else "invariant")

    record = await _run(goal)
    prepared = json.loads(record["finalization_json"])
    assert prepared["target_before"] == target
    assert prepared["expected_tree"] == combined
    assert prepared["goal"]["gate"]["tree_id"] == submitted
    assert prepared["goal"]["gate"]["receipt_id"] == receipt
    result = record["result"]
    assert result["operation_state"] == "FAILED"
    assert result["commit_point"] == "NOT_REACHED"
    assert result["error"]["code"] == "MERGE_CONTRACT_CHANGED"
    assert "refresh" in result["error"]["message"].lower()
    assert result["next_action"]["code"] == "REVERIFY_TASK"
    assert _head(repo) == target
    _assert_open()
    with db._conn() as conn:
        assert not conn.execute("SELECT * FROM tm_task_reservations").fetchall()

    # The histories still diverge, but the worker now includes the same change.
    worktree = db.get_session("worker")["worktree_path"]
    refreshed = _commit_file(worktree, "upstream.txt", "Shared change")
    assert _git(repo, "rev-parse", f"{refreshed}^{{tree}}") == combined
    fresh = _submit(monkeypatch)
    assert fresh != receipt
    retry = await _run(dict(goal, operation_id=str(uuid4()), expected_head=refreshed))
    assert retry["result"]["operation_state"] == "SUCCEEDED", retry["result"]
    assert retry["result"]["acceptance"]["receipt_id"] == fresh
    assert _git(repo, "rev-parse", "main^{tree}") == combined


@pytest.mark.asyncio
async def test_diverged_target_allows_declaration_without_proof(goal, runtime):
    _seed(runtime, command="", manifest_paths=[], pinned_inputs={})
    _commit_file(goal["scope"], "upstream.txt", "Shared change")
    result = (await _run(goal))["result"]
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["acceptance"]["check_status"] == "declared"
    assert result["acceptance"]["independent"] is False
