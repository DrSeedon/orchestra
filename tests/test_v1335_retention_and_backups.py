from __future__ import annotations

import fcntl
import gzip
import json
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

import pytest

from scripts import orchestra_backup as backup
from scripts import vps_retention as retention


def _uuid(number: int) -> str:
    return str(UUID(int=number))


def _sessions(path: Path, rows: list[tuple]) -> None:
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (id, session_id, session_id_history, status)")
        db.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)", rows)


def _file(path: Path, content: bytes = b"data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_acp_retention_keeps_live_and_historical_uuids_and_whole_fresh_groups(tmp_path):
    db = tmp_path / "orchestra.db"
    _sessions(db, [
        (_uuid(1), _uuid(2), json.dumps([{"session_id": _uuid(3)}]), "idle"),
        (_uuid(4), _uuid(5), "[]", "archived"),
    ])
    acp = tmp_path / "antigravity-acp"
    retained = [
        _file(acp / "brain" / _uuid(1) / "notes.md"),
        _file(acp / "conversations" / f"{_uuid(2)}.db"),
        _file(acp / "conversations" / f"{_uuid(3)}.db-wal"),
        _file(acp / "brain" / _uuid(6) / "settings.json"),
        _file(acp / "conversations" / "unknown.db"),
        _file(acp / "antigravity-oauth-token"),
        _file(acp / "log" / "unmanaged.log"),
        _file(acp / "log" / "acp-server-20261001_000000-1.log"),
    ]
    obsolete = [
        _file(acp / "brain" / _uuid(5) / "notes.md"),
        *[_file(acp / "conversations" / f"{_uuid(5)}.db{suffix}")
          for suffix in ("", "-wal", "-shm")],
        _file(acp / "log" / "acp-server-20261001_000000-999999999.log"),
    ]
    cutoff = time.time()
    # Creation changes ctime so deliberately put this entry after the cutoff.
    fresh = _file(acp / "conversations" / f"{_uuid(6)}.db-shm")
    link = acp / "conversations" / f"{_uuid(7)}.db"
    link.symlink_to(retained[-1])

    retention._acp_retention(db, acp, cutoff, apply=False)
    assert all(path.exists() for path in obsolete)
    retention._acp_retention(db, acp, cutoff, apply=True)

    assert all(not path.exists() for path in obsolete)
    assert all(path.exists() for path in [*retained, fresh, link])


def test_acp_new_wal_protects_the_whole_conversation(tmp_path, monkeypatch):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    acp = tmp_path / "acp"
    conversation = _file(acp / "conversations" / f"{_uuid(1)}.db")
    wal = conversation.with_suffix(".db-wal")
    inventory = retention._acp_groups

    def scan(path):
        result = inventory(path)
        if not wal.exists():
            _file(wal)
        return result

    monkeypatch.setattr(retention, "_acp_groups", scan)
    retention._acp_retention(db, acp, time.time() + 1, apply=True)
    assert conversation.exists() and wal.exists()


def test_acp_rechecks_active_ids_before_removing_a_group(tmp_path, monkeypatch):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    acp = tmp_path / "acp"
    conversation = _file(acp / "conversations" / f"{_uuid(1)}.db")
    inventory = retention._acp_groups

    def scan(path):
        with sqlite3.connect(db) as update:
            update.execute("INSERT INTO sessions VALUES ('app', ?, '[]', 'running')", (_uuid(1),))
        return inventory(path)

    monkeypatch.setattr(retention, "_acp_groups", scan)
    retention._acp_retention(db, acp, time.time() + 1, apply=True)
    assert conversation.exists()


@pytest.mark.parametrize("reason", ["missing", "corrupt-history"])
def test_acp_fails_closed_when_live_database_cannot_check_ids(tmp_path, reason):
    db = tmp_path / "orchestra.db"
    if reason == "corrupt-history":
        _sessions(db, [("app", None, "malformed", "running")])
    acp = tmp_path / "acp"
    conversation = _file(acp / "conversations" / f"{_uuid(1)}.db")
    with pytest.raises((sqlite3.OperationalError, ValueError)):
        retention._acp_retention(db, acp, time.time() + 1, apply=True)
    assert conversation.exists()
    assert db.exists() == (reason != "missing")


def test_retention_uses_scoped_trash_and_non_force_uv_prune(tmp_path, monkeypatch):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    profile = tmp_path / "antigravity-auth-home"
    cache = profile / ".cache/uv"
    trash = profile / ".local/share/Trash"
    for path in (cache, trash):
        path.mkdir(parents=True)
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if args[0] == "uv":
            assert kwargs["env"]["UV_LOCK_TIMEOUT"] == "5"
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(retention.subprocess, "run", run)

    retention._run_retention(db, apply=False)
    assert commands == [["trash-empty", "-f", "--trash-dir", str(trash), "--dry-run", "3"]]
    commands.clear()
    retention._run_retention(db, apply=True)
    assert commands == [
        ["uv", "cache", "prune", "--cache-dir", str(cache)],
        ["trash-empty", "-f", "--trash-dir", str(trash), "3"],
    ]


@pytest.mark.parametrize("busy", [True, False])
def test_uv_lock_timeout_defers_only_cache_pruning(tmp_path, monkeypatch, capsys, busy):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    (tmp_path / "antigravity-auth-home/.cache/uv").mkdir(parents=True)
    old = _private(tmp_path / "backups", 1, b"duplicate")
    latest = _private(tmp_path / "backups", 2, b"duplicate")
    stderr = "error: Timeout (5s) when waiting for lock on cache" if busy else "error: disk I/O"
    monkeypatch.setattr(
        retention.subprocess, "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 2, stdout="", stderr=stderr),
    )
    if busy:
        retention._run_retention(db, apply=True)
        assert "uv cache prune deferred" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="uv:"):
            retention._run_retention(db, apply=True)
    assert latest.exists() and not old.exists()


