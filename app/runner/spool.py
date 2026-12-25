"""Per-turn append-only JSONL spool, torn-tail recovery, and bounded GC."""
from __future__ import annotations
import json, math, os, re, stat, time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .protocol import MAX_FRAME_BYTES, ERR_DIGEST_MISMATCH, ERR_SPOOL_GAP, RpcError, b64_decode, b64_encode, sha256_hex
VALID_STREAMS = frozenset({"stdout", "stderr", "meta", "terminal"})
DEFAULT_DONE_RETENTION_S = DEFAULT_UNACKED_RETENTION_S = 72 * 3600.0
DEFAULT_MAX_SPOOL_BYTES, DEFAULT_MAX_TURN_BYTES = 1024 * 1024 * 1024, 256 * 1024 * 1024
LEGACY_TURN_CAP = 256 * 1024 * 1024
@contextmanager
def _open_fd(path: Path | str, flags: int, *, dir_fd: int | None = None):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)
def atomic_write_bytes(path: Path, raw: bytes, *, tmp_name: str | None = None, dir_mode: int = 0o700) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
    tmp = path.with_name(tmp_name or f".{path.name}.tmp.{os.getpid()}")
    with _open_fd(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC) as fd:
        if os.write(fd, raw) != len(raw):
            raise OSError("short write to reservation")
        os.fsync(fd)
    os.replace(tmp, path)
    with _open_fd(path.parent, os.O_RDONLY | os.O_DIRECTORY) as fd:
        os.fsync(fd)
