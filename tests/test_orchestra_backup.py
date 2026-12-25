from __future__ import annotations

import io
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import orchestra_backup as backup


@pytest.fixture(autouse=True)
def _fresh_backup_job_budget(monkeypatch):
    # Collection can precede execution by many minutes; each simulated job starts here.
    monkeypatch.setattr(backup, "_JOB_STARTED", time.monotonic())


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _task_repo(root: Path, name: str) -> tuple[Path, Path]:
    repo = root / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "backup-test")
    _git(repo, "config", "user.email", "backup-test@example.invalid")
    (repo / "task.json").write_text('{"id":"V-1"}\n', encoding="utf-8")
    _git(repo, "add", "task.json")
    _git(repo, "commit", "-qm", "initial task")
    remote = root / f"{name}.git"
    _git(root, "init", "--bare", "-q", str(remote))
    _git(repo, "remote", "add", "backup", str(remote))
    return repo, remote


def test_task_store_push_scans_new_history_before_advancing_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    repo, remote = _task_repo(tmp_path, "tasks")
    monkeypatch.setattr(backup, "TASK_REMOTE_URL", str(remote))
    monkeypatch.setattr(backup, "TASK_REMOTE_HTTPS_URL", str(remote))

    backup._scan_and_push_tasks(repo)
    safe_sha = _git(remote, "rev-parse", "refs/heads/main")
    assert _git(repo, "remote", "get-url", backup.TASK_REMOTE) == str(remote)
    secret = "github" + "_pat_" + "A" * 72
    (repo / "secret.json").write_text(json.dumps({"value": secret}), encoding="utf-8")
    _git(repo, "add", "secret.json")
    _git(repo, "commit", "-qm", "new record")

    with pytest.raises(RuntimeError, match="secret scan rejected push"):
        backup._scan_and_push_tasks(repo)

    assert _git(remote, "rev-parse", "refs/heads/main") == safe_sha


def test_task_store_push_uses_secrets_only_allowing_layer2_project_names_but_blocking_layer1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from app import forbidden_strings

    l1 = tmp_path / "l1.txt"
    l1.write_text("ci:private-credential-val\n", encoding="utf-8")
    l2 = tmp_path / "l2.txt"
    l2.write_text("ci:studio-demo\n", encoding="utf-8")
    monkeypatch.setenv(forbidden_strings.ENV_VAR, str(l1))
    monkeypatch.setenv(forbidden_strings.PUBLIC_ENV_VAR, str(l2))
    monkeypatch.delenv(forbidden_strings.OVERLAY_ENV_VAR, raising=False)

    repo, remote = _task_repo(tmp_path, "tasks")
    monkeypatch.setattr(backup, "TASK_REMOTE_URL", str(remote))
    monkeypatch.setattr(backup, "TASK_REMOTE_HTTPS_URL", str(remote))

    # Layer 2 project name in directory and payload MUST be allowed for private task_repo backup.
    proj_dir = repo / "studio-demo"
    proj_dir.mkdir()
    (proj_dir / "V-10.json").write_text('{"project":"studio-demo"}\n', encoding="utf-8")
    _git(repo, "add", "studio-demo/V-10.json")
    _git(repo, "commit", "-qm", "studio-demo task update")
    backup._scan_and_push_tasks(repo)
    safe_sha = _git(remote, "rev-parse", "refs/heads/main")
    assert safe_sha == _git(repo, "rev-parse", "refs/heads/main")

    # Layer 1 real secret MUST still be blocked!
    (proj_dir / "V-11.json").write_text('{"note":"PRIVATE-CREDENTIAL-VAL"}\n', encoding="utf-8")
    _git(repo, "add", "studio-demo/V-11.json")
    _git(repo, "commit", "-qm", "layer1 leak")
    with pytest.raises(RuntimeError, match="secret scan rejected push"):
        backup._scan_and_push_tasks(repo)
    assert _git(remote, "rev-parse", "refs/heads/main") == safe_sha


def test_task_store_push_does_not_overwrite_a_diverged_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    repo, remote = _task_repo(tmp_path, "tasks")
    monkeypatch.setattr(backup, "TASK_REMOTE_URL", str(remote))
    monkeypatch.setattr(backup, "TASK_REMOTE_HTTPS_URL", str(remote))
    backup._scan_and_push_tasks(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")

    (repo / "local.json").write_text('{"id":"local"}\n', encoding="utf-8")
    _git(repo, "add", "local.json")
    _git(repo, "commit", "-qm", "local update")

    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    _git(other, "config", "user.name", "backup-test")
    _git(other, "config", "user.email", "backup-test@example.invalid")
    (other / "remote.json").write_text('{"id":"remote"}\n', encoding="utf-8")
    _git(other, "add", "remote.json")
    _git(other, "commit", "-qm", "remote update")
    _git(other, "push", "origin", "main")
    _git(repo, "fetch", "backup", "main")
    remote_sha = _git(remote, "rev-parse", "refs/heads/main")
    ancestor = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", remote_sha, "HEAD"]
    )
    assert ancestor.returncode == 1

    with pytest.raises(RuntimeError, match="rejected|non-fast-forward"):
        backup._scan_and_push_tasks(repo)

    assert _git(remote, "rev-parse", "refs/heads/main") == remote_sha
    assert _git(repo, "rev-parse", "HEAD") != base


def test_task_store_https_transport_uses_ephemeral_gh_credential_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    calls = []
    monkeypatch.setattr(backup, "_run", lambda args, **_kwargs: calls.append(args) or "ok")
    monkeypatch.setattr(backup.shutil, "which", lambda _name: None)

    assert backup._git_https(tmp_path, "ls-remote", "--heads", backup.TASK_REMOTE_HTTPS_URL) == "ok"

    assert calls == [[
        "git", "-C", str(tmp_path), "-c", "credential.helper=",
        "-c", f"credential.helper=!{Path.home() / '.local' / 'bin' / 'gh'} auth git-credential",
        "ls-remote", "--heads", backup.TASK_REMOTE_HTTPS_URL,
    ]]


