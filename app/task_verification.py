"""One durable, receipt-backed evaluation of a committed task candidate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app import db, mailbox, task_store, work_review
from app.events import MessageProvenance
from app.task_runtime import active_runtime
from app.workspace import bounded_git_env

HOST_LIMIT = 2
_PARENT_ROLES = {"orchestrator", "sub-orchestrator"}
_RUNNING: set[asyncio.Task] = set()
logger = logging.getLogger(__name__)


def init_schema(conn: sqlite3.Connection) -> None:
    # The receipt owns provenance, accounting and terminal state. An operation
    # adds only the exact Git tree, bounded evidence and completion subscribers.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_verifications (
            operation_id TEXT PRIMARY KEY REFERENCES review_receipts(receipt_id),
            tree_id TEXT NOT NULL, result TEXT
        )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_active_task_verifications
                    ON task_verifications(operation_id) WHERE result IS NULL""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_verification_watchers (
            operation_id TEXT NOT NULL REFERENCES task_verifications(operation_id),
            session_id TEXT NOT NULL,
            PRIMARY KEY(operation_id, session_id)
        )""")


class Refused(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code, self.status = code, status


def _enabled():
    from app.goal_writer import execution_enabled
    return execution_enabled()


def _evaluate(**kwargs):
    from app.goal_oracle import evaluate_candidate
    return evaluate_candidate(**kwargs)


def _operation(conn, operation_id):
    row = conn.execute(
        """SELECT r.*, v.tree_id, v.result FROM task_verifications v
           JOIN review_receipts r ON r.receipt_id=v.operation_id
           WHERE v.operation_id=?""", (operation_id,),
    ).fetchone()
    if not row:
        raise Refused("verification_unavailable", 404)
    return dict(row)


@dataclass(frozen=True)
class Assignment:
    actor: dict
    worker: dict
    task: dict
    run: dict

    def same_binding(self, previous: Assignment) -> bool:
        # _current checked both contracts. A new task revision must also
        # come from a new Git projection, even for a title-only edit.
        if self.task["task_revision"] != previous.task["task_revision"]:
            if not self.task["task_commit"] or self.task["task_commit"] == previous.task["task_commit"]:
                return False
        return (self.actor == previous.actor and self.worker == previous.worker and self.run == previous.run
                and self.task["id"] == previous.task["id"]
                and self.task["canonical_id"] == previous.task["canonical_id"])


def _assignment(conn, actor_id, *, worker="", receipt=None, submit=False):
    actor = conn.execute(
        "SELECT id,name,scope,role,is_orchestrator FROM sessions WHERE id=? AND status!='archived'",
        (actor_id,),
    ).fetchone()
    if not actor or not actor["scope"]:
        raise Refused("verification_forbidden", 403)
    parent = actor["role"] in _PARENT_ROLES and actor["is_orchestrator"]
    if submit and not parent:
        raise Refused("verification_forbidden", 403)
    target = conn.execute(
        """SELECT id,name,scope,role,parent_id,is_orchestrator,task_id,branch,
                  worktree_path,spawn_git_common_dir,needs_switch
           FROM sessions WHERE scope=? AND name=? AND status!='archived'""",
        (actor["scope"], receipt["worker_name"] if receipt else worker or actor["name"]),
    ).fetchone()
    if (not target or target["is_orchestrator"]
            or (target["id"] != actor_id and not (parent and target["parent_id"] == actor_id))
            or (submit and target["id"] == actor_id)):
        raise Refused("verification_forbidden", 403)
    scope = target["scope"].rstrip("/")
    run = work_review.assignment(scope, target["id"], target["task_id"], connection=conn)
    if (not run or run["status"] != "requested" or not run["task_stable_id"]
            or run["worker_name"] != target["name"] or not scope or target["needs_switch"]
            or not target["branch"] or not target["worktree_path"]):
        raise Refused("active_assignment_required")
    if receipt and (run["receipt_id"] != receipt["task_run_id"]
                    or target["id"] != receipt["session_id"] or scope != receipt["scope"]):
        raise Refused("verification_forbidden", 403)
    row = conn.execute(
        """SELECT t.id,t.stable_id,t.task_revision,t.task_commit,t.acceptance_command,t.acceptance_oracle_json,
                  p.canonical_id FROM tm_tasks t JOIN tm_projects p ON p.id=t.project_id
           WHERE t.stable_id=? AND RTRIM(p.scope,'/')=? AND t.worker_session_id=?
             AND t.status='in_progress'
             AND (CASE WHEN t.ref_prefix='' THEN '' ELSE t.ref_prefix || '-' END
                  || CAST(t.par_number AS TEXT))=?""",
        (run["task_stable_id"], scope, target["id"], target["task_id"]),
    ).fetchone()
    if not row or not row["canonical_id"]:
        raise Refused("active_assignment_required")
    return Assignment(dict(actor), dict(target), dict(row), run)


def _contract(subject):
    task = subject.task
    record = active_runtime().store.get(task["canonical_id"], subject.worker["task_id"])
    contract = record["acceptance"]
    task_store.validate_acceptance(contract)
    author = contract.get("updated_by") or {}
    if (record["id"] != task["stable_id"] or record["revision"] != task["task_revision"]
            or record["status"] != "in_progress" or contract["command"] != task["acceptance_command"]
            or {k: v for k, v in contract.items() if k != "command"}
            != json.loads(task["acceptance_oracle_json"] or "{}")
            or contract.get("version") != 2 or not contract.get("revision")
            or contract.get("env") != "default" or not contract["command"].strip()
            or not contract.get("base_sha")
            or not {"criterion", "absent_at_base", "pinned_inputs"} <= contract.keys()
            or author.get("role") not in _PARENT_ROLES
            or not isinstance(author.get("session_id"), str) or not author["session_id"].strip()
            or author["session_id"] == subject.worker["id"]
            or str(author.get("scope") or "").rstrip("/") != subject.run["scope"]):
        raise Refused("executable_contract_required")
    return contract


def _candidate_git(worker):
    path = worker["worktree_path"]
    env = bounded_git_env(path)
    # No inherited service environment, ambient Git configuration or optional index writes.
    env = {key: env[key] for key in ("PATH", "GIT_CEILING_DIRECTORIES") if key in env}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")

    def git(*args):
        p = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args], cwd=path, env=env,
            capture_output=True, timeout=3, check=False,
        )
        if p.returncode or p.stderr:
            raise Refused("candidate_unavailable")
        return p.stdout.decode().strip()

    return git