def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_bytes(path, json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
def compute_terminal_digest(turn_id: str, seq: int, data_sha256: str) -> str:
    return sha256_hex(f"{turn_id}:{seq}:{data_sha256}".encode("ascii"))
@dataclass
class SpoolState:
    turn_id: str; path: Path
    first_seq: int = 0; last_seq: int = 0; acked_seq: int = 0; size_bytes: int = 0
    spool_gap: bool = False; gap_reason: str | None = None; torn_tail_bytes: int = 0
    terminal_seq: int | None = None; terminal_ts: float | None = None; terminal_digest: str | None = None
    last_stdout: tuple[int, str] | None = None
    snapshot: os.stat_result | None = None; latest_ts: float = 0; detached_at: float = 0; has_meta: bool = False
    validation_pending: bool = False; recovered: bool = False; readers: int = 0
    def observe(self, rec):
        seq, digest = rec["seq"], rec["sha256"]
        self.last_seq, self.latest_ts = seq, max(self.latest_ts, rec["ts"])
        self.has_meta |= rec["stream"] == "meta"
        if rec["stream"] == "stdout":
            self.last_stdout = (seq, digest)
        if rec["stream"] == "terminal":
            self.terminal_seq, self.terminal_ts = seq, float(rec["ts"])
            self.terminal_digest = compute_terminal_digest(self.turn_id, seq, digest)
    def expired(self, cutoff):
        return self.terminal_ts is not None and self.terminal_ts < cutoff and self.terminal_seq == self.last_seq and not (self.spool_gap or self.torn_tail_bytes)
def _validate_record(line: bytes) -> dict[str, Any] | None:
    if not line.endswith(b"\n"):
        return None
    try:
        rec = json.loads(line.decode("utf-8"))
        seq, ts, stream, b64, digest = rec.get("seq"), rec.get("ts"), rec.get("stream"), rec.get("data_b64"), rec.get("sha256")
        if type(seq) is not int or seq <= 0 or type(ts) not in (int, float) or not math.isfinite(ts) or stream not in VALID_STREAMS or not isinstance(b64, str) or not isinstance(digest, str):
            return None
        return rec if sha256_hex(b64_decode(b64)) == digest else None
    except (ValueError, TypeError, AttributeError, RecursionError, OverflowError, RpcError):
        return None
class SpoolStore:
    """Manages active/done per-turn JSONL spools and keyed reservations."""
    def __init__(self, state_dir: Path, *, done_retention_s: float = DEFAULT_DONE_RETENTION_S, unacked_retention_s: float = DEFAULT_UNACKED_RETENTION_S, max_total_bytes: int = DEFAULT_MAX_SPOOL_BYTES, max_turn_bytes: int = DEFAULT_MAX_TURN_BYTES) -> None:
        self.state_dir = state_dir
        self.active_dir, self.done_dir = state_dir / "turns" / "active", state_dir / "turns" / "done"
        self.quarantine_dir, self.reservations_dir = state_dir / "turns" / "quarantine", state_dir / "reservations"
        self.done_retention_s, self.unacked_retention_s = done_retention_s, unacked_retention_s
        self.max_total_bytes, self.max_turn_bytes = max_total_bytes, max_turn_bytes
        self._spools: dict[str, SpoolState] = {}
        self.receipt_budget, self.deferred, self.cursor = 16 * 1024 * 1024, set(), 0
    def ensure_dirs(self) -> None:
        for d in (self.state_dir, self.state_dir / "turns", self.active_dir, self.done_dir, self.quarantine_dir, self.reservations_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not stat.S_ISDIR(d.lstat().st_mode):
                raise NotADirectoryError(d)
            with suppress(OSError):
                os.chmod(d, 0o700, follow_symlinks=False)
    def save_reservation(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        atomic_write_json(self.reservations_dir / f"{kind}-{key}.json", payload)
    def load_reservation(self, kind: str, key: str, cutoff=None) -> dict[str, Any] | None:
        with suppress(OSError, ValueError, RecursionError), _open_fd(self.reservations_dir, os.O_RDONLY | os.O_DIRECTORY) as root:
            with _open_fd(f"{kind}-{key}.json", os.O_RDONLY, dir_fd=root) as fd, os.fdopen(fd, "rb", closefd=False) as file:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (cutoff is None or info.st_size <= 256 * 1024 and max(info.st_mtime, info.st_ctime) < cutoff):
                    data = json.load(file)
                    return data if isinstance(data, dict) else None
    def active_path(self, turn_id: str) -> Path:
        return self.active_dir / f"{turn_id}.jsonl"
    def done_path(self, turn_id: str) -> Path:
        return self.done_dir / f"{turn_id}.jsonl"
    def open_turn(self, turn_id: str) -> SpoolState:
        if st := self._spools.get(turn_id):
            if st.validation_pending:
                self.finish(st, self.scan(st))
            return st
        path = self.active_path(turn_id)
        if path.exists():
            return self.recover_turn(turn_id)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600))
        self._spools[turn_id] = st = SpoolState(turn_id, path)
        return st
    def recover_all_active(self, *, preview=False) -> dict[str, SpoolState]:
        paths = sorted((p, info) for info, p in self._dir_entries(self.active_dir) if info.st_nlink == 1 and p.suffix == ".jsonl")
        return {p.stem: self.recover_turn(p.stem, preview=preview, snapshot=info) for p, info in paths}
    def recover_turn(self, turn_id: str, *, preview=False, snapshot=None) -> SpoolState:
        path = self.active_path(turn_id)
        st = SpoolState(turn_id, path, snapshot=snapshot or path.lstat())
        if preview and st.snapshot.st_size > 8192:
            st.validation_pending, st.size_bytes = True, st.snapshot.st_size
            with _open_fd(path, os.O_RDONLY) as fd:
                if not _same_file(st.snapshot, os.fstat(fd)):
                    raise OSError("spool changed during preview")
                head = os.pread(fd, 4096, 0).partition(b"\n")[0]
                tail = os.pread(fd, 4096, st.size_bytes - 4096)
            if first := re.match(rb'\{\s*"seq"\s*:\s*([1-9]\d{0,18})\s*,', head):
                st.first_seq = int(first[1])
            elif first := _validate_record(head + b"\n"):
                st.first_seq = first["seq"]
            if last := _validate_record(tail[:-1].rpartition(b"\n")[2] + tail[-1:]):
                st.observe(last)
        else:
            self.finish(st, self.scan(st))
        self._spools[turn_id] = st
        return st
    @staticmethod
    def scan(st: SpoolState, after_seq=None):
        # Read-only even after cancellation. Publish and repair only under the daemon lock.
        result, records, torn = SpoolState(st.turn_id, st.path, snapshot=st.snapshot), [], b""
        with _open_fd(st.path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as file:
            if not _same_file(st.snapshot, os.fstat(fd)):
                raise OSError("spool changed before validation")
            for idx, line in enumerate(file, 1):
                rec = _validate_record(line)
                if rec is None and result.size_bytes + len(line) == st.snapshot.st_size:
                    torn, result.torn_tail_bytes = line, len(line)
                    break
                result.size_bytes += len(line)
                if rec is None:
                    result.gap_reason = result.gap_reason or f"corrupt_interior_line:{idx}"
                    continue
                seq = rec["seq"]
                if result.gap_reason is None and seq != result.last_seq + 1:
                    result.gap_reason = f"seq_gap:{result.last_seq}->{seq}" if result.first_seq else f"missing_prefix:first_seq={seq}"
                result.first_seq = result.first_seq or seq
                result.observe(rec)
                if after_seq is not None and seq > after_seq:
                    records.append(rec)
        result.spool_gap = bool(result.gap_reason)
        return result, torn, records
    def finish(self, st, scan):
        result, torn, records = scan
        with _open_fd(st.path, os.O_WRONLY if torn else os.O_RDONLY) as fd:
            if not _same_file(result.snapshot, os.fstat(fd)):
                raise OSError("spool changed during validation")
            if st.recovered:
                return records
            if torn:
                atomic_write_bytes(self.quarantine_dir / f"{st.turn_id}.{time.time_ns()}.torn", torn)
                os.ftruncate(fd, result.size_bytes); os.fsync(fd)
                result.snapshot = os.fstat(fd)
        if os.path.lexists(self.quarantine_dir / f"{st.turn_id}.cap.torn"):
            result.spool_gap, result.gap_reason = True, "turn_spool_max_bytes"
        vars(st).update(vars(result), recovered=True, readers=st.readers, detached_at=st.detached_at)
        return records
    def append(self, turn_id: str, stream: str, data: bytes) -> dict[str, Any]:
        if stream not in VALID_STREAMS:
            raise ValueError(f"invalid stream: {stream!r}")
        st = self.open_turn(turn_id)
        seq, digest, ts = st.last_seq + 1, sha256_hex(data), time.time()
        rec = {"seq": seq, "ts": ts, "stream": stream, "data_b64": b64_encode(data), "sha256": digest}
        line = json.dumps(rec, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        over_limit = stream != "terminal" and st.size_bytes + len(line) > self.max_turn_bytes
        st.spool_gap |= over_limit
        if st.spool_gap and not st.gap_reason:
            with self._turn_dir(self.quarantine_dir) as root, _open_fd(f"{turn_id}.cap.torn", os.O_CREAT | os.O_WRONLY, dir_fd=root) as fd:
                os.fsync(fd); os.fsync(root)
            st.gap_reason = "turn_spool_max_bytes"
        if over_limit:
            st.last_seq = seq
            return rec
        with _open_fd(st.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND) as fd:
            pos = 0
            while pos < len(line):
                n = os.write(fd, line[pos:])
                if n <= 0:
                    raise OSError("short write to spool")
                pos += n
            if stream == "terminal":
                os.fsync(fd)
            st.snapshot = os.fstat(fd)
        st.first_seq, st.size_bytes = st.first_seq or seq, st.size_bytes + len(line)
        st.observe(rec)
        return rec
    def read_after(self, turn_id: str, after_seq: int) -> list[dict[str, Any]]:
        if (st := self._spools.get(turn_id)) and st.validation_pending:
            return self.finish(st, self.scan(st, after_seq))
        path = self.active_path(turn_id) if self.active_path(turn_id).exists() else self.done_path(turn_id)
        with suppress(FileNotFoundError), _open_fd(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as fh:
            return [r for line in fh if (r := _validate_record(line)) is not None and r["seq"] > after_seq]
        return []
    def ack_turn(self, turn_id: str, through_seq: int, terminal_digest: str | None = None, committed_sha256: str | None = None) -> dict[str, Any]:
        if turn_id not in self._spools:
            if self.done_path(turn_id).exists():
                return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": through_seq}
            raise KeyError(turn_id)
        st = self.open_turn(turn_id)
        if st.terminal_seq is None or through_seq < st.terminal_seq:
            st.acked_seq = max(st.acked_seq, min(through_seq, st.last_seq))
            result = {"turn_id": turn_id, "released": False, "acked_seq": st.acked_seq, "last_seq": st.last_seq, "state": "terminal_unacked" if st.terminal_seq is not None else "active"}
            proof = self._completion(st)
            if proof == {"seq": through_seq, "sha256": committed_sha256} and not self.quarantined(st) and (reservation := self.load_reservation("turn", turn_id)):
                self.save_reservation("turn", turn_id, {**reservation, "completion": proof})
                result["committed"] = True
            return result
        if not terminal_digest or terminal_digest != st.terminal_digest:
            raise RpcError(ERR_DIGEST_MISMATCH, "terminal_digest mismatch; refusing to archive unacked terminal", {"expected_seq": st.terminal_seq})
        if st.readers or st.spool_gap or st.torn_tail_bytes or st.terminal_seq != st.last_seq or self.quarantined(st):
            raise RpcError(ERR_SPOOL_GAP, "cannot archive an incomplete terminal spool")
        st.acked_seq = max(st.acked_seq, through_seq)
        self._archive(st)
        return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": st.acked_seq, "terminal_digest": st.terminal_digest}
    @staticmethod
    def _completion(st: SpoolState) -> dict[str, Any] | None:
        if not st.validation_pending and st.last_stdout and st.terminal_seq is None and not (st.spool_gap or st.torn_tail_bytes):
            return {"seq": st.last_stdout[0], "sha256": st.last_stdout[1]}
        return None
    def quarantined(self, st):
        with suppress(OSError), self._turn_dir(self.quarantine_dir) as fd:
            return any(name.startswith(st.turn_id + ".") for name in os.listdir(fd))
        return True
    def retire_committed(self, st: SpoolState, reservation: dict[str, Any]) -> bool:
        receipt = reservation.get("completion")
        if reservation.get("turn_id") != st.turn_id or not isinstance(receipt, dict) or type(receipt.get("seq")) is not int:
            return False
        if st.validation_pending and receipt["seq"] > 0 and re.fullmatch("[0-9a-f]{64}", str(receipt.get("sha256"))) and (
                not st.last_seq or st.last_stdout == (receipt["seq"], receipt["sha256"])):
            if st.size_bytes > self.receipt_budget:
                self.deferred.add(st.turn_id)
                return False
            self.receipt_budget -= st.size_bytes
            self.open_turn(st.turn_id)
        proof = self._completion(st)
        # Legacy writers could omit a final frame without leaving a sequence gap.
        if st.readers or st.recovered and (self.max_turn_bytes != LEGACY_TURN_CAP or st.size_bytes + 2 * MAX_FRAME_BYTES > LEGACY_TURN_CAP):
            return False
        if proof is None or proof["seq"] != st.last_seq or receipt != proof or self.quarantined(st):
            return False
        with suppress(OSError):
            self._archive(st)
        return st.turn_id not in self._spools
    def _archive(self, st: SpoolState) -> None:
        name = st.path.name
        with self._turn_dir(self.active_dir) as active, self._turn_dir(self.done_dir) as done:
            with _open_fd(name, os.O_RDONLY, dir_fd=active) as fd:
                if not _same_file(st.snapshot, os.fstat(fd)):
                    raise OSError("spool changed before acknowledgement archive")
                os.fsync(fd)
            with suppress(FileNotFoundError):
                os.stat(name, dir_fd=done, follow_symlinks=False)
                raise FileExistsError(name)
            os.replace(name, name, src_dir_fd=active, dst_dir_fd=done)
            self._spools.pop(st.turn_id, None); self.deferred.discard(st.turn_id)
            os.fsync(active); os.fsync(done)
    def retired_boot(self, st, cutoff):
        # A bootstrap has no provider turn or replay attachment. Require a written
        # successor and a durable exit of this exact process in its original runner.
        with suppress(TypeError, KeyError, AttributeError, StopIteration):
            boot = self.load_reservation("turn", st.turn_id, cutoff)
            proc, instance = boot["proc_id"], boot["instance_id"]
            owner = {"proc_id": proc, "instance_id": instance}
            if not re.fullmatch(r"(codex|grok)-[a-zA-Z0-9_-]{1,12}-[a-f0-9]{12}", proc) or not re.fullmatch("[a-f0-9]{32}", instance):
                return False
            if boot != dict(owner, turn_id=f"boot-{proc}", command_id=f"turn-start:{st.turn_id}", deadline_at=None,
                            started_at=boot["started_at"], stdin_sha256=sha256_hex(b""), write_state="none") or st.turn_id != boot["turn_id"]:
                return False
            exited = self.load_reservation("proc", proc, cutoff)
            if not owner.items() <= exited.items() or exited["status"] != "exited" or type(exited["exit_code"]) is not int:
                return False
            command = next(k for k in exited["commands"] if re.fullmatch("start-" + proc[:-12] + "[a-f0-9]{12}", k))
            write, tid = exited["commands"][command], command[6:]
            successor = self.load_reservation("turn", tid, cutoff)
            return (not os.path.lexists(self.done_path(st.turn_id)) and all(type(v) in (float, int) for v in (boot["started_at"], successor["started_at"], write["ts"]))
                    and dict(owner, turn_id=tid, command_id=command, write_state="written", stdin_sha256=write["sha256"]).items() <= successor.items()
                    and write["status"] == "written" and type(write["bytes"]) is int and write["bytes"] > 0
                    and write["sha256"] != sha256_hex(b"") and re.fullmatch("[a-f0-9]{64}", write["sha256"])
                    and 0 < boot["started_at"] <= st.latest_ts <= successor["started_at"] <= write["ts"] < cutoff)
        return False
    def run_gc(self, *, now: float | None = None, running_turn_ids: set[str] | None = None, inventory=None, candidates=(), limit: int | None = None) -> dict[str, Any]:
        now, running = time.time() if now is None else now, running_turn_ids or set()
        cutoff = now - max(DEFAULT_UNACKED_RETENTION_S, self.unacked_retention_s)
        active, done, quarantine = self.gc_inventory() if inventory is None else inventory
        total = sum({(info.st_dev, info.st_ino): info.st_size for entries in (active, done, quarantine) for info, _ in entries}.values())
        counts, checked = dict(deleted_done=0, deleted_unacked_expired=0, deleted_orphan_expired=0, deleted_quarantine=0), 0
        for info, path in (*active, *done):
            if limit is not None and sum(counts.values()) >= limit:
                break
            if path.suffix != ".jsonl":
                continue
            is_active, st = path.parent == self.active_dir, self._spools.get(path.stem)
            if is_active:
                if st is None or st.readers or path.stem in running or not _same_file(st.snapshot, info) or st.spool_gap or st.torn_tail_bytes:
                    continue
                if st.validation_pending and inventory is None and checked < 64 and st.expired(now - self.unacked_retention_s):
                    checked += 1
                    self.open_turn(st.turn_id)
                if st.terminal_seq is None:
                    if self.max_turn_bytes != LEGACY_TURN_CAP or st.turn_id not in candidates or st.detached_at >= cutoff or max(info.st_ctime, info.st_mtime) >= cutoff:
                        continue
                    original, scan = candidates[st.turn_id]
                    if original is not st or scan.terminal_seq or scan.spool_gap or scan.torn_tail_bytes or scan.has_meta or not self.retired_boot(scan, cutoff):
                        continue
                elif st.validation_pending or not st.expired(now - self.unacked_retention_s):
                    continue
                if self.quarantined(st):
                    continue
            elif st is not None or (now - info.st_mtime <= self.done_retention_s and total <= self.max_total_bytes):
                continue
            with suppress(OSError):
                with self._turn_dir(path.parent) as fd:
                    current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                    if not _same_file(info, current):
                        continue
                    os.unlink(path.name, dir_fd=fd)
                total -= info.st_size
                self._spools.pop(path.stem, None)
                counts["deleted_done" if not is_active else "deleted_unacked_expired" if st.terminal_seq else "deleted_orphan_expired"] += 1
        return dict(counts, total_bytes=total, over_cap=total > self.max_total_bytes)
    def boot_batch(self, active, protected=()):
        cutoff = time.time() - max(DEFAULT_UNACKED_RETENTION_S, self.unacked_retention_s)
        eligible = [s for i, p in active if p.name.startswith("boot-") and max(i.st_mtime, i.st_ctime) < cutoff
                    and self.max_turn_bytes == LEGACY_TURN_CAP and 0 < i.st_size <= 1024 * 1024
                    and (s := self._spools.get(p.stem)) and p == s.path and p.stem not in protected and not s.terminal_seq and not s.readers and _same_file(s.snapshot, i)]
        start = self.cursor % max(1, len(eligible))
        self.cursor = start + 16
        return eligible[start:self.cursor]
    def pending_gc(self, active, protected=()):
        cutoff = time.time() - self.unacked_retention_s
        return [s for info, p in active if (s := self._spools.get(p.stem)) and p == s.path and not s.readers and p.stem not in protected and _same_file(s.snapshot, info)
                and (s.turn_id in self.deferred or s.validation_pending and s.expired(cutoff))][:64]
    def gc_inventory(self):
        return tuple(self._dir_entries(d) for d in (self.active_dir, self.done_dir, self.quarantine_dir))
    @contextmanager
    def _turn_dir(self, path: Path):
        flags = os.O_RDONLY | os.O_DIRECTORY
        with _open_fd(self.state_dir, flags) as root, _open_fd("turns", flags, dir_fd=root) as turns, _open_fd(path.name, flags, dir_fd=turns) as fd:
            yield fd
    def _dir_entries(self, d: Path) -> list[tuple[os.stat_result, Path]]:
        out = []
        with suppress(OSError), self._turn_dir(d) as fd, os.scandir(fd) as entries:
            for entry in entries:
                with suppress(OSError):
                    if stat.S_ISREG((info := entry.stat(follow_symlinks=False)).st_mode):
                        out.append((info, d / entry.name))
        return sorted(out, key=lambda x: x[0].st_mtime)
def _same_file(before: os.stat_result | None, after: os.stat_result) -> bool:
    return (before is not None and stat.S_ISREG(after.st_mode) and before.st_nlink == after.st_nlink == 1
            and os.path.samestat(before, after) and before.st_size == after.st_size
            and before.st_ctime_ns == after.st_ctime_ns and before.st_mtime_ns == after.st_mtime_ns)