def test_task_store_backup_keeps_the_exact_ssh_destination_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(backup, "TASK_REMOTE_URL", "git@github.com:example-org/task-store-backup.git")
    monkeypatch.setattr(backup, "TASK_REMOTE_HTTPS_URL", "https://github.com/example-org/task-store-backup.git")
    repo, remote = _task_repo(tmp_path, "tasks")
    monkeypatch.setattr(
        backup, "_git_https", lambda *_args: pytest.fail("unexpected remote was contacted")
    )

    with pytest.raises(RuntimeError, match="unexpected task-store remote URL"):
        backup._scan_and_push_tasks(repo)

    assert _git(repo, "remote", "get-url", backup.TASK_REMOTE) == str(remote)

    # Unconfigured remote URL must also fail closed.
    monkeypatch.setattr(backup, "TASK_REMOTE_URL", "")
    with pytest.raises(RuntimeError, match="not configured"):
        backup._scan_and_push_tasks(repo)


def test_daily_sqlite_backup_restores_and_matches_all_table_counts(tmp_path: Path):
    source = tmp_path / "source.db"
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE sessions (id TEXT)")
    connection.execute("CREATE TABLE tm_tasks (id TEXT, status TEXT)")
    connection.executemany("INSERT INTO sessions VALUES (?)", [("s1",), ("s2",)])
    connection.executemany(
        "INSERT INTO tm_tasks VALUES (?, ?)", [("V-1", "done"), ("V-2", "new")]
    )
    connection.commit()

    archive, manifest_path = backup._make_daily_backup(source, tmp_path / "backups")
    connection.close()
    counts = backup._restore_drill(archive, manifest_path, tmp_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert counts == {"sessions": 2, "tm_tasks": 2}
    assert manifest["sqlite_integrity_check"] == "ok"
    assert manifest["sqlite_table_counts"] == counts
    assert backup._make_daily_backup(source, tmp_path / "backups") == (archive, manifest_path)
    assert not list((tmp_path / "backups").glob(".*.sqlite-wal"))
    assert not list((tmp_path / "backups").glob(".*.sqlite-shm"))


def test_laptop_upload_timeout_keeps_partial_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    source = tmp_path / "archive.sqlite.zst"
    source.write_bytes(b"archive")
    calls = []

    def timed_out(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=124, stderr="", stdout="")

    monkeypatch.setattr(backup.subprocess, "run", timed_out)

    partial = Path("/mnt/data/orchestra-backups/archive.partial")
    assert backup._rsync_to_laptop(source, partial, 450) is False
    assert calls[0][0:4] == ["timeout", "--signal=TERM", "--kill-after=5s", "450s"]
    assert "--partial" in calls[0]
    assert "--append-verify" in calls[0]


@pytest.mark.parametrize(
    ("previous_size", "next_size", "error", "message"),
    [
        (0, 5, backup.BackupError, "incomplete, 5 из 7 байт"),
        (7, 7, RuntimeError, "made no progress"),
    ],
)
def test_laptop_transfer_slice_requires_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous_size: int,
    next_size: int,
    error: type[Exception],
    message: str,
):
    archive = tmp_path / "archive.sqlite.zst"
    manifest = tmp_path / "archive.json"
    archive.write_bytes(b"archive")
    manifest.write_text("{}", encoding="utf-8")
    sizes = iter((previous_size, next_size))

    def ssh(command: str) -> str:
        if command.startswith("stat -c %s"):
            return str(next(sizes))
        if command.startswith("sha256sum"):
            raise RuntimeError("remote file missing")
        return ""

    monkeypatch.setattr(backup, "_ssh", ssh)
    monkeypatch.setattr(backup, "_sha256", lambda _path: "archive-sha")
    monkeypatch.setattr(backup, "_rsync_to_laptop", lambda *_args: False)

    with pytest.raises(error, match=message):
        backup._copy_to_laptop(archive, manifest)


def test_incomplete_laptop_upload_emits_backup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    archive = backup_dir / "orchestra-db-2026-10-08.sqlite.zst"
    manifest = backup_dir / "orchestra-db-2026-10-08.json"
    archive.write_bytes(b"x" * 1000)
    manifest.write_text("{}", encoding="utf-8")
    sizes = iter((100, 200))

    def ssh(command: str) -> str:
        if command.startswith("stat -c %s"):
            return str(next(sizes))
        if command.startswith("sha256sum"):
            raise RuntimeError("remote file missing")
        return ""

    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--push-task-store"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (tmp_path / "orchestra.db", tmp_path))
    monkeypatch.setattr(backup, "_scan_and_push_tasks", lambda _repo: None)
    monkeypatch.setattr(backup, "_verify_archive", lambda *_args: {})
    monkeypatch.setattr(backup, "_ssh", ssh)
    monkeypatch.setattr(backup, "_sha256", lambda _path: "archive-sha")
    monkeypatch.setattr(backup, "_rsync_to_laptop", lambda *_args: False)
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)

    assert backup.main() == 1
    output = capsys.readouterr().err
    assert "BACKUP_FAILURE step=laptop" in output
    assert "incomplete, 200 из 1000 байт" in output


def _write_local_archives(db_path: Path, *dates: str) -> Path:
    directory = db_path.parent / "backups"
    directory.mkdir(parents=True)
    for day in dates:
        archive = directory / f"orchestra-db-{day}.sqlite.zst"
        archive.write_bytes(day.encode())
        backup._manifest_path(archive).write_text("{}", encoding="utf-8")
    return sorted(directory.glob("orchestra-db-????-??-??.sqlite.zst"), reverse=True)[0]


def _run_task_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "orchestra.db"
    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--push-task-store"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (db_path, tmp_path / "tasks"))
    monkeypatch.setattr(backup, "_scan_and_push_tasks", lambda _repo: None)
    return db_path


