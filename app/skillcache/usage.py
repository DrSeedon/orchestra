"""Lightweight, best-effort invocation origin counters for SkillCache sunset evaluation."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import time


SURFACES = frozenset({"mcp", "cli", "http", "hints"})
DEFAULT_WINDOW_DAYS = 14.0
DEFAULT_LOG_FILENAME = "skillcache-usage.jsonl"
ENV_USAGE_LOG = "ORCHESTRA_SKILLCACHE_USAGE_LOG"
_SAFE_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,64}$")


def usage_log_path() -> Path:
    explicit = os.environ.get(ENV_USAGE_LOG, "").strip()
    if explicit:
        return Path(explicit)
    db_path = os.environ.get("ORCHESTRA_DB_PATH", "").strip()
    if db_path:
        return Path(db_path).parent / DEFAULT_LOG_FILENAME
    return Path(__file__).resolve().parents[2] / "data" / DEFAULT_LOG_FILENAME


def _clean_token(value: object) -> str | None:
    if isinstance(value, str) and _SAFE_TOKEN_RE.fullmatch(value):
        return value
    return None


def record_invocation(
    surface: str,
    action: str,
    *,
    origin: str | None = None,
    skill: str | None = None,
    status: str | None = None,
    ts: float | None = None,
    path: str | Path | None = None,
) -> bool:
    """Append one metadata-only counter line without raising or logging payloads."""
    if surface not in SURFACES:
        return False
    try:
        stamp = float(time.time() if ts is None else ts)
        if not math.isfinite(stamp):
            return False
        entry: dict[str, object] = {
            "ts": stamp,
            "surface": surface,
            "action": _clean_token(action) or "unknown",
        }
        for key, raw in (("origin", origin), ("skill", skill), ("status", status)):
            cleaned = _clean_token(raw)
            if cleaned is not None:
                entry[key] = cleaned
        encoded = (json.dumps(entry, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")

        explicit = path is not None or bool(os.environ.get(ENV_USAGE_LOG, "").strip())
        target = Path(path) if path is not None else usage_log_path()
        if explicit:
            target.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            os.write(fd, encoded)
        finally:
            os.close(fd)
        return True
    except (OSError, ValueError, TypeError):
        return False


def summarize_invocations(
    *,
    window_days: float = DEFAULT_WINDOW_DAYS,
    now: float | None = None,
    path: str | Path | None = None,
) -> dict[str, object]:
    """Summarize invocation counters over the trailing ``window_days`` window."""
    current = float(time.time() if now is None else now)
    cutoff = current - (float(window_days) * 86400.0)
    target = Path(path) if path is not None else usage_log_path()

    by_surface = {name: 0 for name in sorted(SURFACES)}
    by_surface_action: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    total = 0
    invalid_lines = 0
    last_ts: float | None = None

    try:
        stream = target.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return {
            "path": str(target),
            "window_days": float(window_days),
            "cutoff_ts": cutoff,
            "total": 0,
            "by_surface": by_surface,
            "by_surface_action": by_surface_action,
            "by_origin": by_origin,
            "last_ts": None,
            "invalid_lines": 0,
        }

    with stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                invalid_lines += 1
                continue
            if not isinstance(record, dict):
                invalid_lines += 1
                continue
            surface = record.get("surface")
            ts_val = record.get("ts")
            if surface not in SURFACES or not isinstance(ts_val, (int, float)) or isinstance(ts_val, bool):
                invalid_lines += 1
                continue
            ts_float = float(ts_val)
            if not math.isfinite(ts_float):
                invalid_lines += 1
                continue
            if ts_float < cutoff:
                continue
            total += 1
            by_surface[surface] += 1
            action = _clean_token(record.get("action")) or "unknown"
            sa_key = f"{surface}:{action}"
            by_surface_action[sa_key] = by_surface_action.get(sa_key, 0) + 1
            origin = _clean_token(record.get("origin"))
            if origin is not None:
                by_origin[origin] = by_origin.get(origin, 0) + 1
            if last_ts is None or ts_float > last_ts:
                last_ts = ts_float

    return {
        "path": str(target),
        "window_days": float(window_days),
        "cutoff_ts": cutoff,
        "total": total,
        "by_surface": by_surface,
        "by_surface_action": by_surface_action,
        "by_origin": by_origin,
        "last_ts": last_ts,
        "invalid_lines": invalid_lines,
    }
