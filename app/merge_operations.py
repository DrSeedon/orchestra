"""Durable, idempotent merge operations above the pinned session merge entry point."""

from __future__ import annotations

from app.task_refs import task_ref as public_task_ref

import asyncio
import copy
import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db import _conn, get_session, get_session_by_name
from app.errtext import err_text

logger = logging.getLogger("orchestra.merge_operations")

ACTIVE_STATES = ("PENDING", "RUNNING", "PARTIAL", "UNKNOWN")
TERMINAL_STATES = ("SUCCEEDED", "PARTIAL", "FAILED", "UNKNOWN")
MERGE_PHASES = (
    "pre_operation", "snapshot", "admission", "queue", "acceptance",
    "test_gate", "mutation_gate", "git", "finalization",
)

# Стадии, чей провал НЕ разводит git и БД сессий: индекс поиска и подготовка следующей
# задачи. Когда коммит в target уже состоялся, а провалились только они, операция
# терминальна — иначе вторичный шаг навсегда блокирует мержи воркера.
# `TASK_LINK_PARTIAL` здесь нет намеренно: «номера не существует» до стадийных провалов
# не доходит вовсе (см. `_link_status`), а недоступная БД задач обязана оставаться
# провалом. Спорить про границу — здесь, в одном месте, а не в трёх ветках `if`.
SECONDARY_STAGES = ("NEXT_TASK_FAILED",)
MERGE_BUSY_WAIT_SECONDS = 60.0
_runner_tasks: dict[str, asyncio.Task[None]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.perf_counter() - started) * 1000))


