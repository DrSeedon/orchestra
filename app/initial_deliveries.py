"""Durable acceptance and dispatch for initial worker deliveries (#311)."""

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from app import db
from app.errtext import err_text
from app.events import MessageProvenance
from app.session_state import TargetUnavailable
from app.quota_queue import quota_wait_action, released_error, wait_error


SCHEMA_VERSION = 2
_runner_tasks: dict[str, asyncio.Task[None]] = {}
logger = logging.getLogger("orchestra.initial_deliveries")


# One-release tombstone. Historical deliveries stored the rendered header in
# the message and the original reference in the session's spawn intent.
_RENDERED_TEMPLATE = re.compile(
    r"^\[Template: [a-z0-9][a-z0-9_-]{0,47}@[a-f0-9]{8} "
    r"\((?:project|overlay-global|overlay-project)\)\](?:\r?\n|$)"
)
TEMPLATE_REMOVED = {
    "code": "template_removed",
    "message": "Worker Templates were removed. Use project Skills or workflow_run.",
    "retryable": False,
    "outcome_unknown": False,
}


def references_template(message: str) -> bool:
    return bool(_RENDERED_TEMPLATE.match(message))


def removed_response() -> dict:
    return {"ok": False, "code": TEMPLATE_REMOVED["code"], "error": TEMPLATE_REMOVED}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_action(row: sqlite3.Row | dict) -> dict | None:
    state = row["state"]
    delivery_id = row["delivery_id"]
    if state in {"QUEUED", "PREPARING"}:
        return {
            "code": "WAIT_FOR_DELIVERY",
            "tool": None,
            "arguments": {"delivery_id": delivery_id},
            "retryable": False,
            "message": (
                "This initial task is queued for delivery now; the quota gate is not "
                "holding it. If the spawn call outcome was "
                "unclear, repeat the same spawn_worker call with the same delivery_id; "
                "it returns this receipt without creating another worker or task."
            ),
        }
    if state == "WAITING_QUOTA":
        return quota_wait_action(row)
    if state == "FAILED_BEFORE_SUBMIT":
        if _removed_delivery(row["session_id"], delivery_id, row["message"]):
            return dict(TEMPLATE_REMOVED, tool=None, arguments={})
        failure = json.loads(row["error_json"] or "{}")
        if failure.get("retryable") is False:
            return dict(failure, tool=None, arguments={})
        return {
            "code": "RETRY_SAME_DELIVERY",
            "tool": "retry_initial_delivery",
            "arguments": {
                "name": row["worker_name"],
                "task": row["message"],
                "delivery_id": delivery_id,
            },
            "retryable": True,
            "message": "Retry only this known-not-submitted delivery with the same id.",
        }
    if state in {"DISPATCHING", "DELIVERY_UNKNOWN"}:
        return {
            "code": "REPEAT_SPAWN_SAME_ID",
            "tool": None,
            "arguments": {"delivery_id": delivery_id},
            "retryable": False,
            "message": (
                "Provider acceptance may have occurred. Repeat the same spawn_worker "
                "call with the same delivery_id to get its existing receipt; do not "
                "create a new worker or use a new id."
            ),
        }
    if state == "SUBMITTED":
        return {
            "code": "NONE",
            "tool": None,
            "arguments": {},
            "retryable": False,
            "message": "Provider submission is recorded; no retry is allowed.",
        }
    if state == "CANCELLED":
        return {
            "code": "CANCELLED",
            "tool": None,
            "arguments": {"delivery_id": delivery_id},
            "retryable": False,
            "message": "The initial task was cancelled before provider submission.",
        }
    return {
        "code": "QUARANTINED_DELIVERY_STATE",
        "tool": None,
        "arguments": {"delivery_id": delivery_id},
        "retryable": False,
        "message": (
            f"Delivery state {state!r} is unsupported; do not retry automatically."
        ),
    }


