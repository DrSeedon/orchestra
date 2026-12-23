"""Narrow recovery of pre-migration worker ownership after a completed merge."""

import json
import os
import re
import sqlite3
import stat
import subprocess
from pathlib import Path
from typing import Callable

from app import db, workspace as ws
from app.workspace import WorktreeRemovalError


def _merged_worker(session_id: str, scope: str, name: str, branch: str) -> dict:
    from app.merge_operations import _hash, _head_matches

    # Never search backwards for a convenient success after a newer operation.
    with db._conn() as connection:
        row = connection.execute(
            "SELECT * FROM merge_operations WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    if (not row or row["scope"] != scope or row["worker_name"] != name
            or row["operation_type"] != "merge" or row["state"] != "SUCCEEDED"
            or row["commit_point"] != "REACHED" or row["finalization_stage"] != "APPLIED"
            or not row["finished_at"] or row["accepted_worker_branch"] != branch
            or row["terminal_worker_branch"] != branch):
        raise WorktreeRemovalError("missing completed merge for this worker")
    request = json.loads(row["request_json"])
    result = json.loads(row["result_json"])
    final = json.loads(row["finalization_json"])
    git = result["git"]
    if (_hash(request) != row["request_hash"] or _hash(result) != row["result_hash"]
            or request["name"] != name or request["scope"] != scope
            or request.get("merge_schema_version") != 2
            or not _head_matches(str(request["expected_head"]), str(git["worker_head"]))
            or (request["target"] or row["accepted_base_branch"]) != git["target_branch"]
            or request["task_outcome"] != final["outcome"] or result.get("error")
            or result["operation_state"] != "SUCCEEDED" or result["commit_point"] != "REACHED"
            or result["operation_id"] != row["operation_id"] or result["finalization"] != final
            or final["operation_id"] != row["operation_id"] or final["session_id"] != session_id
            or final["scope"] != scope or final["stage"] != "APPLIED"
            or git["status"] != "SUCCEEDED" or git["worker_branch"] != branch
            or git["worker_head"] != row["accepted_worker_head"]
            or git["target_after"] != row["terminal_worker_head"]
            or any(git[key] != final[key] for key in
                   ("target_branch", "target_before", "target_after", "worker_head"))
            or not all(re.fullmatch(r"[a-f0-9]{40}", final[key]) for key in
                       ("target_before", "target_after", "worker_head", "expected_tree"))):
        raise WorktreeRemovalError("inconsistent worker merge evidence")
    return final


def _direct_child(scope: Path, wt: Path, name: str) -> Path:
    ws._check_removal_path(scope)
    ws._check_removal_path(wt)
    if (ws._present(scope / ".git") or wt.name != name or wt.parent.parent != ws.WORKTREE_ROOT
            or scope.is_relative_to(wt) or wt.is_relative_to(scope)):
        raise WorktreeRemovalError("invalid legacy worker scope or worktree")
    candidate = None
    # Compare forward only. Even a second matching symlink makes ownership ambiguous.
    with os.scandir(scope) as entries:
        for index, entry in enumerate(entries):
            if index >= 128:
                raise WorktreeRemovalError("legacy scope too large to verify")
            if ws._slugify(entry.path) != wt.parent.name:
                continue
            if candidate is not None or not entry.is_dir(follow_symlinks=False):
                raise WorktreeRemovalError("ambiguous legacy worker repository")
            candidate = Path(entry.path)
    if candidate is None or not stat.S_ISDIR((candidate / ".git").lstat().st_mode):
        raise WorktreeRemovalError("cannot identify legacy worker repository")
    return candidate


def _verify_merge(repo: Path, branch: str, final: dict) -> os.stat_result:
    ws.bounded_git_env(repo)
    if ws.validate_repo_root(str(repo)) != repo or ws._branch_name_error(repo, branch):
        raise WorktreeRemovalError("invalid legacy repository or branch")
    lock = ws._repo_lock_path(repo).lstat()
    if not stat.S_ISREG(lock.st_mode):
        raise WorktreeRemovalError("missing original repository lock")

    def git(*args: str) -> list[str]:
        return ws._git_cmd(
            ["git", "--no-replace-objects", *args], cwd=str(repo),
            check=True, capture_output=True, text=True, timeout=5,
        ).stdout.rstrip("\n").splitlines()

    after = final["target_after"]
    ref = f"refs/heads/{branch}"
    commit = git("show", "-s", "--format=%P%n%T%n%(trailers:key=Orchestra-Operation,valueonly)", after)
    # A clone can carry the commit and branch. Require the local post-merge reset too.
    log = git("reflog", "show", "-2", "--format=%H %gs", ref)
    if (ws._inspect_branch_ref(repo, branch) != after
            or commit != [final["target_before"], final["expected_tree"], final["operation_id"]]
            or len(log) != 2 or log[0] != f"{after} reset: moving to {after}"
            or log[1].partition(" ")[0] != final["worker_head"]):
        raise WorktreeRemovalError("retained branch does not match the recorded merge")
    return lock


def legacy_removal_repo(session_id: str, scope: str, name: str, worktree: str,
                        branch: str) -> tuple[str, Callable[[], None]]:
    """Bind the proof before cleanup and check it again under the mutation lock."""
    def inspect():
        try:
            final = _merged_worker(session_id, scope, name, branch)
            repo = _direct_child(Path(scope), Path(worktree), name)
            lock = _verify_merge(repo, branch, final)
            return repo, final, lock.st_dev, lock.st_ino
        except WorktreeRemovalError:
            raise
        except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError,
                sqlite3.Error, subprocess.SubprocessError) as error:
            raise WorktreeRemovalError(f"cannot verify legacy worker ownership: {error}") from error

    proof = inspect()

    def recheck() -> None:
        if inspect() != proof:
            raise WorktreeRemovalError("legacy worker ownership changed before removal")

    return str(proof[0]), recheck
