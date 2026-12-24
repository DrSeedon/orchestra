"""Non-merge completion against real target branches, task Git and SQLite intents."""
import json
from pathlib import Path

import pytest

from app import db, mcp_stdio as mcp, task_completion as completion, workspace
from tests.test_goal_verification_flow import bind, git, project, refused, verify
from tests.test_task_completion import assignment, bound, candidate, close, row, task, write


@pytest.fixture
def checkout(bound):
    repo = Path(assignment()["scope"])
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "--allow-empty", "-m", "baseline")
    child = repo.parent / "topic"
    git(repo, "worktree", "add", "-b", "topic", str(child))
    write("UPDATE sessions SET branch='topic',worktree_path=?,spawn_git_common_dir=? WHERE id='child'",
          str(child), str(repo / ".git"))
    return repo, child


def commit(child):
    (child / "change").write_text("implementation\n")
    git(child, "add", "change")
    git(child, "commit", "-m", "candidate")


def assert_pending(store, head, intents=0):
    assert store.head == head
    assert row("SELECT count(*) AS n FROM task_completions")["n"] == intents
    assert task()["status"] == "in_progress"
    assert assignment()["status"] == "requested"


def test_reported_requires_landing_even_with_live_workflow_evidence(bound, checkout, candidate):
    repo, child = checkout
    commit(child)
    head = bound.store.head
    for evidence in (assignment()["receipt_id"], candidate["evidence_id"]):
        with pytest.raises(completion.CompletionConflict, match="merge_worker"):
            close(evidence)
        assert_pending(bound.store, head)
    git(repo, "merge", "--squash", "topic")
    git(repo, "commit", "-m", "squashed")
    assert git(child, "rev-list", "--count", "main..HEAD") == "1"
    assert close(assignment()["receipt_id"])["status"] == "done"


def test_archived_workflow_with_retained_checkout_still_checks_commits(bound, checkout, candidate):
    repo, child = checkout
    commit(child)
    db.archive_session("child")
    head = bound.store.head
    with pytest.raises(completion.CompletionConflict, match="merge_worker"):
        close(candidate["evidence_id"])
    assert bound.store.head == head and task()["status"] == "new"
    assert row("SELECT count(*) AS n FROM task_completions")["n"] == 0
    git(repo, "merge", "--ff-only", "topic")
    assert close(candidate["evidence_id"])["status"] == "done"
    assert assignment()["status"] == "interrupted"


def test_acknowledgment_cannot_replace_invalid_assignment_evidence(bound):
    write("UPDATE review_receipts SET task_snapshot_ref='stale'")
    head = bound.store.head
    with pytest.raises(completion.CompletionConflict):
        completion.complete_task("V-1", "reported", assignment()["receipt_id"], "key",
                                 actor_id="parent", expected_revision=task()["task_revision"])
    assert_pending(bound.store, head)


@pytest.mark.parametrize("outcome", ["abandoned", "superseded"])
def test_discard_does_not_require_integration(checkout, outcome):
    commit(checkout[1])
    assert close(assignment()["receipt_id"], outcome)["status"] == "cancelled"


@pytest.mark.parametrize("change", ["branch='other'", "base_branch='missing'", "base_branch='topic'",
                                    "worktree_path=NULL", "spawn_git_common_dir='/unrelated/.git'"])
def test_unprovable_integration_fails_closed(bound, checkout, change):
    head = bound.store.head
    write(f"UPDATE sessions SET {change} WHERE id='child'")
    with pytest.raises(completion.CompletionConflict, match="merge_worker"):
        close(assignment()["receipt_id"])
    assert_pending(bound.store, head)


def test_head_change_during_content_check_blocks_intent(bound, checkout, monkeypatch):
    _, child = checkout
    head = bound.store.head
    check = workspace.branch_content_status

    def advance(path, base):
        status = check(path, base)
        commit(child)
        return status

    monkeypatch.setattr(workspace, "branch_content_status", advance)
    with pytest.raises(completion.CompletionConflict, match="merge_worker"):
        close(assignment()["receipt_id"])
    assert_pending(bound.store, head)


