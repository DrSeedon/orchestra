"""Assignment review and verification budgets. Execution history never authorizes a merge."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from app.workspace import WorktreeRemovalError, bounded_git_env

ASSIGNMENT_VERSION = 3
POLICY = "work-review-v2"
MAX_REVIEW_REQUESTS = 3
MAX_ADVISORY_CANDIDATES = 10
MAX_SUBMISSIONS = 3
VERIFICATION_KINDS = frozenset({"advisory_check", "gate_verify", "critic_review"})


class ReviewBudgetError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def assignment(scope: str, session_id: str, task_id: str, *, connection=None) -> dict | None:
    if not session_id or not task_id:
        return None
    if connection is None:
        from app.db import _conn
        with _conn() as conn:
            return assignment(scope, session_id, task_id, connection=conn)
    row = connection.execute(
        "SELECT * FROM review_receipts WHERE subject_kind='task_run' "
        "AND scope=? AND session_id=? AND task_id=? "
        "ORDER BY requested_at DESC, rowid DESC LIMIT 1",
        (scope.rstrip('/'), session_id, str(task_id)),
    ).fetchone()
    return dict(row) if row else None


def contract_digest(acceptance: dict) -> str:
    """Hash the complete canonical contract, including command and pinned inputs."""
    data = json.dumps(acceptance, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def require_verification_binding(receipt: dict, task, run) -> None:
    """Check the current projection while the caller owns the SQLite writer."""
    from app.tm import parse_acceptance_oracle

    if (task is None or run is None or not receipt.get("task_stable_id")
            or receipt["task_stable_id"] != task["stable_id"]
            or receipt["task_stable_id"] != run["task_stable_id"]
            or receipt.get("task_run_id") != run["receipt_id"]
            or receipt["scope"] != run["scope"] or receipt["scope"] != task["scope"]
            or receipt.get("worker_name") != task["name"]):
        raise ReviewBudgetError("review_task_not_active", "Verification requires the current task assignment.")
    if not task["task_revision"] or receipt.get("task_revision") != task["task_revision"]:
        raise ReviewBudgetError("task_revision_changed", "Verification task revision changed.")
    try:
        contract = parse_acceptance_oracle(task["acceptance_oracle_json"])
        if "command" in contract:
            raise ValueError
        contract["command"] = task["acceptance_command"]
        digest = contract_digest(contract)
    except (TypeError, ValueError) as error:
        raise ReviewBudgetError("invalid_contract", "Malformed verification contract.") from error
    revision = contract.get("revision")
    if (type(contract.get("version")) is not int or contract["version"] != 2
            or type(revision) is not int or revision < 1
            or type(receipt.get("contract_revision")) is not int or receipt["contract_revision"] != revision
            or receipt.get("contract_digest") != digest):
        raise ReviewBudgetError("contract_changed", "Verification requires the current version 2 contract.")
    receipt.update(task_snapshot_ref=run["task_snapshot_ref"], schema_version=ASSIGNMENT_VERSION,
                   policy_ref="goal-verification-v2")


def reserve_verification(connection, values: dict) -> dict | None:
    """Replay before charging. Budgets span every run on the same contract."""
    kind = values["mode"]
    if (not values.get("receipt_id") or values["status"] != "requested"
            or values.get("failure_signature") or values.get("verdict_value") or values.get("completed_at")
            or not isinstance(values["verification_retry_of"], str)
            or not isinstance(values.get("candidate_digest"), str)
            or not re.fullmatch("[0-9a-f]{64}", values["candidate_digest"])
            or (values["subject_kind"] == "implementation" and not values["worker_head"])):
        raise ReviewBudgetError("invalid_verification", "Invalid verification reservation.")

    def cache_key(row):
        # task_revision is audit provenance. The query pins the acceptance contract.
        return (row["task_run_id"], row["candidate_digest"],
                row["worker_head"], row["verification_kind"], row["subject_kind"])

    key = cache_key(values)
    rows = connection.execute(
        "SELECT * FROM review_receipts WHERE scope=? AND task_stable_id=? "
        "AND contract_revision=? AND contract_digest=? AND verification_kind<>'' ORDER BY rowid DESC",
        (values["scope"], values["task_stable_id"], values["contract_revision"], values["contract_digest"]),
    ).fetchall()
    existing = connection.execute(
        "SELECT * FROM review_receipts WHERE receipt_id=?", (values["receipt_id"],)
    ).fetchone()
    retry_of = values["verification_retry_of"]
    if existing is not None:
        if (existing not in rows or cache_key(existing) != key
                or existing["verification_retry_of"] != retry_of):
            raise ReviewBudgetError("verification_id_conflict", "Verification id already has different provenance.")
        return dict(existing)
    advisory = kind == "advisory_check"
    bucket = [row for row in rows if (row["verification_kind"] == "advisory_check") == advisory]
    latest = next((row for row in bucket if cache_key(row) == key
                   and (row["status"] != "interrupted" or row["verification_retry_of"])), None)
    if retry_of:
        # The source ID is the idempotency key. A restart can interrupt the
        # extra attempt, but cannot restore its allowance or erase its result.
        if (not latest or kind not in {"gate_verify", "advisory_check"}
                or latest["target_sha"] != values["target_sha"]
                or (not advisory and latest["requested_by_session_id"] != values["requested_by_session_id"])):
            raise ReviewBudgetError("verification_retry_unavailable", "Verification retry subject changed.")
        if latest["verification_retry_of"] == retry_of:
            return dict(latest)
        if (latest["receipt_id"] != retry_of or latest["verification_retry_of"]
                or latest["status"] != "completed" or latest["verdict_value"] != "inconclusive"
                or latest["failure_code"] not in {"timeout", "snapshot_failed"}):
            raise ReviewBudgetError("verification_retry_unavailable", "No transient verification to retry.")
    elif latest:
        return dict(latest)
    if any(row["status"] == "requested" for row in bucket):
        raise ReviewBudgetError("review_in_progress", "Another verification is in progress.")
    if advisory:
        candidates = {row["candidate_digest"] for row in bucket}
        if values["candidate_digest"] not in candidates and len(candidates) >= MAX_ADVISORY_CANDIDATES:
            raise ReviewBudgetError("advisory_budget_exhausted", "Advisory candidate limit reached.")
    else:
        # A retry of an interrupted operation uses the same slot. A critic
        # and a gate evaluation are separate submissions even for one tree.
        attempts = {cache_key(row) for row in bucket}
        failures = Counter(row["failure_signature"] for row in bucket if row["failure_signature"])
        if any(count >= 2 for count in failures.values()):
            raise ReviewBudgetError("repeated_failure", "Two submissions produced the same failure.")
        if key not in attempts and len(attempts) >= MAX_SUBMISSIONS:
            raise ReviewBudgetError("review_budget_exhausted", "Initial submission and two repairs used.")
    return None


def _task_reviews(connection, run: dict) -> list[dict]:
    stable_id = str(run.get("task_stable_id") or "")
    identity = "(task_stable_id=? OR (task_stable_id='' AND task_id=?))" if stable_id else "task_id=?"
    args = (stable_id, str(run["task_id"])) if stable_id else (str(run["task_id"]),)
    return [dict(row) for row in connection.execute(
        f"SELECT * FROM review_receipts WHERE scope=? AND {identity} "
        "AND mode IN ('implementation','exec','review') "
        "ORDER BY requested_at DESC, rowid DESC",
        (run["scope"], *args),
    ).fetchall()]


def reserve_budget(connection, values: dict) -> None:
    """Called inside the receipt insert's BEGIN IMMEDIATE transaction."""
    run = assignment(str(values.get("scope") or ""), str(values.get("session_id") or ""),
                     str(values.get("task_id") or ""), connection=connection)
    if run is None:
        return
    if run["status"] != "requested":
        raise ReviewBudgetError("review_task_not_active", "The task assignment is already closed; no new review can be requested.")
    rows = _task_reviews(connection, run)
    active = next((row for row in rows if row["status"] == "requested"), None)
    if active:
        raise ReviewBudgetError("review_in_progress", f"Review {active['receipt_id']} is still active; wait for its outcome.")
    if len(rows) >= MAX_REVIEW_REQUESTS:
        raise ReviewBudgetError("review_budget_exhausted", "Task review budget exhausted (3 attempts, including failures). Submit the evidence already available; do not rename the output or task to retry.")
    values.update(schema_version=ASSIGNMENT_VERSION, policy_ref=POLICY, scope=run["scope"],
                  task_stable_id=str(run.get("task_stable_id") or ""),
                  task_snapshot_ref=str(run.get("task_snapshot_ref") or ""))


