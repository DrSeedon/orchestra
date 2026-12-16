"""Coalesce confirmed dashboard read frontiers and dispatch the optional helper."""

import asyncio
import importlib
import json
import logging
import math
import os
import shlex
import signal
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass

_CMD = "ORCHESTRA_TG_READ_SYNC_CMD"
_INTENT_TTL = 300.0
_MAX_INTENTS = 128
_BACKOFF = (0.5, 2.0, 8.0)
_DISPATCH_SPACING = 0.25
_HELPER_TIMEOUT = 10.0
_MAX_STDOUT = 4096
log = logging.getLogger(__name__)


def enabled() -> bool:
    return bool(os.environ.get(_CMD, "").strip())


def _registry():
    return importlib.import_module("app.tg_read_registry")


def _bound(registry, name, topic):
    return enabled() and registry.primary_topic(name) == topic and registry.eligible_topic(*topic)


@dataclass
class _Intent:
    name: str
    frontier: int
    expires: float
    due: float
    retry_at: float = 0.0
    failures: int = 0
    marked: int = 0

    def wake(self, now):
        if self.failures <= len(_BACKOFF):
            self.due = max(now, self.retry_at)


# The server loop owns both directions. Keep the helper lock through persistence
# so a FloodWait takes effect before another topic can start a helper.
_helper_lock = asyncio.Lock()
_pending: OrderedDict[tuple[str, int, int], _Intent] = OrderedDict()
_task: asyncio.Task | None = None
_wakeup: asyncio.Event | None = None
_flood_until = 0.0
_next_dispatch = 0.0
_stopping = False
_confirmation: tuple[tuple[int, int], int, float] | None = None


def submit(session_id: str, name: str, chat_id: int, topic_id: int, up_to_log_id: int) -> None:
    """Enqueue a validated dashboard frontier from the server loop."""
    global _task, _wakeup
    if not enabled() or _stopping:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    now = loop.time()
    key = (session_id, chat_id, topic_id)
    intent = _pending.get(key)
    if intent is not None and intent.expires > now:
        if up_to_log_id <= intent.frontier:
            return
        intent.name = name
        intent.frontier = up_to_log_id
        intent.expires = now + _INTENT_TTL
        intent.failures = 0
        intent.wake(now)
    else:
        _pending[key] = _Intent(name, up_to_log_id, now + _INTENT_TTL, now)
    _pending.move_to_end(key)
    if len(_pending) > _MAX_INTENTS:
        _pending.popitem(last=False)
    if _task is None or _task.done():
        _wakeup = asyncio.Event()
        _task = loop.create_task(_dispatch(), name="tg-read-sync")
    _wakeup.set()


def delivery_changed(session_id: str, chat_id: int, topic_id: int) -> None:
    """Recheck only a live dashboard intent when the delivery registry advances."""
    intent = _pending.get((session_id, chat_id, topic_id))
    if intent is None or _stopping or not enabled():
        return
    now = asyncio.get_running_loop().time()
    if now < intent.expires:
        intent.wake(now)
        _wakeup.set()


async def _dispatch():
    loop = asyncio.get_running_loop()
    while _pending:
        now = loop.time()
        next_wake = math.inf
        retry_by_topic = {}
        for key, intent in _pending.items():
            if intent.expires > now and intent.retry_at > now:
                topic = key[1:]
                retry_by_topic[topic] = max(retry_by_topic.get(topic, 0.0), intent.retry_at)
        for key, intent in tuple(_pending.items()):
            if intent.expires <= now:
                _pending.pop(key)
                continue
            # Recompute after each helper. FloodWait is in wall time for persistence.
            due = max(intent.due, retry_by_topic.get(key[1:], 0.0),
                      _next_dispatch, now + _flood_until - time.time())
            if now >= due:
                intent.due = math.inf
                _pending.move_to_end(key)
                try:
                    async with _helper_lock:
                        # A concurrent inbox check may have advanced the deadline.
                        if loop.time() < _next_dispatch:
                            intent.wake(loop.time())
                        else:
                            await _dispatch_one(key, intent)
                except Exception:
                    _backoff(intent)
                    log.warning("Telegram read synchronization could not check or save state")
                break
            next_wake = min(next_wake, due, intent.expires)
        else:
            if _pending:
                _wakeup.clear()
                try:
                    await asyncio.wait_for(_wakeup.wait(), max(0, next_wake - loop.time()))
                except TimeoutError:
                    pass


def _backoff(intent):
    if intent.failures < len(_BACKOFF):
        intent.retry_at = asyncio.get_running_loop().time() + _BACKOFF[intent.failures]
        intent.due = intent.retry_at
    else:
        intent.due = math.inf
    intent.failures += 1


def _inspect(registry, session_id, name, topic, frontier):
    from app import db
    from app.deps import manager

    marked, retry_at = registry.read_state(*topic)
    target = registry.safe_read_max_id(session_id, *topic, frontier)
    row = db.get_session(session_id)
    if not row or row["name"] != name or row["status"] == "archived":
        return 0, retry_at, None
    scope = row["scope"]
    if manager.get_session_id(name, scope) != session_id:
        return 0, retry_at, None
    retry_at = max(retry_at, registry.global_retry_not_before())
    return max(0, target) if target > marked else 0, retry_at, scope


