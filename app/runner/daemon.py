"""Unix-socket JSON-RPC 2.0 daemon for orchestra-runner."""
from __future__ import annotations
import asyncio, fcntl, inspect, logging, os, socket, struct, uuid
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .bg import BgJobManager
from .cgroups import CgroupManager
from .procs import ProcessManager
from .protocol import CAPABILITIES, ERR_HELLO_REQUIRED, ERR_INTERNAL, ERR_INVALID_PARAMS, ERR_INVALID_REQUEST, ERR_METHOD_NOT_FOUND
from .protocol import ERR_PROTOCOL_VERSION, ERR_STALE_CONTROLLER, MAX_FRAME_BYTES, PROTOCOL_VERSION, RpcError
from .protocol import decode_message, encode_message, make_error, make_notification, make_result, validate_id
from .spool import DEFAULT_DONE_RETENTION_S, DEFAULT_MAX_SPOOL_BYTES, DEFAULT_UNACKED_RETENTION_S, SpoolStore, _open_fd
logger = logging.getLogger(__name__)
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
def sd_notify(message: str) -> None:
    if not (address := os.environ.get("NOTIFY_SOCKET")):
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with suppress(OSError):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.settimeout(1.0); client.sendto(message.encode("utf-8"), address)
def verify_peer_credentials(writer: asyncio.StreamWriter) -> tuple[int, int]:
    if (sock := writer.get_extra_info("socket")) is None:
        raise PermissionError("missing peer socket")
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.getuid() or pid <= 0:
        raise PermissionError(f"peer uid/pid mismatch: uid={uid} pid={pid}")
    return pid, uid
@dataclass(eq=False)
class _ControllerConn:
    writer: asyncio.StreamWriter; peer_pid: int; task: asyncio.Task[None] | None = None
    generation: int = 0; authenticated: bool = False; preempted: bool = False; closed: bool = False
    def send_obj(self, obj: dict[str, Any]) -> None:
        if not self.closed and not self.writer.is_closing():
            self.writer.write(encode_message(obj))
