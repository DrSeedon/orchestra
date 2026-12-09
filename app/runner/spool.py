"""Per-turn append-only JSONL spool, torn-tail recovery, and bounded GC."""
from __future__ import annotations

import json, os, time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import ERR_DIGEST_MISMATCH, RpcError, b64_decode, b64_encode, sha256_hex

VALID_STREAMS = frozenset({"stdout", "stderr", "meta", "terminal"})
DEFAULT_DONE_RETENTION_S, DEFAULT_UNACKED_RETENTION_S = 24 * 3600.0, 72 * 3600.0
DEFAULT_MAX_SPOOL_BYTES, DEFAULT_MAX_TURN_BYTES = 1024 * 1024 * 1024, 256 * 1024 * 1024


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, raw: bytes, *, tmp_name: str | None = None, dir_mode: int = 0o700) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
    tmp = path.with_name(tmp_name or f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    fsync_dir(path.parent)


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


def _validate_record(line: bytes) -> dict[str, Any] | None:
    if not line.endswith(b"\n"):
        return None
    try:
        rec = json.loads(line.decode("utf-8"))
        if not isinstance(rec, dict):
            return None
        seq, ts, stream, b64, digest = rec.get("seq"), rec.get("ts"), rec.get("stream"), rec.get("data_b64"), rec.get("sha256")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0 or not isinstance(ts, (int, float)) or isinstance(ts, bool) or stream not in VALID_STREAMS or not isinstance(b64, str) or not isinstance(digest, str):
            return None
        return rec if sha256_hex(b64_decode(b64)) == digest else None
    except (UnicodeDecodeError, json.JSONDecodeError, RpcError):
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
            with suppress(OSError):
                os.chmod(d, 0o700)

    def save_reservation(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        atomic_write_json(self.reservations_dir / f"{kind}-{key}.json", payload)

    def load_reservation(self, kind: str, key: str) -> dict[str, Any] | None:
        with suppress(OSError, json.JSONDecodeError):
            data = json.loads((self.reservations_dir / f"{kind}-{key}.json").read_text(encoding="utf-8"))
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
        os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
        st = SpoolState(turn_id, path)
        self._spools[turn_id] = st
        return st

    def recover_all_active(self) -> dict[str, SpoolState]:
        self.ensure_dirs()
        return {p.stem: self.recover_turn(p.stem) for p in sorted(self.active_dir.glob("*.jsonl"))}

    def recover_turn(self, turn_id: str) -> SpoolState:
        path = self.active_path(turn_id)
        raw, valid_off, first_seq, last_seq, torn_bytes = path.read_bytes(), 0, 0, 0, 0
        lines = raw.splitlines(keepends=True)
        gap, gap_reason, term_seq, term_ts, term_digest = False, None, None, None, None
        for idx, line in enumerate(lines):
            rec = _validate_record(line)
            if rec is None:
                if idx == len(lines) - 1:
                    torn_bytes = len(raw) - valid_off
                    with suppress(OSError):
                        atomic_write_bytes(self.quarantine_dir / f"{turn_id}.{int(time.time() * 1000)}.torn", raw[valid_off:])
                    fd = os.open(str(path), os.O_WRONLY)
                    try:
                        os.ftruncate(fd, valid_off); os.fsync(fd)
                    finally:
                        os.close(fd)
                    break
                gap, gap_reason, valid_off = True, gap_reason or f"corrupt_interior_line:{idx + 1}", valid_off + len(line)
                continue
            seq = rec["seq"]
            if first_seq == 0:
                first_seq = seq
                if seq != 1:
                    gap, gap_reason = True, gap_reason or f"missing_prefix:first_seq={seq}"
            elif seq != last_seq + 1:
                gap, gap_reason = True, gap_reason or f"seq_gap:{last_seq}->{seq}"
            last_seq, valid_off = seq, valid_off + len(line)
            if rec["stream"] == "terminal":
                term_seq, term_ts, term_digest = seq, float(rec["ts"]), compute_terminal_digest(turn_id, seq, rec["sha256"])
        st = SpoolState(turn_id, path, first_seq, last_seq, 0, valid_off, gap, gap_reason, torn_bytes, term_seq, term_ts, term_digest)
        self._spools[turn_id] = st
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
        fd = os.open(str(st.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            pos = 0
            while pos < len(line):
                n = os.write(fd, line[pos:])
                if n <= 0:
                    raise OSError("short write to spool")
                pos += n
            if stream == "terminal":
                os.fsync(fd)
        finally:
            os.close(fd)
        st.first_seq, st.last_seq, st.size_bytes = st.first_seq or seq, seq, st.size_bytes + len(line)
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
        with open(path, "rb") as fh:
            return [r for line in fh if (r := _validate_record(line)) is not None and r["seq"] > after_seq]

    def ack_turn(self, turn_id: str, through_seq: int, terminal_digest: str | None = None) -> dict[str, Any]:
        st = self._spools.get(turn_id)
        if st is None:
            if self.done_path(turn_id).exists():
                return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": through_seq}
            raise KeyError(turn_id)
        if st.terminal_seq is None or through_seq < st.terminal_seq:
            st.acked_seq = max(st.acked_seq, min(through_seq, st.last_seq))
            return {"turn_id": turn_id, "released": False, "acked_seq": st.acked_seq, "last_seq": st.last_seq, "state": "terminal_unacked" if st.terminal_seq is not None else "active"}
        if not terminal_digest or terminal_digest != st.terminal_digest:
            raise RpcError(ERR_DIGEST_MISMATCH, "terminal_digest mismatch; refusing to archive unacked terminal", {"expected_seq": st.terminal_seq})
        st.acked_seq = max(st.acked_seq, through_seq)
        fd = os.open(str(st.path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(st.path, self.done_path(turn_id))
        fsync_dir(self.active_dir); fsync_dir(self.done_dir)
        self._spools.pop(turn_id, None)
        return {"turn_id": turn_id, "released": True, "state": "done", "acked_seq": st.acked_seq, "terminal_digest": st.terminal_digest}

    def run_gc(self, *, now: float | None = None, running_turn_ids: set[str] | None = None) -> dict[str, Any]:
        now, running = time.time() if now is None else now, running_turn_ids or set()
        del_done = del_unacked = del_q = 0
        for p in list(self.done_dir.glob("*.jsonl")):
            with suppress(OSError):
                if now - p.stat().st_mtime > self.done_retention_s:
                    p.unlink(missing_ok=True); del_done += 1
        for p in list(self.active_dir.glob("*.jsonl")):
            tid, st = p.stem, self._spools.get(p.stem)
            if tid in running or (st is not None and st.terminal_seq is None):
                continue
            with suppress(OSError):
                ref_ts = st.terminal_ts if (st and st.terminal_ts is not None) else p.stat().st_mtime
                if now - ref_ts > self.unacked_retention_s:
                    p.unlink(missing_ok=True); self._spools.pop(tid, None); del_unacked += 1
        q_items, d_items, a_items = (self._dir_entries(d) for d in (self.quarantine_dir, self.done_dir, self.active_dir))
        total = sum(x[1] for x in (*q_items, *d_items, *a_items))
        for items, is_done in ((q_items, False), (d_items, True)):
            for _, sz, p in items:
                if total <= self.max_total_bytes:
                    break
                with suppress(OSError):
                    p.unlink(missing_ok=True); total -= sz
                    del_done, del_q = (del_done + 1, del_q) if is_done else (del_done, del_q + 1)
        return {"deleted_done": del_done, "deleted_unacked_expired": del_unacked, "deleted_quarantine": del_q, "total_bytes": total, "over_cap": total > self.max_total_bytes}

    @staticmethod
    def _dir_entries(d: Path) -> list[tuple[float, int, Path]]:
        out = []
        for p in d.iterdir():
            if p.is_file():
                with suppress(OSError):
                    s = p.stat(); out.append((s.st_mtime, s.st_size, p))
        return sorted(out, key=lambda x: x[0])
