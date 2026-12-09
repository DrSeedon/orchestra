"""Async Unix-domain socket JSON-RPC 2.0 client for orchestra-runner."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable

from app.runner.protocol import (
    ERR_CONFLICT,
    ERR_STALE_CONTROLLER,
    ERR_UNKNOWN_JOB,
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    RpcError,
    decode_message,
    encode_message,
)

logger = logging.getLogger(__name__)

DEFAULT_RUNNER_SOCKET = "/run/orchestra-runner/runner.sock"
DEFAULT_RPC_TIMEOUT_S = 10.0
DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_CLOSE_TIMEOUT_S = 1.0


def runner_socket_path(override: str | Path | None = None) -> Path:
    """Resolve the orchestra-runner UDS path from explicit override or env."""
    if override is not None:
        return Path(override)
    raw = os.environ.get("ORCHESTRA_RUNNER_SOCKET", "").strip()
    return Path(raw or DEFAULT_RUNNER_SOCKET)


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
        self._transport_seq = 0
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._notification_handlers: dict[str, list[NotificationHandler]] = {}
        self._notification_tasks: set[asyncio.Task[Any]] = set()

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
                return await self._send_hello(timeout_s=rpc_timeout)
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
        await self._close_transport()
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
            return await self._send_hello(timeout_s=rpc_timeout)
        except BaseException:
            await self._close_transport()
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
        except asyncio.CancelledError:
            disconnect_reason = "orchestra-runner client closed"
            raise
        except (ConnectionError, OSError, asyncio.LimitOverrunError) as exc:
            disconnect_reason = f"orchestra-runner read error: {exc}"
        except Exception as exc:
            disconnect_reason = f"orchestra-runner reader error: {type(exc).__name__}: {exc}"
            logger.warning("%s", disconnect_reason)
        finally:
            if self._writer is writer:
                self._authenticated = False
                self._writer = None
                self._reader_task = None
                pending = list(self._pending.values())
                self._pending.clear()
                for fut in pending:
                    if not fut.done():
                        fut.set_exception(RunnerConnectionError(disconnect_reason))
            with suppress(Exception):
                if not writer.is_closing():
                    writer.close()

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
            await self._close_transport()
            raise RunnerConnectionError(f"runner RPC {method} failed: {exc}") from exc
        except asyncio.TimeoutError as exc:
            await self._close_transport()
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
        except RunnerConnectionError:
            if not (retry_on_disconnect and was_ready):
                raise
            logger.info("orchestra-runner connection dropped during %s; reconnecting once", method)
            async with self._connect_lock:
                if self._transport_seq == seq or not self.ready:
                    await self._open_and_hello(timeout_s=rpc_timeout)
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

    async def _close_transport(self) -> None:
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

    async def close(self) -> None:
        """Close the UDS connection cleanly without affecting remote runner processes."""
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
        await self._close_transport()
