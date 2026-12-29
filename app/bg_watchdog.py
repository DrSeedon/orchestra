"""Reconcile missing background observers and stranded waits without replaying work."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from app import db
from app.session_state import AgentStatus
from app.tasks import spawn_supervised

logger = logging.getLogger(__name__)
_INTERVAL = 60
_DEADLINE_GRACE = timedelta(minutes=2)
REMINDER = "cron"

# Probe the queues only for waits with no result-bearing job. The same predicate
# guards the write so a delivery arriving between observation and repair wins.
_ORPHANS = f"""
    SELECT s.id, s.total_turns, j.id AS job_id, j.type, j.status
    FROM sessions s
    LEFT JOIN bg_jobs j ON j.rowid = (
        SELECT max(b.rowid) FROM bg_jobs b WHERE b.target_session_id=s.id AND b.type != ?
    )
    WHERE (s.status='waiting' OR (s.status='idle' AND s.id IN (SELECT value FROM json_each(?))))
    AND NOT EXISTS (SELECT 1 FROM bg_jobs b WHERE b.target_session_id=s.id
                    AND b.status IN ('active','triggering') AND b.type != ?)
    AND NOT EXISTS (SELECT 1 FROM mailbox WHERE recipient=s.name AND scope=s.scope
                    AND delivered_at IS NULL)
    AND NOT EXISTS (SELECT 1 FROM message_deliveries WHERE target_session_id=s.id
                    AND state IN ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA','WAITING_NEXT_TURN'))
    AND NOT EXISTS (SELECT 1 FROM initial_deliveries WHERE session_id=s.id
                    AND state IN ('QUEUED','PREPARING','DISPATCHING','WAITING_QUOTA'))
    AND NOT EXISTS (SELECT 1 FROM restart_inbox WHERE session_id=s.id
                    AND delivered_at IS NULL AND failed_at IS NULL)
    AND NOT EXISTS (SELECT 1 FROM runtime_attachments WHERE session_id=s.id
                    AND phase NOT IN ({','.join('?' for _ in db._INACTIVE_ATTACHMENT_PHASES)}))
"""


def _params(before_restart=()):
    return REMINDER, json.dumps(list(before_restart)), REMINDER, *db._INACTIVE_ATTACHMENT_PHASES


_RUNS = """
    SELECT id, target_session_id, status, expires_at, triggered_at
    FROM bg_jobs WHERE type='run' AND status IN ('active','triggering')
"""


def _snapshot():
    with db._conn() as c:
        runs = [tuple(row) for row in c.execute(_RUNS)]
        waits = [tuple(row) for row in c.execute(_ORPHANS, _params())]
    return runs, waits


def _notice(c, sid, job_id, text, *, event_kind="bg-watch"):
    event = f"rt:{event_kind}:{job_id}" if job_id else ""
    if event and c.execute(
        "SELECT 1 FROM logs WHERE session_id=? AND event_id=? "
        "AND event_id <> '' AND event_id LIKE 'rt:%'", (sid, event),
    ).fetchone():
        return
    db.add_log(sid, datetime.now(timezone.utc), "error", text, event, _connection=c)
    return text


def _job_notice(job_id, reason):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """SELECT s.id FROM bg_jobs j JOIN sessions s ON s.id=j.target_session_id
               WHERE j.id=? AND j.status!='cancelled' AND s.status NOT IN ('closed','archived')""",
            (job_id,),
        ).fetchone()
        if row:
            return _notice(c, row["id"], job_id, f"Background job {job_id}: {reason}")


async def report_job(job_id, reason):
    try:
        text = await db.run_write(_job_notice, job_id, reason)
        if text:
            logger.error("%s", text)
    except Exception as exc:
        logger.error("bg_job %s: %s (chat write failed: %s)", job_id, reason, type(exc).__name__)


def _wait_notice(c, wait):
    sid, _, jid, kind, status = wait
    if status == "cancelled" or (kind == "cron_command" and status == "expired"):
        return
    reason = "No active background job or queued wake remains. The session stopped waiting."
    if kind == "run" and status in ("expired", "failed"):
        outcome = "timed out" if status == "expired" else "failed"
        reason = f"Background job {jid} {outcome}. No wake is pending. The session stopped waiting."
    return _notice(c, sid, jid, reason)


def _release(wait):
    sid = wait[0]
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(_ORPHANS + " AND s.id=?", (*_params(), sid)).fetchone()
        if not row or tuple(row) != wait:
            return False, None
        c.execute("UPDATE sessions SET status='idle', progress_pct=0, progress_status='' WHERE id=?", (sid,))
        return True, _wait_notice(c, wait)


def begin_dispatch(job_id, output):
    """Preserve the result and ambiguity boundary before a non-idempotent send."""
    with db._conn() as c:
        c.execute(
            """UPDATE bg_jobs SET config=json_set(config,'$._wake_started',1), last_output=?
               WHERE id=? AND type='run' AND status='triggering'""", (output[-3000:], job_id),
        )


def _delivery_evidence(c, jid, sid):
    receipt = c.execute(
        """SELECT state FROM message_deliveries WHERE target_session_id=?
           AND origin='background_task' AND json_valid(origin_detail)
           AND json_extract(origin_detail,'$.ref')=? LIMIT 1""", (sid, jid),
    ).fetchone()
    queued = c.execute(
        """SELECT 1 FROM mailbox m JOIN sessions s ON s.name=m.recipient AND s.scope=m.scope
           WHERE s.id=? AND m.delivered_at IS NULL AND m.origin='background_task'
           AND json_valid(m.origin_detail) AND json_extract(m.origin_detail,'$.ref')=?""", (sid, jid),
    ).fetchone()
    accepted = bool(queued or (receipt and receipt[0] in {
        "QUEUED", "PREPARING", "DISPATCHING", "WAITING_QUOTA", "WAITING_NEXT_TURN", "SUBMITTED",
    }))
    return accepted, receipt


def _resolve_claim(c, jid, sid, started):
    # A parked delivery already has an owner. A chat row alone is ambiguous:
    # it can be committed before the provider accepts the turn.
    accepted, receipt = _delivery_evidence(c, jid, sid)
    if accepted:
        c.execute("UPDATE bg_jobs SET status='triggered' WHERE id=? AND status='triggering'", (jid,))
        return
    # Both session IDs are TEXT. Unary + keeps the identity check but lets
    # SQLite seek the event ID instead of walking the session's entire history.
    if not started and not receipt and not c.execute(
        """SELECT 1 FROM logs WHERE +session_id=:sid AND event_id<>'' AND event_id=:event
           AND event_id BETWEEN :event AND :event AND type='user_message'""",
        {"sid": sid, "event": f"bgjob:v1:{jid}:completed"},
    ).fetchone():
        return
    text = f"Background job {jid} completed. Delivery is uncertain. The result was not sent again."
    c.execute("UPDATE bg_jobs SET status='failed', error=? WHERE id=? AND status='triggering'", (text, jid))
    if c.execute("SELECT 1 FROM sessions WHERE id=? AND status NOT IN ('closed','archived')", (sid,)).fetchone():
        return _notice(c, sid, jid, text)
    return text


def recover_notifications(before_restart, job_id=None):
    """Resolve evidenced dispatches before startup resets never-sent claims."""
    notices = []
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if before_restart:
            for wait in c.execute(_ORPHANS, _params(before_restart)):
                if wait[0] in before_restart and wait[4] != "triggered":
                    notices.append(_wait_notice(c, wait))
        sql = """SELECT id, target_session_id, json_extract(config,'$._wake_started')
                 FROM bg_jobs WHERE type='run' AND status='triggering'"""
        if job_id is None:
            claims = c.execute(sql).fetchall()
        else:
            claims = c.execute(sql + " AND id=?", (job_id,)).fetchall()
        for row in claims:
            notices.append(_resolve_claim(c, *row))
    for text in notices:
        if text:
            logger.error("%s", text)


def _deadline(run):
    # A claimed result is no longer executing. Its delivery can be stranded
    # hours before the command deadline. Legacy claims may lack a timestamp.
    _, _, status, expires_at, triggered_at = run
    stamps = (triggered_at, expires_at) if status == "triggering" else (expires_at,)
    for stamp in stamps:
        try:
            value = datetime.fromisoformat(stamp)
        except (ValueError, TypeError):
            continue
        if value.tzinfo is not None:
            return value


def _overdue_notice(run):
    jid, sid, status, *_ = run
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(_RUNS + " AND id=?", (jid,)).fetchone()
        if (not row or tuple(row) != run or _deadline(run) > datetime.now(timezone.utc) - _DEADLINE_GRACE
                or _delivery_evidence(c, jid, sid)[0]):
            return
        if not c.execute("SELECT 1 FROM sessions WHERE id=? AND status NOT IN ('closed','archived')",
                         (sid,)).fetchone():
            return
        reason = ("Result delivery has no active watcher and remains unconfirmed."
                  if status == "triggering" else
                  "The run deadline passed without a final result. The command may still be running.")
        # Empty string means an earlier sweep (possibly before restart) warned.
        return _notice(c, sid, jid, f"Background job {jid}: {reason}", event_kind="bg-overdue") or ""


def _pending(session):
    return session is not None and (
        getattr(session, "_pending_messages", None)
        or getattr(session, "_compacting", False)
        or getattr(session, "_restart_cut_pending", False)
        or (getattr(session, "_lifecycle_lock", None) and session._lifecycle_lock.locked())
    )


def _busy(session):
    return session is not None and (
        session.status != AgentStatus.WAITING
        or _pending(session)
        or getattr(getattr(session, "_backend", None), "active_turn_id", None)
    )


class BackgroundWatchdog:
    """One loop per web writer. Silence, output and elapsed run time are never evidence."""

    def __init__(self, jobs):
        self.jobs = jobs
        self.task = None
        self._previous = set()

    def start(self):
        if self.task is None or self.task.done():
            self._previous.clear()
            self.task = spawn_supervised(self._loop(), "background job watchdog")

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _loop(self):
        while not self.jobs._shutting_down:
            await asyncio.sleep(_INTERVAL)
            try:
                await self.check()
            except Exception as exc:
                logger.warning("Background watchdog check failed: %s", type(exc).__name__)

    async def check(self):
        jobs = self.jobs
        runs, waits = await asyncio.to_thread(_snapshot)
        previous, self._previous = self._previous, set()
        manager = jobs._session_manager
        now = datetime.now(timezone.utc)
        for run in runs:
            if jobs._shutting_down:
                return
            jid, sid, status, *_ = run
            owned = jobs._run_owned(jid)
            # A slow send is owned independently of the original run timeout.
            if status == "triggering" and (owned or _pending(manager.sessions.get(sid))):
                continue
            deadline = _deadline(run)
            overdue = deadline is not None and deadline <= now - _DEADLINE_GRACE
            if owned and not overdue:
                continue
            key = (run, owned, overdue)
            self._previous.add(key)
            if key not in previous:
                continue
            try:
                if status == "triggering":
                    await db.run_write(recover_notifications, (), jid)
                elif not owned and (deadline is None or deadline > now):
                    await jobs._recover_missing_run(jid)
                warned = ("warned", jid)
                if warned in previous:
                    self._previous.add(warned)
                elif overdue and not jobs._shutting_down and jobs._run_owned(jid) == owned:
                    notice = await db.run_write(_overdue_notice, run)
                    if notice is not None:
                        self._previous.add(warned)
                    if notice:
                        logger.error("%s", notice)
            except Exception as exc:
                logger.warning("bg_job %s: watchdog recovery failed (%s)", jid, type(exc).__name__)
        for wait in waits:
            if jobs._shutting_down:
                return
            sid, _, jid, *_ = wait
            session = manager.sessions.get(sid)
            if _busy(session) or jobs._run_owned(jid):
                continue
            key = (*wait, id(session), getattr(session, "_turn_gen", None))
            self._previous.add(key)
            if key not in previous:
                continue
            released, notice = await db.run_write(_release, wait)
            if notice:
                logger.error("session %s: %s", sid, notice)
            if (released and session is not None and manager.sessions.get(sid) is session
                    and not _busy(session) and getattr(session, "_turn_gen", None) == key[-1]):
                session.status = AgentStatus.IDLE
                session.progress_pct = 0
                session.progress_status = ""
                session._persist()
                if not getattr(session, "_hibernated", False):
                    session._hibernate.schedule()
