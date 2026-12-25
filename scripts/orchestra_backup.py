#!/usr/bin/env python3
"""Back up the live task store and SQLite database without importing service state."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


_TERMINATING = False
_ACTIVE_SQLITE_CONNS: set[sqlite3.Connection] = set()
_ACTIVE_PROCS: set[subprocess.Popen[str]] = set()


def _handle_termination(signum: int, _frame: Any) -> None:
    """Turn SIGTERM into SystemExit so try/finally removes partial multi-GB temp files."""
    global _TERMINATING
    _TERMINATING = True
    for conn in list(_ACTIVE_SQLITE_CONNS):
        try:
            conn.interrupt()
        except Exception:
            pass
    for proc in list(_ACTIVE_PROCS):
        try:
            proc.terminate()
        except OSError:
            pass
    raise SystemExit(128 + signum)


def _load_backup_env() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = os.environ.get("ORCHESTRA_BACKUP_ENV_FILE", "").strip()
    candidates = [Path(env_file)] if env_file else [
        Path(__file__).resolve().parent.parent / "data" / "backup.env",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip()
            break
        except OSError:
            continue
    return values


_LOCAL_BACKUP_ENV = _load_backup_env()


def _backup_cfg(key: str, default: str) -> str:
    return os.environ.get(key) or _LOCAL_BACKUP_ENV.get(key) or default


TASK_REMOTE = "backup"
TASK_REMOTE_URL = _backup_cfg("ORCHESTRA_BACKUP_TASK_REMOTE_URL", "")
TASK_REMOTE_HTTPS_URL = _backup_cfg("ORCHESTRA_BACKUP_TASK_REMOTE_HTTPS_URL", "")
ZERO_SHA = "0" * 40
LAPTOP = _backup_cfg("ORCHESTRA_BACKUP_LAPTOP_HOST", "backup-host")
LAPTOP_PORT = _backup_cfg("ORCHESTRA_BACKUP_LAPTOP_PORT", "2222")
LAPTOP_KEY = _backup_cfg("ORCHESTRA_BACKUP_LAPTOP_KEY", str(Path.home() / ".ssh/orchestra_backup"))
LAPTOP_MOUNT = _backup_cfg("ORCHESTRA_BACKUP_LAPTOP_MOUNT", "/mnt/data")
LAPTOP_DIR = _backup_cfg("ORCHESTRA_BACKUP_LAPTOP_DIR", "/var/backups/orchestra")
SEEDON_DIR = Path(_backup_cfg("ORCHESTRA_BACKUP_EXTRA_DIR", str(Path.home() / ".local/share/orchestra/extra-backups")))
PRIVATE_PATTERN = "orchestra-private-????-??-??.tar.zst"
SEEDON_PATTERN = re.compile(r"(?P<family>[a-zA-Z0-9_-]+)-(?P<date>[0-9]{8}-[0-9]{6})\.(?:sqlite|db)\.gz")
LAPTOP_TRANSFER_SLICE_SECONDS = 450
# The platform kills a job at 600 s; the slice is cut to what is left of the run so
# archive creation or the task-store push cannot push the whole job over (V-962).
JOB_BUDGET_SECONDS = 600
JOB_TAIL_RESERVE_SECONDS = 90
MIN_TRANSFER_SLICE_SECONDS = 20
_JOB_STARTED = time.monotonic()
# Left free after the backup's own temp files (V-1176: 11-01 the raw copy itself hit ENOSPC).
FREE_SPACE_RESERVE_BYTES = 2 * 1024 ** 3


def _transfer_slice_seconds() -> int:
    left = JOB_BUDGET_SECONDS - JOB_TAIL_RESERVE_SECONDS - (time.monotonic() - _JOB_STARTED)
    return int(min(LAPTOP_TRANSFER_SLICE_SECONDS, left))


class BackupError(RuntimeError):
    def __init__(self, step: str, detail: str):
        super().__init__(detail)
        self.step = step


GIT_NETWORK_TIMEOUT_SECONDS = 60


def _run(
    args: list[str],
    *,
    input_text: str | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> str:
    run_env = dict(os.environ if env is None else env)
    run_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=run_env,
        pass_fds=pass_fds,
    )
    _ACTIVE_PROCS.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"{args[0]} timed out after {timeout}s") from exc
    except BaseException:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except OSError:
            pass
        raise
    finally:
        _ACTIVE_PROCS.discard(proc)
    if proc.returncode:
        detail = (stderr or stdout).strip()[-2000:]
        raise RuntimeError(f"{args[0]} exited {proc.returncode}: {detail}")
    return stdout


def _service_paths() -> tuple[Path, Path]:
    raw_pid = _run(
        ["systemctl", "show", "orchestra.service", "--property=MainPID", "--value"]
    ).strip()
    if not raw_pid.isdigit() or int(raw_pid) <= 0:
        raise RuntimeError("orchestra.service has no live MainPID")
    environ = Path(f"/proc/{raw_pid}/environ").read_bytes().split(b"\0")
    wanted = {b"ORCHESTRA_DB_PATH", b"ORCHESTRA_TASK_REPOSITORY"}
    values: dict[bytes, str] = {}
    for item in environ:
        key, separator, value = item.partition(b"=")
        if separator and key in wanted:
            values[key] = os.fsdecode(value)
    db_path = Path(values.get(b"ORCHESTRA_DB_PATH", ""))
    task_repo = Path(values.get(b"ORCHESTRA_TASK_REPOSITORY", ""))
    if not db_path.is_absolute() or not task_repo.is_absolute():
        raise RuntimeError("live process did not expose absolute DB and task-store paths")
    return db_path, task_repo


def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    return _run(["git", "-C", str(repo), *args], input_text=input_text)


def _gh_credential_helper() -> str:
    executable = shutil.which("gh") or str(Path.home() / ".local" / "bin" / "gh")
    return f"!{shlex.quote(executable)} auth git-credential"


def _git_https(repo: Path, *args: str, timeout: float = GIT_NETWORK_TIMEOUT_SECONDS) -> str:
    """Use the already authenticated gh account without persisting Git credentials."""
    return _run(
        [
            "git", "-C", str(repo),
            "-c", "credential.helper=",
            "-c", f"credential.helper={_gh_credential_helper()}",
            *args,
        ],
        timeout=timeout,
    )


def _scan_and_push_tasks(repo: Path) -> None:
    if not TASK_REMOTE_URL or not TASK_REMOTE_HTTPS_URL:
        raise RuntimeError(
            "unexpected task-store remote URL: ORCHESTRA_BACKUP_TASK_REMOTE_URL is not configured"
        )
    remote_url = _git(repo, "remote", "get-url", TASK_REMOTE).strip()
    if remote_url != TASK_REMOTE_URL:
        raise RuntimeError(f"unexpected task-store remote URL: {remote_url}")
    branch = _git(repo, "symbolic-ref", "--short", "HEAD").strip()
    if branch != "main":
        raise RuntimeError(f"task-store branch is {branch!r}, expected 'main'")
    local_sha = _git(repo, "rev-parse", "refs/heads/main").strip()
    refs = _git_https(
        repo, "ls-remote", "--heads", TASK_REMOTE_HTTPS_URL, "refs/heads/main"
    ).split()
    remote_sha = refs[0] if refs else ZERO_SHA
    if remote_sha == local_sha:
        return

    scanner = Path(__file__).resolve().with_name("secret_scan.py")
    feed = f"refs/heads/main {local_sha} refs/heads/main {remote_sha}\n"
    # Private task_repo backup: enforce all regexes + Layer 1 secrets/PII,
    # skipping only Layer 2 public-boundary project/brand names (V-772 / Stage 1B).
    result = subprocess.run(
        [sys.executable, str(scanner), "--pre-push", "--secrets-only"],
        cwd=repo,
        input=feed,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-3000:]
        raise RuntimeError(f"task-store secret scan rejected push: {detail}")
    # Keep the configured SSH URL as the destination guard above; HTTPS transports
    # the same private GitHub repository through gh's existing credential store.
    _git_https(
        repo, "push", "--porcelain", TASK_REMOTE_HTTPS_URL,
        f"{local_sha}:refs/heads/main",
    )


def _table_counts(db_path: Path) -> dict[str, int]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts: dict[str, int] = {}
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            counts[table] = int(connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
        return counts
    finally:
        connection.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _manifest_path(archive: Path) -> Path:
    suffix = ".sqlite.zst"
    if not archive.name.endswith(suffix):
        raise ValueError(f"not an Orchestra SQLite backup: {archive.name}")
    return archive.with_name(archive.name[: -len(suffix)] + ".json")


def _verify_archive(archive: Path, manifest_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("sha256_zstd") != _sha256(archive):
        raise RuntimeError(f"compressed backup checksum mismatch: {archive}")
    _run(["zstd", "-q", "-t", str(archive)])
    return manifest


REPLICATION_STATE_NAME = ".replication-state.json"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _read_replication_state(directory: Path) -> dict[str, Any]:
    state_path = directory / REPLICATION_STATE_NAME
    try:
        if state_path.is_symlink() or not state_path.is_file():
            return {}
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_replicated(directory: Path, kind: str, archive: Path, digest: str) -> None:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return
    if archive.is_symlink() or not archive.is_file():
        return
    state_path = directory / REPLICATION_STATE_NAME
    if state_path.is_symlink():
        return
    state = _read_replication_state(directory)
    state[kind] = {
        "archive": archive.name,
        "sha256": digest,
        "size": archive.stat().st_size,
        "replicated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    _write_json_atomic(state_path, state)


def _has_replicated_stamp(directory: Path, kind: str, archive: Path, digest: str) -> bool:
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return False
    try:
        if archive.is_symlink() or not archive.is_file():
            return False
        size = archive.stat().st_size
    except OSError:
        return False
    entry = _read_replication_state(directory).get(kind)
    if not isinstance(entry, dict):
        return False
    replicated_at = entry.get("replicated_at_utc")
    return (
        entry.get("archive") == archive.name
        and entry.get("sha256") == digest
        and entry.get("size") == size
        and isinstance(replicated_at, str)
        and bool(replicated_at.strip())
    )


def _is_db_replicated(directory: Path, archive: Path) -> bool:
    try:
        if archive.is_symlink() or not archive.is_file():
            return False
        manifest_path = _manifest_path(archive)
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return False
        metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return False
        digest = metadata.get("sha256_zstd")
        created = metadata.get("created_at_utc")
        if (
            not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)
            or not isinstance(created, str)
            or not created.strip()
            or metadata.get("compressed_bytes") != archive.stat().st_size
        ):
            return False
    except (OSError, ValueError):
        return False
    return _has_replicated_stamp(directory, "db", archive, digest)


def _is_private_replicated(directory: Path, archive: Path, digest: str) -> bool:
    return _has_replicated_stamp(directory, "private", archive, digest)


def _db_retention(
    directory: Path, *, apply: bool, keep: int | None = None,
) -> tuple[int, int]:
    """Keep 1 local DB backup when the newest is verified and replicated off-VPS, else 2."""
    archives = [
        archive for archive in sorted(
            directory.glob("orchestra-db-????-??-??.sqlite.zst"), reverse=True,
        )
        if not archive.is_symlink() and archive.is_file()
    ]
    if not archives:
        return 0, 0
    if keep is None:
        keep = 1 if _is_db_replicated(directory, archives[0]) else 2
    obsolete = archives[keep:]
    bytes_on_disk = sum(
        path.stat().st_blocks * 512 for path in obsolete if path.stat().st_nlink == 1
    )
    if apply:
        for archive in obsolete:
            manifest = _manifest_path(archive)
            archive.unlink()
            manifest.unlink(missing_ok=True)
    return len(obsolete), bytes_on_disk


def _retain_local(directory: Path, keep: int | None = None) -> None:
    _db_retention(directory, apply=True, keep=keep)


def _require_free_space(directory: Path, step: str, needed: int, detail: str) -> None:
    """Refuse before writing: a backup that fills the disk breaks the live service too."""
    free = shutil.disk_usage(directory).free
    if free < needed + FREE_SPACE_RESERVE_BYTES:
        raise BackupError(
            step,
            f"not enough free space in {directory}: need {needed} B ({detail}) "
            f"+ {FREE_SPACE_RESERVE_BYTES} B reserve, free {free} B",
        )


def _newest_size(directory: Path, pattern: str) -> int | None:
    archives = sorted(directory.glob(pattern), reverse=True)
    return archives[0].stat().st_size if archives else None


# Temp names this script creates in the backup dir (mkstemp prefixes below).
_OWN_TEMP_PATTERNS = (
    ".????-??-??-*.sqlite", ".????-??-??-*.sqlite-journal", ".????-??-??-*.sqlite-wal",
    ".????-??-??-*.sqlite-shm", ".????-??-??-*.zst", ".private-????-??-??-*.zst",
    ".orchestra-db-????-??-??.json-*.tmp", "..replication-state.json-*.tmp",
)
STALE_TEMP_SECONDS = 3600


def _remove_stale_temps(directory: Path, now: float | None = None) -> None:
    """A run killed at the 600 s job limit skips `finally` and leaves a 7 GB raw copy.

    Only called under the backup lock, so no live run owns these files.
    """
    now = time.time() if now is None else now
    for pattern in _OWN_TEMP_PATTERNS:
        for path in directory.glob(pattern):
            try:
                if path.is_file() and now - path.stat().st_mtime > STALE_TEMP_SECONDS:
                    path.unlink()
            except OSError:
                pass


def _make_daily_backup(db_path: Path, directory: Path) -> tuple[Path, Path]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    archive = directory / f"orchestra-db-{day}.sqlite.zst"
    manifest_path = _manifest_path(archive)
    if archive.exists() and manifest_path.exists():
        _verify_archive(archive, manifest_path)
        return archive, manifest_path
    if archive.exists():
        archive.unlink()
    if manifest_path.exists():
        manifest_path.unlink()

    # The raw copy is about the DB plus its WAL; the archive about the previous one.
    raw_estimate = db_path.stat().st_size
    wal = Path(f"{db_path}-wal")
    if wal.exists():
        raw_estimate += wal.stat().st_size
    previous = _newest_size(directory, "orchestra-db-????-??-??.sqlite.zst")
    archive_estimate = previous * 5 // 4 if previous else raw_estimate // 2
    _require_free_space(
        directory, "local-space", raw_estimate + archive_estimate,
        f"raw copy {raw_estimate} B + archive ~{archive_estimate} B",
    )

    fd, raw_temp = tempfile.mkstemp(prefix=f".{day}-", suffix=".sqlite", dir=directory)
    os.close(fd)
    raw_path = Path(raw_temp)
    compressed_fd, compressed_temp = tempfile.mkstemp(
        prefix=f".{day}-", suffix=".zst", dir=directory
    )
    os.close(compressed_fd)
    compressed_path = Path(compressed_temp)
    try:
        source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
        target = sqlite3.connect(raw_path, timeout=60)
        _ACTIVE_SQLITE_CONNS.add(source)
        _ACTIVE_SQLITE_CONNS.add(target)
        try:
            source.execute("PRAGMA busy_timeout=60000")
            # Target is a brand-new disposable temp file verified below by integrity_check.
            # Disabling target rollback-journal/fsync eliminates ~1,100 per-step fsync stalls
            # under ionice -c 2 -n 7 that pushed 8.4 GiB backups past the 570s timeout.
            target.execute("PRAGMA journal_mode=OFF")
            target.execute("PRAGMA synchronous=OFF")
            target.execute("PRAGMA locking_mode=EXCLUSIVE")
            target.execute("PRAGMA temp_store=MEMORY")

            # Copy the entire WAL MVCC snapshot in one pass (pages=-1): chunked
            # sqlite3_backup_step(pages > 0) restarts from page 0 whenever another
            # connection commits between chunks, livelocking on live WAL databases.
            if _TERMINATING:
                raise SystemExit(143)
            source.backup(target, pages=-1)
            if _TERMINATING:
                raise SystemExit(143)
        finally:
            _ACTIVE_SQLITE_CONNS.discard(target)
            _ACTIVE_SQLITE_CONNS.discard(source)
            target.close()
            source.close()

        counts = _table_counts(raw_path)
        check = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True, timeout=60)
        _ACTIVE_SQLITE_CONNS.add(check)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            _ACTIVE_SQLITE_CONNS.discard(check)
            check.close()
        if integrity != "ok":
            raise RuntimeError(f"SQLite backup integrity_check failed: {integrity}")

        _run([
            "zstd", "-q", "-T2", "-1", "-f", "-o",
            str(compressed_path), str(raw_path),
        ])
        manifest = {
            "schema_version": 1,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_db": str(db_path),
            "sqlite_integrity_check": integrity,
            "sqlite_table_counts": counts,
            "sqlite_bytes": raw_path.stat().st_size,
            "compressed_bytes": compressed_path.stat().st_size,
            "sha256_zstd": _sha256(compressed_path),
        }
        os.chmod(compressed_path, 0o600)
        os.replace(compressed_path, archive)
        _write_json_atomic(manifest_path, manifest)
        _verify_archive(archive, manifest_path)
        _retain_local(directory)
        return archive, manifest_path
    finally:
        raw_path.unlink(missing_ok=True)
        # A failed sqlite backup leaves the target's rollback journal (11-01 run).
        Path(f"{raw_path}-journal").unlink(missing_ok=True)
        Path(f"{raw_path}-wal").unlink(missing_ok=True)
        Path(f"{raw_path}-shm").unlink(missing_ok=True)
        compressed_path.unlink(missing_ok=True)


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def _ssh(remote_command: str) -> str:
    remaining = JOB_BUDGET_SECONDS - (time.monotonic() - _JOB_STARTED) - 5
    if remaining <= 0:
        raise RuntimeError("laptop command budget exhausted")
    return _run([
        "ssh", "-i", LAPTOP_KEY, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=yes",
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
        "-p", LAPTOP_PORT, LAPTOP, remote_command,
    ], timeout=remaining)


def _prepare_destination(directory: Path, *, auxiliary: bool = False) -> None:
    if not directory.is_absolute() or ".." in directory.parts or directory == Path("/"):
        raise RuntimeError("unsafe backup directory")
    guard = ""
    if auxiliary or directory.is_relative_to(LAPTOP_MOUNT):
        guard = f"mountpoint -q {shlex.quote(LAPTOP_MOUNT)} && "
    check = """