def _private(directory: Path, day: int, payload: bytes) -> Path:
    return _file(directory / f"orchestra-private-2026-12-{day:02d}.tar.zst", payload)


def test_private_retention_preserves_two_distinct_generations_and_manifests(tmp_path):
    older, second, duplicate, latest = [
        _private(tmp_path, day, value) for day, value in enumerate((b"a", b"b", b"c", b"c"), 1)
    ]
    backup._aux_manifest(duplicate).write_text("{}")
    unrelated = _file(tmp_path / "unrelated.tar.zst")
    assert backup._private_retention(tmp_path, apply=False)[0] == 2
    assert all(path.exists() for path in (older, second, duplicate, latest))
    assert not backup._aux_manifest(latest).exists()

    assert backup._private_retention(tmp_path, apply=True)[0] == 2
    for archive in (second, latest):
        assert json.loads(backup._aux_manifest(archive).read_text()) == {
            "archive": archive.name, "sha256": backup._sha256(archive),
        }
    assert unrelated.exists()
    assert not any(path.exists() for path in (older, duplicate, backup._aux_manifest(duplicate)))


def test_private_retention_does_not_race_backup_writer(tmp_path):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    directory = tmp_path / "backups"
    _private(directory, 1, b"old")
    _private(directory, 2, b"old")
    with (directory / ".orchestra-backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="private:"):
            retention._run_retention(db, apply=True)
    assert len(list(directory.glob(backup.PRIVATE_PATTERN))) == 2


def _run_remote(command: str) -> str:
    if command.startswith("mountpoint "):
        command = command.split(" && ", 1)[1]
    result = subprocess.run(command, shell=True, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


def _manifest_for(archive: Path) -> Path:
    manifest = backup._aux_manifest(archive)
    backup._write_json_atomic(manifest, {"archive": archive.name, "sha256": backup._sha256(archive)})
    return manifest


def _seedon(directory: Path, family: str, day: int) -> Path:
    return _file(directory / f"{family}-202612{day:02d}-003000.sqlite.gz", bytes([day]))


def test_sync_publishes_private_and_latest_of_each_seedon_family(tmp_path, monkeypatch, capsys):
    db = tmp_path / "orchestra.db"
    seedon = tmp_path / "source-seedon"
    laptop = tmp_path / "laptop"
    compressed = subprocess.run(
        ["zstd", "-q", "-c"], input=b"private", check=True, capture_output=True
    ).stdout
    private = _private(tmp_path / "backups", 2, compressed)
    _seedon(seedon, "collector", 1)
    archives = [_seedon(seedon, "collector", 2), _seedon(seedon, "model-shadow", 2)]
    for archive in archives:
        archive.write_bytes(gzip.compress(archive.read_bytes()))
    monkeypatch.setattr(backup, "SEEDON_DIR", seedon)
    monkeypatch.setattr(backup, "LAPTOP_DIR", str(laptop))
    monkeypatch.setattr(backup, "_ssh", _run_remote)
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)
    monkeypatch.setattr(backup, "_transfer_slice_seconds", lambda: 60)

    def transfer(source, partial, _seconds):
        assert partial.name.endswith(".partial")
        partial.write_bytes(source.read_bytes())
        return True

    monkeypatch.setattr(backup, "_rsync_to_laptop", transfer)
    backup._sync_auxiliary_laptop(db)

    for kind, sources in (("seedon", archives), ("private", [private])):
        assert len(list((laptop / kind).iterdir())) == 2 * len(sources)
        for source in sources:
            copied = laptop / kind / source.name
            assert copied.read_bytes() == source.read_bytes()
            assert json.loads(backup._aux_manifest(copied).read_text())["sha256"] == backup._sha256(copied)
    assert capsys.readouterr().out.count("LAPTOP_VERIFIED") == 3


@pytest.mark.parametrize("kind", ["private", "seedon"])
def test_laptop_retention_counts_published_pairs_in_timestamp_order(tmp_path, kind):
    if kind == "private":
        for day, data in enumerate((b"a", b"b", b"c", b"c"), 1):
            _manifest_for(_private(tmp_path, day, data))
        expected = {2, 4}
        archives = {day: tmp_path / f"orchestra-private-2026-12-{day:02d}.tar.zst"
                    for day in range(1, 5)}
    else:
        archives = {}
        for day in range(1, 10):
            archive = _seedon(tmp_path, "z-collector" if day % 2 else "a-shadow", day)
            _manifest_for(archive)
            archives[day] = archive
        expected = set(range(3, 10))
    partial = _file(tmp_path / "transfer.partial")
    subprocess.run([sys.executable, "-c", backup._REMOTE_AUX_RETENTION,
                    str(tmp_path), kind, backup.SEEDON_PATTERN.pattern], check=True)

    assert {day for day, path in archives.items() if path.exists()} == expected
    assert {day for day, path in archives.items() if backup._aux_manifest(path).exists()} == expected
    assert partial.exists()


def test_private_reuses_a_verified_remote_hash(tmp_path):
    archive = _private(tmp_path, 1, b"private")
    _manifest_for(archive)
    destination = tmp_path / "orchestra-private-2026-12-02.tar.zst"
    command = shlex.join([sys.executable, "-c", backup._REMOTE_PRIVATE_REUSE,
                          str(destination), backup._sha256(archive), backup.PRIVATE_PATTERN])
    assert _run_remote(command).strip() == backup._sha256(archive)
    assert destination.stat().st_ino == archive.stat().st_ino


def test_corrupt_upload_clears_partial_without_publishing(tmp_path, monkeypatch):
    archive = _file(tmp_path / "archive")
    remote = tmp_path / "laptop-copy"
    monkeypatch.setattr(backup, "_ssh", _run_remote)
    monkeypatch.setattr(backup, "_transfer_slice_seconds", lambda: 60)

    def transfer(_source, partial, _seconds):
        partial.write_bytes(b"corrupt")
        return True

    monkeypatch.setattr(backup, "_rsync_to_laptop", transfer)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        backup._upload_verified(archive, remote)
    assert not remote.exists()
    assert not remote.with_suffix(".partial").exists()


def test_acp_retention_protects_acp_session_bindings_even_when_session_id_is_null(tmp_path):
    db = tmp_path / "orchestra.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id, session_id, session_id_history, status)")
        conn.execute(
            "CREATE TABLE acp_session_bindings (profile_key, native_id, owner_id, epoch)"
        )
        conn.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            [
                ("owner-live", None, "[]", "running"),
                ("owner-archived", None, "[]", "archived"),
            ],
        )
        conn.executemany(
            "INSERT INTO acp_session_bindings VALUES (?, ?, ?, ?)",
            [
                ("prof", _uuid(10), "owner-live", "e1"),
                ("prof", _uuid(11), "owner-archived", "e1"),
            ],
        )
    acp = tmp_path / "antigravity-acp"
    live_brain = _file(acp / "brain" / _uuid(10) / "notes.md")
    live_conv = _file(acp / "conversations" / f"{_uuid(10)}.db")
    old_brain = _file(acp / "brain" / _uuid(11) / "notes.md")
    old_conv = _file(acp / "conversations" / f"{_uuid(11)}.db")

    retention._acp_retention(db, acp, time.time() + 1, apply=True)

    assert live_brain.exists() and live_conv.exists()
    assert not old_brain.exists() and not old_conv.exists()