def _identity(worker, git):
    common, head, tree, branch = git(
        "rev-parse", "--path-format=absolute", "--git-common-dir",
        "HEAD", "HEAD^{tree}", "--symbolic-full-name", "HEAD",
    ).splitlines()
    expected = worker["spawn_git_common_dir"] or str(Path(worker["scope"]) / ".git")
    if (Path(common).resolve() != Path(expected).resolve()
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head)
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", tree)
            or branch != "refs/heads/" + worker["branch"]):
        raise Refused("clean_committed_candidate_required")
    return head, tree


def _require_clean(git):
    if git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        raise Refused("clean_committed_candidate_required")


def _candidate(worker):
    git = _candidate_git(worker)
    candidate = _identity(worker, git)
    _require_clean(git)
    if git("rev-parse", "HEAD") != candidate[0]:
        raise Refused("clean_committed_candidate_required")
    return candidate


def _recheck_candidate(worker, candidate):
    # An unchanged HEAD and index cannot rule out unstaged or untracked edits
    # while waiting for the lock. Recheck cleanliness, then pin all refs at once.
    git = _candidate_git(worker)
    _require_clean(git)
    if _identity(worker, git) != candidate:
        raise Refused("verification_stale")


def _check_snapshot(receipt, tree, fields):
    # _contract already matched the live Git revision against the projection.
    # A title or tag edit changes that revision without changing this evidence.
    if (tree != receipt["tree_id"]
            or any(receipt[k] != v for k, v in fields.items() if k != "task_revision")):
        raise Refused("verification_stale")


