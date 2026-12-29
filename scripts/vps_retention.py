#!/usr/bin/env python3
"""Retain only scoped VPS maintenance data. Dry runs never modify files."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

if __package__:
    from .orchestra_backup import _db_retention, _private_retention, _service_paths
else:
    from orchestra_backup import _db_retention, _private_retention, _service_paths


DAY = 86400
DEFAULT_ACP_RETENTION_DAYS = 3.0
DEFAULT_PRIVATE_TASKS_RETENTION_DAYS = 7.0
PRIVATE_TASK_HEAVY_MIN_BYTES = 10 * 1024 * 1024
PRIVATE_TASK_PRESERVED_REPORT_MAX_BYTES = 1 * 1024 * 1024
PRIVATE_TASK_REPORT_SUFFIXES = (
    ".md", ".rst", ".txt", ".py", ".sh", ".yaml", ".yml", ".json",
)
PRIVATE_TASK_HEAVY_SUFFIXES = (
    ".tar.zst", ".tar.gz", ".tgz", ".zip", ".bundle",
    ".log", ".jsonl", ".webm", ".mp4", ".wav", ".sqlite", ".db",
)
_ELF_MAGIC = b"\x7fELF"

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BRAIN = re.compile(UUID, re.IGNORECASE)
CONVERSATION = re.compile(rf"({UUID})\.db(?:-wal|-shm|-journal)?", re.IGNORECASE)
ACP_LOG = re.compile(r"acp-server-[0-9]{8}_[0-9]{6}-([1-9][0-9]*)\.log")
PROJECT_HOMES_DIRNAME = "antigravity-project-homes"  # app/acp_mux_policy.py
PROTECTED = {"antigravity-oauth-token", "settings.json", "config.json", "jetski_state.pbtxt"}


def _parse_positive_days(value: float | str | None, env_key: str, default: float) -> float:
    raw = os.environ.get(env_key, "").strip() if value is None else value
    if raw == "" or raw is None:
        return default
    try:
        days = float(raw)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid retention days for {env_key}: {raw!r}") from error
    if not math.isfinite(days) or days <= 0:
        raise ValueError(f"retention days must be positive for {env_key}: {raw!r}")
    return days


def _real_directory(path: Path) -> bool:
    # Refuse symlinks in intermediate components as well as at the target.
    if path.resolve() != path:
        raise RuntimeError(f"refusing redirected retention path: {path}")
    return path.is_dir()


def _default_secondary_acp_homes(user_home: Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    t3_root = os.environ.get("T3_VPS_ROOT", "").strip()
    if t3_root:
        candidates.append(Path(t3_root) / "antigravity-home")
    base_home = Path.home() if user_home is None else user_home
    candidates.append(base_home / ".local" / "share" / "t3-vps" / "antigravity-home")
    if (
        user_home is None
        and base_home.name == "antigravity-home"
        and base_home.parent.name == "t3-vps"
    ):
        candidates.append(base_home)
    return candidates


def _bound_project_homes(db_path: Path) -> list[Path]:
    """Per-project relay homes recorded by the app, even if a project is no longer enrolled."""
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
            rows = db.execute("SELECT home FROM acp_profile_homes ORDER BY home").fetchall()
    except sqlite3.Error as error:
        if "no such table" not in str(error):  # Expected until the app binds a session.
            print(f"project ACP homes skipped: {error}")
        return []
    return [home for (value,) in rows if (home := Path(value)).parent.name == PROJECT_HOMES_DIRNAME]


def _discover_acp_homes(
    db_path: Path,
    *,
    extra_homes: Sequence[Path] | None = None,
    include_default_secondary: bool = False,
    user_home: Path | None = None,
) -> list[Path]:
    primary = db_path.parent / "antigravity-auth-home"
    homes: list[Path] = [primary]
    seen: set[Path] = set()
    try:
        if primary.exists() and primary.resolve() == primary:
            seen.add(primary)
    except OSError:
        pass

    optional_candidates: list[Path] = []
    if extra_homes:
        optional_candidates.extend(extra_homes)
    env_extra = os.environ.get("ORCHESTRA_ACP_EXTRA_HOMES", "").strip()
    if env_extra:
        for raw in env_extra.split(os.pathsep):
            item = raw.strip()
            if item:
                optional_candidates.append(Path(item))
    if include_default_secondary:
        optional_candidates.extend(_default_secondary_acp_homes(user_home=user_home))
    optional_candidates.extend(_bound_project_homes(db_path))

    for candidate in optional_candidates:
        if not candidate.is_absolute() or candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved != candidate or not candidate.is_dir():
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        homes.append(candidate)
    return homes


def _active_ids(db: sqlite3.Connection) -> tuple[set[str], int]:
    protected: set[str] = set()
    rows = db.execute(
        "SELECT id, session_id, session_id_history FROM sessions WHERE status IS NOT 'archived'"
    ).fetchall()
    for app_id, native_id, history in rows:
        history_entries = json.loads(history or "[]")
        if not isinstance(history_entries, list) or not all(isinstance(item, dict) for item in history_entries):
            raise ValueError("invalid session_id_history")
        for value in (app_id, native_id, *(item.get("session_id") for item in history_entries)):
            if isinstance(value, str):
                protected.add(value.lower())
    has_bindings = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acp_session_bindings'"
    ).fetchone()
    if has_bindings:
        binding_rows = db.execute(
            "SELECT b.native_id FROM acp_session_bindings b "
            "JOIN sessions s ON s.id = b.owner_id "
            "WHERE s.status IS NOT 'archived'"
        ).fetchall()
        for (bound_native_id,) in binding_rows:
            if isinstance(bound_native_id, str):
                protected.add(bound_native_id.lower())
    return protected, len(rows)


def _tree_old(path: Path, cutoff: float, device: int) -> bool:
    """Conservatively preserve fresh, redirected or unexpected entries in a group."""
    info = path.lstat()
    if (path.name in PROTECTED or info.st_dev != device
            or max(info.st_mtime, info.st_ctime) >= cutoff or path.is_mount()):
        return False
    if stat.S_ISREG(info.st_mode):
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False
    return all(_tree_old(child, cutoff, device) for child in path.iterdir())


def _tree_bytes(path: Path, device: int) -> int:
    info = path.lstat()
    if info.st_dev != device:
        return 0
    if stat.S_ISREG(info.st_mode):
        return info.st_size
    if not stat.S_ISDIR(info.st_mode) or path.is_mount():
        return 0
    return sum(_tree_bytes(child, device) for child in path.iterdir())


def _acp_groups(acp: Path) -> dict[str, list[Path]]:
    groups: dict[str, list[Path]] = defaultdict(list)
    for folder, pattern in (("brain", BRAIN), ("conversations", CONVERSATION)):
        directory = acp / folder
        if _real_directory(directory):
            for path in directory.iterdir():
                match = pattern.fullmatch(path.name)
                if match:
                    groups[match[0 if folder == "brain" else 1].lower()].append(path)
    return groups


def _group_old(paths: list[Path], cutoff: float, device: int) -> bool:
    return all(
        (path.is_dir() if path.parent.name == "brain" else path.is_file())
        and _tree_old(path, cutoff, device)
        for path in paths
    )


def _acp_retention(db_path: Path, acp: Path, cutoff: float, *, apply: bool) -> None:
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        active, count = _active_ids(db)
        print(f"ACP checked {count} non-archived sessions")
        if not _real_directory(acp):
            return
        device = acp.stat().st_dev
        groups = _acp_groups(acp)
        removed_groups = 0
        eligible_bytes = 0
        for native_id, paths in sorted(groups.items()):
            if native_id in active or not _group_old(paths, cutoff, device):
                continue
            group_bytes = sum(_tree_bytes(path, device) for path in paths)
            if apply:
                # Check for a newly created WAL/SHM or an ID persisted since the inventory.
                current = _acp_groups(acp).get(native_id, [])
                if (set(current) != set(paths) or not _group_old(current, cutoff, device)
                        or native_id in _active_ids(db)[0]):
                    continue
                for path in paths:
                    if path.parent.name == "brain":
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            removed_groups += 1
            eligible_bytes += group_bytes
        removed_logs = 0
        logs = acp / "log"
        if _real_directory(logs):
            for path in sorted(logs.iterdir()):
                match = ACP_LOG.fullmatch(path.name)
                if (match and path.is_file() and not Path("/proc", match[1]).exists()
                        and _tree_old(path, cutoff, device)):
                    log_bytes = path.lstat().st_size
                    if apply:
                        path.unlink()
                    removed_logs += 1
                    eligible_bytes += log_bytes
        print(
            f"ACP [{acp}] eligible groups={removed_groups} of {len(groups)}; "
            f"eligible bytes={eligible_bytes}; eligible old logs={removed_logs}"
        )


def _is_elf_binary(path: Path, info: os.stat_result) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            return False
        return os.read(fd, len(_ELF_MAGIC)) == _ELF_MAGIC
    except OSError:
        return False
    finally:
        os.close(fd)


def _is_eligible_private_task_artifact(
    path: Path, info: os.stat_result, cutoff: float, min_bytes: int,
) -> bool:
    if not stat.S_ISREG(info.st_mode):
        return False
    if max(info.st_mtime, info.st_ctime) >= cutoff:
        return False
    name_lower = path.name.lower()
    if (
        info.st_size < PRIVATE_TASK_PRESERVED_REPORT_MAX_BYTES
        and name_lower.endswith(PRIVATE_TASK_REPORT_SUFFIXES)
    ):
        return False
    if info.st_size < min_bytes:
        return False
    if name_lower.endswith(PRIVATE_TASK_HEAVY_SUFFIXES):
        return True
    if name_lower.endswith(PRIVATE_TASK_REPORT_SUFFIXES):
        return False
    return _is_elf_binary(path, info)


def _private_tasks_retention(
    tasks_dir: Path,
    cutoff: float,
    *,
    apply: bool,
    min_bytes: int = PRIVATE_TASK_HEAVY_MIN_BYTES,
) -> tuple[int, int]:
    """Prune old heavy temporary artifacts under `.orchestra/private/tasks` while keeping reports."""
    if not tasks_dir.exists() and not tasks_dir.is_symlink():
        return 0, 0
    if not _real_directory(tasks_dir):
        return 0, 0
    device = tasks_dir.lstat().st_dev
    eligible_files = 0
    eligible_bytes = 0

    def walk(directory: Path, depth: int) -> int:
        nonlocal eligible_files, eligible_bytes
        removed_here = 0
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return 0
        for entry in entries:
            try:
                info = entry.lstat()
            except OSError:
                continue
            if info.st_dev != device or stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.is_mount():
                    continue
                child_removed = walk(entry, depth + 1)
                removed_here += child_removed
                if apply and depth >= 1 and child_removed > 0:
                    try:
                        if not any(entry.iterdir()):
                            entry.rmdir()
                    except OSError:
                        pass
                continue
            if not _is_eligible_private_task_artifact(entry, info, cutoff, min_bytes):
                continue
            if apply:
                try:
                    current = entry.lstat()
                    if (
                        not stat.S_ISREG(current.st_mode)
                        or current.st_dev != device
                        or current.st_ino != info.st_ino
                        or max(current.st_mtime, current.st_ctime) >= cutoff
                        or current.st_size < min_bytes
                    ):
                        continue
                    entry.unlink()
                except OSError:
                    continue
            eligible_files += 1
            eligible_bytes += info.st_size
            removed_here += 1
        return removed_here

    walk(tasks_dir, 0)
    return eligible_files, eligible_bytes


def _prune_uv(args: list[str]) -> None:
    # uv can hold a shared cache lock for the lifetime of a worker it launched.
    # Its native timeout bounds lock acquisition while leaving the prune itself alone.
    result = subprocess.run(
        args, env={**os.environ, "UV_LOCK_TIMEOUT": "5"}, capture_output=True, text=True,
    )
    if result.returncode == 2 and "when waiting for lock on" in result.stderr:
        print("uv cache prune deferred because the cache is in use")
        return
    print(result.stdout + result.stderr, end="")
    result.check_returncode()


def _run_retention(
    db_path: Path,
    *,
    apply: bool,
    extra_homes: Sequence[Path] | None = None,
    include_default_secondary: bool = False,
    acp_days: float | None = None,
    private_tasks_days: float | None = None,
) -> None:
    resolved_acp_days = _parse_positive_days(
        acp_days, "ORCHESTRA_ACP_RETENTION_DAYS", DEFAULT_ACP_RETENTION_DAYS,
    )
    resolved_tasks_days = _parse_positive_days(
        private_tasks_days,
        "ORCHESTRA_PRIVATE_TASKS_RETENTION_DAYS",
        DEFAULT_PRIVATE_TASKS_RETENTION_DAYS,
    )
    homes = _discover_acp_homes(
        db_path,
        extra_homes=extra_homes,
        include_default_secondary=include_default_secondary,
    )
    directory = db_path.parent / "backups"
    tasks_dir = db_path.parent.parent / ".orchestra" / "private" / "tasks"
    now = time.time()
    acp_cutoff = now - resolved_acp_days * DAY
    tasks_cutoff = now - resolved_tasks_days * DAY
    mode = "apply" if apply else "dry-run"
    print(f"VPS retention {mode}", flush=True)
    failed = []
    for profile in homes:
        try:
            _acp_retention(db_path, profile / ".gemini" / "antigravity-acp", acp_cutoff, apply=apply)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            failed.append(f"ACP ({profile}): {error}")
        for path, command in (
            (profile / ".cache" / "uv", ["uv", "cache", "prune", "--cache-dir"]),
            (profile / ".local" / "share" / "Trash", ["trash-empty", "-f", "--trash-dir"]),
        ):
            try:
                if not _real_directory(path):
                    continue
                args = [*command, str(path)]
                if command[0] == "trash-empty":
                    if not apply:
                        args.append("--dry-run")
                    args.append("3")
                print(" ".join(args), flush=True)
                if command[0] == "trash-empty":
                    subprocess.run(args, check=True)
                elif apply:
                    _prune_uv(args)
            except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
                failed.append(f"{command[0]}: {error}")
    try:
        if _real_directory(directory):
            lock_path = directory / ".orchestra-backup.lock"
            # Live backup and replication share this lock. Dry-run can open an
            # existing lock read-only and never creates one.
            if apply or lock_path.exists():
                with lock_path.open("a" if apply else "r") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    db_archives, db_allocated = _db_retention(directory, apply=apply)
                    archives, allocated = _private_retention(directory, apply=apply)
            else:
                db_archives, db_allocated = _db_retention(directory, apply=False)
                archives, allocated = _private_retention(directory, apply=False)
            print(f"db eligible archives={db_archives}; allocated bytes={db_allocated}")
            print(f"private eligible archives={archives}; allocated bytes={allocated}")
    except (OSError, ValueError, RuntimeError) as error:
        failed.append(f"private: {error}")
    try:
        if tasks_dir.exists() or tasks_dir.is_symlink():
            task_files, task_bytes = _private_tasks_retention(tasks_dir, tasks_cutoff, apply=apply)
            print(f"private_tasks eligible files={task_files}; bytes={task_bytes}")
    except (OSError, ValueError, RuntimeError) as error:
        failed.append(f"private_tasks: {error}")
    if failed:
        raise RuntimeError("; ".join(failed))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--acp-days", type=float, default=None)
    parser.add_argument("--private-tasks-days", type=float, default=None)
    args = parser.parse_args()
    try:
        db_path, _ = _service_paths()
        _run_retention(
            db_path,
            apply=args.apply,
            include_default_secondary=True,
            acp_days=args.acp_days,
            private_tasks_days=args.private_tasks_days,
        )
    except (OSError, ValueError, RuntimeError) as error:
        print(f"VPS_RETENTION_FAILURE {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
