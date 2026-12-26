"""Background Jobs — server-side one-shot tasks that survive hibernate."""

import asyncio
import array
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from croniter import croniter

from app.db import (
    get_session,
    bg_save_job, bg_create_job_atomic, bg_claim_trigger, bg_finish_trigger, bg_fail_job,
    bg_cancel_job, bg_cancel_removed_idle, bg_expire_job, bg_update_output, bg_get_active_all,
    bg_expire_overdue, bg_count_active, bg_cancel_by_session,
    bg_reset_stale_triggering, bg_cleanup_old,
    bg_cron_should_fire,
    bg_get_jobs, bg_get_job, bg_fail_job_if_active, bg_replace_job,
    bg_reset_wake_triggering, bg_record_process, bg_record_progress,
    is_sqlite_lock_error, run_write,
)
from app import bg_progress, bg_watchdog
from app.pidfd_exec import pidfd_send_group
from app.runner_client import (
    RunnerClient,
    RunnerConnectionError,
    RunnerRpcError,
    RunnerUnavailableError,
    get_shared_runner_client,
)
from app.session_state import AgentStatus, DeliveryDeferred, require_target
from app.events import InjectedMessage, MessageProvenance
from app.tasks import spawn_supervised

logger = logging.getLogger(__name__)

MAX_JOBS_PER_SCOPE = 50
MAX_TIMEOUT = 86400
DEFAULT_TIMEOUT = 3600
OUTPUT_PROGRESS_INTERVAL = 30
_DB_LOCK_RETRY_ATTEMPTS = 6
_DB_LOCK_RETRY_BASE_DELAY = 0.25
_DB_LOCK_RETRY_MAX_DELAY = 4.0
_SETTLING_RETRY_DELAYS = (0.1, 0.25, 0.5, 1, 2, 4)
_CRON_COMMAND_TIMEOUT_SECONDS = 600
_CRON_COMMAND_MAX_TIMEOUT_SECONDS = 3600
_NO_EXPIRY_TYPES = frozenset({"file", "command", "ssh", "cron", "cron_command"})
# A plain cron only sends the agent a recurring message and never completes, so it is a
# reminder, not a pending result: it must not hold the agent in `waiting` (V-952).
_RECURRING_REMINDER_TYPES = frozenset({bg_watchdog.REMINDER})


def jobs_holding_waiting(session_id: str) -> list[dict]:
    """Active jobs whose completion the agent is still waiting for."""
    return [
        job for job in bg_get_jobs(session_id=session_id, active_only=True)
        if job["type"] not in _RECURRING_REMINDER_TYPES
    ]


async def _run_db_with_lock_retry(
    fn,
    *args,
    attempts: int | None = None,
    base_delay: float | None = None,
    max_delay: float | None = None,
    op_name: str = "",
    job_id: str = "",
    **kwargs,
):
    """Run a synchronous SQLite call off the event loop with bounded async backoff on lock/busy."""
    total_attempts = max(1, _DB_LOCK_RETRY_ATTEMPTS if attempts is None else attempts)
    delay_base = _DB_LOCK_RETRY_BASE_DELAY if base_delay is None else base_delay
    delay_cap = _DB_LOCK_RETRY_MAX_DELAY if max_delay is None else max_delay
    label = op_name or getattr(fn, "__name__", "db_op")
    for attempt in range(1, total_attempts + 1):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            if not is_sqlite_lock_error(exc) or attempt >= total_attempts:
                raise
            delay = min(delay_cap, delay_base * (2 ** (attempt - 1)))
            logger.warning(
                "bg_job %s: transient SQLite lock in %s (attempt %d/%d), retrying in %.2fs: %s",
                job_id or "-",
                label,
                attempt,
                total_attempts,
                delay,
                exc,
            )
            await asyncio.sleep(delay)


async def _try_best_effort_db_write(
    fn,
    *args,
    job_id: str = "",
    op_name: str = "",
    **kwargs,
) -> bool:
    """Run a best-effort telemetry DB write off the event loop; skip tick on SQLite lock/busy."""
    label = op_name or getattr(fn, "__name__", "db_write")
    try:
        await asyncio.to_thread(fn, *args, **kwargs)
        return True
    except Exception as exc:
        if is_sqlite_lock_error(exc):
            logger.warning(
                "bg_job %s: skipping telemetry write %s due to SQLite lock: %s",
                job_id or "-",
                label,
                exc,
            )
            return False
        raise
_PIDFD_EXEC = str(Path(__file__).with_name("pidfd_exec.py"))
_PIDFD_HANDSHAKE_TIMEOUT = 5
_PIDFD_TERM_GRACE = 3
_PIDFD_KILL_GRACE = 2
_PIDFD_POLL_INTERVAL = 0.05
_RUNNER_POLL_INTERVAL = 0.05
_RUNNER_UNAVAILABLE_DEAD_GRACE_S = 2.0


def runner_bg_run_enabled() -> bool:
    """Return True when `run` background jobs execute via orchestra-runner.service."""
    return os.environ.get("ORCHESTRA_RUNNER_BG_RUN", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _runner_job_id(job_id: str) -> str:
    return job_id if job_id.startswith("bg:") else f"bg:{job_id}"


def _is_runner_process(process: dict | None) -> bool:
    return (
        isinstance(process, dict)
        and process.get("executor") == "runner"
        and bool(process.get("runner_job_id"))
    )

_SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=accept-new",
]


def _resolve_cron_command_timeout(timeout: int | float | None) -> int | float:
    if timeout is None:
        return _CRON_COMMAND_TIMEOUT_SECONDS
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not (1 <= timeout <= _CRON_COMMAND_MAX_TIMEOUT_SECONDS)
    ):
        raise ValueError(
            f"command_timeout_seconds must be between 1 and {_CRON_COMMAND_MAX_TIMEOUT_SECONDS}"
        )
    return int(timeout) if isinstance(timeout, float) and timeout.is_integer() else timeout


def _validate_regex(
    config: dict, field: str = "pattern", *, required: bool = True,
) -> str | None:
    value = config.get(field, "")
    if not value:
        return f"{field} is required" if required else None
    try:
        re.compile(value)
    except re.error as error:
        label = "regex pattern" if field == "pattern" else field
        return f"invalid {label}: {error}"
    return None


def _validate_config(job_type: str, config: dict) -> str | None:
    if job_type == "timer":
        delay = config.get("delay_seconds")
        if not isinstance(delay, (int, float)) or delay <= 0:
            return "delay_seconds must be a positive number"
    elif job_type == "file":
        if not config.get("path"):
            return "path is required"
        return _validate_regex(config)
    elif job_type == "command":
        if not config.get("command"):
            return "command is required"
        error = _validate_regex(config)
        if error:
            return error
        interval = config.get("interval_seconds", 60)
        if not isinstance(interval, (int, float)) or interval < 5:
            return "interval_seconds must be >= 5"
    elif job_type == "ssh":
        if not config.get("command"):
            return "command is required"
        if not config.get("host"):
            return "host is required"
        return _validate_regex(config)
    elif job_type == "run":
        if not config.get("command"):
            return "command is required"
        if "progress" in config:
            error = bg_progress.validate_config(config["progress"])
            if error:
                return error
        return _validate_regex(config, "success_pattern", required=False)
    elif job_type == "merge":
        if not isinstance(config.get("operation_id"), str) or not config["operation_id"].strip():
            return "operation_id is required"
    elif job_type in ("cron", "cron_command"):
        expr = config.get("cron_expr", "")
        if not expr:
            return "cron_expr is required"
        if not croniter.is_valid(expr):
            return f"invalid cron expression: {expr!r}"
        if job_type == "cron_command":
            if not config.get("command"):
                return "command is required"
            error = _validate_regex(config)
            if error:
                return error
            if "command_timeout_seconds" in config and config["command_timeout_seconds"] is not None:
                try:
                    _resolve_cron_command_timeout(config["command_timeout_seconds"])
                except ValueError as exc:
                    return str(exc)
    elif job_type == "idle":
        return ("job type 'idle' was removed: the platform itself tells the parent when a "
                "worker's turn ends without a report")
    else:
        return f"unknown job type: {job_type}"
    return None


def _extract_pidfd(data: bytes, ancillary: list[tuple[int, int, bytes]]) -> int:
    received: list[int] = []
    for level, kind, payload in ancillary:
        if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
            continue
        rights = array.array("i")
        rights.frombytes(payload[:len(payload) - len(payload) % rights.itemsize])
        received.extend(rights)
    if data != b"P":
        for fd in received:
            os.close(fd)
        detail = data.decode(errors="replace") or "EOF"
        raise RuntimeError(f"pidfd exec handshake failed: {detail}")
    if len(received) != 1:
        for fd in received:
            os.close(fd)
        raise RuntimeError(f"pidfd exec handshake received {len(received)} fds")
    return received[0]


async def _recv_pidfd(control: socket.socket) -> int:
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    fd_size = array.array("i").itemsize
    received_pidfd = None

    def receive() -> None:
        nonlocal received_pidfd
        try:
            data, ancillary, _flags, _address = control.recvmsg(
                256,
                socket.CMSG_SPACE(fd_size),
                socket.MSG_CMSG_CLOEXEC,
            )
            received_pidfd = _extract_pidfd(data, ancillary)
        except BlockingIOError:
            return
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
        else:
            if not future.done():
                future.set_result(received_pidfd)
        finally:
            if future.done():
                loop.remove_reader(control.fileno())

    control.setblocking(False)
    loop.add_reader(control.fileno(), receive)
    try:
        return await future
    except BaseException:
        # A ready callback can receive the fd just before cancellation wins the
        # awaiting task's next step, even after set_result(). Ownership stays here.
        if received_pidfd is not None:
            os.close(received_pidfd)
        raise
    finally:
        loop.remove_reader(control.fileno())


async def _spawn_bg_process(
    command: str | list[str],
    *,
    shell: bool,
    **kwargs,
) -> asyncio.subprocess.Process:
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    proc = None
    pidfd = None
    try:
        mode = "shell" if shell else "argv"
        target = [command] if shell else list(command)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            _PIDFD_EXEC,
            str(child.fileno()),
            mode,
            *target,
            pass_fds=(child.fileno(),),
            start_new_session=True,
            **kwargs,
        )
        child.close()
        pidfd = await asyncio.wait_for(
            _recv_pidfd(parent), timeout=_PIDFD_HANDSHAKE_TIMEOUT,
        )
        if not pidfd_send_group(pidfd, 0):
            raise RuntimeError("pidfd process group disappeared before exec ACK")
        proc._orchestra_pidfd = pidfd
        pidfd = None
        try:
            await asyncio.get_running_loop().sock_sendall(parent, b"A")
        except BaseException:
            parent.close()
            await _kill_proc(proc)
            raise
        return proc
    except BaseException:
        if pidfd is not None:
            os.close(pidfd)
        if proc is not None and getattr(proc, "_orchestra_pidfd", None) is None:
            child.close()
            parent.close()
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                logger.error(
                    "pidfd exec shim pid=%s did not exit after handshake failure",
                    proc.pid,
                )
        raise
    finally:
        child.close()
        parent.close()


