"""Process and turn execution manager for orchestra-runner."""
from __future__ import annotations
import asyncio, json, os, signal, time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from .cgroups import CgroupManager, ProcessPlacement
from .protocol import ERR_CONFLICT, ERR_INVALID_PARAMS, ERR_PROC_DEAD, ERR_SPAWN_FAILED, ERR_UNKNOWN_PROC, ERR_UNKNOWN_TURN
from .protocol import MAX_FRAME_BYTES, RpcError, b64_decode, sha256_hex, validate_id
from .spool import SpoolState, SpoolStore
_IDLE_RING_MAX_BYTES, _READ_CHUNK_BYTES = 1024 * 1024, 65536
def parse_signal(sig: str | int) -> int:
    if isinstance(sig, int) and not isinstance(sig, bool):
        return sig
    if isinstance(sig, str):
        name = sig.strip().upper()
        val = getattr(signal, name if name.startswith("SIG") else f"SIG{name}", None)
        if isinstance(val, int):
            return int(val)
    raise RpcError(ERR_INVALID_PARAMS, f"invalid signal: {sig!r}")
def process_start_ticks(pid: int) -> str:
    with suppress(OSError):
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()
        return fields[19] if len(fields) > 19 else ""
    return ""
def merge_env(env: dict[str, str] | None) -> dict[str, str]:
    if env is not None and not isinstance(env, dict):
        raise RpcError(ERR_INVALID_PARAMS, "env must be an object")
    return dict(os.environ) | {str(k): str(v) for k, v in (env or {}).items()}
@dataclass
class TurnSubscriber:
    generation: int; send_frame: Callable[[str, dict[str, Any], str | None], None]; last_sent_seq: int = 0
@dataclass
class ManagedTurn:
    turn_id: str; proc_id: str; command_id: str; instance_id: str; spool: SpoolState
    deadline_at: float | None = None; started_at: float = field(default_factory=time.time)
    state: str = "active"; terminal_reason: str | None = None
    deadline_task: asyncio.Task[None] | None = None; subscriber: TurnSubscriber | None = None
    def summary(self) -> dict[str, Any]:
        s = self.spool
        return {
            "turn_id": self.turn_id, "proc_id": self.proc_id, "state": self.state,
            **({"validation_pending": True} if s.validation_pending else {}),
            "first_seq": s.first_seq, "last_seq": s.last_seq, "acked_seq": s.acked_seq,
            "spool_gap": s.spool_gap, "gap_reason": s.gap_reason, "terminal_digest": s.terminal_digest,
            "deadline_at": self.deadline_at, "instance_id": self.instance_id,
        }
@dataclass
class ManagedProcess:
    proc_id: str; placement: ProcessPlacement; process: asyncio.subprocess.Process; pid: int; start_ticks: str
    started_at: float = field(default_factory=time.time); exited_at: float | None = None; exit_code: int | None = None
    state: str = "running"; stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    commands: dict[str, dict[str, Any]] = field(default_factory=dict); active_turn: ManagedTurn | None = None
    idle_buffer: deque[tuple[str, bytes]] = field(default_factory=deque); idle_bytes: int = 0
    stdout_task: asyncio.Task[None] | None = None; stderr_task: asyncio.Task[None] | None = None; wait_task: asyncio.Task[None] | None = None
    def summary(self) -> dict[str, Any]:
        return {
            "proc_id": self.proc_id, "pid": self.pid, "start_ticks": self.start_ticks,
            "state": self.state, "exit_code": self.exit_code, "cgroup_leaf": self.placement.leaf,
            "cgroup_path": str(self.placement.cgroup_path) if self.placement.cgroup_path else None,
            "active_turn_id": self.active_turn.turn_id if self.active_turn else None,
            "started_at": self.started_at, "exited_at": self.exited_at,
        }
