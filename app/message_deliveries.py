"""Durable, caller-keyed direct-message acceptance and dispatch (#380)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from weakref import WeakSet, WeakValueDictionary

from app import db
from app.errtext import err_text
from app.events import MessageProvenance
from app.session_state import AgentStatus, DeliveryDeferred, TargetUnavailable, require_target
from app.quota_queue import quota_wait_action, wait_error

logger = logging.getLogger("orchestra.message_deliveries")
SCHEMA_VERSION = 2
BACKGROUND_FAILURE_PRINCIPAL = "platform:background-turn-failed"
FAILURE_NOTICE_BACKFILL_MAX_AGE = timedelta(hours=24)
_STEERED_PROVIDER_REF_PREFIX = "steered:"
# 02.11: WAITING_NEXT_TURN of a message a Codex orchestrator's running turn held for its
# end. Its mailbox copy keeps the order, so it does not block the target queue.
_TURN_END_HOLD_PROVIDER_REF = "turn_end_hold"
_CODEX_SETTLING = "Codex turn is settling; queue this message"
_ACP_ENDING = "Antigravity turn is ending; delivery deferred"
_ACP_DETACHED = "ACP backend detached for web restart"
_target_runner_tasks: dict[str, asyncio.Task[bool]] = {}
_stopping_loops: WeakSet[asyncio.AbstractEventLoop] = WeakSet()
_accept_locks = WeakValueDictionary()
_accept_tasks: set[asyncio.Task] = set()
_failure_notice_tasks: dict[str, asyncio.Task] = {}
_handoff_tasks: set[asyncio.Task] = set()
HANDOFF_PRINCIPAL = "internal:kesha_handoff"


def acknowledge_handoff(delivery_id: str, chat_id: int | None, target_name: str) -> bool:
    """A real reply wins even if a failure POST is already in flight."""
    if type(chat_id) is not int or not 0 < chat_id < 2**63:
        return False
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        return connection.execute(
            """UPDATE message_delivery_handoffs
               SET handoff_settled_at=CASE WHEN handoff_settlement_kind='replied'
                                           THEN handoff_settled_at ELSE ? END,
                   handoff_settlement_kind='replied'
               WHERE delivery_id=? AND reply_chat_id=? AND EXISTS (
                   SELECT 1 FROM message_deliveries d
                   WHERE d.delivery_id=message_delivery_handoffs.delivery_id
                     AND d.source_principal=? AND d.target_name=?
               )""",
            (_now(), delivery_id, chat_id, HANDOFF_PRINCIPAL, target_name),
        ).rowcount == 1


def _claim_handoff_failure(key, state):
    # Serialize with the originating failure transaction, even if it runs on a
    # DB worker. A rollback or a recovered steer leaves no eligible receipt.
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT d.delivery_id, d.target_name, h.reply_chat_id, d.state
               FROM message_deliveries d JOIN message_delivery_handoffs h USING (delivery_id)
               WHERE d.delivery_id=? AND d.state=? AND d.source_principal=? AND h.reply_chat_id>0
                 AND h.handoff_settled_at IS NULL AND h.handoff_notice_claimed_at IS NULL""",
            (key, state, HANDOFF_PRINCIPAL),
        ).fetchone()
        if row is not None:
            connection.execute(
                "UPDATE message_delivery_handoffs SET handoff_notice_claimed_at=? WHERE delivery_id=?",
                (_now(), key),
            )
        return row


def _settle_handoff_failure(key, kind):
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """UPDATE message_delivery_handoffs SET handoff_settled_at=?, handoff_settlement_kind=?
               WHERE delivery_id=? AND handoff_settled_at IS NULL""", (_now(), kind, key),
        )


async def _notify_handoff_failure(key, state):
    from app import kesha_handoff_callback

    async def still_pending():
        current = await db.run_session_db(_row, key)
        return current and current["state"] == state and current["handoff_settled_at"] is None

    try:
        row = await db.run_session_db(_claim_handoff_failure, key, state)
        if row is not None:
            kind = await kesha_handoff_callback.notify(row, still_pending=still_pending)
            if kind:
                await db.run_session_db(_settle_handoff_failure, key, kind)
    except Exception as exc:
        logger.error("Handoff %s failure notice failed (%s)", key, type(exc).__name__)


def schedule_handoff_failure(key: str, state: str) -> None:
    from app import kesha_handoff_callback

    if not kesha_handoff_callback.enabled():
        logger.debug("Handoff %s failure callbacks disabled", key)
        return

    def start():
        task = asyncio.create_task(_notify_handoff_failure(key, state))
        _handoff_tasks.add(task)
        task.add_done_callback(_handoff_tasks.discard)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # Archive and cancellation can commit on a DB worker. Use the existing
        # delivery loop without running any HTTP in the transaction.
        owner = sweeper_task()
        if owner is not None and owner.get_loop().is_running():
            try:
                owner.get_loop().call_soon_threadsafe(start)
                return
            except RuntimeError:
                pass  # The loop closed during shutdown.
        logger.error("Handoff %s failure notice has no active delivery loop", key)
    else:
        start()


class _TargetDeliveryLocks(WeakValueDictionary):
    """Keep restart_cli and the delivery runner on the same lock within each loop."""

    def setdefault(self, target_session_id: str, default: asyncio.Lock) -> asyncio.Lock:
        return super().setdefault((asyncio.get_running_loop(), target_session_id), default)


_target_delivery_locks = _TargetDeliveryLocks()


def report_receipt_accepted(result: object) -> bool:
    """Whether a parent report was delivered or retained by a durable delivery owner."""
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("isError"):
        return False
    state = result.get("delivery_state")
    if state is not None:
        return state in {
            "QUEUED", "PREPARING", "DISPATCHING", "WAITING_QUOTA", "WAITING_NEXT_TURN", "SUBMITTED",
        }
    return not result.get("error")


class _DispatchClaimLost(RuntimeError):
    """Another caller has moved the receipt past PREPARING."""


class TargetTaskChangedError(RuntimeError):
    """The accepted target lifecycle generation no longer matches."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_id(value: str) -> str:
    value = str(value)
    return str(uuid.UUID(value))


def _ensure_failure_notice_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS message_delivery_failure_notices (
               delivery_id TEXT PRIMARY KEY,
               source_session_id TEXT NOT NULL,
               target_name TEXT NOT NULL,
               error_json TEXT NOT NULL,
               created_at TEXT NOT NULL,
               delivered_at TEXT
           )"""
    )


def _insert_failure_warning(connection, row, event_id, content, origin, detail, *, require_scope=False):
    # Warning IDs are global. The nonempty predicate enables idx_logs_event_id.
    # An equal-ended range also permits a bounded seek if ANALYZE rejects
    # equality because the sampled IDs were all identical.
    connection.execute(
        """INSERT INTO logs (session_id, ts, type, content, event_id, origin, origin_detail)
           SELECT id, :ts, 'warning', :content, :event, :origin, :detail FROM sessions
           WHERE id=:target AND (NOT :require_scope OR scope=:scope)
             AND NOT EXISTS (
                 SELECT 1 FROM logs WHERE event_id=:event AND event_id <> ''
                   AND event_id BETWEEN :event AND :event
             )""",
        dict(ts=row["updated_at"], content=content, event=event_id, origin=origin, detail=detail,
             target=row["target_session_id"], require_scope=require_scope,
             scope=row["target_scope"] if require_scope else None),
    )


def record_delivery_failure(connection, row, *, initial: bool = False,
                            adopt_legacy: bool = False) -> None:
    """Persist direct/initial failure notification in the state-change transaction.

    A revision identifies a failed attempt, so retrying the same delivery id can
    fail loudly again while recovery of the same attempt stays idempotent.
    """
    source_principal = row["source_principal"] if "source_principal" in row.keys() else ""
    if (not initial and not adopt_legacy and source_principal == HANDOFF_PRINCIPAL
            and row["state"] == "FAILED_BEFORE_SUBMIT" and connection.execute(
                "SELECT 1 FROM message_delivery_handoffs WHERE delivery_id=? AND reply_chat_id>0",
                (row["delivery_id"],),
            ).fetchone()):
        schedule_handoff_failure(row["delivery_id"], row["state"])
    if not initial and source_principal == "http:unkeyed":
        # The legacy client has no receipt URL. Make failure visible in the
        # target chat even if the submitting process disconnected long ago.
        error = json.loads(row["error_json"] or "{}")
        event_id = f"send-failed:{row['delivery_id']}:{row['updated_at']}"
        _insert_failure_warning(
            connection, row, event_id,
            f"Message delivery {row['delivery_id']} {row['state']}: {error.get('message', '')}",
            *MessageProvenance("platform", ("Orchestra",), "undelivered").to_storage(),
        )
        return
    if row["origin"] != "agent":
        if not initial and source_principal == BACKGROUND_FAILURE_PRINCIPAL:
            # No recursive wake or ambiguous resubmission. Keep the parent able
            # to inspect the failed notice even if dispatch cleared its chat log.
            _insert_failure_warning(
                connection, row, row["delivery_id"],
                f"Background failure notice {row['delivery_id']} {row['state']}",
                row["origin"], row["origin_detail"], require_scope=True,
            )
        elif not initial and _is_cron_delivery(row):
            error = json.loads(row["error_json"] or "{}")
            event_id = f"cron-delivery-failed:{row['delivery_id']}:{row['updated_at']}"
            # A terminal cron error must be visible without starting another
            # agent just to acknowledge it. Keep the warning in the same commit.
            _insert_failure_warning(
                connection, row, event_id,
                f"Cron delivery {row['delivery_id']} {row['state']}: "
                f"{error.get('code', '')}: {error.get('message', '')}",
                row["origin"], row["origin_detail"],
            )
        return
    if initial:
        source = connection.execute(
            "SELECT id FROM sessions WHERE name=? AND scope=?",
            (row["sender"], row["scope"]),
        ).fetchone()
        source_id = source["id"] if source else None
        target = row["worker_name"]
    else:
        source_id, target = row["source_session_id"], row["target_name"]
    if not source_id:
        return
    _ensure_failure_notice_schema(connection)
    previous = connection.execute(
        "SELECT error_json FROM message_delivery_failure_notices WHERE delivery_id=?",
        (row["delivery_id"],),
    ).fetchone()
    old = json.loads(previous["error_json"]) if previous else {}
    if old.get("_notice_revision") == row["updated_at"]:
        return
    error = json.loads(row["error_json"] or "{}")
    event_id = f"message-delivery-failed:{row['delivery_id']}"
    if previous:
        event_id += ":" + hashlib.sha256(row["updated_at"].encode()).hexdigest()[:16]
    error.update(
        _notice_revision=row["updated_at"], _notice_event_id=event_id,
        delivery_state=row["state"], delivery_kind="initial" if initial else "message",
    )
    if adopt_legacy and previous and "_notice_revision" not in old:
        # Adopt legacy notices without replaying wakes already acknowledged/logged.
        error["_notice_event_id"] = f"message-delivery-failed:{row['delivery_id']}"
        connection.execute(
            "UPDATE message_delivery_failure_notices SET error_json=? WHERE delivery_id=?",
            (json.dumps(error, ensure_ascii=False), row["delivery_id"]),
        )
        return
    connection.execute(
        """INSERT INTO message_delivery_failure_notices
           (delivery_id, source_session_id, target_name, error_json, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(delivery_id) DO UPDATE SET error_json=excluded.error_json,
               created_at=excluded.created_at, delivered_at=NULL""",
        (row["delivery_id"], source_id, target, json.dumps(error, ensure_ascii=False), _now()),
    )