import sys
from pathlib import Path
directory = Path(sys.argv[1])
if directory.resolve() != directory:
    raise ValueError('unsafe backup directory')
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
"""
    _ssh(guard + shlex.join(["python3", "-c", check, str(directory)]))


def _rsync_to_laptop(source: Path, remote_partial: Path, slice_seconds: int) -> bool:
    ssh = " ".join([
        "ssh", "-i", shlex.quote(LAPTOP_KEY), "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
        "-p", LAPTOP_PORT,
    ])
    result = subprocess.run(
        [
            "timeout", "--signal=TERM", "--kill-after=5s",
            f"{slice_seconds}s", "rsync", "--quiet", "--partial",
            "--append-verify", "--protect-args", "-e", ssh, str(source), f"{LAPTOP}:{remote_partial}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 124:
        return False
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError(f"rsync exited {result.returncode}: {detail}")
    return True


def _remote_size(path: Path) -> int:
    quoted = shlex.quote(str(path))
    result = _ssh(f"stat -c %s -- {quoted} 2>/dev/null || test ! -e {quoted}")
    return int(result.strip() or 0)


_UNREACHABLE_MARKERS = (
    "timed out", "connection refused", "connection closed", "connection reset",
    "no route to host", "network is unreachable", "banner exchange", "kex_exchange_identification",
)


def _laptop_tunnel_available() -> bool:
    """True when the laptop answers over SSH, not merely when the tunnel port listens.

    The VPS keeps the reverse-tunnel port open while the laptop sleeps, so a TCP connect
    passes and the next ssh dies in banner exchange (V-957). Connection-level failures mean
    "laptop offline"; anything else (auth, remote shell) is a real fault that must surface.
    """
    try:
        with socket.create_connection(("127.0.0.1", int(LAPTOP_PORT)), timeout=1):
            pass
    except OSError:
        return False
    try:
        result = subprocess.run(
            ["ssh", "-i", LAPTOP_KEY, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes",
             "-p", LAPTOP_PORT, LAPTOP, "true"],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode == 255:
        return not any(m in result.stderr.lower() for m in _UNREACHABLE_MARKERS)
    return True


def _latest_laptop_backup_created_at() -> datetime | None:
    remote_script = f"""import json
