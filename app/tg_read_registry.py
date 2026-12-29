"""Local delivery evidence for dashboard and Telegram reads. Never performs a Telegram request."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import uuid
from dataclasses import dataclass

from app import db

logger = logging.getLogger(__name__)
_MAX_WINDOW = 4096
_MAX_ID = 2**31 - 1
# If even the pending insert failed, keep the stream checkpoint behind the
# missed row for recovery and inhibit reads until the next process start.
_uncertain_topics = set()
_reported_stops = set()
# Replays increment generation within one process too. Only the managed bridge
# startup (under the service writer lock) can retire an earlier process.
_EPOCH = uuid.uuid4().hex
_started = set()
_startup_streams = set()


def _positive(value):
    return type(value) is int and 0 < value <= _MAX_ID


def poll_enabled() -> bool:
    return bool(os.getenv("ORCHESTRA_TG_READ_POLL_CMD", "").strip())


def configured() -> bool:
    return poll_enabled() or bool(os.getenv("ORCHESTRA_TG_READ_SYNC_CMD", "").strip())


def eligible_topic(chat_id: int, topic_id: int) -> bool:
    if not configured():
        return False
    if type(chat_id) is not int or not -(2**52) < chat_id < 0:
        return False
    if not _positive(topic_id) or topic_id <= 1:
        return False
    allow = os.getenv("ORCHESTRA_TG_READ_SYNC_TOPICS", "").strip()
    if not allow:
        return True
    values = [item.strip() for item in allow.split(",")]
    if not all(re.fullmatch(r"[0-9]{1,10}", v) and 1 < int(v) <= _MAX_ID for v in values):
        return False
    return topic_id in {int(v) for v in values}


def primary_topic(name: str) -> tuple[int, int] | None:
    # Never load the bridge, its configuration or a bot just to check eligibility.
    config = getattr(sys.modules.get("app.tg_bridge"), "config", None)
    if not configured() or not isinstance(name, str) or not name or not isinstance(config, dict):
        return None
    chat = config.get("group_id")
    topics, mirrors = config.get("topics", {}), config.get("mirrors", {})
    if not isinstance(topics, dict) or not isinstance(mirrors, dict):
        return None
    topic = topics.get(name)
    if not eligible_topic(chat, topic) or list(topics.values()).count(topic) != 1:
        return None
    if any(isinstance(m, dict) and (m.get("chat_id"), m.get("topic_id")) == (chat, topic)
           for m in list(mirrors.values())):
        return None
    return chat, topic


def _acp_cursor(c, dest):
    # A released lease can still have unknown sends. Even zero parts do not
    # prove a dropped delivery on this separate resumable stream.
    return (c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='acp_tg_cursor'").fetchone()
            and c.execute("SELECT 1 FROM acp_tg_cursor WHERE destination=?",
                          (":".join(map(str, dest)),)).fetchone())


def _primary_streams(c):
    for row in c.execute("""SELECT r.session_id,r.chat_id,r.topic_id,s.name FROM tg_read_streams r
                            JOIN sessions s ON s.id=r.session_id AND s.status!='archived'
                            WHERE NOT EXISTS (SELECT 1 FROM sessions other WHERE other.name=s.name
                              AND other.id<>s.id AND other.status!='archived')"""):
        dest = tuple(row[:3])
        if primary_topic(row["name"]) != dest[1:]:
            continue
        if not _acp_cursor(c, dest):
            yield dest


def _attention_reference(c, row):
    """Require the same explicit call or durable notification as stream_logs."""
    bridge = sys.modules.get("app.tg_bridge")
    if not bridge or row["ack_type"] not in ("tool", "tool_update", "tool_result"):
        return False
    log = c.execute("""SELECT tool_name,tool_is_error,content FROM logs WHERE id=? AND session_id=?""",
                    (row["ack_id"], row["session_id"])).fetchone()
    if log["tool_is_error"]:
        return False
    if row["ack_type"] == "tool_result":
        if log["tool_name"] != bridge.TG_NOTIFY_TOOL:
            return False
        receipt = bridge._attention_from_tool_result(log["content"])
        return bool(receipt and c.execute("""SELECT 1 FROM attention_events
                                             WHERE id=? AND source_session_id=?""",
                                          (receipt["event_id"], row["session_id"])).fetchone())
    from app.acp_tg_delivery import parts

    tool, _ = bridge._unwrap_orchestra_tool_call(*parts(dict(log)))
    return tool == bridge.TG_NOTIFY_TOOL


def _terminal_reference(c, row, direct):
    """Verify stream_logs' fallback when the turn produced no answer."""
    sid, ack, end = row["session_id"], row["ack_id"], row["log_id"]
    if not direct and not (ack == row["attention_id"] and ack < end and _attention_reference(c, row)):
        return False

    # A previous answer would own the anchor. Bound the backward walk and
    # fail closed if the turn boundary or the referenced action is uncertain.
    found = direct
    update = row["ack_type"] == "tool_update"
    open_action = False
    previous = c.execute("""SELECT id,type,
                             CASE WHEN type IN ('tool','tool_result') THEN tool_use_id END AS tool_use_id,
                             CASE WHEN type='status' THEN instr(content,'turn ended') END AS ended
                             FROM logs WHERE session_id=? AND id<? ORDER BY id DESC LIMIT ?""",
                          (sid, end, _MAX_WINDOW + 1))
    for index, event in enumerate(previous):
        if index == _MAX_WINDOW:
            return False
        if event["type"] == "text":
            text = c.execute("SELECT origin,origin_detail FROM logs WHERE id=?", (event["id"],)).fetchone()
            if not internal_text(text):
                return False
        if event["ended"]:
            break
        if event["id"] == ack:
            found = True
        elif update and found and not open_action:
            if event["type"] == "tool_result" and event["tool_use_id"] in (None, "", row["tool_use_id"]):
                return False
            if event["type"] == "tool" and event["tool_use_id"] == row["tool_use_id"]:
                open_action = True
    return found and (not update or bool(row["tool_use_id"] and open_action))