def summarize_review(*, scope: str, session_id: str, task_id: str,
                     worktree: str, worker_head: str) -> dict:
    from app.db import _conn
    with _conn() as conn:
        run = assignment(scope, session_id, task_id, connection=conn)
        if run is None:
            raise ValueError("task assignment not found")
        rows = _task_reviews(conn, run)
    reviews = [{
        "receipt_id": row["receipt_id"], "mode": row["mode"], "status": row["status"],
        "model": row["reviewer_model"], "reviewed_head": row["worker_head"],
        "reviewer_assessment": row["verdict_value"],
        "artifact_path": row["artifact_path"],
        "artifact_available": Path(row["artifact_path"]).is_file() if row["artifact_path"] else False,
        "failure_code": row["failure_code"],
    } for row in rows]
    code_review = next((row for row in rows if row["mode"] == "implementation"
                        and row["status"] == "completed" and row["worker_head"]), None)
    delta = None
    comparison_error = ""
    if code_review:
        try:
            compared = subprocess.run(
                ["git", "diff", "--name-only", "-z", str(code_review["worker_head"]), worker_head, "--"],
                cwd=worktree, env=bounded_git_env(worktree),
                capture_output=True, text=True, timeout=15, check=False,
            )
            if compared.returncode == 0:
                delta = [p for p in compared.stdout.split('\0') if p]
            else:
                comparison_error = compared.stderr.strip() or "reviewed commit is unavailable"
        except (OSError, subprocess.TimeoutExpired, WorktreeRemovalError) as error:
            comparison_error = f"review comparison unavailable: {type(error).__name__}"

    return {
        "policy": POLICY, "task_run_id": run["receipt_id"], "required": False, "status": "advisory", "worker_head": worker_head,
        "review_state": "recorded" if reviews else "not_requested", "reviews": reviews,
        "reviewed_head": str(code_review["worker_head"]) if code_review else "",
        "changed_after_review": delta, "comparison_error": comparison_error,
        "attempts_used": len(rows), "attempt_limit": MAX_REVIEW_REQUESTS,
    }


def resolve_implementation_subject(worktree: str, target_ref: str) -> dict[str, str]:
    def git(*args: str) -> str:
        try:
            env = bounded_git_env(worktree)
        except WorktreeRemovalError as error:
            raise ValueError(str(error)) from error
        result = subprocess.run(
            ["git", *args], cwd=worktree, env=env, capture_output=True, text=True, timeout=15,
        )
        if result.returncode or (args[0] == "status" and result.stderr.strip()):
            raise ValueError(result.stderr.strip() or "cannot resolve review commit")
        return result.stdout.strip()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("implementation review requires a clean committed worktree")
    return {"target_sha": git("rev-parse", "--verify", f"{target_ref}^{{commit}}"),
            "worker_head": git("rev-parse", "--verify", "HEAD^{commit}")}