def _run_laptop_lookup(command: str, directory: Path) -> str:
    program, flag, script = shlex.split(command)
    assert (program, flag) == ("python3", "-c")
    assert repr(str(directory)) in script
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


@pytest.mark.parametrize("older_manifest", [None, "valid", "malformed", "blank", "directory"])
def test_laptop_lookup_skips_only_missing_manifests(tmp_path, monkeypatch, older_manifest):
    (tmp_path / "orchestra-db-2026-11-26.sqlite.zst").touch()
    monkeypatch.setattr(backup, "LAPTOP_DIR", str(tmp_path))
    monkeypatch.setattr(backup, "_ssh", lambda command: _run_laptop_lookup(command, tmp_path))

    if older_manifest is None:
        assert backup._latest_laptop_backup_created_at() is None
        return

    older = tmp_path / "orchestra-db-2026-11-25.sqlite.zst"
    older.touch()
    manifest = backup._manifest_path(older)
    if older_manifest == "valid":
        manifest.write_text('{"created_at_utc": "2026-11-25T02:00:00+02:00"}')
        assert backup._latest_laptop_backup_created_at() == datetime(
            2026, 11, 25, tzinfo=timezone.utc
        )
        return

    if older_manifest == "directory":
        manifest.mkdir()
        error = "IsADirectoryError"
    elif older_manifest == "blank":
        manifest.write_text('{"created_at_utc": ""}')
        error = "invalid laptop backup manifest timestamp"
    else:
        manifest.write_text("{")
        error = "JSONDecodeError"
    with pytest.raises(RuntimeError, match=error):
        backup._latest_laptop_backup_created_at()


@pytest.mark.parametrize("stale_pair", [False, True])
def test_hourly_task_push_repairs_orphan_by_uploading_only_manifest(
    tmp_path, monkeypatch, capsys, stale_pair,
):
    db_path = _run_task_push(tmp_path, monkeypatch)
    archive = _write_local_archives(db_path, "2026-11-26")
    manifest = backup._manifest_path(archive)
    manifest.write_text(json.dumps({"created_at_utc": datetime.now(timezone.utc).isoformat()}))
    laptop = tmp_path / "laptop"
    laptop.mkdir()
    remote_archive = laptop / archive.name
    remote_archive.write_bytes(archive.read_bytes())
    remote_manifest = laptop / manifest.name
    if stale_pair:
        older = laptop / "orchestra-db-2026-11-25.sqlite.zst"
        older.touch()
        stale_time = datetime.now(timezone.utc) - timedelta(days=4)
        backup._manifest_path(older).write_text(
            json.dumps({"created_at_utc": stale_time.isoformat()})
        )
    uploaded = []

    def ssh(command: str) -> str:
        args = shlex.split(command)
        if args[0] == "python3" and "iterdir()" in args[2]:
            return _run_laptop_lookup(command, laptop)
        if args[0] == "python3" and args[2] == backup._REMOTE_UPLOAD_CHECK:
            return subprocess.check_output(args, text=True)
        if args[0] == "nice":
            assert args == ["nice", "-n", "15", "zstd", "-t", "--", str(remote_archive)]
            return ""
        if args[0] == "if":
            assert not remote_manifest.exists()
            return "__ORCHESTRA_BACKUP_MISSING__"
        if args[0] in ("sha256sum", "stat"):
            path = Path(args[-1])
            if args[0] == "stat" and not path.exists() and "|| test ! -e" in command:
                return ""
            if not path.exists():
                raise RuntimeError("remote file missing")
            if args[0] == "stat":
                return str(path.stat().st_size)
            return backup._sha256(path)
        if args[0] == "mv":
            Path(args[-2]).rename(args[-1])
        else:
            assert args[0] in ("mkdir", "zstd", "python3"), command
        return ""

    def rsync(source, partial, _seconds):
        uploaded.append(source)
        partial.write_bytes(source.read_bytes())
        return True

    monkeypatch.setattr(backup, "LAPTOP_DIR", str(laptop))
    monkeypatch.setattr(backup, "_ssh", ssh)
    monkeypatch.setattr(backup, "_rsync_to_laptop", rsync)
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)
    monkeypatch.setattr(backup, "_verify_archive", lambda *_args: {})

    assert backup.main() == int(stale_pair)
    expected_error = f"laptop copy was older than 3 days; refreshed from {archive.name}"
    assert (expected_error in capsys.readouterr().err) == stale_pair
    assert uploaded == [manifest]
    assert remote_manifest.read_bytes() == manifest.read_bytes()
    assert backup._latest_laptop_backup_created_at() is not None


def test_daily_is_silent_when_laptop_tunnel_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    db_path = tmp_path / "orchestra.db"
    archive = tmp_path / "orchestra-db-2026-10-09.sqlite.zst"
    manifest = tmp_path / "orchestra-db-2026-10-09.json"
    archive.write_bytes(b"archive")
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--daily"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (db_path, tmp_path / "tasks"))
    monkeypatch.setattr(backup, "_make_daily_backup", lambda *_args: (archive, manifest))
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: False, raising=False)
    monkeypatch.setattr(
        backup, "_copy_to_laptop", lambda *_args: pytest.fail("laptop was unreachable")
    )

    assert backup.main() == 0
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""


def test_hourly_task_push_syncs_latest_local_archive_when_laptop_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    db_path = _run_task_push(tmp_path, monkeypatch)
    latest = _write_local_archives(db_path, "2026-10-08", "2026-10-09")
    monkeypatch.setattr(backup, "_ssh", lambda _command: "")
    copied: list[Path] = []
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True, raising=False)
    monkeypatch.setattr(backup, "_laptop_manifest_contents", lambda *_args: None)
    monkeypatch.setattr(backup, "_verify_archive", lambda *_args: {})
    monkeypatch.setattr(backup, "_latest_laptop_backup_created_at", lambda: None, raising=False)
    monkeypatch.setattr(
        backup, "_copy_to_laptop", lambda archive, _manifest: copied.append(archive)
    )

    assert backup.main() == 0
    assert copied == [latest]
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == ""