def _backfill_failure_notices(connection) -> None:
    """Recover recent failures to live targets; acknowledge history without wakes.

    Existing revision-owned notices retain the live recovery/retry contract.
    """
    now = datetime.now(timezone.utc)
    for table, states, initial in (
        ("message_deliveries", ("FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN_ORPHANED"), False),
        ("initial_deliveries", ("FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN"), True),
    ):
        placeholders = ",".join("?" * len(states))
        for row in connection.execute(
            f"""SELECT d.* FROM {table} d
                LEFT JOIN message_delivery_failure_notices n USING(delivery_id)
                WHERE d.state IN ({placeholders}) AND d.origin='agent'
                  AND (n.delivery_id IS NULL
                       OR json_extract(n.error_json,'$._notice_revision') IS NULL
                       OR json_extract(n.error_json,'$._notice_revision') != d.updated_at)""",
            states,
        ).fetchall():
            record_delivery_failure(connection, row, initial=initial, adopt_legacy=True)
            notice = connection.execute(
                "SELECT error_json FROM message_delivery_failure_notices "
                "WHERE delivery_id=? AND delivered_at IS NULL",
                (row["delivery_id"],),
            ).fetchone()
            if notice is None:
                continue
            reason = None
            try:
                updated_at = datetime.fromisoformat(row["updated_at"])
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                if not now - FAILURE_NOTICE_BACKFILL_MAX_AGE <= updated_at <= now:
                    reason = "outside_recent_window"
            except (TypeError, ValueError):
                reason = "invalid_updated_at"
            target = connection.execute(
                "SELECT status FROM sessions WHERE id=?",
                (row["session_id"] if initial else row["target_session_id"],),
            ).fetchone()
            if target is None:
                reason = "target_missing"
            elif target["status"] == "archived":
                reason = "target_archived"
            if reason:
                details = json.loads(notice["error_json"])
                details["_notice_skipped_reason"] = reason
                connection.execute(
                    "UPDATE message_delivery_failure_notices SET delivered_at=?, error_json=? "
                    "WHERE delivery_id=? AND delivered_at IS NULL",
                    (now.isoformat(), json.dumps(details, ensure_ascii=False), row["delivery_id"]),
                )