def _process_start_ticks(pid: int) -> str:
    """Kernel start time of `pid` (field 22 of /proc/<pid>/stat); "" when it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return ""
    return stat.rpartition(")")[2].split()[19]


async def _reap_orphan_run(process: dict | None) -> str:
    """Stop the process group a previous Orchestra generation left behind (V-915).

    systemd runs us with KillMode=process, so when the old process dies without reaching
    `BgJobManager.shutdown` (SIGKILL after a stalled stop) its run jobs' children live on
    with their stdout pipe cut. Their result can never be collected, so the only honest
    state for the job is "interrupted" with the process gone, not a second copy racing a
    restarted command. Identity is checked first: the leader must be the same process
    (start time) or gone with its group still alive (a pid is never reused while it is
    still a pgid).
    """
    if not process:
        return "процесс не был записан (задание создано старой версией)"
    pid = int(process.get("pid") or 0)
    if pid <= 1:
        return "процесс не был записан"
    ticks = _process_start_ticks(pid)
    if ticks and ticks != process.get("start"):
        return f"pid {pid} уже принадлежит другому процессу — не трогали"
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return f"процесса (pid {pid}) уже нет"
    except PermissionError:
        return f"pid {pid}: нет прав остановить группу"
    for sig, grace in ((signal.SIGTERM, _PIDFD_TERM_GRACE), (signal.SIGKILL, _PIDFD_KILL_GRACE)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            await asyncio.sleep(_PIDFD_POLL_INTERVAL)
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                return f"осиротевший процесс (pid {pid}) найден живым и остановлен"
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return f"осиротевший процесс (pid {pid}) найден живым и остановлен"
    return f"осиротевший процесс (pid {pid}) НЕ удалось остановить"


# V-919: a run job writes its output and exit code to files, so its process outlives an
# Orchestra restart (KillMode=process) and the next generation adopts it instead of
# reporting INTERRUPTED. The outer shell records the inner command's code and exits with it.
_RUN_WRAPPER = (
    'rc_file=$1; shift; "$@"; rc=$?; '
    'printf "%s\\n" "$rc" > "$rc_file.tmp" && mv -f "$rc_file.tmp" "$rc_file"; exit $rc'
)
_RUN_TAIL_BYTES = 256 * 1024
_RUN_TAIL_LINES = 300
_ADOPT_POLL_INTERVAL = 0.5


def _run_files(job_id: str) -> tuple[Path, Path]:
    from app import db
    root = Path(db.DB_PATH).parent / "bg_runs"
    return root / f"{job_id}.out", root / f"{job_id}.rc"


def _unlink_run_files(process: dict | None) -> None:
    for key in ("out", "rc"):
        if process and process.get(key):
            Path(process[key]).unlink(missing_ok=True)


def _prepare_run_paths(out_path: Path, rc_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rc_path.unlink(missing_ok=True)


def _validate_success_file(success_file: str, success_pattern: str) -> str:
    try:
        if not os.path.isfile(success_file) or os.path.getsize(success_file) == 0:
            return f"Required output artifact is missing or empty: {success_file}"
        with open(success_file, encoding="utf-8", errors="replace") as fh:
            artifact = fh.read()
        if success_pattern and re.search(success_pattern, artifact) is None:
            return (
                f"Required output artifact does not match success pattern: "
                f"{success_file}"
            )
    except OSError as e:
        return f"Cannot validate output artifact {success_file}: {e}"
    return ""


def _read_run_tail(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - _RUN_TAIL_BYTES))
            data = fh.read()
    except OSError:
        return ""
    return "".join(data.decode(errors="replace").splitlines(True)[-_RUN_TAIL_LINES:])


def _read_run_rc(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _run_leader_alive(process: dict) -> bool:
    """The recorded leader still runs: same start time and not a zombie."""
    pid = int(process.get("pid") or 0)
    if pid <= 1:
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return False
    return fields[19] == process.get("start") and fields[0] not in ("Z", "X")


async def _cleanup_pidfd_group(proc: asyncio.subprocess.Process) -> None:
    pidfd = getattr(proc, "_orchestra_pidfd", None)
    if pidfd is None:
        raise RuntimeError(f"process pid={proc.pid} has no stable pidfd identity")
    proc._orchestra_pidfd = None
    try:
        alive = pidfd_send_group(pidfd, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + _PIDFD_TERM_GRACE
        while alive and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(_PIDFD_POLL_INTERVAL)
            alive = pidfd_send_group(pidfd, 0)
        if alive:
            pidfd_send_group(pidfd, signal.SIGKILL)
            deadline = asyncio.get_running_loop().time() + _PIDFD_KILL_GRACE
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(_PIDFD_POLL_INTERVAL)
                if not pidfd_send_group(pidfd, 0):
                    break
            else:
                raise RuntimeError(f"process group for pid={proc.pid} survived SIGKILL")
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=2)
        except asyncio.TimeoutError:
            logger.warning("process leader pid=%s was not reaped after group exit", proc.pid)
    finally:
        os.close(pidfd)


async def _kill_proc(proc: asyncio.subprocess.Process) -> None:
    cleanup = getattr(proc, "_orchestra_cleanup_task", None)
    if cleanup is None:
        cleanup = asyncio.create_task(_cleanup_pidfd_group(proc))
        proc._orchestra_cleanup_task = cleanup
    await asyncio.shield(cleanup)


async def _cleanup_cancelled_spawn(spawn: asyncio.Task) -> None:
    proc = await spawn
    await _kill_proc(proc)


async def _await_owned_spawn(spawn: asyncio.Task) -> asyncio.subprocess.Process:
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # Keep an owner even if cancellation interrupts the second await too.
        cleanup = spawn_supervised(
            _cleanup_cancelled_spawn(spawn), "cancelled process spawn cleanup",
        )
        await asyncio.shield(cleanup)
        raise


def _orphan_session_stats(session_id: int) -> tuple[int, float]:
    """Return process count and oldest process age for a finished job's session."""
    try:
        with open("/proc/uptime", encoding="ascii") as fh:
            uptime = float(fh.read().split()[0])
        clock_ticks = os.sysconf("SC_CLK_TCK")
        entries = os.scandir("/proc")
    except (OSError, ValueError) as e:
        logger.warning(
            "bg_job: orphan observation unavailable error=%s:%s",
            type(e).__name__, e,
        )
        return 0, 0.0

    count = 0
    oldest_age = 0.0
    with entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                with open(
                    f"/proc/{entry.name}/stat", encoding="utf-8", errors="replace",
                ) as fh:
                    stat = fh.read()
                fields = stat[stat.rfind(")") + 2:].split()
                if int(fields[3]) != session_id:
                    continue
                age = max(0.0, uptime - int(fields[19]) / clock_ticks)
            except (OSError, ValueError, IndexError):
                continue  # /proc entries routinely disappear during the scan
            count += 1
            oldest_age = max(oldest_age, age)
    return count, oldest_age


async def _communicate_cron_command(
    proc: asyncio.subprocess.Process,
    timeout: int | float | None = None,
) -> tuple[bytes, bytes]:
    effective_timeout = _resolve_cron_command_timeout(timeout)
    return await asyncio.wait_for(
        proc.communicate(),
        timeout=effective_timeout,
    )