def test_hourly_task_push_reports_laptop_copy_older_than_three_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    db_path = _run_task_push(tmp_path, monkeypatch)
    latest = _write_local_archives(db_path, "2026-10-09")
    copied: list[Path] = []
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True, raising=False)
    monkeypatch.setattr(backup, "_laptop_manifest_contents", lambda *_args: None)
    monkeypatch.setattr(backup, "_verify_archive", lambda *_args: {})
    monkeypatch.setattr(
        backup,
        "_latest_laptop_backup_created_at",
        lambda: datetime.now(timezone.utc) - timedelta(days=4),
        raising=False,
    )
    monkeypatch.setattr(
        backup, "_copy_to_laptop", lambda archive, _manifest: copied.append(archive)
    )

    assert backup.main() == 1
    assert copied == [latest]
    output = capsys.readouterr().err
    assert "BACKUP_FAILURE step=laptop" in output
    assert "older than 3 days" in output


def test_current_laptop_copy_skips_archive_integrity_and_hash_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    db_path = tmp_path / "orchestra.db"
    directory = db_path.parent / "backups"
    directory.mkdir()
    archive = directory / "orchestra-db-2026-10-09.sqlite.zst"
    archive.write_bytes(b"archive")
    manifest_path = backup._manifest_path(archive)
    manifest = json.dumps(
        {
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "sha256_zstd": "archive-sha",
        },
        sort_keys=True,
        indent=2,
    ) + "\n"
    manifest_path.write_text(manifest, encoding="utf-8")
    ssh_calls: list[str] = []

    def ssh(command: str) -> str:
        ssh_calls.append(command)
        return manifest

    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)
    monkeypatch.setattr(backup, "_ssh", ssh)
    monkeypatch.setattr(
        backup, "_verify_archive", lambda *_args: pytest.fail("archive was re-verified")
    )
    monkeypatch.setattr(backup, "_sha256", lambda *_args: pytest.fail("archive was re-hashed"))
    monkeypatch.setattr(
        backup,
        "_latest_laptop_backup_created_at",
        lambda: pytest.fail("a second remote query was made"),
    )
    monkeypatch.setattr(
        backup, "_copy_to_laptop", lambda *_args: pytest.fail("current copy was re-uploaded")
    )

    backup._sync_latest_laptop_backup(db_path)

    assert len(ssh_calls) == 1
    assert "test -f" in ssh_calls[0]
    assert "cat --" in ssh_calls[0]
    assert "sha256sum" not in ssh_calls[0]
    assert "zstd" not in ssh_calls[0]


class _Listening:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _probe(monkeypatch: pytest.MonkeyPatch, *, stderr: str = "", returncode: int = 0, hang: bool = False):
    """Tunnel port listens (as on the VPS while the laptop sleeps); ssh behaves as given."""
    monkeypatch.setattr(backup.socket, "create_connection", lambda *_a, **_k: _Listening())

    def run(cmd, **kwargs):
        if hang:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(backup.subprocess, "run", run)
    return backup._laptop_tunnel_available()


@pytest.mark.parametrize("stderr", [
    "Connection timed out during banner exchange",
    "kex_exchange_identification: read: Connection reset by peer",
    "ssh: connect to host 127.0.0.1 port 2222: Connection refused",
])
def test_sleeping_laptop_behind_listening_tunnel_is_unavailable(monkeypatch, stderr):
    assert _probe(monkeypatch, stderr=stderr, returncode=255) is False


def test_hanging_ssh_probe_is_unavailable(monkeypatch):
    assert _probe(monkeypatch, hang=True) is False


def test_reachable_laptop_is_available_and_auth_failure_stays_visible(monkeypatch):
    assert _probe(monkeypatch) is True
    assert _probe(monkeypatch, stderr="Permission denied (publickey).", returncode=255) is True


@pytest.mark.parametrize("flag", ["--push-task-store", "--daily"])
def test_banner_timeout_behind_open_port_exits_zero_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str,
):
    """V-957: the hourly and daily jobs must not alarm while the laptop sleeps."""
    db_path = tmp_path / "orchestra.db"
    archive = tmp_path / "orchestra-db-2026-10-09.sqlite.zst"
    manifest = tmp_path / "orchestra-db-2026-10-09.json"
    archive.write_bytes(b"archive")
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", flag])
    monkeypatch.setattr(backup, "_service_paths", lambda: (db_path, tmp_path / "tasks"))
    monkeypatch.setattr(backup, "_scan_and_push_tasks", lambda _repo: None)
    monkeypatch.setattr(backup, "_make_daily_backup", lambda *_args: (archive, manifest))
    monkeypatch.setattr(backup, "_copy_to_laptop", lambda *_a: pytest.fail("laptop unreachable"))
    monkeypatch.setattr(backup, "_ssh", lambda *_a: pytest.fail("laptop unreachable"))
    monkeypatch.setattr(backup.socket, "create_connection", lambda *_a, **_k: _Listening())
    monkeypatch.setattr(
        backup.subprocess, "run",
        lambda cmd, **_k: SimpleNamespace(
            returncode=255, stdout="", stderr="Connection timed out during banner exchange"),
    )

    assert backup.main() == 0
    assert capsys.readouterr().err == ""