def test_discover_acp_homes_deduplicates_and_skips_symlinks(tmp_path, monkeypatch):
    db = tmp_path / "data" / "orchestra.db"
    primary = db.parent / "antigravity-auth-home"
    primary.mkdir(parents=True)
    fake_home = tmp_path / "userhome"
    secondary = fake_home / ".local" / "share" / "t3-vps" / "antigravity-home"
    secondary.mkdir(parents=True)
    extra = tmp_path / "extra-profile"
    extra.mkdir()
    target = tmp_path / "symlink-target"
    target.mkdir()
    symlink_home = tmp_path / "symlink-profile"
    symlink_home.symlink_to(target, target_is_directory=True)
    missing = tmp_path / "does-not-exist"

    monkeypatch.setenv(
        "ORCHESTRA_ACP_EXTRA_HOMES",
        f"{primary}:{secondary}:{extra}:{extra}:{symlink_home}:{missing}:relative/path",
    )
    monkeypatch.delenv("T3_VPS_ROOT", raising=False)

    homes = retention._discover_acp_homes(
        db, include_default_secondary=True, user_home=fake_home,
    )
    assert homes == [primary, secondary, extra]


def test_run_retention_covers_secondary_profile_acp_uv_and_trash(tmp_path, monkeypatch):
    db = tmp_path / "data" / "orchestra.db"
    db.parent.mkdir(parents=True)
    _sessions(db, [
        (_uuid(1), _uuid(2), "[]", "running"),
        (_uuid(3), _uuid(4), "[]", "archived"),
    ])
    primary = db.parent / "antigravity-auth-home"
    fake_home = tmp_path / "userhome"
    secondary = fake_home / ".local" / "share" / "t3-vps" / "antigravity-home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("T3_VPS_ROOT", raising=False)
    monkeypatch.delenv("ORCHESTRA_ACP_EXTRA_HOMES", raising=False)

    kept: list[Path] = []
    obsolete: list[Path] = []
    for home in (primary, secondary):
        (home / ".cache" / "uv").mkdir(parents=True)
        (home / ".local" / "share" / "Trash").mkdir(parents=True)
        acp = home / ".gemini" / "antigravity-acp"
        kept.append(_file(acp / "conversations" / f"{_uuid(2)}.db"))
        obsolete.append(_file(acp / "conversations" / f"{_uuid(4)}.db"))
        obsolete.append(_file(acp / "brain" / _uuid(4) / "artifact.bin", b"x" * 100))

    future_now = time.time() + 10 * retention.DAY
    # Force cutoff past newly created ctime via monkeypatching time.time.
    monkeypatch.setattr(retention.time, "time", lambda: future_now)

    commands: list[list[str]] = []

    def fake_run(args, **kwargs):
        commands.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(retention.subprocess, "run", fake_run)

    retention._run_retention(db, apply=False, include_default_secondary=True)
    assert all(p.exists() for p in obsolete)
    assert commands == [
        ["trash-empty", "-f", "--trash-dir", str(primary / ".local/share/Trash"), "--dry-run", "3"],
        ["trash-empty", "-f", "--trash-dir", str(secondary / ".local/share/Trash"), "--dry-run", "3"],
    ]

    commands.clear()
    retention._run_retention(db, apply=True, include_default_secondary=True)
    assert all(p.exists() for p in kept)
    assert all(not p.exists() for p in obsolete)
    assert commands == [
        ["uv", "cache", "prune", "--cache-dir", str(primary / ".cache/uv")],
        ["trash-empty", "-f", "--trash-dir", str(primary / ".local/share/Trash"), "3"],
        ["uv", "cache", "prune", "--cache-dir", str(secondary / ".cache/uv")],
        ["trash-empty", "-f", "--trash-dir", str(secondary / ".local/share/Trash"), "3"],
    ]