class ProcessManager:
    """Owns spawned CLI processes, sole stdin serialization, and per-turn spools."""
    def __init__(self, instance_id: str, spool_store: SpoolStore, cgroups: CgroupManager, *, deadline_int_grace_s: float = 1.0, deadline_term_grace_s: float = 1.0) -> None:
        self.instance_id, self.spool_store, self.cgroups = instance_id, spool_store, cgroups
        self.deadline_int_grace_s, self.deadline_term_grace_s = deadline_int_grace_s, deadline_term_grace_s
        self._procs: dict[str, ManagedProcess] = {}; self._turns: dict[str, ManagedTurn] = {}
        self._proc_fp: dict[str, str] = {}; self._turn_fp: dict[str, str] = {}
    def reload_active_spools(self, *, archive_completed: bool = False) -> None:
        for turn_id, spool in self.spool_store.recover_all_active(preview=archive_completed).items():
            if turn_id in self._turns:
                continue
            res = self.spool_store.load_reservation("turn", turn_id) or {}
            if archive_completed and self.spool_store.retire_committed(spool, res):
                continue
            started = time.time()
            with suppress(ValueError, TypeError, OverflowError):
                started = float(res.get("started_at") or started)
            self._turns[turn_id] = ManagedTurn(
                turn_id, str(res.get("proc_id") or ""), str(res.get("command_id") or ""), str(res.get("instance_id") or self.instance_id),
                spool, res.get("deadline_at"), started, "terminal_unacked" if spool.terminal_seq is not None else "active")
    def running_turn_ids(self) -> set[str]:
        return {t.turn_id for t in self._turns.values() if t.state == "active" and t.proc_id in self._procs and self._procs[t.proc_id].state == "running"}
    def _save_res(self, kind: str, key: str, **fields: Any) -> None:
        self.spool_store.save_reservation(kind, key, {f"{kind}_id": key, "instance_id": self.instance_id, **fields})
    async def spawn(self, *, proc_id: str, cmd: list[str], cwd: str | None = None, env: dict[str, str] | None = None, cgroup_leaf: str = "workers", limits: dict[str, Any] | None = None) -> dict[str, Any]:
        proc_id = validate_id("proc_id", proc_id)
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise RpcError(ERR_INVALID_PARAMS, "cmd must be a non-empty list of strings")
        fp = sha256_hex(json.dumps({"cmd": cmd, "cwd": cwd, "leaf": cgroup_leaf}, sort_keys=True).encode())
        if proc_id in self._procs:
            if self._proc_fp.get(proc_id) != fp:
                raise RpcError(ERR_CONFLICT, f"proc_id {proc_id!r} already reserved with different params")
            return {**self._procs[proc_id].summary(), "idempotent": True}
        try:
            placement = self.cgroups.allocate_process_group(cgroup_leaf, f"proc-{proc_id}", limits)
        except ValueError as exc:
            raise RpcError(ERR_INVALID_PARAMS, str(exc)) from exc
        self._save_res("proc", proc_id, status="reserved", cmd=cmd, cwd=cwd, cgroup_leaf=placement.leaf, fingerprint=fp)
        try:
            sub = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=cwd, env=merge_env(env), start_new_session=True, preexec_fn=self.cgroups.make_preexec_fn(placement),
            )
        except OSError as exc:
            self.cgroups.cleanup_group(placement)
            self._save_res("proc", proc_id, status="failed", error=str(exc))
            raise RpcError(ERR_SPAWN_FAILED, f"spawn failed: {exc}") from exc
        mp = ManagedProcess(proc_id, placement, sub, sub.pid, process_start_ticks(sub.pid))
        self._procs[proc_id], self._proc_fp[proc_id] = mp, fp
        self._save_res("proc", proc_id, status="running", pid=mp.pid, start_ticks=mp.start_ticks, cgroup_leaf=placement.leaf, commands={})
        mp.stdout_task = asyncio.create_task(self._read_stream(mp, "stdout", sub.stdout))
        mp.stderr_task = asyncio.create_task(self._read_stream(mp, "stderr", sub.stderr))
        mp.wait_task = asyncio.create_task(self._wait_exit(mp))
        return {**mp.summary(), "idempotent": False}
    async def write_stdin(self, *, proc_id: str, command_id: str, data_b64: str) -> dict[str, Any]:
        proc_id, command_id, raw = validate_id("proc_id", proc_id), validate_id("command_id", command_id), b64_decode(data_b64)
        if (mp := self._procs.get(proc_id)) is None:
            raise RpcError(ERR_UNKNOWN_PROC, f"unknown proc_id: {proc_id}")
        return await self._write_stdin_locked(mp, command_id, raw)
    async def _write_stdin_locked(self, mp: ManagedProcess, command_id: str, raw: bytes) -> dict[str, Any]:
        digest = sha256_hex(raw)
        async with mp.stdin_lock:
            if (existing := mp.commands.get(command_id)) is not None:
                if existing["sha256"] != digest:
                    raise RpcError(ERR_CONFLICT, f"command_id {command_id!r} reused with different payload")
                return {"proc_id": mp.proc_id, "command_id": command_id, "status": existing["status"], "deduped": True, "bytes_written": existing["bytes"]}
            if mp.state != "running" or mp.process.stdin is None or mp.process.stdin.is_closing():
                raise RpcError(ERR_PROC_DEAD, f"process {mp.proc_id!r} stdin unavailable")
            entry = {"status": "intent", "sha256": digest, "bytes": len(raw), "ts": time.time()}
            mp.commands[command_id] = entry
            self._save_res("proc", mp.proc_id, status="running", pid=mp.pid, commands=mp.commands)
            try:
                mp.process.stdin.write(raw); await asyncio.wait_for(mp.process.stdin.drain(), timeout=5.0)
            except (BrokenPipeError, ConnectionResetError, OSError, asyncio.TimeoutError) as exc:
                entry["status"] = "failed"
                self._save_res("proc", mp.proc_id, status=mp.state, pid=mp.pid, commands=mp.commands)
                raise RpcError(ERR_PROC_DEAD, f"stdin write failed: {exc}") from exc
            entry["status"] = "written"
            self._save_res("proc", mp.proc_id, status="running", pid=mp.pid, commands=mp.commands)
            return {"proc_id": mp.proc_id, "command_id": command_id, "status": "written", "deduped": False, "bytes_written": len(raw)}
    async def kill(self, *, proc_id: str, sig: str | int = "SIGTERM", grace_s: float = 5.0) -> dict[str, Any]:
        if (mp := self._procs.get(validate_id("proc_id", proc_id))) is None:
            raise RpcError(ERR_UNKNOWN_PROC, f"unknown proc_id: {proc_id}")
        signum = parse_signal(sig)
        if mp.state == "running":
            if mp.active_turn is not None:
                self._emit_record(mp.active_turn, "meta", json.dumps({"event": "proc_kill", "signal": signum}).encode())
                mp.active_turn.terminal_reason = mp.active_turn.terminal_reason or "killed"
            await self.cgroups.terminate_and_reap(mp.placement, mp.process, mp.pid, signum, grace_s, mp.wait_task)
        return mp.summary()
    def list_procs(self) -> list[dict[str, Any]]:
        return [mp.summary() for mp in self._procs.values()]
    async def start_turn(self, *, turn_id: str, proc_id: str, command_id: str | None = None, stdin_frame_b64: str = "", deadline_at: float | None = None) -> dict[str, Any]:
        turn_id, proc_id = validate_id("turn_id", turn_id), validate_id("proc_id", proc_id)
        cmd_id = validate_id("command_id", command_id or f"turn-start:{turn_id}")
        raw_stdin = b64_decode(stdin_frame_b64) if stdin_frame_b64 else b""
        stdin_sha = sha256_hex(raw_stdin)
        fp = sha256_hex(json.dumps({"proc_id": proc_id, "command_id": cmd_id, "stdin_sha": stdin_sha}, sort_keys=True).encode())
        if turn_id in self._turns:
            if self._turn_fp.get(turn_id) not in (None, fp):
                raise RpcError(ERR_CONFLICT, f"turn_id {turn_id!r} already reserved with different params")
            return {**self._turns[turn_id].summary(), "idempotent": True}
        if (mp := self._procs.get(proc_id)) is None:
            raise RpcError(ERR_UNKNOWN_PROC, f"unknown proc_id: {proc_id}")
        if mp.state != "running":
            raise RpcError(ERR_PROC_DEAD, f"process {proc_id!r} is not running")
        started_at, dl = time.time(), float(deadline_at) if deadline_at is not None else None
        self._save_res("turn", turn_id, proc_id=proc_id, command_id=cmd_id, stdin_sha256=stdin_sha, write_state="intent" if raw_stdin else "none", deadline_at=dl, started_at=started_at)
        turn = ManagedTurn(turn_id, proc_id, cmd_id, self.instance_id, self.spool_store.open_turn(turn_id), dl, started_at)
        previous = mp.active_turn
        self._turns[turn_id], self._turn_fp[turn_id], mp.active_turn = turn, fp, turn
        if previous is not None:
            if previous.deadline_task is not None:
                previous.deadline_task.cancel()
            reservation = self.spool_store.load_reservation("turn", previous.turn_id) or {}
            if self.spool_store.retire_committed(previous.spool, reservation):
                previous.state, previous.subscriber = "done", None
        if raw_stdin:
            await self._write_stdin_locked(mp, cmd_id, raw_stdin)
            self._save_res("turn", turn_id, proc_id=proc_id, command_id=cmd_id, stdin_sha256=stdin_sha, write_state="written", deadline_at=dl, started_at=started_at)
        if turn.deadline_at is not None:
            turn.deadline_task = asyncio.create_task(self._enforce_deadline(mp, turn))
        return {**turn.summary(), "idempotent": False}
    def attach_turn(self, *, turn_id: str, after_seq: int, generation: int, send_frame: Callable[[str, dict[str, Any], str | None], None], records=None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        turn_id = validate_id("turn_id", turn_id)
        if not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0:
            raise RpcError(ERR_INVALID_PARAMS, "after_seq must be a non-negative integer")
        if (turn := self._turns.get(turn_id)) is None:
            if self.spool_store.done_path(turn_id).exists():
                recs = self.spool_store.read_after(turn_id, after_seq)
                return {"turn_id": turn_id, "proc_id": "", "state": "done", "first_seq": 1 if recs else 0, "last_seq": recs[-1]["seq"] if recs else after_seq, "after_seq": after_seq, "spool_gap": False, "gap_reason": None, "terminal_digest": None, "deadline_at": None, "instance_id": self.instance_id}, recs
            raise RpcError(ERR_UNKNOWN_TURN, f"unknown turn_id: {turn_id}")
        if turn_id not in self.spool_store._spools and not (turn.state == "done" and self.spool_store.done_path(turn_id).exists()):
            raise RpcError(ERR_UNKNOWN_TURN, f"expired turn_id: {turn_id}")
        recs = records if records is not None else self.spool_store.read_after(turn_id, after_seq)
        if turn.state == "active" and turn.spool.terminal_seq is not None:
            turn.state = "terminal_unacked"
        if turn.state == "active":
            turn.subscriber = TurnSubscriber(generation, send_frame, recs[-1]["seq"] if recs else after_seq)
        return {**turn.summary(), "after_seq": after_seq}, recs
    def detach_controller(self, generation: int) -> None:
        for turn in self._turns.values():
            if turn.subscriber is not None and turn.subscriber.generation == generation:
                turn.subscriber = None
    def ack_turn(self, *, turn_id: str, through_seq: int, terminal_digest: str | None = None, committed_sha256: str | None = None) -> dict[str, Any]:
        turn_id = validate_id("turn_id", turn_id)
        if not isinstance(through_seq, int) or isinstance(through_seq, bool) or through_seq < 0:
            raise RpcError(ERR_INVALID_PARAMS, "through_seq must be a non-negative integer")
        try:
            res = self.spool_store.ack_turn(turn_id, through_seq, terminal_digest, committed_sha256)
        except KeyError as exc:
            raise RpcError(ERR_UNKNOWN_TURN, f"unknown turn_id: {turn_id}") from exc
        turn = self._turns.get(turn_id)
        if turn is not None and res.get("committed") and turn.deadline_task is not None:
            turn.deadline_task.cancel()
        if turn is not None and res.get("released"):
            turn.state, turn.subscriber = "done", None
            if (mp := self._procs.get(turn.proc_id)) is not None and mp.active_turn is turn:
                mp.active_turn = None
        return res
    def list_active_turns(self) -> list[dict[str, Any]]:
        return [t.summary() for t in self._turns.values() if t.turn_id in self.spool_store._spools and t.state in ("active", "terminal_unacked")]
    def _emit_record(self, turn: ManagedTurn, stream: str, data: bytes) -> dict[str, Any]:
        rec = self.spool_store.append(turn.turn_id, stream, data)
        if (sub := turn.subscriber) is not None and rec["seq"] > sub.last_sent_seq:
            sub.last_sent_seq = rec["seq"]
            try:
                sub.send_frame(turn.turn_id, rec, turn.spool.terminal_digest if stream == "terminal" else None)
            except Exception:
                turn.subscriber = None
        return rec
    async def _read_stream(self, mp: ManagedProcess, stream_name: str, reader: asyncio.StreamReader | None) -> None:
        if reader is None:
            return
        buf = bytearray()
        while chunk := await reader.read(_READ_CHUNK_BYTES):
            buf.extend(chunk)
            while (nl := buf.find(b"\n")) != -1 or len(buf) >= MAX_FRAME_BYTES:
                cut = nl + 1 if nl != -1 else MAX_FRAME_BYTES
                self._handle_output(mp, stream_name, bytes(buf[:cut])); del buf[:cut]
        if buf:
            self._handle_output(mp, stream_name, bytes(buf))
    def _handle_output(self, mp: ManagedProcess, stream_name: str, frame: bytes) -> None:
        if mp.active_turn is not None and mp.active_turn.state == "active":
            self._emit_record(mp.active_turn, stream_name, frame)
            return
        mp.idle_buffer.append((stream_name, frame)); mp.idle_bytes += len(frame)
        while mp.idle_bytes > _IDLE_RING_MAX_BYTES and mp.idle_buffer:
            mp.idle_bytes -= len(mp.idle_buffer.popleft()[1])
    async def _wait_exit(self, mp: ManagedProcess) -> None:
        rc = await mp.process.wait()
        if tasks := [t for t in (mp.stdout_task, mp.stderr_task) if t is not None]:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                for t in tasks:
                    t.cancel()
        mp.exit_code, mp.exited_at, mp.state = rc, time.time(), "exited"
        self.cgroups.cleanup_group(mp.placement)
        self._save_res("proc", mp.proc_id, status="exited", pid=mp.pid, exit_code=rc, commands=mp.commands)
        if (turn := mp.active_turn) is not None and turn.state == "active":
            if turn.deadline_task is not None and not turn.deadline_task.done():
                turn.deadline_task.cancel()
            payload = {"reason": turn.terminal_reason or "proc_exit", "exit_code": rc, "proc_id": mp.proc_id}
            self._emit_record(turn, "terminal", json.dumps(payload, separators=(",", ":")).encode())
            turn.state = "terminal_unacked"
    async def _enforce_deadline(self, mp: ManagedProcess, turn: ManagedTurn) -> None:
        with suppress(asyncio.CancelledError):
            assert turn.deadline_at is not None
            if (wait_s := turn.deadline_at - time.time()) > 0:
                await asyncio.sleep(wait_s)
            turn.terminal_reason = "deadline_exceeded"
            for sig, grace_s in ((signal.SIGINT, self.deadline_int_grace_s), (signal.SIGTERM, self.deadline_term_grace_s), (signal.SIGKILL, 0.0)):
                if turn.state != "active" or mp.active_turn is not turn or mp.state != "running":
                    return
                self._emit_record(turn, "meta", json.dumps({"event": "deadline_signal", "signal": sig.name}).encode())
                self.cgroups.kill_group(mp.placement, mp.pid, int(sig))
                if grace_s > 0:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(mp.process.wait(), timeout=grace_s)
                        return
    async def shutdown(self, *, kill_children: bool = True) -> None:
        for turn in self._turns.values():
            if turn.deadline_task is not None and not turn.deadline_task.done():
                turn.deadline_task.cancel()
        if kill_children:
            for mp in list(self._procs.values()):
                if mp.state == "running":
                    self.cgroups.kill_group(mp.placement, mp.pid, signal.SIGKILL)
            if tasks := [mp.wait_task for mp in self._procs.values() if mp.wait_task is not None]:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
        for mp in self._procs.values():
            for task in filter(None, (mp.wait_task, mp.stdout_task, mp.stderr_task)):
                task.cancel()