class RunnerDaemon:
    """Process-only pure-stdlib daemon serving JSON-RPC 2.0 over a 0600 Unix socket."""
    def __init__(self, socket_path: Path | None = None, state_dir: Path | None = None, *, cgroup_root: Path | None = None,
                 done_retention_s: float = DEFAULT_DONE_RETENTION_S, unacked_retention_s: float = DEFAULT_UNACKED_RETENTION_S,
                 max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES, gc_interval_s: float = 300.0, deadline_int_grace_s: float = 1.0, deadline_term_grace_s: float = 1.0) -> None:
        self.socket_path = Path(socket_path or os.environ.get("ORCHESTRA_RUNNER_SOCKET", "/run/orchestra-runner/runner.sock"))
        self.state_dir = Path(state_dir or os.environ.get("ORCHESTRA_RUNNER_STATE_DIR", "/var/lib/orchestra-runner"))
        self.instance_id, self.gc_interval_s = uuid.uuid4().hex, gc_interval_s
        self.spool_store = SpoolStore(self.state_dir, done_retention_s=done_retention_s, unacked_retention_s=unacked_retention_s, max_total_bytes=max_spool_bytes)
        self.cgroups = CgroupManager(service_cgroup=cgroup_root)
        self.procs = ProcessManager(self.instance_id, self.spool_store, self.cgroups, deadline_int_grace_s=deadline_int_grace_s, deadline_term_grace_s=deadline_term_grace_s)
        self.bg = BgJobManager(self.instance_id, self.spool_store, self.cgroups)
        self.controller_generation = 0
        self._connections: set[_ControllerConn] = set()
        self._server = self._gc_task = self._owner = self._active_controller = None
        self._gc_lock, self._stop_lock = asyncio.Lock(), asyncio.Lock()
    async def start(self) -> None:
        self.spool_store.ensure_dirs()
        with ExitStack() as opening:
            fd = opening.enter_context(_open_fd(self.state_dir / ".runner.lock", os.O_RDWR | os.O_CREAT))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.cgroups.setup(); self.procs.reload_active_spools(archive_completed=True)
            self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.socket_path.unlink(missing_ok=True)
            self._server = await asyncio.start_unix_server(self._handle_client, path=str(self.socket_path), limit=MAX_FRAME_BYTES)
            opening.callback(self._server.close)
            os.chmod(self.socket_path, 0o600)
            self._owner = opening.pop_all()
        if self.gc_interval_s > 0:
            self._gc_task = asyncio.create_task(self._gc_loop())
        sd_notify("READY=1")
        logger.info("orchestra-runner ready socket=%s state_dir=%s instance=%s cgroups=%s", self.socket_path, self.state_dir, self.instance_id, self.cgroups.enabled)
    async def stop(self, *, kill_children: bool = True) -> None:
        async with self._stop_lock:
            await self._stop_owned(kill_children)
    async def _stop_owned(self, kill_children: bool) -> None:
        if self._owner is None:
            return
        sd_notify("STOPPING=1")
        if self._gc_task is not None and not self._gc_task.done():
            self._gc_task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(self._gc_task, timeout=1.0)
        self._server.close()
        tasks = [c.task for c in self._connections if c.task and not c.task.done()]
        for conn in list(self._connections):
            conn.closed = True
            with suppress(Exception):
                conn.writer.close()
        for task in tasks:
            task.cancel()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
        self._connections.clear(); self._server = self._active_controller = None
        for manager in (self.procs, self.bg):
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(manager.shutdown(kill_children=kill_children), timeout=5.0)
        with suppress(OSError):
            self.socket_path.unlink(missing_ok=True)
        self._owner.close(); self._owner = None
    async def _gc_loop(self) -> None:
        with suppress(asyncio.CancelledError):
            while True:
                await asyncio.sleep(self.gc_interval_s)
                await self._run_gc()
    async def _run_gc(self) -> dict[str, Any]:
        async with self._gc_lock:
            store = self.spool_store
            inventory = await asyncio.to_thread(store.gc_inventory)
            candidates, protected = {}, self.procs.running_turn_ids()
            for st in store.boot_batch(inventory[0], protected):
                with suppress(OSError):
                    candidates[st.turn_id] = st, (await asyncio.to_thread(store.scan, st))[0]
            for st in store.pending_gc(inventory[0], protected - store.deferred):
                with suppress(OSError):
                    await self._validate(st.turn_id)
                    if st.turn_id in store.deferred and not st.readers and (turn := self.procs._turns[st.turn_id]).proc_id not in self.procs._procs:
                        reservation = store.load_reservation("turn", st.turn_id) or {}
                        store.deferred.discard(st.turn_id)
                        if (not turn.subscriber or reservation.get("instance_id") == turn.instance_id != self.instance_id) and store.retire_committed(st, reservation):
                            turn.state, turn.subscriber = "done", None
            return store.run_gc(running_turn_ids=self.procs.running_turn_ids(), inventory=inventory, candidates=candidates, limit=64)
    async def _validate(self, turn_id, after_seq=None, conn=None):
        store = self.spool_store
        st = store._spools.get(turn_id)
        if st and (st.validation_pending or after_seq is not None and st.recovered and st.size_bytes > 8192):
            # Pin through validation. A concurrent expiry pass must leave this replay intact.
            st.readers += 1
            try:
                scan = await asyncio.to_thread(store.scan, st, after_seq)
                if conn and (conn.preempted or conn.closed):
                    raise RpcError(ERR_STALE_CONTROLLER, "controller generation preempted")
                if store._spools.get(turn_id) is st:
                    return store.finish(st, scan)
            finally:
                st.readers -= 1
    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            peer_pid, _ = verify_peer_credentials(writer)
        except (PermissionError, OSError) as exc:
            logger.warning("rejected untrusted socket peer: %s", exc); writer.close(); return
        conn = _ControllerConn(writer, peer_pid, asyncio.current_task())
        self._connections.add(conn)
        try:
            while line := await reader.readline():
                await self._process_line(conn, line)
                if not conn.closed and not writer.is_closing():
                    await asyncio.wait_for(writer.drain(), timeout=5.0)
        except (ConnectionError, OSError, asyncio.LimitOverrunError, asyncio.TimeoutError, asyncio.CancelledError):
            pass
        finally:
            conn.closed = True; self._connections.discard(conn)
            if conn.generation:
                self.procs.detach_controller(conn.generation)
            if self._active_controller is conn:
                self._active_controller = None
            with suppress(Exception):
                writer.close(); await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    async def _process_line(self, conn: _ControllerConn, line: bytes) -> None:
        req_id: Any = None
        try:
            msg = decode_message(line); req_id = msg.get("id")
            if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
                raise RpcError(ERR_INVALID_REQUEST, "expected JSON-RPC 2.0 request with string method")
            method, params = msg["method"], msg.get("params") if msg.get("params") is not None else {}
            if not isinstance(params, dict):
                raise RpcError(ERR_INVALID_PARAMS, "params must be a JSON object")
            if method == "hello":
                conn.send_obj(make_result(req_id, self._handle_hello(conn, params))); return
            if not conn.authenticated:
                raise RpcError(ERR_HELLO_REQUIRED, "must complete hello handshake first")
            if conn.preempted or conn.generation != self.controller_generation:
                raise RpcError(ERR_STALE_CONTROLLER, "controller generation preempted", {"current_generation": self.controller_generation, "your_generation": conn.generation})
            if params.get("controller_generation") is not None and params["controller_generation"] != self.controller_generation:
                raise RpcError(ERR_STALE_CONTROLLER, "stale controller_generation in params", {"current_generation": self.controller_generation})
            if method in ("turn/attach", "turn/ack", "turn/start"):
                after = params.get("after_seq", 0) if method == "turn/attach" else None
                if after is not None and (type(after) is not int or after < 0):
                    raise RpcError(ERR_INVALID_PARAMS, "invalid after_seq")
                records = await self._validate(validate_id("turn_id", params.get("turn_id")), after, conn)
            if method == "turn/attach":
                self._handle_turn_attach(conn, req_id, params, records); return
            conn.send_obj(make_result(req_id, await self._dispatch(method, params)))
        except RpcError as exc:
            conn.send_obj(make_error(req_id, exc.code, exc.message, exc.data))
        except Exception as exc:
            logger.exception("runner RPC unhandled error")
            conn.send_obj(make_error(req_id, ERR_INTERNAL, f"internal error: {type(exc).__name__}"))
    def _handle_hello(self, conn: _ControllerConn, params: dict[str, Any]) -> dict[str, Any]:
        version = params.get("protocol_version")
        if version != PROTOCOL_VERSION or isinstance(version, bool):
            raise RpcError(ERR_PROTOCOL_VERSION, f"unsupported protocol_version: {version!r}", {"supported": PROTOCOL_VERSION})
        self.controller_generation += 1
        if (prev := self._active_controller) is not None and prev is not conn:
            prev.preempted = True; self.procs.detach_controller(prev.generation)
        conn.generation, conn.authenticated, conn.preempted = self.controller_generation, True, False
        self._active_controller = conn
        return {"protocol_version": PROTOCOL_VERSION, "instance_id": self.instance_id, "capabilities": list(CAPABILITIES), "controller_generation": conn.generation, "peer_pid": conn.peer_pid, "limits": {"max_frame_bytes": MAX_FRAME_BYTES}}
    def _handle_turn_attach(self, conn: _ControllerConn, req_id: Any, params: dict[str, Any], records) -> None:
        def _send_frame(tid: str, rec: dict[str, Any], terminal_digest: str | None) -> None:
            if conn.closed or conn.preempted or conn.generation != self.controller_generation:
                raise ConnectionError("stale or closed controller")
            conn.send_obj(make_notification("turn/frame", {"turn_id": tid, **rec, **({"terminal_digest": terminal_digest} if terminal_digest else {})}))
        info, records = self.procs.attach_turn(turn_id=params.get("turn_id"), after_seq=params.get("after_seq", 0), generation=conn.generation, send_frame=_send_frame, records=records)
        conn.send_obj(make_result(req_id, info))
        for rec in records:
            extra = {"terminal_digest": info["terminal_digest"]} if rec["stream"] == "terminal" and info.get("terminal_digest") else {}
            conn.send_obj(make_notification("turn/frame", {"turn_id": info["turn_id"], **rec, **extra}))
    async def _dispatch(self, method: str, p: dict[str, Any]) -> dict[str, Any]:
        routes = {
            "proc/spawn": lambda: self.procs.spawn(proc_id=p.get("proc_id"), cmd=p.get("cmd"), cwd=p.get("cwd"), env=p.get("env"), cgroup_leaf=p.get("cgroup_leaf", "workers"), limits=p.get("limits")),
            "proc/write": lambda: self.procs.write_stdin(proc_id=p.get("proc_id"), command_id=p.get("command_id"), data_b64=p.get("data_b64")),
            "proc/kill": lambda: self.procs.kill(proc_id=p.get("proc_id"), sig=p.get("signal", "SIGTERM"), grace_s=float(p.get("grace_s", 5.0))),
            "turn/start": lambda: self.procs.start_turn(turn_id=p.get("turn_id"), proc_id=p.get("proc_id"), command_id=p.get("command_id"), stdin_frame_b64=p.get("stdin_frame_b64", ""), deadline_at=p.get("deadline_at")),
            "bg/spawn": lambda: self.bg.spawn(job_id=p.get("job_id"), cmd=p.get("cmd"), cwd=p.get("cwd"), env=p.get("env"), stdout_path=p.get("stdout_path"), rc_path=p.get("rc_path"), timeout_s=p.get("timeout_s")),
            "bg/kill": lambda: self.bg.kill(job_id=p.get("job_id"), sig=p.get("signal", "SIGTERM"), grace_s=float(p.get("grace_s", 5.0))),
            "spool/gc": self._run_gc,
            "proc/list": lambda: {"instance_id": self.instance_id, "procs": self.procs.list_procs()},
            "turn/ack": lambda: self.procs.ack_turn(turn_id=p.get("turn_id"), through_seq=p.get("through_seq"), terminal_digest=p.get("terminal_digest"), committed_sha256=p.get("committed_sha256")),
            "turn/list_active": lambda: {"instance_id": self.instance_id, "turns": self.procs.list_active_turns()},
            "bg/status": lambda: self.bg.status(job_id=p.get("job_id")),
            "bg/list": lambda: {"instance_id": self.instance_id, "jobs": self.bg.list_jobs()},
        }
        if method not in routes:
            raise RpcError(ERR_METHOD_NOT_FOUND, f"unknown method: {method}")
        result = routes[method]()
        return await result if inspect.isawaitable(result) else result
