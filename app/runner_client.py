"""Async Unix-domain socket JSON-RPC 2.0 client for orchestra-runner."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
import uuid
import weakref

from app.runner.protocol import (
    ERR_CONFLICT,
    ERR_DIGEST_MISMATCH,
    ERR_PROC_DEAD,
    ERR_SPOOL_GAP,
    ERR_STALE_CONTROLLER,
    ERR_UNKNOWN_JOB,
    ERR_UNKNOWN_PROC,
    ERR_UNKNOWN_TURN,
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    RpcError,
    b64_decode,
    b64_encode,
    decode_message,
    encode_message,
)

logger = logging.getLogger(__name__)

DEFAULT_RUNNER_SOCKET = "/run/orchestra-runner/runner.sock"
DEFAULT_RPC_TIMEOUT_S = 20.0
DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_CLOSE_TIMEOUT_S = 1.0
DEFAULT_RUNNER_TURN_DEADLINE_S = 3600.0
DEFAULT_RECONNECT_BACKOFF_S: tuple[float, ...] = (0.05, 0.2, 0.5, 1.0, 2.0, 4.0)
_SAFE_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._:-]+")


def runner_socket_path(override: str | Path | None = None) -> Path:
    """Resolve the orchestra-runner UDS path from explicit override or env."""
    if override is not None:
        return Path(override)
    raw = os.environ.get("ORCHESTRA_RUNNER_SOCKET", "").strip()
    return Path(raw or DEFAULT_RUNNER_SOCKET)


def runner_runtime_enabled(runtime: str) -> bool:
    """Return True iff `runtime` is explicitly enabled in ORCHESTRA_RUNNER_RUNTIMES."""
    name = (runtime or "").strip().lower()
    if not name:
        return False
    raw = os.environ.get("ORCHESTRA_RUNNER_RUNTIMES", "")
    if not raw.strip():
        return False
    enabled = {token.strip().lower() for token in raw.split(",") if token.strip()}
    return name in enabled


def runner_turn_deadline_s() -> float:
    """Wall-clock deadline budget (seconds) enforced by orchestra-runner when web is absent."""
    raw = os.environ.get("ORCHESTRA_RUNNER_TURN_DEADLINE_S", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_RUNNER_TURN_DEADLINE_S


def sanitize_runner_id(value: str, *, prefix: str = "id") -> str:
    """Produce a protocol-valid runner identifier matching `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`."""
    cleaned = _SAFE_ID_SANITIZE_RE.sub("-", str(value or "")).replace("..", "-").strip("._:-")
    if not cleaned:
        cleaned = f"{prefix}-{uuid.uuid4().hex[:12]}"
    if not cleaned[0].isalnum():
        cleaned = f"{prefix}-{cleaned}"
    return cleaned[:128]


class RunnerError(Exception):
    """Base error for orchestra-runner client operations."""


class RunnerUnavailableError(RunnerError):
    """Raised when orchestra-runner socket cannot be reached or connected."""


class RunnerConnectionError(RunnerError):
    """Raised when an active orchestra-runner connection drops or times out."""


class RunnerRpcError(RunnerError):
    """Raised when orchestra-runner returns a JSON-RPC 2.0 error response."""

    def __init__(
        self,
        code: int,
        message: str,
        *,
        data: dict[str, Any] | None = None,
        method: str = "",
    ) -> None:
        prefix = f"{method}: " if method else ""
        super().__init__(f"{prefix}[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data
        self.method = method

    @property
    def is_unknown_job(self) -> bool:
        return self.code == ERR_UNKNOWN_JOB

    @property
    def is_conflict(self) -> bool:
        return self.code == ERR_CONFLICT

    @property
    def is_stale_controller(self) -> bool:
        return self.code == ERR_STALE_CONTROLLER

    @property
    def is_unknown_proc(self) -> bool:
        return self.code == ERR_UNKNOWN_PROC

    @property
    def is_proc_dead(self) -> bool:
        return self.code == ERR_PROC_DEAD

    @property
    def is_unknown_turn(self) -> bool:
        return self.code == ERR_UNKNOWN_TURN

    @property
    def is_digest_mismatch(self) -> bool:
        return self.code == ERR_DIGEST_MISMATCH

    @property
    def is_spool_gap(self) -> bool:
        return self.code == ERR_SPOOL_GAP


NotificationHandler = Callable[[dict[str, Any]], Any]


class RunnerClient:
    """Single-threaded asyncio JSON-RPC 2.0 client for orchestra-runner.service.

    Designed for both PR-3B (`bg/*`) and PR-3C1 (`proc/*`, `turn/*` + streaming
    notifications) over one persistent UDS connection with automatic hello
    handshake, bounded RPC timeouts, and clean reconnect on transport drop.
    """

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        controller_id: str | None = None,
        controller_epoch: int | None = None,
        timeout_s: float = DEFAULT_RPC_TIMEOUT_S,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    ) -> None:
        self._socket_path_override = Path(socket_path) if socket_path is not None else None
        self.controller_id = controller_id or f"orchestra-web-{os.getpid()}"
        self.controller_epoch = (
            int(controller_epoch) if controller_epoch is not None else int(time.time())
        )
        self.timeout_s = float(timeout_s)
        self.connect_timeout_s = float(connect_timeout_s)

        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._closing = False
        self._reconnect_backoff_s: tuple[float, ...] = DEFAULT_RECONNECT_BACKOFF_S
        self._transport_seq = 0
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._notification_handlers: dict[str, list[NotificationHandler]] = {}
        self._notification_tasks: set[asyncio.Task[Any]] = set()
        self._remote_procs: weakref.WeakSet[RemoteProcess] = weakref.WeakSet()

        self.instance_id: str | None = None
        self.controller_generation: int | None = None
        self.capabilities: tuple[str, ...] = ()
        self.limits: dict[str, Any] = {}
        self._authenticated = False
        self._last_hello: dict[str, Any] | None = None

    @property
    def socket_path(self) -> Path:
        return runner_socket_path(self._socket_path_override)

    @property
    def connected(self) -> bool:
        return bool(
            self._writer is not None
            and not self._writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        )

    @property
    def ready(self) -> bool:
        return self.connected and self._authenticated

    async def __aenter__(self) -> "RunnerClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    def add_notification_handler(self, method: str, handler: NotificationHandler) -> None:
        handlers = self._notification_handlers.setdefault(method, [])
        if handler not in handlers:
            handlers.append(handler)

    def remove_notification_handler(self, method: str, handler: NotificationHandler) -> None:
        handlers = self._notification_handlers.get(method)
        if handlers and handler in handlers:
            handlers.remove(handler)
            if not handlers:
                self._notification_handlers.pop(method, None)

    def _register_remote_proc(self, proc: "RemoteProcess") -> None:
        self._remote_procs.add(proc)

    def _unregister_remote_proc(self, proc: "RemoteProcess") -> None:
        self._remote_procs.discard(proc)

    def _active_remote_procs(self) -> list["RemoteProcess"]:
        return [proc for proc in list(self._remote_procs) if proc._is_active_subscription()]

    def _has_active_remote_procs(self) -> bool:
        return any(proc._is_active_subscription() for proc in list(self._remote_procs))

    def _schedule_background_reconnect(self, reason: str) -> None:
        if self._closing or not self._has_active_remote_procs():
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._background_reconnect_loop(reason))

    async def _background_reconnect_loop(self, reason: str) -> None:
        last_exc: Exception | None = None
        try:
            for attempt, delay_s in enumerate(self._reconnect_backoff_s, start=1):
                if self._closing or not self._has_active_remote_procs():
                    return
                if self.ready:
                    return
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                if self._closing or not self._has_active_remote_procs() or self.ready:
                    return
                try:
                    async with self._connect_lock:
                        if self._closing or self.ready:
                            return
                        await self._open_and_hello(timeout_s=self.timeout_s)
                    return
                except (RunnerUnavailableError, RunnerConnectionError, OSError) as exc:
                    last_exc = exc
                    logger.warning(
                        "orchestra-runner background reconnect attempt %d/%d failed (%s): %s",
                        attempt,
                        len(self._reconnect_backoff_s),
                        reason,
                        exc,
                    )
        except asyncio.CancelledError:
            raise
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

        if self._closing or self.ready:
            return
        fatal_reason = f"{reason}; reconnect failed: {last_exc}" if last_exc else reason
        for proc in self._active_remote_procs():
            proc._on_transport_lost(fatal_reason)

    async def _reattach_active_processes(self, *, timeout_s: float) -> int:
        procs = [
            proc
            for proc in list(self._remote_procs)
            if proc._needs_reattach(self._transport_seq, self.controller_generation)
        ]
        if not procs:
            return 0
        reattached = 0
        for proc in procs:
            if not proc._needs_reattach(self._transport_seq, self.controller_generation):
                continue
            tid = proc.turn_id
            if not tid:
                continue
            after_seq = proc._reattach_after_seq()
            try:
                info = await self._rpc_raw(
                    "turn/attach",
                    {"turn_id": tid, "after_seq": int(after_seq)},
                    timeout_s=timeout_s,
                )
            except RunnerRpcError as exc:
                logger.warning(
                    "orchestra-runner re-attach rejected for %s (turn=%s, after_seq=%d): %s",
                    proc.proc_id,
                    tid,
                    after_seq,
                    exc,
                )
                proc._on_transport_lost(f"turn/attach rejected after reconnect: {exc}")
                continue
            proc._handle_reattach_result(
                info,
                transport_seq=self._transport_seq,
                generation=self.controller_generation,
                instance_id=self.instance_id,
            )
            reattached += 1
        logger.info(
            "orchestra-runner reconnected (gen=%s, transport=%s); re-attached %d/%d active process(es)",
            self.controller_generation,
            self._transport_seq,
            reattached,
            len(procs),
        )
        return reattached

    async def connect(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Connect to the runner socket and perform the `hello` handshake if not ready."""
        if self.ready and self._last_hello is not None:
            return dict(self._last_hello)
        async with self._connect_lock:
            if self.ready and self._last_hello is not None:
                return dict(self._last_hello)
            return await self._open_and_hello(timeout_s=timeout_s)

    async def hello(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Ensure connected and execute a `hello` handshake with the runner."""
        async with self._connect_lock:
            if not self.connected:
                return await self._open_and_hello(timeout_s=timeout_s)
            rpc_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
            try:
                res = await self._send_hello(timeout_s=rpc_timeout)
                await self._reattach_active_processes(timeout_s=rpc_timeout)
                return res
            except RunnerConnectionError:
                return await self._open_and_hello(timeout_s=timeout_s)

    async def _ensure_connected(self, *, timeout_s: float | None = None) -> None:
        if self.ready:
            return
        async with self._connect_lock:
            if self.ready:
                return
            await self._open_and_hello(timeout_s=timeout_s)

    async def _open_and_hello(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        self._closing = False
        await self._close_transport(trigger_reconnect=False)
        sock_path = self.socket_path
        conn_timeout = (
            min(self.connect_timeout_s, float(timeout_s))
            if timeout_s is not None
            else self.connect_timeout_s
        )
        rpc_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(sock_path), limit=MAX_FRAME_BYTES),
                timeout=conn_timeout,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise RunnerUnavailableError(
                f"orchestra-runner socket unavailable at {sock_path}: {exc}"
            ) from exc

        self._writer = writer
        self._transport_seq += 1
        self._authenticated = False
        self._reader_task = asyncio.create_task(self._read_loop(reader, writer))
        try:
            hello_res = await self._send_hello(timeout_s=rpc_timeout)
            await self._reattach_active_processes(timeout_s=rpc_timeout)
            return hello_res
        except BaseException:
            await self._close_transport(expected_writer=writer, trigger_reconnect=False)
            raise

    async def _send_hello(self, *, timeout_s: float) -> dict[str, Any]:
        result = await self._rpc_raw(
            "hello",
            {
                "protocol_version": PROTOCOL_VERSION,
                "controller_id": self.controller_id,
                "controller_epoch": self.controller_epoch,
            },
            timeout_s=timeout_s,
        )
        version = result.get("protocol_version")
        if version != PROTOCOL_VERSION or isinstance(version, bool):
            raise RunnerConnectionError(
                f"orchestra-runner protocol_version mismatch: got {version!r}, expected {PROTOCOL_VERSION}"
            )
        self.instance_id = str(result.get("instance_id") or "") or None
        gen = result.get("controller_generation")
        self.controller_generation = int(gen) if isinstance(gen, int) and not isinstance(gen, bool) else None
        self.capabilities = tuple(str(c) for c in (result.get("capabilities") or ()))
        self.limits = dict(result.get("limits") or {})
        self._authenticated = True
        self._last_hello = dict(result)
        return dict(result)

    async def _read_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        disconnect_reason = "orchestra-runner connection closed (EOF)"
        unexpected_drop = False
        try:
            while line := await reader.readline():
                try:
                    msg = decode_message(line)
                except RpcError as exc:
                    disconnect_reason = f"orchestra-runner frame decode error: {exc}"
                    logger.warning("%s", disconnect_reason)
                    break
                if "method" in msg and "id" not in msg:
                    self._dispatch_notification(msg["method"], msg.get("params"))
                    continue
                req_id = msg.get("id")
                if isinstance(req_id, int) and not isinstance(req_id, bool):
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
            unexpected_drop = True
        except asyncio.CancelledError:
            disconnect_reason = "orchestra-runner client closed"
            raise
        except (ConnectionError, OSError, asyncio.LimitOverrunError) as exc:
            disconnect_reason = f"orchestra-runner read error: {exc}"
            unexpected_drop = True
        except Exception as exc:
            disconnect_reason = f"orchestra-runner reader error: {type(exc).__name__}: {exc}"
            logger.warning("%s", disconnect_reason)
            unexpected_drop = True
        finally:
            should_reconnect = False
            if self._writer is writer:
                self._authenticated = False
                self._writer = None
                self._reader_task = None
                pending = list(self._pending.values())
                self._pending.clear()
                for fut in pending:
                    if not fut.done():
                        fut.set_exception(RunnerConnectionError(disconnect_reason))
                if unexpected_drop and not self._closing and self._has_active_remote_procs():
                    should_reconnect = True
            with suppress(Exception):
                if not writer.is_closing():
                    writer.close()
            if should_reconnect:
                self._schedule_background_reconnect(disconnect_reason)

    def _dispatch_notification(self, method: Any, params: Any) -> None:
        if not isinstance(method, str):
            return
        payload = params if isinstance(params, dict) else {}
        handlers = list(self._notification_handlers.get(method) or ())
        for handler in handlers:
            try:
                res = handler(payload)
                if inspect.isawaitable(res):
                    task = asyncio.create_task(self._run_async_handler(method, res))
                    self._notification_tasks.add(task)
                    task.add_done_callback(self._notification_tasks.discard)
            except Exception:
                logger.exception("runner notification handler failed for %s", method)

    @staticmethod
    async def _run_async_handler(method: str, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("runner async notification handler failed for %s", method)

    async def _rpc_raw(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        writer = self._writer
        if (
            writer is None
            or writer.is_closing()
            or self._reader_task is None
            or self._reader_task.done()
        ):
            raise RunnerConnectionError(f"orchestra-runner not connected for {method}")

        self._next_id += 1
        req_id = self._next_id
        payload = encode_message(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        if len(payload) > MAX_FRAME_BYTES:
            raise ValueError(f"runner RPC {method} exceeds MAX_FRAME_BYTES ({len(payload)})")

        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            async with asyncio.timeout(timeout_s):
                async with self._write_lock:
                    if self._writer is not writer or writer.is_closing():
                        raise RunnerConnectionError(
                            f"orchestra-runner connection lost before writing {method}"
                        )
                    writer.write(payload)
                    await writer.drain()
                resp = await fut
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, EOFError, OSError) as exc:
            await self._close_transport(expected_writer=writer, trigger_reconnect=True)
            raise RunnerConnectionError(f"runner RPC {method} failed: {exc}") from exc
        except asyncio.TimeoutError as exc:
            await self._close_transport(expected_writer=writer, trigger_reconnect=True)
            raise RunnerConnectionError(
                f"runner RPC {method} timed out after {timeout_s:.1f}s"
            ) from exc
        finally:
            self._pending.pop(req_id, None)

        if "error" in resp:
            err = resp["error"]
            if isinstance(err, dict):
                code = int(err.get("code", -32603))
                msg = str(err.get("message") or "runner RPC error")
                data = err.get("data") if isinstance(err.get("data"), dict) else None
                raise RunnerRpcError(code, msg, data=data, method=method)
            raise RunnerRpcError(-32603, str(err), method=method)

        result = resp.get("result")
        if not isinstance(result, dict):
            raise RunnerConnectionError(f"runner RPC {method} returned non-object result")
        return result

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        retry_on_disconnect: bool = True,
    ) -> dict[str, Any]:
        """Execute a JSON-RPC 2.0 call with auto-connect and bounded reconnect retry."""
        rpc_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        payload_params = dict(params or {})
        was_ready = self.ready
        await self._ensure_connected(timeout_s=rpc_timeout)
        seq = self._transport_seq
        try:
            return await self._rpc_raw(method, payload_params, timeout_s=rpc_timeout)
        except RunnerConnectionError as exc:
            if not (retry_on_disconnect and was_ready):
                if not self._closing and self._has_active_remote_procs():
                    self._schedule_background_reconnect(str(exc))
                raise
            logger.info("orchestra-runner connection dropped during %s; reconnecting once", method)
            try:
                async with self._connect_lock:
                    if self._transport_seq == seq or not self.ready:
                        await self._open_and_hello(timeout_s=rpc_timeout)
            except BaseException:
                if not self._closing and self._has_active_remote_procs():
                    self._schedule_background_reconnect(str(exc))
                raise
            return await self._rpc_raw(method, payload_params, timeout_s=rpc_timeout)

    # ── Background run job RPCs (PR-3B) ──

    async def bg_spawn(
        self,
        *,
        job_id: str,
        cmd: list[str] | str,
        stdout_path: str | Path,
        rc_path: str | Path,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float | None = None,
        rpc_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "job_id": job_id,
            "cmd": cmd,
            "stdout_path": str(stdout_path),
            "rc_path": str(rc_path),
        }
        if cwd is not None:
            params["cwd"] = str(cwd)
        if env is not None:
            params["env"] = {str(k): str(v) for k, v in env.items()}
        if timeout_s is not None:
            params["timeout_s"] = float(timeout_s)
        return await self.call("bg/spawn", params, timeout_s=rpc_timeout_s, retry_on_disconnect=True)

    async def bg_status(
        self,
        job_id: str,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return await self.call(
            "bg/status",
            {"job_id": job_id},
            timeout_s=timeout_s,
            retry_on_disconnect=True,
        )

    async def bg_kill(
        self,
        job_id: str,
        *,
        signal: str | int = "SIGTERM",
        grace_s: float = 5.0,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = (
            float(timeout_s)
            if timeout_s is not None
            else max(self.timeout_s, float(grace_s) + 5.0)
        )
        return await self.call(
            "bg/kill",
            {"job_id": job_id, "signal": signal, "grace_s": float(grace_s)},
            timeout_s=effective_timeout,
            retry_on_disconnect=True,
        )

    async def bg_list(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("bg/list", {}, timeout_s=timeout_s, retry_on_disconnect=True)

    # ── Process & turn RPCs (PR-3C1) ──

    async def proc_spawn(
        self,
        *,
        proc_id: str,
        cmd: list[str],
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        cgroup_leaf: str = "workers",
        limits: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "proc_id": proc_id,
            "cmd": list(cmd),
            "cgroup_leaf": cgroup_leaf,
        }
        if cwd is not None:
            params["cwd"] = str(cwd)
        if env is not None:
            params["env"] = {str(k): str(v) for k, v in env.items()}
        if limits is not None:
            params["limits"] = dict(limits)
        return await self.call("proc/spawn", params, timeout_s=timeout_s, retry_on_disconnect=True)

    async def proc_write(
        self,
        *,
        proc_id: str,
        command_id: str,
        data: bytes | str | None = None,
        data_b64: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if data_b64 is None:
            if data is None:
                raw = b""
            elif isinstance(data, bytes):
                raw = data
            else:
                raw = str(data).encode("utf-8")
            encoded = b64_encode(raw)
        else:
            encoded = str(data_b64)
        return await self.call(
            "proc/write",
            {"proc_id": proc_id, "command_id": command_id, "data_b64": encoded},
            timeout_s=timeout_s,
            retry_on_disconnect=True,
        )

    async def turn_write(
        self,
        *,
        proc_id: str,
        command_id: str,
        data: bytes | str | None = None,
        data_b64: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Write a keyed stdin frame to a runner-hosted turn's process (`proc/write`)."""
        return await self.proc_write(
            proc_id=proc_id,
            command_id=command_id,
            data=data,
            data_b64=data_b64,
            timeout_s=timeout_s,
        )

    async def proc_kill(
        self,
        proc_id: str,
        *,
        signal: str | int = "SIGTERM",
        grace_s: float = 5.0,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = (
            float(timeout_s)
            if timeout_s is not None
            else max(self.timeout_s, float(grace_s) + 5.0)
        )
        return await self.call(
            "proc/kill",
            {"proc_id": proc_id, "signal": signal, "grace_s": float(grace_s)},
            timeout_s=effective_timeout,
            retry_on_disconnect=True,
        )

    async def proc_list(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("proc/list", {}, timeout_s=timeout_s, retry_on_disconnect=True)

    async def turn_start(
        self,
        *,
        turn_id: str,
        proc_id: str,
        command_id: str | None = None,
        stdin_frame: bytes | str | None = None,
        stdin_frame_b64: str = "",
        deadline_at: float | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if stdin_frame is not None and not stdin_frame_b64:
            raw = stdin_frame if isinstance(stdin_frame, bytes) else str(stdin_frame).encode("utf-8")
            stdin_frame_b64 = b64_encode(raw)
        params: dict[str, Any] = {
            "turn_id": turn_id,
            "proc_id": proc_id,
            "stdin_frame_b64": stdin_frame_b64,
        }
        if command_id is not None:
            params["command_id"] = command_id
        if deadline_at is not None:
            params["deadline_at"] = float(deadline_at)
        return await self.call("turn/start", params, timeout_s=timeout_s, retry_on_disconnect=True)

    async def turn_attach(
        self,
        *,
        turn_id: str,
        after_seq: int = 0,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return await self.call(
            "turn/attach",
            {"turn_id": turn_id, "after_seq": int(after_seq)},
            timeout_s=timeout_s,
            retry_on_disconnect=True,
        )

    async def turn_ack(
        self,
        *,
        turn_id: str,
        through_seq: int,
        terminal_digest: str | None = None,
        committed_sha256: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "turn_id": turn_id,
            "through_seq": int(through_seq),
        }
        if terminal_digest is not None:
            params["terminal_digest"] = terminal_digest
        if committed_sha256 is not None:
            params["committed_sha256"] = committed_sha256
        return await self.call("turn/ack", params, timeout_s=timeout_s, retry_on_disconnect=True)

    async def turn_list_active(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        return await self.call("turn/list_active", {}, timeout_s=timeout_s, retry_on_disconnect=True)

    async def turn_list(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Alias for `turn/list_active`."""
        return await self.turn_list_active(timeout_s=timeout_s)

    async def _close_transport(
        self,
        *,
        expected_writer: asyncio.StreamWriter | None = None,
        trigger_reconnect: bool = False,
    ) -> None:
        if expected_writer is not None and self._writer is not expected_writer:
            return
        writer = self._writer
        reader_task = self._reader_task
        self._writer = None
        self._reader_task = None
        self._authenticated = False

        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(RunnerConnectionError("orchestra-runner connection closed"))

        current = asyncio.current_task()
        if reader_task is not None and not reader_task.done() and reader_task is not current:
            reader_task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(reader_task, timeout=DEFAULT_CLOSE_TIMEOUT_S)

        if writer is not None:
            with suppress(Exception):
                if not writer.is_closing():
                    writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=DEFAULT_CLOSE_TIMEOUT_S)
            except (asyncio.TimeoutError, Exception):
                transport = getattr(writer, "transport", None)
                if transport is not None:
                    with suppress(Exception):
                        transport.abort()

        if trigger_reconnect and not self._closing and self._has_active_remote_procs():
            self._schedule_background_reconnect("orchestra-runner transport closed on RPC error")

    async def close(self) -> None:
        """Close the UDS connection cleanly without affecting remote runner processes."""
        self._closing = True
        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and not reconnect_task.done():
            reconnect_task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(reconnect_task, timeout=DEFAULT_CLOSE_TIMEOUT_S)
        tasks = list(self._notification_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            with suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=DEFAULT_CLOSE_TIMEOUT_S,
                )
        self._notification_tasks.clear()
        await self._close_transport(trigger_reconnect=False)


_SHARED_CLIENTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, RunnerClient]]" = (
    weakref.WeakKeyDictionary()
)


def get_shared_runner_client(socket_path: str | Path | None = None) -> RunnerClient:
    """Return a loop-scoped shared RunnerClient so sessions do not preempt each other."""
    loop = asyncio.get_running_loop()
    resolved = str(runner_socket_path(socket_path))
    by_socket = _SHARED_CLIENTS.get(loop)
    if by_socket is None:
        by_socket = {}
        _SHARED_CLIENTS[loop] = by_socket
    client = by_socket.get(resolved)
    if client is None:
        client = RunnerClient(socket_path=resolved)
        by_socket[resolved] = client
    return client


async def close_shared_runner_client(socket_path: str | Path | None = None) -> None:
    """Close and forget shared RunnerClient(s) on the current loop (does NOT kill remote procs)."""
    loop = asyncio.get_running_loop()
    by_socket = _SHARED_CLIENTS.get(loop)
    if not by_socket:
        return
    if socket_path is not None:
        resolved = str(runner_socket_path(socket_path))
        client = by_socket.pop(resolved, None)
        if client is not None:
            await client.close()
        return
    clients = list(by_socket.values())
    by_socket.clear()
    for client in clients:
        await client.close()


class _RemoteStdinWriter:
    """StreamWriter-compatible stdin facade that sends keyed `proc/write` RPCs."""

    def __init__(self, remote_proc: "RemoteProcess") -> None:
        self._remote_proc = remote_proc
        self._buffer = bytearray()
        self._closing = False

    def write(self, data: bytes) -> None:
        if self._closing:
            raise RuntimeError("remote process stdin is closing")
        self._buffer.extend(data)

    async def drain(self, *, command_id: str | None = None) -> None:
        if not self._buffer:
            return
        payload = bytes(self._buffer)
        self._buffer.clear()
        await self._remote_proc.write(payload, command_id=command_id)

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True
        self._buffer.clear()


class RemoteProcess:
    """Stdio-like handle backed by `RunnerClient` (`proc/*`, `turn/*`, `turn/frame`).

    Feeds decoded stdout/stderr frames into `asyncio.StreamReader` instances while
    preserving exact `(turn_id, seq, sha256)` attribution for every stdout line.
    `detach()` closes the local subscription cleanly WITHOUT killing the remote CLI.
    `ack(seq)` is invoked strictly by the caller after SQLite receipt commit.
    """

    def __init__(
        self,
        client: RunnerClient,
        *,
        proc_id: str,
        pid: int = 0,
        stream_limit: int = 16 * 1024 * 1024,
    ) -> None:
        self.client = client
        self.proc_id = proc_id
        self.pid = int(pid or 0)
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader(limit=stream_limit)
        self.stderr = asyncio.StreamReader(limit=stream_limit)
        self.stdin = _RemoteStdinWriter(self)

        self.turn_id: str | None = None
        self.last_seen_seq: int = 0
        self.acked_seq: int = 0
        self.terminal_seq: int | None = None
        self.terminal_digest: str | None = None
        self.spool_gap: bool = False
        self.gap_reason: str | None = None
        self.attached_info: dict[str, Any] = {}

        self._detached = False
        self._exit_event = asyncio.Event()
        self._write_seq = 0
        self._subscribed = False
        self._attach_active = False
        self._attached_transport_seq = 0
        self._attached_generation: int | None = None
        self._attached_instance_id: str | None = None
        self._eof_after_seq: int | None = None
        self._max_fed_seq_by_turn: dict[str, int] = {}
        self._stdout_fed_bytes = 0
        self._stdout_read_bytes = 0
        self._stdout_seq_spans: deque[tuple[int, str, int, str]] = deque()
        self._frame_handler: NotificationHandler = self._on_turn_frame

    @classmethod
    async def spawn(
        cls,
        client: RunnerClient,
        *,
        proc_id: str,
        cmd: list[str],
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        cgroup_leaf: str = "workers",
        limits: dict[str, Any] | None = None,
        stream_limit: int = 16 * 1024 * 1024,
        bootstrap_turn_id: str | None = None,
    ) -> "RemoteProcess":
        """Spawn a remote CLI process and open a bootstrap turn so handshake stdout streams."""
        info = await client.proc_spawn(
            proc_id=proc_id,
            cmd=cmd,
            cwd=cwd,
            env=env,
            cgroup_leaf=cgroup_leaf,
            limits=limits,
        )
        remote = cls(
            client,
            proc_id=proc_id,
            pid=int(info.get("pid") or 0),
            stream_limit=stream_limit,
        )
        boot_id = bootstrap_turn_id or sanitize_runner_id(f"boot-{proc_id}", prefix="boot")
        await remote.begin_turn(turn_id=boot_id, stdin_frame=b"", deadline_at=None)
        return remote

    @classmethod
    async def attach(
        cls,
        client: RunnerClient,
        *,
        proc_id: str,
        turn_id: str,
        after_seq: int = 0,
        pid: int = 0,
        stream_limit: int = 16 * 1024 * 1024,
        timeout_s: float | None = None,
    ) -> "RemoteProcess":
        """Attach to an already-running or terminal-unacked runner turn at `after_seq`."""
        remote = cls(client, proc_id=proc_id, pid=pid, stream_limit=stream_limit)
        await remote.attach_turn(turn_id=turn_id, after_seq=after_seq, timeout_s=timeout_s)
        return remote

    def _ensure_subscribed(self) -> None:
        if not self._subscribed:
            self.client.add_notification_handler("turn/frame", self._frame_handler)
            self.client._register_remote_proc(self)
            self._subscribed = True

    def _unsubscribe(self) -> None:
        self._attach_active = False
        self._eof_after_seq = None
        if self._subscribed:
            self.client.remove_notification_handler("turn/frame", self._frame_handler)
            self.client._unregister_remote_proc(self)
            self._subscribed = False

    def _is_active_subscription(self) -> bool:
        return bool(
            self._attach_active
            and not self._detached
            and not self._exit_event.is_set()
            and self.turn_id
        )

    def _needs_reattach(self, transport_seq: int, generation: int | None) -> bool:
        if not self._is_active_subscription():
            return False
        if self._attached_transport_seq != transport_seq:
            return True
        if generation is not None and self._attached_generation != generation:
            return True
        return False

    def _reattach_after_seq(self) -> int:
        tid = self.turn_id
        if not tid:
            return 0
        return int(self._max_fed_seq_by_turn.get(tid, 0))

    def _handle_reattach_result(
        self,
        info: dict[str, Any],
        *,
        transport_seq: int,
        generation: int | None,
        instance_id: str | None,
    ) -> None:
        if self._detached or self._exit_event.is_set():
            return
        runner_restarted = bool(
            self._attached_instance_id
            and instance_id
            and instance_id != self._attached_instance_id
        )
        self._attached_transport_seq = transport_seq
        self._attached_generation = generation
        if instance_id:
            self._attached_instance_id = instance_id
        self._apply_attach_info(info)
        state = str(info.get("state") or "")
        info_last_seq = int(info.get("last_seq") or 0)
        fed_seq = self._reattach_after_seq()
        if runner_restarted or state in ("terminal_unacked", "done"):
            if info_last_seq <= fed_seq:
                self._attach_active = False
                self._eof_after_seq = None
                if self.returncode is None:
                    self.returncode = -1
                self._finish_streams()
            else:
                self._eof_after_seq = info_last_seq

    def _on_transport_lost(self, reason: str) -> None:
        if self._detached or self._exit_event.is_set():
            return
        self._attach_active = False
        self._eof_after_seq = None
        if self.returncode is None:
            self.returncode = -1
        logger.warning(
            "RemoteProcess %s (turn=%s) terminating local streams after runner loss: %s",
            self.proc_id,
            self.turn_id,
            reason,
        )
        self._finish_streams()

    async def begin_turn(
        self,
        *,
        turn_id: str,
        command_id: str | None = None,
        stdin_frame: bytes | str | None = None,
        deadline_at: float | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Start a new runner turn on this process and subscribe to its frames from seq 0."""
        if self._detached:
            raise RuntimeError("RemoteProcess is detached")
        self._attach_active = False
        self._eof_after_seq = None
        self._ensure_subscribed()
        self.turn_id = turn_id
        self.last_seen_seq = 0
        self.acked_seq = 0
        self.terminal_seq = None
        self.terminal_digest = None
        self.spool_gap = False
        self.gap_reason = None
        self._max_fed_seq_by_turn.setdefault(turn_id, 0)
        await self.client.turn_start(
            turn_id=turn_id,
            proc_id=self.proc_id,
            command_id=command_id,
            stdin_frame=stdin_frame,
            deadline_at=deadline_at,
            timeout_s=timeout_s,
        )
        info = await self.client.turn_attach(
            turn_id=turn_id,
            after_seq=0,
            timeout_s=timeout_s,
        )
        self._attached_transport_seq = self.client._transport_seq
        self._attached_generation = self.client.controller_generation
        self._attached_instance_id = self.client.instance_id
        if not self._exit_event.is_set():
            self._attach_active = True
        self._apply_attach_info(info)
        return info

    async def attach_turn(
        self,
        *,
        turn_id: str,
        after_seq: int = 0,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Register the frame listener BEFORE sending `turn/attach` so replay frames are never missed."""
        if self._detached:
            raise RuntimeError("RemoteProcess is detached")
        self._attach_active = False
        self._eof_after_seq = None
        self.turn_id = turn_id
        self.last_seen_seq = max(0, int(after_seq))
        self.acked_seq = max(0, int(after_seq))
        self.terminal_seq = None
        self.terminal_digest = None
        self._max_fed_seq_by_turn[turn_id] = max(0, int(after_seq))
        self._ensure_subscribed()
        try:
            info = await self.client.turn_attach(
                turn_id=turn_id,
                after_seq=int(after_seq),
                timeout_s=timeout_s,
            )
        except BaseException:
            self._unsubscribe()
            raise
        self._attached_transport_seq = self.client._transport_seq
        self._attached_generation = self.client.controller_generation
        self._attached_instance_id = self.client.instance_id
        if not self._exit_event.is_set():
            self._attach_active = True
        self._apply_attach_info(info)
        return info

    def _apply_attach_info(self, info: dict[str, Any]) -> None:
        self.attached_info = dict(info)
        self.spool_gap = bool(info.get("spool_gap"))
        self.gap_reason = str(info.get("gap_reason") or "") or None
        if info.get("terminal_digest"):
            self.terminal_digest = str(info["terminal_digest"])
        last_seq = info.get("last_seq")
        if isinstance(last_seq, int) and last_seq > self.last_seen_seq:
            self.last_seen_seq = last_seq
        acked_seq = info.get("acked_seq")
        if isinstance(acked_seq, int) and acked_seq > self.acked_seq:
            self.acked_seq = acked_seq

    def _on_turn_frame(self, params: dict[str, Any]) -> None:
        if self._detached:
            return
        tid = str(params.get("turn_id") or "")
        if not tid or tid != self.turn_id:
            return
        seq = params.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            return
        prev = self._max_fed_seq_by_turn.get(tid, 0)
        if seq <= prev:
            return
        self._max_fed_seq_by_turn[tid] = seq
        if seq > self.last_seen_seq:
            self.last_seen_seq = seq

        stream = str(params.get("stream") or "")
        data_b64 = str(params.get("data_b64") or "")
        sha = str(params.get("sha256") or "")
        try:
            raw = b64_decode(data_b64) if data_b64 else b""
        except RpcError:
            logger.warning("RemoteProcess %s received invalid base64 on seq=%s", self.proc_id, seq)
            return

        if stream == "stdout":
            if raw:
                self._stdout_fed_bytes += len(raw)
                self._stdout_seq_spans.append((self._stdout_fed_bytes, tid, seq, sha))
                self.stdout.feed_data(raw)
        elif stream == "stderr":
            if raw:
                self.stderr.feed_data(raw)
        elif stream == "terminal":
            self._attach_active = False
            self._eof_after_seq = None
            self.terminal_seq = seq
            if params.get("terminal_digest"):
                self.terminal_digest = str(params["terminal_digest"])
            rc: int | None = None
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                if isinstance(payload, dict) and payload.get("exit_code") is not None:
                    rc = int(payload["exit_code"])
            except (ValueError, TypeError):
                rc = None
            self.returncode = rc if rc is not None else -1
            self._finish_streams()
            return

        if self._eof_after_seq is not None and seq >= self._eof_after_seq:
            self._attach_active = False
            self._eof_after_seq = None
            if self.returncode is None:
                self.returncode = -1
            self._finish_streams()

    def _finish_streams(self) -> None:
        if not self.stdout.at_eof():
            self.stdout.feed_eof()
        if not self.stderr.at_eof():
            self.stderr.feed_eof()
        self._exit_event.set()

    def consume_stdout_line(self, nbytes: int) -> tuple[str | None, int | None, str | None]:
        """Advance stdout byte cursor by `nbytes` and return `(turn_id, seq, sha256)` for the line."""
        if nbytes <= 0:
            return None, None, None
        self._stdout_read_bytes += nbytes
        last_tid: str | None = None
        last_seq: int | None = None
        last_sha: str | None = None
        while self._stdout_seq_spans and self._stdout_seq_spans[0][0] <= self._stdout_read_bytes:
            _, last_tid, last_seq, last_sha = self._stdout_seq_spans.popleft()
        if last_tid is None and self._stdout_seq_spans:
            _, last_tid, last_seq, last_sha = self._stdout_seq_spans[0]
        return last_tid, last_seq, last_sha

    async def write(self, data: bytes | str, *, command_id: str | None = None) -> dict[str, Any]:
        """Write raw bytes to the remote process stdin via keyed `proc/write`."""
        if self._detached:
            raise RuntimeError("RemoteProcess is detached")
        if command_id is None:
            self._write_seq += 1
            command_id = sanitize_runner_id(
                f"w-{self.turn_id or self.proc_id}-{self._write_seq}-{uuid.uuid4().hex[:8]}",
                prefix="w",
            )
        else:
            command_id = sanitize_runner_id(command_id, prefix="w")
        return await self.client.turn_write(
            proc_id=self.proc_id,
            command_id=command_id,
            data=data,
        )

    async def ack(
        self,
        through_seq: int,
        *,
        turn_id: str | None = None,
        terminal_digest: str | None = None,
        committed_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Acknowledge committed frames ONLY after SQLite receipt commit."""
        target_turn = turn_id or self.turn_id
        if not target_turn:
            return {"released": False}
        seq = max(0, int(through_seq))
        effective_digest = (
            terminal_digest
            if terminal_digest is not None
            else (self.terminal_digest if (self.terminal_seq is not None and seq >= self.terminal_seq) else None)
        )
        res = await self.client.turn_ack(
            turn_id=target_turn,
            through_seq=seq,
            terminal_digest=effective_digest,
            committed_sha256=committed_sha256,
        )
        if seq > self.acked_seq:
            self.acked_seq = seq
        return res

    async def detach(self) -> None:
        """Close local subscription cleanly WITHOUT killing or signalling the remote CLI process."""
        if self._detached:
            return
        self._detached = True
        self._unsubscribe()
        self.stdin.close()
        self._finish_streams()

    async def kill(self, *, signal: str | int = "SIGTERM", grace_s: float = 5.0) -> dict[str, Any] | None:
        """Explicitly terminate the remote process via `proc/kill` (used on disconnect/recycle)."""
        self._unsubscribe()
        self.stdin.close()
        try:
            res = await self.client.proc_kill(self.proc_id, signal=signal, grace_s=grace_s)
            exit_code = res.get("exit_code") if isinstance(res, dict) else None
            self.returncode = int(exit_code) if exit_code is not None else 0
            return res
        except RunnerRpcError as exc:
            if exc.is_unknown_proc or exc.is_proc_dead:
                if self.returncode is None:
                    self.returncode = 0
                return None
            raise
        finally:
            self._finish_streams()

    def terminate(self) -> None:
        """Best-effort non-async compatibility hook; prefer `await remote_proc.kill()`."""
        self.stdin.close()

    async def wait(self) -> int | None:
        """Wait for remote process exit (returns None immediately if detached)."""
        await self._exit_event.wait()
        return self.returncode