def _outgoing_reference(c, row):
    """Only retire the first complete delegation snapshot of an orchestrator."""
    bridge = sys.modules.get("app.tg_bridge")
    if not bridge:
        return False
    log = c.execute("""SELECT l.* FROM logs l JOIN sessions s ON s.id=l.session_id
                       WHERE l.session_id=? AND l.id=? AND s.role IN ('orchestrator','sub-orchestrator')""",
                    (row["session_id"], row["log_id"])).fetchone()
    if not log:
        return False
    try:
        log = db._decode_log_provenance(dict(log))
        action = (bridge._ToolAction(log["id"]) if log["type"] == "tool"
                  else bridge._prior_tool(c, row["session_id"], log))
        return bool(action and not action.primary_sent and action.update(log))
    except (ValueError, TypeError):
        return False


def _retirable(c, row):
    direct = row["ack_id"] == row["log_id"] and row["attention_id"] == 0
    if row["type"] in ("text", "user_message"):
        return direct
    if row["turn_end"] and row["ack_id"] < row["log_id"] and row["ack_type"] == "text":
        return True

    # Legacy rows lack the failure metadata needed for non-answer sends.
    if (row["attempt_state"] != "open" or not isinstance(row["owner_epoch"], str)
            or not re.fullmatch("[0-9a-f]{32}", row["owner_epoch"])
            or 0 < row["first_msg_id"] <= row["before_msg_id"]):
        return False
    kinds = {part[0] for part in c.execute("SELECT kind FROM tg_read_parts WHERE delivery_id=?", (row["id"],))}
    if row["type"] in ("tool", "tool_update"):
        return direct and kinds <= {"text", "split"} and _outgoing_reference(c, row)
    if row["error_send"]:
        return direct and kinds <= {"text", "split", "teaser", "document"}
    if not row["terminal"]:
        return False
    allowed = {"anchor"} if direct else {"anchor", "notify"}
    return kinds <= allowed and _terminal_reference(c, row, direct)


def reconcile_startup():
    """Run after primary bindings load, before any bridge stream starts."""
    key = (db.DB_PATH, _EPOCH)
    if not configured() or key in _started:
        return
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        streams = set(_primary_streams(c))
        for dest in streams:
            candidates = c.execute("""
                         SELECT d.*,l.type,a.type AS ack_type,a.tool_use_id,
                           CASE WHEN l.type='status' THEN instr(l.content,'turn ended') END AS turn_end,
                           CASE WHEN l.type='status' THEN
                             l.content='turn ended' OR l.content GLOB 'turn ended (*' END AS terminal,
                           CASE WHEN l.type='error' THEN l.content NOT LIKE 'compact attempt %' END AS error_send
                         FROM tg_read_deliveries d
                         JOIN logs l ON l.id=d.log_id AND l.session_id=d.session_id
                         LEFT JOIN logs a ON a.id=d.ack_id AND a.session_id=d.session_id
                         WHERE d.session_id=? AND chat_id=? AND topic_id=? AND complete=0
                         AND covered=0 AND ack_id>0 AND source='log:'||log_id AND generation>0
                         AND ((attempt_state='legacy' AND owner_epoch='') OR
                              (attempt_state='open' AND owner_epoch<>'' AND owner_epoch<>?))
                         AND before_msg_id BETWEEN 0 AND ?
                         AND ((first_msg_id=0 AND last_msg_id=0) OR
                              (first_msg_id>0 AND last_msg_id BETWEEN first_msg_id AND ?))
                         AND first_msg_id=COALESCE((SELECT MIN(message_id) FROM tg_read_parts
                                                    WHERE delivery_id=d.id),0)
                         AND last_msg_id=COALESCE((SELECT MAX(message_id) FROM tg_read_parts
                                                   WHERE delivery_id=d.id),0)
                         AND NOT EXISTS (SELECT 1 FROM tg_read_parts WHERE delivery_id=d.id
                             AND (message_id<=0 OR kind NOT IN
                                  ('text','split','teaser','document','media','preview','anchor','notify')))""",
                         (*dest, _EPOCH, _MAX_ID, _MAX_ID))
            retired = [(row["id"],) for row in candidates if _retirable(c, row)]
            c.executemany("UPDATE tg_read_deliveries SET attempt_state='interrupted' WHERE id=?", retired)
    _startup_streams.update((*key, *dest) for dest in streams)
    _started.add(key)


