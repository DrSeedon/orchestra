"""One read-only batch per active dashboard demand, with no scheduler or retry queue."""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
import time
from dataclasses import dataclass

from app import auth, db, tg_read_registry as registry, tg_read_sync as sync
from app.prompting import is_orchestrator_role

log = logging.getLogger(__name__)
_INTERVAL = 60.0
_MAX_STDOUT = 256 * 1024
_task: asyncio.Task | None = None
_next_poll = 0.0


@dataclass(frozen=True)
class Target:
    name: str
    scope: str
    dest: tuple[str, int, int]
    latest: int

    def current(self):
        from app.deps import manager

        sid, chat, topic = self.dest
        if (not registry.poll_enabled() or registry.primary_topic(self.name) != (chat, topic)
                or (db.DB_PATH, chat, topic) in registry._uncertain_topics):
            return False
        for session in tuple(manager.sessions.values()):
            if session.id == sid or session.name == self.name:
                if ((session.id, session.name, session.scope) != (sid, self.name, self.scope)
                        or session.status == "archived"):
                    return False
        return True

    def bound(self, c):
        rows = c.execute("""SELECT id,scope,role FROM sessions
                            WHERE name=? AND status!='archived' LIMIT 2""", (self.name,)).fetchall()
        return (len(rows) == 1 and rows[0]["id"] == self.dest[0] and rows[0]["scope"] == self.scope
                and is_orchestrator_role(rows[0]["role"]) and self.current())


def dashboard_state(request, sessions, replies):
    """Run on the list endpoint's DB thread. Direct calls never create demand."""
    cursors, pending = {}, []
    if not registry.poll_enabled() or not auth.is_auth_enabled() or not auth.is_owner_mode():
        return cursors, pending
    try:
        visible = (request is not None and request.headers.get("x-dashboard-active") == "1"
                   and "authorization" not in request.headers
                   and auth.validate_session(request.cookies.get("session", "")))
        with db._conn() as c:
            for row in sessions:
                sid = row["id"]
                latest = replies.get(sid)
                topic = registry.primary_topic(row["name"])
                if not latest or not topic or not row.get("scope"):
                    continue
                target = Target(row["name"], row["scope"], (sid, *topic), latest)
                if not target.bound(c):
                    continue
                cursor = _cursor(c, target)
                cursors[sid] = cursor
                if visible and cursor < latest and _registered(c, target, cursor):
                    pending.append(target)
    except Exception:
        log.warning("Could not check dashboard inbox evidence")
        return {}, []
    return cursors, pending


def _cursor(c, target):
    row = c.execute("""SELECT tg_read_log_id FROM tg_read_inbox
                       WHERE session_id=? AND chat_id=? AND topic_id=?""", target.dest).fetchone()
    return row[0] if row else 0


def _unbound(c, target):
    return c.execute("""SELECT 1 FROM tg_read_deliveries WHERE chat_id=? AND topic_id=?
                        AND ack_id=0 LIMIT 1""", target.dest[1:]).fetchone() is not None


def _registered(c, target, cursor):
    # Limit the index walk before looking up journal types. A notice alone,
    # an unbound send or a pending first send is no reason to poll.
    if _unbound(c, target):
        return False
    return c.execute("""SELECT 1 FROM (
                            SELECT session_id,log_id FROM tg_read_deliveries
                            WHERE session_id=? AND chat_id=? AND topic_id=?
                            AND ack_id>? AND ack_id<=? AND log_id=ack_id
                            AND source='log:'||log_id AND complete=1 AND first_msg_id>0
                            ORDER BY ack_id DESC LIMIT ?
                        ) d JOIN logs l ON l.id=d.log_id AND l.session_id=d.session_id
                        WHERE l.type='text' LIMIT 1""",
                     (*target.dest, cursor, target.latest, registry._MAX_WINDOW)).fetchone() is not None


def _reserve(targets):
    """Persist the global rate limit before spawning, including on helper failure."""
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        now = time.time()
        clock = c.execute("SELECT next_at FROM tg_read_poll_clock WHERE singleton=1").fetchone()
        if (clock and clock[0] > now) or registry.global_retry_not_before(c) > now:
            return []
        batch = []
        for target in targets:
            if not target.bound(c):
                continue
            cursor = _cursor(c, target)
            if cursor < target.latest and _registered(c, target, cursor):
                batch.append(target)
        if batch:
            c.execute("INSERT OR REPLACE INTO tg_read_poll_clock VALUES(1,?)", (time.time() + _INTERVAL,))
        return batch


def _validated(result, ids):
    if not result or set(result) != {"ok", "topics"}:
        return None
    topics = result["topics"]
    if not isinstance(topics, dict) or set(topics) != {str(i) for i in ids}:
        return None
    for item in topics.values():
        if not isinstance(item, dict) or set(item) != {"read_inbox_max_id", "top_message", "unread_count"}:
            return None
        if any(type(n) is not int or not 0 <= n <= registry._MAX_ID for n in item.values()):
            return None
        if item["read_inbox_max_id"] + item["unread_count"] > item["top_message"]:
            return None
    return topics


