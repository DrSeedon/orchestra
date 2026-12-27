"""Durable, non-waking message mailbox."""

import asyncio
from dataclasses import dataclass
import threading
import time

from app import db
from app.events import MessageProvenance


def enqueue(
    recipient: str, scope: str, sender: str, body: str, *,
    provenance: MessageProvenance, idempotency_key: str | None = None,
) -> int:
    """Store a message; repeated non-empty keys return the original durable id."""
    return enqueue_event(recipient, scope, sender, body, provenance=provenance,
                         idempotency_key=idempotency_key)["id"]


def enqueue_event(
    recipient: str, scope: str, sender: str, body: str, *,
    provenance: MessageProvenance, idempotency_key: str | None = None,
    _connection=None,
) -> dict:
    from contextlib import nullcontext
    origin, origin_detail = provenance.to_storage()
    with (nullcontext(_connection) if _connection is not None else db._conn()) as connection:
        # Serializes lookup and insert, including concurrent retries.
        if _connection is None:
            connection.execute("BEGIN IMMEDIATE")
        key = idempotency_key or None
        if key:
            row = connection.execute(
                "SELECT id FROM mailbox WHERE recipient=? AND scope=? AND idempotency_key=?",
                (recipient, scope, key),
            ).fetchone()
            if row:
                return {"id": row["id"], "deduplicated": True}
        cursor = connection.execute(
            """INSERT INTO mailbox
               (recipient, scope, sender, body, origin, origin_detail, created_at, idempotency_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (recipient, scope, sender, body, origin, origin_detail, time.time(), key),
        )
        from app import timers
        if timers.is_owner_reply(provenance):
            timers.cancel_for_owner_reply(recipient, scope, _connection=connection)
        return {"id": int(cursor.lastrowid), "deduplicated": False}


def format_event_batch(items: list[dict], *, structured: bool = True) -> str:
    def render(item):
        return f"[from:{item['sender'] or ', '.join(item['provenance'].senders)}] {item['body']}"
    if len(items) < 2 or not structured:
        return "\n\n".join(render(item) for item in items)
    count = len(items)
    return (f'<event-inbox count="{count}">\n'
            + "\n\n".join(f"[event {i}/{count}] {render(item)}"
                              for i, item in enumerate(items, 1))
            + "\n</event-inbox>")


_wake_tasks = {}


@dataclass(frozen=True, kw_only=True)
class _VerificationClaim(MessageProvenance):
    """Local delivery identity. Never encoded into sender-controlled provenance."""

    mailbox_id: int
    claimed_at: float
    body: str


def has_verification_wake(session_id, name, scope, *, claim=None) -> bool:
    """Select a wakeable event, or recheck one exact lease through ACP submission."""
    if not session_id or not name or not scope:
        return False
    if claim is None:
        condition = "(m.claimed_at IS NULL OR m.claimed_at < ?)"
        args = (time.time() - CLAIM_LEASE_SECONDS,)
    elif isinstance(claim, _VerificationClaim):
        condition = "m.id=? AND m.claimed_at=? AND m.body=? AND v.operation_id=?"
        args = (claim.mailbox_id, claim.claimed_at, claim.body, claim.ref)
    else:
        return False
    from app.task_verification import event_body

    with db._conn() as conn:
        rows = conn.execute(
            f"""SELECT m.body, m.origin_detail, v.operation_id, r.status, r.verdict_value
                FROM mailbox m
                JOIN sessions s ON s.id=? AND s.name=m.recipient AND s.scope=m.scope
                JOIN task_verifications v ON v.operation_id=CASE WHEN json_valid(m.origin_detail)
                                                               THEN json_extract(m.origin_detail,'$.ref') END
                JOIN task_verification_watchers w ON w.operation_id=v.operation_id AND w.session_id=s.id
                JOIN review_receipts r ON r.receipt_id=v.operation_id AND r.scope=RTRIM(s.scope,'/')
                WHERE m.recipient=? AND m.scope=? AND m.delivered_at IS NULL AND {condition}
                  AND m.origin='platform' AND m.sender='verification'
                  AND m.idempotency_key='verification:' || v.operation_id
                  AND s.status NOT IN ('archived','closed')
                  AND r.runtime='oracle' AND r.job_id=v.operation_id
                  AND ((r.status='completed' AND r.verdict_value IN ('passed','failed','inconclusive'))
                       OR (r.status='interrupted' AND r.verdict_value='inconclusive'))
                  AND r.verification_kind IN ('advisory_check','gate_verify')
                  AND r.verification_kind=r.mode
                  AND CASE WHEN json_valid(v.result) THEN json_extract(v.result,'$.status') END=r.verdict_value""",
            (session_id, name, scope, *args),
        )
        for body, detail, key, status, verdict in rows:
            expected = MessageProvenance("platform", ("verification",), "inbox_event", key).to_storage()
            if (detail == expected[1] and body == event_body(key, status, verdict)
                    and (claim is None or claim.to_storage() == expected)):
                return True
    return False


def _has_consumer_wake(session_id, name, scope):
    """Keep the recovery sweep off the event loop and skip unrelated message bodies."""
    from app.antigravity_acp import is_one_shot_timer_wake

    verification = False
    with db._conn() as conn:
        rows = conn.execute(
            """SELECT origin, origin_detail FROM mailbox
               WHERE recipient=? AND scope=? AND delivered_at IS NULL
                 AND (origin='background_task' OR (origin='platform' AND sender='verification'
                                                  AND idempotency_key GLOB 'verification:*'))""",
            (name, scope),
        )
        for origin, detail in rows:
            if origin == "platform":
                verification = True
            elif is_one_shot_timer_wake(MessageProvenance.from_storage(origin, detail), name, scope):
                return True
    return verification and has_verification_wake(session_id, name, scope)


async def wake_recipient(recipient, scope, *, manager=None, coalesce_delay_s=0.05):
    """One in-flight wake per address; the mailbox remains durable if busy/offline."""
    from app.session_state import AgentStatus
    if manager is None:
        from app.deps import manager
    key = (recipient, scope)
    task = _wake_tasks.get(key)
    if task is None or task.done():
        async def deliver():
            from app.restart_drain import is_draining

            if is_draining(manager):
                return False
            await asyncio.sleep(coalesce_delay_s)
            if is_draining(manager):
                return False
            session = manager.get_by_name(recipient, scope)
            if session is None:
                return False
            from app.antigravity_acp import is_consumer_model
            session_id = session.id
            consumer = is_consumer_model(getattr(session, "model", ""))
            if consumer and not await asyncio.to_thread(
                _has_consumer_wake, session_id, recipient, scope,
            ):
                return False
            if is_draining(manager):
                return False
            session = await manager.ensure_loaded_by_id(session_id)
            if is_draining(manager):
                return False  # Return BEFORE claim() so rows stay durable for reopen/boot.
            if (session is None or session.status not in (AgentStatus.IDLE, AgentStatus.WAITING)
                    or getattr(session, "_compacting", False)):
                return False  # Running turns drain their mailbox at turn end.
            if consumer and (session.id, session.name, session.scope) != (session_id, recipient, scope):
                return False  # A rename or replacement during load cannot inherit this wake.
            session._mailbox_held_after_stop = False  # An explicit event requests a turn.
            queued = await claim_async(recipient, scope)
            if not queued:
                return False
            await session._turns._deliver_mailbox(queued)
            return True
        task = asyncio.create_task(deliver(), name=f"inbox-wake:{recipient}")
        _wake_tasks[key] = task
        def finished(done):
            if _wake_tasks.get(key) is done:
                _wake_tasks.pop(key, None)
        task.add_done_callback(finished)
    return await asyncio.shield(task)


def _pending_event_addresses():
    # Keep archived events durable for a later reopen. Checking eligibility in
    # this lookup avoids a second connection for each dead address every tick.
    with db._conn() as connection:
        return connection.execute(
            """SELECT DISTINCT m.recipient, m.scope, s.id AS active_id
               FROM mailbox m LEFT JOIN sessions s
                 ON s.name=m.recipient AND s.scope=rtrim(m.scope,'/') AND s.status!='archived'
               WHERE m.delivered_at IS NULL
                 AND json_extract(m.origin_detail, '$.subtype') IN ('timer', 'approval', 'inbox_event')"""
        ).fetchall()


async def recover_event_wakes(manager):
    """Retry durable timer/approval/external events after restart or a failed wake."""
    from app.restart_drain import is_draining

    if is_draining(manager):
        return
    rows = await asyncio.to_thread(_pending_event_addresses)
    if not rows or is_draining(manager):
        return
    live = {(s.name, s.scope) for s in manager.sessions.values()}
    await asyncio.gather(*(wake_recipient(row["recipient"], row["scope"], manager=manager)
                           for row in rows if row["active_id"] is not None
                           or (row["recipient"], row["scope"].rstrip("/")) in live))


async def stop_wakes():
    tasks = list(_wake_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _wake_tasks.clear()


def _resource(row, *, lease=None) -> dict:
    value = dict(row)
    provenance = MessageProvenance.from_storage(
        value.pop("origin"), value.pop("origin_detail"),
    )
    key = value.pop("idempotency_key", None)
    if (lease is not None and provenance.origin == "platform" and provenance.subtype == "inbox_event"
            and provenance.senders == ("verification",) and provenance.ref
            and value["sender"] == "verification" and key == f"verification:{provenance.ref}"):
        provenance = _VerificationClaim(
            provenance.origin, provenance.senders, provenance.subtype, provenance.ref, provenance.orig_subtype,
            mailbox_id=value["id"], claimed_at=lease, body=value["body"],
        )
    value["provenance"] = provenance
    return value


def pending(recipient: str, scope: str) -> list[dict]:
    """Return undelivered messages without changing their delivery state."""
    with db._conn() as connection:
        rows = connection.execute(
            """
            SELECT id, sender, body, origin, origin_detail, created_at, claimed_at
            FROM mailbox
            WHERE recipient = ? AND scope = ? AND delivered_at IS NULL
            ORDER BY id
            """,
            (recipient, scope),
        ).fetchall()
    return [_resource(row) for row in rows]


def pending_owner_scopes() -> set[str]:
    """Scopes with an undelivered owner or dashboard message, as shown in chat."""
    with db._conn() as connection:
        rows = connection.execute(
            """SELECT DISTINCT scope FROM mailbox
               WHERE delivered_at IS NULL
                 AND (origin='user' OR (origin='unknown' AND
                      json_extract(origin_detail, '$.subtype')='dashboard'))""",
        ).fetchall()
    return {str(row["scope"]) for row in rows if row["scope"]}


def cancel(message_id: int, recipient: str, scope: str) -> bool:
    """Cancel unclaimed after-turn input, never a current-turn recovery copy."""
    with db._conn() as connection:
        cursor = connection.execute(
            """UPDATE mailbox SET delivered_at = ?
               WHERE id = ? AND recipient = ? AND scope = ?
                 AND delivered_at IS NULL AND claimed_at IS NULL
                 AND COALESCE(json_extract(origin_detail, '$.subtype'), '')
                     NOT IN ('codex_steer_backup', 'codex_steer_backup_pending', 'acp_steer_backup_pending')
                 AND (origin = 'user' OR origin_detail LIKE '%\"subtype\":\"dashboard\"%')""",
            (time.time(), int(message_id), recipient, scope),
        )
        return cursor.rowcount == 1


def mark_delivered(ids: list[int]) -> None:
    """Mark exactly the supplied message identifiers as delivered."""
    if not ids:
        return
    placeholders = ", ".join("?" for _ in ids)
    with db._conn() as connection:
        connection.execute(
            f"UPDATE mailbox SET delivered_at = ? WHERE id IN ({placeholders})",
            (time.time(), *ids),
        )


def quarantine_claims(items: list[dict]) -> None:
    # One claim() transaction gives its whole batch the same lease. A verifier
    # rejected after a release/reclaim must not retire the new recipient's copy.
    lease = next((p.claimed_at for item in items
                  if isinstance(p := item["provenance"], _VerificationClaim)), None)
    quarantine([item["id"] for item in items], lease=lease)


def quarantine(ids: list[int], *, lease=None) -> None:
    """Retire policy-rejected rows so they never re-enter auto-claim loops."""
    if not ids:
        return
    placeholders = ", ".join("?" for _ in ids)
    with db._conn() as connection:
        connection.execute(
            f"UPDATE mailbox SET delivered_at = ?, claimed_at = NULL "
            f"WHERE id IN ({placeholders}) AND delivered_at IS NULL AND (? IS NULL OR claimed_at=?)",
            (time.time(), *ids, lease, lease),
        )


def mark_codex_steer_submitted(message_id: int) -> None:
    with db._conn() as connection:
        connection.execute(
            """UPDATE mailbox
               SET origin_detail=json_set(origin_detail, '$.subtype', 'codex_steer_backup')
               WHERE id=? AND delivered_at IS NULL
                 AND json_extract(origin_detail, '$.subtype')='codex_steer_backup_pending'""",
            (int(message_id),),
        )


def complete_codex_steers(recipient: str, scope: str, turn_id: str) -> int:
    with db._conn() as connection:
        cursor = connection.execute(
            """UPDATE mailbox SET delivered_at = ?
               WHERE recipient=? AND scope=? AND delivered_at IS NULL
                 AND json_extract(origin_detail, '$.subtype')='codex_steer_backup'
                 AND json_extract(origin_detail, '$.ref')=?""",
            (time.time(), recipient, scope, turn_id),
        )
        return cursor.rowcount


# Семантика доставки объявлена явно: AT-LEAST-ONCE.
# Выбор между «потерять» и «повторить» сделан в пользу повтора: агент, прочитавший
# сообщение дважды, теряет центы, а молча потерянное сообщение стоит работы (#158).
# Аренда ниже гасит не повтор после краха, а ОДНОВРЕМЕННЫЕ выдачи.
CLAIM_LEASE_SECONDS = 300.0


def claimable_count(recipient: str, scope: str) -> int:
    with db._conn() as connection:
        return connection.execute(
            """SELECT COUNT(*) FROM mailbox WHERE recipient=? AND scope=? AND delivered_at IS NULL
               AND (claimed_at IS NULL OR claimed_at < ?)""",
            (recipient, scope, time.time() - CLAIM_LEASE_SECONDS),
        ).fetchone()[0]


async def claim_async(recipient: str, scope: str, *, turn_end_only=False) -> list[dict]:
    """Cancellation cannot stop a worker already committing a lease. Return its rows."""
    cancelled = threading.Event()
    operation = claim_turn_end_holds if turn_end_only else claim

    def attempt():
        return [] if cancelled.is_set() else operation(recipient, scope)

    task = asyncio.create_task(db.run_write(attempt))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        rows = await task
        if rows:
            await db.run_write(release_claim, [row["id"] for row in rows])
        raise


def claim(recipient: str, scope: str, lease_seconds: float = CLAIM_LEASE_SECONDS) -> list[dict]:
    """Забрать невыданные строки в АРЕНДУ одной транзакцией.

    `pending()` остаётся чистым чтением (на нём стоит замороженный оракул), а забирает
    строки только эта функция. Два одновременных конца хода не отправят одно и то же:
    второй получит пустой список. Протухшая аренда (владелец умер) переоткрывается
    по истечении `lease_seconds`.
    """
    now = time.time()
    stale = now - lease_seconds
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """SELECT id, sender, body, origin, origin_detail, idempotency_key FROM mailbox
               WHERE recipient = ? AND scope = ? AND delivered_at IS NULL
                 AND (claimed_at IS NULL OR claimed_at < ?)
               ORDER BY id""",
            (recipient, scope, stale),
        ).fetchall()
        if not rows:
            return []
        resources = [_resource(row, lease=now) for row in rows]
        ids = [r[0] for r in rows]
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"""UPDATE mailbox SET claimed_at = ?
                WHERE id IN ({placeholders}) AND delivered_at IS NULL""",
            (now, *ids),
        )
        return resources


def release_claim(ids: list[int]) -> None:
    """Вернуть строки в ящик после неудачной выдачи — иначе они ждали бы протухания
    аренды впустую."""
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    with db._conn() as conn:
        conn.execute(
            f"UPDATE mailbox SET claimed_at = NULL WHERE id IN ({placeholders})",
            tuple(ids),
        )


# 02.11: агентский и фоновый вход, который ход оркестратора Codex берёт в конце.
# Копии получения (`direct_message_recovery`) тоже ждут следующего хода и выдаются вместе.
_TURN_END_HOLD_SQL = """recipient = ? AND scope = ? AND delivered_at IS NULL
    AND claimed_at IS NULL AND origin IN ('agent', 'background_task', 'platform')
    AND json_extract(origin_detail, '$.subtype')
        IN ('codex_turn_end_hold', 'direct_message_recovery')"""


def count_turn_end_holds(recipient: str, scope: str) -> int:
    with db._conn() as connection:
        return int(connection.execute(
            f"SELECT COUNT(*) FROM mailbox WHERE {_TURN_END_HOLD_SQL}",
            (recipient, scope),
        ).fetchone()[0])


def count_steerable_turn_end_holds(recipient: str, scope: str) -> int:
    """Count held rows eligible to flush into a running turn (excludes background_task)."""
    with db._conn() as connection:
        return int(connection.execute(
            f"SELECT COUNT(*) FROM mailbox WHERE {_TURN_END_HOLD_SQL} AND origin != 'background_task'",
            (recipient, scope),
        ).fetchone()[0])


def stale_turn_end_hold_recipients(older_than: float) -> list[tuple[str, str]]:
    """Recipients with a plain held row older than this: a turn cut without its end
    (CLI restart, service restart) leaves them for the recovery sweep."""
    with db._conn() as connection:
        rows = connection.execute(
            """SELECT DISTINCT recipient, scope FROM mailbox
               WHERE delivered_at IS NULL AND claimed_at IS NULL AND created_at <= ?
                 AND json_extract(origin_detail, '$.subtype')
                     IN ('codex_turn_end_hold', 'acp_steer_backup_pending')""",
            (time.time() - older_than,),
        ).fetchall()
    return [(row["recipient"], row["scope"]) for row in rows]


def claim_turn_end_holds(recipient: str, scope: str) -> list[dict]:
    """Claim only the held rows; steer backups of the running turn stay where they are."""
    now = time.time()
    with db._conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            f"""SELECT id, sender, body, origin, origin_detail FROM mailbox
                WHERE {_TURN_END_HOLD_SQL} ORDER BY id""",
            (recipient, scope),
        ).fetchall()
        if rows:
            ids = [row["id"] for row in rows]
            connection.execute(
                f"UPDATE mailbox SET claimed_at = ? WHERE id IN ({','.join('?' * len(ids))})",
                (now, *ids),
            )
        return [_resource(row) for row in rows]


def hold_as_codex_steer_backup(ids: list[int], turn_id: str) -> None:
    """Held rows steered into a turn become that turn's backups: done on its success,
    replayed after its failure (`complete_codex_steers` / the turn-end claim)."""
    if not ids:
        return
    with db._conn() as connection:
        connection.execute(
            f"""UPDATE mailbox
                SET origin_detail = json_set(json_set(origin_detail,
                        '$.subtype', 'codex_steer_backup'), '$.ref', ?),
                    claimed_at = NULL
                WHERE id IN ({','.join('?' * len(ids))}) AND delivered_at IS NULL""",
            (turn_id, *ids),
        )
