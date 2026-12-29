"""Orchestra — AI Agent Orchestrator. App factory: lifespan, middleware, routers."""

import asyncio
import importlib
import logging
import math
import os
import subprocess
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth import BrowserBoundaryMiddleware, is_auth_enabled, validate_session, requires_auth, check_internal_token
from app.db import init_db

from app import fdstore as _fdstore
_fdstore.seal_activation_fds()

from app.deps import manager
from app.initial_deliveries import recover_initial_deliveries
from app.message_deliveries import pause_delivery_runners, recover_message_deliveries
from app import restart_guard
from app.static_gzip import COMPRESS_LEVEL, MINIMUM_SIZE, GZipMiddleware, VersionedStatic

# Load the Claude backend with the web process's runtime registry. Otherwise
# a deploy before first use can pair an old factory with new admission checks.
importlib.import_module("app.backend_claude")

logger = logging.getLogger("orchestra")
# Uvicorn настраивает только свои логгеры, рутовый остаётся без хендлера → всё, что Orchestra
# пишет на INFO, съедает lastResort (WARNING). Так пропадал весь жизненный цикл RAG-бэкфилла,
# из-за чего баг «память отдаёт устаревший файл» с 26.07 висел недоказуемым (#16).
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
# И для пакета целиком. Модули пишут в ``logging.getLogger(__name__)`` — это "app.workspace",
# "app.session" и т.д., а они НЕ потомки "orchestra": настройка одного этого имени оставила
# весь пакет немым ниже WARNING. Именно поэтому удаление рабочих копий 03.08 не оставило в
# журнале ни строчки (#62). Настраиваем корень пакета, чтобы СЛЕДУЮЩИЙ модуль был слышен
# по умолчанию, а не попал в ту же ловушку.
_app_logger = logging.getLogger("app")
if not _app_logger.handlers:
    _app_logger.addHandler(logging.StreamHandler())
    _app_logger.setLevel(logging.INFO)


async def _start_bridge_background(manager) -> None:
    """Поднять TG-мост вне критического пути старта.

    Отказ обязан быть громким: мост, умерший молча, заметят через часы по отсутствию
    сообщений, а не по логу.
    """
    logger.info("TG bridge: starting in background (HTTP is already serving)")
    try:
        # Merely creating a task does not make a synchronous import nonblocking:
        # aiogram's module initialization must not pin the HTTP event loop.
        tg_bridge = await asyncio.to_thread(importlib.import_module, "app.tg_bridge")
        await tg_bridge.start_bridge(manager)
        if tg_bridge.bot is not None:
            from app.tg_file_deliveries import start_file_delivery_service
            await start_file_delivery_service()
        logger.info("TG bridge: ready")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"TG bridge FAILED to start: {type(e).__name__}: {e}", exc_info=True)


# Кнопка рестарта — абсолютная команда, а не заявка (решение юзера 28.08.2026). Раньше здесь
# стояло 120 с ожидания мутаций, и рестарт ОТМЕНЯЛСЯ, если не дождался: нажатие не делало
# ничего. Ждать нельзя ни секунды — незавершённая мутация теряет свой ответ, и это принятая
# цена: агент переспросит, а юзер, нажавший кнопку, обязан получить рестарт.
MUTATING_DRAIN_BUDGET_S = 0.0
DRAIN_POLL_S = 0.05

#: Restart cannot count its own request, and an operator must retain the stop lever while
#: restart admission is closed. Neither endpoint joins the mutating census.
_CENSUS_EXEMPT_PATHS = frozenset({
    "/api/owner/activity",
    "/api/restart",
    "/api/restart/cancel",
    "/api/system/restart-orchestra",
    "/api/sessions/{name}/stop",
})
#: Read-only by verb, but stated explicitly so a mutating GET can be added here instead of
#: being silently misclassified. Empty today; the list is the seam, not the emptiness.
_MUTATING_READ_METHODS: frozenset[str] = frozenset()

_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_inflight_mutating = 0
_inflight_streams = 0
_mutating_admission_open = True
_restart_inbox_drain: "asyncio.Task | None" = None
_message_failure_notice_recovery: "asyncio.Task | None" = None
_file_failure_notice_recovery: "asyncio.Task | None" = None
_delivery_recovery_task: "asyncio.Task | None" = None
_restart_failure = ""
_STARTUP_MIGRATION_DONE = "v1"
_STARTUP_PHASE_LOG_THRESHOLD_S = 0.5
WAL_CHECKPOINT_INTERVAL_S = 60.0


async def _wal_checkpoint_loop(interval_s: float = WAL_CHECKPOINT_INTERVAL_S) -> None:
    """Periodically run non-blocking PASSIVE WAL checkpoints off the event loop."""
    from app.db import wal_checkpoint_passive

    while True:
        await asyncio.sleep(interval_s)
        try:
            busy, log_frames, checkpointed = await asyncio.to_thread(wal_checkpoint_passive)
            if log_frames > 0:
                logger.debug(
                    "wal_checkpoint(PASSIVE): busy=%d log=%d checkpointed=%d",
                    busy, log_frames, checkpointed,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Periodic WAL PASSIVE checkpoint failed: %s: %s",
                type(exc).__name__, exc,
            )


def _run_once_startup_migration(key: str, fn, *, default=None):
    """Run a historical startup backfill/migration once and persist a kv completion marker."""
    from app import db as database

    if database.kv_get(key) == _STARTUP_MIGRATION_DONE:
        return default
    result = fn()
    database.kv_set(key, _STARTUP_MIGRATION_DONE)
    return result