def _prefix(c, target, checked, watermark):
    """Intersect bounded journal and logical delivery pages, stopping before a split group."""
    sid = target.dest[0]
    if _unbound(c, target):
        return checked, 0
    logs = c.execute("""SELECT id,type,CASE WHEN type='text' THEN origin END AS origin,
                        CASE WHEN type='text' AND origin NOT IN ('unknown','user')
                             THEN origin_detail END AS origin_detail
                        FROM logs WHERE session_id=? AND id>? AND id<=?
                        ORDER BY id LIMIT ?""", (sid, checked, target.latest, registry._MAX_WINDOW)).fetchall()
    if not logs:
        return checked, 0
    through = logs[-1]["id"]
    rows = c.execute("""SELECT ack_id,log_id,source,complete,first_msg_id,last_msg_id,attempt_state
                        FROM tg_read_deliveries WHERE session_id=? AND chat_id=? AND topic_id=?
                        AND ack_id>? AND ack_id<=? ORDER BY ack_id LIMIT ?""",
                     (*target.dest, checked, through, registry._MAX_WINDOW + 1)).fetchall()
    if len(rows) > registry._MAX_WINDOW:
        through = rows.pop()["ack_id"] - 1
    confirmed = set()
    interrupted = set()
    for row in rows:
        ack = row["ack_id"]
        # last_msg_id is maintained as MAX over every part, including old generations.
        direct = row["source"] == f"log:{row['log_id']}"
        if (direct and row["attempt_state"] == "interrupted"
                and row["last_msg_id"] <= watermark):
            # Retired parts still gate the physical prefix. Even a known
            # partial answer cannot itself establish a dashboard cursor.
            if row["log_id"] == ack:
                interrupted.add(ack)
            continue
        if (not row["complete"] or row["last_msg_id"] > watermark
                or not (direct or row["source"].startswith(("file:", "artifact:")))):
            through = min(through, ack - 1)
            break
        if direct and row["log_id"] == ack and 0 < row["first_msg_id"] <= row["last_msg_id"]:
            confirmed.add(ack)
    cursor = 0
    stream_through = None
    for row in logs:
        if row["id"] > through:
            break
        if row["type"] == "text":
            if row["id"] in interrupted:
                continue
            if registry.internal_text(row):
                # The primary stream folds internal chatter into progress. It
                # proves no read and cannot excuse any earlier delivery barrier.
                if stream_through is None:
                    stream = c.execute("""SELECT through_id FROM tg_read_streams
                                          WHERE session_id=? AND chat_id=? AND topic_id=?""", target.dest).fetchone()
                    stream_through = stream[0] if stream and not registry._acp_cursor(c, target.dest) else 0
                if row["id"] <= stream_through:
                    continue
                through = row["id"] - 1
                break
            if row["id"] not in confirmed:
                through = row["id"] - 1
                break
            cursor = row["id"]
    return through, cursor


def _apply(batch, topics):
    # Re-read delivery groups and bindings after the helper. Never credit an
    # answer newer than this dashboard request, even if it arrived meanwhile.
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        for target in batch:
            if not target.bound(c):
                continue
            item = topics[str(target.dest[2])]
            watermark, top = item["read_inbox_max_id"], item["top_message"]
            registry.start_inbox(c, target.dest, target.latest)
            state = c.execute("""SELECT * FROM tg_read_inbox
                                 WHERE session_id=? AND chat_id=? AND topic_id=?""", target.dest).fetchone()
            if watermark < state["read_inbox_max_id"] or top < state["top_message"]:
                continue
            checked, cursor = _prefix(c, target, state["checked_id"], watermark)
            c.execute("""UPDATE tg_read_inbox SET checked_id=?,tg_read_log_id=MAX(tg_read_log_id,?),
                         read_inbox_max_id=?,top_message=?
                         WHERE session_id=? AND chat_id=? AND topic_id=?""",
                      (checked, cursor, watermark, top, *target.dest))


def request_poll(targets):
    global _task
    loop = asyncio.get_running_loop()
    if not targets or (_task and not _task.done()) or loop.time() < _next_poll or sync.poll_busy():
        return
    _task = loop.create_task(_poll(targets), name="tg-read-poll")


async def _poll(targets):
    global _next_poll
    try:
        async with sync.poll_slot() as available:
            if not available:
                return
            argv = shlex.split(os.environ.get("ORCHESTRA_TG_READ_POLL_CMD", ""))
            if not argv:
                return
            reserved = await asyncio.to_thread(_reserve, targets)
            batch = [t for t in reserved if t.current()]
            if not batch or len({t.dest[1] for t in batch}) != 1:
                return
            chat = batch[0].dest[1]
            ids = sorted(t.dest[2] for t in batch)
            _next_poll = asyncio.get_running_loop().time() + _INTERVAL
            result, wait = await sync.run_helper(argv, dict(chat_id=chat, topic_ids=ids), _MAX_STDOUT)
            if wait:
                await sync.record_flood((chat, ids[0]), wait)
                return
            topics = _validated(result, ids)
            if topics is not None:
                await db.run_write(_apply, batch, topics)
    except Exception:
        log.warning("Dashboard inbox poll failed")


async def shutdown():
    global _task, _next_poll
    if _task and not _task.done():
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
    _task = None
    _next_poll = 0.0
