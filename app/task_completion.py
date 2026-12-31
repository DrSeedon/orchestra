"""Non-merge dispositions. Git owns task state, SQLite owns local acceptance receipts."""
from __future__ import annotations

import re
import sqlite3
import subprocess
from pathlib import Path
from uuid import uuid4

from app import db, tm
from app.completion_validation import CompletionValidationError, REVISION_MESSAGE, REVISION_PATTERN, evidence_message
from app.session_state import ACTIVE_SESSION_STATUSES
from app.task_refs import parse_task_ref, task_ref
from app.tool_scoping import WORKFLOW_ROLES, parse_disabled_tools

OUTCOMES = {"reported": "done", "verified": "done", "abandoned": "cancelled", "superseded": "cancelled"}


class CompletionConflict(ValueError):
    """The supplied evidence or retry does not identify this exact assignment."""


def _actor_scope(conn: sqlite3.Connection, actor_id: str) -> str:
    actor = conn.execute(
        "SELECT scope,role,status,disabled_tools FROM sessions WHERE id=?",
        (actor_id,),
    ).fetchone()
    if (not actor or actor["status"] not in ACTIVE_SESSION_STATUSES or actor["role"] not in WORKFLOW_ROLES
            or "complete_task" in parse_disabled_tools(actor["disabled_tools"])
            or not actor["scope"].rstrip("/")):
        raise PermissionError("active parent required")
    return actor["scope"].rstrip("/")


def _workflow_candidate(conn, task, actor_id, evidence_id):
    from app.workflow_candidates import candidate_evidence_id, contract_sha256, get_candidate

    candidate = get_candidate(conn, evidence_id)
    if (not candidate or candidate["evidence_id"] != evidence_id
            or candidate_evidence_id(candidate) != evidence_id
            or candidate["parent_session_id"] != actor_id
            or candidate["task_id"] != task_ref(task)
            or candidate["task_stable_id"] != task["stable_id"]
            or candidate["contract_sha256"] != contract_sha256(task)
            or not candidate["workflow_run_id"]
            or not re.fullmatch(r"[a-f0-9]{64}", candidate["result_sha256"])):
        raise CompletionConflict("workflow evidence does not match this task and parent")
    return candidate


def _require_integrated(worker, verified_head=None):
    """Check committed work without taking the repo mutation lock inside TaskRuntime."""
    from app import workspace

    path = worker["worktree_path"]
    if not path and not (worker["branch"] or worker["spawn_git_common_dir"]):
        return  # A non-worktree assignment has no worker branch to land.

    def refs(base):
        result = workspace._git_cmd(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir",
             "HEAD", f"refs/heads/{base}", "--symbolic-full-name", "HEAD"],
            cwd=path, capture_output=True, text=True, timeout=5, check=True,
        )
        common, head, target, branch = result.stdout.splitlines()
        expected = worker["spawn_git_common_dir"] or Path(worker["scope"]) / ".git"
        if (result.stderr or Path(common).resolve() != Path(expected).resolve()
                or not worker["branch"] or branch != "refs/heads/" + worker["branch"]
                or worker["branch"] == base or (verified_head and head != verified_head)):
            raise ValueError("worker identity changed")
        return head, target

    try:
        with workspace.wip_git_budget():
            base = workspace.resolve_base_branch(path, worker["base_branch"] or "")
            head, target = refs(base)
            status = workspace.branch_content_status(path, target)
            if status.get("error") or refs(base) != (head, target):
                raise ValueError("unstable integration check")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        raise CompletionConflict("cannot confirm worker integration, check the branch before merge_worker") from None
    if not status.get("content_merged"):
        raise CompletionConflict("worker commits are not integrated, use merge_worker first")