def _payload_hash(
    *,
    session_id: str,
    worker_name: str,
    scope: str,
    sender: str,
    message: str,
    provenance: MessageProvenance,
) -> str:
    origin, origin_detail = provenance.to_storage()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "worker_name": worker_name,
        "scope": scope,
        "sender": sender,
        "message": message,
        "origin": origin,
        "origin_detail": json.loads(origin_detail),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_delivery_id(delivery_id: str) -> str:
    value = str(delivery_id)
    uuid.UUID(value)
    return value


def _resource(row: sqlite3.Row | dict) -> dict:
    error = json.loads(row["error_json"]) if row["error_json"] else None
    return {
        "ok": True,
        "delivery_id": row["delivery_id"],
        "delivery_state": row["state"],
        "payload_hash": row["payload_hash"],
        "status_url": f"/api/initial-deliveries/{row['delivery_id']}",
        "provider_ref": row["provider_ref"],
        "error": error,
        "next_action": _next_action(row),
    }


def get_initial_delivery(delivery_id: str, scope: str) -> dict | None:
    """Return one delivery only when its scope matches the caller's scope."""
    delivery_id = _validate_delivery_id(delivery_id)
    with db._conn() as connection:
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=? AND scope=?",
            (delivery_id, scope),
        ).fetchone()
    return _resource(row) if row else None


def _task_sha(task: str) -> str:
    return hashlib.sha256(task.encode()).hexdigest()


def record_spawn_intent(
    session_id: str,
    delivery_id: str,
    task: str,
) -> None:
    """Remember who created this worker and for which task, to vet a retried spawn."""
    payload: dict[str, str] = {"delivery_id": delivery_id, "task_sha": _task_sha(task)}
    db.kv_set(
        f"spawn_intent:{session_id}",
        json.dumps(payload),
    )


def get_spawn_intent(session_id: str, connection: sqlite3.Connection | None = None) -> dict:
    """Return the persisted spawn intent dict for ``session_id``, or ``{}``."""
    key = f"spawn_intent:{session_id}"
    if connection is None:
        raw = db.kv_get(key)
    else:
        row = connection.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        raw = row["value"] if row else ""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _removed_delivery(session_id: str, delivery_id: str, message: str,
                      connection: sqlite3.Connection | None = None) -> bool:
    if references_template(message):
        return True
    intent = get_spawn_intent(session_id, connection)
    return intent.get("delivery_id") == delivery_id and bool(intent.get("template_id"))


def spawn_resume_verdict(
    session_id: str, delivery_id: str, task: str, scope: str,
    *, status: str, total_turns: int,
) -> dict | None:
    """Only the original delivery and task may adopt a fresh worker."""
    intent = get_spawn_intent(session_id)
    if intent.get("delivery_id") != delivery_id:
        return {
            "code": "SPAWN_DELIVERY_ID_MISMATCH",
            "message": "a worker with this name belongs to another delivery_id; use a new "
                       "worker name for a separate spawn, or retry with the original "
                       "delivery_id",
        }
    if intent.get("template_id") or references_template(task):
        return TEMPLATE_REMOVED
    if intent.get("task_sha") != _task_sha(task):
        return {
            "code": "SPAWN_TASK_MISMATCH",
            "message": "this delivery_id was created with different task text; retry with "
                       "the original exact task text, or use a new worker name and "
                       "delivery_id for a different task",
        }
    if get_initial_delivery(delivery_id, scope) is not None:
        return None
    if total_turns > 0 or status != "idle":
        return {
            "code": "SPAWN_SESSION_NOT_FRESH",
            "message": f"worker already {status or 'unknown'} with {total_turns} turns; "
                       "the initial task is not re-delivered",
        }
    return None


def ensure_delivery_runner(delivery_id: str) -> None:
    """Start at most one local runner for a committed delivery."""
    from app.restart_drain import is_draining

    if is_draining():
        return
    current = _runner_tasks.get(delivery_id)
    if current is not None and not current.done():
        return
    task = asyncio.create_task(
        run_initial_delivery(delivery_id),
        name=f"initial-delivery:{delivery_id}",
    )
    _runner_tasks[delivery_id] = task
    task.add_done_callback(_observe_runner)