def _snapshot(subject, contract, candidate, receipt=None):
    head, tree = candidate
    fields = dict(
        scope=subject.run["scope"], task_id=subject.worker["task_id"],
        task_run_id=subject.run["receipt_id"], task_stable_id=subject.task["stable_id"],
        task_revision=subject.task["task_revision"], contract_revision=contract["revision"],
        contract_digest=work_review.contract_digest(contract), target_sha=contract["base_sha"],
        worker_head=head, candidate_digest=hashlib.sha256(tree.encode("ascii")).hexdigest(),
        session_id=subject.worker["id"], worker_name=subject.worker["name"],
    )
    if receipt:
        _check_snapshot(receipt, tree, fields)
    return tree, fields


def _public(row, *, cached=False, stale=False):
    data = {"operation_id": row["receipt_id"], "state": row["status"],
            "kind": row["verification_kind"], "worker_head": row["worker_head"],
            "cached": cached, "stale": stale}
    if row["result"] and not stale:
        data["result"] = json.loads(row["result"])
    return data


def _admit(actor_id, worker, submit, retry_of=""):
    if not _enabled():
        raise Refused("verification_disabled")
    with db._conn() as conn:
        initial = _assignment(conn, actor_id, worker=worker, submit=submit)
    candidate = _candidate(initial.worker)
    with active_runtime().operation(), db._conn() as conn:
        subject = _assignment(conn, actor_id, worker=worker, submit=submit)
        # A refresh may have projected a title edit. It must not switch the
        # assignment or acceptance contract beneath this worktree probe.
        if (not subject.same_binding(initial)
                or subject.task["acceptance_command"] != initial.task["acceptance_command"]
                or json.loads(subject.task["acceptance_oracle_json"] or "{}")
                != json.loads(initial.task["acceptance_oracle_json"] or "{}")):
            raise Refused("assignment_changed")
        tree, fields = _snapshot(subject, _contract(subject), candidate)
        mode = "gate_verify" if submit else "advisory_check"
        operation_id = uuid4().hex
        if not retry_of:
            _recheck_candidate(subject.worker, candidate)
        conn.execute("BEGIN IMMEDIATE")
        if subject != _assignment(conn, actor_id, worker=worker, submit=submit):
            raise Refused("assignment_changed")
        if retry_of:
            source = _operation(conn, retry_of)
            if (source["verification_kind"] != mode or source["mode"] != mode
                    or source["subject_kind"] != "implementation"
                    or (submit and source["requested_by_session_id"] != actor_id)):
                raise Refused("verification_retry_unavailable")
            _check_snapshot(source, tree, fields)
            _recheck_candidate(subject.worker, candidate)
        saved = db.review_receipt_reserve(dict(
            **fields, receipt_id=operation_id, runtime="oracle", reviewer_model="",
            model_source="unknown", task_source=subject.run["task_source"],
            subject_kind="implementation", artifact_path=f"verification/{operation_id}",
            job_id=operation_id, usage_event_id="", mode=mode, verification_kind=mode,
            verification_retry_of=retry_of,
            requested_by_session_id=actor_id, requested_by_worker=subject.actor["name"],
        ), connection=conn)
        created = not saved["replayed"]
        if created:
            # Backpressure rolls back the budget reservation in this same transaction.
            active = conn.execute(
                """SELECT r.scope,r.task_stable_id FROM task_verifications v
                   JOIN review_receipts r ON r.receipt_id=v.operation_id WHERE v.result IS NULL"""
            ).fetchall()
            if any(tuple(r) == (fields["scope"], fields["task_stable_id"]) for r in active):
                raise Refused("verification_in_progress")
            if len(active) >= HOST_LIMIT:
                raise Refused("verification_host_busy", 429)
            conn.execute("INSERT INTO task_verifications(operation_id,tree_id) VALUES(?,?)",
                         (operation_id, tree))
        row = _operation(conn, saved["receipt_id"])
        _check_snapshot(row, tree, fields)
        if (row["verification_kind"] != mode
                or (submit and row["requested_by_session_id"] != actor_id)):
            raise Refused("verification_stale")
        if row["status"] == "requested":
            conn.execute("INSERT OR IGNORE INTO task_verification_watchers VALUES(?,?)",
                         (row["receipt_id"], actor_id))
        return _public(row, cached=not created), created


