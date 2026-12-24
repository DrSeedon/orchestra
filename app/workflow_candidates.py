"""Workflow output is a candidate for parent review, never a task disposition."""

import hashlib
import json
import re
import sqlite3

from app import db
from app.session_state import RESTART_INPUTS
from app.task_refs import task_ref


def ensure_schema(connection: sqlite3.Connection) -> None:
    # Session, delivery and log rows can disappear after automatic archival.
    connection.execute("""
        CREATE TABLE IF NOT EXISTS candidate_result_receipts (
            evidence_id TEXT PRIMARY KEY NOT NULL,
            workflow_run_id TEXT NOT NULL,
            parent_session_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            task_run_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            task_stable_id TEXT NOT NULL,
            sync_revision INTEGER NOT NULL,
            task_revision TEXT NOT NULL,
            contract_sha256 TEXT NOT NULL,
            delivery_id TEXT NOT NULL,
            result_sha256 TEXT NOT NULL,
            UNIQUE(workflow_run_id, session_id, delivery_id)
        )
    """)


def get_candidate(connection: sqlite3.Connection, evidence_id: str) -> dict | None:
    row = connection.execute(
        "SELECT * FROM candidate_result_receipts WHERE evidence_id=?", (evidence_id,)
    ).fetchone()
    return dict(row) if row else None


def _digest(value) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def contract_sha256(task) -> str:
    return _digest([task["acceptance_command"], json.loads(task["acceptance_oracle_json"] or "{}")])


def candidate_evidence_id(values: dict) -> str:
    return "candidate:" + _digest({k: v for k, v in values.items() if k != "evidence_id"})


def assignment(connection, run, worker):
    """Pin at registration, then require exactly the same live binding at submission."""
    rows = connection.execute("""
        SELECT r.receipt_id AS task_run_id, r.task_id, r.task_stable_id,
               t.ref_prefix, t.par_number, t.sync_revision, t.task_revision,
               t.acceptance_command, t.acceptance_oracle_json
          FROM sessions s JOIN review_receipts r ON r.session_id=s.id AND r.task_id=s.task_id
          JOIN tm_tasks t ON t.stable_id=r.task_stable_id AND t.worker_session_id=s.id
          JOIN tm_projects p ON p.id=t.project_id
         WHERE s.id=? AND s.name=? AND s.parent_id=? AND s.scope=?
           AND s.status NOT IN ('archived','closed','interrupted') AND NOT s.needs_switch
           AND r.scope=RTRIM(s.scope,'/') AND RTRIM(p.scope,'/')=r.scope
           AND r.subject_kind='task_run' AND r.status='requested'
           AND t.status='in_progress' AND t.stable_id<>'' AND t.task_revision<>''
    """, (worker["session_id"], worker["name"], run["parent_session_id"], run["scope"])).fetchall()
    if len(rows) != 1 or task_ref(rows[0]) != rows[0]["task_id"]:
        raise ValueError("workflow assignment unavailable")
    task = rows[0]
    return dict(task_run_id=task["task_run_id"], task_id=task["task_id"],
                task_stable_id=task["task_stable_id"], sync_revision=task["sync_revision"],
                task_revision=task["task_revision"], contract_sha256=contract_sha256(task))


def _reply_digest(connection, run, worker, delivery_id):
    from app.workflow_sdk import (
        SUCCESS_REASONS, TURN_END, is_acp_error_banner, is_request_too_large,
    )

    sid = worker["session_id"]
    if delivery_id == worker["initial_delivery_id"]:
        delivery = connection.execute("""
            SELECT user_log_id FROM initial_deliveries
             WHERE delivery_id=? AND session_id=? AND scope=? AND state='SUBMITTED'
        """, (delivery_id, sid, run["scope"])).fetchone()
    else:
        delivery = connection.execute("""
            SELECT user_log_id FROM message_deliveries
             WHERE delivery_id=? AND target_session_id=? AND target_scope=?
               AND source_principal=? AND source_session_id=? AND state='SUBMITTED'
        """, (delivery_id, sid, run["scope"], f"workflow:{run['run_id']}",
              run["parent_session_id"])).fetchone()
    if not delivery or not delivery[0]:
        raise ValueError("workflow delivery not submitted")

    # Mirror the SDK's last assistant text in the submitted turn. A later input
    # cannot supply that turn's answer. Recovery starts a fresh output window.
    anchored = False
    text = ""
    ended = False
    for row in connection.execute("""
        SELECT id,type,content,origin_detail FROM logs WHERE session_id=? AND id>=?
           AND (type IN ('user_message','text') OR (type='status' AND content LIKE 'turn ended (%'))
         ORDER BY id
    """, (sid, delivery[0])):
        if row["id"] == delivery[0]:
            anchored = row["type"] == "user_message"
            continue
        if ended:
            raise ValueError("workflow turn superseded")
        if row["type"] == "user_message":
            if json.loads(row["origin_detail"]).get("subtype") not in RESTART_INPUTS:
                raise ValueError("workflow input changed")
            text = ""
        elif row["type"] == "text":
            text = row["content"]
        else:
            terminal = TURN_END.match(row["content"])
            if not terminal or terminal[1] not in SUCCESS_REASONS:
                raise ValueError("workflow turn failed")
            ended = True
    if not anchored or not ended or not text.strip() or is_request_too_large(banner=text) or is_acp_error_banner(text):
        raise ValueError("no successful workflow reply")
    return hashlib.sha256(text.encode()).hexdigest()


def preserve(run, worker, delivery_id: str, result_sha256: str) -> dict:
    """Commit a proof only for the exact result the SDK observed after validation."""
    from app.workflow_runs import restart_pending

    if (not isinstance(delivery_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", delivery_id)
            or not isinstance(result_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", result_sha256)):
        raise ValueError("invalid candidate")
    pin = worker.get("assignment")
    if not pin or worker["scope"] != run["scope"]:
        raise ValueError("unbound workflow worker")
    values = dict(workflow_run_id=run["run_id"], parent_session_id=run["parent_session_id"],
                  session_id=worker["session_id"], **pin, delivery_id=delivery_id,
                  result_sha256=result_sha256)
    evidence_id = candidate_evidence_id(values)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute("""
            SELECT * FROM candidate_result_receipts
             WHERE workflow_run_id=? AND session_id=? AND delivery_id=?
        """, (run["run_id"], worker["session_id"], delivery_id)).fetchone()
        if existing:
            if existing["evidence_id"] != evidence_id:
                raise ValueError("workflow candidate conflict")
            return dict(existing)
        if restart_pending(worker["session_id"], connection=connection):
            raise ValueError("worker recovering")
        if assignment(connection, run, worker) != pin:
            raise ValueError("workflow assignment changed")
        if _reply_digest(connection, run, worker, delivery_id) != result_sha256:
            raise ValueError("workflow result mismatch")
        values["evidence_id"] = evidence_id
        connection.execute(
            f"INSERT INTO candidate_result_receipts ({','.join(values)}) "
            f"VALUES ({','.join(':'+key for key in values)})", values,
        )
        return values