def read_state(chat_id: int, topic_id: int) -> tuple[int, float]:
    with db._conn() as c:
        row = c.execute("SELECT last_marked_msg_id,retry_not_before FROM tg_read_state "
                        "WHERE chat_id=? AND topic_id=?", (chat_id, topic_id)).fetchone()
        return (row[0], row[1]) if row else (0, 0.0)


def global_retry_not_before(conn=None) -> float:
    if conn is None:
        with db._conn() as c:
            return global_retry_not_before(c)
    return conn.execute("SELECT COALESCE(MAX(retry_not_before),0.0) FROM tg_read_state").fetchone()[0]


def save_state(chat_id: int, topic_id: int, *, marked_id: int = 0,
               retry_not_before: float = 0.0) -> None:
    with db._conn() as c:
        c.execute("""INSERT INTO tg_read_state VALUES (?,?,?,?)
                     ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                     last_marked_msg_id=MAX(last_marked_msg_id,excluded.last_marked_msg_id),
                     retry_not_before=MAX(retry_not_before,excluded.retry_not_before)""",
                  (chat_id, topic_id, max(0, marked_id), max(0.0, retry_not_before)))
        if marked_id > 0:
            c.execute("""UPDATE tg_read_deliveries SET covered=1
                         WHERE chat_id=? AND topic_id=? AND covered=0
                         AND (complete=1 OR (attempt_state='interrupted' AND first_msg_id>0))
                         AND last_msg_id<=?""", (chat_id, topic_id, marked_id))


def safe_read_max_id(session_id: str, chat_id: int, topic_id: int, up_to_log_id: int) -> int:
    """Greatest whole log prefix also forming a whole Telegram message prefix."""
    if not eligible_topic(chat_id, topic_id) or not session_id or up_to_log_id <= 0:
        return 0
    dest = (chat_id, topic_id)
    if (db.DB_PATH, *dest) in _uncertain_topics:
        return 0
    with db._conn() as c:
        c.execute("BEGIN")
        session = c.execute("SELECT name FROM sessions WHERE id=? AND status!='archived'", (session_id,)).fetchone()
        if not session or primary_topic(session[0]) != dest:
            return 0
        state = c.execute("SELECT last_marked_msg_id FROM tg_read_state "
                          "WHERE chat_id=? AND topic_id=?", dest).fetchone()
        marked = state[0] if state else 0
        # Page the open set independently in both orders. Bound a read by
        # the very first omitted physical ID and logical group. Crossing
        # either cut would require proof outside this page.
        rows = c.execute("""SELECT * FROM tg_read_deliveries
                            WHERE chat_id=? AND topic_id=? AND covered=0 AND first_msg_id>0
                            ORDER BY first_msg_id LIMIT ?""", (*dest, _MAX_WINDOW + 1)).fetchall()
        logical = c.execute("""SELECT id,ack_id FROM tg_read_deliveries
                               WHERE session_id=? AND chat_id=? AND topic_id=?
                               AND covered=0 AND ack_id>0
                               AND (attempt_state!='interrupted' OR first_msg_id>0)
                               ORDER BY ack_id LIMIT ?""",
                            (session_id, *dest, _MAX_WINDOW + 1)).fetchall()
        # Even a pending send with no known ID limits us to messages
        # observed before it began, in any session sharing this topic.
        ceiling = c.execute("""SELECT COALESCE(MIN(before_msg_id),?) FROM tg_read_deliveries
                               WHERE chat_id=? AND topic_id=? AND complete=0
                               AND (attempt_state!='interrupted' OR session_id<>? OR ack_id>?)""",
                            (_MAX_ID, *dest, session_id, up_to_log_id)).fetchone()[0]
    if len(rows) > _MAX_WINDOW:
        ceiling = min(ceiling, rows.pop()["first_msg_id"] - 1)
    if len(logical) > _MAX_WINDOW:
        up_to_log_id = min(up_to_log_id, logical.pop()["ack_id"] - 1)
    # Both kinds have a fixed physical range. Only complete deliveries can
    # separately prove an answer was received in the opposite direction.
    settled = {row["id"] for row in rows if row["complete"] or row["attempt_state"] == "interrupted"}
    for row in logical:
        if row["id"] not in settled:
            up_to_log_id = min(up_to_log_id, row["ack_id"] - 1)
            break

    groups = {}
    for row in rows:
        first, last = row["first_msg_id"], row["last_msg_id"]
        ack = row["ack_id"]
        if row["session_id"] != session_id or not ack or row["id"] not in settled:
            if first:
                ceiling = min(ceiling, first - 1)
                if (not ack or row["session_id"] != session_id) and dest not in _reported_stops:
                    _reported_stops.add(dest)
                    logger.warning("Read synchronization limited by unbound or foreign primary delivery")
            continue
        low, high = groups.get(ack, (first, last))
        groups[ack] = min(first, low), max(last, high)

    # Work backwards to include the minimum ID of *every* excluded group.
    # A cut through a group invalidates even a smaller candidate inside it.
    prefix = []
    high = 0
    for ack, (first, last) in sorted(groups.items()):
        high = max(high, last)
        prefix.append((ack, first, high))
    for ack, first, high in reversed(prefix):
        if ack <= up_to_log_id and marked < high <= ceiling:
            return high
        ceiling = min(ceiling, first - 1)
    return 0


