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
