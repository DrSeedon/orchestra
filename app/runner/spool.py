"""Per-turn append-only JSONL spool, torn-tail recovery, and bounded GC."""
from __future__ import annotations

import json, math, os, stat, time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import ERR_DIGEST_MISMATCH, RpcError, b64_decode, b64_encode, sha256_hex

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
        if turn_id in self._spools:
            return self._spools[turn_id]
        path = self.active_path(turn_id)
        if path.exists():
            return self.recover_turn(turn_id)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600))
        self._spools[turn_id] = st = SpoolState(turn_id, path)
        return st
    def recover_all_active(self) -> dict[str, SpoolState]:
        return {p.stem: self.recover_turn(p.stem) for p in sorted(p for info, p in self._dir_entries(self.active_dir) if info.st_nlink == 1 and p.suffix == ".jsonl")}
    def recover_turn(self, turn_id: str) -> SpoolState:
        path = self.active_path(turn_id)
        with _open_fd(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as file:
            raw = file.read()
            snapshot = os.fstat(fd)
        valid_off = first_seq = last_seq = torn_bytes = 0
        lines = raw.splitlines(keepends=True)
        gap_reason = term_seq = term_ts = term_digest = last_stdout = None
        for idx, line in enumerate(lines):
            rec = _validate_record(line)
            if rec is None:
                if idx == len(lines) - 1:
                    torn_bytes = len(raw) - valid_off
                    with suppress(OSError):
                        atomic_write_bytes(self.quarantine_dir / f"{turn_id}.{int(time.time() * 1000)}.torn", raw[valid_off:])
                    with _open_fd(path, os.O_WRONLY) as fd:
                        os.ftruncate(fd, valid_off); os.fsync(fd)
                        snapshot = os.fstat(fd)
                    break
                gap_reason, valid_off = gap_reason or f"corrupt_interior_line:{idx + 1}", valid_off + len(line)
                continue
            seq = rec["seq"]
            if gap_reason is None and seq != last_seq + 1:
                gap_reason = f"seq_gap:{last_seq}->{seq}" if first_seq else f"missing_prefix:first_seq={seq}"
            first_seq = first_seq or seq
            last_seq, valid_off = seq, valid_off + len(line)
            if rec["stream"] == "stdout":
                last_stdout = (seq, rec["sha256"])
            if rec["stream"] == "terminal":
                term_seq, term_ts, term_digest = seq, float(rec["ts"]), compute_terminal_digest(turn_id, seq, rec["sha256"])
        self._spools[turn_id] = st = SpoolState(turn_id, path, first_seq, last_seq, 0, valid_off, bool(gap_reason), gap_reason, torn_bytes, term_seq, term_ts, term_digest, last_stdout, snapshot)
        return st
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
        st.first_seq, st.last_seq, st.size_bytes = st.first_seq or seq, seq, st.size_bytes + len(line)
        if stream == "stdout":
            st.last_stdout = (seq, digest)
        if stream == "terminal":
            st.terminal_seq, st.terminal_ts, st.terminal_digest = seq, ts, compute_terminal_digest(turn_id, seq, digest)
        return rec
    def read_after(self, turn_id: str, after_seq: int) -> list[dict[str, Any]]:
        st = self._spools.get(turn_id)
        path = st.path if st is not None else self.active_path(turn_id)
        if not path.exists():
            path = self.done_path(turn_id)
            if not path.exists():
                return []
        with _open_fd(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as fh:
            return [r for line in fh if (r := _validate_record(line)) is not None and r["seq"] > after_seq]
    def ack_turn(self, turn_id: str, through_seq: int, terminal_digest: str | None = None, committed_sha256: str | None = None) -> dict[str, Any]:
        st = self._spools.get(turn_id)
        if st is None:
            if self.done_path(turn_id).exists():
                return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": through_seq}
            raise KeyError(turn_id)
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
        st.acked_seq = max(st.acked_seq, through_seq)
        self._archive(st)
        return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": st.acked_seq, "terminal_digest": st.terminal_digest}

    @staticmethod
    def _completion(st: SpoolState) -> dict[str, Any] | None:
        if st.last_stdout and st.terminal_seq is None and not (st.spool_gap or st.torn_tail_bytes):
            return {"seq": st.last_stdout[0], "sha256": st.last_stdout[1]}
        return None
    def retire_committed(self, st: SpoolState, reservation: dict[str, Any]) -> bool:
        proof = self._completion(st)
        if proof is None or proof["seq"] != st.last_seq or reservation.get("completion") != proof or any(self.quarantine_dir.glob(f"{st.turn_id}.*.torn")):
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
            self._spools.pop(st.turn_id, None)
            os.fsync(active); os.fsync(done)
    def run_gc(self, *, now: float | None = None, running_turn_ids: set[str] | None = None, inventory=None, limit: int | None = None) -> dict[str, Any]:
        now, running = time.time() if now is None else now, running_turn_ids or set()
        active, done, quarantine = self.gc_inventory() if inventory is None else inventory
        total = sum({(info.st_dev, info.st_ino): info.st_size for entries in (active, done, quarantine) for info, _ in entries}.values())
        del_done = del_unacked = 0
        for info, path in (*active, *done):
            if limit is not None and del_done + del_unacked >= limit:
                break
            if path.suffix != ".jsonl":
                continue
            is_active = path.parent == self.active_dir
            st = self._spools.get(path.stem)
            if is_active:
                if st is None or path.stem in running or not _same_file(st.snapshot, info) or st.spool_gap or st.torn_tail_bytes or st.terminal_seq != st.last_seq or st.terminal_ts is None or now - st.terminal_ts <= self.unacked_retention_s:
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