def _validate_evidence(conn, task, actor_id, scope, outcome, evidence_id, expected_revision):
    ref = task_ref(task)
    if conn.execute("SELECT 1 FROM tm_task_reservations WHERE task_id=?", (task["id"],)).fetchone():
        raise CompletionConflict("task reserved by another operation")
    candidate = None
    verified_head = None
    run_id = evidence_id
    if outcome == "verified":
        from app.task_verification import Refused, verified_run

        try:
            run_id = verified_run(conn, task, actor_id, scope, evidence_id)["receipt_id"]
            verified_head = conn.execute(
                "SELECT worker_head FROM review_receipts WHERE receipt_id=?", (evidence_id,),
            ).fetchone()["worker_head"]
        except Refused as exc:
            if exc.status == 403:
                raise PermissionError(exc.code) from None
            raise CompletionConflict(exc.code) from None
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            raise CompletionConflict("verification_unavailable") from None
    elif evidence_id.startswith("candidate:"):
        if outcome != "reported":
            raise CompletionConflict("workflow evidence can only be reported")
        candidate = _workflow_candidate(conn, task, actor_id, evidence_id)
        run_id = candidate["task_run_id"]
    run = conn.execute(
        "SELECT * FROM review_receipts WHERE receipt_id=? AND subject_kind='task_run' "
        "AND scope=? AND task_id=? AND task_stable_id=? AND task_source='canonical'",
        (run_id, scope, ref, task["stable_id"]),
    ).fetchone()
    if not run or (candidate and candidate["session_id"] != run["session_id"]):
        raise CompletionConflict("assignment does not match evidence")
    session_id = run["session_id"]
    if session_id == actor_id:
        raise PermissionError("self-acceptance is forbidden")
    if tm._live_bindings(conn, scope, ref, "" if run["status"] == "interrupted" else session_id):
        raise CompletionConflict("another live worker holds this task")

    worker = conn.execute(
        "SELECT status,scope,parent_id,task_id,needs_switch,worktree_path,branch,base_branch,spawn_git_common_dir "
        "FROM sessions WHERE id=?", (session_id,),
    ).fetchone()
    if candidate and run["status"] == "interrupted":
        release = conn.execute(
            "SELECT * FROM task_archive_revisions WHERE task_run_id=?", (run["receipt_id"],),
        ).fetchone()
        if (run["failure_code"] != "session_archived" or not release
                or task["status"] != "new" or task["worker_session_id"] is not None
                or task["sync_revision"] != candidate["sync_revision"] + 1
                or release["before_revision"] != candidate["task_revision"]
                or release["after_revision"] != task["task_revision"]):
            raise CompletionConflict("archived result is no longer current")
        # Normal workflow cleanup can remove both the checkout and the session.
        # An archive that retained the checkout must still account for its commits.
        if worker and worker["worktree_path"] and Path(worker["worktree_path"]).exists():
            _require_integrated(worker)
        return run

    if (run["status"] != "requested" or task["status"] != "in_progress"
            or task["worker_session_id"] != session_id):
        raise CompletionConflict("assignment is no longer current")
    if (not worker or worker["status"] not in ACTIVE_SESSION_STATUSES or worker["parent_id"] != actor_id
            or worker["scope"] != scope or worker["task_id"] != ref or worker["needs_switch"] != 0):
        raise PermissionError("only the current assignment's parent can accept it")
    if candidate:
        if (candidate["task_revision"] != task["task_revision"]
                or candidate["sync_revision"] != task["sync_revision"]):
            raise CompletionConflict("workflow result is stale")
    elif expected_revision is not None:
        if expected_revision != task["task_revision"]:
            raise CompletionConflict("expected_revision does not match the current task")
        prefix = f"git-task:{task['stable_id']}@"
        if not re.fullmatch(re.escape(prefix) + r"[a-f0-9]{40}(?:[a-f0-9]{24})?", run["task_snapshot_ref"]):
            raise CompletionConflict("invalid assignment snapshot")
    elif outcome != "verified" and run["task_snapshot_ref"] != tm._task_run_refs(task)[1]:
        if outcome == "reported":
            raise CompletionConflict("assignment snapshot is stale, review task_get and supply expected_revision")
        raise CompletionConflict("assignment snapshot is stale")
    if outcome in {"reported", "verified"}:
        _require_integrated(worker, verified_head)
    return run


def _finish(conn, task, operation):
    # A replay can arrive after cleanup or a new assignment. Only ever finish
    # the exact original run, preserving an archived interruption as history.
    run = conn.execute(
        "SELECT status FROM review_receipts WHERE subject_kind='task_run' AND receipt_id=? "
        "AND session_id=? AND task_stable_id=? AND scope=? AND task_id=?",
        (operation["task_run_id"], operation["session_id"], operation["task_stable_id"],
         operation["scope"], operation["task_id"]),
    ).fetchone()
    if not run:
        raise CompletionConflict("original assignment is missing")
    if run["status"] == "requested":
        done = OUTCOMES[operation["outcome"]] == "done"
        finished = tm._finish_task_run_for_task(
            conn, task, operation["session_id"],
            status="completed" if done else "interrupted",
            failure_code="" if done else operation["outcome"],
            terminal_operation_id=operation["operation_id"],
        )
        if not finished or finished["receipt_id"] != operation["task_run_id"]:
            raise CompletionConflict("assignment changed during finalization")
        conn.execute(
            "UPDATE tm_tasks SET worker_session_id=NULL WHERE id=? AND worker_session_id=?",
            (task["id"], operation["session_id"]),
        )
    conn.execute(
        "UPDATE task_completions SET applied_at=? WHERE operation_id=?",
        (tm._now(), operation["operation_id"]),
    )


def _result(operation):
    return {"ok": True, "operation_id": operation["operation_id"], "task_id": operation["task_id"],
            "outcome": operation["outcome"], "status": OUTCOMES[operation["outcome"]],
            "evidence_id": operation["evidence_id"]}