def record_phase_duration(
    operation_id: str,
    phase: str,
    duration_ms: int,
    *,
    accumulate: bool = True,
) -> bool:
    """Persist a measured phase in the operation's queryable result JSON."""
    with _conn() as connection:
        row = connection.execute(
            "SELECT result_json FROM merge_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if not row:
            return False
        result = json.loads(row["result_json"])
        phases = {name: None for name in MERGE_PHASES}
        phases.update(result.get("phase_durations_ms") or {})
        measured = max(0, int(duration_ms))
        if accumulate:
            phases[phase] = int(phases.get(phase) or 0) + measured
        else:
            phases[phase] = measured
        result["phase_durations_ms"] = phases
        now = _now()
        connection.execute(
            "UPDATE merge_operations SET result_json=?, result_hash=?, updated_at=? "
            "WHERE operation_id=?",
            (_json(result), _hash(result), now, operation_id),
        )
        return True


def _current_session_status(session_id: str, row: dict[str, Any] | None = None) -> str:
    from app.deps import manager

    session = manager.get(session_id)
    if session is not None:
        status = getattr(session, "status", "")
        return str(getattr(status, "value", status) or "")
    if row is None:
        row = get_session(session_id)
    return str((row or {}).get("status") or "")


async def _wait_for_session_idle(session_id: str, deadline: float) -> str:
    status = await asyncio.to_thread(_current_session_status, session_id)
    if status != "running":
        return status
    from app.deps import manager

    session = manager.get(session_id)
    waiter = getattr(session, "wait_for_turn_completion", None) if session else None
    remaining = deadline - time.monotonic()
    if not callable(waiter) or remaining <= 0:
        return status
    try:
        await asyncio.wait_for(waiter(), timeout=remaining)
    except asyncio.TimeoutError:
        pass
    return await asyncio.to_thread(_current_session_status, session_id)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _text(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return text or fallback


def _error(
    code: str,
    message: Any,
    *,
    operation_id: str,
    status: int | None = None,
    retryable: bool = False,
    outcome_unknown: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code or "SERVER_ERROR",
        "message": _text(message, code or "merge operation failed"),
        "status": status,
        "retryable": bool(retryable) and not outcome_unknown,
        "request_id": operation_id or None,
        "retry_after_seconds": None,
        "outcome_unknown": outcome_unknown,
        "details": details or {},
    }


def _action(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": _text(message, code)}


def _acceptance_action(result: dict[str, Any]) -> dict[str, str]:
    from app.acceptance import FIX_ACCEPTANCE_THEN_RETRY

    reason = result.get("reason")
    if reason == "exit_nonzero":
        return _action(
            "INSPECT_ACCEPTANCE_FAILURE",
            "Reproduce the failing check and fix the candidate or its setup. "
            "Keep the acceptance criteria intact and start a new merge.",
        )
    if reason == "oracle_input_mutated":
        return _action(
            "RESTORE_ORACLE_INPUTS",
            "Restore the pinned tests and configuration, then start a new merge.",
        )
    if reason == "invalid_acceptance_command":
        return _action(
            FIX_ACCEPTANCE_THEN_RETRY,
            "Correct the registered command syntax, then start a new merge.",
        )
    if reason == "timeout":
        return _action(
            "INSPECT_ACCEPTANCE_TIMEOUT",
            "Check for blocked subprocesses or slow tests and confirm the time budget "
            "before starting a new merge.",
        )
    return _action(
        "INVESTIGATE_ACCEPTANCE",
        "Check the executable, dependencies, worktree and pinned inputs. "
        "Resolve the incomplete check before starting a new merge.",
    )


def _test_gate_recovery(test_gate: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    """Diagnose structured gate evidence; FAILED operations only replay their receipt."""
    reason = str(test_gate.get("reason") or "unknown")
    batches = test_gate.get("batches") or []
    reasons = [reason]
    if batches and reason in {
        "batch_failed", "batch_inconclusive", "batch_skipped",
    }:
        reasons = sorted({
            str(batch.get("reason") or "unknown")
            for batch in batches if batch.get("status") != "passed"
        }) or [reason]
    interpreter = str(test_gate.get("interpreter") or "")
    details = {
        "reason": reason,
        "blocking_reasons": reasons,
        "interpreter": interpreter,
        "retry_operation": "new",
    }
    selected = f"selected Python {interpreter}" if interpreter else "selected project Python"
    if test_gate["status"] == "failed":
        mutation_failed = (test_gate.get("mutation_gate") or {}).get("status") == "failed"
        code = "FIX_TESTS_THEN_RETRY"
        message = (
            "Fix the changed tests so they fail when the worker source change is rolled back."
            if mutation_failed else "Fix the failing merge-gate tests."
        )
    elif any(item in reasons for item in ("pytest_unavailable", "pytest_timeout_unavailable")):
        code = "REPAIR_TEST_ENVIRONMENT_THEN_NEW_OPERATION"
        details["required_packages"] = ["pytest", "pytest-timeout"]
        message = (
            f"The {selected} needs pytest and an enabled pytest-timeout plugin. "
            "Repair test dependencies/plugin loading in that interpreter's environment; "
            "check PYTEST_DISABLE_PLUGIN_AUTOLOAD, PYTEST_ADDOPTS and plugin exclusions. "
            "Verify with that Python's -m pytest --help that --timeout and --timeout-method "
            "are available. The per-node timeout remains required."
        )
    elif any(item in reasons for item in ("not_found", "os_error")):
        code = "REPAIR_TEST_INTERPRETER_THEN_NEW_OPERATION"
        message = (
            f"Inspect the OS error and repair the {selected}, its executable permissions "
            "and the worktree path before running the gate again."
        )
    elif "pytest_usage_error" in reasons:
        code = "FIX_PYTEST_INVOCATION_THEN_NEW_OPERATION"
        message = (
            f"Inspect pytest's usage error from the {selected}; repair project pytest "
            "configuration, arguments or plugin loading before running the gate again."
        )
    elif reasons == ["timeout"]:
        code = "TEST_GATE_UNFINISHED"
        message = (
            "The gate exhausted its elapsed time budget without reporting a red test. "
            "Inspect verified and unreached tests before another attempt; repeated budget "
            "exhaustion needs an explicit decision about the mapped subset and gate budget."
        )
    elif test_gate["status"] == "skipped" or any(item in reasons for item in (
        "no_diff", "no_mapped_tests", "no_tests_after_deselect",
    )):
        code = "RESTORE_TEST_COVERAGE_THEN_NEW_OPERATION"
        message = (
            "The required mapped gate did not verify tests. Inspect target-relative diff, "
            "test mapping and deselection; restore runnable coverage before another attempt."
        )
    else:
        code = "INSPECT_TEST_GATE_THEN_NEW_OPERATION"
        message = "Inspect the gate's structured reasons and diagnostics before another attempt."
    return _action(
        code,
        message + " Start a new merge with a new operation_id (or omit it) after addressing "
        "the cause. Reusing this operation_id only returns the saved terminal result.",
    ), details


# Инструкция без разрешённого действия не выполняется: чужой оркестратор смержил руками
# не по недисциплинированности, а потому что «do not merge manually» не называло выхода.
_RESOLVE_HINT = (
    "When the outcome is reconciled, close it with resolve_merge_operation("
    "operation_id='{operation_id}', reason=...) — that is the only way to unblock "
    "new merges for this worker."
)


def _blocking_action(code: str, message: str, operation_id: str) -> dict[str, str]:
    """next_action у блокирующего состояния обязан НАЗЫВАТЬ разрешённое действие."""
    return _action(code, f"{message} {_RESOLVE_HINT.format(operation_id=operation_id)}")


def _base_result(
    operation_id: str,
    state: str,
    *,
    target_branch: str = "",
    worker_branch: str = "",
    worker_head: str = "",
    commit_point: str = "NOT_REACHED",
    error: dict[str, Any] | None = None,
    next_action: dict[str, str] | None = None,
    retryable: bool = False,
) -> dict[str, Any]:
    active = state in {"PENDING", "RUNNING"}
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "operation_state": state,
        "retryable": bool(retryable),
        "commit_point": commit_point,
        "git": {
            "status": "NOT_STARTED" if active else "FAILED",
            "target_branch": target_branch,
            "target_before": None,
            "target_after": None,
            "worker_branch": worker_branch,
            "worker_head": worker_head or None,
            "conflicts": [],
        },
        "task_links": {"status": "NOT_RUN", "items": {}},
        "rag": {"status": "NOT_RUN"},
        "lifecycle": {"status": "NOT_RUN"},
        "next_task": {"status": "NOT_REQUESTED"},
        "error": error,
        "warnings": [],
        "next_action": next_action or (
            _action(
                "CHECK_SAME_OPERATION",
                f"Check operation {operation_id}; do not merge manually.",
            )
            if active or commit_point != "NOT_REACHED"
            else _action(
                "FIX_INPUT_THEN_NEW_OPERATION",
                "No merge operation was persisted (commit_point=NOT_REACHED). Fix the reported error and start a new merge_worker call without reusing this operation_id; do not merge manually.",
            )
        ),
    }


def normalize_request(
    *,
    name: str,
    scope: str,
    target: str = "",
    next_task_id: str = "",
    waive_diff_budget: bool = False,
    waived_by: str = "",
    task_id: str = "",
    task_outcome: str = "",
    merge_schema_version: int | None = None,
    expected_head: str = "",
    acceptance_note: str = "",
    auto_archive: bool = False,
) -> dict[str, Any]:
    request = {
        "name": name.strip(),
        "scope": scope.rstrip("/"),
        "target": target.strip(),
        "next_task_id": next_task_id.strip(),
        "squash": True,
        "waive_diff_budget": bool(waive_diff_budget),
        "waived_by": waived_by.strip() if waive_diff_budget else "",
    }
    if task_id.strip():
        request["task_id"] = task_id.strip()
    if merge_schema_version is not None:
        request["merge_schema_version"] = int(merge_schema_version)
        request["task_outcome"] = task_outcome.strip().lower()
    if expected_head:
        request["expected_head"] = expected_head.strip()
    if acceptance_note:
        request["acceptance_note"] = acceptance_note.strip()
    if auto_archive:
        request["auto_archive"] = True
    return request


def request_hash(request: dict[str, Any]) -> str:
    return _hash(request)


def acceptance_input_error(expected_head: str, acceptance_note: str) -> str:
    """Validate a new acceptance; persisted operations keep their replay contract."""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", expected_head.strip()):
        return "expected_head must be the full 40-character SHA from worker_wip"
    note = acceptance_note.strip()
    if len(note) < 15 or note.casefold() in {"placeholder", "-", "tbd"}:
        return "acceptance_note must contain a meaningful acceptance decision of at least 15 characters"
    return ""


def _operation_id(value: str) -> str:
    return str(uuid.UUID(value))


def _decode_record(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    record = dict(row)
    record["request"] = json.loads(record.pop("request_json"))
    record["result"] = json.loads(record.pop("result_json"))
    record["accepted_admission"] = json.loads(
        record.pop("accepted_admission_json", "{}") or "{}"
    )
    return record


def get_operation_record(operation_id: str) -> dict[str, Any] | None:
    with _conn() as connection:
        row = connection.execute(
            "SELECT * FROM merge_operations WHERE operation_id=?", (operation_id,),
        ).fetchone()
    if not row:
        return None
    record = _decode_record(row)
    record["result"] = _live_operation_result(record)
    from app.ia import merge_receipts

    result = record["result"]
    if (
        merge_receipts.merge_receipt_configured()
        and result.get("operation_state") == "SUCCEEDED"
    ):
        try:
            durable = merge_receipts.get_merge_receipt(operation_id)
            if durable is None or durable != result.get("receipt"):
                raise merge_receipts.MergeReceiptError(
                    "stored success is not bound to its durable receipt"
                )
        except merge_receipts.MergeReceiptError as exc:
            result = copy.deepcopy(result)
            result["operation_state"] = "PARTIAL"
            result["retryable"] = False
            result["error"] = _error(
                "MERGE_RECEIPT_INVALID",
                str(exc),
                operation_id=operation_id,
                details={"exception_type": type(exc).__name__},
            )
            result["next_action"] = _blocking_action(
                "RECONCILE_SAME_OPERATION",
                "The target may be committed, but its durable receipt is missing or invalid.",
                operation_id,
            )
            record["result"] = result
    return record


def _live_operation_result(record: dict[str, Any]) -> dict[str, Any]:
    """Overlay durable progress columns onto the accepted result snapshot."""
    result = copy.deepcopy(record["result"])
    state = str(record.get("state") or result.get("operation_state") or "")
    if state not in {"PENDING", "RUNNING"}:
        return result
    result["operation_state"] = state
    commit_point = str(record.get("commit_point") or result.get("commit_point") or "")
    result["commit_point"] = commit_point
    if commit_point == "REACHED":
        git = dict(result.get("git") or {})
        git["status"] = "REACHED"
        try:
            finalization = json.loads(record.get("finalization_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            finalization = {}
        if isinstance(finalization, dict):
            for field in ("target_before", "target_after"):
                if finalization.get(field):
                    git[field] = finalization[field]
        result["git"] = git
        stage = "post-commit finalization"
    elif str(record.get("finalization_stage") or "") == "PREPARED":
        stage = "Git merge preparation"
    else:
        stage = "test-gate / merge preparation"
    started_at = record.get("started_at")
    elapsed = 0.0
    if started_at:
        try:
            started = datetime.fromisoformat(str(started_at))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (datetime.now(timezone.utc) - started).total_seconds())
        except ValueError:
            pass
    result["progress"] = {"stage": stage, "elapsed_seconds": elapsed}
    return result


def get_operation_result(operation_id: str) -> dict[str, Any] | None:
    record = get_operation_record(operation_id)
    return record["result"] if record else None


def operation_created_target_commit(operation_id: str, commit_sha: str) -> bool:
    """Return whether durable merge evidence binds this operation to this commit."""
    try:
        canonical_id = _operation_id(operation_id)
    except (ValueError, AttributeError):
        return False
    with _conn() as connection:
        row = connection.execute(
            "SELECT commit_point, result_json FROM merge_operations "
            "WHERE operation_id=?",
            (canonical_id,),
        ).fetchone()
    if row is None or row["commit_point"] != "REACHED":
        return False
    try:
        result = json.loads(row["result_json"])
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(result, dict):
        return False
    git = result.get("git")
    if not isinstance(git, dict):
        return False
    return str(git.get("target_after") or "") == commit_sha


def operation_not_found_result(operation_id: str) -> dict[str, Any]:
    error = _error(
        "OPERATION_NOT_FOUND",
        f"merge operation '{operation_id}' not found",
        operation_id=operation_id,
        status=404,
        retryable=True,
    )
    return _base_result(
        operation_id,
        "FAILED",
        error=error,
        next_action=_action(
            "RETRY_SAME_OPERATION",
            "Retry the merge with this same operation_id; do not merge manually.",
        ),
        retryable=True,
    )


def _idempotency_conflict(
    operation_id: str, existing: dict[str, Any], request_digest: str,
) -> dict[str, Any]:
    error = _error(
        "IDEMPOTENCY_CONFLICT",
        "operation_id is already bound to a different merge request",
        operation_id=operation_id,
        status=409,
        details={
            "existing_request_hash": existing["request_hash"],
            "received_request_hash": request_digest,
        },
    )
    result = _base_result(
        operation_id,
        "FAILED",
        target_branch=existing["result"]["git"].get("target_branch", ""),
        worker_branch=existing["accepted_worker_branch"],
        worker_head=existing["accepted_worker_head"],
        error=error,
        next_action=_action(
            "USE_ORIGINAL_REQUEST",
            "Reuse this operation_id only with its original payload.",
        ),
    )
    return result


def _terminal_snapshot_matches(
    row: sqlite3.Row | dict[str, Any], accepted: dict[str, Any],
) -> bool:
    return (
        row["terminal_worker_branch"] == accepted["worker_branch"]
        and row["terminal_worker_head"] == accepted["worker_head"]
        and row["terminal_base_branch"] == accepted["base_branch"]
        and row["terminal_task_id"] == accepted["task_id"]
        and bool(row["terminal_needs_switch"]) == accepted["needs_switch"]
    )


def _blocked_by_active(
    active: dict[str, Any], requested_operation_id: str,
) -> tuple[dict[str, Any], bool, int]:
    """Новый operation_id операции не создал: воркера держит незакрытая предыдущая.

    Возвращается её сохранённый результат, поэтому вызывающий обязан узнать из ПЕРВЫХ
    строк, что смотрит на чужую операцию, а не на свою (иначе он читает старую ветку
    как исход своего мержа). В хранилище ничего не пишется.
    """
    state = active["state"]
    result = active["result"]
    if state in {"PENDING", "RUNNING"}:
        return result, False, 202
    blocking_id = str(result.get("operation_id") or active["operation_id"])
    blocked = {
        **result,
        "next_action": _blocking_action(
            "RESOLVE_BLOCKING_OPERATION",
            f"Operation {requested_operation_id} was NOT created and nothing was merged "
            f"for it: unresolved {state} operation {blocking_id} still holds this worker, "
            f"and this response describes THAT operation.",
            blocking_id,
        ),
    }
    return blocked, False, 200


def get_active_operation_for_session(session_id: str) -> dict[str, Any] | None:
    with _conn() as connection:
        row = connection.execute(
            "SELECT * FROM merge_operations WHERE session_id=? AND resolved_at IS NULL "
            "AND state IN ('PENDING','RUNNING','PARTIAL','UNKNOWN') "
            "ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    return _decode_record(row) if row else None


def _active_operation_result(
    operation_id: str, active: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    result, _created, status = _blocked_by_active(active, operation_id)
    return result, status


def _waiting_jobs(session_id: str) -> list[dict[str, Any]]:
    """The active background jobs that keep a worker in `waiting` (best effort, bounded)."""
    from app.bg_jobs import jobs_holding_waiting

    try:
        return [
            {
                "id": job["id"], "type": job["type"],
                "message": str(job.get("message") or "")[:100],
                "expires_at": job.get("expires_at"),
            }
            for job in jobs_holding_waiting(session_id)[:10]
        ]
    except Exception:
        logger.warning("could not list background jobs of worker %s", session_id, exc_info=True)
        return []


def _busy_worker_result(
    operation_id: str, status: str, session_id: str = "",
) -> tuple[dict[str, Any], int]:
    message = f"Worker is {status}; wait until it is idle, then start a new merge operation."
    details: dict[str, Any] = {"worker_status": status}
    if status == "waiting" and session_id:
        jobs = _waiting_jobs(session_id)
        if jobs:
            details["waiting_on_jobs"] = jobs
            listing = "; ".join(
                f"{job['id']} ({job['type']}, until {job['expires_at']}): {job['message']}"
                for job in jobs
            )
            message += (
                f" It is waiting on {len(jobs)} background job(s): {listing}. "
                "The worker returns to idle when they finish or are cancelled (bg_cancel by the worker)."
            )
    error = _error(
        "WORKER_BUSY",
        message,
        operation_id=operation_id,
        status=409,
        retryable=True,
        details=details,
    )
    return _base_result(
        operation_id,
        "FAILED",
        error=error,
        next_action=_action(
            "WAIT_UNTIL_IDLE_THEN_NEW_OPERATION",
            "Wait until the worker is idle, then retry with a new operation_id.",
        ),
    ), 409


def resolve_operation(
    operation_id: str, *, reason: str, actor: str = "",
) -> tuple[dict[str, Any], int]:
    """Единственный писатель `resolved_at`: человек снял блокировку с разобранной операции.

    Состояние НЕ меняется — оно остаётся записью о том, что произошло. Закрывается только
    блокировка, ровно как это делалось руками через SQL. `UNKNOWN` закрывается лишь здесь
    и никогда автоматически: неизвестный git-исход, закрытый автоматом, — это потерянные
    данные без следа.
    """
    reason = _text(reason, "")
    if not reason:
        error = _error(
            "RESOLUTION_REASON_REQUIRED",
            "reason is required: it is the record of how the outcome was reconciled",
            operation_id=operation_id, status=400,
        )
        return _base_result(
            operation_id, "FAILED", error=error,
            next_action=_action(
                "FIX_INPUT_THEN_RETRY_RESOLUTION",
                "Provide a non-empty reason and call resolve_merge_operation again.",
            ),
        ), 400
    from app import tm
    with tm.active_runtime().operation():
        with _conn() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM merge_operations WHERE operation_id=?", (operation_id,),
            ).fetchone()
            if not row:
                return operation_not_found_result(operation_id), 404
            record = _decode_record(row)
            result = record["result"]
            if record["resolved_at"]:
                return result, 200
            if record["state"] not in {"PARTIAL", "UNKNOWN"}:
                error = _error(
                    "OPERATION_NOT_BLOCKING",
                    f"operation is {record['state']}: only PARTIAL or UNKNOWN block new merges",
                    operation_id=operation_id, status=409,
                )
                return {**result, "error": error}, 409
            now = _now()
            previous_error = result.get("error")
            resolved = {
                key: value for key, value in result.items() if key != "error"
            }
            resolution = {
                "resolved_at": now,
                "reason": reason,
                "actor": actor,
            }
            if previous_error is not None:
                resolution["previous_error"] = previous_error
            resolved.update({
                "resolution": resolution,
                "next_action": _action(
                    "NONE",
                    f"Operation {operation_id} is resolved; new merges for this worker are "
                    f"unblocked. Its state stays {record['state']} as the record of what happened.",
                ),
            })
            connection.execute(
                "DELETE FROM tm_task_reservations WHERE operation_id=?",
                (operation_id,),
            )
            finalization = json.loads(record.get("finalization_json") or "{}")
            final_session_id = str(finalization.get("session_id") or "")
            final_task = finalization.get("task") or {}
            final_task_ref = public_task_ref(final_task) if final_task.get("par_number") else ""
            if final_session_id and final_task_ref:
                session = connection.execute(
                    "SELECT task_id, status FROM sessions WHERE id=?",
                    (final_session_id,),
                ).fetchone()
                if (
                    session is None
                    or session["status"] == "archived"
                    or str(session["task_id"] or "") != final_task_ref
                ):
                    from app import tm

                    tm.release_session_task_binding(connection, final_session_id)
            connection.execute(
                """UPDATE merge_operations
                   SET resolved_at=?, resolution_outcome=?, resolution_actor=?,
                       result_json=?, result_hash=?, updated_at=?
                   WHERE operation_id=? AND resolved_at IS NULL""",
                (now, reason, actor, _json(resolved), _hash(resolved), now, operation_id),
            )
            return resolved, 200


def _admission_evidence(
    admission: dict[str, Any],
    *,
    oracle_status: str,
    mapped_files: list[str] | None = None,
    target_recheck: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = dict(admission.get("target") or {})
    oracle = dict(admission.get("oracle") or {})
    review = dict(admission.get("review") or {})
    evidence = {
        "target": {
            "branch": str(target.get("branch") or ""),
            "sha": str(target.get("sha") or ""),
        },
        "oracle": {
            "source": str(oracle.get("source") or "none"),
            "task_id": str(oracle.get("task_id") or ""),
            "revision": int(oracle.get("revision") or 0),
            "ref": str(oracle.get("ref") or target.get("sha") or ""),
            "hash": str(oracle.get("hash") or ""),
            "status": oracle_status,
        },
        "mapped_files": list(mapped_files or []),
        "target_recheck": target_recheck or {
            "expected": str(target.get("sha") or ""),
            "actual": None,
            "matched": None,
        },
    }
    if oracle.get("source") == "goal_v2":
        from app import goal_merge
        evidence["oracle"].update(goal_merge.result(oracle), status=oracle_status)
    if admission.get("acceptance_decision"):
        evidence["acceptance_decision"] = dict(admission["acceptance_decision"])
    if "task_outcome" in admission:
        evidence["task_outcome"] = admission["task_outcome"]
        evidence["contract"] = admission["contract"]
    if review:
        evidence["review"] = review
    return evidence




def accept_operation_snapshot(
    *,
    operation_id: str,
    request: dict[str, Any],
    accepted: dict[str, Any],
) -> tuple[dict[str, Any], bool, int]:
    """Atomically insert-or-read one operation using a pre-mutation snapshot."""
    digest = request_hash(request)
    fingerprint = _hash({
        "session_id": accepted["session_id"],
        "request": request,
        "worker_branch": accepted["worker_branch"],
        "worker_head": accepted["worker_head"],
        "admission": accepted.get("admission", {}),
    })
    now = _now()
    with _conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing_row = connection.execute(
            "SELECT * FROM merge_operations WHERE operation_id=?", (operation_id,),
        ).fetchone()
        if existing_row:
            existing = _decode_record(existing_row)
            if existing["request_hash"] != digest:
                return _idempotency_conflict(operation_id, existing, digest), False, 409
            state = existing["state"]
            return existing["result"], False, 202 if state in {"PENDING", "RUNNING"} else 200

        active_row = connection.execute(
            """SELECT * FROM merge_operations
               WHERE session_id=? AND resolved_at IS NULL
                 AND state IN ('PENDING','RUNNING','PARTIAL','UNKNOWN')
               ORDER BY created_at DESC LIMIT 1""",
            (accepted["session_id"],),
        ).fetchone()
        if active_row:
            return _blocked_by_active(_decode_record(active_row), operation_id)

        # Unresolved UNKNOWN is covered by the active guard above. Once resolved,
        # its receipt remains available by ID and only a known commit deduplicates
        # a request with a fresh ID.
        terminal_rows = connection.execute(
            """SELECT * FROM merge_operations
               WHERE session_id=? AND request_hash=?
                 AND state IN ('SUCCEEDED','PARTIAL')
                 AND commit_point='REACHED'
               ORDER BY finished_at DESC, created_at DESC""",
            (accepted["session_id"], digest),
        ).fetchall()
        for terminal_row in terminal_rows:
            if _terminal_snapshot_matches(terminal_row, accepted):
                terminal = _decode_record(terminal_row)
                return terminal["result"], False, 200

        target = request["target"] or accepted.get("base_branch", "")
        result = _base_result(
            operation_id,
            "PENDING",
            target_branch=target,
            worker_branch=accepted["worker_branch"],
            worker_head=accepted["worker_head"],
            retryable=True,
        )
        phases = {phase: None for phase in MERGE_PHASES}
        phases.update({
            key: max(0, int(value))
            for key, value in (accepted.get("phase_durations_ms") or {}).items()
            if value is not None
        })
        result["phase_durations_ms"] = phases
        admission = accepted.get("admission", {})
        if admission:
            result["admission"] = _admission_evidence(
                admission,
                oracle_status=(
                    "pending" if admission.get("oracle", {}).get("required")
                    or admission.get("oracle", {}).get("gate")
                    else "not_required"
                ),
            )
        try:
            connection.execute(
                """INSERT INTO merge_operations (
                       operation_id, operation_type, session_id, scope, worker_name,
                       request_json, request_hash, dedupe_fingerprint,
                       accepted_worker_branch, accepted_worker_head,
                       accepted_base_branch, accepted_task_id, accepted_needs_switch,
                       accepted_admission_json,
                       state, commit_point, result_json, result_hash,
                       created_at, updated_at
                   ) VALUES (?, 'merge', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                             'PENDING', 'NOT_REACHED', ?, ?, ?, ?)""",
                (
                    operation_id,
                    accepted["session_id"],
                    request["scope"],
                    request["name"],
                    _json(request),
                    digest,
                    fingerprint,
                    accepted["worker_branch"],
                    accepted["worker_head"],
                    accepted["base_branch"],
                    accepted["task_id"],
                    int(accepted["needs_switch"]),
                    _json(admission),
                    _json(result),
                    _hash(result),
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            active_row = connection.execute(
                """SELECT * FROM merge_operations
                   WHERE session_id=? AND resolved_at IS NULL
                     AND state IN ('PENDING','RUNNING','PARTIAL','UNKNOWN')
                   ORDER BY created_at DESC LIMIT 1""",
                (accepted["session_id"],),
            ).fetchone()
            if not active_row:
                raise
            return _blocked_by_active(_decode_record(active_row), operation_id)
    return result, True, 202


def _reopen_for_finalization(operation_id: str) -> bool:
    """CAS a PARTIAL operation whose DB stage is still pending back into the runner."""
    with _conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """UPDATE merge_operations SET state='PENDING', owner_token='', updated_at=?
               WHERE operation_id=? AND state='PARTIAL' AND resolved_at IS NULL
                 AND commit_point='REACHED' AND finalization_stage='PENDING'""",
            (_now(), operation_id),
        )
        return cursor.rowcount == 1


def claim_operation(operation_id: str, owner_token: str) -> bool:
    with _conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT result_json,created_at FROM merge_operations "
            "WHERE operation_id=? AND state='PENDING'",
            (operation_id,),
        ).fetchone()
        if not row:
            return False
        result = json.loads(row["result_json"])
        result["operation_state"] = "RUNNING"
        result["next_action"] = _action(
            "CHECK_SAME_OPERATION",
            f"Merge operation {operation_id} is running; call merge_worker again with "
            "the original payload (including task_outcome, next_task_id, target, and "
            "waive_diff_budget). If the payload differs, the server rejects it as a "
            "different merge request; do not merge manually.",
        )
        now = _now()
        phases = {phase: None for phase in MERGE_PHASES}
        phases.update(result.get("phase_durations_ms") or {})
        if phases.get("queue") is None:
            try:
                created = datetime.fromisoformat(str(row["created_at"]))
                started = datetime.fromisoformat(now)
                phases["queue"] = max(0, round((started - created).total_seconds() * 1000))
            except (TypeError, ValueError):
                phases["queue"] = 0
        result["phase_durations_ms"] = phases
        cursor = connection.execute(
            """UPDATE merge_operations
               SET state='RUNNING', owner_token=?, result_json=?, result_hash=?,
                   started_at=COALESCE(started_at, ?), updated_at=?
               WHERE operation_id=? AND state='PENDING'""",
            (owner_token, _json(result), _hash(result), now, now, operation_id),
        )
        return cursor.rowcount == 1


def save_prepared_finalization(operation_id: str, payload: dict[str, Any]) -> None:
    """Write the pre-Git journal. Runs under the repo lock, before any ref moves."""
    with _conn() as connection:
        connection.execute(
            "UPDATE merge_operations SET finalization_stage='PREPARED', "
            "finalization_json=?, updated_at=? WHERE operation_id=?",
            (_json({**payload, "stage": "PREPARED"}), _now(), operation_id),
        )


def checkpoint_merge_commit(operation_id: str, payload: dict[str, Any]) -> None:
    """The FIRST SQLite mutation after Git. Nothing else may write before it.

    Task links, payment, session lifecycle and YouGile all depend on this row saying
    that the commit exists. Writing any of them first would leave the durable record
    claiming the merge never happened.
    """
    with _conn() as connection:
        cursor = connection.execute(
            "UPDATE merge_operations SET commit_point='REACHED', "
            "finalization_stage='PENDING', finalization_json=?, updated_at=? "
            "WHERE operation_id=?",
            (_json({**payload, "stage": "PENDING"}), _now(), operation_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                f"merge operation '{operation_id}' vanished before its commit checkpoint"
            )


def mark_finalization_applied(
    operation_id: str, payload: dict[str, Any], *, connection: sqlite3.Connection,
) -> None:
    """Checkpoint the tracker with its binding transaction, before switching branches."""
    connection.execute(
        "UPDATE merge_operations SET finalization_stage='APPLIED', "
        "finalization_json=?, updated_at=? WHERE operation_id=? AND session_id=? "
        "AND commit_point='REACHED' AND finalization_stage='PENDING'",
        (_json({**payload, "stage": "APPLIED"}), _now(), operation_id, payload["session_id"]),
    )


def _repo_for_scope(scope: str) -> str:
    return scope.rstrip("/")


def reconcile_prepared_commit(record: dict[str, Any]) -> dict[str, Any] | None:
    """Ask the repository whether the lost checkpoint's commit exists.

    Evidence, not inference: exactly one commit in the first-parent range, its parent is
    the recorded `target_before`, its tree is the tree computed before the merge, and it
    carries this operation's own trailer. Anything else stays UNKNOWN — an unexpected
    target is foreign history, not a checkpoint we may claim.
    """
    import subprocess

    payload = json.loads(record["finalization_json"] or "{}")
    if not payload:
        return None
    repo = _repo_for_scope(record["scope"])
    target_before = payload.get("target_before") or ""
    target_branch = payload.get("target_branch") or ""
    operation_id = record["operation_id"]
    if not repo or not target_before or not target_branch:
        return None

    def git(*args: str) -> tuple[int, str]:
        done = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True,
        )
        return done.returncode, done.stdout.strip()

    code, head = git("rev-parse", target_branch)
    if code != 0:
        return None
    if head == target_before:
        return {"reached": False, "payload": payload}
    code, listing = git(
        "rev-list", "--first-parent", f"{target_before}..{target_branch}",
    )
    if code != 0:
        return None
    commits = [line for line in listing.splitlines() if line]
    if len(commits) != 1 or commits[0] != head:
        return None
    code, parent = git("rev-parse", f"{head}^")
    if code != 0 or parent != target_before:
        return None
    code, tree = git("rev-parse", f"{head}^{{tree}}")
    expected_tree = payload.get("expected_tree") or ""
    if code != 0 or (expected_tree and tree != expected_tree):
        return None
    code, body = git("log", "-1", "--format=%B", head)
    if code != 0:
        return None
    trailers = subprocess.run(
        ["git", "interpret-trailers", "--parse"], input=body,
        cwd=repo, capture_output=True, text=True,
    )
    if trailers.returncode != 0:
        return None
    marker = f"Orchestra-Operation: {operation_id}"
    if [line.strip() for line in trailers.stdout.splitlines()].count(marker) != 1:
        return None
    from app.workspace import _parse_merged_commits

    payload["target_after"] = head
    payload["commits"] = _parse_merged_commits(repo, target_before, head)
    payload["stage"] = "PENDING"
    return {"reached": True, "payload": payload, "target_after": head}


def _session_snapshot(session_id: str) -> dict[str, Any]:
    row = get_session(session_id)
    if not row or row.get("status") == "archived":
        raise RuntimeError(f"session '{session_id}' not found")
    from app.workspace import inspect_worktree_identity

    branch, head = inspect_worktree_identity(row.get("worktree_path") or "")
    return {
        "session_id": row["id"],
        "name": row["name"],
        "scope": (row.get("scope") or "").rstrip("/"),
        "base_branch": row.get("base_branch") or "",
        "worker_branch": branch,
        "worker_head": head,
        "task_id": str(row.get("task_id") or ""),
        "needs_switch": bool(row.get("needs_switch")),
        "worktree_path": row.get("worktree_path") or "",
        "backend_type": row.get("backend_type") or "",
        "is_orchestrator": bool(row.get("is_orchestrator")),
    }


def _target_head(worktree_path: str, target_branch: str) -> str:
    from app.workspace import WorktreeRemovalError, bounded_git_env

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", f"{target_branch}^{{commit}}"],
            cwd=worktree_path, env=bounded_git_env(worktree_path), capture_output=True, text=True,
            timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, WorktreeRemovalError) as exc:
        raise ValueError(f"cannot resolve merge target {target_branch}: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise ValueError(f"cannot resolve merge target {target_branch}: {detail}")
    return proc.stdout.strip()


def _worker_head(worktree_path: str) -> str:
    from app.workspace import WorktreeRemovalError, bounded_git_env

    try:
        env = bounded_git_env(worktree_path)
    except WorktreeRemovalError as exc:
        raise ValueError(f"cannot resolve worker HEAD: {exc}") from exc
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=worktree_path, env=env, capture_output=True, text=True, timeout=15, check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise ValueError(f"cannot resolve worker HEAD: {detail}")
    return proc.stdout.strip()






def _review_for_snapshot(accepted: dict[str, Any], request: dict[str, Any]) -> dict:
    from app.work_review import assignment, summarize_review
    scope = str(request.get("scope") or accepted.get("scope") or "").rstrip("/")
    task_id = str(accepted.get("task_id") or "")
    if assignment(scope, str(accepted["session_id"]), task_id) is None:
        return {}
    return summarize_review(scope=scope, session_id=str(accepted["session_id"]),
                            task_id=task_id, worktree=accepted["worktree_path"],
                            worker_head=str(accepted["worker_head"]))


def _merge_task_oracle(session_id: str, bound_ref: str, request: dict) -> dict:
    from app import acceptance

    if not bound_ref and request.get("task_id"):
        return acceptance.task_oracle_for_session(session_id, explicit_ref=request["task_id"])
    return acceptance.task_oracle_for_session(session_id)


def _prepare_admission_snapshot(
    accepted: dict[str, Any], request: dict[str, Any],
) -> dict[str, Any]:
    from app import acceptance
    from app.merge_test_gate import changed_paths

    target_branch = request.get("target") or accepted.get("base_branch") or "main"
    if not Path(accepted["worktree_path"]).is_dir():
        # Compatibility for callers whose worktree identity seam is explicitly mocked.
        # A real missing worktree cannot reach here: `_session_snapshot` inspects Git first.
        return {
            "target": {"branch": target_branch, "sha": ""},
            "oracle": {
                "source": "none", "task_id": str(accepted.get("task_id") or ""),
                "revision": 0, "ref": "", "hash": "", "command": "",
                "required": False, "manifest": [],
            },
        }
    target_sha = _target_head(accepted["worktree_path"], target_branch)
    changed = changed_paths(
        accepted["worktree_path"],
        target_ref=target_branch,
        target_sha=target_sha,
    )
    if changed is None:
        raise ValueError("cannot derive target-relative merge paths")
    review = _review_for_snapshot(accepted, request)
    nested_behavioral = target_branch not in {"main", "master"} and any(
        path.startswith("app/") or path.startswith("tests/")
        for path in changed
    )
    try:
        task_oracle = _merge_task_oracle(accepted["session_id"], accepted.get("task_id", ""), request)
    except acceptance.AcceptanceCommandError as exc:
        if exc.reason != "unsupported_oracle_version":
            raise
        from app import goal_merge
        task_oracle = goal_merge.admit(accepted, review.get("task_run_id", ""))
    required = bool(task_oracle.get("required"))
    if nested_behavioral and not required:
        raise acceptance.AcceptanceCommandError(
            "oracle_missing",
            "nested behavioral merge requires an authoritative task oracle",
        )
    if "goal" in task_oracle:
        oracle = task_oracle["goal"]
    elif required:
        oracle = acceptance.pin_task_oracle(
            task_id=str(task_oracle.get("task_id") or accepted.get("task_id") or ""),
            revision=int(task_oracle.get("revision") or 0),
            command=str(task_oracle.get("command") or ""),
            manifest_paths=list(task_oracle.get("manifest_paths") or []),
            updated_by=dict(task_oracle.get("updated_by") or {}),
            target_ref=target_branch,
            target_sha=target_sha,
            worktree_path=accepted["worktree_path"],
        )
        oracle["required"] = True
    elif task_oracle.get("command"):
        oracle = {
            "source": "legacy_task",
            "task_id": str(task_oracle.get("task_id") or accepted.get("task_id") or ""),
            "revision": 0,
            "ref": target_sha,
            "hash": _hash({
                "source": "legacy_task",
                "task_id": task_oracle.get("task_id"),
                "ref": target_sha,
                "command": task_oracle.get("command"),
            }),
            "command": str(task_oracle["command"]),
            "required": False,
            "manifest": [],
        }
    else:
        oracle = {
            "source": "none",
            "task_id": str(accepted.get("task_id") or ""),
            "revision": 0,
            "ref": target_sha,
            "hash": "",
            "command": "",
            "required": False,
            "manifest": [],
        }
    return {
        "target": {"branch": target_branch, "sha": target_sha},
        "oracle": oracle,
        **({"contract": task_oracle["contract"]} if "contract" in task_oracle else {}),
        "review": review,
    }




def _verify_accepted_snapshot(record: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    try:
        current = _session_snapshot(record["session_id"])
    except Exception as exc:
        return None, err_text(exc)
    expected = {
        "name": record["worker_name"],
        "scope": record["scope"],
        "worker_branch": record["accepted_worker_branch"],
        "worker_head": record["accepted_worker_head"],
        "base_branch": record["accepted_base_branch"],
        "task_id": record["accepted_task_id"],
        "needs_switch": bool(record["accepted_needs_switch"]),
    }
    # Обе стороны называются явно: один голый список полей не говорит, что именно
    # разъехалось, и читатель отказа не знает, что чинить (V-575).
    mismatches = [
        f"{key} (accepted {value!r}, now {current.get(key)!r})"
        for key, value in expected.items() if current.get(key) != value
    ]
    admission = record.get("accepted_admission") or {}
    decision = admission.get("acceptance_decision")
    if decision:
        from app.work_review import assignment
        run = assignment(current["scope"], record["session_id"], str(current.get("task_id") or ""))
        if not run or run["receipt_id"] != decision.get("task_run_id") or run["status"] != "requested":
            mismatches.append("task_run")
    if (admission.get("oracle") or {}).get("source") == "goal_v2":
        from app import goal_merge
        try:
            fresh = goal_merge.admit(current, (decision or {}).get("task_run_id", ""))
            if (fresh["goal"] != admission["oracle"] or fresh["contract"] != admission.get("contract")
                    or admission.get("task_outcome") not in {"continue", "complete"}):
                mismatches.append("goal evidence")
        except ValueError:
            mismatches.append("invalid goal evidence")
    elif admission.get("contract") and not mismatches:
        try:
            oracle = _merge_task_oracle(record["session_id"], record["accepted_task_id"], record["request"])
            if oracle.get("contract") != admission["contract"]:
                mismatches.append("acceptance contract")
        except ValueError:
            mismatches.append("invalid acceptance contract")
    if mismatches:
        return current, f"session identity changed before merge: {', '.join(mismatches)}"
    status = _current_session_status(record["session_id"])
    if status and status != "idle":
        return current, f"worker_busy:{status}"
    return current, ""


def _replay_drift(record: dict[str, Any]) -> dict[str, Any] | None:
    """Отказ, если повтор operation_id пришёл к УЕХАВШЕМУ воркеру; иначе None.

    Fail-closed в обе стороны: расхождение — отказ, и невозможность опросить воркер —
    тоже отказ. «Не смог проверить» не имеет права читаться как «всё хорошо».
    """
    if (
        record.get("state") == "SUCCEEDED"
        and isinstance(record.get("result"), dict)
        and isinstance(record["result"].get("archive"), dict)
        and record["result"]["archive"].get("status") == "ARCHIVED"
    ):
        row = get_session(record["session_id"])
        if row is None or row.get("status") == "archived":
            return None
    operation_id = record["operation_id"]
    try:
        current = _session_snapshot(record["session_id"])
    except Exception as exc:
        detail = (
            f"Cannot verify that the worker is still where this operation was accepted: "
            f"{err_text(exc)}"
        )
        error = _error(
            "REPLAY_VERIFICATION_FAILED", detail, operation_id=operation_id,
            status=409, details={"exception_type": type(exc).__name__},
        )
        return _base_result(
            operation_id,
            "FAILED",
            target_branch=record["result"]["git"].get("target_branch", ""),
            worker_branch=record["accepted_worker_branch"],
            worker_head=record["accepted_worker_head"],
            error=error,
            next_action=_action(
                "VERIFY_WORKER_THEN_NEW_OPERATION",
                "Check the worker's actual branch and unmerged commits (worker_wip), "
                "then start a new operation with a fresh operation_id.",
            ),
        )

    accepted_branch = record["accepted_worker_branch"]
    accepted_head = record["accepted_worker_head"]
    if (
        current["worker_branch"] == accepted_branch
        and current["worker_head"] == accepted_head
    ):
        return None
    # Успешный мерж САМ двигает воркера (worktree сбрасывается на target). Сверять его
    # после этого с точкой ПРИЁМА — значит объявлять собственную работу дрейфом. Точка
    # сравнения для завершённой операции — состояние, в котором она его оставила.
    if record["finished_at"] and _terminal_snapshot_matches(record, current):
        return None

    detail = (
        f"This operation was accepted for branch {accepted_branch} at "
        f"{accepted_head or '(unknown)'}, but the worker is now on branch "
        f"{current['worker_branch']} at {current['worker_head']}. The stored result "
        f"describes the earlier branch and says nothing about the worker's current commits."
    )
    error = _error(
        "REPLAY_WORKER_MOVED", detail, operation_id=operation_id, status=409,
        details={
            "exception_type": "ReplayWorkerMoved",
            "accepted_worker_branch": accepted_branch,
            "accepted_worker_head": accepted_head,
            "actual_worker_branch": current["worker_branch"],
            "actual_worker_head": current["worker_head"],
        },
    )
    return _base_result(
        operation_id,
        "FAILED",
        target_branch=record["result"]["git"].get("target_branch", ""),
        worker_branch=current["worker_branch"],
        worker_head=current["worker_head"],
        error=error,
        next_action=_action(
            "VERIFY_WORKER_THEN_NEW_OPERATION",
            f"Check what is unmerged on {current['worker_branch']} (worker_wip), then "
            f"start a new operation with a fresh operation_id.",
        ),
    )


def _link_status(items: Any) -> tuple[str, dict[str, Any], list[str], list[str]]:
    """Разложить исходы привязки на провалы и предупреждения.

    «Номер не существует» — про ИСТОРИЮ: номер уже в коммите, чинить нечего, и провалом
    он делает ветку непригодной навсегда. «Номер есть, но привязка не удалась» — про
    СОСТОЯНИЕ (исключение, недоступная БД задач), там повтор может помочь, и это провал.
    Отличаются по маркеру `reason` из `tm.link_commits_to_task`; ответ без маркера
    (старый сервер) считается провалом — консервативно.
    """
    if not isinstance(items, dict) or not items:
        return "NOT_RUN", {}, [], []
    normalized: dict[str, Any] = {}
    successes = 0
    failures: list[str] = []
    warnings: list[str] = []
    for task_ref, info in items.items():
        normalized[str(task_ref)] = info
        ok = isinstance(info, dict) and bool(info.get("ok") or info.get("id"))
        if ok:
            successes += 1
            continue
        detail = info.get("error") if isinstance(info, dict) else "invalid link result"
        text = f"{task_ref}: {_text(detail, 'link failed without detail')}"
        if isinstance(info, dict) and info.get("reason") == "TASK_NOT_FOUND":
            warnings.append(text)
        else:
            failures.append(text)
    if failures:
        return ("PARTIAL" if successes else "FAILED"), normalized, failures, warnings
    if warnings:
        return "WARNED", normalized, [], warnings
    return "SUCCEEDED", normalized, [], []


def _classify_failure(raw: dict[str, Any], message: str) -> tuple[str, dict[str, Any], dict[str, str]]:
    lower = message.lower()
    details: dict[str, Any] = {
        "upstream_state": raw.get("state"),
        "normalization": "LEGACY_UPSTREAM_ERROR",
    }
    if raw.get("code") == "MERGE_CONTRACT_CHANGED":
        return "MERGE_CONTRACT_CHANGED", details, _action(
            "REVERIFY_TASK", "Verify the current task contract before starting a new merge.",
        )
    if raw.get("code") == "TARGET_HEAD_CHANGED":
        details["target_recheck"] = raw.get("target_recheck") or {}
        return "TARGET_HEAD_CHANGED", details, _action(
            "REFRESH_TARGET_THEN_NEW_OPERATION",
            "Target moved after admission; start a fresh merge operation.",
        )
    if raw.get("conflicts"):
        details["paths"] = list(raw["conflicts"])
        return "CONFLICT", details, _action(
            "RESOLVE_ON_WORKER_THEN_NEW_OPERATION",
            "Resolve and commit the conflict on the worker branch, then start a new operation; do not merge the target manually.",
        )
    if raw.get("code") == "NO_COMMITS_MERGED":
        if "target working tree is dirty" in lower:
            details["paths_text"] = message
            if isinstance(raw.get("overlapping_paths"), list):
                details["overlapping_paths"] = list(raw["overlapping_paths"])
            if raw.get("target_unrelated_dirty_count") is not None:
                details["target_unrelated_dirty_count"] = int(raw["target_unrelated_dirty_count"])
            return "NO_COMMITS_MERGED", details, _action(
                "CLEAN_TARGET_THEN_NEW_OPERATION",
                "Clean the target worktree, then start a new merge operation.",
            )
        return "NO_COMMITS_MERGED", details, _action(
            "CHECK_WORKER_THEN_NEW_OPERATION",
            "No commits reached the target branch; verify the worker branch before retrying.",
        )
    if "diff too large" in lower:
        return "DIFF_TOO_LARGE", details, _action(
            "WAKE_PARENT",
            "Use send_message to wake the parent orchestrator and ask it to review the "
            "diff limit; only the orchestrator can retry with waive_diff_budget=True. "
            "Keep the worker branch intact.",
        )
    next_action = raw.get("next_action")
    if (
        "session has no bound task" in lower
        and isinstance(next_action, dict)
        and next_action.get("message")
    ):
        return "SESSION_HAS_NO_BOUND_TASK", details, {
            "code": str(next_action.get("code") or "ASSIGN_TASK"),
            "message": _text(next_action.get("message"), "Assign a task before merging."),
        }
    if raw.get("code") == "TARGET_DIRTY" or "target working tree is dirty" in lower:
        details["paths_text"] = message
        if isinstance(raw.get("overlapping_paths"), list):
            details["overlapping_paths"] = list(raw["overlapping_paths"])
        if raw.get("target_unrelated_dirty_count") is not None:
            details["target_unrelated_dirty_count"] = int(raw["target_unrelated_dirty_count"])
        return "TARGET_DIRTY", details, _action(
            "CLEAN_TARGET_THEN_NEW_OPERATION",
            "Clean the target worktree, then start a new merge operation.",
        )
    if "worker working tree is dirty" in lower:
        details["paths_text"] = message
        return "WORKER_DIRTY", details, _action(
            "COMMIT_WORKER_THEN_NEW_OPERATION",
            "Commit or discard the listed worker changes, then start a new merge operation.",
        )
    if "worker is running" in lower:
        return "BUSY", details, _action(
            "WAIT_UNTIL_IDLE_THEN_NEW_OPERATION",
            "Wait for the worker to become idle, then start a new merge operation.",
        )
    if "worker is waiting" in lower:
        return "WAITING", details, _action(
            "FINISH_WAIT_THEN_NEW_OPERATION",
            "Finish the worker wait state, then start a new merge operation.",
        )
    if "rollback" in lower:
        return "ROLLBACK_FAILED", details, _action(
            "RECONCILE_SAME_OPERATION",
            "Keep the worker quarantined and reconcile this operation; do not merge manually.",
        )
    if "target branch" in lower and ("does not exist" in lower or "missing" in lower):
        return "TARGET_MISSING", details, _action(
            "FIX_TARGET_THEN_NEW_OPERATION",
            "Restore or select a valid target branch, then start a new operation.",
        )
    if "identity changed" in lower or "head changed" in lower or "branch changed" in lower:
        return "SESSION_IDENTITY_CHANGED", details, _action(
            "INSPECT_WORKER_THEN_NEW_OPERATION",
            "Check the worker's actual branch and HEAD (worker_wip), then start a new "
            "operation WITHOUT operation_id: admission re-pins identity from the worktree. "
            "worker_wip only reads Git, so repeating this same operation_id cannot help.",
        )
    return "LEGACY_UPSTREAM_ERROR", details, _action(
        "FIX_AND_START_NEW_OPERATION",
        "Fix the reported pre-merge failure, then start a new operation.",
    )


def normalize_merge_result(
    operation_id: str,
    raw: Any,
    request: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        error = _error(
            "UNKNOWN_OUTCOME",
            f"Invalid merge outcome: {type(raw).__name__}",
            operation_id=operation_id,
            outcome_unknown=True,
            details={"exception_type": "InvalidMergeOutcome"},
        )
        result = _base_result(
            operation_id, "UNKNOWN", error=error, commit_point="UNKNOWN",
            next_action=_action(
                "RECONCILE_SAME_OPERATION",
                "Check and reconcile this operation; do not merge manually.",
            ),
        )
        result["git"]["status"] = "UNKNOWN"
        return result

    # A successful response with an unchanged target and no transferred commits is
    # not a merge. Keep this invariant here as well as in the route: operation results
    # can come from an older server or a resumed runner, and neither may close a task.
    no_commits_merged = (
        raw.get("target_before")
        and raw.get("target_before") == raw.get("target_after")
        and int(raw.get("commits_merged") or 0) == 0
        and not raw.get("conflicts")
        and raw.get("code") != "MERGE_CONTRACT_CHANGED"
    )
    if no_commits_merged:
        raw = {
            **raw,
            "ok": False,
            "state": "failed",
            "commit_point": "not_reached",
            "code": "NO_COMMITS_MERGED",
            "error": raw.get("error") or "merge produced no new commits",
        }

    raw_state = str(raw.get("state") or ("merged" if raw.get("ok") else "failed"))
    raw_point = str(raw.get("commit_point") or "unknown")
    commit_point = {
        "target_committed": "REACHED",
        "not_reached": "NOT_REACHED",
        "rolled_back": "NOT_REACHED",
        "unknown": "UNKNOWN",
    }.get(raw_point, "UNKNOWN")
    message = _text(raw.get("error"), "merge failed without an error detail")
    conflicts = raw.get("conflicts") if isinstance(raw.get("conflicts"), list) else []
    if raw.get("ok"):
        git_status = "SUCCEEDED"
    elif raw_state == "conflict" or conflicts:
        git_status = "CONFLICT"
    elif raw.get("code") == "NO_COMMITS_MERGED":
        git_status = "FAILED"
    elif raw.get("code") == "TARGET_DIRTY" or "working tree is dirty" in message.lower():
        git_status = "DIRTY"
    elif commit_point == "UNKNOWN":
        git_status = "UNKNOWN"
    elif commit_point == "REACHED":
        # Post-commit stages may set the aggregate outcome to false, but Git has
        # already committed at this point and must not be reported as failed.
        git_status = "SUCCEEDED"
    else:
        git_status = "FAILED"

    finalization = raw.get("finalization")
    linked_tasks = raw.get("linked_tasks")
    if (
        not linked_tasks
        and isinstance(finalization, dict)
        and finalization.get("links")
    ):
        linked_tasks = finalization["links"]
    link_status, link_items, link_failures, link_warnings = _link_status(linked_tasks)
    lifecycle = raw.get("lifecycle_status")
    lifecycle_status = (
        "SUCCEEDED" if isinstance(lifecycle, dict) and lifecycle.get("ok")
        else "FAILED" if isinstance(lifecycle, dict)
        else "NOT_RUN"
    )
    if not request.get("next_task_id"):
        next_status = "NOT_REQUESTED"
    else:
        switch = raw.get("switch")
        task_status = raw.get("task_status")
        next_status = (
            "SUCCEEDED"
            if isinstance(switch, dict) and switch.get("ok")
            and isinstance(task_status, dict) and task_status.get("ok")
            else "FAILED"
        )

    stage_failures: list[tuple[str, str]] = []
    if link_failures:
        stage_failures.append(("TASK_LINK_PARTIAL", "; ".join(link_failures)))
    if lifecycle_status == "FAILED":
        stage_failures.append((
            "LIFECYCLE_FAILED",
            _text(lifecycle.get("error") if isinstance(lifecycle, dict) else "", "lifecycle persistence failed"),
        ))
    if next_status == "FAILED":
        switch = raw.get("switch") if isinstance(raw.get("switch"), dict) else {}
        task_status = raw.get("task_status") if isinstance(raw.get("task_status"), dict) else {}
        stage_failures.append((
            "NEXT_TASK_FAILED",
            _text(switch.get("error") or task_status.get("error"), "next-task transition failed"),
        ))

    warnings: list[dict[str, str]] = [
        {"code": "TASK_LINK_NOT_FOUND", "message": text} for text in link_warnings
    ]
    primary_failures = [item for item in stage_failures if item[0] not in SECONDARY_STAGES]
    warnings += [
        {"code": code, "message": detail}
        for code, detail in stage_failures if code in SECONDARY_STAGES
    ]

    error: dict[str, Any] | None = None
    next_action = _action("NONE", "Merge operation completed; no retry is required.")
    retryable = False
    if commit_point == "UNKNOWN" or raw_state == "partial" and raw_point == "unknown":
        state = "UNKNOWN"
        unknown_code = "ROLLBACK_FAILED" if "rollback" in message.lower() else "UNKNOWN_OUTCOME"
        error = _error(
            unknown_code, message, operation_id=operation_id,
            status=raw.get("_http_status"), outcome_unknown=True,
            details={"upstream_state": raw_state, "commit_point": raw_point},
        )
        next_action = _blocking_action(
            "RECONCILE_SAME_OPERATION",
            "Reconcile this operation before any retry; do not merge manually.",
            operation_id,
        )
    elif raw_state == "partial" or commit_point == "REACHED" and (not raw.get("ok") or primary_failures):
        state = "PARTIAL"
        code, detail = primary_failures[0] if primary_failures else ("POST_COMMIT_PARTIAL", message)
        error = _error(
            code, detail, operation_id=operation_id,
            status=raw.get("_http_status"),
            details={"failed_stages": [item[0] for item in stage_failures]},
        )
        next_action = _blocking_action(
            "FINALIZE_SAME_OPERATION",
            "Finalize this operation; do not manually apply the Git merge. "
            "Verifying the merged artifact is expected — check the target branch and "
            "worker_wip before reporting this task done.",
            operation_id,
        )
    elif raw.get("ok") and not primary_failures:
        state = "SUCCEEDED"
        if warnings:
            next_action = _action(
                "REVIEW_WARNINGS_OUTSIDE_MERGE",
                "Merge committed; no merge retry is required. Handle these outside the merge: "
                + "; ".join(warning["message"] for warning in warnings),
            )
    else:
        state = "FAILED"
        code, details, next_action = _classify_failure(raw, message)
        error = _error(
            code, message, operation_id=operation_id,
            status=raw.get("_http_status"), details=details,
        )

    if isinstance(finalization, dict) and finalization.get("stage") == "PENDING":
        # DB-стадия не доехала, но коммит есть и журнал его описывает: это чинится
        # повтором ТОГО ЖЕ operation_id и никогда вторым мержем.
        retryable = True

    result = {
        "schema_version": 1,
        "operation_id": operation_id,
        "operation_state": state,
        "retryable": retryable,
        "commit_point": commit_point,
        "git": {
            "status": git_status,
            "target_branch": str(raw.get("target_branch") or request.get("target") or ""),
            "target_before": raw.get("target_before") or None,
            "target_after": raw.get("target_after") or None,
            "worker_branch": str(raw.get("worker_branch") or raw.get("branch") or ""),
            "worker_head": raw.get("worker_head") or None,
            "conflicts": conflicts,
            "commits_merged": int(raw.get("commits_merged") or 0),
            "diff_insertions": raw.get("diff_insertions"),
            "diff_excluded_insertions": raw.get("diff_excluded_insertions"),
            # Класс дрейфа личности и запиннённый HEAD: поля ДОБАВЛЯЮТСЯ, старые не меняются,
            # поэтому старый читатель их просто не заметит.
            "head_drift": str(raw.get("head_drift") or "SAME"),
            "worker_head_pinned": raw.get("worker_head_pinned") or None,
        },
        "task_links": {"status": link_status, "items": link_items},
        "lifecycle": {"status": lifecycle_status},
        "next_task": {"status": next_status},
        "error": error,
        # Поле ДОБАВЛЯЕТСЯ: то, что не меняет состояние операции, но исчезнуть молча не
        # имеет права. Старый читатель его не заметит.
        "warnings": warnings,
        "next_action": next_action,
    }
    if raw.get("target_unrelated_dirty_count") is not None:
        result["git"]["target_unrelated_dirty_count"] = int(raw["target_unrelated_dirty_count"])
    for warning in raw.get("warnings") or []:
        if isinstance(warning, dict) and warning.get("code"):
            result["warnings"].append(warning)
    if isinstance(finalization, dict):
        result["finalization"] = finalization
    if isinstance(raw.get("receipt"), dict):
        result["receipt"] = copy.deepcopy(raw["receipt"])
    if state == "PARTIAL" and raw.get("code") == "MERGE_CONTRACT_CHANGED":
        _require_reverification(result)
    return result


def _require_reverification(result: dict) -> None:
    result["retryable"] = False
    result["error"] = _error(
        "MERGE_CONTRACT_CHANGED",
        "Git integration succeeded but verification does not cover the current task contract.",
        operation_id=result["operation_id"],
    )
    result["next_action"] = _blocking_action(
        "REVERIFY_TASK",
        "Reconcile the landed commit and re-verify the revised task before completion.",
        result["operation_id"],
    )


def _hub_archive_action(record: dict, result: dict, terminal: dict) -> dict:
    """Expose conditional archive only for a finalized exact accepted Hub task."""
    if (result.get("archive") or {}).get("status") == "ARCHIVED":
        return {}
    request = record["request"]
    git = result.get("git") or {}
    if (result.get("operation_state") != "SUCCEEDED" or result.get("error")
            or result.get("commit_point") != "REACHED"
            or git.get("status") != "SUCCEEDED"
            or request.get("merge_schema_version") != 2
            or request.get("task_outcome") != "complete" or request.get("next_task_id")
            or not record.get("accepted_task_id")
            or terminal.get("session_id") != record["session_id"]
            or terminal.get("name") != record["worker_name"]
            or terminal.get("scope") != record["scope"]
            or terminal.get("task_id") or not terminal.get("needs_switch")
            or terminal.get("worker_branch") != record["accepted_worker_branch"]
            or terminal.get("worker_head") != record["accepted_worker_head"]
            or git.get("worker_head") != record["accepted_worker_head"]
            or request.get("expected_head") != record["accepted_worker_head"]
            or (result.get("finalization") or {}).get("stage") != "APPLIED"):
        return {}
    from app.turn_signals import hub_completion_action

    action = hub_completion_action({**terminal, "id": terminal["session_id"]}, merged=True)
    if action:
        action["operation_id"] = record["operation_id"]
        action["accepted_head"] = record["accepted_worker_head"]
    return action


def finish_operation(
    operation_id: str,
    owner_token: str,
    result: dict[str, Any],
    terminal: dict[str, Any] | None,
) -> bool:
    state = result["operation_state"]
    if state not in TERMINAL_STATES:
        raise ValueError(f"cannot finish operation in state {state}")
    terminal = terminal or {}
    finalization = result.get("finalization")
    now = _now()
    with _conn() as connection:
        current = connection.execute(
            "SELECT * FROM merge_operations WHERE operation_id=? "
            "AND state='RUNNING' AND owner_token=?",
            (operation_id, owner_token),
        ).fetchone()
        if current:
            stored_result = json.loads(current["result_json"])
            phases = {phase: None for phase in MERGE_PHASES}
            phases.update(stored_result.get("phase_durations_ms") or {})
            result["phase_durations_ms"] = phases
            action = _hub_archive_action(_decode_record(current), result, terminal)
            if action:
                result["next_action"] = action
        cursor = connection.execute(
            """UPDATE merge_operations
               SET state=?, commit_point=?, result_json=?, result_hash=?,
                   terminal_worker_branch=?, terminal_worker_head=?,
                   terminal_base_branch=?, terminal_task_id=?, terminal_needs_switch=?,
                   finalization_stage=COALESCE(?, finalization_stage),
                   finalization_json=COALESCE(?, finalization_json),
                   finished_at=?, updated_at=?, owner_token=''
               WHERE operation_id=? AND state='RUNNING' AND owner_token=?""",
            (
                state,
                result["commit_point"],
                _json(result),
                _hash(result),
                terminal.get("worker_branch", ""),
                terminal.get("worker_head", ""),
                terminal.get("base_branch", ""),
                terminal.get("task_id", ""),
                int(bool(terminal.get("needs_switch"))),
                finalization.get("stage") if isinstance(finalization, dict) else None,
                _json(finalization) if isinstance(finalization, dict) else None,
                now,
                now,
                operation_id,
                owner_token,
            ),
        )
        return cursor.rowcount == 1


def _unknown_from_record(record: dict[str, Any], message: str, *, exception_type: str) -> dict[str, Any]:
    result = record["result"]
    result["operation_state"] = "UNKNOWN"
    result["commit_point"] = "UNKNOWN"
    result["retryable"] = False
    result["git"]["status"] = "UNKNOWN"
    result["error"] = _error(
        "UNKNOWN_OUTCOME", message, operation_id=record["operation_id"],
        outcome_unknown=True, details={"exception_type": exception_type},
    )
    result["next_action"] = _blocking_action(
        "RECONCILE_SAME_OPERATION",
        "Reconcile this operation before any retry; do not merge manually.",
        record["operation_id"],
    )
    return result


def _mark_terminal_snapshot_failure(
    result: dict[str, Any], operation_id: str, exc: BaseException,
) -> None:
    if result["commit_point"] != "REACHED":
        return
    detail = f"Cannot verify terminal worker state: {err_text(exc)}"
    if result["operation_state"] == "SUCCEEDED":
        result["operation_state"] = "PARTIAL"
        result["retryable"] = False
        result["error"] = _error(
            "TERMINAL_SNAPSHOT_FAILED",
            detail,
            operation_id=operation_id,
            details={
                "exception_type": type(exc).__name__,
                "failed_stages": ["TERMINAL_SNAPSHOT_FAILED"],
            },
        )
    elif result["operation_state"] == "PARTIAL":
        error = result.get("error")
        if isinstance(error, dict):
            details = error.setdefault("details", {})
            failures = details.setdefault("failed_stages", [])
            if "TERMINAL_SNAPSHOT_FAILED" not in failures:
                failures.append("TERMINAL_SNAPSHOT_FAILED")
            details["terminal_snapshot_error"] = detail
    result["next_action"] = _blocking_action(
        "FINALIZE_SAME_OPERATION",
        "Verify and finalize this operation; do not manually apply the Git merge. "
        "Verifying the merged artifact is expected — check the target branch and "
        "worker_wip before reporting this task done.",
        operation_id,
    )


def recover_orphan_operations() -> list[str]:
    """Reconcile only runnable rows; terminal history is never inspected."""
    now = _now()
    with _conn() as connection:
        running = list(connection.execute(
            "SELECT * FROM merge_operations WHERE state IN ('PENDING','RUNNING') "
            "AND state='RUNNING'"
        ).fetchall())

    pending: list[str] = []
    for row in running:
        record = _decode_record(row)
        operation_id = record["operation_id"]
        stage = str(record.get("finalization_stage") or "")
        point = str(record.get("commit_point") or "")

        if stage == "APPLIED" and point == "REACHED":
            # The worker may already be on the new branch. Without a final
            # result, never infer success or repeat the session transition.
            payload = json.loads(record["finalization_json"])
            result = normalize_merge_result(operation_id, {
                "ok": True, "commit_point": "target_committed",
                "target_branch": payload.get("target_branch"),
                "target_before": payload.get("target_before"),
                "target_after": payload.get("target_after"),
                "worker_head": payload.get("worker_head"),
                "worker_branch": record["accepted_worker_branch"],
                "finalization": payload, "lifecycle_status": {
                    "ok": False, "error": "Restart before confirmation of the session lifecycle",
                },
            }, record["request"])
            finish_operation(operation_id, record["owner_token"], result, None)
            continue

        if stage == "PENDING" and point == "REACHED":
            with _conn() as connection:
                cursor = connection.execute(
                    "UPDATE merge_operations SET state='PENDING', owner_token='', "
                    "finished_at=NULL, updated_at=? "
                    "WHERE operation_id=? AND state='RUNNING'",
                    (now, operation_id),
                )
            if cursor.rowcount == 1:
                pending.append(operation_id)
            continue

        reconciled = (
            reconcile_prepared_commit(record)
            if stage == "PREPARED" else None
        )
        if reconciled is not None and reconciled["reached"]:
            payload = reconciled["payload"]
            checkpoint_merge_commit(operation_id, payload)
            with _conn() as connection:
                cursor = connection.execute(
                    "UPDATE merge_operations SET state='PENDING', owner_token='', "
                    "finished_at=NULL, updated_at=? "
                    "WHERE operation_id=? AND state='RUNNING'",
                    (now, operation_id),
                )
            if cursor.rowcount == 1:
                pending.append(operation_id)
            continue

        if (
            reconciled is not None
            and not reconciled["reached"]
            and str(record["result"].get("operation_state") or "")
            in {"PENDING", "RUNNING"}
        ):
            payload = reconciled["payload"]
            from app import tm

            tm.release_merge_finalization(payload)
            result = dict(record["result"])
            result.update(
                operation_state="FAILED",
                retryable=False,
                commit_point="NOT_REACHED",
                error=_error(
                    "ORPHANED_BEFORE_GIT",
                    "Server restarted before the prepared merge reached Git.",
                    operation_id=operation_id,
                ),
                finalization={**payload, "stage": "NOT_REQUIRED"},
                next_action=_action(
                    "START_NEW_OPERATION",
                    "The prepared merge did not reach Git; start a new operation.",
                ),
            )
            with _conn() as connection:
                connection.execute(
                    "UPDATE merge_operations SET state='FAILED', "
                    "commit_point='NOT_REACHED', finalization_stage='NOT_REQUIRED', "
                    "finalization_json=?, result_json=?, result_hash=?, owner_token='', "
                    "finished_at=?, updated_at=? WHERE operation_id=? AND state='RUNNING'",
                    (
                        _json({**payload, "stage": "NOT_REQUIRED"}),
                        _json(result), _hash(result), now, now, operation_id,
                    ),
                )
            continue

        with _conn() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT * FROM merge_operations WHERE operation_id=? AND state='RUNNING'",
                (operation_id,),
            ).fetchone()
            if current is None:
                continue
            record = _decode_record(current)
            result = _unknown_from_record(
                record,
                "Server restarted while the merge operation was running; Git outcome requires reconciliation.",
                exception_type="OrphanedMergeOperation",
            )
            connection.execute(
                """UPDATE merge_operations
                   SET state='UNKNOWN', commit_point='UNKNOWN', result_json=?, result_hash=?,
                       owner_token='', finished_at=?, updated_at=?
                   WHERE operation_id=? AND state='RUNNING'""",
                (_json(result), _hash(result), now, now, operation_id),
            )
    with _conn() as connection:
        queued = [
            row["operation_id"] for row in connection.execute(
                "SELECT operation_id FROM merge_operations "
                "WHERE state IN ('PENDING','RUNNING') AND state='PENDING'"
            ).fetchall()
        ]
    return list(dict.fromkeys([*pending, *queued]))


def _recover_lost_checkpoint(operation_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the lost first post-Git checkpoint from repository evidence."""
    record = get_operation_record(operation_id)
    reconciled = reconcile_prepared_commit(record) if record else None
    if reconciled is None:
        # Ни trailer, ни parent/tree не совпали, а target уехал — это чужая или
        # повреждённая история. `UNKNOWN` здесь честнее любого предположения.
        return raw
    if not reconciled["reached"]:
        payload = reconciled["payload"]
        from app import tm

        tm.release_merge_finalization(payload)
        return {
            **raw,
            "state": "failed",
            "commit_point": "not_reached",
            "finalization": {**payload, "stage": "NOT_REQUIRED"},
        }
    payload = reconciled["payload"]
    checkpoint_merge_commit(operation_id, payload)
    return {
        **raw,
        "state": "partial",
        "commit_point": "target_committed",
        "target_after": reconciled["target_after"],
        "error": raw.get("error") or "first post-commit checkpoint recovered from Git",
        "finalization": payload,
    }


async def _resume_finalization(record: dict[str, Any]) -> dict[str, Any]:
    """Finish the DB stage of an operation whose Git commit already exists."""
    from app import tm
    from app.routes.sessions import apply_merge_finalization

    operation_id = record["operation_id"]
    payload = json.loads(record["finalization_json"] or "{}")
    result = dict(record["result"])
    # A crash just after checkpointing can leave the result JSON at RUNNING.
    result["commit_point"] = "REACHED"
    result["git"] = {**result.get("git", {}), "status": "SUCCEEDED"}
    for key in ("target_before", "target_after"):
        if payload.get(key):
            result["git"][key] = payload[key]
    try:
        admission = record.get("accepted_admission") or {}
        if "task" in payload:
            if (payload.get("operation_id") != operation_id
                    or payload.get("session_id") != record["session_id"]
                    or payload.get("scope") != record["scope"]):
                raise tm.MergeContractChanged("Merge journal belongs to another operation")
            decision = admission.get("acceptance_decision") or {}
            accepted_run = decision.get("task_run_id", "")
            if "assignments" not in payload:
                payload["accepted_task_run_id"] = accepted_run
            elif (record["accepted_task_id"] and "task_outcome" in admission
                    and payload["assignments"]["task"]["task_run_id"] != accepted_run):
                raise tm.MergeContractChanged("Merge journal does not match the accepted run")
        if "contract" in admission and (
            payload.get("contract") != admission["contract"]
            or payload.get("outcome") != admission["task_outcome"]
        ):
            raise tm.MergeContractChanged("Merge journal does not match admission")
        oracle = admission.get("oracle") or {}
        if oracle.get("source") == "goal_v2":
            from app import goal_merge
            if payload.get("goal") != oracle:
                raise tm.MergeContractChanged("Merge journal does not match submitted evidence")
            result["acceptance"] = goal_merge.result(oracle)
            if "admission" not in result:
                result["admission"] = _admission_evidence(
                    admission, oracle_status=result["acceptance"]["check_status"],
                )
            else:
                result["admission"]["oracle"]["status"] = result["acceptance"]["check_status"]
        applied = await apply_merge_finalization(payload)
    except Exception as exc:
        detail = f"merge finalization replay failed: {err_text(exc)}"
        logger.error("%s operation_id=%s", detail, operation_id)
        result["error"] = _error(
            "POST_COMMIT_PARTIAL", detail, operation_id=operation_id,
            retryable=True, details={"failed_stages": ["FINALIZATION_PENDING"]},
        )
        result["operation_state"] = "PARTIAL"
        result["retryable"] = True
        result["finalization"] = payload
        link_status, link_items, _failures, link_warnings = _link_status(
            payload.get("links"),
        )
        if link_items:
            result["task_links"] = {"status": link_status, "items": link_items}
            result["warnings"] = list(result.get("warnings") or []) + [
                {"code": "TASK_LINK_NOT_FOUND", "message": text}
                for text in link_warnings
            ]
        if isinstance(exc, tm.MergeContractChanged):
            _require_reverification(result)
        return result
    payload["stage"] = "APPLIED"
    # The tracker has committed even if the session write failed. Use the same
    # primary failures and secondary warnings as the ordinary post-Git path,
    # retaining the original Git and acceptance evidence on this journal.
    recovered = normalize_merge_result(operation_id, {
        **applied, "ok": True, "commit_point": "target_committed", "finalization": payload,
    }, record.get("request") or {})
    for key in ("operation_state", "retryable", "error", "finalization", "next_action",
                "task_links", "lifecycle", "next_task"):
        result[key] = recovered[key]
    warnings = list(result.get("warnings") or [])
    result["warnings"] = warnings + [item for item in recovered["warnings"] if item not in warnings]
    return result


async def _run_operation(operation_id: str) -> None:
    owner_token = str(uuid.uuid4())
    claimed = await asyncio.to_thread(claim_operation, operation_id, owner_token)
    if not claimed:
        return
    record = await asyncio.to_thread(get_operation_record, operation_id)
    if not record:
        return
    if record["finalization_stage"] == "PENDING" and record["commit_point"] == "REACHED":
        # Git уже сделал свой единственный коммит: повтор доделывает ТОЛЬКО стадию БД.
        finalization_started = time.perf_counter()
        try:
            result = await _resume_finalization(record)
            await asyncio.to_thread(
                record_phase_duration,
                operation_id,
                "finalization",
                _elapsed_ms(finalization_started),
            )
            terminal = None
            try:
                terminal = await asyncio.to_thread(
                    _session_snapshot, record["session_id"],
                )
            except Exception as exc:
                _mark_terminal_snapshot_failure(result, operation_id, exc)
            if _can_auto_archive(record, result):
                result["archive"] = await _auto_archive_after_merge(record, result)
            await asyncio.to_thread(
                finish_operation, operation_id, owner_token, result, terminal,
            )
        except BaseException as exc:
            logger.exception("merge finalization replay crashed operation_id=%s", operation_id)
            result = _unknown_from_record(
                record,
                f"Merge finalization replay crashed: {err_text(exc)}",
                exception_type=type(exc).__name__,
            )
            await asyncio.to_thread(
                record_phase_duration,
                operation_id,
                "finalization",
                _elapsed_ms(finalization_started),
            )
            await asyncio.to_thread(
                finish_operation, operation_id, owner_token, result, None,
            )
            if isinstance(exc, asyncio.CancelledError):
                raise
        return
    acceptance_started = time.perf_counter()
    try:
        current, mismatch = await asyncio.to_thread(_verify_accepted_snapshot, record)
        if mismatch.startswith("worker_busy:"):
            worker_status = await _wait_for_session_idle(
                record["session_id"],
                time.monotonic() + MERGE_BUSY_WAIT_SECONDS,
            )
            if worker_status == "idle":
                current, mismatch = await asyncio.to_thread(
                    _verify_accepted_snapshot, record,
                )
        if mismatch.startswith("worker_busy:"):
            result, _ = _busy_worker_result(
                operation_id, mismatch.partition(":")[2], record["session_id"],
            )
            await asyncio.to_thread(
                record_phase_duration,
                operation_id,
                "acceptance",
                _elapsed_ms(acceptance_started),
            )
        elif mismatch:
            error = _error(
                "SESSION_IDENTITY_CHANGED", mismatch, operation_id=operation_id,
                status=409, details={"exception_type": "SessionIdentityChanged"},
            )
            result = _base_result(
                operation_id,
                "FAILED",
                target_branch=record["request"].get("target", ""),
                worker_branch=record["accepted_worker_branch"],
                worker_head=record["accepted_worker_head"],
                error=error,
                next_action=_action(
                    "INSPECT_WORKER_THEN_NEW_OPERATION",
                    "Check the worker's actual branch and HEAD (worker_wip), then start a "
                    "new operation WITHOUT operation_id: admission re-pins identity from "
                    "the worktree. Repeating this same operation_id cannot help.",
                ),
            )
            await asyncio.to_thread(
                record_phase_duration,
                operation_id,
                "acceptance",
                _elapsed_ms(acceptance_started),
            )
        else:
            from app import acceptance as acceptance_module
            from app.acceptance import FAILED, INCONCLUSIVE, PASSED, SKIPPED

            admission = dict(record.get("accepted_admission") or {})
            legacy_unpinned = not admission
            if legacy_unpinned:
                target = {
                    "branch": (
                        record["request"].get("target")
                        or record["accepted_base_branch"]
                    ),
                    "sha": "",
                }
                oracle = {
                    "source": "legacy_dynamic",
                    "task_id": record["accepted_task_id"],
                    "revision": 0,
                    "ref": "",
                    "hash": "",
                    "required": False,
                }
                admission = {"target": target, "oracle": oracle}
                acceptance = await asyncio.to_thread(
                    acceptance_module.evaluate_for_merge,
                    session_id=record["session_id"],
                    worktree_path=current["worktree_path"],
                )
                oracle_status = str(acceptance.get("status") or INCONCLUSIVE)
            else:
                target = dict(admission.get("target") or {})
                oracle = dict(admission.get("oracle") or {})
            source = str(oracle.get("source") or "none")
            if source == "goal_v2":
                from app import goal_merge
                acceptance = goal_merge.result(oracle)
                oracle_status = acceptance["check_status"]
            elif not legacy_unpinned and source == "task":
                acceptance = await asyncio.to_thread(
                    acceptance_module.evaluate_pinned_oracle,
                    oracle,
                    current["worktree_path"],
                )
                oracle_status = str(acceptance.get("status") or INCONCLUSIVE)
            elif not legacy_unpinned and source == "legacy_task":
                acceptance = await asyncio.to_thread(
                    acceptance_module.run_command,
                    str(oracle.get("command") or ""),
                    current["worktree_path"],
                )
                acceptance["command"] = acceptance_module.redact_diagnostic(
                    str(oracle.get("command") or ""),
                )
                oracle_status = str(acceptance.get("status") or INCONCLUSIVE)
            elif not legacy_unpinned:
                acceptance = {
                    "status": PASSED,  # Legacy gate disposition, no check was run.
                    "check_status": "not_required",
                    "reason": "not_required",
                    "exit_code": 0,
                    "output": "",
                    "command": "",
                }
                oracle_status = "not_required"

            acceptance_blocks = (
                acceptance["status"] != PASSED
                if bool(oracle.get("required"))
                else acceptance["status"] in {FAILED, INCONCLUSIVE}
            )
            await asyncio.to_thread(
                record_phase_duration,
                operation_id,
                "acceptance",
                _elapsed_ms(acceptance_started),
            )
            if acceptance_blocks:
                code = (
                    "ACCEPTANCE_FAILED"
                    if acceptance["status"] == FAILED
                    else "ACCEPTANCE_INCONCLUSIVE"
                )
                error = _error(
                    code,
                    (
                        f"Platform acceptance {acceptance['status']}"
                        f" ({acceptance.get('reason') or 'exit_nonzero'}): "
                        f"{(acceptance.get('output') or '')[-400:]}"
                    ),
                    operation_id=operation_id,
                    status=409,
                    retryable=acceptance["status"] == INCONCLUSIVE,
                )
                result = _base_result(
                    operation_id,
                    "FAILED",
                    target_branch=str(target.get("branch") or ""),
                    worker_branch=record["accepted_worker_branch"],
                    worker_head=record["accepted_worker_head"],
                    error=error,
                    next_action=_acceptance_action(acceptance),
                )
                result["acceptance"] = acceptance
                result["admission"] = _admission_evidence(
                    admission, oracle_status=oracle_status,
                )
            else:
                from app.merge_test_gate import describe_progress, evaluate_test_gate

                test_gate = await asyncio.to_thread(
                    evaluate_test_gate,
                    current["worktree_path"],
                    target_ref=str(target.get("branch") or ""),
                    target_sha=str(target.get("sha") or ""),
                )
                for phase, duration_ms in (
                    test_gate.get("phase_durations_ms") or {}
                ).items():
                    await asyncio.to_thread(
                        record_phase_duration,
                        operation_id,
                        phase,
                        duration_ms,
                    )
                strict_mapped = bool(oracle.get("required"))
                mutation_gate = test_gate.get("mutation_gate") or {}
                mutation_failed = mutation_gate.get("status") == FAILED
                gate_blocks = test_gate["status"] in {FAILED, INCONCLUSIVE} or (
                    strict_mapped and test_gate["status"] != PASSED
                )
                if gate_blocks:
                    code = (
                        "TEST_MUTATION_GATE_FAILED"
                        if mutation_failed and test_gate["status"] == FAILED
                        else (
                            "TEST_GATE_FAILED"
                            if test_gate["status"] == FAILED
                            else "TEST_GATE_INCONCLUSIVE"
                        )
                    )
                    # Учёт дописывается ПОСЛЕ хвоста выхода: получатель видит `[-400:]`,
                    # то есть конец строки, — сводка в начале до него не доехала бы.
                    progress = describe_progress(test_gate)
                    next_action, recovery_details = _test_gate_recovery(test_gate)
                    error = _error(
                        code,
                        (
                            f"Merge test gate {test_gate['status']}"
                            f" ({test_gate.get('reason') or 'exit_nonzero'}): "
                            f"{(test_gate.get('output') or '')[-400:]}"
                            + (f" — {progress}" if progress else "")
                        ),
                        operation_id=operation_id,
                        status=409,
                        details=recovery_details,
                    )
                    result = _base_result(
                        operation_id,
                        "FAILED",
                        target_branch=str(target.get("branch") or ""),
                        worker_branch=record["accepted_worker_branch"],
                        worker_head=record["accepted_worker_head"],
                        error=error,
                        next_action=next_action,
                    )
                    result["acceptance"] = acceptance
                    result["test_gate"] = test_gate
                    result["admission"] = _admission_evidence(
                        admission,
                        oracle_status=oracle_status,
                        mapped_files=list(test_gate.get("mapped_files") or []),
                    )
                else:
                    from app.routes.sessions import execute_merge_session

                    decision = admission.get("acceptance_decision") or {}
                    raw = await execute_merge_session(
                        session_id=record["session_id"],
                        expected_name=record["worker_name"],
                        expected_scope=record["scope"],
                        expected_branch=record["accepted_worker_branch"],
                        expected_head=record["accepted_worker_head"],
                        expected_target_head=str(target.get("sha") or ""),
                        req={
                            **record["request"],
                            **({
                                "merge_schema_version": 2,
                                "task_outcome": admission["task_outcome"],
                                "contract": admission["contract"],
                                "accepted_task_run_id": (
                                    decision.get("task_run_id", "") if record["accepted_task_id"] else None
                                ),
                                **({"goal": oracle, "proof": acceptance} if source == "goal_v2" else {}),
                            } if "task_outcome" in admission else {}),
                            "operation_id": operation_id,
                            "target": str(target.get("branch") or ""),
                        },
                    )
                    raw_phases = (
                        raw.get("phase_durations_ms") or {}
                        if isinstance(raw, dict) else {}
                    )
                    for phase, duration_ms in raw_phases.items():
                        await asyncio.to_thread(
                            record_phase_duration,
                            operation_id,
                            phase,
                            duration_ms,
                        )
                    if isinstance(raw, dict) and raw.get("finalization_checkpoint_lost"):
                        raw = await asyncio.to_thread(
                            _recover_lost_checkpoint, operation_id, raw,
                        )
                    from app.ia import merge_receipts

                    if (
                        merge_receipts.merge_receipt_configured()
                        and isinstance(raw, dict)
                        and raw.get("ok")
                    ):
                        try:
                            durable_receipt = merge_receipts.get_merge_receipt(operation_id)
                            if (
                                durable_receipt is None
                                or durable_receipt != raw.get("receipt")
                            ):
                                raise merge_receipts.MergeReceiptError(
                                    "successful merge has no matching durable receipt"
                                )
                        except merge_receipts.MergeReceiptError as exc:
                            raw = {
                                **raw,
                                "ok": False,
                                "state": (
                                    "partial"
                                    if raw.get("commit_point") == "target_committed"
                                    else "failed"
                                ),
                                "error": f"verified merge receipt missing: {exc}",
                            }
                            raw.pop("receipt", None)

                    result = normalize_merge_result(
                        operation_id,
                        raw,
                        record["request"],
                    )
                    result["acceptance"] = acceptance
                    result["test_gate"] = test_gate
                    result["admission"] = _admission_evidence(
                        admission,
                        oracle_status=oracle_status,
                        mapped_files=list(test_gate.get("mapped_files") or []),
                        target_recheck=(
                            raw.get("target_recheck")
                            if isinstance(raw, dict) else None
                        ),
                    )
        if record.get("accepted_admission") and "admission" not in result:
            result["admission"] = _admission_evidence(
                record["accepted_admission"], oracle_status="not_run",
            )
        try:
            terminal = await asyncio.to_thread(_session_snapshot, record["session_id"])
        except Exception as exc:
            terminal = None
            _mark_terminal_snapshot_failure(result, operation_id, exc)
        if _can_auto_archive(record, result):
            result["archive"] = await _auto_archive_after_merge(record, result)
        stored = await asyncio.to_thread(
            finish_operation, operation_id, owner_token, result, terminal,
        )
        if not stored:
            logger.error("merge operation result CAS failed operation_id=%s", operation_id)
        elif (
            result.get("operation_state") == "SUCCEEDED"
            and (result.get("archive") or {}).get("status") != "ARCHIVED"
        ):
            await _clean_worktree_after_merge(record, result)
    except asyncio.CancelledError:
        logger.warning(
            "merge operation runner cancelled operation_id=%s; RUNNING remains for restart quarantine",
            operation_id,
        )
        raise
    except BaseException as exc:
        logger.exception("merge operation crashed operation_id=%s", operation_id)
        record = await asyncio.to_thread(get_operation_record, operation_id) or record
        result = _unknown_from_record(
            record,
            f"Merge operation crashed: {err_text(exc)}",
            exception_type=type(exc).__name__,
        )
        try:
            terminal = await asyncio.to_thread(_session_snapshot, record["session_id"])
        except Exception:
            terminal = None
        await asyncio.to_thread(
            finish_operation, operation_id, owner_token, result, terminal,
        )


def _can_auto_archive(record: dict[str, Any], result: dict[str, Any]) -> bool:
    """Allow post-commit auto_archive strictly after SUCCEEDED + REACHED + applied finalization."""
    request = record.get("request") or {}
    if not request.get("auto_archive"):
        return False
    if result.get("operation_state") != "SUCCEEDED":
        return False
    if result.get("commit_point") != "REACHED":
        return False
    if (result.get("git") or {}).get("status") != "SUCCEEDED":
        return False
    if result.get("error"):
        return False
    finalization = result.get("finalization")
    if not isinstance(finalization, dict):
        return (
            not record.get("accepted_task_id") and not request.get("task_id")
            and record.get("finalization_stage") not in {"PENDING", "PREPARED"}
        )
    if finalization.get("stage") != "APPLIED" or request.get("next_task_id"):
        return False
    admission = record.get("accepted_admission") or {}
    if "contract" in admission:
        return (
            admission.get("task_outcome") == finalization.get("outcome") == "complete"
            and finalization.get("contract") == admission["contract"]
        )
    # Older applied journals may omit the disposition. Also check the actual
    # bindings just before removal so an incomplete task can never be requeued.
    return finalization.get("outcome", request.get("task_outcome")) in {None, "complete"}


def _has_open_merge_binding(session_id: str) -> bool:
    with _conn() as conn:
        return conn.execute(
            "SELECT 1 FROM tm_tasks WHERE worker_session_id=? AND status='in_progress' LIMIT 1",
            (session_id,),
        ).fetchone() is not None


async def _auto_archive_after_merge(
    record: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, str]:
    """Post-commit non-fatal worker archive reusing delete_session safety invariants."""
    from app.deps import manager
    from app.private_folder import filter_worktree_status
    from app.workspace import WorktreeRemovalError, bounded_git_env, branch_content_status

    session_id = record["session_id"]
    try:
        live = manager.get(session_id)
        row = await asyncio.to_thread(get_session, session_id)
        if row is None or row.get("status") == "archived":
            return {"status": "ARCHIVED"}
        name = str(row.get("name") or record.get("worker_name") or "")
        scope = str(row.get("scope") or record.get("scope") or "")
        status_val = (
            getattr(live.status, "value", live.status)
            if live is not None else row.get("status")
        )
        if status_val == "running":
            return {
                "status": "FAILED",
                "error": "worker is running — stop first and call kill_worker",
            }
        children = manager._live_children(name, scope)
        if children:
            return {
                "status": "FAILED",
                "error": (
                    f"worker has {len(children)} live child worker(s): "
                    f"{', '.join(children)}; archive with kill_worker"
                ),
            }
        wt = (live.worktree_path if live is not None else None) or row.get("worktree_path") or ""
        if wt and Path(wt).is_dir():
            try:
                env = bounded_git_env(wt)
            except WorktreeRemovalError as exc:
                return {
                    "status": "FAILED",
                    "error": f"git status failed: {exc}; archive with kill_worker",
                }
            status_proc = await asyncio.create_subprocess_exec(
                "git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all", cwd=wt,
                env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(status_proc.communicate(), timeout=5)
            except asyncio.TimeoutError:
                status_proc.kill()
                return {
                    "status": "FAILED",
                    "error": "git status timed out in worktree; archive with kill_worker",
                }
            if status_proc.returncode != 0 or stderr.strip():
                return {
                    "status": "FAILED",
                    "error": f"git status failed: {stderr.decode(errors='replace').strip()}; archive with kill_worker",
                }
            dirty = await asyncio.to_thread(filter_worktree_status, wt, stdout.decode())
            if dirty:
                files = [line[3:] for line in dirty.splitlines()[:10]]
                return {
                    "status": "FAILED",
                    "error": f"worker has uncommitted changes: {', '.join(files)}; archive with kill_worker",
                }
            current_head = await asyncio.to_thread(_worker_head, wt)
            merged_worker_head = str(
                (result.get("git") or {}).get("worker_head")
                or record.get("accepted_worker_head")
                or ""
            )
            same_merged_head = bool(
                current_head
                and merged_worker_head
                and current_head.lower() == merged_worker_head.lower()
            )
            if not same_merged_head:
                base_branch = (
                    str(row.get("base_branch") or "").strip()
                    or str((result.get("git") or {}).get("target_branch") or "").strip()
                    or str(record.get("accepted_base_branch") or "").strip()
                    or "main"
                )
                content_status = await asyncio.to_thread(
                    branch_content_status, wt, base_branch,
                )
                if content_status.get("error"):
                    return {
                        "status": "FAILED",
                        "error": f"worker content check failed: {content_status['error']}; archive with kill_worker",
                    }
                if not content_status.get("content_merged"):
                    n = content_status.get("commits_ahead", 0)
                    reason = content_status.get("reason", "")
                    return {
                        "status": "FAILED",
                        "error": (
                            f"worker has {n} commit(s) not verified in {base_branch} "
                            f"({reason}); archive with kill_worker"
                        ),
                    }
        if await asyncio.to_thread(_has_open_merge_binding, session_id):
            return {"status": "FAILED", "error": "worker still owns an unfinished task"}
        await manager.remove(session_id, force=False)
        return {"status": "ARCHIVED"}
    except Exception as exc:
        logger.exception(
            "post-merge auto_archive failed operation_id=%s session_id=%s: %s",
            record.get("operation_id"), session_id, err_text(exc),
        )
        return {
            "status": "FAILED",
            "error": f"{err_text(exc)} (call kill_worker manually)",
        }


async def _clean_worktree_after_merge(record: dict[str, Any], result: dict[str, Any]) -> None:
    """Optional native output cleanup under the existing generation owners.

    Hub generation archival belongs to task transition / explicit close, never a
    later worktree-wide scan. Unknown ownership is a hold, not cleanup authority.
    """
    from contextlib import AsyncExitStack, ExitStack
    from contextvars import copy_context

    from app.deps import manager
    from app.manager import _wait_owned_task
    from app.hub_workspace import states_for_worktree
    from app.models import runtime_for_record
    from app import workspace
    from app.worktree_cleanup import clean_worktree

    operation_id = record.get("operation_id", "")
    worktree = ""
    try:
        # These are the same locks used by delivery, branch publication and model
        # changes. Hold them across every await and the native cleanup itself.
        async with manager.get_session_lock(record["session_id"]), AsyncExitStack() as stack:
            live = manager.get(record["session_id"])
            if live is not None:
                await stack.enter_async_context(live._lifecycle_lock)
            row = await asyncio.to_thread(get_session, record["session_id"])
            worktree = (row or {}).get("worktree_path") or ""
            target = str((result.get("git") or {}).get("target_branch") or "")
            request = record.get("request") or {}
            if not worktree or not target or not row or row.get("status") == "archived":
                return
            if request.get("next_task_id") or (
                    request.get("merge_schema_version") == 2
                    and request.get("task_outcome") == "complete" and row.get("task_id")):
                return
            runtime = getattr(live, "backend_type", "") if live is not None else runtime_for_record(row)
            status = getattr(live, "status", "idle") if live is not None else row.get("status", "idle")
            if runtime in {"", "unknown", "hub"} or getattr(status, "value", status) != "idle":
                return
            if live is not None and (
                    (live.worktree_path or "") != worktree
                    or str(live.task_id or "") != str(row.get("task_id") or "")
                    or (live.branch or "") != (row.get("branch") or "")):
                return
            # No operation owns all Hub generations sharing this path. In
            # particular, never interrupt/archive a newly published generation.
            if await asyncio.to_thread(states_for_worktree, worktree):
                return
            try:
                await asyncio.to_thread(Path(worktree).lstat)
            except FileNotFoundError:
                return
            repo = await asyncio.to_thread(workspace._resolve_repo, worktree, worktree)
            git = result.get("git") or {}
            expected_branch = git.get("worker_branch") or record.get("accepted_worker_branch")
            expected_head = git.get("worker_head") or record.get("accepted_worker_head")

            def clean_owned_native_generation():
                # Branch creation/switch/removal uses this existing repository
                # lock too. The identity check and deletion have no unlock gap.
                with ExitStack() as lease:
                    try:
                        lease.enter_context(workspace.repo_mutation_lock(repo))
                    except RuntimeError as exc:
                        logger.warning("native cleanup ownership unavailable operation_id=%s: %s", operation_id, exc)
                        return {"state": "deferred", "reason": "repository ownership unavailable"}
                    if states_for_worktree(worktree):
                        return {"state": "deferred", "reason": "Hub provenance retained"}
                    if expected_branch or expected_head:
                        branch, head = workspace.inspect_worktree_identity(worktree)
                        if ((expected_branch and branch != expected_branch)
                                or (expected_head and head != expected_head)):
                            return {"state": "deferred", "reason": "generation changed"}
                    return clean_worktree(worktree, main_checkout=str(repo), target_ref=target, apply=True)

            # Cancelled awaits cannot stop an executor thread. Drain its actual
            # future before releasing session/lifecycle ownership; a bare future
            # is not an independently cancellable task during task shutdown.
            native_work = asyncio.get_running_loop().run_in_executor(
                None, copy_context().run, clean_owned_native_generation,
            )
            cancellation = await _wait_owned_task(native_work)
            if cancellation is not None:
                try:
                    native_work.result()
                except Exception:
                    logger.exception("native cleanup failed while draining cancellation operation_id=%s", operation_id)
                raise cancellation
            outcome = native_work.result()
            logger.info(
                "post-merge worktree cleanup operation_id=%s worktree=%s state=%s files=%s bytes=%s reason=%s",
                operation_id, worktree, outcome.get("state"), outcome.get("files"),
                outcome.get("bytes"), outcome.get("reason", ""),
            )
    except Exception as exc:
        if isinstance(exc, FileNotFoundError) and worktree:
            try:
                Path(worktree).stat()
            except FileNotFoundError:
                logger.info(
                    "post-merge worktree cleanup operation_id=%s worktree=%s state=skipped reason=removed",
                    operation_id, worktree,
                )
                return
            except OSError:
                pass
        logger.exception("post-merge worktree cleanup failed operation_id=%s", operation_id)


def _observe_runner(task: asyncio.Task[None]) -> None:
    for operation_id, current in list(_runner_tasks.items()):
        if current is task:
            _runner_tasks.pop(operation_id, None)
            break
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        logger.exception("unobserved merge operation runner failure")


def ensure_operation_runner(operation_id: str) -> None:
    current = _runner_tasks.get(operation_id)
    if current is not None and not current.done():
        return
    task = asyncio.create_task(
        _run_operation(operation_id), name=f"merge-operation:{operation_id}",
    )
    _runner_tasks[operation_id] = task
    task.add_done_callback(_observe_runner)


def _head_matches(expected: str, actual: str) -> bool:
    """Accept only the full worker_wip identity; old operations replay before this."""
    return bool(re.fullmatch(r"[0-9a-fA-F]{40}", expected.strip())) and expected.strip().lower() == actual.strip().lower()


async def accept_merge_operation(
    *,
    operation_id: str,
    name: str,
    scope: str,
    target: str = "",
    next_task_id: str = "",
    task_id: str = "",
    waive_diff_budget: bool = False,
    waived_by: str = "",
    task_outcome: str = "",
    merge_schema_version: int | None = None,
    expected_head: str = "",
    acceptance_note: str = "",
    accepting_actor: str = "",
    auto_archive: bool = False,
) -> tuple[dict[str, Any], int]:
    if auto_archive and (next_task_id.strip() or task_outcome.strip().lower() == "continue"):
        error = _error(
            "INVALID_AUTO_ARCHIVE",
            "auto_archive cannot be combined with next_task_id or task_outcome='continue'",
            operation_id=operation_id,
            status=400,
        )
        return _base_result(operation_id, "FAILED", error=error), 400
    request = normalize_request(
        name=name,
        scope=scope,
        target=target,
        next_task_id=next_task_id,
        task_id=task_id,
        waive_diff_budget=waive_diff_budget,
        waived_by=waived_by,
        task_outcome=task_outcome,
        merge_schema_version=merge_schema_version,
        expected_head=expected_head,
        acceptance_note=acceptance_note,
        auto_archive=auto_archive,
    )
    try:
        canonical_id = _operation_id(operation_id)
    except (ValueError, AttributeError):
        error = _error(
            "INVALID_OPERATION_ID", "operation_id must be a UUID",
            operation_id=operation_id, status=400,
            details={"exception_type": "ValueError"},
        )
        return _base_result(operation_id, "FAILED", error=error), 400

    existing = await asyncio.to_thread(get_operation_record, canonical_id)
    digest = request_hash(request)
    if existing:
        if existing.get("accepted_admission", {}).get("acceptance_decision") and not accepting_actor:
            return _base_result(
                canonical_id, "FAILED",
                error=_error("MERGE_ACCEPTOR_REQUIRED", "An authenticated acceptor is required (orchestrator, owner, or full-cycle parent into its own branch)", operation_id=canonical_id, status=403),
                next_action=_action(
                    "CHECK_SAME_OPERATION",
                    f"Check operation {canonical_id}; do not merge manually.",
                ),
            ), 403
        if existing["request_hash"] != digest:
            return _idempotency_conflict(canonical_id, existing, digest), 409
        if existing["state"] == "PENDING":
            ensure_operation_runner(canonical_id)
        if existing["state"] in {"PENDING", "RUNNING"}:
            return existing["result"], 202
        if (
            existing["state"] == "PARTIAL"
            and existing["finalization_stage"] == "PENDING"
            and existing["commit_point"] == "REACHED"
            and (existing["result"].get("error") or {}).get("code") != "MERGE_CONTRACT_CHANGED"
        ):
            # Отдельно от drift-проверки и ДО неё: воркер уже не там, где его приняли,
            # ровно потому, что этот мерж его подвинул. Замороженный payload описывает
            # смерженный коммит и от текущего состояния воркера не зависит.
            if await asyncio.to_thread(_reopen_for_finalization, canonical_id):
                ensure_operation_runner(canonical_id)
                refreshed = await asyncio.to_thread(get_operation_record, canonical_id)
                return (refreshed or existing)["result"], 202
        # Терминальную запись отдавать дословно можно только если воркер ВСЁ ЕЩЁ там,
        # где его приняли. request_hash состояние воркера не покрывает (в него входят
        # только name/scope/target/next_task_id), поэтому переезд на другую ветку хеш
        # не меняет — и агент, повторяющий с тем же operation_id по инструкции тула,
        # получает отчёт о чужой ветке как о своей (#166).
        drifted = await asyncio.to_thread(_replay_drift, existing)
        if drifted is not None:
            return drifted, 409
        return existing["result"], 200

    row = await asyncio.to_thread(get_session_by_name, request["name"], request["scope"])
    if not row:
        error = _error(
            "SESSION_NOT_FOUND",
            f"worker '{request['name']}' not found in scope '{request['scope']}'",
            operation_id=canonical_id, status=404,
        )
        return _base_result(canonical_id, "FAILED", error=error), 404

    active = await asyncio.to_thread(get_active_operation_for_session, row["id"])
    if active:
        return _active_operation_result(canonical_id, active)
    pre_operation_started = time.perf_counter()
    busy_deadline = time.monotonic() + MERGE_BUSY_WAIT_SECONDS
    worker_status = await _wait_for_session_idle(row["id"], busy_deadline)
    if worker_status != "idle":
        result, status = _busy_worker_result(canonical_id, worker_status, row["id"])
        result["phase_durations_ms"] = {
            "pre_operation": _elapsed_ms(pre_operation_started),
        }
        return result, status

    # Arbitration and the bounded idle wait keep their precedence over a new
    # acceptance. Validate before any Git snapshot or admission work starts.
    input_error = acceptance_input_error(
        request.get("expected_head", ""), request.get("acceptance_note", ""),
    )
    if input_error:
        return _base_result(
            canonical_id, "FAILED",
            error=_error("WORK_ACCEPTANCE_REQUIRED", input_error, operation_id=canonical_id, status=409),
            next_action=_action(
                "FIX_ACCEPTANCE_THEN_NEW_OPERATION",
                "Inspect worker_wip and supply its full SHA and a meaningful acceptance_note, then start a new operation.",
            ),
        ), 409

    phase_durations: dict[str, int] = {}
    snapshot_started = time.perf_counter()
    try:
        accepted = await asyncio.to_thread(_session_snapshot, row["id"])
    except Exception as exc:
        error = _error(
            "SESSION_SNAPSHOT_FAILED",
            f"Cannot snapshot worker before merge: {err_text(exc)}",
            operation_id=canonical_id, status=409,
            details={"exception_type": type(exc).__name__},
        )
        return _base_result(
            canonical_id, "FAILED",
            target_branch=request["target"], worker_branch=row.get("branch") or "",
            error=error,
        ), 409
    phase_durations["snapshot"] = _elapsed_ms(snapshot_started)
    admission_started = time.perf_counter()
    try:
        accepted["admission"] = await asyncio.to_thread(
            _prepare_admission_snapshot, accepted, request,
        )
    except Exception as exc:
        from app.acceptance import redact_diagnostic

        reason = getattr(exc, "reason", "")
        code = "ORACLE_MISSING" if reason == "oracle_missing" else "ORACLE_METADATA_INVALID"
        error = _error(
            code,
            redact_diagnostic(str(exc)),
            operation_id=canonical_id,
            status=409,
            details={"exception_type": type(exc).__name__},
        )
        return _base_result(
            canonical_id,
            "FAILED",
            target_branch=request["target"] or accepted.get("base_branch", ""),
            worker_branch=accepted["worker_branch"],
            worker_head=accepted["worker_head"],
            error=error,
            next_action=_action(
                "FIX_ORACLE_THEN_NEW_OPERATION",
                "Repair the authoritative task oracle or target, then start a new operation.",
            ),
        ), 409
    phase_durations["admission"] = _elapsed_ms(admission_started)
    review = dict(accepted.get("admission", {}).get("review") or {})
    from app.work_review import assignment
    task_run = assignment(request["scope"], str(accepted["session_id"]), str(accepted.get("task_id") or ""))
    if task_run is None and accepted["admission"].get("oracle", {}).get("source") == "goal_v2":
        error = _error("WORK_ASSIGNMENT_CHANGED", "Goal assignment lost", operation_id=canonical_id, status=409)
        return _base_result(canonical_id, "FAILED", error=error), 409
    if task_run is not None:
        if not accepting_actor:
            return _base_result(canonical_id, "FAILED", error=_error("MERGE_ACCEPTOR_REQUIRED", "An authenticated acceptor is required (orchestrator, owner, or full-cycle parent into its own branch)", operation_id=canonical_id, status=403)), 403
    if not _head_matches(request["expected_head"], accepted["worker_head"]):
        return _base_result(canonical_id, "FAILED", error=_error("WORK_HEAD_CHANGED", f"Worker HEAD is {accepted['worker_head']}, you accepted {request['expected_head']}; inspect the new result", operation_id=canonical_id, status=409)), 409
    if accepted.get("task_id") or request.get("task_id"):
        # Freeze the server decision separately from the caller hash. Old callers
        # can continue work but never implicitly close it or give up the binding.
        outcome = request.get("task_outcome") or "continue"
        if (
            outcome not in {"continue", "complete"}
            or (task_outcome.strip() and merge_schema_version != 2)
            or (outcome != "complete" and (auto_archive or request.get("next_task_id") or request.get("task_id")))
        ):
            if (
                outcome != "complete"
                and request.get("task_id")
                and not (auto_archive or request.get("next_task_id"))
                and (not task_outcome.strip() or merge_schema_version == 2)
            ):
                message = (
                    "Explicit task_id requires task_outcome='complete'; "
                    "omit task_id to continue the worker's already-bound task."
                )
            else:
                message = (
                    "Use task_outcome='complete' (with merge_schema_version=2) for "
                    "auto_archive, next_task_id, or explicit task_id. Omit task_id and "
                    "task_outcome (or use task_outcome='continue' without task_id) to "
                    "continue the bound task."
                )
            error = _error(
                "TASK_OUTCOME_REQUIRED",
                message,
                operation_id=canonical_id, status=400,
            )
            return _base_result(
                canonical_id, "FAILED", error=error,
                next_action=_action(
                    "FIX_REQUEST_THEN_NEW_OPERATION",
                    "No merge operation was persisted. Omit task_id to continue the "
                    "bound task, or pass task_outcome='complete' to close/promote it, "
                    "then start a new merge_worker call.",
                ),
            ), 400
        accepted["admission"]["task_outcome"] = outcome
        # An unresolved binding cannot acquire a newly created contract at execution.
        accepted["admission"].setdefault("contract", {})
    if task_run is not None:
        if task_run["status"] != "requested" or review.get("task_run_id") != task_run["receipt_id"]:
            return _base_result(canonical_id, "FAILED", error=_error("WORK_ASSIGNMENT_CHANGED", "Cannot bind acceptance to the current task and snapshot; inspect worker_wip again", operation_id=canonical_id, status=409)), 409
        accepted["admission"]["acceptance_decision"] = {
            "actor": accepting_actor, "head": accepted["worker_head"],
            "note": request["acceptance_note"], "policy": "work-review-v2",
            "task_run_id": review["task_run_id"],
        }

    worker_status = await _wait_for_session_idle(row["id"], busy_deadline)
    if worker_status != "idle":
        result, status = _busy_worker_result(canonical_id, worker_status, row["id"])
        result["phase_durations_ms"] = {
            **phase_durations,
            "pre_operation": _elapsed_ms(pre_operation_started),
        }
        return result, status

    accepted["phase_durations_ms"] = {
        **phase_durations,
        "pre_operation": _elapsed_ms(pre_operation_started),
    }
    result, _created, status = await asyncio.to_thread(
        accept_operation_snapshot,
        operation_id=canonical_id,
        request=request,
        accepted=accepted,
    )
    if _created:
        pre_operation_ms = _elapsed_ms(pre_operation_started)
        await asyncio.to_thread(
            record_phase_duration,
            canonical_id,
            "pre_operation",
            pre_operation_ms,
            accumulate=False,
        )
        result.setdefault("phase_durations_ms", {})["pre_operation"] = pre_operation_ms
    if result["operation_state"] == "PENDING":
        ensure_operation_runner(result["operation_id"])
    return result, status


async def restore_merge_operations() -> None:
    # The recovery transaction/Git evidence is deliberately serial: two operations
    # may share a target, and a partial checkpoint must never be replayed as a new merge.
    # Distinguish actual work from time lost to a busy event loop/executor.
    started = time.monotonic()

    def recover() -> tuple[list[str], float]:
        worker_started = time.monotonic()
        pending = recover_orphan_operations()
        return pending, time.monotonic() - worker_started

    pending, work_seconds = await asyncio.to_thread(recover)
    elapsed = time.monotonic() - started
    if elapsed >= 0.5:
        logger.info(
            "merge startup recovery pending=%d work=%.3fs scheduling=%.3fs",
            len(pending), work_seconds, max(0.0, elapsed - work_seconds),
        )
    for operation_id in pending:
        ensure_operation_runner(operation_id)


async def shutdown_merge_operations() -> None:
    tasks = list(_runner_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _runner_tasks.clear()