def test_private_retention_keeps_one_when_newest_replicated_and_two_when_not(tmp_path):
    first = _private(tmp_path, 1, b"day-1")
    second = _private(tmp_path, 2, b"day-2")
    third = _private(tmp_path, 3, b"day-3")

    # Unreplicated: keeps 2 distinct generations (second + third), marks first obsolete.
    assert backup._private_retention(tmp_path, apply=False)[0] == 1

    # Only older archive replicated: newest is NOT confirmed off-VPS, so still keeps 2.
    backup._record_replicated(tmp_path, "private", second, backup._sha256(second))
    assert backup._private_retention(tmp_path, apply=False)[0] == 1

    # Newest archive replicated: keeps 1 (third), marks first + second obsolete.
    backup._record_replicated(tmp_path, "private", third, backup._sha256(third))
    assert backup._private_retention(tmp_path, apply=False)[0] == 2

    # Corrupted/modified newest archive fails closed back to keeping 2.
    third.write_bytes(b"day-3-rebuilt")
    assert backup._private_retention(tmp_path, apply=False)[0] == 1

    # Re-stamp verified newest archive and apply: prunes first + second, keeps third.
    backup._record_replicated(tmp_path, "private", third, backup._sha256(third))
    assert backup._private_retention(tmp_path, apply=True)[0] == 2
    assert third.exists() and backup._aux_manifest(third).exists()
    assert not first.exists() and not second.exists()

    # Symlinked replication state file must fail closed (keep=2).
    fourth = _private(tmp_path, 4, b"day-4")
    real_state = tmp_path / "real-state.json"
    real_state.write_text(json.dumps({
        "private": {
            "archive": fourth.name,
            "sha256": backup._sha256(fourth),
            "size": fourth.stat().st_size,
            "replicated_at_utc": "2026-12-25T00:00:00+00:00",
        }
    }))
    state_link = tmp_path / backup.REPLICATION_STATE_NAME
    state_link.unlink()
    state_link.symlink_to(real_state)
    assert backup._private_retention(tmp_path, apply=False)[0] == 0