def read(actor_id, operation_id):
    with active_runtime().operation(), db._conn() as conn:
        row = _operation(conn, operation_id)
        subject = _assignment(conn, actor_id, receipt=row)
        try:
            contract = _contract(subject)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            return _public(row, stale=True)
    try:
        _snapshot(subject, contract, _candidate(subject.worker), row)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        return _public(row, stale=True)
    return _public(row)


def _current(conn, row):
    subject = _assignment(conn, row["requested_by_session_id"], receipt=row,
                          submit=row["verification_kind"] == "gate_verify")
    contract = _contract(subject)
    _snapshot(subject, contract, _candidate(subject.worker), row)
    return subject, contract


def _passing_gate(conn, row, actor_id, scope, stable_id):
    if (row["verification_kind"] != "gate_verify" or row["mode"] != "gate_verify"
            or row["subject_kind"] != "implementation" or row["status"] != "completed"
            or row["verdict_value"] != "passed" or row["requested_by_session_id"] != actor_id
            or row["scope"] != scope.rstrip("/") or row["task_stable_id"] != stable_id):
        raise Refused("submitted_gate_required")
    subject, contract = _current(conn, row)
    result = json.loads(row["result"] or "{}")
    from app.goal_writer import selection
    try:
        selected = selection(subject.worker["worktree_path"], row["worker_head"], contract)
    except ValueError as exc:
        raise Refused("submitted_gate_required") from exc
    source = selected.provenance
    if (result.get("status") != "passed" or result.get("candidate_status") != "passed"
            or result.get("exit_code") != 0 or result.get("provenance") != source):
        raise Refused("submitted_gate_required")
    evidence = result.get("evidence")
    base = (result.get("base_status"), result.get("base_exit_code"))
    green = evidence == "red_green" and base == ("failed", 1)
    collection = evidence == "red_at_collection" and base in {("failed", 2), ("failed", 4)}
    invariant = evidence == "invariant" and base == ("passed", 0)
    independent = source == "pinned" and green
    if ((selected.modified and not green)
            or not (invariant or (source in {"author_tested", "pinned"} and (green or collection)))):
        raise Refused("submitted_gate_required")
    return subject, source, evidence, independent


def verified_run(conn, task, actor_id, scope, evidence_id):
    """Call under TaskRuntime.operation and BEGIN IMMEDIATE at the close boundary."""
    if not _enabled() or not conn.in_transaction:
        raise Refused("verification_unavailable")
    row = _operation(conn, evidence_id)
    subject, _, _, independent = _passing_gate(conn, row, actor_id, scope, task["stable_id"])
    if (not independent or subject.task["id"] != task["id"]
            or subject.task["task_revision"] != task["task_revision"]):
        raise Refused("independent_evidence_required")
    return subject.run