from pathlib import Path
p=Path({LAPTOP_DIR!r})
try:
    files = sorted(p.iterdir(), reverse=True)
except FileNotFoundError:
    files = []
for archive in files:
    if archive.is_symlink() or not archive.is_file() or not archive.match('orchestra-db-????-??-??.sqlite.zst'):
        continue
    manifest = archive.with_name(archive.name[:-len('.sqlite.zst')] + '.json')
    if manifest.is_symlink():
        continue
    try:
        contents = manifest.read_text(encoding='utf-8')
    except FileNotFoundError:
        # The transfer budget can expire after the archive is published.
        continue
    created_at = json.loads(contents)['created_at_utc']
    if not isinstance(created_at, str) or not created_at.strip():
        raise ValueError('invalid laptop backup manifest timestamp')
    print(created_at)
    break
"""
    result = _ssh(f"python3 -c {shlex.quote(remote_script)}").strip()
    if not result:
        return None
    created_at = datetime.fromisoformat(result)
    if created_at.tzinfo is None:
        raise RuntimeError("laptop backup manifest timestamp has no timezone")
    return created_at.astimezone(timezone.utc)


def _laptop_manifest_contents(
    archive: Path, manifest: Path, destination: Path | None = None,
) -> str | None:
    destination = destination or Path(LAPTOP_DIR)
    remote_archive = destination / archive.name
    remote_manifest = destination / manifest.name
    missing = "__ORCHESTRA_BACKUP_MISSING__"
    command = (
        f"if test ! -L {shlex.quote(str(remote_archive))} "
        f"&& test ! -L {shlex.quote(str(remote_manifest))} "
        f"&& test -f {shlex.quote(str(remote_archive))} "
        f"&& test -f {shlex.quote(str(remote_manifest))} "
        f'&& test "$(stat -c %s -- {shlex.quote(str(remote_archive))})" = {archive.stat().st_size}; '
        f"then cat -- {shlex.quote(str(remote_manifest))}; "
        f"else printf '%s\\n' {shlex.quote(missing)}; fi"
    )
    result = _ssh(command)
    if result.strip() == missing:
        return None
    return result


# Refuse unsafe paths before append-verify (which modifies the receiver in place).
# A bounded sample confirms that an interrupted writer actually reached this offset.
_REMOTE_UPLOAD_CHECK = """
import hashlib, sys
from pathlib import Path
final = Path(sys.argv[1])
partial = final.with_name(final.name + '.partial')
if final.parent.resolve() != final.parent:
    raise ValueError('unsafe backup directory')
