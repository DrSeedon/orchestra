"""Per-turn append-only JSONL spool, torn-tail recovery, and bounded GC."""
from __future__ import annotations
import json, math, os, re, stat, time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .protocol import ERR_DIGEST_MISMATCH, ERR_SPOOL_GAP, RpcError, b64_decode, b64_encode, sha256_hex
VALID_STREAMS = frozenset({"stdout", "stderr", "meta", "terminal"})
DEFAULT_DONE_RETENTION_S = DEFAULT_UNACKED_RETENTION_S = 72 * 3600.0
DEFAULT_MAX_SPOOL_BYTES, DEFAULT_MAX_TURN_BYTES = 1024 * 1024 * 1024, 256 * 1024 * 1024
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
    fsync_dir(path.parent)
def fsync_dir(path: Path) -> None:
    with _open_fd(path, os.O_RDONLY | os.O_DIRECTORY) as fd:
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
    snapshot: os.stat_result | None = None
    validation_pending: bool = False; recovered: bool = False; readers: int = 0
    def observe(self, rec):
        seq, digest = rec["seq"], rec["sha256"]
        self.last_seq = seq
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
        if not isinstance(rec, dict):
            return None
        seq, ts, stream, b64, digest = rec.get("seq"), rec.get("ts"), rec.get("stream"), rec.get("data_b64"), rec.get("sha256")
        if type(seq) is not int or seq <= 0 or type(ts) not in (int, float) or not math.isfinite(ts) or stream not in VALID_STREAMS or not isinstance(b64, str) or not isinstance(digest, str):
            return None
        return rec if sha256_hex(b64_decode(b64)) == digest else None
    except (ValueError, TypeError, RecursionError, OverflowError, RpcError):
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
        self.receipt_budget, self.deferred = 16 * 1024 * 1024, set()
    def ensure_dirs(self) -> None:
        for d in (self.state_dir, self.state_dir / "turns", self.active_dir, self.done_dir, self.quarantine_dir, self.reservations_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not stat.S_ISDIR(d.lstat().st_mode):
                raise NotADirectoryError(d)
            with suppress(OSError):
                os.chmod(d, 0o700, follow_symlinks=False)
    def save_reservation(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        atomic_write_json(self.reservations_dir / f"{kind}-{key}.json", payload)
    def load_reservation(self, kind: str, key: str) -> dict[str, Any] | None:
        with suppress(OSError, ValueError, RecursionError):
            fd = os.open(self.reservations_dir / f"{kind}-{key}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                data = json.load(file) if stat.S_ISREG(os.fstat(fd).st_mode) else None
            return data if isinstance(data, dict) else None
        return None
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
        vars(st).update(vars(result), recovered=True, readers=st.readers)
        return records
    def append(self, turn_id: str, stream: str, data: bytes) -> dict[str, Any]:
        if stream not in VALID_STREAMS:
            raise ValueError(f"invalid stream: {stream!r}")
        st = self.open_turn(turn_id)
        seq, digest, ts = st.last_seq + 1, sha256_hex(data), time.time()
        rec = {"seq": seq, "ts": ts, "stream": stream, "data_b64": b64_encode(data), "sha256": digest}
        line = json.dumps(rec, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        if stream != "terminal" and st.size_bytes + len(line) > self.max_turn_bytes:
            st.spool_gap, st.gap_reason, st.last_seq = True, st.gap_reason or "turn_spool_max_bytes", seq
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
        path = self.active_path(turn_id)
        if not path.exists():
            path = self.done_path(turn_id)
            if not path.exists():
                return []
        with _open_fd(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as fh:
            return [r for line in fh if (r := _validate_record(line)) is not None and r["seq"] > after_seq]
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
            if proof == {"seq": through_seq, "sha256": committed_sha256} and (reservation := self.load_reservation("turn", turn_id)):
                self.save_reservation("turn", turn_id, {**reservation, "completion": proof})
                result["committed"] = True
            return result
        if not terminal_digest or terminal_digest != st.terminal_digest:
            raise RpcError(ERR_DIGEST_MISMATCH, "terminal_digest mismatch; refusing to archive unacked terminal", {"expected_seq": st.terminal_seq})
        if st.spool_gap or st.torn_tail_bytes or st.terminal_seq != st.last_seq or self.quarantined(st):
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
        return any(self.quarantine_dir.glob(f"{st.turn_id}.*.torn"))
    def retire_committed(self, st: SpoolState, reservation: dict[str, Any]) -> bool:
        receipt = reservation.get("completion")
        if reservation.get("turn_id") != st.turn_id or not isinstance(receipt, dict) or type(receipt.get("seq")) is not int:
            return False
        if st.validation_pending and (not st.last_seq or st.last_stdout == (receipt["seq"], receipt.get("sha256"))):
            if receipt["seq"] > 0 and re.fullmatch("[0-9a-f]{64}", str(receipt.get("sha256"))):
                if st.size_bytes > self.receipt_budget:
                    self.deferred.add(st.turn_id)
                    return False
                self.receipt_budget -= st.size_bytes
                self.open_turn(st.turn_id)
        proof = self._completion(st)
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
    def run_gc(self, *, now: float | None = None, running_turn_ids: set[str] | None = None, inventory=None, limit: int | None = None) -> dict[str, Any]:
        now, running = time.time() if now is None else now, running_turn_ids or set()
        active, done, quarantine = self.gc_inventory() if inventory is None else inventory
        total = sum({(info.st_dev, info.st_ino): info.st_size for entries in (active, done, quarantine) for info, _ in entries}.values())
        del_done = del_unacked = checked = 0
        for info, path in (*active, *done):
            if limit is not None and del_done + del_unacked >= limit:
                break
            if path.suffix != ".jsonl":
                continue
            is_active = path.parent == self.active_dir
            st = self._spools.get(path.stem)
            if is_active:
                if st is None or st.readers or path.stem in running or not _same_file(st.snapshot, info) or not st.expired(now - self.unacked_retention_s):
                    continue
                if st.validation_pending and inventory is None and checked < 64:
                    checked += 1
                    self.open_turn(st.turn_id)
                if st.validation_pending or not st.expired(now - self.unacked_retention_s) or self.quarantined(st):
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
                if is_active:
                    self._spools.pop(path.stem, None); del_unacked += 1
                else:
                    del_done += 1
        return {"deleted_done": del_done, "deleted_unacked_expired": del_unacked, "deleted_quarantine": 0, "total_bytes": total, "over_cap": total > self.max_total_bytes}
    def pending_gc(self, active):
        cutoff = time.time() - self.unacked_retention_s
        return [s for info, p in active if (s := self._spools.get(p.stem)) and p == s.path and not s.readers and _same_file(s.snapshot, info)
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