def test_private_tasks_retention_prunes_old_heavy_artifacts_and_preserves_reports(tmp_path):
    assert retention.PRIVATE_TASK_HEAVY_MIN_BYTES == 10 * 1024 * 1024
    tasks_dir = tmp_path / ".orchestra" / "private" / "tasks"
    old_task = tasks_dir / "V-100"
    fresh_task = tasks_dir / "V-200"

    # Reports and small files that MUST always be preserved.
    preserved_reports = [
        _file(old_task / "report.md", b"# Report\n" * 20),
        _file(old_task / "plan.rst", b"plan\n" * 20),
        _file(old_task / "notes.txt", b"notes\n" * 20),
        _file(old_task / "check.py", b"print('ok')\n" * 20),
        _file(old_task / "run.sh", b"#!/bin/sh\necho ok\n" * 20),
        _file(old_task / "cfg.yaml", b"k: v\n" * 20),
        _file(old_task / "cfg.yml", b"k: v\n" * 20),
        _file(old_task / "summary.json", b'{"ok": true}\n' * 20),
        # Even a report file whose content starts with ELF magic is preserved under 1 MiB.
        _file(old_task / "elf-note.md", b"\x7fELF" + b"x" * 2048),
        # Small heavy-extension files below min_bytes stay.
        _file(old_task / "tiny.tar.zst", b"x" * 512),
        _file(old_task / "small.log", b"x" * 512),
        # Non-targeted heavy image stays.
        _file(old_task / "sheet.jpg", b"J" * 4096),
    ]

    # Heavy temporary artifacts >= min_bytes (2048 in this test) older than cutoff.
    obsolete_heavy = [
        _file(old_task / "stand.tar.zst", b"A" * 2048),
        _file(old_task / "cli.tar.gz", b"B" * 2048),
        _file(old_task / "archive.zip", b"C" * 2048),
        _file(old_task / "before.bundle", b"D" * 2048),
        _file(old_task / "trace.jsonl", b"E" * 2048),
        _file(old_task / "raw.log", b"F" * 2048),
        _file(old_task / "capture.webm", b"G" * 2048),
        _file(old_task / "probe.sqlite", b"H" * 2048),
        _file(old_task / "bin" / "antigravity", b"\x7fELF" + b"\x00" * 3000),
    ]

    # Symlink pointing to an external heavy file must never touch the target.
    external_target = _file(tmp_path / "external.tar.zst", b"Z" * 4096)
    symlink_artifact = old_task / "link.tar.zst"
    symlink_artifact.symlink_to(external_target)

    cutoff = time.time() + 1.0
    # Fresh heavy files created after cutoff must be preserved.
    fresh_heavy = [
        _file(fresh_task / "new.tar.zst", b"N" * 4096),
        _file(fresh_task / "bin" / "codex", b"\x7fELF" + b"\x00" * 4096),
    ]
    import os
    future = cutoff + 60.0
    for path in fresh_heavy:
        os.utime(path, (future, future))

    expected_bytes = sum(p.stat().st_size for p in obsolete_heavy)
    dry_files, dry_bytes = retention._private_tasks_retention(
        tasks_dir, cutoff, apply=False, min_bytes=2048,
    )
    assert dry_files == len(obsolete_heavy)
    assert dry_bytes == expected_bytes
    assert all(p.exists() for p in obsolete_heavy)

    applied_files, applied_bytes = retention._private_tasks_retention(
        tasks_dir, cutoff, apply=True, min_bytes=2048,
    )
    assert applied_files == len(obsolete_heavy)
    assert applied_bytes == expected_bytes
    assert all(not p.exists() for p in obsolete_heavy)
    # Emptied subdirectory inside task dir is cleaned up; task dir and root remain.
    assert not (old_task / "bin").exists()
    assert old_task.is_dir() and tasks_dir.is_dir()
    assert all(p.exists() for p in preserved_reports)
    assert all(p.exists() for p in fresh_heavy)
    assert symlink_artifact.is_symlink() and external_target.exists()