for path in (final, partial):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError('unsafe upload path')
if partial.exists() and partial.stat().st_nlink != 1:
    raise ValueError('shared partial')
if len(sys.argv) > 2:
    size, length = map(int, sys.argv[2:])
    with partial.open('rb') as stream:
        stream.seek(size - length)
        data = stream.read(length + 1)
    if len(data) != length:
        raise ValueError('partial size changed')
    print(hashlib.sha256(data).hexdigest())
elif final.is_file():
    print('exists')
"""


def _matches_offset(source: Path, final: Path, size: int) -> bool:
    length = min(size, 64 * 1024)
    with source.open("rb") as stream:
        stream.seek(size - length)
        sample = stream.read(length)
    result = _ssh(shlex.join([
        "python3", "-c", _REMOTE_UPLOAD_CHECK, str(final), str(size), str(length),
    ]))
    if not re.fullmatch("[0-9a-f]{64}", result.strip()) or len(sample) != length:
        raise RuntimeError(f"unable to verify partial offset: {source.name}")
    return hashlib.sha256(sample).hexdigest() == result.strip()


def _upload_verified(
    source: Path, final: Path, *, local_hash: str | None = None,
    integrity_test: str | None = None, resumable: bool = False,
    published_manifest: Path | None = None,
) -> str | None:
    if local_hash is None:
        local_hash = _sha256(source)
    before = source.stat()
    total = before.st_size
    quoted_final = shlex.quote(str(final))
    exists = _ssh(shlex.join(["python3", "-c", _REMOTE_UPLOAD_CHECK, str(final)])).strip()
    if exists and _ssh(f"sha256sum -- {quoted_final}").split()[0] == local_hash:
        if integrity_test and (
            published_manifest is None
            or _laptop_manifest_contents(source, published_manifest, final.parent)
            != published_manifest.read_text(encoding="utf-8")
        ):
            _ssh(f"nice -n 15 {integrity_test} -t -- {quoted_final}")
        return local_hash

    partial = final.with_name(final.name + ".partial")
    quoted_partial = shlex.quote(str(partial))
    previous = _remote_size(partial)
    if resumable and previous and previous != total and (
        previous > total or not _matches_offset(source, final, previous)
    ):
        # Same-day rebuild or interrupted corrupt transfer. Only this upload's
        # private, regular scratch file is disposable. Never touch the final.
        _ssh(f"unlink -- {quoted_partial}")
        raise RuntimeError(f"laptop transfer checksum mismatch: {source.name}")

    if not (resumable and previous == total and total):
        seconds = _transfer_slice_seconds()
        if seconds < MIN_TRANSFER_SLICE_SECONDS:
            print(f"LAPTOP_DEFERRED budget {source.name}", flush=True)
            return None
        complete = _rsync_to_laptop(source, partial, seconds)
        after = source.stat()
        if (after.st_ino, after.st_mtime_ns, after.st_size) != (
            before.st_ino, before.st_mtime_ns, total,
        ):
            raise RuntimeError(f"source changed during upload: {source.name}")
        if not complete:
            uploaded = _remote_size(partial)
            if uploaded <= previous:
                raise RuntimeError(f"laptop transfer made no progress: {source.name}")
            if not resumable or uploaded > total or not _matches_offset(source, final, uploaded):
                raise BackupError("laptop", f"incomplete, {uploaded} из {total} байт")
            print(f"LAPTOP_DEFERRED progress {source.name} bytes={uploaded}/{total}", flush=True)
            return None

    if resumable and _transfer_slice_seconds() < MIN_TRANSFER_SLICE_SECONDS:
        print(f"LAPTOP_DEFERRED verification {source.name}", flush=True)
        return None
    if _ssh(f"sha256sum -- {quoted_partial}").split()[0] != local_hash:
        _ssh(f"unlink -- {quoted_partial}")
        raise RuntimeError(f"laptop transfer checksum mismatch: {source.name}")
    if integrity_test:
        _ssh(f"nice -n 15 {integrity_test} -t -- {quoted_partial}")
    _ssh(f"mv -f -- {quoted_partial} {quoted_final}")
    return local_hash


def _copy_to_laptop(archive: Path, manifest_path: Path) -> bool:
    destination = Path(LAPTOP_DIR)
    _prepare_destination(destination)
    # _verify_archive has already checked the digest under the same backup lock.
    metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = metadata.get("sha256_zstd")
    trusted = (
        isinstance(digest, str) and bool(re.fullmatch("[0-9a-f]{64}", digest))
        and bool(metadata.get("created_at_utc"))
    )
    if _upload_verified(
        archive, destination / archive.name, local_hash=digest if trusted else None,
        integrity_test="zstd", resumable=trusted,
    ) is None:
        return False
    if _upload_verified(
        manifest_path, destination / manifest_path.name, resumable=trusted,
    ) is None:
        return False
    if trusted:
        _laptop_retention("db", {archive.name: digest}, [
            path.name for path in archive.parent.glob("orchestra-db-????-??-??.sqlite.zst")
        ])
    return True


def _resume_candidate(archives: list[Path], destination: Path) -> Path:
    """Finish the retained previous day's upload before opening a new generation."""
    if len(archives) < 2:
        return archives[0]
    prior = archives[1]
    manifest = _manifest_path(prior) if prior.name.endswith(".sqlite.zst") else _aux_manifest(prior)
    script = """
import sys
from pathlib import Path
archive, manifest = map(Path, sys.argv[1:])
def regular(path):
    return not path.is_symlink() and path.is_file()
partial = archive.with_name(archive.name + '.partial')
if not regular(manifest) and (regular(archive) or (regular(partial) and partial.stat().st_size)):
    print('pending')
"""
    result = _ssh(shlex.join([
        "python3", "-c", script, str(destination / prior.name), str(destination / manifest.name),
    ]))
    return prior if result.strip() == "pending" else archives[0]


