"""Workflow output is a candidate for parent review, never a task disposition."""

import hashlib
import json
import re
import sqlite3
import uuid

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


_JOB_STATES = {
    "completed": {"triggering", "triggered"},  # notification precedes finish_trigger
    "failed": {"failed"},
    "timed_out": {"expired"},
    "expired": {"expired"},
    "interrupted": {"failed", "cancelled"},
}


def _legacy_creation(connection, worker, anchor, wake, job):
    # Older jobs have only a caller-supplied creator name. Require the actual
    # bg_create tool result in this session. A deduplicated request can return
    # a job created by a different caller in the same scope.
    prefix = "Background job created: "
    for row in connection.execute("""
        SELECT r.content FROM logs r
         WHERE r.session_id=? AND r.id>? AND r.id<?
           AND r.type='tool_result' AND r.tool_name='mcp__orchestra__bg_create'
           AND r.tool_is_error=0 AND r.tool_use_id<>''
           AND EXISTS (SELECT 1 FROM logs t WHERE t.session_id=r.session_id AND t.type='tool'
                        AND t.tool_name=r.tool_name AND t.tool_use_id=r.tool_use_id
                        AND t.id>? AND t.id<r.id)
    """, (worker["session_id"], anchor["id"], wake["id"], anchor["id"])):
        if not row[0].startswith(prefix):
            continue
        try:
            receipt = json.loads(row[0][len(prefix):])
        except ValueError:
            continue
        if (isinstance(receipt, dict) and not receipt.get("deduplicated") and receipt.get("status") == "active"
                and receipt.get("id") == job["id"] and receipt.get("type") == job["type"]
                and receipt.get("target_name") == worker["name"]
                and receipt.get("target_scope") == worker["scope"]):
            return True
    return False


def _own_job_wake(connection, worker, anchor, wake, detail):
    jid, outcome = detail.get("ref"), detail.get("subtype")
    if (wake["origin"] != "background_task" or not isinstance(jid, str) or not jid
            or not isinstance(outcome, str) or outcome not in _JOB_STATES
            or detail != {"ref": jid, "senders": [jid], "subtype": outcome}):
        return False
    if not wake["event_id"]:
        # A soft drain parks the input as a durable delivery. Its log loses
        # the direct event ID, so require the exact submitted parking receipt.
        from app.restart_drain import NS_DRAIN

        delivery_id = str(uuid.uuid5(NS_DRAIN, f"bg:{jid}:{outcome}"))
        if not connection.execute("""
            SELECT 1 FROM message_deliveries WHERE delivery_id=? AND user_log_id=?
               AND source_principal='platform:drain-park' AND state='SUBMITTED'
               AND target_session_id=? AND target_scope=? AND target_task_id=?
               AND origin='background_task' AND origin_detail=? AND message_kind='background_task'
        """, (delivery_id, wake["id"], worker["session_id"], worker["scope"],
              worker["assignment"]["task_id"], wake["origin_detail"])).fetchone():
            return False
    elif wake["event_id"] != f"bgjob:v1:{jid}:{outcome}":
        return False
    job = connection.execute("""
        SELECT id,type,status,config FROM bg_jobs
         WHERE id=? AND target_session_id=? AND target_name=? AND target_scope=?
           AND created_by_name=? AND created_at>? AND created_at<=?
    """, (jid, worker["session_id"], worker["name"], worker["scope"],
          worker["name"], anchor["ts"], wake["ts"])).fetchone()
    if not job or job["status"] not in _JOB_STATES[outcome]:
        return False
    config = json.loads(job["config"])
    if not isinstance(config, dict):
        return False
    if "_creator_session_id" in config:
        return config["_creator_session_id"] == worker["session_id"]
    return _legacy_creation(connection, worker, anchor, wake, job)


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

    # A job can steer a running turn or wake the worker after a successful
    # intermediate end. Neither case may reuse earlier progress as the answer.
    anchor = None
    consumed = set()
    text = ""
    ended = False
    waiting = False
    for row in connection.execute("""
        SELECT id,ts,type,content,origin,origin_detail,event_id FROM logs WHERE session_id=? AND id>=?
           AND (type IN ('user_message','text') OR (type='status' AND
                (content LIKE 'turn ended (%' OR content='waiting for bg jobs')))
         ORDER BY id
    """, (sid, delivery[0])):
        if row["id"] == delivery[0]:
            if row["type"] == "user_message":
                anchor = row
            continue
        if row["type"] == "user_message":
            detail = json.loads(row["origin_detail"])
            if not isinstance(detail, dict) or not anchor:
                raise ValueError("workflow input changed")
            if _own_job_wake(connection, worker, anchor, row, detail):
                if detail["ref"] in consumed:
                    raise ValueError("workflow turn superseded")
                consumed.add(detail["ref"])
            elif (ended or row["origin"] in {"agent", "background_task"}
                  or not isinstance(detail.get("subtype"), str) or detail["subtype"] not in RESTART_INPUTS):
                raise ValueError("workflow turn superseded")
            ended = waiting = False
            text = ""
        elif row["type"] == "status" and row["content"] == "waiting for bg jobs":
            waiting = True
        elif ended:
            raise ValueError("workflow turn superseded")
        elif row["type"] == "text":
            text = row["content"]
        else:
            terminal = TURN_END.match(row["content"])
            if not terminal or terminal[1] not in SUCCESS_REASONS:
                raise ValueError("workflow turn failed")
            ended = True
    if (not anchor or waiting or not ended or not text.strip()
            or is_request_too_large(banner=text) or is_acp_error_banner(text)):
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