def _begin(c, dest, source, log_id, ack_id, attention_id=0, *, replay=False, state="open"):
    # dest is always (session_id, chat_id, topic_id).
    conflict = ("""DO UPDATE SET generation=generation+1,complete=0,covered=0,
                   owner_epoch=excluded.owner_epoch,attempt_state=excluded.attempt_state"""
                if replay else "DO NOTHING")
    c.execute(f"""INSERT INTO tg_read_deliveries
                  (session_id,chat_id,topic_id,source,log_id,ack_id,attention_id,owner_epoch,
                   attempt_state,before_msg_id)
                  VALUES(?,?,?,?,?,?,?,?,?,COALESCE((SELECT MAX(last_msg_id) FROM tg_read_deliveries
                                                WHERE chat_id=? AND topic_id=?),0))
                  ON CONFLICT(session_id,chat_id,topic_id,source) {conflict}""",
              (*dest, source, log_id, ack_id, attention_id, _EPOCH, state, *dest[1:]))
    return tuple(c.execute("SELECT id,generation FROM tg_read_deliveries WHERE "
                           "session_id=? AND chat_id=? AND topic_id=? AND source=?",
                           (*dest, source)).fetchone())


def _start_log(dest, log_id, ack_id, attention_id, source):
    with db._conn() as c:
        return _begin(c, dest, source or f"log:{log_id}", log_id, ack_id, attention_id, replay=True)


def _failed(token, state="failed"):
    with db._conn() as c:
        c.execute("""UPDATE tg_read_deliveries SET attempt_state=?
                     WHERE id=? AND generation=? AND complete=0
                       AND (attempt_state='open' OR (attempt_state='unsent' AND ?='failed'))""",
                  (state, *token, state))


def _registration_failed(dest, log_id):
    # A send may proceed even after a ledger error. Distinguish it from a
    # skipped tail if SQLite is available again before transport starts.
    with db._conn() as c:
        _begin(c, dest, f"log:{log_id}", log_id, log_id, replay=True, state="failed")


def _part(c, row_id, message_id, kind):
    c.execute("INSERT OR IGNORE INTO tg_read_parts VALUES (?,?,?)", (row_id, message_id, kind))
    c.execute("""UPDATE tg_read_deliveries SET
                 first_msg_id=MIN(COALESCE(NULLIF(first_msg_id,0),?),?),
                 last_msg_id=MAX(last_msg_id,?),
                 covered=CASE WHEN last_msg_id<? THEN 0 ELSE covered END WHERE id=?""",
              (message_id, message_id, message_id, message_id, row_id))


def _seal(c, token):
    c.execute("""UPDATE tg_read_deliveries SET complete=1,attempt_state='sealed',
                 covered=last_msg_id<=COALESCE((SELECT last_marked_msg_id FROM tg_read_state s
                                                WHERE s.chat_id=tg_read_deliveries.chat_id
                                                AND s.topic_id=tg_read_deliveries.topic_id),0)
                 WHERE id=? AND generation=? AND attempt_state IN ('legacy','open','sealed')""", token)


def _record(token, message_id, kind):
    with db._conn() as c:
        if message_id:
            _part(c, token[0], message_id, kind)
        else:
            _seal(c, token)


def changed(dest):
    try:
        sync = sys.modules.get("app.tg_read_sync")
        if sync is not None and dest[0]:
            sync.delivery_changed(*dest)
    except Exception:
        logger.warning("Read synchronization callback failed", exc_info=True)


async def _write(operation, *args):
    try:
        return await db.run_write(operation, *args)
    except Exception:
        logger.warning("Read ledger write failed", exc_info=True)
        return False


async def startup():
    if configured():
        await _write(reconcile_startup)
        await _recover_file_results()


async def session_destination(session_id, chat_id, topic_id):
    if eligible_topic(chat_id, topic_id):
        session = await _write(db.get_session, session_id)
        if session is False:
            _uncertain_topics.add((db.DB_PATH, chat_id, topic_id))
        if session and primary_topic(session["name"]) == (chat_id, topic_id):
            return session_id, chat_id, topic_id
    return None