@contextmanager
def _timed_startup_phase(phase: str):
    """Log startup steps that take >= 0.5s so slow phases are visible in journalctl."""
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - started
        if elapsed >= _STARTUP_PHASE_LOG_THRESHOLD_S:
            logger.info("startup_phase phase=%s elapsed=%.3fs", phase, elapsed)
_PROCESS_GENERATION = uuid.uuid4().hex
_PROCESS_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


def clear_restart_failure() -> None:
    global _restart_failure
    _restart_failure = ""


def note_restart_failure(reason: str) -> None:
    global _restart_failure
    _restart_failure = str(reason)


def restart_failure_header() -> str:
    return quote(_restart_failure, safe="")


def _known_api_paths() -> set[str]:
    return {
        route.path for route in app.routes
        if getattr(route, "path", "").startswith("/api/")
    }


def _resolve_route_template(path: str) -> str | None:
    """Concrete request path -> its registered template, or None if nothing matches.

    The middleware sees `/api/sessions/foo/send`; the route table holds
    `/api/sessions/{name}/send`. Comparing them directly (which the first version of this
    classifier did) made EVERY parameterised route "unknown", hence mutating — so ordinary
    dashboard GETs would have held the drain and been refused during a restart. Found by the
    pre-mortem, not by the oracle, because the oracle passes templates in directly.
    """
    if path in _known_api_paths():
        return path
    for route in app.routes:
        regex = getattr(route, "path_regex", None)
        if regex is not None and regex.match(path):
            return route.path
    return None


def is_mutating_path(method: str, path: str) -> bool:
    """Classify a request against the app's OWN route table (#230 T6).

    Fail-closed: an unknown path counts as mutating, because "unknown" means "I do not know
    what this does", not "safe". The verb alone is never the criterion — `/api/restart` is a
    POST that must not be counted, and a mutating GET can be declared in
    `_MUTATING_READ_METHODS`.
    """
    if path in _CENSUS_EXEMPT_PATHS:
        return False
    method = method.upper()
    template = _resolve_route_template(path)
    if template is None:
        return True
    if template in _CENSUS_EXEMPT_PATHS:
        return False
    if template in _MUTATING_READ_METHODS:
        return True
    return method not in _READ_ONLY_METHODS


def inflight_mutating_count() -> int:
    return _inflight_mutating


def inflight_stream_count() -> int:
    return _inflight_streams


def close_mutating_admission() -> None:
    """Stop accepting NEW mutating calls; refused before its side effect, a call is retryable."""
    global _mutating_admission_open
    _mutating_admission_open = False


def open_mutating_admission() -> None:
    global _mutating_admission_open
    was_closed = not _mutating_admission_open
    _mutating_admission_open = True
    # The queue is owed to the gate, not to the process: a restart that never happened
    # (preflight refused, watchdog, failed restart path) reopens admission and keeps running,
    # and the message we promised to deliver would wait for the next real start (#269 B1).
    # Hooked on the transition, so the reopen-on-an-open-gate calls stay free.
    if was_closed:
        schedule_restart_inbox_drain()


def schedule_restart_inbox_drain() -> None:
    """Drain the restart queue in the background, at most one drain at a time."""
    global _restart_inbox_drain
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop to schedule onto — nothing was queued in this process either
    if _restart_inbox_drain is not None and not _restart_inbox_drain.done():
        return
    from app import restart_inbox

    _restart_inbox_drain = asyncio.create_task(restart_inbox.deliver_pending(manager))
    _restart_inbox_drain.add_done_callback(_log_restart_inbox_drain)


