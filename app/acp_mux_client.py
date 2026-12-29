"""Orchestra's asynchronous ACP mux v2 transport."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from app.antigravity_acp import AcpRelayOAuthError, AcpSessionError

SOCKET_NAME = ".acp-mux.sock"
MAX_FRAME = 32 * 1024 * 1024
MAX_TEXT_BLOCK = 256 * 1024
CONTROL_TIMEOUT = 2.0
SETUP_TIMEOUT = 90.0
MCP_REVISION_FEATURE = "mcpRevision"


def external_acp_mux_enabled() -> bool:
    return os.environ.get("ORCHESTRA_EXTERNAL_ACP_MUX", "0").strip().lower() in {"1", "true", "yes", "on"}


class MuxConnectionLost(AcpSessionError):
    """The socket is gone, and its lease with it. A written request has an unknown outcome."""


class MuxRefused(AcpSessionError):
    def __init__(self, error):
        code = error.get("code") if isinstance(error, dict) else None
        self.code = (
            code
            if code in ("cancelled", "uncertain_session", "quota_stop", "unknown_step", "busy",
                        "relay_oauth", "relay_stale", "mcp_revision", "mcp_busy", "mcp_stale", "mcp_resume", "draining")
            else "refused"
        )
        submission = error.get("submission") if isinstance(error, dict) else None
        self.submission = submission if submission in ("none", "possible", "written") else "unknown"
        if self.code == "relay_oauth":
            super().__init__(AcpRelayOAuthError.message)
        elif self.code == "mcp_revision":
            super().__init__("Local ACP mux must serve the same Orchestra MCP revision as the app")
        elif self.code == "mcp_busy":
            super().__init__("Orchestra MCP refresh is waiting for active ACP turns")
        elif self.code == "mcp_resume":
            super().__init__("Local ACP mux could not resume the existing conversation")
        else:
            super().__init__(f"ACP mux request failed ({self.code}, submission={self.submission})")


@dataclass(frozen=True)
class MuxUpdate:
    seq: int
    seq_end: int
    update: dict
    replayed: bool = False


@dataclass(frozen=True)
class MuxTurnEnd:
    result: dict


class AcpMuxClient:
    def __init__(self, home: Path | None = None):
        if home is None:
            from app.backend_antigravity import canonical_profile
            home = canonical_profile()
        self.home = home
        self.path = home / SOCKET_NAME
        self.epoch = None
        self.transport_generation = None
        self.loop = None
        self._writer = None
        self._reader_task = None
        self._pending = {}
        self._next_id = 0
        self._turn = None
        self._callbacks = set()
        self.instance_id = None
        self.minor = 0
        self.features: tuple[str, ...] = ()
        self.detach_config: dict = {}
        self.detach_grace_s: float = 0.0
        self.last_seq: int = 0
        self.attached_meta: dict | None = None

    @property
    def connected(self) -> bool:
        return bool(self._writer and not self._writer.is_closing()
                    and self._reader_task and not self._reader_task.done())

    async def connect(self, *, detach_grace_s: float = 0.0, client_generation: str | None = None,
                      mcp_revision: bool = False):
        if self.connected:
            return
        await self.disconnect()
        self.loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                reader, self._writer = await asyncio.open_unix_connection(self.path, limit=MAX_FRAME)
                self._reader_task = asyncio.create_task(self._read(reader))
                hello_params: dict = {"versions": [2], "readyToWrite": True}
                if mcp_revision:
                    hello_params[MCP_REVISION_FEATURE] = True
                if detach_grace_s and detach_grace_s > 0:
                    hello_params["minor"] = 1
                    hello_params["features"] = ["detach", "attach", "listActive", "stepAck"]
                    hello_params["detachGraceS"] = float(detach_grace_s)
                    client_meta: dict = {"pid": os.getpid()}
                    if client_generation:
                        client_meta["generation"] = client_generation
                    hello_params["client"] = client_meta
                hello = await self._rpc("mux/hello", **hello_params)
                if type(hello.get("version")) is not int or hello["version"] != 2:
                    raise AcpSessionError("ACP mux did not negotiate protocol v2")
                self.instance_id = hello.get("instanceId")
                self.minor = int(hello.get("minor", 0) or 0)
                self.features = tuple(hello.get("features") or ())
                self.detach_config = dict(hello.get("detach") or {})
                self.detach_grace_s = float(self.detach_config.get("graceS", 0.0) or 0.0)
        except (OSError, TimeoutError) as exc:
            await self.disconnect()
            raise AcpSessionError("ACP mux is unavailable") from exc
        except BaseException:
            await self.disconnect()
            raise

    async def _send(self, frame):
        writer = self._writer
        if not self.connected:
            raise MuxConnectionLost("ACP mux connection lost")
        data = (json.dumps(frame, ensure_ascii=False) + "\n").encode()
        if len(data) > MAX_FRAME:
            raise AcpSessionError("ACP mux frame exceeds capacity")
        try:
            async with asyncio.timeout(CONTROL_TIMEOUT):
                writer.write(data)
                await writer.drain()
        except (OSError, TimeoutError):
            writer.transport.abort()
            raise MuxConnectionLost("ACP mux write failed; outcome may be unknown") from None

    async def _rpc(self, method, *, timeout=CONTROL_TIMEOUT, **params):
        self._next_id += 1
        rpc_id = self._next_id
        response = asyncio.get_running_loop().create_future()
        self._pending[rpc_id] = response
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": rpc_id, "method": method, "params": params})
                frame = await response
            if frame is None:
                raise MuxConnectionLost("ACP mux connection lost; outcome may be unknown")
            if "error" in frame:
                raise MuxRefused(frame["error"])
            if not isinstance(frame.get("result"), dict):
                raise AcpSessionError("Invalid ACP mux result")
            return frame["result"]
        except TimeoutError:
            await self.disconnect()
            raise MuxConnectionLost("ACP mux response timed out; outcome may be unknown") from None
        except asyncio.CancelledError:
            # Abandoning a setup RPC can strand a native lease. Close this socket.
            await self.disconnect()
            raise
        finally:
            self._pending.pop(rpc_id, None)

    async def _read(self, reader):
        try:
            while line := await reader.readline():
                if not line.endswith(b"\n"):
                    break  # A terminal or permission request must be complete.
                frame = json.loads(line)
                if not isinstance(frame, dict):
                    raise ValueError("Invalid mux frame")
                if "method" in frame:
                    self._notification(frame)
                elif type(frame.get("id")) is int:
                    pending = self._pending.get(frame["id"])
                    if pending is not None and not pending.done():
                        pending.set_result(frame)
        except (OSError, ValueError, RuntimeError, asyncio.QueueFull):
            pass
        finally:
            if self._writer is not None:
                self._writer.transport.abort()
            for future in self._pending.values():
                if not future.done():
                    future.set_result(None)

    def _notification(self, frame):
        method = frame["method"]
        params = frame.get("params")
        turn = self._turn
        if turn is None or not isinstance(params, dict):
            return
        (
            session_id,
            logical_id,
            step_id,
            updates,
            before_write,
            on_submitted,
            on_permission,
            on_attached,
            include_seq,
        ) = turn
        if params.get("sessionId") != session_id or params.get("stepId") != step_id:
            return
        if logical_id is not None and params.get("logicalTurnId") != logical_id:
            return
        if method == "session/attached":
            self.attached_meta = params
            if on_attached is not None:
                on_attached(params)
        elif method == "session/update" and isinstance(params.get("update"), dict):
            raw_seq = params.get("seq")
            raw_seq_end = params.get("seqEnd", raw_seq)
            if type(raw_seq) is int:
                seq_end = raw_seq_end if type(raw_seq_end) is int else raw_seq
                if seq_end > self.last_seq:
                    self.last_seq = seq_end
                if include_seq:
                    updates.put_nowait(MuxUpdate(
                        seq=raw_seq,
                        seq_end=seq_end,
                        update=params["update"],
                        replayed=bool(params.get("replayed")),
                    ))
                    return
            updates.put_nowait(params["update"])
        elif method == "session/submitted":
            if on_submitted is not None:
                on_submitted()
        elif method in ("prompt/readyToWrite", "session/request_permission") and isinstance(frame.get("id"), str):
            callback = before_write if method == "prompt/readyToWrite" else on_permission
            task = asyncio.create_task(self._reply(frame["id"], method, params, callback))
            self._callbacks.add(task)
            task.add_done_callback(self._callbacks.discard)

    async def _reply(self, rpc_id, method, params, callback):
        result = {}
        try:
            if method == "prompt/readyToWrite":
                if callback is not None:
                    await callback()
                result = {"ready": True}
            elif callback is not None:
                remaining = max(0, min(120, params["deadline"] - time.time()))
                async with asyncio.timeout(remaining):
                    option = await callback(params)
                if option is not None:
                    result = {"optionId": option, "epoch": params.get("epoch")}
        except asyncio.CancelledError:
            raise
        except Exception:
            # Callback failures deny submission/permission. No callback error
            # text crosses the socket.
            pass
        try:
            await self._send({"id": rpc_id, "result": result})
        except AcpSessionError:
            pass

    async def profile_status(self):
        return await self._rpc("profile/status")

    async def quota_snapshot(self, *, refresh: bool = False, force: bool = False):
        params = {}
        if refresh:
            params["refresh"] = True
        if force:
            params["force"] = True
        timeout = 35.0 if refresh else CONTROL_TIMEOUT
        return await self._rpc("profile/quotaSnapshot", timeout=timeout, **params)

    async def prepare_session(self, *, app_session_id, cwd, model, effort=None, mcp_servers=(),
                              resume_session_id=None, mcp_revision=None):
        revision_params = {}
        if mcp_revision is not None:
            if MCP_REVISION_FEATURE not in self.features:
                raise AcpSessionError("Restart the local ACP mux on the app release to enable Orchestra MCP refresh")
            revision_params["mcpRevision"] = mcp_revision
        lease = await self._rpc("session/prepare", timeout=SETUP_TIMEOUT, appSessionId=app_session_id,
                                cwd=str(cwd), model=model, effort=effort, mcpServers=list(mcp_servers),
                                resumeSessionId=resume_session_id, **revision_params)
        if mcp_revision is not None and lease.get("mcpRevision") != mcp_revision:
            await self.disconnect()
            raise AcpSessionError("Local ACP mux did not confirm the Orchestra MCP revision")
        return lease

    async def set_model(self, session_id, model, effort=None):
        return await self._rpc("session/setModel", timeout=SETUP_TIMEOUT, sessionId=session_id,
                               model=model, effort=effort)

    async def check_mcp_grant(self, app_session_id, token, *, proof_verified: bool = False) -> bool:
        params = {"appSessionId": app_session_id, "token": token}
        if proof_verified:
            params["proofVerified"] = True
        result = await self._rpc("mcp/checkGrant", **params)
        return result.get("active") is True

    async def cancel_turn(self, session_id, step_id, *, soft=False):
        params = {"sessionId": session_id, "stepId": step_id}
        if soft:
            params["soft"] = True
        return await self._rpc("session/cancel", **params)

    async def list_active(self) -> dict:
        return await self._rpc("mux/listActive")

    async def ack_step(self, app_session_id: str, step_id: str, through_seq: int | None = None) -> dict:
        params: dict = {"appSessionId": app_session_id, "stepId": step_id}
        if through_seq is not None:
            params["throughSeq"] = int(through_seq)
        return await self._rpc("step/ack", **params)

    async def prompt_turn(self, *, session_id, logical_turn_id, step_id, blocks, model, effort=None,
                          origin="interactive", steered=False, before_write=None, on_submitted=None,
                          on_permission=None, include_seq: bool = False):
        if self._turn is not None:
            raise AcpSessionError("ACP mux turn already active")
        self.last_seq = 0
        updates = asyncio.Queue(maxsize=1024)
        self._turn = (
            session_id, logical_turn_id, step_id, updates, before_write, on_submitted,
            on_permission, None, include_seq,
        )
        # Native ACP already enforces idle and absolute prompt watchdogs.
        request = asyncio.create_task(self._rpc(
            "session/prompt", timeout=None, sessionId=session_id, logicalTurnId=logical_turn_id,
            stepId=step_id, blocks=blocks, model=model, effort=effort, origin=origin, steered=steered,
        ))
        next_update = None
        try:
            while not request.done():
                next_update = asyncio.create_task(updates.get())
                await asyncio.wait((next_update, request), return_when=asyncio.FIRST_COMPLETED)
                if next_update.done():
                    yield next_update.result()
                else:
                    next_update.cancel()
                    await asyncio.gather(next_update, return_exceptions=True)
            while not updates.empty():
                yield updates.get_nowait()
            yield MuxTurnEnd(request.result())
        finally:
            if next_update is not None and not next_update.done():
                next_update.cancel()
                await asyncio.gather(next_update, return_exceptions=True)
            if not request.done():
                request.cancel()
                await self.disconnect()
            await asyncio.gather(request, return_exceptions=True)
            await self._cancel_callbacks()
            self._turn = None

    async def attach_session(self, *, app_session_id: str, session_id: str, step_id: str,
                             after_seq: int = 0, on_attached=None, on_permission=None,
                             include_seq: bool = True):
        if self._turn is not None:
            raise AcpSessionError("ACP mux turn already active")
        self.last_seq = int(after_seq)
        self.attached_meta = None
        updates = asyncio.Queue(maxsize=4096)
        self._turn = (
            session_id, None, step_id, updates, None, None, on_permission, on_attached, include_seq,
        )
        request = asyncio.create_task(self._rpc(
            "session/attach", timeout=None, appSessionId=app_session_id, sessionId=session_id,
            stepId=step_id, afterSeq=int(after_seq),
        ))
        next_update = None
        try:
            while not request.done():
                next_update = asyncio.create_task(updates.get())
                await asyncio.wait((next_update, request), return_when=asyncio.FIRST_COMPLETED)
                if next_update.done():
                    yield next_update.result()
                else:
                    next_update.cancel()
                    await asyncio.gather(next_update, return_exceptions=True)
            while not updates.empty():
                yield updates.get_nowait()
            yield MuxTurnEnd(request.result())
        finally:
            if next_update is not None and not next_update.done():
                next_update.cancel()
                await asyncio.gather(next_update, return_exceptions=True)
            if not request.done():
                request.cancel()
                await self.disconnect()
            await asyncio.gather(request, return_exceptions=True)
            await self._cancel_callbacks()
            self._turn = None

    async def close_session(self, session_id):
        try:
            await self._rpc("session/close", timeout=SETUP_TIMEOUT, sessionId=session_id)
        finally:
            await self.disconnect()

    async def _cancel_callbacks(self):
        callbacks = tuple(self._callbacks)
        for task in callbacks:
            task.cancel()
        await asyncio.gather(*callbacks, return_exceptions=True)

    async def disconnect(self):
        writer, self._writer = self._writer, None
        reader, self._reader_task = self._reader_task, None
        if writer is not None:
            writer.transport.abort()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        for future in self._pending.values():
            if not future.done():
                future.set_result(None)
        await self._cancel_callbacks()