def _payload_hash(**payload: object) -> str:
    encoded = json.dumps(
        {"protocol": "direct-message/v1", **payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _resource(
    row: sqlite3.Row | dict,
    *,
    acceptance: str = "ACCEPTED",
    connection: sqlite3.Connection | None = None,
) -> dict:
    error = json.loads(row["error_json"]) if row["error_json"] else None
    provider_ref = row["provider_ref"]
    if isinstance(provider_ref, str) and provider_ref.startswith(_STEERED_PROVIDER_REF_PREFIX):
        provider_ref = provider_ref[len(_STEERED_PROVIDER_REF_PREFIX):]
    if provider_ref == _TURN_END_HOLD_PROVIDER_REF:
        provider_ref = None
    stalled = bool(error) and error.get("code") == "TURN_NOT_STARTED"
    return {
        "ok": True,
        "acceptance": acceptance,
        "delivery_id": row["delivery_id"],
        "delivery_state": row["state"],
        "payload_hash": row["payload_hash"],
        "accept_seq": row["accept_seq"],
        "status_url": f"/api/message-deliveries/{row['delivery_id']}",
        "provider_ref": provider_ref,
        "error": error,
        "next_action": _next_action(row, connection=connection),
        **({"stalled": True} if stalled else {}),
    }


def _queue_block(
    row: sqlite3.Row | dict,
    *,
    connection: sqlite3.Connection | None = None,
) -> dict:
    """Почему принятое сообщение никуда не поедет: неразобранная голова очереди.

    Барьер `DELIVERY_UNKNOWN` намеренный (#380 R7), но молчать про него нельзя:
    отправитель получал бодрый `state=QUEUED` на каждое следующее сообщение, воркер
    выглядел живым и глухим, и так простояли 25 часов и три задания.
    """
    head = _next_target_delivery(row["target_session_id"], connection=connection)
    if (
        head is None
        or head["state"] != "DELIVERY_UNKNOWN"
        or head["delivery_id"] == row["delivery_id"]
    ):
        return {}
    return {
        "code": "TARGET_QUEUE_BLOCKED",
        "tool": None,
        "arguments": {"delivery_id": head["delivery_id"]},
        "blocked_since": head["updated_at"],
        "retryable": False,
        "message": (
            f"Message accepted but NOT delivered: the target queue has been blocked "
            f"since {head['updated_at']} by delivery {head['delivery_id']}, whose "
            "provider outcome is still unknown. Nothing queued after it moves while "
            "that outcome could still change. Repeat the original send_message call "
            f"with delivery_id={head['delivery_id']} to receive the same receipt; "
            "the target queue remains blocked until the provider outcome is resolved."
        ),
    }


def _next_action(
    row: sqlite3.Row | dict,
    *,
    connection: sqlite3.Connection | None = None,
) -> dict:
    if _held_for_turn_end(row):
        return {
            "code": "WAITING_NEXT_TURN",
            "retryable": False,
            "message": (
                "The target's running turn takes this message when it ends (at most "
                "about 10 minutes); it is durably queued. Do not resend."
            ),
        }
    if row["state"] == "WAITING_NEXT_TURN":
        return {
            "code": "WAITING_NEXT_TURN",
            "retryable": False,
            "message": (
                "The active turn ended before this message was processed; it is "
                "durably queued for the target's next turn. Do not resend."
            ),
        }
    if row["state"] == "WAITING_QUOTA":
        return quota_wait_action(row)
    if row["state"] == "CANCELLED":
        return {
            "code": "CANCELLED",
            "retryable": False,
            "message": "The sender cancelled this delivery; it was never sent to the target.",
        }
    # Блокировка очереди едет в `next_action`, а не отдельным ключом: это единственное
    # поле receipt'а, которое читают потребители остальных доставок и мержей, — второй
    # носитель той же мысли просто никто бы не открыл.
    if row["state"] == "QUEUED":
        block = _queue_block(row, connection=connection)
        if block:
            return block
        head = _next_target_delivery(row["target_session_id"], connection=connection)
        if (
            head is not None
            and head["state"] == "WAITING_QUOTA"
            and head["delivery_id"] != row["delivery_id"]
        ):
            wait = quota_wait_action(head)
            return {
                "code": "BEHIND_QUOTA_WAIT",
                "delivery_id": row["delivery_id"],
                "eta_at": wait["eta_at"],
                "eta": wait["eta"],
                "retryable": False,
                "message": (
                    "Accepted and durably queued behind an earlier message to the same "
                    "target that waits for the quota gate; it goes out in order once the "
                    f"gate opens — {wait['eta']}. Do not resend and do not set a timer."
                ),
            }
        return {}
    if row["state"] in {"DISPATCHING", "DELIVERY_UNKNOWN"}:
        return {
            "code": "REPEAT_SAME_SEND",
            "tool": None,
            "arguments": {"delivery_id": row["delivery_id"]},
            "retryable": False,
            "message": (
                "Provider acceptance may have occurred. Repeat the original "
                "send_message call with the same delivery_id and same text to get "
                "the same receipt without creating a duplicate."
            ),
        }
    if row["state"] == "SUBMITTED" and row["error_json"] and "TURN_NOT_STARTED" in row["error_json"]:
        return {
            "code": "TURN_NOT_STARTED",
            "retryable": False,
            "message": (
                "The message was delivered to the target, but no turn started "
                "(see error.message for the agent status). Check the target with "
                "list_agents; do not resend blindly."
            ),
        }
    if row["state"] == "DELIVERY_UNKNOWN_ORPHANED":
        # Рестарт снимает БАРЬЕР, а не неизвестность: исход провайдера так и не выяснен.
        # Пустой `next_action` здесь читался бы отправителем как «доставлено» — ровно то
        # утверждение, которого у нас нет.
        return {
            "code": "DELIVERY_OUTCOME_UNRECONCILED",
            "retryable": False,
            "message": (
                "A restart settled this delivery: the process that could still have "
                "completed it is gone, so it no longer holds the queue. The provider "
                "outcome was never established — it may or may not have reached the "
                "target. Do not assume delivery, and do not resend automatically."
            ),
        }
    return {}


def _row(delivery_id: str) -> sqlite3.Row | None:
    with db._conn() as connection:
        # sqlite3.Row resolves the first matching name, including on databases
        # that still have the old inline handoff columns.
        return connection.execute(
            """SELECT h.reply_chat_id, h.handoff_notice_claimed_at, h.handoff_settled_at,
                      h.handoff_settlement_kind, d.*
               FROM message_deliveries d LEFT JOIN message_delivery_handoffs h USING (delivery_id)
               WHERE d.delivery_id=?""",
            (delivery_id,),
        ).fetchone()


def get_message_delivery(delivery_id: str, source_session_id: str) -> dict | None:
    delivery_id = _validate_id(delivery_id)
    with db._conn() as connection:
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=? AND source_session_id=?",
            (delivery_id, source_session_id),
        ).fetchone()
    return _resource(row, acceptance="ALREADY_ACCEPTED") if row else None


def _conflict(delivery_id: str) -> tuple[dict, int]:
    return {
        "ok": False,
        "delivery_id": delivery_id,
        "error": {
            "code": "IDEMPOTENCY_CONFLICT",
            "message": "delivery id is already bound to another payload",
            "outcome_unknown": False,
        },
    }, 409


_DRAIN_PARKED_CHAT_LOGGED = {"code": "DRAIN_PARKED", "chat_logged": True}


def _is_chat_logged(row) -> bool:
    if row is None:
        return False
    raw = row["error_json"] if "error_json" in row.keys() else None
    if not raw:
        return False
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and parsed.get("chat_logged") is True


def _commit_message_delivery(
    *,
    delivery_id: str,
    source_session_id: str | None = None,
    source_principal: str = "",
    source_name: str = "",
    source_scope: str,
    source_task_id: str = "",
    target_session_id: str,
    target_name: str,
    target_scope: str,
    target_task_id: str = "",
    target_generation: str,
    message: str,
    rendered_message: str,
    message_kind: str | None = None,
    wake: bool = True,
    provenance: MessageProvenance,
    quota_wait=None,
    cron_job_id: str | None = None,
    chat_logged: bool = False,
    notify_worker: bool = False,
    reply_chat_id: int | None = None,
) -> tuple[dict, int, bool]:
    """Commit one receipt. Return wake intent without touching the event loop.

    `quota_wait` — решение гейта квот, отбившее приёмку: сообщение всё равно принимается,
    но сразу в `WAITING_QUOTA`, и runner его не трогает, пока `quota_queue` не отпустит.
    """
    delivery_id = _validate_id(delivery_id)
    if reply_chat_id is not None and (
        source_principal != HANDOFF_PRINCIPAL or type(reply_chat_id) is not int or not 0 < reply_chat_id < 2**63
    ):
        raise ValueError("invalid handoff binding")
    origin, origin_detail = provenance.to_storage()
    payload_hash = _payload_hash(
        source_session_id=source_session_id,
        source_principal=source_principal,
        source_scope=source_scope,
        source_task_id=source_task_id,
        target_session_id=target_session_id,
        target_scope=target_scope,
        target_task_id=target_task_id,
        target_generation=target_generation,
        message=message,
        rendered_message=rendered_message,
        message_kind=message_kind,
        wake=bool(wake),
        origin=origin,
        origin_detail=json.loads(origin_detail),
    )
    now = _now()
    connection = db._conn()
    inserted = False
    retrying = False
    wake_runner = False
    resource: dict | None = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if existing is not None:
            if existing["payload_hash"] != payload_hash:
                connection.rollback()
                return (*_conflict(delivery_id), False)
            if (existing["state"] == "FAILED_BEFORE_SUBMIT"
                    and existing["source_principal"] != HANDOFF_PRINCIPAL
                    and not TargetUnavailable.is_terminal(existing)):
                connection.execute(
                    """UPDATE message_deliveries
                       SET state=?, error_json=?, updated_at=?
                       WHERE delivery_id=? AND state='FAILED_BEFORE_SUBMIT'""",
                    (
                        "WAITING_QUOTA" if quota_wait is not None else "PREPARING",
                        json.dumps(wait_error(quota_wait, delivery_id=delivery_id), ensure_ascii=False)
                        if quota_wait is not None else None,
                        now, delivery_id,
                    ),
                )
                existing = connection.execute(
                    "SELECT * FROM message_deliveries WHERE delivery_id=?",
                    (delivery_id,),
                ).fetchone()
                retrying = True
            if not retrying:
                connection.commit()
                return _resource(existing, acceptance="ALREADY_ACCEPTED"), 202, False
            resource = _resource(
                existing, acceptance="ALREADY_ACCEPTED", connection=connection,
            )
        if not retrying:
            if cron_job_id is not None:
                job = connection.execute(
                    "SELECT * FROM bg_jobs WHERE id=? AND status='active' AND expires_at>=?",
                    (cron_job_id, now),
                ).fetchone()
                if (job is None or job["target_session_id"] != target_session_id
                        or provenance.origin != "background_task"
                        or provenance.ref != cron_job_id):
                    raise RuntimeError("cron fire is no longer eligible for acceptance")
                db.bg_cron_record_fire(
                    cron_job_id, delivery_id=delivery_id, _connection=connection,
                )
            connection.execute(
                """INSERT INTO message_deliveries (
                    delivery_id, schema_version, source_session_id, source_principal,
                    source_name, source_scope, source_task_id, target_session_id,
                    target_name, target_scope, target_task_id, target_generation,
                    message, rendered_message, message_kind, wake, payload_hash,
                    origin, origin_detail,
                    state, error_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    delivery_id, SCHEMA_VERSION, source_session_id, source_principal,
                    source_name, source_scope, source_task_id, target_session_id,
                    target_name, target_scope, target_task_id, target_generation,
                    message, rendered_message, message_kind, int(bool(wake)), payload_hash,
                    origin, origin_detail,
                    "WAITING_QUOTA" if quota_wait is not None else "QUEUED",
                    json.dumps(wait_error(quota_wait, delivery_id=delivery_id), ensure_ascii=False)
                    if quota_wait is not None
                    else (
                        json.dumps(_DRAIN_PARKED_CHAT_LOGGED, ensure_ascii=False)
                        if chat_logged
                        else None
                    ),
                    now, now,
                ),
            )
            if reply_chat_id is not None:
                connection.execute(
                    "INSERT INTO message_delivery_handoffs (delivery_id, reply_chat_id) VALUES (?, ?)",
                    (delivery_id, reply_chat_id),
                )
            if notify_worker:
                # Arm once, atomically with the first acceptance. A retry after
                # the worker replied must never re-arm a consumed subscription.
                connection.execute(
                    "INSERT INTO kv(key, value) VALUES(?, '1') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"kesha_notify:{target_session_id}",),
                )
            from app import timers
            if not chat_logged and timers.is_owner_reply(provenance):
                timers.cancel_for_owner_reply(target_name, target_scope, _connection=connection)
            inserted_row = connection.execute(
                "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            resource = _resource(inserted_row, connection=connection)
            inserted = True
        connection.commit()
        wake_runner = (inserted or retrying) and quota_wait is None and bool(wake)
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        # SQLite may have committed the transaction and lost only its acknowledgement.
        committed = _row(delivery_id)
        if committed is not None:
            if committed["payload_hash"] != payload_hash:
                return (*_conflict(delivery_id), False)
            resource = _resource(committed, acceptance="ALREADY_ACCEPTED")
            if retrying:
                wake_runner = committed["state"] == "PREPARING" and bool(wake)
            else:
                inserted = True
                wake_runner = committed["state"] != "WAITING_QUOTA" and bool(wake)
        else:
            raise
    finally:
        connection.close()

    return resource, 202, wake_runner


def _wake_committed(result, kwargs, queued_at):
    resource, status, wake_runner = result
    target_session_id = kwargs["target_session_id"]
    if wake_runner:
        try:
            ensure_target_runner(target_session_id)
        except Exception as error:
            logger.warning("message delivery runner wake failed: %s", err_text(error))
        from app.deps import manager
        from app.session import AgentSession, _is_owner_direct_message
        from app.restart_drain import _session_generation

        target = getattr(manager, "sessions", {}).get(target_session_id)
        if (isinstance(target, AgentSession) and _is_owner_direct_message(kwargs["provenance"])
                and kwargs["target_generation"] == _session_generation(target)):
            target._turns.owner_queued(queued_at, resource["accept_seq"])
    if status == 202 and resource["delivery_state"] in {"WAITING_QUOTA", "QUEUED"}:
        from app import report_holds

        report_holds.ensure_runner()
    return resource, status


def accept_message_delivery_now(**kwargs) -> tuple[dict, int]:
    """Synchronous receipt for callers which cannot yield during a handoff."""
    queued_at = time.time()
    return _wake_committed(_commit_message_delivery(**kwargs), kwargs, queued_at)


async def accept_message_delivery(**kwargs) -> tuple[dict, int]:
    """Serialize acceptance per target, independent of the provider/runner lock."""
    queued_at = time.time()
    key = asyncio.get_running_loop(), kwargs["target_session_id"]
    lock = _accept_locks.setdefault(key, asyncio.Lock())

    async def accept():
        async with lock:
            return await db.run_session_db(_commit_message_delivery, **kwargs)

    woken = False

    def wake_once(result):
        nonlocal woken
        if not woken:
            woken = True
            return _wake_committed(result, kwargs, queued_at)
        return result[:2]

    def wake_after_disconnect(finished):
        if not finished.cancelled() and finished.exception() is None:
            try:
                wake_once(finished.result())
            except Exception:
                logger.exception("message delivery wake failed after disconnect")

    task = asyncio.create_task(accept())
    _accept_tasks.add(task)
    task.add_done_callback(_accept_tasks.discard)
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.done():
            wake_after_disconnect(task)
        else:
            task.add_done_callback(wake_after_disconnect)
        raise
    # Let an immediate explicit dispatch acquire the lock before the scheduled runner.
    return wake_once(result)


def prepare_message_delivery(delivery_id: str, *, _connection=None) -> dict:
    delivery_id = _validate_id(delivery_id)
    with (nullcontext(_connection) if _connection is not None else db._conn()) as connection:
        if _connection is None:
            connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"message delivery not found: {delivery_id}")
        chat_logged = _is_chat_logged(row)
        if row["state"] == "QUEUED" or (
            row["state"] == "PREPARING" and row["user_log_id"] is None and not chat_logged
        ):
            if chat_logged or row["user_log_id"] is not None:
                connection.execute(
                    """UPDATE message_deliveries
                       SET state='PREPARING', updated_at=?
                       WHERE delivery_id=? AND state='QUEUED'""",
                    (_now(), delivery_id),
                )
            else:
                cursor = connection.execute(
                    """INSERT INTO logs (
                           session_id, ts, type, content, origin, origin_detail
                       ) VALUES (?, ?, 'user_message', ?, ?, ?)""",
                    (
                        row["target_session_id"], _now(),
                        row["rendered_message"],
                        row["origin"], row["origin_detail"],
                    ),
                )
                connection.execute(
                    """UPDATE message_deliveries
                       SET state='PREPARING', user_log_id=?, updated_at=?
                       WHERE delivery_id=? AND state IN ('QUEUED','PREPARING')""",
                    (cursor.lastrowid, _now(), delivery_id),
                )
            row = connection.execute(
                "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
        if row["state"] != "PREPARING":
            return _resource(row, connection=connection)
        user_log = (
            connection.execute(
                "SELECT content FROM logs WHERE id=?", (row["user_log_id"],)
            ).fetchone()
            if row["user_log_id"] is not None
            else None
        )
        return {
            **_resource(row, connection=connection),
            "user_log_id": row["user_log_id"],
            "history_user_message": user_log["content"] if user_log else row["rendered_message"],
            "provenance": MessageProvenance.from_storage(
                row["origin"], row["origin_detail"]
            ),
        }


def _clear_prepared_input(connection, row):
    if row["user_log_id"] is None:
        return
    connection.execute(
        "UPDATE message_deliveries SET user_log_id=NULL WHERE delivery_id=?",
        (row["delivery_id"],),
    )
    connection.execute(
        "DELETE FROM logs WHERE id=? AND session_id=? AND type='user_message'",
        (row["user_log_id"], row["target_session_id"]),
    )


def _update_state(delivery_id: str, state: str, *, provider_ref: str | None = None,
                  error: dict | None = None, clear_user_log: bool = False) -> dict:
    with db._conn() as connection:
        _ensure_failure_notice_schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"message delivery not found: {delivery_id}")
        if row["source_principal"] == HANDOFF_PRINCIPAL and row["state"] == "FAILED_BEFORE_SUBMIT":
            return _resource(row, connection=connection)
        if (
            state in {"FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN_ORPHANED"}
            and row["state"] == state
            and json.loads(row["error_json"] or "{}") == (error or {})
        ):
            record_delivery_failure(connection, row, adopt_legacy=True)
            return _resource(row, connection=connection)
        values = (provider_ref, json.dumps(error, ensure_ascii=False) if error else None,
                  _now(), delivery_id)
        connection.execute(
            "UPDATE message_deliveries SET state=?, provider_ref=?, error_json=?, updated_at=? WHERE delivery_id=?",
            (state, *values),
        )
        if clear_user_log:
            _clear_prepared_input(connection, row)
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if state in {"FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN_ORPHANED"}:
            record_delivery_failure(connection, row)
        return _resource(row, connection=connection)


def mark_message_delivery_dispatching(delivery_id: str) -> dict:
    delivery_id = _validate_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        claimed = connection.execute(
            """UPDATE message_deliveries
               SET state='DISPATCHING', provider_ref=NULL, error_json=NULL, updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""", (_now(), delivery_id),
        )
        if claimed.rowcount != 1:
            raise _DispatchClaimLost(f"message delivery {delivery_id} cannot dispatch")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        return _resource(row, connection=connection)


def mark_message_delivery_submitted(delivery_id: str, provider_ref: str | None = None) -> dict:
    row = _row(_validate_id(delivery_id))
    if row is not None and row["state"] == "SUBMITTED":
        return _resource(row)
    if row is None or row["state"] != "DISPATCHING":
        raise RuntimeError(f"message delivery {delivery_id} cannot submit")
    return _update_state(delivery_id, "SUBMITTED", provider_ref=provider_ref)


def mark_message_delivery_steered(delivery_id: str, provider_ref: str | None = None) -> dict:
    """Record a successful injection while retaining its active-turn identity.

    The prefix is storage-only: receipts still expose the provider turn id, while a
    failed terminal event can find exactly the deliveries injected into that turn.
    """
    stored_ref = (
        f"{_STEERED_PROVIDER_REF_PREFIX}{provider_ref}"
        if isinstance(provider_ref, str) and provider_ref
        else provider_ref
    )
    return _update_state(delivery_id, "SUBMITTED", provider_ref=stored_ref)


def _mark_message_delivery_fan_buffered(delivery_id: str, fan_id: str) -> dict:
    row = _row(_validate_id(delivery_id))
    if row is None or row["state"] != "PREPARING":
        raise RuntimeError(f"message delivery {delivery_id} cannot buffer")
    return _update_state(
        delivery_id,
        "SUBMITTED",
        provider_ref=f"fan:{fan_id}:buffered",
        clear_user_log=True,
    )


def _failure(error: BaseException) -> dict:
    from app.backend_codex import CodexWriterConflictError

    if isinstance(error, CodexWriterConflictError):
        return error.envelope()
    if isinstance(error, TargetTaskChangedError):
        return {
            "code": "TARGET_TASK_CHANGED",
            "message": err_text(error),
            "retryable": False,
            "outcome_unknown": False,
        }
    return {
        "code": "DELIVERY_NOT_SUBMITTED",
        "message": f"Provider submission did not begin: {err_text(error)}",
        "retryable": True,
        "outcome_unknown": False,
    }


def mark_message_delivery_failed_before_submit(delivery_id: str, error: BaseException) -> dict:
    from app.quota_gate import QuotaGateError

    # A refused cron instruction must not enter a later task through restored
    # history. Its immutable receipt and terminal warning retain the evidence.
    row = _row(_validate_id(delivery_id))
    return _update_state(
        delivery_id,
        "FAILED_BEFORE_SUBMIT",
        error=_failure(error),
        clear_user_log=(isinstance(error, QuotaGateError) or _is_cron_delivery(row)
                        or (row is not None and row["source_principal"] == BACKGROUND_FAILURE_PRINCIPAL)),
    )


def mark_message_delivery_waiting_quota(delivery_id: str, decision) -> dict:
    """Отказ гейта известен ДО провайдера: сообщение не теряется, а ждёт снятия гейта.

    Пользовательскую строку лога убираем — иначе панель показала бы доставленным то, что
    ещё не ушло; при выпуске `prepare_message_delivery` заведёт её заново.
    """
    delivery_id = _validate_id(delivery_id)
    row = _row(delivery_id)
    if row is None or row["state"] != "PREPARING":
        return _resource(row) if row is not None else {}
    return _update_state(
        delivery_id, "WAITING_QUOTA", error=wait_error(decision, delivery_id=delivery_id), clear_user_log=True,
    )


def cancel_message_delivery(delivery_id: str, source_session_id: str | None) -> tuple[dict, int]:
    """Отправитель снимает ещё не отправленную доставку (ждущую квоту или стоящую в очереди).

    Переход условный: `PREPARING`/`DISPATCHING` уже у провайдера, их отменять нельзя — тот же
    `UPDATE ... WHERE state IN` не даст гонке с runner'ом отменить уходящее сообщение.
    """
    delivery_id = _validate_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": {"code": "NOT_FOUND"}}, 404
        if source_session_id is not None and row["source_session_id"] != source_session_id:
            return {"ok": False, "error": {"code": "NOT_FOUND"}}, 404
        cancelled = connection.execute(
            """UPDATE message_deliveries SET state='CANCELLED', error_json=NULL, updated_at=?
               WHERE delivery_id=? AND state IN ('WAITING_QUOTA','QUEUED')""",
            (_now(), delivery_id),
        )
        if cancelled.rowcount and row["user_log_id"] is not None:
            _clear_prepared_input(connection, row)
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()
        # Cancelling the newest receipt must not hide an earlier live steer.
        prior = None
        if cancelled.rowcount:
            from app.session import _is_owner_direct_message

            for candidate in connection.execute(
                """SELECT accept_seq, origin, origin_detail FROM message_deliveries
                   WHERE target_session_id=? AND target_generation=? AND accept_seq<?
                   AND wake=1 AND state IN ('QUEUED','PREPARING','DISPATCHING')
                   ORDER BY accept_seq DESC""",
                (row["target_session_id"], row["target_generation"], row["accept_seq"]),
            ):
                if _is_owner_direct_message(MessageProvenance.from_storage(
                    candidate["origin"], candidate["origin_detail"],
                )):
                    prior = candidate["accept_seq"]
                    break
    if row["state"] != "CANCELLED":
        return {
            "ok": False,
            "delivery_id": delivery_id,
            "delivery_state": row["state"],
            "error": {
                "code": "NOT_CANCELLABLE",
                "message": (
                    f"delivery is {row['state']}: only a delivery that has not reached the "
                    "provider yet (WAITING_QUOTA or QUEUED) can be cancelled"
                ),
            },
        }, 409
    try:
        ensure_target_runner(row["target_session_id"])  # снятое с головы не держит остальных
    except Exception as error:
        logger.warning("runner wake after cancel failed: %s", err_text(error))
    if cancelled.rowcount:
        _settle_owner_receipt(row, prior=prior)
    return _resource(row), 200


def list_waiting_deliveries(source_session_id: str | None = None) -> list[dict]:
    """Ждущие квоту доставки (для отправителя и панели): что, кому, когда ориентировочно."""
    sql = (
        "SELECT * FROM message_deliveries WHERE state='WAITING_QUOTA'"
        + (" AND source_session_id=?" if source_session_id is not None else "")
        + " ORDER BY accept_seq"
    )
    with db._conn() as connection:
        rows = connection.execute(
            sql, (source_session_id,) if source_session_id is not None else (),
        ).fetchall()
    return [
        {
            **_resource(row),
            "target_name": row["target_name"],
            "target_scope": row["target_scope"],
            "created_at": row["created_at"],
            "message_preview": row["message"][:200],
        }
        for row in rows
    ]


def list_pending_deliveries(source_session_id: str, target: str = "") -> list[dict]:
    """Caller-owned cancellable deliveries, including initial tasks of existing workers."""
    with db._conn() as connection:
        rows = connection.execute(
            """SELECT * FROM (
                 SELECT delivery_id, target_name AS target, created_at, message,
                        state, error_json, 'message' AS kind, target_session_id
                 FROM message_deliveries WHERE source_session_id=?
                 UNION ALL
                 SELECT d.delivery_id, d.worker_name, d.created_at, d.message,
                        d.state, d.error_json, 'initial', d.session_id
                 FROM initial_deliveries d JOIN sessions s
                   ON s.name=d.sender AND s.scope=d.scope WHERE s.id=?
               ) WHERE state IN ('WAITING_QUOTA','QUEUED')
                 AND (?='' OR target=?) ORDER BY created_at, delivery_id""",
            (source_session_id, source_session_id, target, target),
        ).fetchall()
    pending = []
    for row in rows:
        action = quota_wait_action(row) if row["state"] == "WAITING_QUOTA" else {}
        if row["state"] == "QUEUED" and row["kind"] == "message":
            action = _next_action(row)
        pending.append({
            "delivery_id": row["delivery_id"], "target": row["target"],
            "created_at": row["created_at"], "message_preview": row["message"][:80],
            "delivery_state": row["state"], "kind": row["kind"],
            "eta_at": action.get("eta_at"),
            "eta": action.get("eta", "queued for dispatch; time unknown"),
        })
    return pending


def _direct_deferral(error: BaseException, *, dispatched: bool) -> bool:
    # Codex checks settling before either input RPC. ACP ending/detach is
    # safe only while the receipt's before_submit callback has not run.
    return (
        type(error) is DeliveryDeferred and error.__cause__ is None and error.__context__ is None
        and (str(error) == _CODEX_SETTLING
             or (not dispatched and str(error) in {_ACP_ENDING, _ACP_DETACHED}))
    )


def _requeue_deferred(connection, row) -> None:
    # Preparation either created a log or inherited a chat entry from drain.
    # Dispatch cleared the latter's marker, so restore it on the way back.
    connection.execute(
        """UPDATE message_deliveries
           SET state='QUEUED', error_json=?, updated_at=?
           WHERE delivery_id=? AND state=? AND provider_ref IS NULL""",
        (json.dumps(_DRAIN_PARKED_CHAT_LOGGED) if row["user_log_id"] is None else None,
         _now(), row["delivery_id"], row["state"]),
    )


def mark_message_delivery_unknown(delivery_id: str, error: BaseException, *, orphaned: bool = False) -> dict:
    from app.backend_codex import CodexSubmissionRejectedError

    error_json = json.dumps(
        {
            "code": "DELIVERY_OUTCOME_UNKNOWN",
            "message": (
                "Server restarted while provider acceptance was in flight; delivery may "
                "already have been accepted."
                if orphaned
                else "Provider acceptance may have occurred: " + err_text(error)
            ),
            "retryable": False,
            "outcome_unknown": True,
            "details": {
                "phase": "PROVIDER_CALL_STARTED",
                "exception_type": type(error).__name__,
                # err_text strips whitespace. A lookalike or wrapped error
                # must never become historical proof after serialization.
                **({"ambiguous": True} if type(error).__name__ == "DeliveryDeferred"
                   and not _direct_deferral(error, dispatched=True) else {}),
            },
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    delivery_id = _validate_id(delivery_id)
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"message delivery not found: {delivery_id}")
        if (not orphaned and row["state"] in {"PREPARING", "DISPATCHING"}
                and row["provider_ref"] is None
                and _direct_deferral(error, dispatched=row["state"] == "DISPATCHING")):
            _requeue_deferred(connection, row)
            row = connection.execute(
                "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            return _resource(row, connection=connection)
        if row["state"] != "DISPATCHING":
            return _resource(row, connection=connection)
        if not orphaned and isinstance(error, CodexSubmissionRejectedError):
            # FAILED_BEFORE_SUBMIT is the existing terminal "not accepted" state:
            # a correlated refusal is definitive even though the RPC began.
            # Keep receipt, history cleanup and sender notice in one transaction.
            connection.execute(
                """UPDATE message_deliveries
                   SET state='FAILED_BEFORE_SUBMIT', error_json=?, user_log_id=NULL, updated_at=?
                   WHERE delivery_id=? AND state='DISPATCHING'""",
                (json.dumps(error.envelope(), ensure_ascii=False), _now(), delivery_id),
            )
            if row["user_log_id"] is not None:
                connection.execute(
                    "DELETE FROM logs WHERE id=? AND session_id=? AND type='user_message'",
                    (row["user_log_id"], row["target_session_id"]),
                )
            row = connection.execute(
                "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,),
            ).fetchone()
            record_delivery_failure(connection, row)
            return _resource(row, connection=connection)
        connection.execute(
            """UPDATE message_deliveries
               SET state='DELIVERY_UNKNOWN', error_json=?, updated_at=?
               WHERE delivery_id=? AND state='DISPATCHING'""",
            (error_json, _now(), delivery_id),
        )
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,)
        ).fetchone()
        if row["source_principal"] == "http:unkeyed":
            record_delivery_failure(connection, row)
        return _resource(row)


def hold_message_delivery_for_turn_end(delivery_id: str) -> bool:
    """PREPARING -> WAITING_NEXT_TURN plus its mailbox copy, in one transaction (02.11).

    The turn-end drain delivers the copy and completes the receipt exactly once
    (`complete_recovered_mailbox_delivery`); False leaves the row untouched.
    """
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM message_deliveries WHERE delivery_id=? AND state='PREPARING'",
            (_validate_id(delivery_id),),
        ).fetchone()
        if row is None:
            return False
        provenance = MessageProvenance.from_storage(row["origin"], row["origin_detail"])
        sender = row["source_name"] or ", ".join(provenance.senders)
        body = _delivery_body_for_recovery(row, provenance)
        connection.execute(
            """INSERT INTO mailbox (
                   recipient, scope, sender, body, origin, origin_detail, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                row["target_name"], row["target_scope"], sender, body, row["origin"],
                json.dumps({
                    "senders": [sender],
                    "subtype": "direct_message_recovery",
                    "ref": row["delivery_id"],
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                time.time(),
            ),
        )
        connection.execute(
            """UPDATE message_deliveries
               SET state='WAITING_NEXT_TURN', provider_ref=?, updated_at=?
               WHERE delivery_id=? AND state='PREPARING'""",
            (_TURN_END_HOLD_PROVIDER_REF, _now(), row["delivery_id"]),
        )
        return True


def defer_held_steer(target_session_id: str, held: list[dict]) -> None:
    """Keep the original mailbox copies and restore FIFO before releasing them.

    An urgent receipt normally skips turn-end holds because it flushes them
    itself. Once the turn is gone, the ordinary WAITING_NEXT_TURN head must
    drain first, even if the session has already become idle.
    """
    refs = [m["provenance"].ref for m in held
            if m["provenance"].subtype == "direct_message_recovery"]
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(
            """UPDATE message_deliveries SET provider_ref=NULL, updated_at=?
               WHERE target_session_id=? AND delivery_id=? AND state='WAITING_NEXT_TURN'
                 AND provider_ref=?""",
            [(_now(), target_session_id, ref, _TURN_END_HOLD_PROVIDER_REF) for ref in refs],
        )
        connection.executemany(
            "UPDATE mailbox SET claimed_at=NULL WHERE id=? AND delivered_at IS NULL",
            [(m["id"],) for m in held],
        )


def _held_for_turn_end(row) -> bool:
    return (row is not None and row["state"] == "WAITING_NEXT_TURN"
            and "provider_ref" in row.keys()
            and row["provider_ref"] == _TURN_END_HOLD_PROVIDER_REF)


async def claim_owner_batch(session, generation, *, first_id=None, limit=16):
    """Claim the live FIFO prefix. Never cross a Stop, quota hold or author change.

    The caller holds the session lock after normal live-steer admission. A
    PREPARING row still needs admission again if its turn ends before dispatch.
    """
    from app.restart_drain import _session_generation
    from app.session import _is_owner_direct_message

    target = _session_generation(session)
    sid = session.id
    stop_at = session._last_owner_stop_at

    def current():
        return (generation == (session._turn_gen, session._turn_start_cancel_gen)
                and target == _session_generation(session)
                and session.status == AgentStatus.RUNNING and not session._manually_interrupted
                and not session._compacting and not session._finishing_log and not session._stopping)

    def claim():
        with db._conn() as connection:
            connection.execute("BEGIN IMMEDIATE")
            head = _next_target_delivery(sid, connection=connection)
            if (not head or (first_id and head["delivery_id"] != first_id)
                    or (stop_at and head["created_at"] <= stop_at)):
                return []
            origin = MessageProvenance.from_storage(head["origin"], head["origin_detail"])
            if (not _is_owner_direct_message(origin)
                    or origin.subtype not in {"dashboard", "http_send", "direct_message", ""}):
                return []
            rows = connection.execute(
                """SELECT * FROM message_deliveries WHERE target_session_id=? AND accept_seq>=?
                   ORDER BY accept_seq LIMIT ?""", (sid, head["accept_seq"], limit),
            )
            batch = []
            for row in rows:
                # Only homogeneous direct inputs share the head's live admission.
                if (row["target_generation"] != target or not row["wake"] or row["message_kind"]
                        or row["source_session_id"] or row["source_name"]
                        or row["source_principal"] != head["source_principal"]
                        or row["origin"] != head["origin"]
                        or row["state"] != ("PREPARING" if first_id and not batch else "QUEUED")):
                    break
                author = MessageProvenance.from_storage(row["origin"], row["origin_detail"])
                if (author.senders != origin.senders or author.subtype != origin.subtype
                        or author.orig_subtype != origin.orig_subtype or author.ref not in ("", row["delivery_id"])):
                    break
                prepared = prepare_message_delivery(row["delivery_id"], _connection=connection)
                batch.append({**prepared, "rendered_message": row["rendered_message"]})
            return batch

    if not current() or limit <= 0:
        if first_id:
            raise DeliveryDeferred(_ACP_ENDING)
        return []
    batch = await db.run_session_db(claim)
    # A raced turn end leaves recoverable PREPARING rows for regular admission.
    if not current():
        if first_id:
            raise DeliveryDeferred(_ACP_ENDING)
        return []
    return batch


def _advance_owner_batch(ids, expected, state, provider_ref=None):
    """The provider writes one prompt. All its receipt transitions must commit together."""
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        changed = connection.executemany(
            """UPDATE message_deliveries SET state=?, provider_ref=?, updated_at=?, error_json=NULL
               WHERE delivery_id=? AND state=?""",
            [(state, provider_ref, _now(), key, expected) for key in ids],
        )
        if changed.rowcount != len(ids):
            raise RuntimeError("owner delivery batch changed before submission")


class MessageDeliveryContext:
    allow_running = True

    def __init__(
        self, delivery_id: str, *, history_user_message: str,
        provenance: MessageProvenance, message_kind: str | None = None,
    ):
        self.delivery_id = _validate_id(delivery_id)
        self.history_user_message = history_user_message
        self.provenance = provenance
        self.message_kind = message_kind
        self.dispatched = False
        self.steered = False
        self.batch = []
        self._batch_target = None
        self.cancelled_claim = None

    async def coalesce_owner_inputs(self, session, message):
        generation = session._turn_gen, session._turn_start_cancel_gen
        claimed = await claim_owner_batch(session, generation, first_id=self.delivery_id)
        if len(claimed) > 1:
            self.batch = claimed
            self._batch_target = session, session._turns.owner_wait_generation()
            return "\n\n".join([message, *(item["rendered_message"] for item in claimed[1:])])
        return message

    @property
    def delivery_ids(self):
        return [item["delivery_id"] for item in self.batch] or [self.delivery_id]

    def mark_running_steer(self) -> None:
        self.steered = True

    async def claim_native_steer(self):
        """Keep uncontended native steers adjacent to their turn check."""
        try:
            with db.no_busy_wait():
                mark_message_delivery_dispatching(self.delivery_id)
        except sqlite3.OperationalError as error:
            if not db.is_sqlite_lock_error(error):
                raise
            return await self.before_submit()
        self.dispatched = True

    def _check_batch_generation(self):
        if self._batch_target:
            session, generation = self._batch_target
            if (session.status != AgentStatus.RUNNING or session._stopping or session._manually_interrupted
                    or generation != session._turns.owner_wait_generation()):
                raise RuntimeError("owner steer stopped before provider write")

    async def before_submit(self) -> None:
        try:
            if self.batch:
                self._check_batch_generation()
                await db.run_session_db(_advance_owner_batch, self.delivery_ids, "PREPARING", "DISPATCHING")
                self._check_batch_generation()
            else:
                await db.run_session_db(mark_message_delivery_dispatching, self.delivery_id)
        except asyncio.CancelledError:
            # Release the ACP ready-to-write deadline immediately. The owning
            # delivery runner observes this cleanup outside the transport budget.
            self.cancelled_claim = asyncio.create_task(self._fail_cancelled_claim())
            raise
        self.dispatched = True

    async def _fail_cancelled_claim(self):
        for key in self.delivery_ids:
            # A late worker checks PREPARING under the same BEGIN IMMEDIATE.
            await db.run_session_db(
                mark_message_delivery_failed_before_submit, key,
                RuntimeError("dispatch cancelled before provider write"),
            )

    async def mark_submitted(self, provider_ref: str | None = None) -> None:
        if self.batch:
            ref = f"{_STEERED_PROVIDER_REF_PREFIX}{provider_ref}" if provider_ref else None
            await db.run_session_db(_advance_owner_batch, self.delivery_ids, "DISPATCHING", "SUBMITTED", ref)
        elif self.steered:
            mark_message_delivery_steered(self.delivery_id, provider_ref)
        else:
            mark_message_delivery_submitted(self.delivery_id, provider_ref)

    async def mark_unknown(self, error: BaseException) -> None:
        if self.dispatched:
            mark_message_delivery_unknown(self.delivery_id, error)


# Голова очереди — первое НЕЗАВЕРШЁННОЕ сообщение. Раньше здесь стояло только
# `state != 'SUBMITTED'`, поэтому `FAILED_BEFORE_SUBMIT` (например от QuotaGateError)
# навсегда вставал во главе: `ensure_target_runner` видел «голова не QUEUED» и молча
# выходил, а всё пришедшее ПОСЛЕ не отправлялось никогда. Воркер выглядел живым и глухим —
# 26.08 так потерялись 6 заданий подряд, отправитель получал QUEUED на каждое.
#
# `DELIVERY_UNKNOWN` в этот набор НЕ входит и входить не должен: он означает «неизвестно,
# ушло ли», и барьер там СОЗНАТЕЛЬНЫЙ (#380 R7) — пропустив его, мы рискуем доставить
# следующее сообщение раньше, чем выяснится судьба предыдущего, то есть переставить
# порядок или продублировать. Отказ ДО отправки такой неоднозначности не создаёт.
# `DELIVERY_UNKNOWN_ORPHANED` ставит РЕСТАРТ, и барьером он не является: процесс,
# который мог дослать сообщение, мёртв, поэтому переставить порядок оно уже не может —
# а именно перестановки и дубля барьер и не допускает. Исход так и остался неизвестным,
# и запись об этом хранит состояние; блокировать очередь ему больше незачем.
#
# `WAITING_QUOTA` тоже НЕ терминальна и тоже во главе очереди: сообщение отбито гейтом квот
# и ждёт его снятия (см. `app/quota_queue.py`). Именно поэтому всё принятое после него стоит
# за ним и уходит в порядке принятия — а не обгоняет его после открытия гейта.
# `CANCELLED` — отмена отправителем; она снимает сообщение с головы, как любой терминал.
_TERMINAL_DELIVERY_STATES = (
    "SUBMITTED", "FAILED_BEFORE_SUBMIT", "DELIVERY_UNKNOWN_ORPHANED", "CANCELLED",
)


def _is_cron_delivery(row, provenance: MessageProvenance | None = None) -> bool:
    if (row is None or row["origin"] != "background_task"
            or not row["source_principal"].startswith("background_job:")):
        return False
    if provenance is None:
        provenance = MessageProvenance.from_storage(row["origin"], row["origin_detail"])
    return (
        provenance.origin == "background_task"
        and provenance.subtype in {"cron", "cron_command"}
        and row["source_principal"] == f"background_job:{provenance.ref}"
    )


def _delivery_body_for_recovery(row, provenance):
    if row["source_principal"] == HANDOFF_PRINCIPAL or _is_cron_delivery(row, provenance):
        return row["rendered_message"]
    return row["message"]


_STEER_RECOVERY_PENDING = "steer_recovery_pending:"
_STEER_RECOVERY_DONE = "steer_recovery:"


def requeue_failed_turn(target_session_id: str, provider_ref: str) -> int:
    """Move steers from a failed turn into the durable after-turn mailbox, once.

    The mailbox insert and receipt transition share one SQLite transaction, so a
    repeated terminal event cannot create duplicate recovery messages. A durable
    pending marker is committed first: if that transaction fails, the sweeper
    retries it (`retry_pending_steer_recoveries`) without another terminal event.
    The done marker keeps a later repeat from requeuing receipts that a
    redelivery has already returned to SUBMITTED under the same turn reference.
    """
    if not provider_ref:
        return 0
    with db._conn() as connection:
        if connection.execute(
            """SELECT 1 FROM message_deliveries
               WHERE target_session_id=? AND provider_ref=? AND state='SUBMITTED'
               LIMIT 1""",
            (target_session_id, f"{_STEERED_PROVIDER_REF_PREFIX}{provider_ref}"),
        ).fetchone() is None:
            return 0
        connection.execute(
            "INSERT OR IGNORE INTO kv(key, value) VALUES (?, ?)",
            (f"{_STEER_RECOVERY_PENDING}{target_session_id}:{provider_ref}", _now()),
        )
    return _complete_steer_recovery(target_session_id, provider_ref)


def _complete_steer_recovery(target_session_id: str, provider_ref: str) -> int:
    key = f"{target_session_id}:{provider_ref}"
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        done = connection.execute(
            "SELECT 1 FROM kv WHERE key=?", (f"{_STEER_RECOVERY_DONE}{key}",),
        ).fetchone()
        requeued = 0 if done else _requeue_failed_turn(
            connection, target_session_id, provider_ref,
        )
        connection.execute(
            "INSERT OR IGNORE INTO kv(key, value) VALUES (?, ?)",
            (f"{_STEER_RECOVERY_DONE}{key}", _now()),
        )
        connection.execute(
            "DELETE FROM kv WHERE key=?", (f"{_STEER_RECOVERY_PENDING}{key}",),
        )
        return requeued


def requeue_cut_turn_steers(target_session_id: str) -> int:
    """Startup recovery for a turn that an Orchestra death cut before its terminal.

    Only a session the boot found mid-turn is passed in. Its steered receipts
    after its last logged turn end are candidates because steers are accepted
    only while a turn runs, and no recovery intent was written for that turn.
    If a successful turn's asynchronous terminal log was lost, its receipts can
    also fall after this cutoff and be redelivered. Recovery is at-least-once;
    duplicates are possible. Turns already recovered are skipped by the done marker.
    """
    with db._conn() as connection:
        # The event time, not the row id: log rows are written by a thread pool, so
        # an older turn's end can get a higher id than a newer one.
        last_end_ts = connection.execute(
            "SELECT MAX(ts) FROM logs WHERE session_id=? AND type='status' "
            "AND content LIKE 'turn ended%'",
            (target_session_id,),
        ).fetchone()
        rows = connection.execute(
            """SELECT provider_ref, updated_at FROM message_deliveries
               WHERE target_session_id=? AND state='SUBMITTED' AND provider_ref LIKE ?""",
            (target_session_id, f"{_STEERED_PROVIDER_REF_PREFIX}%"),
        ).fetchall()
    def instant(stamp: str) -> datetime:
        value = datetime.fromisoformat(stamp)
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    since = instant(last_end_ts[0]) if last_end_ts and last_end_ts[0] else None
    turns = []
    for row in rows:
        if since is not None and instant(row["updated_at"]) <= since:
            continue
        turn = row["provider_ref"][len(_STEERED_PROVIDER_REF_PREFIX):]
        if turn not in turns:
            turns.append(turn)
    return sum(requeue_failed_turn(target_session_id, turn) for turn in turns)


def retry_pending_steer_recoveries() -> int:
    """Finish recoveries whose transaction failed after their intent was committed."""
    with db._conn() as connection:
        keys = [row[0] for row in connection.execute(
            "SELECT key FROM kv WHERE key LIKE ? ORDER BY value",
            (f"{_STEER_RECOVERY_PENDING}%",),
        )]
    requeued = 0
    for key in keys:
        target_session_id, _, provider_ref = key[len(_STEER_RECOVERY_PENDING):].partition(":")
        try:
            requeued += _complete_steer_recovery(target_session_id, provider_ref)
        except Exception as error:
            logger.warning(
                "steer recovery %s:%s still pending: %s",
                target_session_id, provider_ref, err_text(error),
            )
    return requeued


def _requeue_failed_turn(connection, target_session_id: str, provider_ref: str) -> int:
    now = time.time()
    stored_ref = f"{_STEERED_PROVIDER_REF_PREFIX}{provider_ref}"
    rows = connection.execute(
        """SELECT * FROM message_deliveries
           WHERE target_session_id=? AND provider_ref=? AND state='SUBMITTED'
           ORDER BY accept_seq""",
        (target_session_id, stored_ref),
    ).fetchall()
    for row in rows:
        provenance = MessageProvenance.from_storage(
            row["origin"], row["origin_detail"],
        )
        if _is_cron_delivery(row, provenance):
            # Keep cron's captured generation and rendered body under the
            # durable runner's gate. The legacy name-keyed mailbox loses both.
            connection.execute(
                """UPDATE message_deliveries
                   SET state='PREPARING', provider_ref=NULL, updated_at=?
                   WHERE delivery_id=? AND state='SUBMITTED'""",
                (_now(), row["delivery_id"]),
            )
            continue
        sender = row["source_name"] or ", ".join(provenance.senders)
        connection.execute(
            """INSERT INTO mailbox (
                   recipient, scope, sender, body, origin, origin_detail,
                   created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                row["target_name"], row["target_scope"], sender,
                _delivery_body_for_recovery(row, provenance), row["origin"],
                json.dumps({
                    "senders": [sender],
                    "subtype": "direct_message_recovery",
                    "ref": row["delivery_id"],
                }, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                now,
            ),
        )
        connection.execute(
            """UPDATE message_deliveries
               SET state='WAITING_NEXT_TURN', updated_at=?
               WHERE delivery_id=? AND state='SUBMITTED'""",
            (now, row["delivery_id"]),
        )
    return len(rows)


def complete_recovered_mailbox_delivery(
    mailbox_ids: list[int], delivery_ids: list[str], *, route=None,
) -> list[str]:
    """Commit mailbox acknowledgement and recovered receipt completion together.

    `route` is `AgentSession.send`'s result for the redelivery. The receipt then
    names the turn that carries it now: a steer without its own backup copy keeps
    `steered:<turn>`, so the next failure of that turn requeues it again; the
    initial input of a turn, or a steer whose backup owns recovery, is the plain
    turn. An unknown route stores no turn instead of the previous, finished one.
    """
    if not mailbox_ids:
        return []
    kind, turn, backed_up = route if route else (None, None, False)
    provider_ref = None
    if turn:
        steered = kind == "steer" and not backed_up
        provider_ref = f"{_STEERED_PROVIDER_REF_PREFIX}{turn}" if steered else turn
    mailbox_placeholders = ",".join("?" * len(mailbox_ids))
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            f"UPDATE mailbox SET delivered_at=? WHERE id IN ({mailbox_placeholders})",
            (time.time(), *mailbox_ids),
        )
        if delivery_ids:
            placeholders = ",".join("?" * len(delivery_ids))
            submitted = connection.execute(
                f"""UPDATE message_deliveries
                    SET state='SUBMITTED', provider_ref=?, updated_at=?
                    WHERE delivery_id IN ({placeholders})
                      AND state='WAITING_NEXT_TURN'
                    RETURNING delivery_id, EXISTS (
                        SELECT 1 FROM message_delivery_handoffs h
                        WHERE h.delivery_id=message_deliveries.delivery_id AND h.reply_chat_id>0
                    ) AS is_handoff""",
                (provider_ref, datetime.now(timezone.utc).isoformat(), *delivery_ids),
            )
            return [row["delivery_id"] for row in submitted if row["is_handoff"]]
    return []


def targets_with_uncertain_delivery(target_ids: list[str] | None = None) -> set[str]:
    """Read uncertain delivery markers for the listed agents in one query."""
    if target_ids == []:
        return set()
    sql = "SELECT DISTINCT target_session_id FROM message_deliveries WHERE state='DELIVERY_UNKNOWN'"
    params = ()
    if target_ids is not None:
        sql += " AND target_session_id IN (SELECT value FROM json_each(?))"
        params = (json.dumps(target_ids),)
    with db._conn() as connection:
        return {row[0] for row in connection.execute(sql, params)}


def _next_target_delivery(
    target_session_id: str,
    *,
    connection: sqlite3.Connection | None = None,
) -> sqlite3.Row | None:
    placeholders = ",".join("?" * len(_TERMINAL_DELIVERY_STATES))
    sql = f"""SELECT * FROM message_deliveries
             WHERE target_session_id=? AND state NOT IN ({placeholders})
               AND NOT (state='WAITING_NEXT_TURN' AND COALESCE(provider_ref, '')=?)
             ORDER BY accept_seq LIMIT 1"""
    params = (target_session_id, *_TERMINAL_DELIVERY_STATES, _TURN_END_HOLD_PROVIDER_REF)
    if connection is not None:
        return connection.execute(sql, params).fetchone()
    with db._conn() as current:
        return current.execute(sql, params).fetchone()


def _retire_unavailable_target(session_id: str, *, check_paths: bool) -> bool:
    try:
        require_target(db.get_session(session_id), check_paths=check_paths)
    except TargetUnavailable as error:
        with db._conn() as connection:
            fail_pending_target(connection, session_id, str(error))
        return True
    return False


def _settle_owner_receipt(row, manager=None, *, prior=None):
    if manager is None:
        from app.deps import manager
    from app.session import AgentSession

    target = getattr(manager, "sessions", {}).get(row["target_session_id"])
    if isinstance(target, AgentSession):
        turns = target._turns
        turns.receipt_settled(row["accept_seq"], prior)


async def run_message_delivery(delivery_id: str, manager=None) -> DeliveryDeferred | None:
    """Return a proven deferral so the FIFO runner can check for a raced turn end."""
    row = _row(_validate_id(delivery_id))
    if row is None:
        raise KeyError(f"message delivery not found: {delivery_id}")
    try:
        return await _deliver_receipt(row, manager)
    finally:
        _settle_owner_receipt(row, manager)


async def _deliver_receipt(row, manager):
    from app import fan_barrier

    delivery_id = row["delivery_id"]
    # Reject retired sessions before fan interception or recording input.
    # The manager rechecks paths under the lock against the actual live owner.
    if _retire_unavailable_target(row["target_session_id"], check_paths=False):
        return
    if row["source_principal"] == BACKGROUND_FAILURE_PRINCIPAL:
        parent = db.get_session(row["target_session_id"])
        if not parent or parent["scope"] != row["target_scope"]:
            mark_message_delivery_failed_before_submit(
                delivery_id, TargetTaskChangedError("parent scope changed before delivery"),
            )
            return
    intercepted = fan_barrier.intercept_delivery_report(
        row["source_name"],
        row["target_name"],
        row["target_scope"],
        row["message"],
        row["message_kind"],
        row["source_scope"],
        delivery_id,
    )
    prepared = prepare_message_delivery(delivery_id)
    if prepared["delivery_state"] != "PREPARING":
        return
    row = _row(delivery_id)
    if manager is None:
        from app.deps import manager as manager
    context = MessageDeliveryContext(
        delivery_id,
        history_user_message=prepared["history_user_message"],
        provenance=prepared["provenance"],
        message_kind=row["message_kind"],
    )
    if intercepted and not intercepted["released"]:
        _mark_message_delivery_fan_buffered(delivery_id, intercepted["fan_id"])
        return
    try:
        try:
            await manager.send_message_delivery(
                row["target_session_id"], row["rendered_message"],
                delivery=context, target_generation=row["target_generation"],
                provenance=context.provenance,
            )
        except (Exception, asyncio.CancelledError) as error:
            if context.cancelled_claim:
                await asyncio.shield(context.cancelled_claim)
                await notify_message_delivery_failure(delivery_id, manager=manager)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return
            for item in context.batch[1:]:
                if context.dispatched:
                    await db.run_session_db(mark_message_delivery_unknown, item["delivery_id"], error)
                elif not isinstance(error, DeliveryDeferred):
                    await db.run_session_db(mark_message_delivery_failed_before_submit, item["delivery_id"], error)
            raise
        finally:
            if context.batch:
                _settle_owner_receipt({**row, "accept_seq": context.batch[-1]["accept_seq"]}, manager)
        if intercepted and intercepted["released"]:
            logger.info(
                "fan parent wake submitted: fan=%s target=%s delivery_id=%s",
                intercepted["fan_id"], row["target_name"], delivery_id,
            )
    except _DispatchClaimLost:
        # The losing runner must not mark the winner's submission as failed.
        return
    except asyncio.CancelledError as error:
        from app.restart_drain import is_draining

        if context.cancelled_claim:
            raise
        if context.dispatched:
            mark_message_delivery_unknown(delivery_id, error)
        elif asyncio.get_running_loop() in _stopping_loops:
            # A final event-loop cancellation can reach the runner itself.
            # Preserve the prepared input and propagate cancellation.
            raise
        elif (row["source_principal"] == BACKGROUND_FAILURE_PRINCIPAL
              or _is_cron_delivery(row, context.provenance) or is_draining(manager)):
            # Runtime teardown or drain may cancel a runner before it reaches the
            # provider. Keep the already accepted payload QUEUED for reopen/boot.
            if _is_chat_logged(row):
                _update_state(
                    delivery_id, "QUEUED", error=_DRAIN_PARKED_CHAT_LOGGED, clear_user_log=False,
                )
            else:
                _update_state(delivery_id, "QUEUED", clear_user_log=True)
            if intercepted and intercepted["released"]:
                fan_barrier.rearm_wake(intercepted["fan_id"])
        else:
            mark_message_delivery_failed_before_submit(delivery_id, error)
            try:
                await notify_message_delivery_failure(delivery_id, manager=manager)
            except Exception as notice_error:
                logger.warning(
                    "message delivery failure notice %s remains pending: %s",
                    delivery_id, err_text(notice_error),
                )
            if intercepted and intercepted["released"]:
                fan_barrier.rearm_wake(intercepted["fan_id"])
        raise
    except Exception as error:
        from app.antigravity_acp import AcpShutdown
        from app.quota_gate import QuotaGateError
        from app.restart_drain import DrainingRefused

        if isinstance(error, AcpShutdown) and not context.dispatched:
            # Keep PREPARING and its original history row. Boot recovery owns
            # this FIFO head. A started write still takes the unknown path.
            return
        if _direct_deferral(error, dispatched=context.dispatched):
            # AgentSession may already have applied this transition under its lock.
            outcome = mark_message_delivery_unknown(delivery_id, error)
            if outcome["delivery_state"] == "QUEUED":
                # A released fan manifest is already in this receipt. Re-arming
                # its deadline would also send the manifest independently.
                return error
            raise
        if context.dispatched:
            outcome = mark_message_delivery_unknown(delivery_id, error)
            if outcome["delivery_state"] != "FAILED_BEFORE_SUBMIT":
                raise
        elif isinstance(error, TargetUnavailable):
            with db._conn() as connection:
                fail_pending_target(connection, row["target_session_id"], str(error))
            if intercepted and intercepted["released"]:
                fan_barrier.rearm_wake(intercepted["fan_id"])
            return
        elif isinstance(error, DrainingRefused):
            # PR-1B: ALL delivery kinds park durably as QUEUED during drain (never
            # FAILED_BEFORE_SUBMIT), and resume cleanly on drain reopen or boot.
            if _is_chat_logged(row):
                _update_state(
                    delivery_id, "QUEUED", error=_DRAIN_PARKED_CHAT_LOGGED, clear_user_log=False,
                )
            else:
                _update_state(delivery_id, "QUEUED", clear_user_log=True)
            if intercepted and intercepted["released"]:
                fan_barrier.rearm_wake(intercepted["fan_id"])
            return
        elif isinstance(error, QuotaGateError):
            mark_message_delivery_waiting_quota(delivery_id, error.decision)
            from app import report_holds

            report_holds.ensure_runner(manager)
            if intercepted and intercepted["released"]:
                fan_barrier.rearm_wake(intercepted["fan_id"])
            return
        else:
            mark_message_delivery_failed_before_submit(delivery_id, error)
        try:
            await notify_message_delivery_failure(delivery_id, manager=manager)
        except Exception as notice_error:
            logger.warning(
                "message delivery failure notice %s remains pending: %s",
                delivery_id, err_text(notice_error),
            )
        if intercepted and intercepted["released"]:
            fan_barrier.rearm_wake(intercepted["fan_id"])
        raise


def _failure_notice(delivery_id: str) -> dict | None:
    with db._conn() as connection:
        _ensure_failure_notice_schema(connection)
        row = connection.execute(
            "SELECT * FROM message_delivery_failure_notices WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
    return dict(row) if row else None


def has_verified_delivery_failure(
    source_session_id: str,
    delivery_id: str,
    *,
    target_name: str | None = None,
    target_scope: str | None = None,
) -> bool:
    """Verify a durable failed delivery owned by source_session_id for Antigravity admission."""
    if not isinstance(source_session_id, str) or not source_session_id:
        return False
    if not isinstance(delivery_id, str) or not delivery_id:
        return False
    with db._conn() as connection:
        row = connection.execute(
            """SELECT s.name, s.scope FROM message_deliveries d
               JOIN sessions s ON s.id = d.source_session_id
               WHERE d.delivery_id = ?
                 AND d.source_session_id = ?
                 AND d.origin = 'agent'
                 AND d.state IN ('FAILED_BEFORE_SUBMIT', 'DELIVERY_UNKNOWN_ORPHANED')
                 AND s.status != 'archived'
               LIMIT 1""",
            (delivery_id, source_session_id),
        ).fetchone()
        if row is None:
            row = connection.execute(
                """SELECT s.name, s.scope FROM initial_deliveries d
                   JOIN sessions s ON s.name = d.sender AND s.scope = d.scope
                   WHERE d.delivery_id = ?
                     AND s.id = ?
                     AND d.origin = 'agent'
                     AND d.state IN ('FAILED_BEFORE_SUBMIT', 'DELIVERY_UNKNOWN')
                     AND s.status != 'archived'
                   LIMIT 1""",
                (delivery_id, source_session_id),
            ).fetchone()
    if row is None:
        return False
    if target_name and row["name"] != target_name:
        return False
    if target_scope and row["scope"] != target_scope:
        return False
    return True


async def _notice_db(operation, *args):
    """Offload file-backed notices. A borrowed in-memory DB is thread-affine."""
    try:
        return await db.run_session_db(operation, *args)
    except sqlite3.ProgrammingError as exc:
        if "SQLite objects created in a thread" not in str(exc):
            raise
        # A caller supplying a private in-memory connection cannot reopen it
        # in a worker. Never retry a file-backed operation on the event loop.
        with db._conn() as connection:
            if any(row[2] for row in connection.execute("PRAGMA database_list")):
                raise
        return operation(*args)


async def notify_message_delivery_failure(delivery_id: str, manager=None) -> None:
    """Drain one durable failure notice; its stable log event prevents restart duplicates."""
    existing_task = _failure_notice_tasks.get(delivery_id)
    if existing_task is not None and not existing_task.done():
        await existing_task
        return

    async def deliver() -> None:
        latest = await _notice_db(_failure_notice, delivery_id)
        if latest is None or latest["delivered_at"]:
            return
        details = json.loads(latest["error_json"])
        event_id = details.get("_notice_event_id") or f"message-delivery-failed:{delivery_id}"

        def already_logged():
            with db._conn() as connection:
                return db.log_id_for_event(connection, latest["source_session_id"], event_id) is not None

        def mark_delivered():
            with db._conn() as connection:
                connection.execute(
                    "UPDATE message_delivery_failure_notices SET delivered_at=? "
                    "WHERE delivery_id=? AND error_json=? AND delivered_at IS NULL",
                    (_now(), delivery_id, latest["error_json"]),
                )

        if await _notice_db(already_logged):
            await _notice_db(mark_delivered)
            return
        uncertain = details.get("outcome_unknown") is True
        kind = "Initial task" if details.get("delivery_kind") == "initial" else "Message"
        outcome = "has UNKNOWN delivery outcome" if uncertain else "was NOT delivered"
        text = (
            f"{kind} to '{latest['target_name']}' {outcome}; "
            f"delivery_id={delivery_id}; code={details.get('code', 'DELIVERY_NOT_SUBMITTED')}: "
            f"{details.get('message', 'No error details available')}"
        )
        sender_manager = manager
        if sender_manager is None:
            from app.deps import manager as sender_manager
        from app.events import InjectedMessage

        provenance = MessageProvenance(
            origin="platform", senders=("Orchestra",),
            subtype="message_delivery_failed", ref=delivery_id,
        )
        await sender_manager.send(
            latest["source_session_id"],
            InjectedMessage(text=text, provenance=provenance, event_id=event_id),
            provenance=provenance,
        )
        await _notice_db(mark_delivered)

    task = asyncio.create_task(deliver())
    _failure_notice_tasks[delivery_id] = task
    try:
        await task
    finally:
        if _failure_notice_tasks.get(delivery_id) is task:
            _failure_notice_tasks.pop(delivery_id, None)


def _pending_failure_notices():
    with db._conn() as connection:
        _ensure_failure_notice_schema(connection)
        _backfill_failure_notices(connection)
        return connection.execute(
            "SELECT delivery_id FROM message_delivery_failure_notices "
            "WHERE delivered_at IS NULL ORDER BY created_at"
        ).fetchall()


async def recover_message_delivery_failure_notices(manager=None, *, offload=False) -> int:
    # Startup and periodic recovery require fresh worker-owned connections.
    run = db.run_session_db if offload else _notice_db
    rows = await run(_pending_failure_notices)
    sent = 0
    for row in rows:
        try:
            await notify_message_delivery_failure(row["delivery_id"], manager=manager)
        except Exception as error:
            logger.warning(
                "message delivery failure notice %s remains pending: %s",
                row["delivery_id"], err_text(error),
            )
            continue
        sent += 1
    return sent


def _has_queued_behind_waiting_head(target_session_id: str) -> bool:
    with db._conn() as connection:
        head = _next_target_delivery(target_session_id)
        if head is None or head["state"] != "WAITING_NEXT_TURN":
            return False
        return connection.execute(
            """SELECT 1 FROM message_deliveries WHERE target_session_id=?
               AND state IN ('QUEUED','PREPARING') AND accept_seq>? LIMIT 1""",
            (target_session_id, head["accept_seq"]),
        ).fetchone() is not None


def ensure_waiting_next_turn_mailbox_copies(target_session_id: str) -> int:
    """Rebuild crash-orphaned copies in the same transaction as the receipt check."""
    from app import mailbox
    repaired = 0
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            "SELECT * FROM message_deliveries WHERE target_session_id=? AND state='WAITING_NEXT_TURN' ORDER BY accept_seq",
            (target_session_id,),
        ).fetchall()
        for row in rows:
            exists = connection.execute(
                """SELECT 1 FROM mailbox WHERE recipient=? AND scope=? AND delivered_at IS NULL
                   AND json_extract(origin_detail,'$.subtype')='direct_message_recovery'
                   AND json_extract(origin_detail,'$.ref')=?""",
                (row["target_name"],row["target_scope"],row["delivery_id"]),
            ).fetchone()
            if exists:
                continue
            provenance = MessageProvenance.from_storage(row["origin"],row["origin_detail"])
            body = _delivery_body_for_recovery(row, provenance)
            mailbox.enqueue_event(row["target_name"],row["target_scope"],row["source_name"],
                body, provenance=MessageProvenance(
                    provenance.origin, provenance.senders, "direct_message_recovery",row["delivery_id"]),
                _connection=connection)
            repaired += 1
    return repaired


async def _unblock_waiting_head(target_session_id, manager=None):
    from app import mailbox
    from app.session_state import AgentStatus
    if _retire_unavailable_target(target_session_id, check_paths=True):
        return True
    if not _has_queued_behind_waiting_head(target_session_id):
        return False
    if manager is None:
        from app.deps import manager
    session = manager.sessions.get(target_session_id)
    if session is None:
        session = await manager.ensure_loaded_by_id(target_session_id)
    if (session is None or session.status not in (AgentStatus.IDLE, AgentStatus.WAITING)
            or getattr(session, "_compacting", False)):
        return False
    await db.run_write(ensure_waiting_next_turn_mailbox_copies, target_session_id)
    session._mailbox_held_after_stop = False
    queued = await mailbox.claim_async(session.name, session.scope)
    if not queued:
        return False
    await session._turns._deliver_mailbox(queued)
    head = _next_target_delivery(target_session_id)
    return head is None or head["state"] != "WAITING_NEXT_TURN"


def pause_delivery_runners(paused: bool) -> None:
    """Fence new FIFO work while owned sends settle during application teardown."""
    loop = asyncio.get_running_loop()
    if paused:
        _stopping_loops.add(loop)
    else:
        _stopping_loops.discard(loop)


async def run_target_message_deliveries(target_session_id: str, manager=None) -> bool:
    lock = _target_delivery_locks.setdefault(target_session_id, asyncio.Lock())
    async with lock:
        retried = None
        while True:
            if asyncio.get_running_loop() in _stopping_loops:
                return False
            head = _next_target_delivery(target_session_id)
            if head is None:
                return True
            if head["state"] == "WAITING_NEXT_TURN":
                if await _unblock_waiting_head(target_session_id, manager):
                    continue
                return False
            if head["state"] not in {"QUEUED", "PREPARING"}:
                return False
            try:
                deferred = await run_message_delivery(head["delivery_id"], manager=manager)
            except Exception:
                current = _row(head["delivery_id"])
                if current is None or current["state"] not in _TERMINAL_DELIVERY_STATES:
                    raise
                continue
            current = _row(head["delivery_id"])
            # A turn can finish before the owned send returns to this runner.
            # Recheck once per head. Further attempts require an actual wake.
            if (deferred is not None and str(deferred) != _ACP_DETACHED
                    and current is not None and current["state"] == "QUEUED"
                    and retried != head["delivery_id"]):
                if manager is None:
                    from app.deps import manager
                session = getattr(manager, "sessions", {}).get(target_session_id)
                backend = getattr(session, "_backend", None)
                if (getattr(session, "status", None) in (AgentStatus.IDLE, AgentStatus.WAITING)
                        and not getattr(session, "_compacting", False)
                        and not getattr(session, "_overflow_compact_scheduled", False)
                        and getattr(backend, "turn_settling", False) is not True
                        and getattr(backend, "_detached", False) is not True):
                    retried = head["delivery_id"]
                    continue
            # Терминальный ОТКАЗ этого сообщения не должен останавливать очередь: следующие
            # к нему отношения не имеют. Останавливаемся только если сообщение осталось
            # незавершённым — тогда повтор бессмысленен и его подхватит следующий заход.
            if (current is not None and current["state"] not in _TERMINAL_DELIVERY_STATES
                    and not _held_for_turn_end(current)):
                return False


def ensure_target_runner(target_session_id: str, manager=None) -> None:
    if asyncio.get_running_loop() in _stopping_loops:
        return
    current = _target_runner_tasks.get(target_session_id)
    if current is not None and not current.done():
        return
    head = _next_target_delivery(target_session_id)
    if head is None or (head["state"] not in {"QUEUED", "PREPARING"}
                        and not _has_queued_behind_waiting_head(target_session_id)):
        return
    task = asyncio.create_task(run_target_message_deliveries(target_session_id, manager=manager))
    _target_runner_tasks[target_session_id] = task
    task.add_done_callback(_observe_target_runner)


async def allow_immediate_dispatch(target_session_id: str) -> None:
    """Let a ready steer reach the backend before legacy HTTP success (also in soft drain).

    A slow or locked submission belongs to the runner. asyncio.wait neither
    cancels it on timeout nor rethrows its post-acceptance delivery error.
    """
    runner = _target_runner_tasks.get(target_session_id)
    if runner is not None:
        await asyncio.wait({runner}, timeout=0.05)


def resume_queued_message_deliveries() -> None:
    """Reopen known-unsubmitted queues after drain abort, without orphan recovery."""
    with db._conn() as connection:
        targets = connection.execute(
            "SELECT DISTINCT target_session_id FROM message_deliveries "
            "WHERE state IN ('QUEUED','PREPARING')"
        ).fetchall()
    for row in targets:
        target = row["target_session_id"]

        def wake(_finished=None, target=target):
            try:
                ensure_target_runner(target)
            except Exception as error:
                logger.warning("message delivery wake after drain aborted failed: %s", err_text(error))

        current = _target_runner_tasks.get(target)
        if current is not None and not current.done():
            # A refused runner may still be returning False. Re-arm after its
            # observer, rather than losing the wake or retrying it on a timer.
            current.add_done_callback(wake)
        else:
            wake()


def _observe_target_runner(task: asyncio.Task[bool]) -> None:
    target = None
    for target, current in list(_target_runner_tasks.items()):
        if current is task:
            _target_runner_tasks.pop(target, None)
            break
    else:
        target = None

    drained = False
    if not task.cancelled():
        try:
            drained = task.result()
        except Exception:
            logger.exception("message delivery runner failed")
    if target is None or not drained:
        return
    head = _next_target_delivery(target)
    if head is not None and head["state"] in {"QUEUED", "PREPARING"}:
        ensure_target_runner(target)


def _historical_codex_deferral(raw: str | None) -> bool:
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("ambiguous receipt fields")
        return fields

    try:
        envelope = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(envelope, dict):
        return False
    if "retryable" in envelope or "outcome_unknown" in envelope:
        if (envelope.pop("retryable", None) is not False
                or envelope.pop("outcome_unknown", None) is not True):
            return False
    return envelope == {
        "code": "DELIVERY_OUTCOME_UNKNOWN",
        "details": {"phase": "PROVIDER_CALL_STARTED", "exception_type": "DeliveryDeferred"},
        "message": f"Provider acceptance may have occurred: DeliveryDeferred: {_CODEX_SETTLING}",
    }


_boot_dispatches = ContextVar("boot_dispatches", default=None)


def snapshot_pending_dispatches() -> dict[int, tuple]:
    """Capture ambiguous receipt versions before the first live dispatch."""
    with db._conn() as connection:
        rows = connection.execute(
            """SELECT accept_seq, delivery_id, state, updated_at FROM message_deliveries
               WHERE state IN ('DISPATCHING','DELIVERY_UNKNOWN')"""
        )
        return {seq: (key, state, updated) for seq, key, state, updated in rows}


@contextmanager
def startup_recovery_scope(snapshot: dict[int, tuple]):
    """Fence only this background task and its SQLite thread, never a CLI restart."""
    token = _boot_dispatches.set(snapshot)
    try:
        yield
    finally:
        _boot_dispatches.reset(token)


def _recover_message_deliveries(target_session_id: str | None) -> tuple[set[str], int]:
    if target_session_id == "":
        raise ValueError("target session id must not be empty")
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        orphan_error = RuntimeError("orphaned provider dispatch")
        orphan_error_json = json.dumps(
            {
                "code": "DELIVERY_OUTCOME_UNKNOWN",
                "message": (
                    "Dispatch runtime was stopped while provider acceptance was uncertain; delivery may "
                    "already have been accepted."
                ),
                "retryable": False,
                "outcome_unknown": True,
                "details": {
                    "phase": "PROVIDER_CALL_STARTED",
                    "exception_type": type(orphan_error).__name__,
                },
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        scope_sql = " AND target_session_id=?" if target_session_id is not None else ""
        scope_args = (target_session_id,) if target_session_id is not None else ()
        snapshot = _boot_dispatches.get() if target_session_id is None else None
        candidates = connection.execute(
            """SELECT accept_seq, delivery_id, state, updated_at, error_json, provider_ref, user_log_id
               FROM message_deliveries WHERE state IN ('DISPATCHING','DELIVERY_UNKNOWN')""" + scope_sql,
            scope_args,
        ).fetchall()
        settled = 0
        for row in candidates:
            if snapshot is not None and snapshot.get(row["accept_seq"]) != (
                row["delivery_id"], row["state"], row["updated_at"],
            ):
                continue
            if (row["state"] == "DELIVERY_UNKNOWN" and row["provider_ref"] is None
                    and _historical_codex_deferral(row["error_json"])):
                _requeue_deferred(connection, row)
                continue
            settled += connection.execute(
                """UPDATE message_deliveries
                   SET state='DELIVERY_UNKNOWN_ORPHANED', error_json=?, updated_at=?
                   WHERE delivery_id=? AND state=?""",
                (orphan_error_json, _now(), row["delivery_id"], row["state"]),
            ).rowcount
        rows = connection.execute(
            """SELECT target_session_id FROM message_deliveries
               WHERE state IN ('QUEUED','PREPARING')""" + scope_sql + " ORDER BY accept_seq",
            scope_args,
        ).fetchall()
        targets = {row["target_session_id"] for row in rows}
    return targets, settled


async def recover_message_deliveries(*, target_session_id: str | None = None) -> int:
    """After runtime teardown, release ambiguous barriers without retrying their payloads.

    Targeted callers must exclude dispatch and new sends until teardown and this
    transaction finish. Late startup recovery must use the pre-dispatch snapshot.
    """
    targets, settled = await asyncio.to_thread(_recover_message_deliveries, target_session_id)
    for target in targets:
        ensure_target_runner(target)
    return settled


# ── Страж зависших доставок (V-966) ──
# `WAITING_NEXT_TURN` не терминальна и стоит ГОЛОВОЙ очереди цели, а её единственный выход —
# конец следующего хода цели (`_deliver_mailbox`). У простаивающей сессии хода нет, поэтому
# голова висела вечно, и всё принятое после неё стояло в `QUEUED` без ошибки (decision-cost,
# tender-triage, feat-kesha-alert: 12 записей, самая старая с 05.10). Страж ищет такие записи
# сам: архивной цели — видимый отказ отправителю, простаивающую живую — будит, остальное
# только называет в журнале. Неоднозначные `DISPATCHING`/`DELIVERY_UNKNOWN` не трогает:
# at-most-once сохраняется.
SWEEP_INTERVAL_SECONDS = 60.0
STUCK_WAKE_AFTER_SECONDS = 120.0
STUCK_WARN_AFTER_SECONDS = 3600.0
_DEAD_TARGET_STATES = ("QUEUED", "WAITING_NEXT_TURN", "WAITING_QUOTA")
_warned_stuck: set[str] = set()
_sweeper_task: asyncio.Task | None = None


def _age_seconds(stamp: str) -> float:
    try:
        return time.time() - datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return 0.0


def fail_pending_target(connection, session_id: str, reason: str) -> int:
    """Retire only pre-submit work. Never resolve an ambiguous provider outcome."""
    inbox = connection.execute(
        "UPDATE restart_inbox SET failed_at=? WHERE session_id=? "
        "AND delivered_at IS NULL AND failed_at IS NULL", (time.time(), session_id),
    )
    if inbox.rowcount:
        logger.warning("restart inbox: %s: %s (%d messages)", session_id, reason, inbox.rowcount)
    error = json.dumps(TargetUnavailable(reason).envelope())
    failed = 0
    for table, key in (("message_deliveries", "target_session_id"), ("initial_deliveries", "session_id")):
        rows = connection.execute(
            f"""UPDATE {table} SET state='FAILED_BEFORE_SUBMIT', error_json=?, updated_at=?
                WHERE {key}=? AND state IN ('QUEUED','PREPARING','WAITING_QUOTA','WAITING_NEXT_TURN')
                RETURNING *""", (error, _now(), session_id),
        ).fetchall()
        for row in rows:
            initial = table == "initial_deliveries"
            if not initial and _is_cron_delivery(row):
                _clear_prepared_input(connection, row)
            record_delivery_failure(connection, row, initial=initial)
            if not initial:
                connection.execute(
                    """UPDATE mailbox SET delivered_at=?
                       WHERE delivered_at IS NULL
                         AND json_extract(origin_detail,'$.subtype')='direct_message_recovery'
                         AND json_extract(origin_detail,'$.ref')=?""",
                    (time.time(), row["delivery_id"]),
                )
            failed += 1
    return failed


def fail_deliveries_to_archived_targets(target_session_id: str | None = None) -> int:
    """Reconcile legacy or late queue entries targeting an archived session."""
    placeholders = ",".join("?" * len(_DEAD_TARGET_STATES))
    scope_sql = " AND d.target_session_id=?" if target_session_id else ""
    with db._conn() as connection:
        rows = connection.execute(
            f"""SELECT DISTINCT d.target_session_id FROM message_deliveries d
                LEFT JOIN sessions s ON s.id=d.target_session_id
                WHERE d.state IN ({placeholders})
                  AND (s.id IS NULL OR s.status='archived'){scope_sql}""",
            (*_DEAD_TARGET_STATES, *((target_session_id,) if target_session_id else ())),
        ).fetchall()
        return sum(fail_pending_target(connection, row[0], "session_archived") for row in rows)


def _waiting_targets():
    with db._conn() as connection:
        return connection.execute(
            "SELECT target_session_id, MIN(updated_at) AS since FROM message_deliveries "
            "WHERE state='WAITING_NEXT_TURN' GROUP BY target_session_id"
        ).fetchall()


async def _wake_idle_waiting_targets(manager) -> int:
    from app import mailbox
    from app.restart_drain import is_draining
    from app.session_state import AgentStatus

    if is_draining(manager):
        return 0

    rows = await asyncio.to_thread(_waiting_targets)
    if is_draining(manager):
        return 0
    sessions = []
    for row in rows:
        if (_age_seconds(row["since"]) < STUCK_WAKE_AFTER_SECONDS
                and not _has_queued_behind_waiting_head(row["target_session_id"])):
            continue
        if _retire_unavailable_target(row["target_session_id"], check_paths=True):
            continue
        session = manager.sessions.get(row["target_session_id"])
        if session is None:
            session = await manager.ensure_loaded_by_id(row["target_session_id"])
        sessions.append(session)
    # A Codex orchestrator's turn held agent input for its end, then was cut without one
    # (CLI or service restart): only the mailbox remembers those rows (02.11).
    get_by_name = getattr(manager, "get_by_name", None)
    if callable(get_by_name):
        held = await asyncio.to_thread(mailbox.stale_turn_end_hold_recipients, STUCK_WAKE_AFTER_SECONDS)
        if is_draining(manager):
            return 0
        for recipient, scope in held:
            found = get_by_name(recipient, scope)
            if found is None:
                continue
            session = manager.sessions.get(found.id)
            if session is None:
                session = await manager.ensure_loaded_by_id(found.id)
            if session is not None and session not in sessions:
                sessions.append(session)
    woken = 0
    for session in sessions:
        # WAITING is a finished turn with background jobs still running; like IDLE it
        # starts a new turn on input. Skipping it held recovered steers until the
        # jobs ended or a manual CLI restart reset the status to IDLE.
        if (
            session is None
            or session.status not in (AgentStatus.IDLE, AgentStatus.WAITING)
            or session._compacting
        ):
            continue
        # After the owner's Stop of a Codex turn the rows wait for the next turn that a
        # new message or wake starts; the sweep must not start one by itself (02.11).
        held_by_stop = getattr(getattr(session, "_turns", None), "mailbox_held_by_stop", None)
        explicit_turn = _has_queued_behind_waiting_head(session.id)
        if callable(held_by_stop) and held_by_stop() is True and not explicit_turn:
            continue
        await db.run_write(ensure_waiting_next_turn_mailbox_copies, session.id)
        if explicit_turn:
            session._mailbox_held_after_stop = False
        queued = await mailbox.claim_async(session.name, session.scope)
        if not queued:
            continue
        session._log("status", f"mailbox: {len(queued)} — зависшая доставка выдаётся простаивающей сессии")
        if explicit_turn:
            await session._turns._deliver_mailbox(queued)
            # The receipt is submitted; resume the tail immediately in its runner.
            # A sweep must not wait on an unrelated recipient's provider transport.
            ensure_target_runner(session.id, manager=manager)
        else:
            session._spawn_bg(session._turns._deliver_mailbox(queued))
        woken += 1
    return woken


def _warn_long_stuck() -> int:
    with db._conn() as connection:
        rows = connection.execute(
            "SELECT delivery_id, target_session_id, target_name, state, updated_at "
            "FROM message_deliveries WHERE state IN ('QUEUED','PREPARING','WAITING_NEXT_TURN')"
        ).fetchall()
    fresh = 0
    for row in rows:
        if row["delivery_id"] in _warned_stuck or _age_seconds(row["updated_at"]) < STUCK_WARN_AFTER_SECONDS:
            continue
        _warned_stuck.add(row["delivery_id"])
        fresh += 1
        logger.warning(
            "message delivery %s to %s stuck in %s since %s",
            row["delivery_id"], row["target_name"], row["state"], row["updated_at"],
        )
        db.add_log(
            row["target_session_id"], datetime.now(timezone.utc), "warning",
            f"message delivery {row['delivery_id']} has been {row['state']} since "
            f"{row['updated_at']} and is not being delivered",
        )
    return fresh


def _runnable_targets():
    with db._conn() as connection:
        return [row[0] for row in connection.execute(
            "SELECT DISTINCT target_session_id FROM message_deliveries WHERE state IN ('QUEUED','PREPARING')"
        )]


def _retire_archived_notices():
    with db._conn() as connection:
        # Отправитель в архиве уже не прочтёт отказ; без этого запись жила бы вечно и
        # шумела бы предупреждением каждую минуту.
        connection.execute(
            """UPDATE message_delivery_failure_notices SET delivered_at=?
               WHERE delivered_at IS NULL AND NOT EXISTS (
                   SELECT 1 FROM sessions s
                   WHERE s.id=source_session_id AND s.status!='archived')""",
            (_now(),),
        )


async def sweep_stuck_deliveries(manager=None) -> dict:
    if manager is None:
        from app.deps import manager as manager
    result = {
        "archived": 0, "woken": 0, "runners": 0, "warned": 0, "notices": 0,
        "recovered": 0,
    }
    result["recovered"] = await asyncio.to_thread(retry_pending_steer_recoveries)
    result["archived"] = await asyncio.to_thread(fail_deliveries_to_archived_targets)
    result["woken"] = await _wake_idle_waiting_targets(manager)
    from app.restart_drain import is_draining

    if not is_draining(manager):
        targets = await asyncio.to_thread(_runnable_targets)
        if is_draining(manager):
            targets = []
        for target in targets:
            ensure_target_runner(target)
            result["runners"] += 1
    result["warned"] = await asyncio.to_thread(_warn_long_stuck)
    await db.run_write(_retire_archived_notices)
    result["notices"] = await recover_message_delivery_failure_notices(manager, offload=True)
    return result


async def _sweep_forever(manager) -> None:
    while True:
        try:
            await sweep_stuck_deliveries(manager)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning("message delivery sweep failed: %s", err_text(error))
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)


def start_sweeper(manager) -> asyncio.Task:
    global _sweeper_task
    if _sweeper_task is None or _sweeper_task.done():
        _sweeper_task = asyncio.create_task(_sweep_forever(manager))
    return _sweeper_task


def sweeper_task() -> asyncio.Task | None:
    return _sweeper_task if _sweeper_task is not None and not _sweeper_task.done() else None