async def accept_initial_delivery(
    *,
    delivery_id: str,
    session_id: str,
    worker_name: str,
    scope: str,
    sender: str,
    message: str,
    provenance: MessageProvenance,
    quota_wait=None,
    preflight=None,
) -> tuple[dict, int]:
    """Atomically accept an idempotent delivery, then wake its runner once."""
    from app import initial_delivery_events

    delivery_id = _validate_delivery_id(delivery_id)
    # A retry may supply the raw task even though the immutable delivery stored
    # a rendered message. Reject it before new-turn admission or a model switch.
    with db._conn() as lookup:
        if _removed_delivery(session_id, delivery_id, message, lookup):
            return removed_response(), 410
        saved = lookup.execute(
            "SELECT message FROM initial_deliveries WHERE delivery_id=? AND session_id=? AND scope=?",
            (delivery_id, session_id, scope),
        ).fetchone()
    if saved and references_template(saved["message"]):
        return removed_response(), 410
    if preflight is not None:
        quota_wait = await preflight(session_id)
    initial_delivery_events.ensure_schema()
    payload_hash = _payload_hash(
        session_id=session_id,
        worker_name=worker_name,
        scope=scope,
        sender=sender,
        message=message,
        provenance=provenance,
    )
    origin, origin_detail = provenance.to_storage()
    now = _now()
    connection = db._conn()
    wake_runner = False
    resource = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row:
            if row["payload_hash"] != payload_hash:
                connection.rollback()
                return {
                    "ok": False,
                    "delivery_id": delivery_id,
                    "error": {
                        "code": "IDEMPOTENCY_CONFLICT",
                        "message": "delivery id is already bound to another payload",
                    },
                }, 409
            if row["state"] == "FAILED_BEFORE_SUBMIT" and not TargetUnavailable.is_terminal(row):
                cursor = connection.execute(
                    """UPDATE initial_deliveries
                       SET state='PREPARING', error_json=NULL, updated_at=?
                       WHERE delivery_id=? AND state='FAILED_BEFORE_SUBMIT'""",
                    (now, delivery_id),
                )
                row = connection.execute(
                    "SELECT * FROM initial_deliveries WHERE delivery_id=?",
                    (delivery_id,),
                ).fetchone()
                resource = _resource(row)
                connection.commit()
                wake_runner = cursor.rowcount == 1
            elif row["state"] == "WAITING_QUOTA":
                if quota_wait is None:
                    cursor = connection.execute(
                        """UPDATE initial_deliveries
                           SET state='QUEUED', error_json=?, updated_at=?
                           WHERE delivery_id=? AND state='WAITING_QUOTA'""",
                        (json.dumps(released_error(), ensure_ascii=False), now, delivery_id),
                    )
                    wake_runner = cursor.rowcount == 1
                else:
                    connection.execute(
                        "UPDATE initial_deliveries SET error_json=? WHERE delivery_id=? "
                        "AND state='WAITING_QUOTA'",
                        (json.dumps(wait_error(quota_wait, delivery_id=delivery_id), ensure_ascii=False), delivery_id),
                    )
                row = connection.execute(
                    "SELECT * FROM initial_deliveries WHERE delivery_id=?",
                    (delivery_id,),
                ).fetchone()
                resource = _resource(row)
                connection.commit()
            else:
                connection.commit()
                return _resource(row), 202
        else:
            state = "WAITING_QUOTA" if quota_wait is not None else "QUEUED"
            error_json = (
                json.dumps(wait_error(quota_wait, delivery_id=delivery_id), ensure_ascii=False)
                if quota_wait is not None else None
            )
            connection.execute(
                """INSERT INTO initial_deliveries (
                       delivery_id, schema_version, session_id, worker_name, scope,
                       sender, message, origin, origin_detail, payload_hash,
                       state, error_json, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    delivery_id,
                    SCHEMA_VERSION,
                    session_id,
                    worker_name,
                    scope,
                    sender,
                    message,
                    origin,
                    origin_detail,
                    payload_hash,
                    state,
                    error_json,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM initial_deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            resource = _resource(row)
            if quota_wait is not None:
                initial_delivery_events.record_waiting(
                    connection, row, str(quota_wait.reason or "quota gate is closed"),
                    covered_by_receipt=True,
                )
            connection.commit()
            wake_runner = quota_wait is None
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if wake_runner:
        ensure_delivery_runner(delivery_id)
    return resource, 202


def cancel_initial_delivery(
    delivery_id: str, source_session_id: str | None,
) -> tuple[dict, int]:
    """Cancel a queued initial task only while it has not entered PREPARING."""
    delivery_id = _validate_delivery_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": {"code": "NOT_FOUND"}}, 404
        if source_session_id is not None:
            source = db.get_session(source_session_id)
            if (
                source is None
                or source.get("name") != row["sender"]
                or source.get("scope") != row["scope"]
            ):
                return {"ok": False, "error": {"code": "NOT_FOUND"}}, 404
        if row["state"] == "CANCELLED":
            return _resource(row), 200
        if row["state"] not in {"WAITING_QUOTA", "QUEUED"}:
            return {
                "ok": False,
                "delivery_id": delivery_id,
                "delivery_state": row["state"],
                "error": {
                    "code": "NOT_CANCELLABLE",
                    "message": (
                        f"initial delivery is {row['state']}: only WAITING_QUOTA or "
                        "QUEUED tasks can be cancelled before provider submission"
                    ),
                },
            }, 409
        connection.execute(
            """UPDATE initial_deliveries SET state='CANCELLED', error_json=NULL,
               updated_at=? WHERE delivery_id=? AND state IN ('WAITING_QUOTA','QUEUED')""",
            (_now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        if row["state"] != "CANCELLED":
            return {
                "ok": False,
                "delivery_id": delivery_id,
                "delivery_state": row["state"],
                "error": {"code": "NOT_CANCELLABLE"},
            }, 409
        resource = _resource(row)

    try:
        from app import message_deliveries

        message_deliveries.ensure_target_runner(row["session_id"])
    except Exception as error:
        logger.warning("runner wake after initial delivery cancel failed: %s", err_text(error))
    return resource, 200


def prepare_initial_delivery(delivery_id: str) -> dict:
    """Commit the sole user log and QUEUED -> PREPARING atomically."""
    delivery_id = _validate_delivery_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        # A queued task restored after an upgrade must not bypass the HTTP tombstone.
        if row["state"] in {"QUEUED", "PREPARING"} and _removed_delivery(
            row["session_id"], delivery_id, row["message"], connection,
        ):
            row = connection.execute(
                """UPDATE initial_deliveries
                   SET state='FAILED_BEFORE_SUBMIT', error_json=?, updated_at=?
                   WHERE delivery_id=? RETURNING *""",
                (json.dumps(TEMPLATE_REMOVED), _now(), delivery_id),
            ).fetchone()
            return _resource(row)
        if row["state"] == "QUEUED":

            cursor = connection.execute(
                """INSERT INTO logs (
                       session_id, ts, type, content, origin, origin_detail
                   ) VALUES (?, ?, 'user_message', ?, ?, ?)""",
                (
                    row["session_id"], _now(), row["message"],
                    row["origin"], row["origin_detail"],
                ),
            )
            user_log_id = cursor.lastrowid
            connection.execute(
                """UPDATE initial_deliveries
                   SET state='PREPARING', user_log_id=?, error_json=NULL, updated_at=?
                   WHERE delivery_id=? AND state='QUEUED'""",
                (user_log_id, _now(), delivery_id),
            )
            row = connection.execute(
                "SELECT * FROM initial_deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
        elif row["state"] != "PREPARING":
            return {**_resource(row), "user_log_id": row["user_log_id"]}

        if row["user_log_id"] is None:
            raise RuntimeError(
                f"PREPARING delivery has no immutable user log: {delivery_id}"
            )
        user_log = connection.execute(
            "SELECT content FROM logs WHERE id=? AND session_id=?",
            (row["user_log_id"], row["session_id"]),
        ).fetchone()
        if user_log is None:
            raise RuntimeError(
                f"PREPARING delivery user log is missing: {delivery_id}"
            )
        return {
            **_resource(row),
            "user_log_id": row["user_log_id"],
            "history_user_message": user_log["content"],
            "provenance": MessageProvenance.from_storage(
                row["origin"], row["origin_detail"]
            ),
        }


def mark_initial_delivery_dispatching(delivery_id: str) -> dict:
    """Commit the fail-closed boundary immediately before provider submission."""
    delivery_id = _validate_delivery_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] != "PREPARING" or row["user_log_id"] is None:
            raise RuntimeError(
                f"initial delivery {delivery_id} cannot dispatch from {row['state']}"
            )
        connection.execute(
            """UPDATE initial_deliveries
               SET state='DISPATCHING', updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""",
            (_now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        return _resource(row)


def mark_initial_delivery_submitted(
    delivery_id: str, *, provider_ref: str | None = None,
) -> dict:
    """Record that the backend submission call returned successfully."""
    from app import initial_delivery_events

    delivery_id = _validate_delivery_id(delivery_id)
    provider_ref = provider_ref if isinstance(provider_ref, str) and provider_ref else None
    initial_delivery_events.ensure_schema()
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] == "SUBMITTED":
            return _resource(row)
        if row["state"] != "DISPATCHING":
            raise RuntimeError(
                f"initial delivery {delivery_id} cannot submit from {row['state']}"
            )
        connection.execute(
            """UPDATE initial_deliveries
               SET state='SUBMITTED', provider_ref=?, error_json=NULL, updated_at=?
               WHERE delivery_id=? AND state='DISPATCHING'""",
            (provider_ref, _now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        initial_delivery_events.record_submitted(connection, row)
        return _resource(row)


def _unknown_error(error: BaseException, *, orphaned: bool = False) -> dict:
    return {
        "code": "DELIVERY_OUTCOME_UNKNOWN",
        "message": (
            "Server restarted while provider acceptance was in flight; delivery may "
            "already have been accepted."
            if orphaned
            else f"Provider acceptance outcome is unknown: {err_text(error)}"
        ),
        "retryable": False,
        "outcome_unknown": True,
        "details": {
            "phase": "PROVIDER_CALL_STARTED",
            "exception_type": type(error).__name__,
        },
    }


def _not_submitted_error(error: BaseException) -> dict:
    return {
        "code": "DELIVERY_NOT_SUBMITTED",
        "message": f"Provider submission did not begin: {err_text(error)}",
        "retryable": True,
        "outcome_unknown": False,
        "details": {
            "phase": "PRE_PROVIDER",
            "exception_type": type(error).__name__,
        },
    }


def mark_initial_delivery_waiting_quota(delivery_id: str, decision) -> dict:
    """Гейт квот отбил первое задание до провайдера: оно ждёт его снятия, а не пропадает.

    Строку пользовательского лога убираем (панель не должна показывать недоставленное
    доставленным); при выпуске `prepare_initial_delivery` заведёт её заново.
    """
    from app import initial_delivery_events

    delivery_id = _validate_delivery_id(delivery_id)
    initial_delivery_events.ensure_schema()
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] != "PREPARING":
            return _resource(row)
        connection.execute(
            """UPDATE initial_deliveries
               SET state='WAITING_QUOTA', error_json=?, updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""",
            (json.dumps(wait_error(decision, delivery_id=delivery_id), ensure_ascii=False), _now(), delivery_id),
        )
        if row["user_log_id"] is not None:
            connection.execute(
                "UPDATE initial_deliveries SET user_log_id=NULL WHERE delivery_id=?",
                (delivery_id,),
            )
            connection.execute(
                "DELETE FROM logs WHERE id=? AND session_id=? AND type='user_message'",
                (row["user_log_id"], row["session_id"]),
            )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        initial_delivery_events.record_waiting(
            connection, row, str(decision.reason or "quota gate is closed"),
            covered_by_receipt=False,
        )
        return _resource(row)


def mark_initial_delivery_requeued(delivery_id: str) -> dict:
    """Return a pre-submit initial delivery to QUEUED when parked by drain (never FAILED)."""
    delivery_id = _validate_delivery_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] != "PREPARING":
            return _resource(row)
        connection.execute(
            """UPDATE initial_deliveries
               SET state='QUEUED', error_json=NULL, updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""",
            (_now(), delivery_id),
        )
        if row["user_log_id"] is not None:
            connection.execute(
                "UPDATE initial_deliveries SET user_log_id=NULL WHERE delivery_id=?",
                (delivery_id,),
            )
            connection.execute(
                "DELETE FROM logs WHERE id=? AND session_id=? AND type='user_message'",
                (row["user_log_id"], row["session_id"]),
            )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        return _resource(row)


def mark_initial_delivery_failed_before_submit(
    delivery_id: str, error: BaseException,
) -> dict:
    """Record a committed delivery whose provider call provably did not begin."""
    delivery_id = _validate_delivery_id(delivery_id)
    error_json = json.dumps(
        _not_submitted_error(error),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] == "FAILED_BEFORE_SUBMIT":
            return _resource(row)
        if row["state"] != "PREPARING":
            return _resource(row)
        connection.execute(
            """UPDATE initial_deliveries
               SET state='FAILED_BEFORE_SUBMIT', error_json=?, updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""",
            (error_json, _now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        from app.message_deliveries import record_delivery_failure

        record_delivery_failure(connection, row, initial=True)
        return _resource(row)


def mark_initial_delivery_unknown(
    delivery_id: str, error: BaseException, *, orphaned: bool = False,
) -> dict:
    """Quarantine an ambiguous dispatch without making it replayable."""
    delivery_id = _validate_delivery_id(delivery_id)
    error_json = json.dumps(
        _unknown_error(error, orphaned=orphaned),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"initial delivery not found: {delivery_id}")
        if row["state"] in {"DELIVERY_UNKNOWN", "SUBMITTED"}:
            return _resource(row)
        if row["state"] != "DISPATCHING":
            return _resource(row)
        connection.execute(
            """UPDATE initial_deliveries
               SET state='DELIVERY_UNKNOWN', error_json=?, updated_at=?
               WHERE delivery_id=? AND state='DISPATCHING'""",
            (error_json, _now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        from app.message_deliveries import record_delivery_failure

        record_delivery_failure(connection, row, initial=True)
        return _resource(row)


class InitialDeliveryContext:
    """Session-side persistence hooks for one prepared initial delivery."""

    def __init__(
        self, delivery_id: str, *, history_user_message: str,
        provenance: MessageProvenance,
    ):
        self.delivery_id = _validate_delivery_id(delivery_id)
        self.history_user_message = history_user_message
        self.provenance = provenance
        self.dispatched = False

    async def before_submit(self) -> None:
        if self.dispatched:
            raise RuntimeError(f"initial delivery already dispatching: {self.delivery_id}")
        mark_initial_delivery_dispatching(self.delivery_id)
        self.dispatched = True

    async def mark_submitted(self, provider_ref: str | None = None) -> None:
        mark_initial_delivery_submitted(
            self.delivery_id,
            provider_ref=provider_ref,
        )

    async def mark_unknown(self, error: BaseException) -> None:
        if self.dispatched:
            mark_initial_delivery_unknown(self.delivery_id, error)


async def run_initial_delivery(delivery_id: str, *, manager=None) -> None:
    """Prepare and submit one delivery, never replaying an ambiguous dispatch."""
    prepared = prepare_initial_delivery(delivery_id)
    if prepared["delivery_state"] != "PREPARING":
        return
    if manager is None:
        from app.deps import manager as session_manager

        manager = session_manager
    from app import initial_delivery_events

    context = InitialDeliveryContext(
        delivery_id,
        history_user_message=prepared["history_user_message"],
        provenance=prepared["provenance"],
    )
    payload = _delivery_payload(delivery_id)
    try:
        await manager.send_initial_delivery(
            payload["session_id"],
            payload["message"],
            delivery=context,
            provenance=context.provenance,
        )
    except asyncio.CancelledError as error:
        from app.restart_drain import is_draining

        if context.dispatched:
            mark_initial_delivery_unknown(delivery_id, error)
        elif is_draining(manager):
            mark_initial_delivery_requeued(delivery_id)
        else:
            mark_initial_delivery_failed_before_submit(delivery_id, error)
        raise
    except Exception as error:
        from app.quota_gate import QuotaGateError
        from app.restart_drain import DrainingRefused

        if context.dispatched:
            mark_initial_delivery_unknown(delivery_id, error)
        elif isinstance(error, TargetUnavailable):
            from app.message_deliveries import fail_pending_target

            with db._conn() as connection:
                fail_pending_target(connection, payload["session_id"], str(error))
            return
        elif isinstance(error, DrainingRefused):
            mark_initial_delivery_requeued(delivery_id)
            return
        elif isinstance(error, QuotaGateError):
            mark_initial_delivery_waiting_quota(delivery_id, error.decision)
            return
        else:
            mark_initial_delivery_failed_before_submit(delivery_id, error)
        raise
    finally:
        try:
            from app.message_deliveries import notify_message_delivery_failure

            await notify_message_delivery_failure(delivery_id, manager=manager)
        except Exception:
            logger.exception("initial-delivery failure notification remains pending")
        try:
            initial_delivery_events.ensure_runner(manager)
        except Exception:
            logger.exception("could not start initial-delivery event notification runner")


def _delivery_payload(delivery_id: str) -> sqlite3.Row:
    with db._conn() as connection:
        row = connection.execute(
            "SELECT * FROM initial_deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"initial delivery not found: {delivery_id}")
    return row


def _observe_runner(task: asyncio.Task[None]) -> None:
    for delivery_id, current in list(_runner_tasks.items()):
        if current is task:
            _runner_tasks.pop(delivery_id, None)
            break
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        logger.exception("initial delivery runner failed")


def resume_queued_initial_deliveries() -> None:
    """Reopen known-unsubmitted initial deliveries after live drain cancel/timeout (no orphan kill)."""
    with db._conn() as connection:
        replayable = connection.execute(
            """SELECT delivery_id FROM initial_deliveries
               WHERE state IN ('QUEUED', 'PREPARING') ORDER BY created_at, delivery_id"""
        ).fetchall()
    for row in replayable:
        ensure_delivery_runner(row["delivery_id"])


async def recover_initial_deliveries() -> None:
    """Quarantine orphan dispatches and schedule only proven pre-submit states."""
    orphan_error = RuntimeError("orphaned provider dispatch")
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        dispatching = connection.execute(
            "SELECT delivery_id FROM initial_deliveries WHERE state='DISPATCHING'"
        ).fetchall()
        error_json = json.dumps(
            _unknown_error(orphan_error, orphaned=True),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        for row in dispatching:
            connection.execute(
                """UPDATE initial_deliveries
                   SET state='DELIVERY_UNKNOWN', error_json=?, updated_at=?
                   WHERE delivery_id=? AND state='DISPATCHING'""",
                (error_json, _now(), row["delivery_id"]),
            )
        replayable = connection.execute(
            """SELECT delivery_id FROM initial_deliveries
               WHERE state IN ('QUEUED', 'PREPARING') ORDER BY created_at, delivery_id"""
        ).fetchall()

    for row in replayable:
        ensure_delivery_runner(row["delivery_id"])