def complete_task(task_id: str, outcome: str, evidence_id: str, request_key: str, *, actor_id: str,
                  expected_revision: str | None = None) -> dict:
    """Commit a disposition or resume the same authenticated request after response loss."""
    ref = parse_task_ref(task_id)
    if outcome not in OUTCOMES or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_key):
        raise ValueError("invalid outcome or request key")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", evidence_id):
        raise CompletionValidationError("INVALID_COMPLETION_EVIDENCE", evidence_message(outcome))
    if expected_revision is not None:
        if not re.fullmatch(REVISION_PATTERN, expected_revision):
            raise CompletionValidationError("INVALID_COMPLETION_REVISION_FORMAT", REVISION_MESSAGE)
        if outcome != "reported" or evidence_id.startswith("candidate:"):
            raise CompletionValidationError(
                "REVISION_REQUIRES_REPORTED_RUN",
                "Only a reported task run accepts expected_revision. Omit it for other outcomes and candidates.",
            )

    with tm.active_runtime().operation() as runtime, db._conn(runtime.database) as conn:
        conn.execute("BEGIN IMMEDIATE")
        scope = _actor_scope(conn, actor_id)
        project = tm.get_project_by_scope(conn, scope)
        task = project and tm.get_task_by_par(conn, ref.number, project["id"], ref_prefix=ref.origin)
        if not task or not task["stable_id"] or not project["canonical_id"]:
            raise CompletionConflict("canonical task not found in parent scope")
        intent = dict(actor_id=actor_id, scope=scope, request_key=request_key, task_id=ref.key,
                      task_stable_id=task["stable_id"], outcome=outcome, evidence_id=evidence_id)
        operation = conn.execute(
            "SELECT * FROM task_completions WHERE actor_id=? AND request_key=?", (actor_id, request_key),
        ).fetchone()
        if operation:
            if (any(operation[key] != value for key, value in intent.items())
                    or (expected_revision is not None and expected_revision != operation["task_revision"])):
                raise CompletionConflict("request key already belongs to a different completion")
            if operation["applied_at"]:
                return _result(operation)
        else:
            run = _validate_evidence(conn, task, actor_id, scope, outcome, evidence_id, expected_revision)
            operation = dict(intent, operation_id=f"completion:{uuid4()}", created_at=tm._now(),
                             task_revision=task["task_revision"], sync_revision=task["sync_revision"],
                             task_run_id=run["receipt_id"], session_id=run["session_id"])
            conn.execute("""
                INSERT INTO task_completions
                (operation_id,actor_id,scope,request_key,task_id,task_stable_id,task_revision,
                 sync_revision,task_run_id,session_id,evidence_id,outcome,created_at)
                VALUES (:operation_id,:actor_id,:scope,:request_key,:task_id,:task_stable_id,
                        :task_revision,:sync_revision,:task_run_id,:session_id,:evidence_id,:outcome,:created_at)
            """, operation)
            # Durable intent precedes Git. Retain the Git lock across both SQL
            # transactions, then recheck mutable SQL authority under the writer lock.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            if _actor_scope(conn, actor_id) != scope:
                raise PermissionError("parent scope changed")
            rebound = tm.get_project_by_scope(conn, scope)
            if (not rebound or project["id"] != rebound["id"]
                    or project["canonical_id"] != rebound["canonical_id"]):
                raise CompletionConflict("parent project changed")
            task = tm.get_task_by_par(conn, ref.number, project["id"], ref_prefix=ref.origin)

        record = runtime.store.get(project["canonical_id"], ref.key)
        if (not task or record["id"] != operation["task_stable_id"]
                or task["stable_id"] != record["id"] or task["task_revision"] != record["revision"]):
            raise CompletionConflict("canonical task identity changed")
        marker = operation["operation_id"]
        # The marker and status share one Git commit. A retry after that point
        # only repairs local receipts, never republishes or reapplies the status.
        if marker not in record["evidence_refs"]:
            if (task["status"] != record["status"]
                    or task["task_revision"] != operation["task_revision"]
                    or task["sync_revision"] != operation["sync_revision"]):
                raise CompletionConflict("task changed since completion was requested")
            run = _validate_evidence(conn, task, actor_id, scope, outcome, evidence_id, expected_revision)
            if (run["receipt_id"] != operation["task_run_id"]
                    or run["session_id"] != operation["session_id"]):
                raise CompletionConflict("assignment changed since completion was requested")
            updated = runtime.store.update(
                project["canonical_id"], ref.key, expected_revision=record["revision"],
                status=OUTCOMES[outcome], evidence_refs=[*record["evidence_refs"], marker],
            )
            head = runtime.store.head
            runtime.project(conn, updated, head)
            runtime.seal(conn, head)
        _finish(conn, task, operation)
        return _result(operation)