def _receipt(result, dest):
    mid = getattr(result, "message_id", None)
    chat = getattr(getattr(result, "chat", None), "id", dest[1])
    thread = getattr(result, "message_thread_id", dest[2])
    if _positive(mid) and chat == dest[1] and thread == dest[2]:
        return mid
    return 0


_tasks = set()


def _later(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def drain_observers():
    """Wait for receipts before outbox reset resolves abandoned calls to None."""
    if _tasks:
        _, pending = await asyncio.wait(tuple(_tasks), timeout=0.25)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=0.05)


@dataclass
class Delivery:
    """One stream row. Declare before the first actual send, seal after all parts."""
    dest: tuple[str, int, int] | None
    log_id: int
    ack_id: int = 0
    attention_id: int = 0
    source: str = ""
    optional: bool = False
    token: tuple[int, int] | None = None
    failed: bool = False
    finished: bool = False
    waiting: int = 0
    observed: bool = False

    async def begin(self):
        if self.dest and not self.token and not self.failed:
            self.token = await _write(_start_log, self.dest, self.log_id,
                                      self.ack_id or self.log_id, self.attention_id, self.source)
            self.failed = not self.token
            if self.failed:
                _uncertain_topics.add((db.DB_PATH, *self.dest[1:]))
                if not self.source and not self.ack_id and self.log_id > 0:
                    await _write(_registration_failed, self.dest, self.log_id)

    async def rejected(self, *, ambiguous=False):
        """Only explicit refusals with no unknown parts are safe to replay."""
        self.failed = True
        if self.token:
            await _write(_failed, self.token, "failed" if ambiguous else "unsent")

    async def part(self, result, kind, splits=()):
        if not self.token:
            return
        self.observed = True
        if isinstance(result, asyncio.Future):
            self.waiting += 1
            # A queued call populates its split list *after* returning its
            # Future. Drain that same list only once dispatch has settled.
            _later(self._deferred(result, kind, splits))
            return
        for part in splits:
            await self.part(part, "split")
        if splits and result is splits[-1]:
            return
        mid = _receipt(result, self.dest)
        if not mid:
            # Empty cosmetic sends carry no mandatory content. A notification
            # sharing the same status row is still a required, separate part.
            if kind != "anchor" and not self.optional:
                self.failed = True
                await _write(_failed, self.token)
        elif await _write(_record, self.token, mid, kind) is False:
            self.failed = True
            await _write(_failed, self.token)
        else:
            changed(self.dest)

    def cancel(self, splits):
        # A cancelled stream must not block shutdown on SQLite lock retries.
        # Salvage known split receipts under the same bounded drain as futures.
        self.failed = True
        for part in splits:
            _later(self.part(part, "split"))

    async def _deferred(self, future, kind, splits):
        try:
            try:
                result = await asyncio.shield(future)
            except asyncio.CancelledError:
                # Cancellation of the observer is not a transport result.
                # Leave this attempt open for the next process.
                if asyncio.current_task().cancelling():
                    self.failed = True
                    for part in splits:
                        await self.part(part, "split")
                    raise
                result = None
            except Exception:
                result = None
            await self.part(result, kind, splits)
        except asyncio.CancelledError:
            self.failed = True
            raise
        finally:
            self.waiting -= 1
            if self.finished:
                await self.finish()

    async def finish(self):
        self.finished = True
        if self.token and self.observed and not self.failed and not self.waiting:
            if await _write(_record, self.token, 0, "") is not False:
                changed(self.dest)


def direct(name, chat_id, topic_id, artifact=None):
    """Direct sends have no journal identity until a verified tool result binds them."""
    if primary_topic(name) != (chat_id, topic_id):
        return Delivery(None, 0)
    if (isinstance(artifact, tuple) and len(artifact) == 2 and
            isinstance(artifact[0], str) and isinstance(artifact[1], str)
            and re.fullmatch(r"[A-Za-z0-9_-]{22}", artifact[1])):
        session_id, locator = artifact
        return Delivery((session_id, chat_id, topic_id), 0, source=f"artifact:{locator}")
    return Delivery(("", chat_id, topic_id), 0, source=f"unbound:{uuid.uuid4().hex}")


def _progress(dest, first, through, mid):
    with db._conn() as c:
        c.execute("""INSERT INTO tg_read_progress VALUES(?,?,?,?,?,?)
                     ON CONFLICT(session_id,chat_id,topic_id,message_id) DO UPDATE SET
                     through_id=MAX(through_id,excluded.through_id)""", (*dest, first, through, mid))


def progress(dest, first, through, result):
    if not dest:
        return

    async def remember():
        try:
            sent = await asyncio.shield(result) if isinstance(result, asyncio.Future) else result
            mid = _receipt(sent, dest)
            if mid:
                await _write(_progress, dest, first, through, mid)
        except (Exception, asyncio.CancelledError):
            pass  # Dropped cosmetics never create a barrier or a read candidate.

    _later(remember())