def test_private_tasks_retention_refuses_symlinked_root_and_cross_device(tmp_path, monkeypatch):
    real_dir = tmp_path / "real-tasks"
    victim = _file(real_dir / "V-1" / "dump.tar.zst", b"X" * 4096)
    link_dir = tmp_path / "linked-tasks"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(RuntimeError, match="refusing redirected retention path"):
        retention._private_tasks_retention(link_dir, time.time() + 10, apply=True, min_bytes=1024)
    assert victim.exists()

    # Cross-device entry (different st_dev) must be skipped.
    other_dev_dir = real_dir / "V-2"
    other_file = _file(other_dev_dir / "dump.tar.zst", b"Y" * 4096)
    orig_lstat = Path.lstat

    def fake_lstat(self: Path):
        st = orig_lstat(self)
        if self == other_dev_dir:
            fields = list(st)
            fields[2] = st.st_dev + 1
            return type(st)(fields)
        return st

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    files, _bytes = retention._private_tasks_retention(
        real_dir, time.time() + 10, apply=True, min_bytes=1024,
    )
    assert files == 1
    assert not victim.exists()
    assert other_file.exists()


def test_vps_retention_invalid_days_fails_closed(tmp_path, monkeypatch, capsys):
    db = tmp_path / "orchestra.db"
    _sessions(db, [])
    monkeypatch.setattr(retention, "_service_paths", lambda: (db, tmp_path))
    monkeypatch.setattr(sys, "argv", ["vps_retention.py", "--dry-run", "--acp-days", "0"])
    assert retention.main() == 1
    assert "VPS_RETENTION_FAILURE" in capsys.readouterr().err