class BgJobManager:
    def __init__(
        self,
        *,
        runner_client: RunnerClient | None = None,
        socket_path: str | Path | None = None,
    ):
        self._tasks: dict[str, asyncio.Task] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._runner_jobs: dict[str, str] = {}
        self._workflows: dict[str, str] = {}
        self._runner_client: RunnerClient | None = runner_client
        self._runner_socket_path: str | Path | None = socket_path
        self._runner_client_is_shared: bool = False
        self._session_manager = None
        # A cancellation invalidates any in-flight watchdog snapshot. A single
        # token covers bulk cancellation even when the displayed job list is capped.
        self._cancel_epoch = object()
        self._shutting_down = False
        self.watchdog = bg_watchdog.BackgroundWatchdog(self)

    def set_session_manager(self, mgr) -> None:
        self._session_manager = mgr

    def _get_runner_client(self) -> RunnerClient:
        if self._runner_client is not None:
            if not self._runner_client_is_shared:
                return self._runner_client
            client = get_shared_runner_client()
            self._runner_client = client
            return client
        if self._runner_socket_path is not None:
            self._runner_client = RunnerClient(socket_path=self._runner_socket_path)
            self._runner_client_is_shared = False
            return self._runner_client
        self._runner_client = get_shared_runner_client()
        self._runner_client_is_shared = True
        return self._runner_client

    @staticmethod
    def _row_process(row: dict | None) -> dict | None:
        if not isinstance(row, dict):
            return None
        try:
            cfg = json.loads(row.get("config") or "{}")
        except (TypeError, ValueError):
            return None
        proc = cfg.get("_process") if isinstance(cfg, dict) else None
        return proc if isinstance(proc, dict) else None

    async def _kill_runner_job(
        self,
        runner_job_id: str,
        *,
        sig: str | int = "SIGTERM",
        grace_s: float = _PIDFD_TERM_GRACE,
        raise_on_error: bool = False,
    ) -> None:
        try:
            client = self._get_runner_client()
            await client.bg_kill(runner_job_id, signal=sig, grace_s=grace_s)
        except RunnerRpcError as exc:
            if exc.is_unknown_job:
                logger.debug("bg_job runner kill: %s already unknown", runner_job_id)
                return
            if raise_on_error:
                raise
            logger.warning("bg_job runner kill failed for %s: %s", runner_job_id, exc)
        except (RunnerUnavailableError, RunnerConnectionError) as exc:
            if raise_on_error:
                raise
            logger.warning("bg_job runner kill unavailable for %s: %s", runner_job_id, exc)

    @staticmethod
    def _job_env(agent_workload: bool, env: dict) -> dict:
        """Environment of a job process; agent workloads must have their cgroup (V-915)."""
        if agent_workload:
            env["ORCHESTRA_AGENT_WORKLOAD"] = "1"
            cgroup = os.environ.get("ORCHESTRA_AGENT_JOB_CGROUP", "")
            if not cgroup and os.environ.get("ORCHESTRA_AGENT_CGROUP_REQUIRED") != "1":
                logger.warning("starting run job without agent cgroup isolation")
            elif not cgroup or not (Path(cgroup) / "cgroup.procs").exists():
                raise RuntimeError("delegated agent job cgroup is unavailable; job remains queued")
            else:
                env["ORCHESTRA_AGENT_CGROUP"] = cgroup
        else:
            env.pop("ORCHESTRA_AGENT_WORKLOAD", None)
            env.pop("ORCHESTRA_AGENT_CGROUP", None)
        return env

    async def _spawn_managed_process(self, job_id, command, *, shell, **kwargs):
        """Register a process or kill it if the owner is cancelled during spawn."""
        kwargs["env"] = self._job_env(
            kwargs.pop("agent_workload", False), dict(kwargs.pop("env", os.environ)),
        )
        spawn_task = asyncio.create_task(
            _spawn_bg_process(command, shell=shell, **kwargs)
        )
        proc = await _await_owned_spawn(spawn_task)
        self._procs[job_id] = proc
        return proc

    async def create(self, job_type: str, config: dict, message: str,
                     target_session_id: str, target_name: str, target_scope: str,
                     created_by: str, timeout_seconds: int = DEFAULT_TIMEOUT,
                     replace_key: str = "", creator_session_id: str = "",
                     idempotency_key: str = "", target_session: dict | None = None,
                     review_check: dict | None = None) -> dict:
        # The progress record is written only by the platform sampler, never by a caller.
        config = {key: value for key, value in config.items() if key not in {"_progress", "_creator_session_id", "_wake_started"}}
        from app.antigravity_acp import is_consumer_model
        target = (
            target_session
            if target_session is not None
            else await _run_db_with_lock_retry(get_session, target_session_id, op_name="get_session")
        )
        if target and is_consumer_model(target.get("model")):
            ordinary_timer = job_type == "timer" and not config.get("action")
            if creator_session_id != target_session_id or (
                job_type not in {"run", "file", "merge", "cron", "cron_command"} and not ordinary_timer
            ):
                return {"error": "antigravity_interactive_only: only own one-shot or cron jobs permitted"}
        if creator_session_id:
            config["_creator_session_id"] = creator_session_id
        if job_type != "run" and "progress" in config:
            return {"error": "progress is supported only for run jobs"}
        err = _validate_config(job_type, config)
        if err:
            return {"error": err}
        if job_type == "cron_command" and "command_timeout_seconds" in config:
            if config["command_timeout_seconds"] is None:
                config.pop("command_timeout_seconds", None)
            else:
                config["command_timeout_seconds"] = _resolve_cron_command_timeout(
                    config["command_timeout_seconds"]
                )
        merge_operation_id = ""
        if job_type == "merge":
            from app.merge_operations import get_operation_record

            merge_operation_id = config["operation_id"]
            record = await asyncio.to_thread(get_operation_record, merge_operation_id)
            if not record or record["scope"] != target_scope:
                return {"error": "merge operation not found in target scope"}

        now = datetime.now(timezone.utc)
        no_expiry = job_type in _NO_EXPIRY_TYPES and timeout_seconds <= 0
        if no_expiry:
            config = {**config, "no_expiry": True}
            expires_at = (now + timedelta(days=36500)).isoformat()
        else:
            if job_type == "timer":
                # A timer lives until it fires: any delay is allowed, and its expiry must
                # never precede trigger_at (an 8-day cap made long timers silently dead).
                timeout_seconds = max(
                    min(max(timeout_seconds, 1), MAX_TIMEOUT),
                    int(config["delay_seconds"]) + 3600,
                )
            else:
                timeout_seconds = max(1, min(timeout_seconds, MAX_TIMEOUT))
            expires_at = (now + timedelta(seconds=timeout_seconds)).isoformat()

        job_id = f"bg-{uuid4().hex[:10]}"
        trigger_at = None
        if job_type == "timer":
            trigger_at = (now + timedelta(seconds=config["delay_seconds"])).isoformat()

        norm_idem_key = str(idempotency_key or "").strip()
        stored_config = {**config, "replace_key": replace_key} if replace_key else config
        job = {
            "id": job_id, "type": job_type, "config": json.dumps(stored_config),
            "message": message, "target_session_id": target_session_id,
            "target_name": target_name, "target_scope": target_scope,
            "created_by_name": created_by, "status": "active",
            "expires_at": expires_at,
            "trigger_at": trigger_at, "created_at": now.isoformat(),
            "last_output": "",
            "idempotency_key": norm_idem_key or None,
        }
        outcome = await run_write(
            bg_create_job_atomic,
            job,
            max_jobs_per_scope=MAX_JOBS_PER_SCOPE,
            replace_key=replace_key,
            idempotency_key=norm_idem_key,
            merge_operation_id=merge_operation_id,
            review_check=review_check,
        )
        status = outcome["status"]
        if status == "deduplicated":
            existing = outcome["existing"]
            try:
                existing_cfg = json.loads(existing.get("config") or "{}")
            except (TypeError, ValueError):
                existing_cfg = {}
            return {
                "id": existing["id"],
                "type": existing["type"],
                "status": existing["status"],
                "config": existing_cfg,
                "target_name": existing["target_name"],
                "target_scope": existing["target_scope"],
                "timeout_seconds": timeout_seconds,
                "expires_at": existing.get("expires_at"),
                "trigger_at": existing.get("trigger_at"),
                "deduplicated": True,
            }
        if status == "conflict":
            return {
                "error": outcome["error"],
                "existing_id": outcome.get("existing_id"),
                "_http_status": outcome.get("http_status", 409),
            }
        if status == "review_replay":
            existing = outcome["existing"]
            return {"id": existing["id"], "type": "run", "status": existing["status"]}
        if status == "merge_replay":
            existing = outcome["existing"]
            return {"id": existing["id"], "type": "merge", "status": existing["status"]}
        if status == "error":
            result = {"error": outcome["error"]}
            if outcome.get("http_status") and outcome["http_status"] != 400:
                result["_http_status"] = outcome["http_status"]
            return result

        replaced_ids = outcome.get("replaced_ids") or []
        if replaced_ids:
            self._cancel_epoch = object()
            for replaced_id in replaced_ids:
                previous = self._tasks.pop(replaced_id, None)
                if previous and not previous.done():
                    previous.cancel()

        self._start_task(job_id, job_type, stored_config, message, target_session_id,
                         target_name, target_scope, timeout_seconds,
                         trigger_at)
        logger.info(f"bg_job created: {job_id} type={job_type} target={target_name}")
        return {
            "id": job_id,
            "type": job_type,
            "status": "active",
            "config": stored_config,
            "target_name": target_name,
            "target_scope": target_scope,
            "timeout_seconds": timeout_seconds,
            "expires_at": expires_at,
            "trigger_at": trigger_at,
        }

    def _start_task(self, job_id, job_type, config, message, target_session_id,
                    target_name, target_scope, timeout, trigger_at=None):
        if job_type == "run" and config.get("workflow_run_id"):
            self._workflows[job_id] = config["workflow_run_id"]
        watch_timeout = None if config.get("no_expiry") else timeout
        if job_type == "timer":
            delay = config["delay_seconds"]
            if trigger_at:
                remaining = (datetime.fromisoformat(trigger_at) - datetime.now(timezone.utc)).total_seconds()
                delay = max(0, remaining)
            if config.get("action") == "wake_subscription_limited":
                coro = self._run_wake_timer(job_id, delay, config)
            else:
                coro = self._run_timer(job_id, delay, message, target_name, target_scope)
        elif job_type == "file":
            coro = self._run_file_watch(job_id, config["path"], config["pattern"],
                                        message, target_name, target_scope, watch_timeout)
        elif job_type == "command":
            interval = max(5, config.get("interval_seconds", 60))
            coro = self._run_command_watch(job_id, config["command"], config["pattern"],
                                          interval, message, target_name, target_scope,
                                          watch_timeout)
        elif job_type == "ssh":
            coro = self._run_ssh_watch(job_id, config["host"], config["command"],
                                       config["pattern"], message, target_name, target_scope,
                                       watch_timeout)
        elif job_type == "run" and (config.get("_process") or {}).get("rc"):
            coro = self._adopt_run(job_id, config["_process"], message, target_name,
                                   target_scope, timeout,
                                   success_file=config.get("success_file"),
                                   success_pattern=config.get("success_pattern", ""),
                                   progress=config.get("progress"), host=config.get("host"),
                                   cwd=config.get("cwd"),
                                   agent_workload=bool(config.get("agent_workload")))
        elif job_id in self._workflows:
            coro = self._run_exec_runner(job_id, config["command"], message, target_name,
                                         target_scope, timeout, cwd=config["cwd"], agent_workload=True)
        elif job_type == "run":
            host = config.get("host")
            coro = self._run_exec(job_id, config["command"], message, target_name,
                                  target_scope, timeout, host=host,
                                  cwd=config.get("cwd"),
                                  success_file=config.get("success_file"),
                                  success_pattern=config.get("success_pattern", ""),
                                  agent_workload=bool(config.get("agent_workload")),
                                  progress=config.get("progress"))
        elif job_type == "merge":
            coro = self._run_merge_watch(job_id, config["operation_id"], message,
                                         target_name, target_scope, timeout)
        elif job_type == "cron":
            coro = self._run_cron(job_id, config["cron_expr"], message,
                                  target_name, target_scope, watch_timeout)
        elif job_type == "cron_command":
            cron_kwargs = {
                "command": config["command"],
                "pattern": config["pattern"],
            }
            if config.get("command_timeout_seconds") is not None:
                try:
                    cron_kwargs["command_timeout_seconds"] = _resolve_cron_command_timeout(
                        config["command_timeout_seconds"]
                    )
                except ValueError as exc:
                    logger.warning(
                        "bg_job %s: ignoring invalid command_timeout_seconds=%r (%s); using default %ss",
                        job_id,
                        config.get("command_timeout_seconds"),
                        exc,
                        _CRON_COMMAND_TIMEOUT_SECONDS,
                    )
            coro = self._run_cron(
                job_id, config["cron_expr"], message,
                target_name, target_scope, watch_timeout,
                **cron_kwargs,
            )
        else:
            return
        task = spawn_supervised(coro, f"наблюдатель фоновой задачи {job_id}")
        self._tasks[job_id] = task
        task.add_done_callback(
            lambda finished: (
                self._tasks.pop(job_id, None)
                if self._tasks.get(job_id) is finished
                else None
            )
        )

    async def _finish_workflow(self, job_id, status, row=None):
        run_id = self._workflows.pop(job_id, None)
        if not run_id and row and row.get("type") == "run":
            run_id = json.loads(row["config"]).get("workflow_run_id")
        if run_id:
            from app.workflow_runs import finish
            try:
                await finish(run_id, job_id, status)
            except Exception:
                logger.exception("workflow finalization failed: %s", job_id)

    async def cancel(self, job_id: str) -> dict:
        row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
        ok = await _run_db_with_lock_retry(bg_cancel_job, job_id, job_id=job_id)
        if not ok:
            return {"error": "job not found or not active"}
        self._cancel_epoch = object()
        task = self._tasks.pop(job_id, None)
        if task and not task.done():
            task.cancel()
        await self._finish_workflow(job_id, "cancelled", row)
        proc = self._procs.pop(job_id, None)
        if proc:
            await _kill_proc(proc)
        else:
            runner_job_id = self._runner_jobs.pop(job_id, None)
            process = self._row_process(row)
            if not runner_job_id and _is_runner_process(process):
                runner_job_id = str(process["runner_job_id"])
            if runner_job_id:
                await self._kill_runner_job(runner_job_id)
            if _is_runner_process(process):
                await asyncio.to_thread(_unlink_run_files, process)
        if row.get("type") == "run":
            await self._interrupt_run_notify(
                job_id, row.get("message") or "Background run", row.get("target_name") or "?",
                row.get("target_scope") or "",
                reason="Отменён вызывающим агентом; повторный запуск не выполнялся.",
                output=row.get("last_output") or "", cancelled=True,
            )
        return {"ok": True}

    async def cancel_by_session(self, session_id: str) -> None:
        active = await _run_db_with_lock_retry(
            bg_get_jobs, session_id=session_id, active_only=True, op_name="bg_get_jobs",
        )
        job_ids = [j["id"] for j in active]
        cancelled_count = await _run_db_with_lock_retry(
            bg_cancel_by_session, session_id, op_name="bg_cancel_by_session",
        )
        if cancelled_count:
            self._cancel_epoch = object()
        for jid in job_ids:
            task = self._tasks.pop(jid, None)
            if task and not task.done():
                task.cancel()
            proc = self._procs.pop(jid, None)
            row = next((job for job in active if job["id"] == jid), {})
            await self._finish_workflow(jid, "cancelled", row)
            if proc:
                await _kill_proc(proc)
            else:
                runner_job_id = self._runner_jobs.pop(jid, None)
                process = self._row_process(row)
                if not runner_job_id and _is_runner_process(process):
                    runner_job_id = str(process["runner_job_id"])
                if runner_job_id:
                    await self._kill_runner_job(runner_job_id)
                if _is_runner_process(process):
                    await asyncio.to_thread(_unlink_run_files, process)
            if row.get("type") == "run":
                await self._report_undelivered_job(
                    jid, row.get("target_name") or "?", row.get("target_scope") or "",
                    "target session stopped while its run job was active",
                )
        if cancelled_count:
            logger.info(f"bg_jobs: cancelled {cancelled_count} jobs for session {session_id}")

    def _run_owned(self, job_id):
        task = self._tasks.get(job_id)
        proc = self._procs.get(job_id)
        return ((task is not None and not task.done())
                or (proc is not None and proc.returncode is None)
                or job_id in self._runner_jobs)

    async def _recover_missing_run(self, job_id):
        # The worker thread may return an active row after cancellation has
        # already committed. Check on the loop, without yielding before adoption.
        epoch = self._cancel_epoch
        row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id)
        if (epoch is not self._cancel_epoch or not row or row["status"] != "active"
                or self._shutting_down or self._run_owned(job_id)):
            return
        config = json.loads(row["config"])
        process = self._row_process(row) or {}
        if not process and (runner_bg_run_enabled() or config.get("workflow_run_id")):
            # Spawn may have succeeded before bg_record_process. Observe the
            # deterministic runner handle, never submit the command again.
            out, rc = _run_files(job_id)
            process = {"executor": "runner", "runner_job_id": _runner_job_id(job_id),
                       "out": str(out), "rc": str(rc)}
            config["_process"] = process
        if process.get("rc") and process.get("out"):
            remaining = (datetime.fromisoformat(row["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
            self._start_task(job_id, "run", config, row["message"], row["target_session_id"],
                             row["target_name"], row["target_scope"], max(0, remaining))
            return
        if _is_runner_process(process) or await asyncio.to_thread(_run_leader_alive, process):
            return
        if epoch is not self._cancel_epoch or self._shutting_down or self._run_owned(job_id):
            return
        reason = "The run watcher stopped without a result. The command was not restarted."
        await self._interrupt_run_notify(
            job_id, row["message"], row["target_name"], row["target_scope"], reason=reason,
            lost_watcher=True,
        )

    async def recover_active_jobs(self) -> None:
        """Recover and re-adopt active background jobs after restart."""
        await self.restore_from_db()

    async def restore_from_db(self) -> None:
        self._shutting_down = False
        previous_waits = getattr(self._session_manager, "_waiting_before_restart", ())
        await _run_db_with_lock_retry(bg_watchdog.recover_notifications, previous_waits)
        if previous_waits:
            self._session_manager._waiting_before_restart = set()
        legacy_idle = bg_cancel_removed_idle()
        if legacy_idle:
            logger.info("bg_jobs: cancelled %s legacy idle watches (type removed)", legacy_idle)
        cleaned = bg_cleanup_old(24)
        if cleaned:
            logger.info(f"bg_jobs: cleaned up {cleaned} old terminated jobs")
        wake_reset_ids = bg_reset_wake_triggering()
        if wake_reset_ids:
            logger.info(
                "bg_jobs: reset %s interrupted wake jobs",
                len(wake_reset_ids),
            )
        expired_ids = await _run_db_with_lock_retry(bg_expire_overdue)
        for jid in expired_ids:
            task = self._tasks.pop(jid, None)
            if task and not task.done():
                task.cancel()
            row = bg_get_job(jid)
            if row and row.get("type") != "run":
                await self._job_ended(jid, "expired")
            if row and row.get("type") == "run":
                await self._finish_workflow(jid, "failed", row)
                process = self._row_process(row)
                if _is_runner_process(process):
                    await self._kill_runner_job(str(process["runner_job_id"]))
                else:
                    await _reap_orphan_run(process)
                _unlink_run_files(process)
                timeout = max(
                    1,
                    (datetime.fromisoformat(row["expires_at"])
                     - datetime.fromisoformat(row["created_at"])).total_seconds(),
                )
                await self._expire_notify(
                    jid, row["message"], row["target_name"], row["target_scope"],
                    timeout, row.get("last_output") or "", already_expired=True,
                )
        reset_ids = bg_reset_stale_triggering()
        if reset_ids:
            logger.info(f"bg_jobs: reset {len(reset_ids)} stale triggering jobs")
        interrupted_delivery = set(reset_ids)
        active = bg_get_active_all()

        runner_jobs_map: dict[str, dict] = {}
        runner_instance_id = ""
        needs_runner_list = any(
            row.get("type") == "run"
            and row.get("status") == "active"
            and (runner_bg_run_enabled() or _is_runner_process(self._row_process(row))
                 or "workflow_run_id" in row["config"])
            for row in active
        )
        if needs_runner_list:
            try:
                client = self._get_runner_client()
                listed = await client.bg_list()
                runner_instance_id = str(listed.get("instance_id") or client.instance_id or "")
                for item in listed.get("jobs") or []:
                    if isinstance(item, dict) and item.get("job_id"):
                        runner_jobs_map[str(item["job_id"])] = item
            except (RunnerUnavailableError, RunnerConnectionError, RunnerRpcError) as exc:
                logger.warning("bg_jobs: runner bg/list unavailable during restore_from_db: %s", exc)

        restored = 0
        for row in active:
            if row["id"] in self._tasks:
                continue
            if row["status"] != "active":
                continue
            config = json.loads(row["config"])
            if row["type"] == "run" and config.get("workflow_run_id"):
                self._workflows[row["id"]] = config["workflow_run_id"]
            if row["type"] == "run" and (config.get("_process") or {}).get("rc"):
                if row["id"] in interrupted_delivery:
                    await self._trigger(
                        row["id"], row["message"], row["target_name"],
                        row["target_scope"], row["last_output"],
                    )
                    _unlink_run_files(config["_process"])
                    continue
                # Fall through to _start_task: it adopts the surviving process (V-919 / runner).
            elif row["type"] == "run":
                if row["id"] in interrupted_delivery:
                    # 'triggering' у run значит, что команда УЖЕ вышла и рестарт убил
                    # ДОСТАВКУ её результата: «повторный запуск не выполнялся» здесь ложь,
                    # а результат лежит в строке. Досылаем его штатным путём триггера.
                    await self._trigger(
                        row["id"], row["message"], row["target_name"],
                        row["target_scope"], row["last_output"],
                    )
                    continue
                recovered_runner = runner_jobs_map.get(_runner_job_id(row["id"]))
                if recovered_runner and recovered_runner.get("rc_path") and recovered_runner.get("stdout_path"):
                    process = {
                        "executor": "runner",
                        "runner_job_id": str(recovered_runner["job_id"]),
                        "runner_instance_id": runner_instance_id,
                        "out": str(recovered_runner["stdout_path"]),
                        "rc": str(recovered_runner["rc_path"]),
                        "pid": int(recovered_runner.get("pid") or 0),
                        "start": str(recovered_runner.get("start_ticks") or ""),
                    }
                    await _run_db_with_lock_retry(bg_record_process, row["id"], process, job_id=row["id"])
                    config["_process"] = process
                else:
                    fate = await _reap_orphan_run(config.get("_process"))
                    await self._interrupt_run_notify(
                        row["id"], row["message"], row["target_name"], row["target_scope"],
                        reason=f"Прерван рестартом сервиса, повторный запуск не выполнялся; {fate}.",
                    )
                    continue
            remaining = (datetime.fromisoformat(row["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
            if remaining <= 0:
                await self._finish_workflow(row["id"], "failed")
                if row["type"] == "run" and _is_runner_process(config.get("_process")):
                    await self._kill_runner_job(str(config["_process"]["runner_job_id"]))
                    _unlink_run_files(config.get("_process"))
                await _run_db_with_lock_retry(bg_expire_job, row["id"], job_id=row["id"])
                await self._job_ended(row["id"], "expired")
                continue
            self._start_task(
                row["id"], row["type"], config, row["message"],
                row["target_session_id"], row["target_name"], row["target_scope"],
                remaining, trigger_at=row.get("trigger_at"),
            )
            restored += 1
        logger.info(f"bg_jobs: restored {restored} jobs, expired {len(expired_ids)}")

    async def shutdown(self) -> None:
        self._shutting_down = True
        await self.watchdog.stop()
        for jid, task in list(self._tasks.items()):
            task.cancel()
        for jid, proc in list(self._procs.items()):
            if getattr(proc, "_orchestra_survives_restart", False):
                continue
            try:
                await _kill_proc(proc)
            except Exception as e:
                logger.error(
                    "bg_job %s: shutdown process kill failed (%s): %s",
                    jid, type(e).__name__, e,
                )
        self._tasks.clear()
        self._procs.clear()
        self._runner_jobs.clear()
        if self._runner_client is not None:
            client = self._runner_client
            is_shared = self._runner_client_is_shared
            self._runner_client = None
            self._runner_client_is_shared = False
            if not is_shared:
                try:
                    await client.close()
                except Exception as e:
                    logger.warning(
                        "bg_jobs: shutdown runner client close failed (%s): %s",
                        type(e).__name__, e,
                    )

    def has_active_jobs(self, session_id: str) -> bool:
        return bool(jobs_holding_waiting(session_id))

    # ── Trigger ──

    @staticmethod
    def _restore_report_provenance(session) -> None:
        if not session.last_task_sender and session.parent_name:
            session.last_task_sender = session.parent_name

    @staticmethod
    def _terminal_message(job_id: str, outcome: str, text: str) -> InjectedMessage:
        return InjectedMessage(
            text=text,
            provenance=MessageProvenance(
                origin="background_task",
                senders=(job_id,),
                subtype=outcome,
                ref=job_id,
            ),
            event_id=f"bgjob:v1:{job_id}:{outcome}",
        )

    async def _load_job_target(self, job_id: str, target_name: str):
        """Найти цель джоба по НЕИЗМЕНЯЕМОМУ id из его же строки.

        Имя, записанное при создании, к моменту срабатывания могло смениться
        (`rename_worker`) или уже принадлежать ДРУГОМУ агенту — разбудить по нему значит
        либо не разбудить никого молча, либо разбудить чужого. Имя оставлено для человека.
        """
        row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
        target_session_id = str(row.get("target_session_id") or "")
        if not target_session_id:
            logger.error(
                f"bg_job {job_id}: no target_session_id "
                f"(name at creation: {target_name!r}) — refusing to wake by name"
            )
            return None, "job has no target_session_id"
        session = await self._session_manager.ensure_loaded_by_id(target_session_id)
        if not session:
            logger.warning(
                f"bg_job {job_id}: target session {target_session_id} "
                f"(name at creation: {target_name!r}) not found"
            )
            return None, "target session not found"
        return session, ""

    async def _notify_job_target(
        self, job_id: str, outcome: str, body: str,
        target_name: str, target_scope: str, *, output: str = "",
    ) -> str | None:
        try:
            session, failure = await self._load_job_target(job_id, target_name)
            if not session:
                raise RuntimeError(failure or "target session not found")
            self._restore_report_provenance(session)
            injected = self._terminal_message(job_id, outcome, body)
            if outcome == "completed":
                await _run_db_with_lock_retry(bg_watchdog.begin_dispatch, job_id, output, job_id=job_id)
            await self._send_job_notification(session, injected, job_id, outcome)
            return None
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError) and outcome == "completed":
                # Startup owns a still-triggering completion.
                raise
            label = {"timed_out": "timed out", "interrupted": "was interrupted"}.get(outcome, outcome)
            await bg_watchdog.report_job(
                job_id, f"The job {label}, but the session could not be notified ({type(error).__name__}).",
            )
            if isinstance(error, asyncio.CancelledError):
                raise
            reason = f"{type(error).__name__}: {error}"
            logger.error("bg_job %s: %s notification failed (%s)", job_id, outcome, type(error).__name__)
            await self._report_undelivered_job(
                job_id, target_name, target_scope, reason,
            )
            return reason

    async def _send_job_notification(
        self, session, injected: InjectedMessage, job_id: str, outcome: str,
    ) -> None:
        from app.message_deliveries import TargetTaskChangedError, _direct_deferral
        from app.restart_drain import _session_generation

        sid = session.id
        generation = _session_generation(session)
        delays = _SETTLING_RETRY_DELAYS if outcome == "completed" else ()
        retry_options = {}
        for attempt in range(len(delays) + 1):
            try:
                await self._session_manager.send(
                    sid, injected, provenance=injected.provenance,
                    origin_key=f"bg:{job_id}:{outcome}", message_kind="background_task",
                    **retry_options,
                )
                return
            except DeliveryDeferred as error:
                # With no receipt callback, only the direct Codex settling
                # rejection proves that no provider input was submitted.
                if attempt == len(delays) or not _direct_deferral(error, dispatched=True):
                    raise

            await asyncio.sleep(delays[attempt])
            if self._shutting_down:
                raise asyncio.CancelledError
            stored = await _run_db_with_lock_retry(get_session, sid, job_id=job_id)
            require_target(stored, check_paths=False)
            current = await self._session_manager.ensure_loaded_by_id(sid)
            require_target(current, check_paths=False)
            if _session_generation(current) != generation:
                raise TargetTaskChangedError("background job target changed during delivery")
            # Direct sends log before calling Codex. Reuse that chat entry even
            # if drain parks the retry, and pin the task under the manager lock.
            retry_options = dict(chat_text="", chat_logged=True, _expected_generation=generation)

    async def _report_undelivered_job(
        self, job_id: str, target_name: str, target_scope: str, reason: str,
    ) -> None:
        from app.notify import report_undelivered

        try:
            await report_undelivered(
                self._session_manager,
                scope=target_scope,
                worker=target_name,
                what=f"result of background job {job_id}",
                reason=reason,
                dedupe_key=f"bgjob:{job_id}",
            )
        except Exception as fallback_error:
            logger.error(
                "bg_job %s: undelivered report failed (%s): %s",
                job_id, type(fallback_error).__name__, fallback_error,
            )

    async def _trigger(self, job_id: str, message: str,
                       target_name: str, target_scope: str, output: str = "") -> None:
        await self._finish_workflow(job_id, "completed")
        claimed = await _run_db_with_lock_retry(bg_claim_trigger, job_id, job_id=job_id)
        if not claimed:
            return
        body = f"[Background job completed] {message}"
        if output:
            body += f"\n\nOutput (last 3000 chars):\n{output[-3000:]}"
        failure = await self._notify_job_target(
            job_id, "completed", body, target_name, target_scope, output=output,
        )
        if failure is None:
            await _run_db_with_lock_retry(bg_finish_trigger, job_id, output, job_id=job_id)
            logger.info(f"bg_job {job_id}: triggered → {target_name}")
        else:
            await _run_db_with_lock_retry(bg_fail_job, job_id, failure, True, job_id=job_id)

    async def _expire_settle(self, job_id: str) -> None:
        if not await _run_db_with_lock_retry(bg_expire_job, job_id, job_id=job_id):
            return
        self._procs.pop(job_id, None)
        await self._job_ended(job_id, "expired")

    async def _fail_settle(self, job_id: str, error: str) -> None:
        if not await _run_db_with_lock_retry(bg_fail_job_if_active, job_id, error, job_id=job_id):
            return
        await self._job_ended(job_id, "failed", error)

    async def _job_ended(self, job_id: str, outcome: str, detail: str = "") -> None:
        """A watcher ended without telling its target (V-886).

        The target sits in WAITING only because of active jobs. When the last one ends
        silently nothing would ever move it, so: a cron running out its schedule is the
        normal end and just returns the session to IDLE; an expired/failed watcher wakes
        it with the reason. Another active job keeps the session waiting, untouched.
        """
        try:
            row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
            sid = str(row.get("target_session_id") or "")
            stored = (
                await _run_db_with_lock_retry(get_session, sid, job_id=job_id)
                if sid else None
            )
            if (
                not stored
                or stored.get("status") != AgentStatus.WAITING.value
                or await _run_db_with_lock_retry(self.has_active_jobs, sid, job_id=job_id)
            ):
                return
            session = await self._session_manager.ensure_loaded_by_id(sid)
            if session is None or session.status != AgentStatus.WAITING:
                return
            if outcome == "expired" and row.get("type") in ("cron", "cron_command"):
                session._turns.finish_turn_status()
                session._hibernate.schedule()
                return
            reason = (
                "the deadline passed without a match" if outcome == "expired"
                else f"the watcher failed: {detail}"
            )
            body = (
                f"[Background job {outcome.upper()}] {row.get('message', '')}\n"
                f"{reason}. No other background jobs are active, so nothing else will wake you."
            )
            await self._notify_job_target(
                job_id, outcome, body, row.get("target_name", ""), row.get("target_scope", ""),
            )
        except Exception as error:
            logger.warning("bg_job %s: settling target failed: %s: %s",
                           job_id, type(error).__name__, error)

    async def _expire_notify(self, job_id, message, target_name, target_scope,
                             timeout, output="", *, already_expired=False):
        """Timeout for a `run` job: NOTIFY the worker instead of expiring silently.
        Without this, a hung process leaves the worker waiting forever."""
        if not already_expired and not await _run_db_with_lock_retry(
            bg_expire_job, job_id, job_id=job_id,
        ):
            return
        await self._finish_workflow(job_id, "failed")
        self._procs.pop(job_id, None)
        dur = f"{round(timeout / 60, 1)} min" if timeout >= 60 else f"{int(timeout)}s"
        err = (f"{message}\n[TIMEOUT] killed after {dur} — no completion. "
               f"The process produced no output or hung. Check the target tool "
               f"(codex auth/proxy/sandbox) and retry.")
        body = f"[Background job TIMED OUT] {err}"
        if output:
            body += f"\n\nPartial output (last 3000 chars):\n{output[-3000:]}"
        failure = await self._notify_job_target(
            job_id, "timed_out", body, target_name, target_scope,
        )
        if failure is None:
            logger.warning(f"bg_job {job_id}: TIMED OUT after {dur} → notified {target_name}")

    async def _fail_notify(self, job_id, message, target_name, target_scope,
                           error, output=""):
        """Persist a failed run and wake the waiting agent with an explicit failure."""
        if not await _run_db_with_lock_retry(bg_fail_job, job_id, error, job_id=job_id):
            return
        await self._finish_workflow(job_id, "failed")
        body = f"[Background job FAILED] {message}\n{error}"
        if output:
            body += f"\n\nOutput (last 3000 chars):\n{output[-3000:]}"
        failure = await self._notify_job_target(
            job_id, "failed", body, target_name, target_scope,
        )
        if failure is None:
            logger.warning(f"bg_job {job_id}: FAILED → notified {target_name}: {error}")

    async def _interrupt_run_notify(
        self, job_id, message, target_name, target_scope,
        reason="Прерван рестартом сервиса, повторный запуск не выполнялся.",
        output="", *, cancelled=False, lost_watcher=False,
    ):
        if not cancelled and not await _run_db_with_lock_retry(
            bg_fail_job_if_active, job_id, reason, job_id=job_id,
        ):
            return
        await self._finish_workflow(job_id, "failed")
        body = f"[Background job INTERRUPTED] {message}\n{reason}"
        if output:
            body += f"\n\nPartial output (last 3000 chars):\n{output[-3000:]}"
        failure = await self._notify_job_target(
            job_id, "interrupted", body, target_name, target_scope,
        )
        if failure is None:
            if lost_watcher:
                await bg_watchdog.report_job(job_id, reason)
            logger.warning(
                "bg_job %s: interrupted → notified %s",
                job_id, target_name,
            )

    # ── Runners ──

    async def _run_merge_watch(self, job_id, operation_id, message,
                               target_name, target_scope, timeout):
        """Observe a durable operation without occupying an agent/tool call.

        The existing job row pins the recipient and resumes observation after restart.
        This watcher never starts or retries a merge.
        """
        from app.merge_operations import get_operation_record

        try:
            async with asyncio.timeout(timeout):
                while True:
                    record = await asyncio.to_thread(get_operation_record, operation_id)
                    if not record or record["scope"] != target_scope:
                        raise ValueError("merge operation disappeared from target scope")
                    result = record["result"]
                    state = result["operation_state"]
                    if state not in {"PENDING", "RUNNING"} or result.get("error"):
                        # A nonterminal blocker also needs attention: sleeping until a
                        # terminal state would deadlock an operation needing caller action.
                        # Keep recovery last, since _trigger delivers the last 3000 chars.
                        output = json.dumps({
                            "operation_id": operation_id, "operation_state": state,
                            "git": result.get("git"),
                            **({"archive": result["archive"]} if "archive" in result else {}),
                            "error": result.get("error"), "next_action": result.get("next_action"),
                        }, ensure_ascii=False)
                        await _try_best_effort_db_write(
                            bg_update_output, job_id, output,
                            job_id=job_id, op_name="bg_update_output",
                        )
                        await self._trigger(
                            job_id, f"Merge operation {operation_id}: {state}. {message}\n"
                            "Inspect the state and any blocker before further work; "
                            "do not start a duplicate merge.",
                            target_name, target_scope, output,
                        )
                        return
                    await asyncio.sleep(2)
        except asyncio.TimeoutError:
            await self._expire_notify(job_id, message, target_name, target_scope, timeout,
                                      f"Merge {operation_id} may still be running; check the same operation.")
        except Exception as exc:
            await self._fail_notify(job_id, message, target_name, target_scope, str(exc))

    async def _run_timer(self, job_id, delay, message, target_name, target_scope):
        try:
            await asyncio.sleep(delay)
            await self._trigger(job_id, message, target_name, target_scope)
        except asyncio.CancelledError:
            pass

    async def _run_wake_timer(self, job_id, delay, config):
        try:
            await asyncio.sleep(delay)
            from app.limit_wake import run_wake_job

            await run_wake_job(job_id, config, self._session_manager)
        except asyncio.CancelledError:
            pass
        except Exception as error:
            await _run_db_with_lock_retry(
                bg_fail_job, job_id, str(error)[:500], job_id=job_id,
            )

    async def _run_cron(
        self, job_id, cron_expr, message, target_name, target_scope, timeout,
        command="", pattern="", command_timeout_seconds=None,
    ):
        deadline = (time.time() + timeout) if timeout else None
        try:
            while True:
                now = datetime.now(timezone.utc)
                nxt = croniter(cron_expr, now).get_next(datetime)
                sleep_s = max(0, (nxt - now).total_seconds())
                if deadline is not None and time.time() + sleep_s > deadline:
                    await asyncio.sleep(max(0, deadline - time.time()))
                    break
                await asyncio.sleep(sleep_s)
                if command:
                    fire_kwargs = {"fire_at": nxt}
                    if command_timeout_seconds is not None:
                        fire_kwargs["command_timeout_seconds"] = command_timeout_seconds
                    await self._fire_cron_command(
                        job_id, command, pattern, message,
                        target_name, target_scope,
                        **fire_kwargs,
                    )
                else:
                    await self._fire_cron(
                        job_id, message, target_name, target_scope,
                        fire_at=nxt,
                    )
            await self._expire_settle(job_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await _run_db_with_lock_retry(
                bg_fail_job, job_id, str(e)[:500], job_id=job_id,
            )
            await self._job_ended(job_id, "failed", str(e)[:500])

    @staticmethod
    def _cron_delivery_id(job_id, fire_at=None):
        # Cron has minute resolution. Re-observing one scheduled occurrence must
        # reuse its receipt, including after an ambiguous acceptance acknowledgement.
        slot = (fire_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        slot = slot.replace(second=0, microsecond=0).isoformat()
        return str(uuid5(NAMESPACE_URL, f"orchestra:cron:v1:{job_id}:{slot}"))

    async def _accept_cron_fire(self, job_id, session, delivery_id, body, provenance,
                                source_output=None):
        from app.message_deliveries import accept_message_delivery

        generation = (
            f"session={session.id}|task={getattr(session, 'task_id', '')}|"
            f"branch={getattr(session, 'branch', '')}|"
            f"needs_switch={int(bool(getattr(session, 'needs_switch', False)))}"
        )
        receipt, status = await accept_message_delivery(
            delivery_id=delivery_id,
            source_principal=f"background_job:{job_id}", source_name=job_id,
            source_scope=session.scope,
            target_session_id=session.id, target_name=session.name,
            target_scope=session.scope, target_task_id=session.task_id,
            target_generation=generation,
            # The immutable source is separate from the last-3000 display body.
            message=body if source_output is None else source_output,
            rendered_message=body, message_kind="background_task",
            provenance=provenance, cron_job_id=job_id,
        )
        if status != 202:
            raise RuntimeError(f"cron delivery acceptance failed: {receipt}")

    async def _fire_cron(self, job_id, message, target_name, target_scope, *, fire_at=None):
        try:
            if not await _run_db_with_lock_retry(bg_cron_should_fire, job_id, job_id=job_id):
                return
            from app.message_deliveries import _row

            delivery_id = self._cron_delivery_id(job_id, fire_at)
            if await _run_db_with_lock_retry(_row, delivery_id, job_id=job_id) is not None:
                return
            session, _failure = await self._load_job_target(job_id, target_name)
            if not session:
                # Расписание живёт дальше: цель могла быть выгружена временно.
                return
            provenance = MessageProvenance(
                origin="background_task", senders=(job_id,),
                subtype="cron", ref=job_id,
            )
            await self._accept_cron_fire(
                job_id, session, delivery_id, f"[Cron job fired] {message}", provenance,
            )
            logger.info(f"cron {job_id}: accepted → {target_name}")
        except Exception as e:
            logger.error(f"cron {job_id}: fire failed (continuing schedule): {e}")

    async def _fire_cron_command(
        self, job_id, command, pattern, message, target_name, target_scope,
        *, fire_at=None, command_timeout_seconds=None,
    ):
        proc = None
        output = ""
        try:
            if not await _run_db_with_lock_retry(bg_cron_should_fire, job_id, job_id=job_id):
                return
            from app.message_deliveries import _row

            delivery_id = self._cron_delivery_id(job_id, fire_at)
            if await _run_db_with_lock_retry(_row, delivery_id, job_id=job_id) is not None:
                return
            if command_timeout_seconds is not None:
                effective_timeout = _resolve_cron_command_timeout(command_timeout_seconds)
            else:
                effective_timeout = _CRON_COMMAND_TIMEOUT_SECONDS
                row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
                try:
                    row_cfg = json.loads(row.get("config") or "{}")
                except (TypeError, ValueError):
                    row_cfg = {}
                if isinstance(row_cfg, dict) and row_cfg.get("command_timeout_seconds") is not None:
                    try:
                        effective_timeout = _resolve_cron_command_timeout(
                            row_cfg["command_timeout_seconds"]
                        )
                    except ValueError as exc:
                        logger.warning(
                            "cron_command %s: ignoring invalid command_timeout_seconds=%r (%s); using default %ss",
                            job_id,
                            row_cfg.get("command_timeout_seconds"),
                            exc,
                            _CRON_COMMAND_TIMEOUT_SECONDS,
                        )
            proc = await self._spawn_managed_process(
                job_id, command,
                shell=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._procs[job_id] = proc
            try:
                stdout, stderr = await _communicate_cron_command(proc, timeout=effective_timeout)
            except asyncio.TimeoutError:
                previous = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
                already_notified = str(previous.get("last_output") or "").startswith(
                    "[command timed out after "
                )
                output = (
                    f"[command timed out after "
                    f"{effective_timeout} seconds]"
                )
                await _try_best_effort_db_write(
                    bg_update_output, job_id, output,
                    job_id=job_id, op_name="bg_update_output",
                )
                logger.warning(
                    "cron_command %s: command timed out after %ss",
                    job_id,
                    effective_timeout,
                )
                if not already_notified and await _run_db_with_lock_retry(
                    bg_cron_should_fire, job_id, job_id=job_id,
                ):
                    session, _failure = await self._load_job_target(job_id, target_name)
                    if session:
                        self._restore_report_provenance(session)
                        body = (
                            f"[Cron command timed out] bg job {job_id}; command: {command}; "
                            f"limit: {effective_timeout} seconds. "
                            "The command was stopped. Check its runtime/output and adjust "
                            "the command or schedule before the next run."
                        )
                        provenance = MessageProvenance(
                            origin="background_task", senders=(job_id,),
                            subtype="cron_command_timeout", ref=job_id,
                        )
                        await self._session_manager.send(
                            session.id,
                            body,
                            provenance=provenance,
                            origin_key=f"bg:{job_id}:cron_command_timeout:{delivery_id}",
                            message_kind="background_task",
                        )
                return

            raw_output = (
                stdout.decode(errors="replace")
                + stderr.decode(errors="replace")
            )
            output = raw_output
            if proc.returncode:
                output += f"\n[exit code {proc.returncode}]"
            output = output.strip()
            await _try_best_effort_db_write(
                bg_update_output, job_id, output,
                job_id=job_id, op_name="bg_update_output",
            )
            if not raw_output or re.search(pattern, raw_output) is None:
                return
            if not await _run_db_with_lock_retry(bg_cron_should_fire, job_id, job_id=job_id):
                return
            session, _failure = await self._load_job_target(job_id, target_name)
            if not session:
                return
            self._restore_report_provenance(session)
            body = f"[Cron command matched] {message}"
            if output:
                body += f"\n\nOutput (last 3000 chars):\n{output[-3000:]}"
            provenance = MessageProvenance(
                origin="background_task", senders=(job_id,),
                subtype="cron_command", ref=job_id,
            )
            await self._accept_cron_fire(
                job_id, session, delivery_id, body, provenance, source_output=raw_output,
            )
            logger.info("cron_command %s: match accepted → %s", job_id, target_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(
                "cron_command %s: fire failed (continuing schedule): %s",
                job_id,
                e,
            )
        finally:
            if self._procs.get(job_id) is proc:
                self._procs.pop(job_id, None)
            if proc:
                await _kill_proc(proc)

    async def _run_file_watch(self, job_id, path, pattern, message,
                              target_name, target_scope, timeout):
        proc = None
        try:
            proc = await self._spawn_managed_process(
                job_id, ["tail", "-F", "-n", "0", path],
                shell=False,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            self._procs[job_id] = proc
            async with asyncio.timeout(timeout):
                async for line in proc.stdout:
                    text = line.decode(errors="replace")
                    if re.search(pattern, text):
                        await self._trigger(job_id, message, target_name, target_scope, text.strip())
                        return
            await self._fail_settle(job_id, "tail exited without match")
        except asyncio.TimeoutError:
            await self._expire_settle(job_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await self._fail_settle(job_id, str(e)[:500])
        finally:
            self._procs.pop(job_id, None)
            if proc:
                await _kill_proc(proc)

    async def _run_command_watch(self, job_id, command, pattern, interval,
                                 message, target_name, target_scope, timeout):
        deadline = (time.time() + timeout) if timeout is not None else None
        try:
            while deadline is None or time.time() < deadline:
                proc = await self._spawn_managed_process(
                    job_id, command, shell=True,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                self._procs[job_id] = proc
                try:
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
                except asyncio.TimeoutError:
                    await _kill_proc(proc)
                    stdout, stderr = b"", b""
                finally:
                    self._procs.pop(job_id, None)
                    await _kill_proc(proc)
                output = stdout.decode(errors="replace") + stderr.decode(errors="replace")
                if re.search(pattern, output):
                    await self._trigger(job_id, message, target_name, target_scope, output.strip())
                    return
                await asyncio.sleep(interval)
            if deadline is not None:
                await self._expire_settle(job_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await _run_db_with_lock_retry(
                bg_fail_job, job_id, str(e)[:500], job_id=job_id,
            )
            await self._job_ended(job_id, "failed", str(e)[:500])

    async def _run_ssh_watch(self, job_id, host, command, pattern, message,
                              target_name, target_scope, timeout):
        proc = None
        try:
            proc = await self._spawn_managed_process(
                job_id, ["ssh", *_SSH_OPTS, host, command],
                shell=False,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            self._procs[job_id] = proc
            async with asyncio.timeout(timeout):
                async for line in proc.stdout:
                    text = line.decode(errors="replace")
                    if re.search(pattern, text):
                        await self._trigger(job_id, message, target_name, target_scope, text.strip())
                        return
            await self._fail_settle(job_id, "ssh exited without match")
        except asyncio.TimeoutError:
            await self._expire_settle(job_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await self._fail_settle(job_id, str(e)[:500])
        finally:
            self._procs.pop(job_id, None)
            if proc:
                await _kill_proc(proc)

    async def _watch_runner_run(
        self,
        job_id: str,
        runner_job_id: str,
        process: dict,
        out_path: Path,
        rc_path: Path,
        poll_interval: float,
    ) -> tuple[str, int | None, str]:
        """Poll orchestra-runner `bg/status` until terminal state with V-919 resilience."""
        last_progress = time.time()
        dead_unavail_since: float | None = None
        last_unavail_log = 0.0

        while True:
            try:
                st = await self._get_runner_client().bg_status(runner_job_id)
                dead_unavail_since = None
                state = str(st.get("state") or "")
                if state == "running":
                    now = time.time()
                    if now - last_progress > OUTPUT_PROGRESS_INTERVAL:
                        tail = await asyncio.to_thread(_read_run_tail, out_path)
                        await _try_best_effort_db_write(
                            bg_update_output, job_id, tail,
                            job_id=job_id, op_name="bg_update_output",
                        )
                        last_progress = now
                    await asyncio.sleep(poll_interval)
                    continue
                if state in ("killed", "timed_out") and st.get("exited_at") is None:
                    await asyncio.sleep(poll_interval)
                    continue
                if state == "timed_out":
                    return "timed_out", st.get("exit_code"), ""
                if state == "killed":
                    return "killed", st.get("exit_code"), ""
                exit_code = await asyncio.to_thread(_read_run_rc, rc_path)
                if exit_code is None and st.get("exit_code") is not None:
                    exit_code = int(st["exit_code"])
                return "exited", exit_code, ""
            except RunnerRpcError as exc:
                if not exc.is_unknown_job:
                    raise
                exit_code = await asyncio.to_thread(_read_run_rc, rc_path)
                if exit_code is not None:
                    return "exited", exit_code, ""
                if await asyncio.to_thread(_run_leader_alive, process):
                    now = time.time()
                    if now - last_progress > OUTPUT_PROGRESS_INTERVAL:
                        tail = await asyncio.to_thread(_read_run_tail, out_path)
                        await _try_best_effort_db_write(
                            bg_update_output, job_id, tail,
                            job_id=job_id, op_name="bg_update_output",
                        )
                        last_progress = now
                    await asyncio.sleep(poll_interval)
                    continue
                return (
                    "interrupted",
                    None,
                    "Процесс завершился во время рестарта, не записав код выхода "
                    "(runner не знает о задаче); повторный запуск не выполнялся.",
                )
            except (RunnerUnavailableError, RunnerConnectionError) as exc:
                if self._shutting_down:
                    raise asyncio.CancelledError
                exit_code = await asyncio.to_thread(_read_run_rc, rc_path)
                if exit_code is not None:
                    return "exited", exit_code, ""
                now = time.time()
                if now - last_unavail_log >= 5.0:
                    logger.warning(
                        "bg_job %s: runner status poll failed (%s), waiting for reconnect/rc: %s",
                        job_id, type(exc).__name__, exc,
                    )
                    last_unavail_log = now
                if now - last_progress > OUTPUT_PROGRESS_INTERVAL:
                    tail = await asyncio.to_thread(_read_run_tail, out_path)
                    await _try_best_effort_db_write(
                        bg_update_output, job_id, tail,
                        job_id=job_id, op_name="bg_update_output",
                    )
                    last_progress = now
                if process.get("pid") and not await asyncio.to_thread(_run_leader_alive, process):
                    if dead_unavail_since is None:
                        dead_unavail_since = time.monotonic()
                    elif time.monotonic() - dead_unavail_since >= _RUNNER_UNAVAILABLE_DEAD_GRACE_S:
                        exit_code = await asyncio.to_thread(_read_run_rc, rc_path)
                        if exit_code is not None:
                            return "exited", exit_code, ""
                        return (
                            "interrupted",
                            None,
                            f"Связь с orchestra-runner потеряна ({exc}), процесс завершился без "
                            "кода выхода; повторный запуск не выполнялся.",
                        )
                else:
                    dead_unavail_since = None
                await asyncio.sleep(poll_interval)

    async def _deliver_runner_terminal(
        self,
        job_id: str,
        state: str,
        exit_code: int | None,
        detail: str,
        out_path: Path,
        message: str,
        target_name: str,
        target_scope: str,
        timeout: float,
        success_file: str | None,
        success_pattern: str,
    ) -> None:
        output = await asyncio.to_thread(_read_run_tail, out_path)
        if state == "timed_out":
            await self._expire_notify(
                job_id, message, target_name, target_scope, timeout, output,
            )
            return
        if state == "killed":
            row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id) or {}
            if row.get("status") != "active":
                return
            await self._interrupt_run_notify(
                job_id, message, target_name, target_scope,
                reason="Процесс был остановлен в orchestra-runner; повторный запуск не выполнялся.",
                output=output,
            )
            return
        if state == "interrupted" or exit_code is None:
            await self._interrupt_run_notify(
                job_id, message, target_name, target_scope,
                reason=detail or (
                    "Процесс завершился во время рестарта, не записав код выхода "
                    "(убит извне); повторный запуск не выполнялся."
                ),
                output=output,
            )
            return
        await self._finish_run(
            job_id, exit_code, output, message, target_name, target_scope,
            success_file, success_pattern,
        )

    async def _run_exec_runner(
        self, job_id, command, message, target_name, target_scope, timeout,
        host=None, success_file=None, success_pattern="", cwd=None,
        agent_workload=False, progress=None,
    ) -> None:
        sampler = None
        out_path, rc_path = _run_files(job_id)
        runner_job_id = _runner_job_id(job_id)
        process: dict = {
            "executor": "runner",
            "runner_job_id": runner_job_id,
            "out": str(out_path),
            "rc": str(rc_path),
        }
        detached = False
        spawned_ok = False
        terminal_seen = False
        cancelled = False
        try:
            inner = ["ssh", *_SSH_OPTS, host, command] if host else ["/bin/sh", "-c", command]
            await asyncio.to_thread(_prepare_run_paths, out_path, rc_path)
            runner_env = {"ORCHESTRA_AGENT_WORKLOAD": "1"} if agent_workload else None
            if job_id in self._workflows:
                from app.workflow_runs import runner_command
                inner, runner_env = runner_command(self._workflows[job_id], job_id)
            client = self._get_runner_client()
            self._runner_jobs[job_id] = runner_job_id
            spawned = await client.bg_spawn(
                job_id=runner_job_id,
                cmd=inner,
                cwd=None if host else cwd,
                env=runner_env,
                stdout_path=str(out_path),
                rc_path=str(rc_path),
                timeout_s=float(timeout),
            )
            spawned_ok = True
            process.update(
                runner_instance_id=str(client.instance_id or ""),
                pid=int(spawned.get("pid") or 0),
                start=str(spawned.get("start_ticks") or ""),
            )
            await _run_db_with_lock_retry(bg_record_process, job_id, process, job_id=job_id)
            sampler = self._start_progress(
                job_id, progress, out_path, host, cwd, agent_workload,
            )
            where = host or "local"
            logger.info(
                "bg_job %s: runner run started runner_job_id=%s pid=%s on=%s timeout=%ss cmd_len=%s",
                job_id, runner_job_id, process["pid"], where, timeout, len(command),
            )

            async with asyncio.timeout(timeout):
                state, exit_code, detail = await self._watch_runner_run(
                    job_id, runner_job_id, process, out_path, rc_path, _RUNNER_POLL_INTERVAL,
                )
            terminal_seen = True
            logger.info(
                "bg_job %s: runner run done runner_job_id=%s state=%s exit=%s",
                job_id, runner_job_id, state, exit_code,
            )
            await self._finish_progress(
                sampler, job_id, progress, out_path, host, cwd, agent_workload,
            )
            sampler = None
            await self._deliver_runner_terminal(
                job_id, state, exit_code, detail, out_path, message,
                target_name, target_scope, timeout, success_file, success_pattern,
            )
        except asyncio.TimeoutError:
            terminal_seen = True
            kill_error = ""
            if spawned_ok:
                try:
                    await self._kill_runner_job(runner_job_id, raise_on_error=True)
                except Exception as error:
                    kill_error = f"; process kill failed: {type(error).__name__}: {error}"
            output = await asyncio.to_thread(_read_run_tail, out_path)
            if kill_error:
                output += f"\n{kill_error}"
            await self._expire_notify(
                job_id, message, target_name, target_scope, timeout, output,
            )
            if kill_error:
                logger.error("bg_job %s: %s", job_id, kill_error.lstrip("; "))
        except asyncio.CancelledError:
            cancelled = True
            detached = bool(self._shutting_down and spawned_ok and not terminal_seen)
        except RunnerUnavailableError as exc:
            logger.error("bg_job %s: orchestra-runner unavailable: %s", job_id, exc)
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"runner_unavailable: {exc}", await asyncio.to_thread(_read_run_tail, out_path),
            )
        except Exception as e:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"{type(e).__name__}: {e}", await asyncio.to_thread(_read_run_tail, out_path),
            )
        finally:
            await self._stop_progress(sampler)
            tracked_runner_id = self._runner_jobs.pop(job_id, None)
            if not detached and not terminal_seen and tracked_runner_id and (spawned_ok or cancelled):
                await self._kill_runner_job(tracked_runner_id)
            if detached:
                logger.info(
                    "bg_job %s: left running in runner across shutdown runner_job_id=%s pid=%s",
                    job_id, runner_job_id, process.get("pid"),
                )
            else:
                await asyncio.to_thread(_unlink_run_files, process)

    async def _adopt_runner_run(
        self, job_id, process, message, target_name, target_scope, timeout,
        success_file=None, success_pattern="", progress=None,
        host=None, cwd=None, agent_workload=False,
    ) -> None:
        """Re-adopt a runner-managed `run` job after Orchestra web restart."""
        out_path, rc_path = Path(process["out"]), Path(process["rc"])
        runner_job_id = str(process["runner_job_id"])
        detached = False
        terminal_seen = False
        sampler = None
        try:
            self._runner_jobs[job_id] = runner_job_id
            logger.info(
                "bg_job %s: adopting runner run runner_job_id=%s pid=%s",
                job_id, runner_job_id, process.get("pid"),
            )
            sampler = self._start_progress(
                job_id, progress, out_path, host, cwd, agent_workload,
            )
            async with asyncio.timeout(timeout):
                state, exit_code, detail = await self._watch_runner_run(
                    job_id, runner_job_id, process, out_path, rc_path, _ADOPT_POLL_INTERVAL,
                )
            terminal_seen = True
            await self._finish_progress(
                sampler, job_id, progress, out_path, host, cwd, agent_workload,
            )
            sampler = None
            await self._deliver_runner_terminal(
                job_id, state, exit_code, detail, out_path, message,
                target_name, target_scope, timeout, success_file, success_pattern,
            )
        except asyncio.TimeoutError:
            terminal_seen = True
            kill_error = ""
            try:
                await self._kill_runner_job(runner_job_id, raise_on_error=True)
            except Exception as error:
                kill_error = f"; process kill failed: {type(error).__name__}: {error}"
            output = await asyncio.to_thread(_read_run_tail, out_path)
            if kill_error:
                output += f"\n{kill_error}"
            await self._expire_notify(
                job_id, message, target_name, target_scope, timeout, output,
            )
        except asyncio.CancelledError:
            detached = bool(self._shutting_down and not terminal_seen)
        except Exception as e:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"{type(e).__name__}: {e}", await asyncio.to_thread(_read_run_tail, out_path),
            )
        finally:
            await self._stop_progress(sampler)
            tracked_runner_id = self._runner_jobs.pop(job_id, None)
            if not detached:
                if not terminal_seen and tracked_runner_id:
                    await self._kill_runner_job(tracked_runner_id)
                await asyncio.to_thread(_unlink_run_files, process)

    async def _owns_run_result(self, job_id, process):
        # Check after exit: legacy recovery can signal the group while the old
        # observer is alive. Only the reaper knows the fate of a run whose
        # persisted handle lost its result files. Leave it active until then.
        row = await _run_db_with_lock_retry(bg_get_job, job_id, job_id=job_id)
        return self._row_process(row) == process

    async def _run_exec(self, job_id, command, message, target_name,
                        target_scope, timeout, host=None, success_file=None,
                        success_pattern="", cwd=None, agent_workload=False, progress=None):
        if runner_bg_run_enabled():
            await self._run_exec_runner(
                job_id, command, message, target_name, target_scope, timeout,
                host=host, success_file=success_file, success_pattern=success_pattern,
                cwd=cwd, agent_workload=agent_workload, progress=progress,
            )
            return
        proc = None
        sampler = None
        out_path, rc_path = _run_files(job_id)
        process = {"out": str(out_path), "rc": str(rc_path)}
        detached = False
        try:
            inner = ["ssh", *_SSH_OPTS, host, command] if host else ["/bin/sh", "-c", command]
            await asyncio.to_thread(_prepare_run_paths, out_path, rc_path)
            with open(out_path, "wb") as out:
                proc = await self._spawn_managed_process(
                    job_id,
                    ["/bin/sh", "-c", _RUN_WRAPPER, "orchestra-run", str(rc_path), *inner],
                    shell=False,
                    agent_workload=agent_workload,
                    stdout=out, stderr=asyncio.subprocess.STDOUT,
                    cwd=None if host else cwd,
                )
            proc._orchestra_survives_restart = True
            self._procs[job_id] = proc
            process.update(pid=proc.pid, start=_process_start_ticks(proc.pid))
            await _run_db_with_lock_retry(bg_record_process, job_id, process, job_id=job_id)
            sampler = self._start_progress(
                job_id, progress, out_path, host, cwd, agent_workload,
            )
            where = host or "local"
            logger.info(f"bg_job {job_id}: run started pid={proc.pid} on={where} "
                        f"timeout={timeout}s cmd_len={len(command)}")

            async with asyncio.timeout(timeout):
                await self._wait_run(
                    job_id, lambda: proc.returncode is not None, out_path, _PIDFD_POLL_INTERVAL,
                )
                orphan_count, oldest_age = await asyncio.to_thread(
                    _orphan_session_stats, proc.pid,
                )
                if orphan_count:
                    logger.warning(
                        "bg_job %s: orphan_tree=1 session=%s processes=%s "
                        "oldest_process_age_seconds=%.1f observation_only=true",
                        job_id, proc.pid, orphan_count, oldest_age,
                    )
            logger.info(f"bg_job {job_id}: run done pid={proc.pid} exit={proc.returncode}")
            await self._finish_progress(
                sampler, job_id, progress, out_path, host, cwd, agent_workload,
            )
            sampler = None
            if not await self._owns_run_result(job_id, process):
                return
            await self._finish_run(
                job_id, proc.returncode, await asyncio.to_thread(_read_run_tail, out_path), message,
                target_name, target_scope, success_file, success_pattern,
            )
        except asyncio.TimeoutError:
            kill_error = ""
            if proc:
                try:
                    await _kill_proc(proc)
                except Exception as error:
                    kill_error = f"; process kill failed: {type(error).__name__}: {error}"
            output = await asyncio.to_thread(_read_run_tail, out_path)
            if kill_error:
                output += f"\n{kill_error}"
            await self._expire_notify(
                job_id, message, target_name, target_scope, timeout,
                output,
            )
            if kill_error:
                logger.error("bg_job %s: %s", job_id, kill_error.lstrip("; "))
        except asyncio.CancelledError:
            # Shutdown leaves the command running for the next generation to adopt;
            # bg_cancel and session stop still kill it below.
            detached = bool(self._shutting_down and proc and proc.returncode is None)
        except Exception as e:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"{type(e).__name__}: {e}", await asyncio.to_thread(_read_run_tail, out_path),
            )
        finally:
            await self._stop_progress(sampler)
            self._procs.pop(job_id, None)
            if proc and not detached:
                await _kill_proc(proc)
                transport = getattr(proc, "_transport", None)
                if proc.returncode is not None and transport:
                    transport.close()
            if detached:
                logger.info(f"bg_job {job_id}: left running across shutdown pid={proc.pid}")
            else:
                await asyncio.to_thread(_unlink_run_files, process)

    async def _adopt_run(self, job_id, process, message, target_name, target_scope,
                         timeout, success_file=None, success_pattern="", progress=None,
                         host=None, cwd=None, agent_workload=False):
        """Finish a run job whose process a previous Orchestra generation started (V-919)."""
        if _is_runner_process(process):
            await self._adopt_runner_run(
                job_id, process, message, target_name, target_scope, timeout,
                success_file=success_file, success_pattern=success_pattern,
                progress=progress, host=host, cwd=cwd, agent_workload=agent_workload,
            )
            return
        out_path, rc_path = Path(process["out"]), Path(process["rc"])
        detached = False
        sampler = None
        try:
            logger.info(f"bg_job {job_id}: adopting run pid={process.get('pid')}")
            sampler = self._start_progress(
                job_id, progress, out_path, host, cwd, agent_workload,
            )
            async with asyncio.timeout(timeout):
                await self._wait_run(
                    job_id, lambda: not _run_leader_alive(process), out_path,
                    _ADOPT_POLL_INTERVAL,
                )
            await self._finish_progress(
                sampler, job_id, progress, out_path, host, cwd, agent_workload,
            )
            sampler = None
            if not await self._owns_run_result(job_id, process):
                return
            exit_code = await asyncio.to_thread(_read_run_rc, rc_path)
            output = await asyncio.to_thread(_read_run_tail, out_path)
            if exit_code is None:
                await self._interrupt_run_notify(
                    job_id, message, target_name, target_scope,
                    reason="Процесс завершился во время рестарта, не записав код выхода "
                           "(убит извне); повторный запуск не выполнялся.",
                    output=output,
                )
                return
            await self._finish_run(
                job_id, exit_code, output, message, target_name, target_scope,
                success_file, success_pattern,
            )
        except asyncio.TimeoutError:
            await _reap_orphan_run(process)
            await self._expire_notify(
                job_id, message, target_name, target_scope, timeout,
                await asyncio.to_thread(_read_run_tail, out_path),
            )
        except asyncio.CancelledError:
            detached = self._shutting_down
        except Exception as e:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"{type(e).__name__}: {e}", await asyncio.to_thread(_read_run_tail, out_path),
            )
        finally:
            await self._stop_progress(sampler)
            if not detached:
                await _reap_orphan_run(process)
                await asyncio.to_thread(_unlink_run_files, process)

    async def _read_progress_command(self, progress, host, cwd, agent_workload) -> str:
        """Run the read-only sampler once under the job's own env/cgroup; bounded time and bytes."""
        command = progress["command"]
        inner = ["ssh", *_SSH_OPTS, host, command] if host else ["/bin/sh", "-c", command]
        spawn = asyncio.create_task(_spawn_bg_process(
            inner, shell=False,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, cwd=None if host else cwd,
            env=self._job_env(agent_workload, dict(os.environ)),
        ))
        proc = await _await_owned_spawn(spawn)
        try:
            # read(n) may return on the first write, before a JSON line is complete.
            # Bound the entire command, including its exit after stdout closes.
            async with asyncio.timeout(bg_progress.SAMPLER_TIMEOUT):
                data = bytearray()
                while True:
                    chunk = await proc.stdout.read(bg_progress.SAMPLER_READ_LIMIT + 1 - len(data))
                    data.extend(chunk)
                    if len(data) > bg_progress.SAMPLER_READ_LIMIT:
                        raise ValueError("sampler output exceeds byte limit")
                    if not chunk:
                        break
                code = await proc.wait()
                if code != 0:
                    raise ValueError(f"sampler exited with code {code}")
        finally:
            await _kill_proc(proc)
        return data.decode(errors="replace")

    @staticmethod
    def _read_progress_output(out_path):
        """A bounded tail and durable identity of the actual progress line.

        Re-reading a line, including after adoption or new unrelated logs, is not
        another source observation. Equal counters on newly appended lines are.
        """
        with open(out_path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            start = max(0, stat.st_size - _RUN_TAIL_BYTES)
            stream.seek(start)
            data = stream.read(_RUN_TAIL_BYTES)
        lines = data.splitlines(keepends=True)
        if start and lines:
            start += len(lines.pop(0))  # Do not parse a line cut by the tail boundary.
        end = start + sum(map(len, lines))
        for line in reversed(lines[-200:]):
            found = bg_progress.parse_text(line.decode(errors="replace"))
            if found is not None:
                digest = hashlib.sha256(line).hexdigest()
                return found, f"{stat.st_dev}:{stat.st_ino}:{end}:{digest}"
            end -= len(line)
        return None, None

    async def _sample_progress_once(self, job_id, progress, out_path, host, cwd,
                                    agent_workload) -> None:
        mode, interval = progress["mode"], bg_progress.interval_of(progress)
        try:
            row = await asyncio.to_thread(bg_get_job, job_id) or {}
        except Exception as exc:
            if is_sqlite_lock_error(exc):
                logger.warning(
                    "bg_job %s: skipping progress sample read due to SQLite lock: %s",
                    job_id,
                    exc,
                )
                return
            raise
        if row.get("status") != "active":
            return
        try:
            previous = json.loads(row.get("config") or "{}").get("_progress")
        except ValueError:
            previous = None
        try:
            source_cursor = None
            if mode == "command":
                text = await self._read_progress_command(progress, host, cwd, agent_workload)
                found = bg_progress.parse_text(text)
            else:
                found, source_cursor = await asyncio.to_thread(self._read_progress_output, out_path)
                if (source_cursor and isinstance(previous, dict)
                        and previous.get("source_cursor") == source_cursor):
                    return
            if found is None:
                raise ValueError("no progress line")
            record = bg_progress.ingest(previous, found[0], found[1], mode, interval)
            if source_cursor:
                record["source_cursor"] = source_cursor
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            record = bg_progress.mark_error(previous, "sampler timed out", mode, interval)
        except ValueError as error:
            record = bg_progress.mark_error(previous, str(error), mode, interval)
        except Exception as error:
            record = bg_progress.mark_error(
                previous, f"sampler failed: {type(error).__name__}", mode, interval,
            )
        await _try_best_effort_db_write(
            bg_record_progress, job_id, record,
            job_id=job_id, op_name="bg_record_progress",
        )

    async def _progress_loop(self, job_id, progress, out_path, host, cwd, agent_workload) -> None:
        """Durable sampling without the model: nothing here wakes or messages an agent."""
        interval = bg_progress.interval_of(progress)
        try:
            while True:
                started = time.monotonic()
                try:
                    await self._sample_progress_once(
                        job_id, progress, out_path, host, cwd, agent_workload,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("bg_job %s: progress sample failed", job_id)
                await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
        except asyncio.CancelledError:
            pass

    def _start_progress(self, job_id, progress, out_path, host, cwd, agent_workload):
        if not isinstance(progress, dict) or bg_progress.validate_config(progress):
            return None
        return asyncio.create_task(self._progress_loop(
            job_id, progress, out_path, host, cwd, agent_workload,
        ))

    async def _finish_progress(self, sampler, job_id, progress, out_path, host, cwd,
                               agent_workload) -> None:
        """Stop sampling; a job reporting through its output gets one last look at it."""
        await self._stop_progress(sampler)
        if sampler is not None and progress.get("mode") == "output":
            await self._sample_progress_once(
                job_id, progress, out_path, host, cwd, agent_workload,
            )

    @staticmethod
    async def _stop_progress(sampler) -> None:
        if sampler is not None:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)

    async def _wait_run(self, job_id, finished, out_path: Path, interval: float) -> None:
        last_progress = time.time()
        while not finished():
            await asyncio.sleep(interval)
            now = time.time()
            if now - last_progress > OUTPUT_PROGRESS_INTERVAL:
                tail = await asyncio.to_thread(_read_run_tail, out_path)
                await _try_best_effort_db_write(
                    bg_update_output, job_id, tail,
                    job_id=job_id, op_name="bg_update_output",
                )
                last_progress = now

    async def _finish_run(self, job_id, exit_code, full_output, message, target_name,
                          target_scope, success_file, success_pattern) -> None:
        if exit_code != 0:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                f"Process exited with exit code {exit_code}", full_output,
            )
            return

        validation_error = ""
        if success_file:
            validation_error = await asyncio.to_thread(
                _validate_success_file, success_file, success_pattern,
            )
        if validation_error:
            await self._fail_notify(
                job_id, message, target_name, target_scope,
                validation_error, full_output,
            )
            return

        trigger_msg = f"{message}\nExit code: 0"
        await self._trigger(job_id, trigger_msg, target_name, target_scope, full_output)

bg_manager = BgJobManager()