def _file(c, row, log_id=0):
    dest = (row["source_session_id"] or "", row["chat_id"], row["thread_id"])
    if primary_topic(row["orch_name"]) != dest[1:]:
        return None
    row_id, generation = _begin(c, dest, "file:" + row["event_id"], log_id, log_id)
    if log_id:
        c.execute("UPDATE tg_read_deliveries SET log_id=?,ack_id=? WHERE id=? AND log_id=0",
                  (log_id, log_id, row_id))
    if row["state"] == "SENT" and _positive(row["message_id"]):
        _part(c, row_id, row["message_id"], "file")
        _seal(c, (row_id, generation))
    return dest


_FILE_QUERY = """SELECT t.*,d.source_session_id,d.orch_name,d.batch_id
                 FROM tg_file_deliveries d JOIN tg_file_delivery_targets t
                 ON d.event_id=t.event_id AND t.target_kind='primary' """


def file_target(c, event_id):
    """Observe the canonical target in its own transaction, never a mirror receipt."""
    if not configured():
        return None
    row = None
    try:
        row = c.execute(_FILE_QUERY + "WHERE d.event_id=?", (event_id,)).fetchone()
        if row:
            return _file(c, row)
    except Exception:
        if row:
            _uncertain_topics.add((db.DB_PATH, row["chat_id"], row["thread_id"]))
        logger.warning("Read ledger file observation failed", exc_info=True)
    return None


_ACCEPTED = re.compile(r"\bFiles? accepted; event_id=([0-9a-fA-F-]{36}); state=")
_PUBLISHED = re.compile(r"Artifact published \(id=([A-Za-z0-9_-]{22}), expires_at=")
_FILE_TOOLS = ("mcp__orchestra__send_file", "mcp__orchestra__send_files")
_NATIVE_RETRIES = (0, 1, 3, 10, 30, 60, 120)
_NATIVE_LIMIT = 64
_native_pending = set()


def _bind_receipt(c, dest, log, resolved_name=""):
    from app.acp_tools import canonical_orchestra_tool_name

    if log.get("tool_is_error") or log["type"] != "tool_result":
        return False
    tool = canonical_orchestra_tool_name((log.get("tool_name") or "").removeprefix("default_api:"))
    if not log.get("tool_name") or tool == "mcp__orchestra__orchestra_tool_call":
        tool = canonical_orchestra_tool_name(resolved_name)
    if tool == "mcp__orchestra__publish_artifact":
        match = _PUBLISHED.search(log["content"])
        if not match:
            return False
        return c.execute("""UPDATE tg_read_deliveries SET log_id=?,ack_id=?
                            WHERE session_id=? AND chat_id=? AND topic_id=? AND source=? AND log_id=0""",
                         (log["id"], log["id"], *dest, "artifact:" + match[1])).rowcount > 0
    if tool not in _FILE_TOOLS:
        return False
    match = _ACCEPTED.search(log["content"])
    if not match:
        return False
    # The receipt is only a key. The durable source principal, target, submission
    # outcome and each physical ID come exclusively from the local outbox.
    root = c.execute("SELECT COALESCE(batch_id,event_id) FROM tg_file_deliveries "
                     "WHERE (event_id=? OR batch_id=?) AND source_session_id=? LIMIT 1",
                     (match[1].lower(), match[1].lower(), dest[0])).fetchone()
    if not root:
        return False
    rows = c.execute(_FILE_QUERY + """WHERE (d.batch_id=? OR d.event_id=?)
                                     AND d.source_session_id=? AND t.chat_id=? AND t.thread_id=?""",
                     (root[0], root[0], *dest)).fetchall()
    for row in rows:
        _file(c, row, log["id"])
    return bool(rows)


def _link_receipt(dest, log_id, resolved_name):
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM logs WHERE id=? AND session_id=?", (log_id, dest[0])).fetchone()
        return row and _bind_receipt(c, dest, dict(row), resolved_name)


async def link_receipt(dest, log, resolved_name=""):
    if dest and (_ACCEPTED.search(log["content"]) or _PUBLISHED.search(log["content"])):
        if await _write(_link_receipt, dest, log["id"], resolved_name):
            changed(dest)
    elif (dest and log["type"] == "tool_result" and log["content"] == ""
          and log.get("tool_is_error") == 0 and log.get("tool_name") in _FILE_TOOLS
          and isinstance(log.get("tool_use_id"), str) and log["tool_use_id"].startswith("acp:")):
        _queue_file_results(dest, [log["id"]])


