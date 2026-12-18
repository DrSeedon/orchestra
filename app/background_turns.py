"""Escalate a failed background wake without re-submitting its source."""

from __future__ import annotations

import sqlite3
import uuid
from types import SimpleNamespace

from app import db, message_deliveries
from app.events import MessageProvenance
from app.restart_drain import _session_generation

_JOB_OUTCOMES = {"completed", "failed", "expired", "timed_out", "interrupted"}
_CRON = {"cron", "cron_command", "cron_command_timeout"}


def is_notice(p: MessageProvenance | None) -> bool:
    return bool(isinstance(p, MessageProvenance) and p.origin == "platform" and p.subtype == "undelivered"
                and p.orig_subtype == "background_turn_failed")


def mailbox_input(session, provenance: MessageProvenance) -> MessageProvenance:
    """Recover a held or steered notice for retry policy only, preserving mailbox authorship."""
    if provenance.origin != "platform" or provenance.subtype != "direct_message_recovery":
        return provenance
    try:
        row = message_deliveries._row(provenance.ref)
        if (row and row["source_principal"] == message_deliveries.BACKGROUND_FAILURE_PRINCIPAL
                and row["origin"] == "platform" and row["state"] == "WAITING_NEXT_TURN"
                and row["target_session_id"] == session.id and row["target_scope"] == session.scope
                and row["target_generation"] == _session_generation(session)):
            original = MessageProvenance.from_storage(row["origin"], row["origin_detail"])
            if is_notice(original) and original.ref == provenance.ref:
                return original
    except (sqlite3.Error, TypeError, ValueError):
        # A missing receipt must not change admission or block other mailbox rows.
        pass
    return provenance


def is_job_input(provenance: MessageProvenance | None) -> bool:
    if is_notice(provenance):
        return True
    if (not isinstance(provenance, MessageProvenance)
            or provenance.origin != "background_task" or not provenance.ref):
        return False
    if provenance.subtype == "direct_message_recovery":
        return True
    kind = provenance.orig_subtype if provenance.subtype == "codex_turn_end_hold" else provenance.subtype
    return kind in _JOB_OUTCOMES | _CRON and provenance.senders == (provenance.ref,)


def _parent(worker: dict) -> dict | None:
    if worker["parent_id"]:
        parent = db.get_session(worker["parent_id"])
    elif worker["parent_name"]:
        parent = db.get_session_by_name(worker["parent_name"], worker["scope"])
    else:
        return None
    if (parent and parent["id"] != worker["id"] and parent["scope"] == worker["scope"]
            and parent["status"] not in {"archived", "closed"}):
        return parent
    return None


def _notice_id(worker_id: str, event: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"orchestra:failed-wake:v1:{worker_id}:{event}"))


def read_failed_cron_source(parent_id: str, delivery_id: str) -> str | None:
    """Trusted local recovery only. Never log the result or expose it via receipt APIs."""
    row = message_deliveries._row(delivery_id)
    if (not message_deliveries._is_cron_delivery(row) or row["state"] != "SUBMITTED"
            or row["source_scope"] != row["target_scope"]):
        return None
    worker = db.get_session(row["target_session_id"])
    parent = _parent(worker) if worker else None
    if not parent or parent["id"] != parent_id or parent["scope"] != row["target_scope"]:
        return None
    notice = message_deliveries._row(_notice_id(worker["id"], delivery_id))
    if (notice and notice["source_principal"] == message_deliveries.BACKGROUND_FAILURE_PRINCIPAL
            and notice["target_session_id"] == parent_id
            and notice["target_scope"] == parent["scope"]
            and notice["target_generation"] == _session_generation(SimpleNamespace(**parent))
            and row["target_generation"] == _session_generation(SimpleNamespace(**worker))):
        return row["message"]
    return None


def escalate(session, provenance: MessageProvenance, delivery_id: str, turn_key: str,
             model_error: str = "") -> None:
    """Retry only local acceptance. Never rearm a failed or ambiguous dispatch."""
    try:
        _record(session, provenance, delivery_id, turn_key, model_error)
    except sqlite3.OperationalError:
        _record(session, provenance, delivery_id, turn_key, model_error)


def _record(session, provenance, delivery_id, turn_key, model_error):
    """Commit a separate, generation-bound parent receipt before publishing idle."""
    if provenance.subtype == "direct_message_recovery":
        delivery_id = provenance.ref
    if delivery_id:
        row = message_deliveries._row(delivery_id)
        if (not row or row["origin"] != "background_task"
                or row["target_generation"] != _session_generation(session)
                or row["target_session_id"] != session.id or row["target_scope"] != session.scope
                or row["state"] not in {"SUBMITTED", "WAITING_NEXT_TURN"}):
            raise ValueError("unbound wake receipt")
        provenance = MessageProvenance.from_storage(row["origin"], row["origin_detail"])
        if not is_job_input(provenance) or provenance.subtype == "direct_message_recovery":
            raise ValueError("invalid wake receipt")

    kind = provenance.orig_subtype if provenance.subtype == "codex_turn_end_hold" else provenance.subtype
    job_id = provenance.ref
    event = delivery_id or (f"bgjob:v1:{job_id}:{kind}" if kind in _JOB_OUTCOMES else turn_key)
    key = _notice_id(session.id, event)
    if message_deliveries._row(key) is not None:
        return
    identity = f"worker_id={session.id} job_id={job_id} wake={kind} event={event}"
    if model_error in {"server_error", "reader_failure", "rate_limit"}:
        identity += f" error={model_error}"
    worker = db.get_session(session.id)
    parent = _parent(worker) if worker and worker["scope"] == session.scope else None
    if (not parent or (session.parent_id and session.parent_id != parent["id"])
            or (not session.parent_id and session.parent_name != parent["name"])):
        session._log("warning", f"Background turn failed with no eligible parent. {identity}")
        return
    recovery = (
        f"Recover the exact signal locally with parent_id={parent['id']} and delivery_id={delivery_id} "
        "using app.background_turns.read_failed_cron_source(parent_id, delivery_id) in this scope only."
        if delivery_id and kind in {"cron", "cron_command"} else
        "Inspect the original job result and worker history in this scope only."
    )
    text = (
        f"Background turn failed after submission. {identity}. {recovery} "
        "Keep the signal private. Check prior effects before acting. "
        "Do not rerun the source command or repeat tool calls."
    )
    _, status = message_deliveries.accept_message_delivery_now(
        delivery_id=key, source_principal=message_deliveries.BACKGROUND_FAILURE_PRINCIPAL,
        source_name="Orchestra", source_scope=session.scope,
        target_session_id=parent["id"], target_name=parent["name"],
        target_scope=parent["scope"], target_task_id=parent["task_id"],
        target_generation=_session_generation(SimpleNamespace(**parent)),
        message=text, rendered_message=text,
        provenance=MessageProvenance("platform", ("Orchestra",), "undelivered", key, "background_turn_failed"),
    )
    if status != 202:
        raise RuntimeError("parent notice conflict")
    session._log("status", f"Background turn failure queued for parent. notice={key}")