def _log_restart_inbox_drain(task: "asyncio.Task") -> None:
    """A task nobody awaits swallows its exception until GC. Say it out loud instead."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("restart inbox drain failed: %s: %s", type(error).__name__, error)


def schedule_message_failure_notice_recovery() -> None:
    """Retry durable sender notices after sessions have been resumed at startup."""
    global _message_failure_notice_recovery
    if (
        _message_failure_notice_recovery is not None
        and not _message_failure_notice_recovery.done()
    ):
        return
    from app.message_deliveries import recover_message_delivery_failure_notices

    _message_failure_notice_recovery = asyncio.create_task(
        recover_message_delivery_failure_notices(manager, offload=True)
    )
    _message_failure_notice_recovery.add_done_callback(_log_message_failure_notice_recovery)


def _log_message_failure_notice_recovery(task: "asyncio.Task") -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "message delivery failure notice recovery failed: %s: %s",
            type(error).__name__, error,
        )


def schedule_file_failure_notice_recovery() -> None:
    """Retry durable Telegram file sender notices after agent sessions resume."""
    global _file_failure_notice_recovery
    if (
        _file_failure_notice_recovery is not None
        and not _file_failure_notice_recovery.done()
    ):
        return
    async def recover():
        # This module imports tg_bridge/aiogram too. Keep both the cold import
        # and the recovery coroutine off the synchronous startup path.
        deliveries = await asyncio.to_thread(importlib.import_module, "app.tg_file_deliveries")
        await deliveries.recover_file_delivery_failure_notices(manager)

    _file_failure_notice_recovery = asyncio.create_task(recover())
    _file_failure_notice_recovery.add_done_callback(
        _log_file_failure_notice_recovery
    )


def _log_file_failure_notice_recovery(task: "asyncio.Task") -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "TG file delivery failure notice recovery failed: %s: %s",
            type(error).__name__, error,
        )


def mutating_admission_open() -> bool:
    """Public reader for the gate. In-process senders (the TG bridge) never touch HTTP, so
    the middleware cannot protect them — they have to ask (#269)."""
    return _mutating_admission_open


def mutating_admission_verdict(method: str, path: str) -> dict:
    if not is_mutating_path(method, path) or _mutating_admission_open:
        return {"allowed": True, "retryable": False, "outcome_unknown": False}
    # It never started, so a retry is honest and the outcome is known: nothing happened.
    return {
        "allowed": False,
        "retryable": True,
        "outcome_unknown": False,
        "code": "restart_pending",
        # Human sentence, not a status line: this is what a person reads when a channel shows
        # the body verbatim (that is exactly how the raw JSON reached the user, #269). Machines
        # read `code`/`retryable` above; people need "nothing broke" and "what now".
        "message": "Orchestra перезапускается — сообщение не отправлено, ничего не сломалось. "
                   "Повтори через минуту, я вернусь сам.",
    }


_CLIENT_DEADLINE_HEADER = b"x-orchestra-client-deadline"


def _expired_client_deadline(scope: dict) -> float | None:
    """Return the parsed deadline epoch when X-Orchestra-Client-Deadline is already past."""
    earliest: float | None = None
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.lower() != _CLIENT_DEADLINE_HEADER:
            continue
        try:
            text = raw_value.decode("latin-1").strip()
            parsed = float(text)
        except (UnicodeDecodeError, ValueError, TypeError):
            continue
        if not math.isfinite(parsed):
            continue
        if earliest is None or parsed < earliest:
            earliest = parsed
    if earliest is not None and time.time() > earliest:
        return earliest
    return None


def _check_killmode_bg_run_compatibility(
    *,
    env: dict[str, str] | None = None,
    unit: str = "orchestra.service",
) -> str | None:
    """Warn loudly if systemd KillMode=control-group threatens live in-process bg_run jobs."""
    environ = os.environ if env is None else env
    if (environ.get("ORCHESTRA_RUNNER_BG_RUN") or "").strip() == "1":
        return None
    if not (environ.get("INVOCATION_ID") or "").strip():
        return None
    try:
        proc = subprocess.run(
            ["systemctl", "show", "-p", "KillMode", "--value", unit],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("KillMode startup self-check skipped: %s", exc)
        return None
    if proc.returncode != 0:
        return None
    kill_mode = (proc.stdout or "").strip()
    if kill_mode.startswith("KillMode="):
        kill_mode = kill_mode.split("=", 1)[1].strip()
    if kill_mode == "control-group":
        logger.warning(
            "STARTUP SAFETY WARNING: %s has KillMode=control-group while "
            "ORCHESTRA_RUNNER_BG_RUN is not enabled (!= '1'). systemd will SIGKILL "
            "surviving bg_create(type='run') jobs on service restart until "
            "ORCHESTRA_RUNNER_BG_RUN=1 is enabled or KillMode=process is restored.",
            unit,
        )
    return kill_mode or None


def _drain_header_value() -> str | None:
    drain = getattr(manager, "drain", None)
    if drain is None:
        return None
    getter = getattr(drain, "drain_header_value", None)
    return getter() if callable(getter) else None


class RequestCensusMiddleware:
    """Counts in-flight mutating requests and long-lived streams (#230 T6).

    Pure ASGI, not BaseHTTPMiddleware, because the count must survive until the response BODY
    is finished — that is the whole point for streams. A request is reclassified as a stream
    the moment its response declares `text/event-stream`: SSE never reaches zero, so it must
    never hold the drain.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        global _inflight_mutating, _inflight_streams
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if _expired_client_deadline(scope) is not None:
            headers = {
                "X-Orchestra-Restarting": "0" if _mutating_admission_open else "1",
                "X-Orchestra-Restart-Error": restart_failure_header(),
                "X-Orchestra-Generation": _PROCESS_GENERATION,
                "X-Orchestra-Started-At": _PROCESS_STARTED_AT,
            }
            drain_hdr = _drain_header_value()
            if drain_hdr is not None:
                headers["X-Orchestra-Drain"] = drain_hdr
            response = JSONResponse(
                {
                    "error": {
                        "code": "client_deadline_expired",
                        "message": "Request expired while queued before handler execution",
                        "retryable": False,
                        "outcome_unknown": False,
                    }
                },
                status_code=504,
                headers=headers,
            )
            await response(scope, receive, send)
            return

        method, path = scope.get("method", "GET"), scope.get("path", "")
        verdict = mutating_admission_verdict(method, path)
        if not verdict["allowed"]:
            # This branch answers WITHOUT reaching send_wrapper below, so it needs the header of
            # its own — a client that only saw the refusal would never learn the pause is over.
            headers = {
                "X-Orchestra-Restarting": "1",
                "X-Orchestra-Restart-Error": restart_failure_header(),
                "X-Orchestra-Generation": _PROCESS_GENERATION,
                "X-Orchestra-Started-At": _PROCESS_STARTED_AT,
            }
            drain_hdr = _drain_header_value()
            if drain_hdr is not None:
                headers["X-Orchestra-Drain"] = drain_hdr
            response = JSONResponse(
                {"error": verdict}, status_code=503,
                headers=headers,
            )
            await response(scope, receive, send)
            return

        counted_mutating = is_mutating_path(method, path)
        counted_stream = False
        if counted_mutating:
            _inflight_mutating += 1

        async def send_wrapper(message):
            nonlocal counted_mutating, counted_stream
            global _inflight_mutating, _inflight_streams
            if message["type"] == "http.response.start":
                # On EVERY response, both values: a header that only ever says "1" cannot tell a
                # client the pause ended, and a restart that never happens reopens admission
                # silently (`restart_preflight`). Reading one bool costs nothing on the hot path.
                extra_headers = [
                    (b"x-orchestra-restarting", b"0" if _mutating_admission_open else b"1"),
                    (b"x-orchestra-restart-error", restart_failure_header().encode("ascii")),
                    (b"x-orchestra-generation", _PROCESS_GENERATION.encode("ascii")),
                    (b"x-orchestra-started-at", _PROCESS_STARTED_AT.encode("ascii")),
                ]
                drain_hdr = _drain_header_value()
                if drain_hdr is not None:
                    extra_headers.append((b"x-orchestra-drain", drain_hdr.encode("ascii")))
                message["headers"] = [
                    *(message.get("headers") or []),
                    *extra_headers,
                ]
                headers = {k.lower(): v for k, v in message.get("headers") or []}
                if headers.get(b"content-type", b"").startswith(b"text/event-stream"):
                    if counted_mutating:
                        _inflight_mutating -= 1
                        counted_mutating = False
                    _inflight_streams += 1
                    counted_stream = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                if counted_mutating:
                    _inflight_mutating -= 1
                    counted_mutating = False
                if counted_stream:
                    _inflight_streams -= 1
                    counted_stream = False
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if counted_mutating:
                _inflight_mutating -= 1
            if counted_stream:
                _inflight_streams -= 1


async def drain_mutating_requests(budget_s: float = MUTATING_DRAIN_BUDGET_S) -> bool:
    """Wait for accepted mutating calls. False = budget expired, so refuse the restart.

    Measured (.orchestra/tasks/230/plan.md, falsifier 2): a gracefully drained request keeps its
    response, while an instant restart commits the side effect and loses the answer — the agent
    then sees a tool call whose outcome is unknown. Streams are never waited for: they do not
    end. Budget default is above the slowest mutating call ever measured here (90.2s).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while loop.time() < deadline:
        if inflight_mutating_count() == 0:
            return True
        await asyncio.sleep(DRAIN_POLL_S)
    return inflight_mutating_count() == 0


async def _start_embedded_acp_mux():
    from app.acp_mux_client import external_acp_mux_enabled

    if external_acp_mux_enabled():
        return None
    from app.acp_mux import AcpMux
    from app.backend_antigravity import canonical_profile

    home = canonical_profile()
    if not home.is_dir():
        return None
    listener = AcpMux(home)
    try:
        await listener.start()
    except Exception as exc:
        logger.error("Could not start ACP mux (%s)", type(exc).__name__)
        return None
    return listener


async def _shutdown_acp_sessions():
    try:
        await manager.shutdown_all()
    finally:
        from app.acp_mux_client import external_acp_mux_enabled

        if not external_acp_mux_enabled():
            from app.antigravity_acp import shutdown_profiles
            await shutdown_profiles()


async def _shutdown_runtime(
    restart_inbox_drain: "asyncio.Task | None",
    snapshot_task: asyncio.Task,
    bridge_task: asyncio.Task,
) -> None:
    from app.routes import system

    startup_tasks = {
        task for task in (
            system._dashboard_refresh,
            restart_inbox_drain,
            _message_failure_notice_recovery,
            _file_failure_notice_recovery,
            _delivery_recovery_task,
            snapshot_task,
        )
        if task is not None and not task.done()
    }
    from app import turn_signals
    sweeper = turn_signals.sweeper_task()
    if sweeper is not None:
        startup_tasks.add(sweeper)
    from app import message_deliveries as _md
    delivery_sweeper = _md.sweeper_task()
    if delivery_sweeper is not None:
        startup_tasks.add(delivery_sweeper)
    for task in startup_tasks:
        task.cancel()
    if startup_tasks:
        await asyncio.gather(*startup_tasks, return_exceptions=True)

    from app.merge_operations import shutdown_merge_operations
    restart_guard.note_shutdown_phase("merge_operations", "shutdown_merge_operations")
    await shutdown_merge_operations()

    from app.tg_file_deliveries import shutdown_file_delivery_service
    restart_guard.note_shutdown_phase(
        "tg_file_deliveries", "shutdown_file_delivery_service"
    )
    await shutdown_file_delivery_service()

    bridge_task.cancel()
    restart_guard.note_shutdown_phase("bridge_task", "asyncio.Task[bridge]")
    try:
        await bridge_task
    except (asyncio.CancelledError, Exception):
        pass

    from app.tg_bridge import stop_bridge
    restart_guard.note_shutdown_phase("tg_bridge", "stop_bridge")
    await stop_bridge()

    from app.tg_read_sync import shutdown as shutdown_tg_read_sync
    restart_guard.note_shutdown_phase("tg_read_sync", "tg_read_sync.shutdown")
    await shutdown_tg_read_sync()

    from app.limits_card import shutdown_renderer
    restart_guard.note_shutdown_phase("limits_renderer", "limits_card.shutdown_renderer")
    await shutdown_renderer()

    from app.bg_jobs import bg_manager
    restart_guard.note_shutdown_phase("bg_jobs", "BgJobManager.shutdown")
    await bg_manager.shutdown()

    restart_guard.note_shutdown_phase("session_handoff", "SessionManager.shutdown_all")
    await _shutdown_acp_sessions()
    from app.db import close_receipt_writer
    await close_receipt_writer()
    restart_guard.note_shutdown_phase(
        "application_teardown_complete",
        "post_lifespan_runtime",
    )


class WebWriterLockError(RuntimeError):
    """Raised when another live Orchestra web process already holds data/.web-writer.lock."""


def web_writer_lock_path(db_path: Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path).resolve().parent / ".web-writer.lock"
    from app import db as database

    return Path(database.DB_PATH).resolve().parent / ".web-writer.lock"


def acquire_web_writer_lock(lock_path: Path | None = None):
    """Acquire non-blocking exclusive flock on `data/.web-writer.lock`.

    Fails fast with `WebWriterLockError` (subclass of `RuntimeError`) if another
    live web process already holds the writer lock. Uses `O_CLOEXEC` so child
    processes never inherit the lock file descriptor.
    """
    import fcntl

    path = Path(lock_path) if lock_path is not None else web_writer_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    handle = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        holder = ""
        try:
            handle.seek(0)
            holder = handle.read(256).strip()
        except Exception:
            holder = ""
        handle.close()
        detail = f" (held by: {holder})" if holder else ""
        raise WebWriterLockError(
            f"Another live Orchestra web writer already holds {path}{detail}; "
            "refusing dual-writer SQLite startup"
        ) from exc
    except BaseException:
        handle.close()
        raise
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} generation={_PROCESS_GENERATION}\n")
        handle.flush()
    except OSError:
        pass
    return handle


def release_web_writer_lock(handle) -> None:
    if handle is None:
        return
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # НИКОГДА под pytest: каждый TestClient(app) входит в lifespan, а `.env` чекаута
    # несёт БОЕВЫЕ пути (`ORCHESTRA_DB_PATH`, `ORCHESTRA_TASK_REPOSITORY`). 22.09.2026
    # это стоило боевого хранилища задач: тест поднял lifespan, load_dotenv затянул
    # боевой путь поверх тестовой изоляции, и стартовая миграция мигрировала живые
    # данные. Изоляция пофикстурно опаздывает — отказ должен быть в самом коде.
    # Тот же класс ошибки, что у уборки worktree в `manager.py`.
    import sys as _sys
    under_pytest = "pytest" in _sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if under_pytest:
        logger.warning("load_dotenv skipped: running under pytest")
    else:
        from dotenv import load_dotenv
        load_dotenv()
    from app import db as database
    database.DB_PATH = database._db_path_from_env()
    writer_lock = None
    from app.restart_canary import service_canary
    canary = service_canary(database.DB_PATH, _PROCESS_GENERATION, under_pytest=under_pytest)
    try:
        if not under_pytest:
            writer_lock = acquire_web_writer_lock(web_writer_lock_path(database.DB_PATH))
        app.state.web_writer_lock = writer_lock
        pause_delivery_runners(False)
        if canary:
            await canary.arm()
        if "pytest" in _sys.modules:
            agent_cgroup = None
            os.environ.pop("ORCHESTRA_AGENT_CGROUP", None)
            os.environ.pop("ORCHESTRA_AGENT_ROOT", None)
            os.environ.pop("ORCHESTRA_AGENT_CGROUP_REQUIRED", None)
            agent_cgroup_error = "disabled under pytest"
            agent_cgroup_required = False
        else:
            from app.agent_cgroups import apply_controller_subgroup_limits, initialize_agent_cgroup
            agent_cgroup, agent_cgroup_error, agent_cgroup_required = initialize_agent_cgroup()
            try:
                apply_controller_subgroup_limits()
            except Exception as exc:
                logger.warning("controller subgroup cgroup limits skipped: %s", exc)
        app.state.agent_cgroup = str(agent_cgroup) if agent_cgroup else ""
        app.state.agent_cgroup_error = agent_cgroup_error
        app.state.agent_cgroup_required = agent_cgroup_required
        from app.session import validate_auto_compact_window_config
        validate_auto_compact_window_config()
        # Миграция V-576 идёт ДО init_db: тот отказывается стартовать на базе чужой
        # версии, а привести её к нужной — как раз задача миграции. От владельца при
        # этом требуется один рестарт и ни одной команды на остановленной системе.
        from app.startup_migration import migrate_v576
        from app.task_runtime import task_repository_path
        with _timed_startup_phase("migrate_v576"):
            app.state.v576_migration = migrate_v576(database.DB_PATH, task_repository_path())
        with _timed_startup_phase("init_db"):
            init_db()
        from app.routes.system import hydrate_antigravity_quota

        with _timed_startup_phase("hydrate_and_schema"):
            hydrate_antigravity_quota()
            from app.quota_gate import initialize_gate_override
            initialize_gate_override()
            from app import checklists as _checklists
            _checklists.ensure_schema()
            with database._conn() as connection:
                connection.execute("DROP TABLE IF EXISTS task_proposals")
            app.state.turn_usage_timing_schema_columns_added = database.ensure_turn_usage_timing_schema()
        with _timed_startup_phase("owner_activity_backfill"):
            app.state.owner_activity_backfill = _run_once_startup_migration(
                "startup_migration:owner_activity_backfill",
                database.ensure_owner_activity_schema,
                default={"inserted": 0, "scanned": 0, "skipped": True},
            )
        from app.quota_gate import initialize_quota_policy_history
        with _timed_startup_phase("quota_policy_history_backfill"):
            app.state.quota_policy_history_backfill = _run_once_startup_migration(
                "startup_migration:quota_policy_history",
                initialize_quota_policy_history,
                default=0,
            )
        with _timed_startup_phase("v745_quota_history_correction"):
            app.state.v745_quota_history_correction = _run_once_startup_migration(
                "startup_migration:v745_quota_history_correction",
                database.correct_v745_quota_policy_history_effective_from,
                default="skipped",
            )
        # V-621 идёт ДО sync_catalog: тот читает `catalog()`, а до миграции общий файл
        # ещё не несёт `include_scopes` — sync_catalog должен увидеть уже разбитый вид.
        from app.catalog_migration_v621 import migrate_v621
        from app.project_catalog import catalog_path as _project_catalog_path
        with _timed_startup_phase("migrate_v621"):
            app.state.v621_migration = _run_once_startup_migration(
                "startup_migration:v621",
                lambda: migrate_v621(_project_catalog_path()),
                default={"state": "already"},
            )
        # Каталог проектов раньше разметки: она ходит по зарегистрированным scope,
        # а регистрирует их теперь файл `.orchestra/projects.yaml`, а не строка БД.
        from app.tm import sync_catalog
        from app.db import _conn as _database_connection
        with _timed_startup_phase("sync_catalog"):
            with _database_connection() as connection:
                app.state.project_catalog = sync_catalog(connection)
        from app.orchestra_layout import migrate_registered_project_layouts
        with _timed_startup_phase("migrate_registered_project_layouts"):
            layout_migrations = _run_once_startup_migration(
                "startup_migration:project_layouts",
                lambda: migrate_registered_project_layouts(),
                default={},
            )
        app.state.layout_migrations = layout_migrations
        for project_id, result in layout_migrations.items():
            if result.get("status") == "failed":
                logger.error(
                    "project layout migration failed: project=%s code=%s error=%s",
                    project_id,
                    result.get("code", "ORCHESTRA_LAYOUT_GIT_ERROR"),
                    result.get("error", "unknown migration error"),
                )
        global _delivery_recovery_task
        from app.task_runtime import task_runtime_mode, production_runtime
        with task_runtime_mode(production_runtime()) as task_owner:
            app.state.task_runtime = task_owner
            from app.artifacts import cleanup_expired
            with _timed_startup_phase("cleanup_expired"):
                cleanup_expired()
            from app.models import refresh_models, is_proxy_connected
            with _timed_startup_phase("refresh_models"):
                await refresh_models()
            has_model_proxy = bool(os.environ.get("ANTHROPIC_BASE_URL") or os.environ.get("UPSTREAM_API"))
            if is_auth_enabled() and has_model_proxy and not is_proxy_connected():
                async def _proxy_retry_loop():
                    while not is_proxy_connected():
                        await asyncio.sleep(60)
                        await refresh_models()
                        if is_proxy_connected():
                            logger.info("Proxy reconnected, models loaded")
                            break
                asyncio.create_task(_proxy_retry_loop())
            from app import checklists
            with _timed_startup_phase("drop_open_clocks"):
                await asyncio.to_thread(checklists.drop_open_clocks)
            manager.set_defer_restart_wake(True)
            delivery_recovery_task: asyncio.Task | None = None
            mux = None
            always_on_tasks: list[asyncio.Task] = []
            try:
                # The background recovery runs alongside fresh sends. Only
                # dispatches inherited from the previous process can be orphaned.
                from app.message_deliveries import snapshot_pending_dispatches, startup_recovery_scope
                boot_dispatches = await asyncio.to_thread(snapshot_pending_dispatches)
                with _timed_startup_phase("auto_resume_all"):
                    await manager.auto_resume_all()
                from app.routes.tg import resume_dashboard_voice_transcriptions
                with _timed_startup_phase("resume_dashboard_voice_transcriptions"):
                    await resume_dashboard_voice_transcriptions()

                async def _recover_deliveries_background() -> None:
                    try:
                        with _timed_startup_phase("recover_initial_deliveries"):
                            await recover_initial_deliveries()
                        with _timed_startup_phase("recover_message_deliveries"), startup_recovery_scope(boot_dispatches):
                            await recover_message_deliveries()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.error(
                            "Background delivery recovery failed: %s: %s",
                            type(exc).__name__,
                            exc,
                            exc_info=True,
                        )

                from app.fan_barrier import recover_deadlines
                recover_deadlines()
                from app.bootstrap import ensure_bootstrap
                with _timed_startup_phase("ensure_bootstrap"):
                    await ensure_bootstrap()
                from app.bg_jobs import bg_manager
                bg_manager.set_session_manager(manager)
                with _timed_startup_phase("bg_restore_from_db"):
                    await bg_manager.restore_from_db()
                if "pytest" not in _sys.modules:
                    await asyncio.to_thread(_check_killmode_bg_run_compatibility)
                try:
                    from app.db import list_antigravity_quota_wakes
                    if list_antigravity_quota_wakes():
                        from app.limit_wake import sync_antigravity_limit_wakes
                        with _timed_startup_phase("sync_antigravity_limit_wakes"):
                            await sync_antigravity_limit_wakes()
                except Exception as exc:
                    logger.warning("Antigravity quota wake restore failed: %s", exc)
                from app.merge_operations import restore_merge_operations
                with _timed_startup_phase("restore_merge_operations"):
                    await restore_merge_operations()
                from app.task_verification import restore as restore_verifications
                with _timed_startup_phase("restore_verifications"):
                    await restore_verifications()
                if "pytest" not in _sys.modules:
                    with _timed_startup_phase("start_embedded_acp_mux"):
                        mux = await _start_embedded_acp_mux()
                # Only schedule optional work after critical awaited gates. Otherwise a
                # synchronous import or DB read in the first background tick can dominate
                # the time attributed to restore_merge_operations (even with no active rows).
                schedule_message_failure_notice_recovery()
                schedule_file_failure_notice_recovery()
                manager.start_background_tasks()
                # #269: messages accepted while the previous process was restarting. In the background —
                # a delivery runs the agent's turn, and startup must not wait for it.
                schedule_restart_inbox_drain()
                from app import turn_signals
                turn_signals.start_sweeper(manager)
                from app import message_deliveries as _md
                _md.start_sweeper(manager)
                from app.limit_wake import request_marks_refresh
                request_marks_refresh(force=True)  # warm the limit-wake marks off the request path (V-955)
                # TG-мост поднимаем фоном. Замер (.orchestra/tasks/15/research.md): один только импорт
                # app.tg_bridge стоит 4.05 с, из них 3.72 с — aiogram, и всё это время uvicorn не
                # принимает запросы, а nginx отдаёт 502. Старт сервиса был 4.3-13.9 с; для приёма
                # HTTP мост не нужен. Плата: polling TG стартует на несколько секунд позже, и команда
                # из TG в это окно выполнится с задержкой (Telegram её не теряет).
                bridge_task = asyncio.create_task(_start_bridge_background(manager))
                delivery_recovery_task = asyncio.create_task(_recover_deliveries_background())
                _delivery_recovery_task = delivery_recovery_task
                from app.routes.system import _usage_snapshot_loop
                snapshot_task = asyncio.create_task(_usage_snapshot_loop())
                from app.quota_queue import quota_release_loop
                quota_release_task = asyncio.create_task(quota_release_loop())
                from app.runaway_guard import ensure_task as ensure_runaway_guard
                ensure_runaway_guard(app)
                from app.timers import start_scheduler
                from app.outbox import start_outbox_dispatcher
                from app.dreaming import start_dreaming_loop
                always_on_tasks = [
                    start_scheduler(manager), start_outbox_dispatcher(manager), start_dreaming_loop(manager),
                    asyncio.create_task(_wal_checkpoint_loop()),
                ]
                notified = _fdstore.notify_ready()
                if notified:
                    logger.info("systemd readiness published after application startup gates")
                # Older installations retain their tag marker. With the independent
                # guard installed, only its post-readiness HTTP check may promote HEAD.
                if (notified and "pytest" not in _sys.modules
                        and os.environ.get("ORCHESTRA_STARTUP_GUARD") != "1"):
                    try:
                        import subprocess as _sp
                        _repo_root = Path(__file__).resolve().parents[1]
                        with _timed_startup_phase("last_known_good_tag"):
                            _sp.run(
                                ["git", "-C", str(_repo_root), "tag", "-f", "last-known-good", "HEAD"],
                                check=False, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, timeout=5,
                            )
                    except Exception as _tag_exc:
                        logger.debug("last-known-good tag update skipped: %s", _tag_exc)
                manager.schedule_deferred_restart_wakes()
                if canary:
                    canary.start()
                static_files = getattr(app.state, "static_files", None)
                if static_files is not None:
                    always_on_tasks.append(asyncio.create_task(static_files.prewarm()))
                yield
            finally:
                # The manager shields owned sends. Let shutdown settle them at
                # the backend boundary before any new FIFO work can start.
                pause_delivery_runners(True)
                if canary:
                    await canary.stop()
                await manager.cancel_restart_wake_tasks()
                if delivery_recovery_task is not None and not delivery_recovery_task.done():
                    delivery_recovery_task.cancel()
                if delivery_recovery_task is not None:
                    await asyncio.gather(delivery_recovery_task, return_exceptions=True)
                if _delivery_recovery_task is delivery_recovery_task:
                    _delivery_recovery_task = None
                if mux is not None:
                    await mux.close()
                for task in always_on_tasks:
                    task.cancel()
                if always_on_tasks:
                    await asyncio.gather(*always_on_tasks, return_exceptions=True)
                from app.mailbox import stop_wakes
                from app.pulse import stop_probes
                await stop_probes()
                await stop_wakes()
        quota_release_task.cancel()
        await asyncio.gather(quota_release_task, return_exceptions=True)
        await _shutdown_runtime(
            _restart_inbox_drain,
            snapshot_task,
            bridge_task,
        )
    finally:
        release_web_writer_lock(writer_lock)
        app.state.web_writer_lock = None
        if canary and canary.task is None:
            await canary.alarm("startup_failed")


app = FastAPI(title="Orchestra", lifespan=lifespan)
app.state.static_files = VersionedStatic(directory="app/static")
app.mount("/static", app.state.static_files, name="static")

from app.routes.tm import router as tm_router
from app.routes.bg import router as bg_router
from app.routes import workflows
from app.routes.sessions import router as sessions_router
from app.routes.system import router as system_router
from app.routes.tg import router as tg_router
from app.routes.subagent import router as subagent_router
from app.routes.merge_operations import router as merge_operations_router
from app.routes.task_verification import router as task_verification_router
from app.routes.artifacts import router as artifacts_router
from app.routes.attention import router as attention_router
from app.routes.temp_rules import router as temp_rules_router
from app.routes.owner_activity import router as owner_activity_router
from app.routes.skillcache import ENDPOINT as SKILLCACHE_ENDPOINT, router as skillcache_router
app.include_router(tm_router)
app.include_router(bg_router)
app.include_router(workflows.router)
app.include_router(sessions_router)
app.include_router(system_router)
app.include_router(tg_router)
app.include_router(subagent_router)
app.include_router(merge_operations_router)
app.include_router(task_verification_router)
app.include_router(artifacts_router)
app.include_router(attention_router)
app.include_router(temp_rules_router)
app.include_router(owner_activity_router)
app.include_router(skillcache_router)
from app.routes.pulse import router as pulse_router
from app.routes.timers import router as timers_router
from app.routes.inbox import router as inbox_router
from app.routes.outbox import router as outbox_router
from app.routes.approvals import router as approvals_router
from app.routes.dreaming import router as dreaming_router
app.include_router(pulse_router)
app.include_router(timers_router)
app.include_router(inbox_router)
app.include_router(outbox_router)
from app.routes.native_requests import router as native_requests_router
from app.routes.overlay import router as overlay_router
app.include_router(native_requests_router)
app.include_router(overlay_router)
app.include_router(approvals_router)
app.include_router(dreaming_router)


@app.get("/api/health", include_in_schema=False)
async def health():
    return {"status": "ok"}


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    import traceback
    tb = traceback.format_exc()
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {exc}\n{tb}")
    return JSONResponse({"error": f"Internal: {exc}"}, status_code=500)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        from app.mcp_proof import WORKFLOW_ID_HEADER, WORKFLOW_TOKEN_HEADER

        if WORKFLOW_ID_HEADER in request.headers or WORKFLOW_TOKEN_HEADER in request.headers:
            try:
                await workflows.authorize(request)
            except (ValueError, KeyError, TypeError, OSError):
                return JSONResponse({"error": "workflow_grant_denied"}, status_code=403)
            return await call_next(request)
        path = request.url.path
        method = request.method
        internal_request = check_internal_token(request.headers.get("authorization", ""))
        # Older ACP MCP instances may still have a valid session proof after a
        # resume. Enforce the turn boundary at HTTP ingress as well as in stdio.
        sid = request.headers.get("x-orchestra-session-id", "").strip()
        proof = request.headers.get("x-orchestra-mcp-proof", "")
        if path.startswith("/api/") and internal_request and sid:
            from app.db import get_session
            from app.mcp_proof import ACP_MCP_TOKEN_HEADER, check_mcp_proof
            from app.models import antigravity_account_for_model as _antigravity_account_for_model

            acp_token = request.headers.get(ACP_MCP_TOKEN_HEADER, "")
            source = await asyncio.to_thread(get_session, sid)
            source_model = str((source or {}).get("model") or "")
            if acp_token or (source and (
                source_model.startswith("antigravity/") or _antigravity_account_for_model(source_model)
            )):
                from app.routes.system import acp_mcp_turn_active

                if not check_mcp_proof(sid, proof):
                    return JSONResponse({"error": {"code": "mcp_proof_required"}}, status_code=403)
                if not await acp_mcp_turn_active(sid, acp_token, proof_verified=True):
                    return JSONResponse({"error": {"code": "acp_mcp_turn_refused"}}, status_code=403)
        parts = path.split("/")
        if (
            method == "POST"
            and len(parts) == 5
            and parts[1:3] == ["api", "sessions"]
            and parts[3]
            and parts[4] == "merge"
        ):
            error = {
                "code": "MERGE_OPERATION_REQUIRED",
                "message": (
                    "Legacy merge endpoint is disabled; use merge operation-v1. "
                    "No Git mutation was started."
                ),
                "status": 426,
                "retryable": False,
                "request_id": request.headers.get("X-Request-ID") or None,
                "retry_after_seconds": None,
                "outcome_unknown": False,
                "details": {"capability": "operation-v1"},
            }
            return JSONResponse({"result": None, "error": error}, status_code=426)
        # This endpoint authenticates the originating turn or signed bot request itself.
        if method == "POST" and path == SKILLCACHE_ENDPOINT:
            return await call_next(request)
        # Credential-free liveness only on the direct local socket. Proxied
        # requests and every other API route retain normal dashboard auth.
        if (path == "/api/health" and method == "GET" and request.client
                and request.client.host in {"127.0.0.1", "::1"}
                and not any(h in request.headers for h in (
                    "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
                ))):
            return await call_next(request)
        # Internal token bypasses cookie auth — allows MCP subprocess and workers
        # to call the API without a browser session
        if internal_request:
            return await call_next(request)
        if not is_auth_enabled():
            return await call_next(request)
        if not requires_auth(path, method):
            return await call_next(request)
        token = request.cookies.get("session")
        if token and await asyncio.to_thread(validate_session, token):
            return await call_next(request)
        if path.startswith("/api/pulse/"):
            return JSONResponse({"detail": "pulse_owner_required"}, status_code=403)
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/login", status_code=302)


app.add_middleware(RequestCensusMiddleware)
app.add_middleware(AuthMiddleware)
app.add_middleware(BrowserBoundaryMiddleware)
# Статика первой загрузки — 814 КБ против 68 КБ у всех API вместе (#197). Отдавалась
# несжатой: `curl --compressed` возвращал те же 434 627 байт для app.js. gzip даёт 3.7×
# (814 -> 221 КБ), а на канале с ~17% потерь вчетверо меньше байт — это ещё и вчетверо
# меньше шансов поймать обрыв посреди передачи.
# Добавлен ПОСЛЕДНИМ, а значит стоит САМЫМ ВНЕШНИМ (add_middleware делает insert(0)).
# Так и надо: gzip придерживает кадр `http.response.start` до первого куска тела, а
# RequestCensusMiddleware именно на этом кадре читает `content-type`, чтобы отличить
# поток от обычного ответа. Стой gzip внутри — счётчик дренажа узнавал бы о потоке с
# опозданием. Снаружи он сжимает уже посчитанный ответ и ничего не сдвигает.
# SSE не сжимается: DEFAULT_EXCLUDED_CONTENT_TYPES в Starlette 1.1.0 — ('text/event-stream',).
app.add_middleware(GZipMiddleware, minimum_size=MINIMUM_SIZE, compresslevel=COMPRESS_LEVEL)