def test_reported_rechecks_before_commit_and_on_retry(bound, checkout, monkeypatch):
    repo, child = checkout
    head = bound.store.head
    evidence = assignment()["receipt_id"]
    check = completion._require_integrated

    def advance_after_preflight(*args):
        check(*args)
        commit(child)

    with monkeypatch.context() as patch:
        patch.setattr(completion, "_require_integrated", advance_after_preflight)
        with pytest.raises(completion.CompletionConflict, match="merge_worker"):
            close(evidence)
    assert_pending(bound.store, head, intents=1)
    pending = row("SELECT * FROM task_completions")
    assert pending["applied_at"] is None
    with pytest.raises(completion.CompletionConflict, match="merge_worker"):
        close(evidence)
    assert_pending(bound.store, head, intents=1)
    git(repo, "merge", "--ff-only", "topic")
    assert close(evidence)["operation_id"] == pending["operation_id"]


def test_after_git_recovery_finishes_original_run_even_if_branch_advances(bound, checkout, monkeypatch):
    evidence = assignment()["receipt_id"]

    def fail(*args):
        raise OSError("projection unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(bound, "project", fail)
        with pytest.raises(OSError):
            close(evidence)
    head = bound.store.head
    commit(checkout[1])
    assert close(evidence)["status"] == "done"
    assert bound.store.head == head
    assert assignment()["status"] == "completed"


@pytest.mark.asyncio
async def test_verified_needs_integrated_current_proof_after_title_edit(project, monkeypatch):
    repo, store = project
    ref, _ = await bind(project, pinned=True)
    old = store.get("sample", ref)
    store.update("sample", ref, expected_revision=old["revision"], title="Updated title")
    head = store.head
    proof, source = await verify(submit=True)
    assert source == "pinned"
    with pytest.raises(mcp.ApiToolError, match="merge_worker") as exc:
        await mcp.complete_task(ref, "verified", proof, "close")
    assert exc.value.status == 409
    assert_pending(store, head)

    git(repo, "branch", "release")
    git(repo, "merge", "--ff-only", "topic")
    with monkeypatch.context() as failure:
        failure.setenv("GIT_AUTHOR_DATE", "invalid-date")
        with refused(409):
            await mcp.complete_task(ref, "verified", proof, "close")
    assert_pending(store, head, intents=1)
    write("UPDATE sessions SET base_branch='release' WHERE id='child'")
    with pytest.raises(mcp.ApiToolError, match="merge_worker"):
        await mcp.complete_task(ref, "verified", proof, "close")
    assert_pending(store, head, intents=1)
    write("UPDATE sessions SET base_branch='main' WHERE id='child'")
    result = await mcp.complete_task(ref, "verified", proof, "close")
    assert result["status"] == "done" and result["evidence_id"] == proof


@pytest.mark.asyncio
async def test_verified_cannot_reuse_proof_after_contract_change(project):
    repo, store = project
    ref, _ = await bind(project, pinned=True)
    proof, _ = await verify(submit=True)
    git(repo, "merge", "--ff-only", "topic")
    old = store.get("sample", ref)
    contract = old["acceptance"]
    store.update("sample", ref, expected_revision=old["revision"],
                 acceptance=dict(contract, revision=contract["revision"] + 1, criterion="Changed"))
    head = store.head
    with refused(409):
        await mcp.complete_task(ref, "verified", proof, "close")
    assert_pending(store, head)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["title", "acceptance"])
async def test_reported_requires_explicit_review_of_the_current_revision(project, edit):
    repo, store = project
    ref, _ = await bind(project, pinned=True)
    git(repo, "merge", "--ff-only", "topic")
    old = store.get("sample", ref)
    fields = {"title": "Changed"}
    if edit == "acceptance":
        contract = old["acceptance"]
        fields = {"acceptance": dict(contract, revision=contract["revision"] + 1, criterion="Changed")}
    store.update("sample", ref, expected_revision=old["revision"], **fields)
    head = store.head
    current = json.loads(await mcp.task_get(ref, project="sample"))
    args = (ref, "reported", current["task_run_id"], "close")
    with refused(409):
        await mcp.complete_task(*args)
    with refused(409):
        await mcp.complete_task(*args, expected_revision=old["revision"])
    assert_pending(store, head)
    result = await mcp.complete_task(*args, expected_revision=current["task_revision"])
    assert result["status"] == "done"
    assert await mcp.complete_task(*args, expected_revision=current["task_revision"]) == result
    with refused(409):
        await mcp.complete_task(*args, expected_revision=old["revision"])