def test_daily_never_touches_laptop_so_it_fits_the_job_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """V-962: archive creation + a 450 s slice exceeded the 600 s kill; the hourly run copies."""
    archive = tmp_path / "orchestra-db-2026-10-09.sqlite.zst"
    manifest = tmp_path / "orchestra-db-2026-10-09.json"
    archive.write_bytes(b"archive")
    manifest.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--daily"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (tmp_path / "orchestra.db", tmp_path))
    monkeypatch.setattr(backup, "_make_daily_backup", lambda *_args: (archive, manifest))
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: pytest.fail("laptop touched"))
    monkeypatch.setattr(backup, "_copy_to_laptop", lambda *_a: pytest.fail("laptop touched"))

    assert backup.main() == 0


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [(0, 450), (100, 410), (200, 310), (505, 5)],
)
def test_transfer_slice_is_cut_to_remaining_job_budget(monkeypatch, elapsed, expected):
    monkeypatch.setattr(backup, "_JOB_STARTED", 1000.0)
    monkeypatch.setattr(backup.time, "monotonic", lambda: 1000.0 + elapsed)
    slice_seconds = backup._transfer_slice_seconds()
    assert slice_seconds == expected
    # run time + slice + reserve for post-transfer checks never exceeds the 600 s kill
    assert elapsed + slice_seconds + backup.JOB_TAIL_RESERVE_SECONDS <= backup.JOB_BUDGET_SECONDS


def test_copy_defers_when_budget_is_spent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive = tmp_path / "a.sqlite.zst"
    manifest = tmp_path / "a.json"
    archive.write_bytes(b"x")
    manifest.write_text("{}", encoding="utf-8")

    def ssh(command: str) -> str:
        if command.startswith("sha256sum"):
            raise RuntimeError("missing")
        return ""

    monkeypatch.setattr(backup, "_ssh", ssh)
    monkeypatch.setattr(backup, "_sha256", lambda _p: "h")
    monkeypatch.setattr(backup, "_transfer_slice_seconds", lambda: 5)
    monkeypatch.setattr(backup, "_rsync_to_laptop", lambda *_a: pytest.fail("no budget left"))

    backup._copy_to_laptop(archive, manifest)


def test_private_folder_is_archived_and_empty_one_is_skipped(tmp_path: Path):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    private.mkdir(parents=True)
    assert backup._backup_private(root, out) is None
    (private / "report.md").write_text("secret-ish\n")
    archive = backup._backup_private(root, out)
    listing = subprocess.run(
        ["tar", "--zstd", "-tf", str(archive)], check=True, capture_output=True, text=True
    ).stdout
    assert "private/report.md" in listing


def _read_private_tar(archive: Path) -> tarfile.TarFile:
    raw = subprocess.run(["zstd", "-q", "-dc", str(archive)], check=True, capture_output=True)
    return tarfile.open(fileobj=io.BytesIO(raw.stdout), mode="r:")


def test_private_backup_repairs_task_directories_before_space_check_and_tar(tmp_path, monkeypatch):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    tasks = private / "tasks"
    task = tasks / "saved"
    nested = task / "nested"
    nested.mkdir(parents=True)
    payload = nested / "result.txt"
    contents = b"synthetic result" * 1024
    payload.write_bytes(contents)
    payload.chmod(0o644)
    os.link(payload, task / "hardlink")
    (task / "link").symlink_to("./nested/result.txt")
    healthy = tasks / "healthy"
    healthy.mkdir()
    healthy.chmod(0o750)
    restricted = tasks / "restricted"
    restricted.mkdir()
    restricted.chmod(0o600)
    nested.chmod(0o3644)
    task.chmod(0o644)
    tasks.chmod(0o644)
    root.chmod(0o100)
    private.parent.chmod(0o100)
    estimate = len(contents) // 2
    try:
        _ops_free(monkeypatch, backup.FREE_SPACE_RESERVE_BYTES + estimate - 1)
        with pytest.raises(backup.BackupError) as refused:
            backup._backup_private(root, out)
        assert refused.value.step == "private-space"
        assert list(out.iterdir()) == []
        assert stat.S_IMODE(tasks.stat().st_mode) == 0o744
        assert stat.S_IMODE(task.stat().st_mode) == 0o744
        assert stat.S_IMODE(nested.stat().st_mode) == 0o3744
        assert stat.S_IMODE(healthy.stat().st_mode) == 0o750
        assert stat.S_IMODE(restricted.stat().st_mode) == 0o600
        assert stat.S_IMODE(payload.stat().st_mode) == 0o644
        assert stat.S_IMODE(root.stat().st_mode) == 0o100
        assert stat.S_IMODE(private.parent.stat().st_mode) == 0o100

        _ops_free(monkeypatch, 10 ** 12)
        archive = backup._backup_private(root, out)
    finally:
        root.chmod(0o700)
        private.parent.chmod(0o700)

    assert archive is not None
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with _read_private_tar(archive) as archived:
        assert archived.getmember("private/tasks").mode == 0o744
        assert archived.getmember("private/tasks/saved/nested").mode == 0o3744
        assert archived.extractfile("private/tasks/saved/nested/result.txt").read() == contents
        symlink = archived.getmember("private/tasks/saved/link")
        assert symlink.issym() and symlink.linkname == "./nested/result.txt"
        hardlinks = [member for member in archived if member.islnk()]
        assert len(hardlinks) == 1
        assert hardlinks[0].linkname.startswith("private/tasks/saved/")
        assert archived.extractfile(hardlinks[0]).read() == contents


@pytest.mark.parametrize("anchor", ["root", ".orchestra", "private"])
def test_private_backup_rejects_symlink_source_anchors(tmp_path, anchor):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    target = tmp_path / "target"
    source = root / ".orchestra" / "private"
    link = {"root": root, ".orchestra": source.parent, "private": source}[anchor]
    link.parent.mkdir(parents=True, exist_ok=True)
    damaged = target / source.relative_to(link) / "tasks" / "saved"
    damaged.mkdir(parents=True)
    damaged.chmod(0o644)
    link.symlink_to(target, target_is_directory=True)

    with pytest.raises(OSError):
        backup._backup_private(root, out)

    assert stat.S_IMODE(damaged.stat().st_mode) == 0o644
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("link_under_tasks", [False, True])
def test_private_backup_keeps_task_symlinks_without_repairing_referents(
    tmp_path, monkeypatch, link_under_tasks,
):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    private.mkdir(parents=True)
    target = private / "unrelated"
    target.mkdir()
    target.chmod(0o644)
    if link_under_tasks:
        (private / "tasks").mkdir()
        link, referent = private / "tasks" / "saved", "../unrelated"
    else:
        link, referent = private / "tasks", "unrelated"
    link.symlink_to(referent, target_is_directory=True)
    _ops_free(monkeypatch, 10 ** 12)

    archive = backup._backup_private(root, out)

    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    with _read_private_tar(archive) as archived:
        member = archived.getmember(link.relative_to(private.parent).as_posix())
        assert member.issym() and member.linkname == referent
        assert archived.getmember("private/unrelated").mode == 0o644