def submitted_gate(*, scope: str, task_stable_id: str, task_run_id: str,
                   worker_session_id: str, parent_session_id: str, contract: dict,
                   worker_head: str, connection: sqlite3.Connection) -> dict | None:
    """Resolve current evidence under the merge caller's task lock and transaction.

    Never fall back to an older pass. The merge caller pins this return value and
    compares it on resume and at the Git boundary, including the exact receipt ID.
    """
    from app.tm import merge_contract

    if not connection.in_transaction or not _enabled():
        return None
    latest = connection.execute(
        """SELECT receipt_id FROM review_receipts WHERE scope=? AND task_stable_id=?
           AND task_run_id=? AND session_id=? AND worker_head=?
           AND verification_kind='gate_verify' AND subject_kind='implementation'
           ORDER BY rowid DESC LIMIT 1""",
        (scope.rstrip("/"), task_stable_id, task_run_id, worker_session_id, worker_head),
    ).fetchone()
    if latest is None:
        return None
    try:
        row = _operation(connection, latest["receipt_id"])
        subject, source, evidence, independent = _passing_gate(
            connection, row, parent_session_id, scope, task_stable_id,
        )
        # Merge pins stable ID + command + metadata. The receipt separately
        # pins the full acceptance object via _snapshot.
        current = merge_contract(subject.task)
        if current != contract:
            return None
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        return None
    return {
        "receipt_id": row["receipt_id"], "status": row["status"], "verdict_value": row["verdict_value"],
        "provenance": source, "evidence": evidence, "independent": independent,
        "contract_revision": row["contract_revision"], "contract_digest": row["contract_digest"],
        "task_revision": row["task_revision"], "tree_id": row["tree_id"], "merge_contract": current,
    }