def _sync_latest_laptop_backup(db_path: Path) -> None:
    if not _laptop_tunnel_available():
        return

    directory = db_path.parent / "backups"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".orchestra-backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        _remove_stale_temps(directory)

        archives = sorted(
            directory.glob("orchestra-db-????-??-??.sqlite.zst"), reverse=True
        )
        if not archives:
            raise BackupError("local-database", "no local database backup exists")

        try:
            archive = _resume_candidate(archives, Path(LAPTOP_DIR))
        except RuntimeError as error:
            raise BackupError("laptop", str(error)) from error
        manifest_path = _manifest_path(archive)
        try:
            if archive.is_symlink() or manifest_path.is_symlink():
                raise RuntimeError("unsafe local database backup")
            local_manifest = manifest_path.read_text(encoding="utf-8")
            metadata = json.loads(local_manifest)
            size = archive.stat().st_size
            if metadata.get("compressed_bytes", size) != size:
                raise RuntimeError("local database backup size mismatch")
            created = metadata.get("created_at_utc")
            local_stale = False
            if created is not None:
                created_at = datetime.fromisoformat(created)
                if created_at.tzinfo is None:
                    raise ValueError("backup manifest timestamp has no timezone")
                local_stale = datetime.now(timezone.utc) - created_at > timedelta(days=3)
        except Exception as error:
            raise BackupError("local-database", str(error)) from error

        try:
            remote_manifest = _laptop_manifest_contents(archive, manifest_path)
        except Exception as error:
            raise BackupError("laptop", str(error)) from error

        if remote_manifest == local_manifest:
            if created is None:
                raise BackupError("local-database", "missing backup manifest timestamp")
            digest = metadata.get("sha256_zstd")
            if isinstance(digest, str) and _SHA256_RE.fullmatch(digest):
                _record_replicated(directory, "db", archive, digest)
                _retain_local(directory)
            if local_stale:
                raise BackupError("laptop", "laptop copy is older than 3 days")
            return

        try:
            _verify_archive(archive, manifest_path)
        except Exception as error:
            raise BackupError("local-database", str(error)) from error

        try:
            remote_created_at = _latest_laptop_backup_created_at()
            stale = remote_created_at is not None and (
                datetime.now(timezone.utc) - remote_created_at > timedelta(days=3)
            )
            complete = _copy_to_laptop(archive, manifest_path)
        except BackupError:
            raise
        except Exception as error:
            raise BackupError("laptop", str(error)) from error

        if complete is True:
            digest = metadata.get("sha256_zstd")
            if isinstance(digest, str) and _SHA256_RE.fullmatch(digest):
                _record_replicated(directory, "db", archive, digest)
                _retain_local(directory)

        if local_stale:
            raise BackupError("local-database", "database snapshot is older than 3 days")
        if stale:
            if not complete:
                raise BackupError("laptop", "laptop copy is older than 3 days; transfer pending")
            raise BackupError("laptop", f"laptop copy was older than 3 days; refreshed from {archive.name}")