async def _dispatch_one(key, intent):
    global _flood_until, _confirmation
    from app.deps import manager

    await _flush_confirmation()
    if _pending.get(key) is not intent:
        return
    session_id, chat_id, topic_id = key
    topic = (chat_id, topic_id)
    frontier = intent.frontier
    name = intent.name
    registry = _registry()
    if not _bound(registry, name, topic):
        _pending.pop(key)
        return
    target, retry_at, scope = await asyncio.to_thread(_inspect, registry, session_id, name, topic, frontier)
    _flood_until = max(_flood_until, retry_at)
    now = asyncio.get_running_loop().time()
    if _pending.get(key) is not intent or now >= intent.expires:
        return
    if frontier != intent.frontier or name != intent.name:
        return  # submit already woke the newer intent
    if _flood_until > time.time():
        intent.wake(now)
        return
    if scope is None or not _bound(registry, name, topic):
        _pending.pop(key)
        return
    # In-memory rebinding can happen while the SQLite read is in flight.
    for session in tuple(manager.sessions.values()):
        if session.id == session_id and (
            (session.name, session.scope) != (name, scope) or session.status == "archived"
        ):
            _pending.pop(key)
            return
        if session.scope == scope and session.name == name and session.id != session_id:
            _pending.pop(key)
            return
    if target <= intent.marked:
        return
    argv = shlex.split(os.environ.get(_CMD, ""))
    if not argv:
        return
    acknowledged, wait = await _call_helper(argv, chat_id, topic_id, target)
    if acknowledged:
        intent.marked = target
        intent.failures = 0
        intent.retry_at = 0.0
        _confirmation = (topic, target, 0.0)
    elif wait > 0:
        _backoff(intent)
        await record_flood(topic, wait)
        return
    else:
        _backoff(intent)
    await _flush_confirmation()
    if acknowledged and _pending.get(key) is intent:
        # A large ledger can expose the next safe page only after this mark commits.
        intent.wake(asyncio.get_running_loop().time())


def poll_busy():
    return (_stopping or _helper_lock.locked() or _flood_until > time.time()
            or asyncio.get_running_loop().time() < _next_dispatch)


@asynccontextmanager
async def poll_slot():
    """Never queue a read behind writes or cooldowns."""
    if poll_busy():
        yield False
        return
    async with _helper_lock:
        if _confirmation is not None:
            # Retry a failed local commit separately. Discard this demand.
            await _flush_confirmation()
            yield False
            return
        yield True


async def record_flood(topic, wait):
    """Both directions hold the helper lock until the cooldown is durable."""
    global _flood_until, _confirmation
    _flood_until = max(_flood_until, time.time() + wait)
    _confirmation = (topic, 0, _flood_until)
    await _flush_confirmation()


async def _flush_confirmation():
    """Retry the write separately from the external action it confirms."""
    global _confirmation
    if _confirmation is None:
        return
    from app import db

    topic, marked_id, retry_at = _confirmation
    for attempt, delay in enumerate((0.0, *_BACKOFF)):
        if delay:
            await asyncio.sleep(delay)
        try:
            if retry_at:
                await db.run_write(_registry().save_state, *topic, retry_not_before=retry_at)
            else:
                await db.run_write(_registry().save_state, *topic, marked_id=marked_id)
        except Exception:
            if attempt == len(_BACKOFF):
                raise
        else:
            _confirmation = None
            return


async def _call_helper(argv, chat_id: int, topic_id: int, read_max_id: int) -> tuple[bool, float]:
    request = dict(chat_id=chat_id, topic_id=topic_id, read_max_id=read_max_id)
    result, wait = await run_helper(argv, request, _MAX_STDOUT)
    return result is not None, wait


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


async def run_helper(argv, request, limit):
    global _next_dispatch
    try:
        return await _exchange(argv, request, limit)
    finally:
        _next_dispatch = asyncio.get_running_loop().time() + _DISPATCH_SPACING


async def _exchange(argv, request, limit):
    payload = (json.dumps(request) + "\n").encode("utf-8")
    # Keep application secrets out of the helper environment. Its account setup
    # belongs to the operator-managed executable.
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
        limit=limit,
    ))
    process = None
    finished = False
    try:
        async with asyncio.timeout(_HELPER_TIMEOUT):
            process = await asyncio.shield(spawn)
            process.stdin.write(payload)
            process.stdin.close()
            try:
                await process.stdout.readexactly(limit + 1)
            except asyncio.IncompleteReadError as eof:
                output = eof.partial
            else:
                raise ValueError("helper output exceeds limit")
            rc = await process.wait()
            finished = True
        result = json.loads(output.decode("utf-8"), object_pairs_hook=_unique_keys)
        if isinstance(result, dict):
            if rc == 0 and result.get("ok") is True:
                return result, 0.0
            raw_wait = result.get("retry_after")
            if result.get("ok") is False and type(raw_wait) in (int, float):
                wait = float(raw_wait)
                if math.isfinite(wait) and wait > 0:
                    return None, wait
    except (OSError, ValueError, TimeoutError, OverflowError, RecursionError):
        log.warning("Telegram read helper request failed")
    finally:
        if process is None:
            # Shielding spawn lets cancellation still recover and reap the child.
            try:
                process = await spawn
            except OSError:
                pass
        if process is not None and not finished:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            # Close our read end even if a descendant escaped the process group.
            process._transport.get_pipe_transport(1).close()
            await process.wait()
    return None, 0.0


async def shutdown() -> None:
    global _task, _wakeup, _flood_until, _next_dispatch, _stopping, _confirmation
    global _helper_lock
    from app import tg_read_poll

    _stopping = True
    try:
        await tg_read_poll.shutdown()
        if _task is not None and not _task.done():
            _task.cancel()
            await asyncio.gather(_task, return_exceptions=True)
    finally:
        _helper_lock = asyncio.Lock()
        _pending.clear()
        _wakeup = _task = None
        _flood_until = _next_dispatch = 0.0
        _confirmation = None
        _stopping = False