_MAX_MUTATED_PATHS = 20
_MAX_MUTATED_PATH_LEN = 240
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_safe_mutated_path(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > _MAX_MUTATED_PATH_LEN:
        return False
    if value.startswith(("/", "~")) or "\\" in value or _CONTROL_CHARS_RE.search(value):
        return False
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value:
        return False
    return bool(path.parts) and all(part not in {"", ".", ".."} for part in path.parts)


def _result(raw, row):
    # Do not persist command text, paths, exception strings or arbitrary engine output.
    statuses = {"passed", "failed", "inconclusive"}
    allowed = {
        "status": statuses, "base_status": statuses | {"skipped"},
        "candidate_status": statuses | {"skipped"},
        "provenance": {"pinned", "author_tested", "unknown"},
        "evidence": {"red_green", "red_at_collection", "invariant", "unknown"},
        "reason": {"", "invalid_contract", "invalid_worker_head", "worker_head_changed",
                   "dirty_worktree", "base_not_ancestor", "oracle_input_mutated",
                   "missing_candidate_test", "snapshot_failed", "runner_error", "timeout",
                   "candidate_failed", "candidate_inconclusive", "base_inconclusive",
                   "unattributed_failure"},
    }
    if (raw.get("worker_head") != row["worker_head"] or raw.get("base_sha") != row["target_sha"]
            or any(raw.get(k) not in choices for k, choices in allowed.items())
            or (raw["status"] == "passed" and (raw["candidate_status"] != "passed" or raw["reason"]))):
        raise Refused("invalid_oracle_result")
    result = {k: raw[k] for k in allowed}
    for key in ("exit_code", "base_exit_code"):
        code = raw.get(key)
        if code is not None and (type(code) is not int or not -255 <= code <= 255):
            raise Refused("invalid_oracle_result")
        result[key] = code
    if "mutated_paths" in raw and raw["mutated_paths"] is not None:
        if result["reason"] != "oracle_input_mutated":
            raise Refused("invalid_oracle_result")
        raw_paths = raw["mutated_paths"]
        if not isinstance(raw_paths, list) or len(raw_paths) > _MAX_MUTATED_PATHS:
            raise Refused("invalid_oracle_result")
        if any(not _is_safe_mutated_path(item) for item in raw_paths):
            raise Refused("invalid_oracle_result")
        result["mutated_paths"] = sorted(set(raw_paths))
    return result


def event_body(key, status, verdict):
    return (f"Verification {key} {status} ({verdict}). "
            f"Read current evidence with verify_task(operation_id='{key}').")


def _terminal(conn, row, result, *, interrupted=False, failure_signature="", verified_task_revision=None):
    if row["result"] is not None:
        return []
    key = row["receipt_id"]
    updates = {
        "status": "interrupted" if interrupted else "completed",
        "verdict_value": result["status"], "verdict_present": int(not interrupted),
        "failure_code": result["reason"], "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    if result["status"] == "failed":
        # Only the oracle can identify the failing checks. An exit code alone
        # says nothing about whether two failures have the same cause.
        updates["failure_signature"] = (
            failure_signature if isinstance(failure_signature, str)
            and re.fullmatch(r"[a-f0-9]{64}", failure_signature) else ""
        )
    if not db.review_receipt_finish(key, updates, connection=conn, verified_task_revision=verified_task_revision):
        raise Refused("verification_finish_conflict")
    conn.execute("UPDATE task_verifications SET result=? WHERE operation_id=?",
                 (json.dumps(result, sort_keys=True), key))
    targets = conn.execute(
        """SELECT s.name, s.scope FROM task_verification_watchers w JOIN sessions s
           ON s.id=w.session_id WHERE w.operation_id=? AND s.status!='archived'
           AND RTRIM(s.scope,'/')=?""", (key, row["scope"]),
    ).fetchall()
    for name, scope in targets:
        mailbox.enqueue_event(
            name, scope, "verification", event_body(key, updates["status"], result["status"]),
            provenance=MessageProvenance("platform", ("verification",), "inbox_event", key),
            idempotency_key=f"verification:{key}", _connection=conn,
        )
    return [tuple(target) for target in targets]


def _interrupt(conn, operation_id, code):
    return _terminal(conn, _operation(conn, operation_id),
                     {"status": "inconclusive", "reason": code}, interrupted=True)


def _execute(operation_id):
    try:
        # Never hold the Git task lock or a database transaction while running the oracle.
        with active_runtime().operation(), db._conn() as conn:
            row = _operation(conn, operation_id)
            if row["result"] is not None:
                return []
            subject, contract = _current(conn, row)
            if not _enabled():
                raise Refused("verification_disabled")
        raw = _evaluate(acceptance=contract, worktree_path=subject.worker["worktree_path"],
                        worker_head=row["worker_head"])
        result = _result(raw, row)
        with active_runtime().operation(), db._conn() as conn:
            row = _operation(conn, operation_id)
            current, _ = _current(conn, row)
            conn.execute("BEGIN IMMEDIATE")
            if (not _enabled() or not current.same_binding(subject) or current != _assignment(
                    conn, subject.actor["id"], receipt=row, submit=row["mode"] == "gate_verify")):
                raise Refused("verification_stale")
            return _terminal(conn, row, result, failure_signature=raw.get("failure_signature"),
                             verified_task_revision=current.task["task_revision"])
    except Exception as error:
        # A failed validation or unknown runner outcome cannot become a green receipt.
        logger.warning("Verification %s interrupted (%s)", operation_id, type(error).__name__)
        with db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return _interrupt(conn, operation_id, "verification_stale" if isinstance(error, Refused)
                              else "verification_error")


def _recover():
    # A previous process may have executed the command. Do not retry its side effects.
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ids = conn.execute("SELECT operation_id FROM task_verifications WHERE result IS NULL").fetchall()
        return [target for (key,) in ids for target in _interrupt(conn, key, "restart")]


async def _wake(targets):
    for name, scope in targets:
        try:
            await mailbox.wake_recipient(name, scope)
        except Exception as error:
            # The normal event inbox recovery sweep owns retries.
            logger.warning("Verification wake deferred (%s)", type(error).__name__)


def _track(coro):
    task = asyncio.create_task(coro)
    _RUNNING.add(task)

    def done(finished):
        _RUNNING.discard(finished)
        if (not finished.cancelled() and (error := finished.exception())
                and not isinstance(error, (Refused, work_review.ReviewBudgetError))):
            logger.error("Verification background failure (%s)", type(error).__name__)

    task.add_done_callback(done)
    return task


async def restore():
    targets = await asyncio.to_thread(_recover)
    if targets:
        _track(_wake(targets))


async def start(actor_id, worker="", submit=False, retry_of=""):
    async def run(key):
        await _wake(await asyncio.to_thread(_execute, key))

    async def admit():
        response, created = await asyncio.to_thread(_admit, actor_id, worker, submit, retry_of)
        if created:
            _track(run(response["operation_id"]))
        return response

    # A disconnect after reservation must not strand the operation.
    return await asyncio.shield(_track(admit()))
