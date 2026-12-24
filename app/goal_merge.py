"""Receipt-only admission for bound v2 goals. The journal never contains a command."""

from __future__ import annotations

import sqlite3
import subprocess

from app import db, goal_writer, task_store, task_verification, tm

_LOOKUP_FAILURES = (RuntimeError, sqlite3.Error, OSError, subprocess.SubprocessError,
                    KeyError, TypeError, AttributeError)


def _snapshot(session_id: str, scope: str, task_id: str, worker_head: str, task_run_id: str) -> dict:
    """Read under the canonical task lock, then a short SQLite read transaction."""
    if not goal_writer.execution_enabled():
        raise ValueError("acceptance v2 execution is disabled")
    with db._conn() as conn:
        conn.execute("BEGIN")
        subject = task_verification._assignment(conn, session_id)
        worker, task, run = subject.worker, subject.task, subject.run
        if (worker["id"] != session_id or worker["task_id"] != task_id or not task_run_id
                or run["receipt_id"] != task_run_id or run["task_source"] != "canonical"
                or run["scope"] != scope or not worker["parent_id"]):
            raise ValueError("Current task assignment required")

        contract = tm.merge_contract(task)
        metadata = tm.parse_acceptance_oracle(task["acceptance_oracle_json"])
        acceptance = dict(metadata, command=task["acceptance_command"])
        task_store.validate_acceptance(acceptance)
        if metadata.get("version") != 2:
            raise ValueError("Goal contract changed")

        oracle = {
            "source": "goal_v2", "task_id": task_id, "task_run_id": task_run_id,
            "required": metadata["required"], "revision": contract["revision"],
            "hash": contract["digest"], "ref": metadata.get("base_sha"),
        }
        if acceptance["command"]:
            gate = task_verification.submitted_gate(
                scope=scope, task_stable_id=task["stable_id"], task_run_id=task_run_id,
                worker_session_id=session_id, parent_session_id=worker["parent_id"],
                contract=contract, worker_head=worker_head, connection=conn,
            )
            if not gate or (oracle["required"] and not gate["independent"]):
                raise ValueError("The parent must submit a passing verification for this clean HEAD")
            oracle["gate"] = gate
        else:
            _check_declaration(subject, acceptance, worker_head)
        return {"contract": contract, "required": oracle["required"], "goal": oracle}


def _check_declaration(subject: task_verification.Assignment, acceptance: dict, worker_head: str) -> None:
    """An optional statement of intent has no gate and conveys no proof."""
    task = subject.task
    record = tm.active_runtime().store.get(task["canonical_id"], subject.worker["task_id"])
    author = acceptance.get("updated_by") or {}
    if (acceptance["required"] or not acceptance.get("criterion", "").strip()
            or not acceptance.get("revision") or acceptance.get("env") != "default"
            or not task_store.GOAL_FIELDS <= acceptance.keys()
            or author.get("role") not in {"orchestrator", "sub-orchestrator"}
            or not isinstance(author.get("session_id"), str) or not author["session_id"].strip()
            or author["session_id"] == subject.worker["id"]
            or str(author.get("scope") or "").rstrip("/") != subject.run["scope"]
            or record["id"] != task["stable_id"] or record["revision"] != task["task_revision"]
            or record["status"] != "in_progress" or record["acceptance"] != acceptance
            or task_verification._candidate(subject.worker)[0] != worker_head):
        raise ValueError("Invalid goal declaration")


def admit(accepted: dict, task_run_id: str) -> dict:
    try:
        with tm.active_runtime().operation():
            return _snapshot(accepted["session_id"], accepted["scope"], accepted["task_id"],
                             accepted["worker_head"], task_run_id)
    except _LOOKUP_FAILURES as exc:
        raise ValueError("Unable to validate current goal evidence") from exc


def check_reserved(payload: dict) -> None:
    """The pre-commit callback already owns TaskRuntime.operation through update-ref."""
    oracle = payload["goal"]
    try:
        current = _snapshot(payload["session_id"], payload["scope"], oracle["task_id"],
                            payload["worker_head"], oracle["task_run_id"])
        matches = current["goal"] == oracle and current["contract"] == payload["contract"]
    except (ValueError, *_LOOKUP_FAILURES):
        matches = False
    if not matches:
        raise tm.MergeContractChanged("Goal evidence changed. Re-verify the current assignment.")

    # A clean worker HEAD can still merge into a different tree on a diverged target.
    gate = oracle.get("gate")
    if gate is not None and gate["tree_id"] != payload.get("expected_tree"):
        raise tm.MergeContractChanged(
            "The merge tree differs from the verified tree. Refresh the worker branch "
            "with the current target and have the parent submit a new verification before retrying."
        )


def result(oracle: dict) -> dict:
    """Preserve the proof level even in the compact merge_worker response."""
    gate = oracle.get("gate")
    if not gate:
        return {"status": "skipped", "check_status": "declared", "reason": "no_command",
                "independent": False}
    label = "passed"
    if not gate["independent"]:
        label = "author_tested" if gate["provenance"] == "author_tested" else gate["evidence"]
    return {"status": "passed", "check_status": label, "reason": gate["evidence"],
            "receipt_id": gate["receipt_id"], "provenance": gate["provenance"],
            "independent": gate["independent"]}