@pytest.mark.parametrize("failure", ["repair", "foreign-owner", "walk", "integrity"])
def test_private_backup_fails_closed_and_keeps_previous_archive(tmp_path, monkeypatch, failure):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    damaged = private / "tasks" / "saved"
    target = private / "unrelated" if failure == "walk" else damaged
    target.mkdir(parents=True)
    (target / "result.txt").write_text("synthetic result")
    _ops_free(monkeypatch, 10 ** 12)
    previous = backup._backup_private(root, out)
    original = previous.read_bytes()
    if failure in {"repair", "foreign-owner"}:
        target.chmod(0o644)
    target_stat = target.stat()
    fstat, fchmod, scandir, run = os.fstat, os.fchmod, os.scandir, backup._run

    def checked_fstat(fd):
        info = fstat(fd)
        if failure == "foreign-owner" and os.path.samestat(info, target_stat):
            fields = list(info)
            fields[4] = os.geteuid() + 1
            return os.stat_result(fields)
        return info

    def checked_fchmod(fd, mode):
        if os.path.samestat(fstat(fd), target_stat):
            assert failure == "repair"
            raise PermissionError("synthetic repair failure")
        fchmod(fd, mode)

    def checked_scandir(path):
        if failure in {"foreign-owner", "walk"} and isinstance(path, int):
            if os.path.samestat(fstat(path), target_stat):
                raise PermissionError("synthetic scan failure")
        return scandir(path)

    def checked_run(args, **kwargs):
        assert failure == "integrity"
        if args[0] == "zstd":
            raise RuntimeError("synthetic integrity failure")
        return run(args, **kwargs)

    monkeypatch.setattr(backup.os, "fstat", checked_fstat)
    monkeypatch.setattr(backup.os, "fchmod", checked_fchmod)
    monkeypatch.setattr(backup.os, "scandir", checked_scandir)
    monkeypatch.setattr(backup, "_run", checked_run)

    with pytest.raises((PermissionError, RuntimeError), match="synthetic .* failure"):
        backup._backup_private(root, out)

    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(target_stat.st_mode)
    assert list(out.iterdir()) == [previous]
    assert previous.read_bytes() == original


def test_private_backup_rejects_directory_replaced_by_symlink_during_open(tmp_path, monkeypatch):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    damaged = root / ".orchestra" / "private" / "tasks" / "saved"
    damaged.mkdir(parents=True)
    damaged.chmod(0o644)
    target = tmp_path / "unrelated"
    target.mkdir()
    target.chmod(0o644)
    open_directory = os.open

    def replace_before_open(path, flags, *args, **kwargs):
        if path == damaged.name and kwargs.get("dir_fd") is not None:
            damaged.rename(damaged.with_name("moved"))
            damaged.symlink_to(target, target_is_directory=True)
        return open_directory(path, flags, *args, **kwargs)

    monkeypatch.setattr(backup.os, "open", replace_before_open)

    with pytest.raises(OSError):
        backup._backup_private(root, out)

    assert damaged.is_symlink()
    assert stat.S_IMODE(damaged.with_name("moved").stat().st_mode) == 0o644
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert list(out.iterdir()) == []


def _ops_source_db(path: Path) -> Path:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE sessions (id TEXT)")
    connection.executemany("INSERT INTO sessions VALUES (?)", [(f"s{i}",) for i in range(200)])
    connection.commit()
    connection.close()
    return path


def _ops_free(monkeypatch: pytest.MonkeyPatch, free: int) -> None:
    monkeypatch.setattr(
        backup.shutil, "disk_usage", lambda _path: SimpleNamespace(total=0, used=0, free=free),
    )


def test_ops_daily_backup_refuses_before_writing_when_space_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    """11-01: the raw copy itself hit ENOSPC at 03:00. Refuse first, with numbers."""
    source = _ops_source_db(tmp_path / "orchestra.db")
    directory = tmp_path / "backups"
    directory.mkdir()
    old = directory / "orchestra-db-2026-10-31.sqlite.zst"
    old.write_bytes(b"x" * 4096)
    needed = source.stat().st_size + 4096 * 5 // 4 + backup.FREE_SPACE_RESERVE_BYTES
    _ops_free(monkeypatch, needed - 1)

    with pytest.raises(backup.BackupError, match="not enough free space") as refused:
        backup._make_daily_backup(source, directory)
    assert refused.value.step == "local-space"
    assert sorted(p.name for p in directory.iterdir()) == [old.name]

    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--daily"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (source, tmp_path))
    assert backup.main() == 1
    assert "BACKUP_FAILURE step=local-space" in capsys.readouterr().err

    _ops_free(monkeypatch, needed)
    archive, _manifest = backup._make_daily_backup(source, directory)
    assert archive.exists()


def test_ops_failed_backup_leaves_no_rollback_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    source = _ops_source_db(tmp_path / "orchestra.db")
    directory = tmp_path / "backups"
    _ops_free(monkeypatch, 10 ** 12)

    def disk_full(raw_path: Path):
        Path(f"{raw_path}-journal").write_bytes(b"j" * 1024)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(backup, "_table_counts", disk_full)
    with pytest.raises(sqlite3.OperationalError):
        backup._make_daily_backup(source, directory)
    assert list(directory.iterdir()) == []


