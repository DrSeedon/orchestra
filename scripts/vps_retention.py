#!/usr/bin/env python3
"""Retain only scoped VPS maintenance data. Dry runs never modify files."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

if __package__:
    from .orchestra_backup import _private_retention, _service_paths
else:
    from orchestra_backup import _private_retention, _service_paths


DAY = 86400
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BRAIN = re.compile(UUID, re.IGNORECASE)
CONVERSATION = re.compile(rf"({UUID})\.db(?:-wal|-shm|-journal)?", re.IGNORECASE)
ACP_LOG = re.compile(r"acp-server-[0-9]{8}_[0-9]{6}-([1-9][0-9]*)\.log")
PROTECTED = {"antigravity-oauth-token", "settings.json", "config.json", "jetski_state.pbtxt"}


def _real_directory(path: Path) -> bool:
    # Refuse symlinks in intermediate components as well as at the target.
    if path.resolve() != path:
        raise RuntimeError(f"refusing redirected retention path: {path}")
    return path.is_dir()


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
        for native_id, paths in sorted(groups.items()):
            if native_id in active or not _group_old(paths, cutoff, device):
                continue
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
        removed_logs = 0
        logs = acp / "log"
        if _real_directory(logs):
            for path in sorted(logs.iterdir()):
                match = ACP_LOG.fullmatch(path.name)
                if (match and path.is_file() and not Path("/proc", match[1]).exists()
                        and _tree_old(path, cutoff, device)):
                    if apply:
                        path.unlink()
                    removed_logs += 1
        print(f"ACP eligible groups={removed_groups} of {len(groups)}; eligible old logs={removed_logs}")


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


def _run_retention(db_path: Path, *, apply: bool) -> None:
    profile = db_path.parent / "antigravity-auth-home"
    directory = db_path.parent / "backups"
    mode = "apply" if apply else "dry-run"
    print(f"VPS retention {mode}", flush=True)
    failed = []
    try:
        _acp_retention(db_path, profile / ".gemini" / "antigravity-acp", time.time() - 7 * DAY,
                       apply=apply)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        failed.append(f"ACP: {error}")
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
                    archives, allocated = _private_retention(directory, apply=apply)
            else:
                archives, allocated = _private_retention(directory, apply=False)
            print(f"private eligible archives={archives}; allocated bytes={allocated}")
    except (OSError, ValueError, RuntimeError) as error:
        failed.append(f"private: {error}")
    if failed:
        raise RuntimeError("; ".join(failed))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        db_path, _ = _service_paths()
        _run_retention(db_path, apply=args.apply)
    except (OSError, RuntimeError) as error:
        print(f"VPS_RETENTION_FAILURE {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