PRIVATE_REL = ".orchestra/private"
_DIRECTORY_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _private_tree_bytes(fd: int, *, private_root: bool = False, in_tasks: bool = False) -> int | None:
    """Repair eligible directories before descending and size the whole tree in one pass."""
    total = None
    with os.scandir(fd) as entries:
        for entry in entries:
            if total is None:
                total = 0
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                total += info.st_size
                continue
            child_fd = os.open(entry.name, _DIRECTORY_NOFOLLOW, dir_fd=fd)
            try:
                child = os.fstat(child_fd)
                if not os.path.samestat(info, child):
                    raise RuntimeError(f"private backup directory changed during traversal: {entry.name!r}")
                mode = stat.S_IMODE(child.st_mode)
                task_dir = in_tasks or (private_root and entry.name == "tasks")
                # Saved task directories can inherit the permissions of a plain file.
                if task_dir and (mode & 0o777) == 0o644 and child.st_uid == os.geteuid():
                    # Linux can silently clear setgid when the caller is outside the group.
                    if mode & stat.S_ISGID and child.st_gid not in {os.getegid(), *os.getgroups()}:
                        raise PermissionError(f"cannot preserve setgid on task directory {entry.name!r}")
                    os.fchmod(child_fd, mode | stat.S_IRWXU)
                total += _private_tree_bytes(child_fd, in_tasks=task_dir) or 0
            finally:
                os.close(child_fd)
    return total


def _aux_manifest(archive: Path) -> Path:
    return archive.with_name(archive.name + ".json")


def _private_retention(directory: Path, *, apply: bool) -> tuple[int, int]:
    """Keep 1 local generation when the newest is replicated off-VPS, else 2 distinct hashes."""
    archives = [
        archive for archive in sorted(directory.glob(PRIVATE_PATTERN), reverse=True)
        if not archive.is_symlink() and archive.is_file()
    ]
    keep = 2
    seen: set[str] = set()
    obsolete: list[Path] = []
    for index, archive in enumerate(archives):
        if len(seen) >= keep:
            obsolete.append(archive)
            continue
        digest = _sha256(archive)
        if index == 0 and _is_private_replicated(directory, archive, digest):
            keep = 1
        if digest in seen:
            obsolete.append(archive)
            continue
        seen.add(digest)
        if apply:
            _write_json_atomic(_aux_manifest(archive), {"archive": archive.name, "sha256": digest})
    bytes_on_disk = sum(
        path.stat().st_blocks * 512 for path in obsolete if path.stat().st_nlink == 1
    )
    if apply:
        for archive in obsolete:
            archive.unlink()
            _aux_manifest(archive).unlink(missing_ok=True)
    return len(obsolete), bytes_on_disk