def test_ops_private_archive_refuses_when_space_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    private.mkdir(parents=True)
    (private / "report.md").write_text("evidence\n")
    first = backup._backup_private(root, out)
    assert first is not None
    _ops_free(monkeypatch, first.stat().st_size * 3 // 2 + backup.FREE_SPACE_RESERVE_BYTES - 1)
    with pytest.raises(backup.BackupError, match="not enough free space") as refused:
        backup._backup_private(root, out)
    assert refused.value.step == "private-space"
    assert sorted(p.name for p in out.iterdir()) == [first.name]


def test_ops_daily_removes_only_its_own_stale_temps(tmp_path: Path):
    directory = tmp_path / "backups"
    directory.mkdir()
    old = time.time() - 2 * backup.STALE_TEMP_SECONDS
    stale = [
        ".2026-11-01-7dxnw63f.sqlite-journal", ".2026-11-01-abc.sqlite",
        ".2026-11-01-abc.zst", ".private-2026-11-01-x.zst",
        ".orchestra-db-2026-11-01.json-y.tmp",
    ]
    for name in stale:
        (directory / name).write_bytes(b"x")
        os.utime(directory / name, (old, old))
    keep = ["orchestra-db-2026-10-31.sqlite.zst", "orchestra-db-2026-10-31.json",
            ".orchestra-backup.lock", "notes.sqlite", ".2026-11-02-live.sqlite"]
    for name in keep:
        (directory / name).write_bytes(b"x")
    os.utime(directory / "notes.sqlite", (old, old))  # not a temp name: stays
    backup._remove_stale_temps(directory)
    assert sorted(p.name for p in directory.iterdir()) == sorted(keep)


def test_ops_private_estimate_follows_source_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    private.mkdir(parents=True)
    (private / "small.md").write_text("evidence\n")
    first = backup._backup_private(root, out)
    (private / "big.bin").write_bytes(os.urandom(1_000_000))  # a new 1 MB task dir
    estimate = 1_000_000 // 2
    _ops_free(monkeypatch, estimate + backup.FREE_SPACE_RESERVE_BYTES - 1)
    with pytest.raises(backup.BackupError, match="private-space|not enough free space"):
        backup._backup_private(root, out)
    _ops_free(monkeypatch, estimate + 20 + backup.FREE_SPACE_RESERVE_BYTES)
    assert backup._backup_private(root, out) is not None
    assert first is not None


def test_sigterm_during_daily_backup_cleans_up_all_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    """V-772: SIGTERM at timeout must unwind try/finally and unlink partial multi-GB temps."""
    source = _ops_source_db(tmp_path / "orchestra.db")
    directory = tmp_path / "backups"
    _ops_free(monkeypatch, 10 ** 12)

    orig_run = backup._run

    def sigterm_during_zstd(args: list[str], **kwargs):
        if args and args[0] == "zstd":
            backup._handle_termination(backup.signal.SIGTERM, None)
        return orig_run(args, **kwargs)

    monkeypatch.setattr(sys, "argv", ["orchestra_backup.py", "--daily"])
    monkeypatch.setattr(backup, "_service_paths", lambda: (source, tmp_path))
    monkeypatch.setattr(backup, "_run", sigterm_during_zstd)

    rc = backup.main()
    assert rc == 128 + int(backup.signal.SIGTERM)
    assert "BACKUP_FAILURE step=daily-backup terminated" in capsys.readouterr().err
    leftovers = [p.name for p in directory.iterdir() if p.name != ".orchestra-backup.lock"]
    assert leftovers == []


def test_daily_backup_uses_low_overhead_zstd_t2_level1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    source = _ops_source_db(tmp_path / "orchestra.db")
    directory = tmp_path / "backups"
    _ops_free(monkeypatch, 10 ** 12)
    zstd_cmds: list[list[str]] = []
    orig_run = backup._run

    def spy_run(args: list[str], **kwargs):
        if args and args[0] == "zstd" and "-o" in args:
            zstd_cmds.append(list(args))
        return orig_run(args, **kwargs)

    monkeypatch.setattr(backup, "_run", spy_run)
    archive, manifest = backup._make_daily_backup(source, directory)
    assert archive.exists() and manifest.exists()
    assert len(zstd_cmds) == 1
    assert "-T2" in zstd_cmds[0] and "-1" in zstd_cmds[0]


def test_private_backup_uses_zstd_t2_level1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    root, out = tmp_path / "root", tmp_path / "backups"
    out.mkdir()
    private = root / ".orchestra" / "private"
    private.mkdir(parents=True)
    (private / "report.md").write_text("evidence\n", encoding="utf-8")
    _ops_free(monkeypatch, 10 ** 12)

    tar_cmds: list[list[str]] = []
    orig_run = backup._run

    def spy_run(args: list[str], **kwargs):
        if args and args[0] == "tar":
            tar_cmds.append(list(args))
        return orig_run(args, **kwargs)

    monkeypatch.setattr(backup, "_run", spy_run)
    archive = backup._backup_private(root, out)
    assert archive is not None and archive.exists()
    assert len(tar_cmds) == 1
    assert tar_cmds[0][0:3] == ["tar", "-I", "zstd -q -T2 -1"]


def test_daily_backup_completes_under_concurrent_wal_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """V-1463: single-pass pages=-1 WAL snapshot avoids chunked backup livelock."""
    source = tmp_path / "orchestra.db"
    directory = tmp_path / "backups"
    _ops_free(monkeypatch, 10 ** 12)

    initial_rows = 2000
    payload = "x" * 4096
    seed = sqlite3.connect(source, timeout=30)
    try:
        assert seed.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        seed.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT)")
        seed.executemany("INSERT INTO logs (body) VALUES (?)", [(payload,)] * initial_rows)
        seed.commit()
    finally:
        seed.close()

    backup_calls: list[dict[str, object]] = []
    real_connect = sqlite3.connect

    class _SpyConnection(sqlite3.Connection):
        def backup(self, target, *, pages=-1, progress=None, name="main", sleep=0.25):
            backup_calls.append({"pages": pages, "progress": progress, "sleep": sleep})
            return super().backup(target, pages=pages, progress=progress, name=name, sleep=sleep)

    def spy_connect(*args, **kwargs):
        kwargs.setdefault("factory", _SpyConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(backup.sqlite3, "connect", spy_connect)

    started = threading.Event()
    stop = threading.Event()
    writer_errors: list[BaseException] = []
    writes_committed = 0

    def writer_loop() -> None:
        nonlocal writes_committed
        conn = real_connect(source, timeout=5)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            while not stop.is_set():
                try:
                    conn.execute("INSERT INTO logs (body) VALUES (?)", (f"live-{writes_committed}",))
                    conn.commit()
                    writes_committed += 1
                    started.set()
                except BaseException as exc:
                    writer_errors.append(exc)
                    started.set()
                    return
                stop.wait(0.01)
        finally:
            conn.close()

    writer = threading.Thread(target=writer_loop, daemon=True)
    writer.start()
    try:
        assert started.wait(timeout=5.0), "concurrent WAL writer did not start"
        t0 = time.monotonic()
        archive, manifest_path = backup._make_daily_backup(source, directory)
        elapsed = time.monotonic() - t0
    finally:
        stop.set()
        writer.join(timeout=5.0)

    assert not writer.is_alive()
    assert writer_errors == []
    assert writes_committed >= 1
    assert elapsed < 15.0
    assert len(backup_calls) == 1
    assert backup_calls[0]["pages"] == -1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["sqlite_integrity_check"] == "ok"
    counts = backup._restore_drill(archive, manifest_path, tmp_path)
    assert counts == manifest["sqlite_table_counts"]
    assert counts["logs"] >= initial_rows


def test_hourly_laptop_sync_reaps_stale_temps_under_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    db_path = tmp_path / "orchestra.db"
    archive = _write_local_archives(db_path, "2026-12-10")
    directory = db_path.parent / "backups"
    manifest = backup._manifest_path(archive)
    manifest_text = json.dumps({"created_at_utc": datetime.now(timezone.utc).isoformat()})
    manifest.write_text(manifest_text, encoding="utf-8")

    stale = directory / ".2026-12-10-orphan.sqlite"
    stale.write_bytes(b"stale")
    old = time.time() - 2 * backup.STALE_TEMP_SECONDS
    os.utime(stale, (old, old))

    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)
    monkeypatch.setattr(backup, "_laptop_manifest_contents", lambda *_a: manifest_text)

    backup._sync_latest_laptop_backup(db_path)
    assert not stale.exists()
    assert archive.exists()


