"""Verify markerless legacy workers against a completed merge in their scope."""

import json
import shutil
import uuid
from pathlib import Path

import pytest

from app import db, merge_operations, tm, workspace
from app.manager import SessionManager
from app.routes import sessions
from scripts.install_git_hooks import install_hooks
from tests.test_cross_repo_archive import (
    check_conflict,
    copy_branch,
    deregister,
    git,
    record_git,
    repository,
    sandbox,
)


def install_synthetic_hooks(root, repo, monkeypatch):
    source = Path(__file__).resolve().parents[1]
    for path in (
        "scripts/secret_scan.py", "app/__init__.py", "app/forbidden_strings.py",
        "app/publication_secrets.py",
    ):
        dest = repo / path
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(source / path, dest)
    excludes = repo / ".git/info/exclude"
    excludes.parent.mkdir(exist_ok=True)
    excludes.write_text("/scripts/\n/app/\n")
    monkeypatch.setattr("app.publication_secrets.PLATFORM_ROOT", repo)
    for name in ("ORCHESTRA_FORBIDDEN_STRINGS", "ORCHESTRA_PUBLIC_FORBIDDEN_STRINGS"):
        dictionary = root / name
        dictionary.write_text("synthetic-publication-sentinel\n")
        monkeypatch.setenv(name, str(dictionary))
    install_hooks(repo, repo)


async def spawn_legacy(repo, scope, monkeypatch):
    with db._conn() as connection:
        tm.ensure_project(connection, "fixture", scope=str(scope))
    task = tm.create_task_for_scope(str(scope), title="Synthetic merge")
    worker = await SessionManager().create_session(
        name="worker", scope=str(scope), cwd=str(repo), model="gpt-6-luna",
        use_worktree=True, repo_path=str(repo), base_branch="main", task_id=task["par"],
    )
    # As after migration, the old row has defaults for both new ownership fields.
    if "spawn_repo_path" in db.get_session(worker.id):
        with db._conn() as connection:
            connection.execute(
                "UPDATE sessions SET spawn_repo_path='', spawn_git_common_dir='' WHERE id=?",
                (worker.id,),
            )
    monkeypatch.setattr(sessions, "manager", SessionManager())
    assert not sessions.manager.sessions
    return worker, Path(worker.worktree_path)


async def merge_worker(worker, wt, repo):
    (wt / "sample.md").write_text("worker content\n")
    git(wt, "add", "sample.md")
    git(wt, "commit", "-m", f"#{worker.task_id}: Synthetic change")
    head = git(wt, "rev-parse", "HEAD")
    operation_id = str(uuid.uuid4())
    result, status = await merge_operations.accept_merge_operation(
        operation_id=operation_id, name=worker.name, scope=worker.scope, target="main",
        merge_schema_version=2, task_outcome="complete", expected_head=head,
        acceptance_note="Reviewed the synthetic Markdown change", accepting_actor="fixture",
    )
    assert status == 202, result
    await merge_operations._runner_tasks[operation_id]
    record = merge_operations.get_operation_record(operation_id)
    assert (record["state"], record["commit_point"], record["finalization_stage"]) == (
        "SUCCEEDED", "REACHED", "APPLIED",
    ), record["result"]
    merged = record["terminal_worker_head"]
    assert git(repo, "rev-parse", "main") == merged == git(repo, "rev-parse", worker.branch)
    reflog = repo / ".git/logs/refs/heads" / worker.branch
    entry, message = reflog.read_text().splitlines()[-1].split("\t", 1)
    assert entry.startswith(f"{head} {merged} ")
    assert message == f"reset: moving to {merged}"
    assert workspace._repo_lock_path(repo).is_file()
    return operation_id


def mismatch_tree(repo, operation_id):
    with db._conn() as connection:
        row = connection.execute(
            "SELECT finalization_json, result_json FROM merge_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        finalization = json.loads(row["finalization_json"])
        result = json.loads(row["result_json"])
        finalization["expected_tree"] = git(repo, "rev-parse", "main^1^{tree}")
        result["finalization"] = finalization
        connection.execute(
            "UPDATE merge_operations SET finalization_json=?, result_json=?, result_hash=? "
            "WHERE operation_id=?",
            (json.dumps(finalization), json.dumps(result), merge_operations._hash(result), operation_id),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence", ["verified", "unproven", "mismatched", "missing-lock", "missing-reflog", "reused", "ambiguous"],
)
async def test_cold_archive_requires_verified_legacy_merge(sandbox, monkeypatch, evidence):
    root, _ = sandbox
    scope = root / "routing"
    scope.mkdir()
    repo = repository(scope / "source-repo")
    install_synthetic_hooks(root, repo, monkeypatch)
    worker, wt = await spawn_legacy(repo, scope, monkeypatch)
    if evidence != "unproven":
        operation_id = await merge_worker(worker, wt, repo)

    residue = deregister(repo, wt)
    if evidence == "mismatched":
        mismatch_tree(repo, operation_id)
    elif evidence == "missing-lock":
        workspace._repo_lock_path(repo).unlink()
    elif evidence == "missing-reflog":
        ref = f"refs/heads/{worker.branch}"
        git(repo, "reflog", "expire", "--expire=all", ref)
        assert not git(repo, "reflog", "show", ref)
    elif evidence == "reused":
        git(repo, "worktree", "add", str(root / "replacement"), worker.branch)
    elif evidence == "ambiguous":
        sibling = repository(scope / "source_repo")
        assert workspace._slugify(str(sibling)) == workspace._slugify(str(repo))
        copy_branch(repo, sibling, worker.branch)

    monkeypatch.setattr(sessions, "manager", SessionManager())
    with monkeypatch.context() as observe:
        calls = record_git(observe)
        response = await sessions.delete_session(worker.name, str(scope), force=True)
        assert scope not in calls
    if evidence == "verified":
        assert response == {"ok": True}, getattr(response, "body", response)
        assert not wt.exists()
        assert db.get_session(worker.id)["status"] == "archived"
        assert (repo / "sample.md").read_text() == "worker content\n"
    else:
        check_conflict(response, worker, residue)
        assert residue.read_text() == "worker data"
    if evidence == "reused":
        assert (root / "replacement" / "sample.md").is_file()