def _native_backlog(dest):
    """A stream cursor can already be past an empty result when the CLI flushes."""
    backlog = []
    with db._conn() as c:
        destinations = [dest] if dest else c.execute("""
            SELECT DISTINCT d.session_id,d.chat_id,d.topic_id FROM tg_read_deliveries d
            JOIN sessions s ON s.id=d.session_id AND s.status<>'archived'
            WHERE d.ack_id=0 AND d.log_id=0 AND d.source GLOB 'file:*'
            LIMIT ?""", (_NATIVE_LIMIT,)).fetchall()
        for target in destinations:
            target = tuple(target)
            if not _unbound_files(c, target):
                continue
            # Limit the index walk *before* filtering by type and tool. Never
            # fetch argument payloads, and never search the full chat history.
            rows = c.execute("""
                SELECT id FROM logs WHERE id IN (
                    SELECT id FROM logs WHERE session_id=? ORDER BY id DESC LIMIT ?
                ) AND type='tool_result' AND tool_is_error=0
                  AND tool_name IN (?,?) AND tool_use_id GLOB 'acp:*' AND content=''
                  AND NOT EXISTS (
                      SELECT 1 FROM tg_read_deliveries WHERE session_id=? AND chat_id=?
                      AND topic_id=? AND ack_id=logs.id AND source GLOB 'file:*')
                ORDER BY id DESC LIMIT ?""",
                (target[0], _MAX_WINDOW, *_FILE_TOOLS, *target, _NATIVE_LIMIT))
            backlog.append((target, [row[0] for row in rows]))
    return backlog


def _unbound_files(c, dest):
    return c.execute("""SELECT 1 FROM tg_read_deliveries
                        WHERE session_id=? AND chat_id=? AND topic_id=? AND ack_id=0
                        AND log_id=0 AND source GLOB 'file:*' LIMIT 1""", dest).fetchone()


def _native_result(c, dest, log_id):
    row = c.execute("""
        SELECT l.id,l.session_id,l.type,l.ts,l.content,l.tool_name,l.tool_use_id,
               l.tool_is_error,l.event_id,s.name,s.scope,s.session_id AS native_session,
               s.session_id_history,s.model,s.profile,s.backend_type
        FROM logs l JOIN sessions s ON s.id=l.session_id
        WHERE l.id=? AND l.session_id=? AND l.type='tool_result' AND l.content=''
          AND l.tool_is_error=0 AND l.tool_name IN (?,?) AND l.tool_use_id GLOB 'acp:*'
          AND s.status<>'archived' AND NOT EXISTS (
              SELECT 1 FROM sessions other WHERE other.name=s.name
              AND other.id<>s.id AND other.status<>'archived')
          AND NOT EXISTS (
              SELECT 1 FROM tg_read_deliveries WHERE session_id=? AND chat_id=?
              AND topic_id=? AND ack_id=l.id AND source GLOB 'file:*')
        """, (log_id, dest[0], *_FILE_TOOLS, *dest)).fetchone()
    if row and primary_topic(row["name"]) == dest[1:]:
        return dict(row)


def _native_lookup(dest, log_id):
    with db._conn() as c:
        log = _native_result(c, dest, log_id)
        if not log or not _unbound_files(c, dest):
            return log, None
        # Native storage is a separate read. Never hold the journal writer
        # lock across it or give the reader the model's original arguments.
        from app.tg_read_native import lookup

        fields = ("id", "session_id", "type", "ts", "content", "tool_name",
                  "tool_use_id", "tool_is_error", "event_id")
        return log, lookup(c, dest, {field: log[field] for field in fields})


def _bind_native(dest, log, event_id):
    """Revalidate both ends after native I/O. None means evidence is still pending."""
    if not isinstance(event_id, str) or not re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", event_id):
        return False
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if _native_result(c, dest, log["id"]) != log:
            return False
        rows = c.execute("""
            SELECT d.event_id,d.batch_id,d.source_session_id,d.source_name,d.source_scope,
                   d.orch_name,t.chat_id,t.thread_id,t.state,t.message_id,r.log_id,r.ack_id
            FROM tg_file_deliveries d
            LEFT JOIN tg_file_delivery_targets t ON t.event_id=d.event_id AND t.target_kind='primary'
            LEFT JOIN tg_read_deliveries r ON r.source='file:'||d.event_id
              AND r.session_id=d.source_session_id AND r.chat_id=t.chat_id AND r.topic_id=t.thread_id
            WHERE d.event_id=? OR d.batch_id=?""", (event_id, event_id)).fetchall()
        batch = event_id if log["tool_name"] == "mcp__orchestra__send_files" else None
        if not rows:
            return None
        if not any(row["event_id"] == event_id for row in rows):
            return False
        for row in rows:
            if (row["batch_id"] != batch or row["orch_name"] != log["name"]
                    or row["source_name"] != log["name"] or row["source_scope"] != log["scope"]
                    or (row["source_session_id"], row["chat_id"], row["thread_id"]) != dest
                    or row["state"] not in ("QUEUED", "SUBMITTING", "SENT")
                    or (row["state"] == "SENT" and not _positive(row["message_id"]))
                    or row["log_id"] not in (0, None) or row["ack_id"] not in (0, None)):
                return False
        if any(row["log_id"] is None for row in rows):
            return None
        for row in rows:
            if _file(c, row, log["id"]) != dest:
                raise RuntimeError("Primary topic changed during file binding")
        return True


async def _recover_file_results(dest=None):
    for target, ids in await _write(_native_backlog, dest) or ():
        _queue_file_results(target, ids)