def test_run_sets_git_terminal_prompt_zero_devnull_and_timeout(tmp_path: Path):
    out = backup._run(
        [sys.executable, "-c", "import os, sys; print(os.environ.get('GIT_TERMINAL_PROMPT'), sys.stdin.read())"]
    )
    assert out.strip() == "0"
    with pytest.raises(RuntimeError, match="timed out"):
        backup._run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1)


def test_git_https_passes_bounded_network_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    captured: dict = {}

    def fake_run(args, *, timeout=None, **kwargs):
        captured["args"] = args
        captured["timeout"] = timeout
        return ""

    monkeypatch.setattr(backup, "_run", fake_run)
    backup._git_https(tmp_path, "ls-remote", "--heads", "https://example.invalid/repo.git")
    assert captured["timeout"] == backup.GIT_NETWORK_TIMEOUT_SECONDS
    assert "ls-remote" in captured["args"]


def _write_verified_db_pair(directory: Path, day: str, payload: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / f"orchestra-db-{day}.sqlite.zst"
    archive.write_bytes(payload)
    manifest = backup._manifest_path(archive)
    backup._write_json_atomic(manifest, {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "compressed_bytes": len(payload),
        "sha256_zstd": backup._sha256(archive),
    })
    return archive


def test_db_retention_keeps_one_when_newest_replicated_and_two_when_unreplicated(tmp_path: Path):
    directory = tmp_path / "backups"
    d1 = _write_verified_db_pair(directory, "2026-12-23", b"day-1-payload")
    d2 = _write_verified_db_pair(directory, "2026-12-24", b"day-2-payload")
    d3 = _write_verified_db_pair(directory, "2026-12-25", b"day-3-payload")

    # Unreplicated: keeps 2 (d2, d3), marks only d1 obsolete.
    assert backup._db_retention(directory, apply=False)[0] == 1

    # Older archive (d2) stamped as replicated: newest (d3) is still unreplicated -> keeps 2.
    backup._record_replicated(directory, "db", d2, backup._sha256(d2))
    assert backup._db_retention(directory, apply=False)[0] == 1

    # Newest archive (d3) stamped as replicated: keeps 1 (d3), marks d1 + d2 obsolete.
    backup._record_replicated(directory, "db", d3, backup._sha256(d3))
    assert backup._db_retention(directory, apply=False)[0] == 2

    # If d3 changes on disk (size mismatch against manifest/stamp), fails closed back to keep=2.
    d3.write_bytes(b"day-3-rebuilt-longer")
    assert backup._db_retention(directory, apply=False)[0] == 1

    # Re-write matching manifest + stamp for d3 and apply retention: prunes d1 + d2, keeps d3.
    d3 = _write_verified_db_pair(directory, "2026-12-25", b"day-3-rebuilt-longer")
    backup._record_replicated(directory, "db", d3, backup._sha256(d3))
    backup._retain_local(directory)
    assert d3.exists() and backup._manifest_path(d3).exists()
    assert not d1.exists() and not backup._manifest_path(d1).exists()
    assert not d2.exists() and not backup._manifest_path(d2).exists()