def _backup_private(root: Path, directory: Path) -> Path | None:
    """Archive `.orchestra/private/` (git ignores it, so nothing else holds it); None if empty."""
    source = root / PRIVATE_REL
    anchor, parts = (source.anchor, source.parts[1:]) if source.is_absolute() else (".", source.parts)
    with ExitStack() as dirs:
        try:
            parent_flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
            parent_fd = os.open(anchor, parent_flags)
            dirs.callback(os.close, parent_fd)
            for part in parts[:-1]:
                parent_fd = os.open(part, parent_flags, dir_fd=parent_fd)
                dirs.callback(os.close, parent_fd)
            source_fd = os.open(parts[-1], _DIRECTORY_NOFOLLOW, dir_fd=parent_fd)
            dirs.callback(os.close, source_fd)
        except FileNotFoundError:
            return None
        size = _private_tree_bytes(source_fd, private_root=True)
        if size is None:
            return None
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        archive = directory / f"orchestra-private-{day}.tar.zst"
        # Half the raw size accounts for jumps in source size between archives.
        previous = _newest_size(directory, PRIVATE_PATTERN) or 0
        estimate = max(previous * 3 // 2, size // 2)
        _require_free_space(directory, "private-space", estimate, f"archive ~{estimate} B")
        fd, raw_temp = tempfile.mkstemp(prefix=f".private-{day}-", suffix=".zst", dir=directory)
        temp = Path(raw_temp)
        try:
            # Keep tar on the opened tree, with the original member names and symlink targets.
            _run([
                "tar", "-I", "zstd -q -T2 -1", "-cf", str(temp),
                "-C", f"/proc/self/fd/{source_fd}",
                r"--transform=flags=rh;s|^\.$|private|;s|^\./|private/|", ".",
            ], pass_fds=(source_fd,))
            _run(["zstd", "-q", "-t", str(temp)])
            os.fchmod(fd, 0o600)
            os.replace(temp, archive)
        finally:
            os.close(fd)
            temp.unlink(missing_ok=True)
    return archive


def _extra_generations(directory: Path) -> list[list[Path]]:
    families: dict[str, list[Path]] = {}
    for archive in directory.glob("*.gz"):
        match = SEEDON_PATTERN.fullmatch(archive.name)
        if not match or archive.is_symlink() or not archive.is_file():
            continue
        families.setdefault(match["family"], []).append(archive)
    return [sorted(families[name], reverse=True)[:2] for name in sorted(families)]


# Only complete archive/manifest pairs participate in retention. Partial cleanup
# additionally requires a newer verified pair from this invocation in the same family.
_REMOTE_AUX_RETENTION = """
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

directory, kind, extra_pattern, *args = sys.argv[1:]
directory = Path(directory)
if not directory.is_absolute() or directory.resolve() != directory:
    raise ValueError('unsafe retention directory')
verified, protected = json.loads(args[0]) if args else ({}, [])
private = kind == 'private'
db = kind == 'db'
pattern = re.compile({
    'private': r'orchestra-private-(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[.]tar[.]zst',
    'db': r'orchestra-db-(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[.]sqlite[.]zst',
}.get(kind, extra_pattern))

def identify(name):
    match = pattern.fullmatch(name)
    if not match:
        return None
    date = match['date']
    try:
        datetime.strptime(date, '%Y-%m-%d' if db or private else '%Y%m%d-%H%M%S')
    except ValueError:
        return None
    return (kind if db or private else match['family'], date)

pairs = []
for archive in directory.iterdir():
    key = identify(archive.name)
    if not key or archive.is_symlink() or not archive.is_file():
        continue
    base = archive.name.removesuffix('.sqlite.zst') if db else archive.name
    manifest = archive.with_name(base + '.json')
    if manifest.is_symlink() or not manifest.is_file():
        continue
    try:
        meta = json.loads(manifest.read_text())
    except (FileNotFoundError, ValueError):
        continue
    if not isinstance(meta, dict):
        continue
    if db:
        if meta.get('compressed_bytes') != archive.stat().st_size or not meta.get('created_at_utc'):
            continue
    elif meta.get('archive') != archive.name:
        continue
    digest = meta.get('sha256_zstd' if db else 'sha256')
    if isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest):
        pairs.append((key[1], archive, manifest, digest, key[0]))
if args and not any(verified.get(p[1].name) == p[3] for p in pairs):
    sys.exit(0)
kept = set()
replacements = {}
count = 0
for date, archive, manifest, digest, family in sorted(pairs, reverse=True):
    if count >= (2 if private or db else 7) or (private and digest in kept):
        archive.unlink()
        manifest.unlink()
        continue
    kept.add(digest)
    count += 1
    if verified.get(archive.name) == digest:
        replacements.setdefault(family, date)

cutoff = time.time() - 7 * 86400
for path in directory.iterdir():
    if not path.name.endswith('.partial'):
        continue
    name = path.name.removesuffix('.partial')
    if name.endswith('.json'):
        name = name.removesuffix('.json') + ('.sqlite.zst' if db else '')
    key = identify(name)
    if not key or name in protected or name in verified:
        continue
    family, date = key
    if date >= replacements.get(family, '') or path.is_symlink() or not path.is_file():
        continue
    info = path.lstat()
    if info.st_nlink == 1 and info.st_mtime < cutoff:
        path.unlink()
"""


def _laptop_retention(kind: str, verified: dict[str, str], protected: list[str]) -> None:
    directory = Path(LAPTOP_DIR)
    if kind != "db":
        directory /= kind
    _ssh(shlex.join([
        "python3", "-c", _REMOTE_AUX_RETENTION, str(directory), kind,
        SEEDON_PATTERN.pattern, json.dumps([verified, protected]),
    ]))


_REMOTE_PRIVATE_REUSE = """
import hashlib
import json
import sys
from pathlib import Path

destination, expected, pattern = sys.argv[1:]
destination = Path(destination)
if destination.parent.resolve() != destination.parent or destination.is_symlink():
    raise ValueError('unsafe private destination')
if destination.exists():
    sys.exit(0)  # Normal upload path verifies the existing destination.
for archive in sorted(destination.parent.glob(pattern), reverse=True):
    if archive.is_symlink() or not archive.is_file():
        continue
    sidecar = archive.with_name(archive.name + '.json')
    if sidecar.is_symlink() or not sidecar.is_file():
        continue
    try:
        manifest = json.loads(sidecar.read_text())
    except (FileNotFoundError, ValueError):
        continue
    if manifest != {'archive': archive.name, 'sha256': expected}:
        continue
    digest = hashlib.sha256()
    with archive.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() == expected:
        destination.hardlink_to(archive)
        print(expected)
        break
"""


def _copy_auxiliary(archive: Path, manifest: Path, digest: str, kind: str) -> bool:
    directory = Path(LAPTOP_DIR) / kind
    destination = directory / archive.name
    reused = kind == "private" and _ssh(shlex.join([
        "nice", "-n", "15", "python3", "-c", _REMOTE_PRIVATE_REUSE,
        str(destination), digest, PRIVATE_PATTERN,
    ])).strip() == digest
    if reused:
        _ssh(f"nice -n 15 zstd -t -- {shlex.quote(str(destination))}")
    elif _upload_verified(
        archive, destination, local_hash=digest, resumable=True, published_manifest=manifest,
        integrity_test="zstd" if kind == "private" else "gzip",
    ) is None:
        return False
    if _upload_verified(manifest, directory / manifest.name, resumable=True) is None:
        return False
    print(f"LAPTOP_VERIFIED {kind}/{archive.name} sha256={digest}", flush=True)
    return True


def _sync_auxiliary_laptop(db_path: Path) -> None:
    if not _laptop_tunnel_available():
        print("LAPTOP_OFFLINE_DEFERRED step=laptop-auxiliary", flush=True)
        return
    directory = db_path.parent / "backups"
    with (directory / ".orchestra-backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BackupError("laptop", "backup lock is busy") from error
        _remove_stale_temps(directory)
        private = [
            path for path in sorted(directory.glob(PRIVATE_PATTERN), reverse=True)
            if not path.is_symlink() and path.is_file()
        ]
        extras = _extra_generations(SEEDON_DIR)
        failures = []
        work = []
        protected = {}
        for kind, families in (("seedon", extras), ("private", [private] if private else [])):
            if not families:
                failures.append(f"no local {kind} archive found")
                continue
            destination = Path(LAPTOP_DIR) / kind
            try:
                _prepare_destination(destination, auxiliary=True)
                protected[kind] = [path.name for paths in families for path in paths]
                for paths in families:
                    work.append((kind, _resume_candidate(paths, destination)))
            except RuntimeError as error:
                failures.append(f"{kind}: {error}")

        # Rotate the first slot across families. A slow or stalled family cannot
        # monopolize each hourly slice, even if it gets a new file every day.
        first = int(time.time() // 3600) % max(1, len(work))
        verified: dict[str, dict[str, str]] = {}
        with tempfile.TemporaryDirectory(prefix=".replication-", dir=directory) as temp:
            for kind, archive in work[first:] + work[:first]:
                if _transfer_slice_seconds() < MIN_TRANSFER_SLICE_SECONDS:
                    print(f"LAPTOP_DEFERRED budget {archive.name}", flush=True)
                    break
                try:
                    digest = _sha256(archive)
                    manifest = _aux_manifest(archive)
                    if kind != "private":
                        manifest = Path(temp) / manifest.name
                    _write_json_atomic(manifest, {"archive": archive.name, "sha256": digest})
                    if not _copy_auxiliary(archive, manifest, digest, kind):
                        break
                    verified.setdefault(kind, {})[archive.name] = digest
                    if kind == "private":
                        _record_replicated(directory, "private", archive, digest)
                except (OSError, RuntimeError) as error:
                    failures.append(f"{kind}: {error}")
        for kind, digests in verified.items():
            try:
                _laptop_retention(kind, digests, protected[kind])
                if kind == "private":
                    _private_retention(directory, apply=True)
            except RuntimeError as error:
                failures.append(f"{kind}: {error}")
        if failures:
            raise BackupError("laptop-auxiliary", "; ".join(failures))


def _daily() -> None:
    db_path, _task_repo = _service_paths()
    directory = db_path.parent / "backups"
    lock_path = directory / ".orchestra-backup.lock"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _remove_stale_temps(directory)
        try:
            _make_daily_backup(db_path, directory)
        except BackupError:
            raise
        except Exception as error:
            raise BackupError("local-database", str(error)) from error
        try:
            _backup_private(db_path.parent.parent, directory)
            _private_retention(directory, apply=True)
        except BackupError:
            raise
        except Exception as error:
            raise BackupError("private-folder", str(error)) from error
    # The laptop copy is left to the hourly --push-task-store run: archive creation
    # plus a transfer slice does not fit the 600 s job limit (V-962).


def _restore_drill(archive: Path, manifest_path: Path, temp_root: Path) -> dict[str, int]:
    manifest = _verify_archive(archive, manifest_path)
    with tempfile.TemporaryDirectory(prefix="orchestra-restore-", dir=temp_root) as temp:
        restored = Path(temp) / "restore.sqlite"
        _run(["zstd", "-q", "-d", "-f", str(archive), "-o", str(restored)])
        counts = _table_counts(restored)
        check = sqlite3.connect(f"file:{restored}?mode=ro", uri=True, timeout=60)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if integrity != "ok":
            raise RuntimeError(f"restored database integrity_check failed: {integrity}")
        if counts != manifest["sqlite_table_counts"]:
            raise RuntimeError("restored database table counts differ from manifest")
        return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--push-task-store", action="store_true")
    action.add_argument("--sync-database-laptop", action="store_true")
    action.add_argument("--daily", action="store_true")
    action.add_argument("--sync-auxiliary-laptop", action="store_true")
    action.add_argument("--restore-drill", nargs=2, metavar=("ARCHIVE", "MANIFEST"))
    parser.add_argument("--temp-root", type=Path, default=Path("/mnt/data"))
    args = parser.parse_args()
    step = "task-store-push" if args.push_task_store else "daily-backup"
    if args.sync_database_laptop or args.sync_auxiliary_laptop:
        step = "laptop" if args.sync_database_laptop else "laptop-auxiliary"
    global _TERMINATING
    _TERMINATING = False
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _handle_termination)
    try:
        if args.push_task_store or args.sync_database_laptop:
            db_path, task_repo = _service_paths()
            push_failed = False
            if args.push_task_store:
                try:
                    _scan_and_push_tasks(task_repo)
                except Exception as error:
                    print(f"BACKUP_FAILURE step=task-store-push {type(error).__name__}: {error}",
                          file=sys.stderr)
                    push_failed = True
            step = "laptop"
            _sync_latest_laptop_backup(db_path)
            if push_failed:
                return 1
        elif args.daily:
            _daily()
        elif args.sync_auxiliary_laptop:
            db_path, _ = _service_paths()
            _sync_auxiliary_laptop(db_path)
        else:
            archive, manifest = map(Path, args.restore_drill)
            counts = _restore_drill(archive, manifest, args.temp_root)
            print(json.dumps({"integrity_check": "ok", "sqlite_table_counts": counts}, sort_keys=True))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        print(
            f"BACKUP_FAILURE step={step} terminated signal_exit={code}",
            file=sys.stderr,
        )
        return code
    except Exception as error:
        error_step = getattr(error, "step", step)
        print(
            f"BACKUP_FAILURE step={error_step} {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return 1
    finally:
        _TERMINATING = False
        signal.signal(signal.SIGTERM, prev_sigterm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