def _queue_file_results(dest, ids):
    key = (db.DB_PATH, _EPOCH, dest)
    pending = [i for i in ids if (key, i) not in _native_pending]
    if pending:
        _native_pending.update((key, i) for i in pending)
        _later(_observe_file_results(key, pending))


async def _observe_file_results(key, ids):
    """The native conversation can lag the ACP terminal patch by several writes."""
    path, epoch, dest = key
    pending = set(ids)
    try:
        for delay in _NATIVE_RETRIES:
            if not pending:
                break
            if delay:
                await asyncio.sleep(delay)
            for log_id in tuple(pending):
                if (path, epoch) != (db.DB_PATH, _EPOCH) or not configured():
                    return
                try:
                    log, event_id = await asyncio.to_thread(_native_lookup, dest, log_id)
                    if not log:
                        pending.remove(log_id)
                    elif event_id and (path, epoch) == (db.DB_PATH, _EPOCH):
                        bound = await db.run_write(_bind_native, dest, log, event_id)
                        if bound:
                            changed(dest)
                        if bound is not None:
                            pending.remove(log_id)
                except Exception:
                    # Native errors can contain private paths or conversation data.
                    logger.warning("Native file receipt lookup or binding failed")
    finally:
        _native_pending.difference_update((key, i) for i in ids)


def start_inbox(c, dest, first_after):
    """First attachment excludes history. Upgrades keep actual Phase 1 receipts."""
    c.execute("""INSERT OR IGNORE INTO tg_read_inbox(session_id,chat_id,topic_id,checked_id)
                 VALUES(?,?,?,MIN(?,COALESCE((
                     SELECT ack_id-1 FROM tg_read_deliveries
                     WHERE session_id=? AND chat_id=? AND topic_id=? AND ack_id>0
                     ORDER BY ack_id LIMIT 1),?)))""", (*dest, first_after, *dest, first_after))


def internal_text(row, *, strict=False):
    """Match the primary bridge's progress-only messages using provenance alone."""
    if not strict and row["origin"] in ("unknown", "user"):
        return False
    bridge = sys.modules.get("app.tg_bridge")
    if bridge is None:
        return False
    try:
        log = db._decode_log_provenance(dict(row))
    except (TypeError, ValueError):
        if strict:
            raise
        return False
    return (bridge._is_platform_text_message(log) and
            bridge._is_internal_chatter(log, bridge._incoming_message_parts(log, "")[0]))


def _checkpoint(dest, last_id, recover):
    key = (db.DB_PATH, _EPOCH, *dest)
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if recover:
            stream = c.execute("SELECT through_id FROM tg_read_streams WHERE "
                               "session_id=? AND chat_id=? AND topic_id=?", dest).fetchone()
            start_inbox(c, dest, stream[0] if stream else last_id)
            if stream and stream[0] < last_id:
                # Only a tail skipped on the first attachment of a stream
                # inherited at startup is known to have lost its producer.
                # A hole before observed deliveries remains unexplained.
                skipped_after = last_id
                if key in _startup_streams:
                    skipped_after = c.execute("""SELECT COALESCE(MAX(ack_id),?) FROM tg_read_deliveries
                                                 WHERE session_id=? AND chat_id=? AND topic_id=?
                                                 AND ack_id>? AND source='log:'||log_id""",
                                              (stream[0], *dest, stream[0])).fetchone()[0]
                # The bridge attaches at the tail after a restart. Account for
                # text it skipped, without replaying it or scanning old history.
                rows = c.execute("""SELECT id,type,origin,origin_detail,tool_name,tool_is_error,
                                           CASE WHEN type='tool_result' THEN substr(content,1,4096) END AS content
                                    FROM logs WHERE session_id=? AND id>? AND id<=?
                                    ORDER BY id LIMIT ?""",
                                 (dest[0], stream[0], last_id, _MAX_WINDOW + 1)).fetchall()
                for row in rows[:_MAX_WINDOW]:
                    if row["type"] == "text":
                        if internal_text(row, strict=True):
                            continue
                        state = "interrupted" if row["id"] > skipped_after else "gap"
                        _begin(c, dest, f"log:{row['id']}", row["id"], row["id"], state=state)
                    elif row["type"] == "tool_result":
                        _bind_receipt(c, dest, dict(row))
                if len(rows) > _MAX_WINDOW:
                    gap = rows[-1]["id"]
                    _begin(c, dest, f"gap:{gap}", gap, gap, state="gap")
        c.execute("""INSERT INTO tg_read_streams VALUES (?,?,?,?)
                     ON CONFLICT(session_id,chat_id,topic_id) DO UPDATE SET
                     through_id=MAX(through_id,excluded.through_id)""", (*dest, last_id))
        _startup_streams.discard(key)


async def checkpoint(dest, last_id, *, recover=False):
    if dest and (db.DB_PATH, *dest[1:]) not in _uncertain_topics:
        if await _write(_checkpoint, dest, last_id, recover) is False:
            _uncertain_topics.add((db.DB_PATH, *dest[1:]))
        elif recover:
            await _recover_file_results(dest)
