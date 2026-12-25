"""Offline recovery contracts. All receiver commands run in the test directory."""
from __future__ import annotations

import fcntl
import gzip
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import orchestra_backup as backup


def _remote(command):
    if command.startswith("mountpoint "):
        command = command.split(" && ", 1)[1]
    result = subprocess.run(command, shell=True, text=True, capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout


def _transfer(source, partial, seconds):
    assert 20 <= seconds <= 450
    subprocess.run(
        ["rsync", "--partial", "--append-verify", "--", source, partial],
        check=True, capture_output=True, timeout=10,
    )
    return True


@pytest.fixture
def receiver(tmp_path, monkeypatch):
    destination = tmp_path / "restore host's backups"
    destination.mkdir()
    (tmp_path / "backups").mkdir()
    monkeypatch.setattr(backup, "LAPTOP_DIR", str(destination))
    extras = tmp_path / "extras"
    extras.mkdir()
    generations = backup._extra_generations
    monkeypatch.setattr(backup, "_extra_generations", lambda _: generations(extras))
    monkeypatch.setattr(backup, "_JOB_STARTED", time.monotonic())
    monkeypatch.setattr(backup, "_service_paths", lambda: (tmp_path / "db", tmp_path / "tasks"))
    monkeypatch.setattr(backup, "_laptop_tunnel_available", lambda: True)
    monkeypatch.setattr(backup, "_ssh", _remote)
    monkeypatch.setattr(backup, "_rsync_to_laptop", _transfer)
    monkeypatch.setattr(backup, "_scan_and_push_tasks", lambda *_: pytest.fail("unexpected push"))
    monkeypatch.setattr(sys, "argv", ["backup", "--sync-database-laptop"])
    return destination


def _archive(directory, day=2, *, private=False):
    name = f"orchestra-private-2026-01-{day:02d}.tar.zst" if private else (
        f"orchestra-db-2026-01-{day:02d}.sqlite.zst"
    )
    archive = directory / name
    archive.write_bytes(subprocess.check_output(["zstd", "-q", "-c"], input=name.encode() * 20))
    if not private:
        backup._write_json_atomic(backup._manifest_path(archive), {
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "compressed_bytes": archive.stat().st_size,
            "sha256_zstd": backup._sha256(archive),
        })
    return archive


def _partial(path):
    return path.with_name(path.name + ".partial")


@pytest.mark.parametrize("private", [False, True])
def test_multigigabyte_slice_defers_then_verifies_full_offset(
    receiver, tmp_path, monkeypatch, capsys, private,
):
    # Sparse offsets only. Simulate full-file digests and format verification.
    source = _archive(tmp_path / "backups", private=private)
    target = receiver / source.name
    total = 5 * 1024**3 + 12345
    offset = 4 * 1024**3 + 1024
    digest = "a" * 64
    with source.open("wb") as stream:
        stream.truncate(total)
    real_sha = backup._sha256
    monkeypatch.setattr(backup, "_sha256", lambda p: digest if p == source else real_sha(p))
    if private:
        monkeypatch.setattr(sys, "argv", ["backup", "--sync-auxiliary-laptop"])
        target = receiver / "private" / source.name
        (tmp_path / "extras" / "events-20260102-013000.db.gz").write_bytes(gzip.compress(b"ok"))
        monkeypatch.setattr(backup.time, "time", lambda: 3600)
    else:
        meta = backup._manifest_path(source)
        data = json.loads(meta.read_text())
        data.update(compressed_bytes=total, sha256_zstd=digest)
        backup._write_json_atomic(meta, data)
        monkeypatch.setattr(backup, "_verify_archive", lambda *_: data)
    checks = []

    def remote(command):
        args = shlex.split(command) if command.startswith(("nice ", "sha256sum ")) else [""]
        if args[-1] == str(_partial(target)) and args[0] in ("sha256sum", "nice"):
            checks.append(args[0])
            return digest if args[0] == "sha256sum" else ""
        return _remote(command)

    def transfer(path, partial, seconds):
        if path != source:
            return _transfer(path, partial, seconds)
        assert 20 <= seconds <= 450
        with partial.open("ab") as stream:
            stream.truncate(total if stream.tell() == offset else offset)
        return False

    monkeypatch.setattr(backup, "_ssh", remote)
    monkeypatch.setattr(backup, "_rsync_to_laptop", transfer)
    for expected in (offset, total):
        assert backup.main() == 0
        out = capsys.readouterr()
        assert f"LAPTOP_DEFERRED progress {source.name} bytes={expected}/{total}" in out.out
        assert "LAPTOP_VERIFIED" not in out.out and not out.err
        assert _partial(target).stat().st_size == expected
        assert not target.exists()
    assert backup.main() == 0
    assert target.stat().st_size == total and checks == ["sha256sum", "nice"]
    manifest = backup._aux_manifest(target) if private else backup._manifest_path(target)
    assert manifest.is_file() and not _partial(target).exists()


@pytest.mark.parametrize("failure", ["stall", "shrink", "mismatch", "transport", "oversize"])
def test_failed_slice_alerts_without_publishing(receiver, tmp_path, monkeypatch, capsys, failure):
    source = _archive(tmp_path / "backups")
    target = receiver / source.name
    partial = _partial(target)
    partial.write_bytes(source.read_bytes()[:5])

    def fail(source, partial, _seconds):
        if failure == "transport":
            raise RuntimeError("transport broke")
        if failure == "mismatch":
            partial.write_bytes(b"bad offset")
        if failure == "shrink":
            partial.write_bytes(b"x")
        if failure == "oversize":
            partial.write_bytes(source.read_bytes() + b"x")
        return False

    monkeypatch.setattr(backup, "_rsync_to_laptop", fail)
    assert backup.main() == 1
    result = capsys.readouterr()
    assert "BACKUP_FAILURE step=laptop" in result.err and "DEFERRED" not in result.out
    assert not target.exists() and not backup._manifest_path(target).exists()


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("orphan", [False, True])
def test_rollover_finishes_retained_upload_then_catches_up(
    receiver, tmp_path, monkeypatch, private, orphan,
):
    previous, current = [_archive(tmp_path / "backups", d, private=private) for d in (1, 2)]
    if private:
        monkeypatch.setattr(sys, "argv", ["backup", "--sync-auxiliary-laptop"])
        (tmp_path / "extras" / "events-20260102-013000.db.gz").write_bytes(gzip.compress(b"ok"))
        receiver = receiver / "private"
        receiver.mkdir()
    target = receiver / previous.name
    sidecar = backup._aux_manifest(target) if private else backup._manifest_path(target)
    if orphan:
        target.write_bytes(previous.read_bytes())
        _partial(sidecar).write_bytes(b'{\n')
    else:
        _partial(target).write_bytes(previous.read_bytes()[:10])
    assert backup.main() == 0
    assert target.read_bytes() == previous.read_bytes() and sidecar.is_file()
    assert not (receiver / current.name).exists()
    assert backup.main() == 0
    assert (receiver / current.name).read_bytes() == current.read_bytes()


def test_db_integrity_failure_and_manifest_interruption(receiver, tmp_path, monkeypatch, capsys):
    source = _archive(tmp_path / "backups")
    target = receiver / source.name
    manifest = backup._manifest_path(target)

    def reject(command):
        if command.startswith("nice -n 15 zstd"):
            raise RuntimeError("format failed")
        return _remote(command)

    monkeypatch.setattr(backup, "_ssh", reject)
    assert backup.main() == 1
    assert "format failed" in capsys.readouterr().err
    assert not target.exists() and not manifest.exists()
    monkeypatch.setattr(backup, "_ssh", _remote)

    def interrupt(path, partial, _seconds):
        assert path.name == manifest.name
        partial.write_bytes(path.read_bytes()[:10])
        return False

    monkeypatch.setattr(backup, "_rsync_to_laptop", interrupt)
    assert backup.main() == 0
    assert "LAPTOP_DEFERRED" in capsys.readouterr().out
    assert target.is_file() and not manifest.exists()
    monkeypatch.setattr(backup, "_rsync_to_laptop", _transfer)
    assert backup.main() == 0
    assert manifest.read_bytes() == backup._manifest_path(source).read_bytes()
    target.write_bytes(b"short")
    assert backup.main() == 0
    assert target.read_bytes() == source.read_bytes()


def test_task_failure_preserved_and_database_attempted(receiver, tmp_path, monkeypatch, capsys):
    source = _archive(tmp_path / "backups")
    monkeypatch.setattr(sys, "argv", ["backup", "--push-task-store"])

    def fail(*_args):
        raise RuntimeError("synthetic push error")

    monkeypatch.setattr(backup, "_scan_and_push_tasks", fail)
    assert backup.main() == 1
    assert (receiver / source.name).is_file()
    assert "BACKUP_FAILURE step=task-store-push" in capsys.readouterr().err
    monkeypatch.setattr(backup, "_ssh", fail)
    assert backup.main() == 1
    assert capsys.readouterr().err.count("BACKUP_FAILURE") == 2


def test_stale_pending_is_not_refreshed(receiver, tmp_path, monkeypatch, capsys):
    source = _archive(tmp_path / "backups")
    past = _archive(receiver, 1)
    old = datetime.now(timezone.utc) - timedelta(days=4)
    backup._write_json_atomic(backup._manifest_path(past), {"created_at_utc": old.isoformat()})
    monkeypatch.setattr(backup, "_transfer_slice_seconds", lambda: 5)
    assert backup.main() == 1
    result = capsys.readouterr()
    assert "LAPTOP_DEFERRED budget" in result.out
    assert "older than 3 days" in result.err and "refreshed" not in result.err
    assert not (receiver / source.name).exists()


def test_flock_mount_and_symlinks_fail_closed(receiver, tmp_path, monkeypatch):
    source = _archive(tmp_path / "backups")
    with (source.parent / ".orchestra-backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert backup.main() == 0
        assert not list(receiver.iterdir())
    target = _partial(receiver / source.name)
    sentinel = tmp_path / "untouched"
    sentinel.write_bytes(b"data")
    target.symlink_to(sentinel)
    assert backup.main() == 1
    assert target.is_symlink() and sentinel.read_bytes() == b"data"
    monkeypatch.setattr(backup, "LAPTOP_MOUNT", str(tmp_path))
    commands = []

    def unmounted(command):
        commands.append(command)
        raise RuntimeError("not mounted")

    monkeypatch.setattr(backup, "_ssh", unmounted)
    with pytest.raises(RuntimeError, match="not mounted"):
        backup._prepare_destination(receiver)
    assert len(commands) == 1 and commands[0].startswith("mountpoint -q ")


@pytest.mark.parametrize("kind", ["db", "private", "extra"])
def test_cleanup_requires_verified_newer_same_family_and_protects_active_files(receiver, kind):
    directory = receiver if kind == "db" else receiver / kind
    directory.mkdir(exist_ok=True)

    def archive(day):
        names = {
            "db": f"orchestra-db-2026-01-{day:02d}.sqlite.zst",
            "private": f"orchestra-private-2026-01-{day:02d}.tar.zst",
            "extra": f"events-202601{day:02d}-003000.db.gz",
        }
        return directory / names[kind]

    manifest = backup._manifest_path if kind == "db" else backup._aux_manifest
    replacement = archive(20)
    replacement.write_bytes(b"verified")
    digest = backup._sha256(replacement)
    meta = {"archive": replacement.name, "sha256": digest}
    if kind == "db":
        meta = {"compressed_bytes": replacement.stat().st_size, "sha256_zstd": digest,
                "created_at_utc": datetime.now(timezone.utc).isoformat()}
    sidecar = manifest(replacement)
    backup._write_json_atomic(sidecar, meta)
    obsolete = [_partial(archive(1)), _partial(manifest(archive(2)))]
    protected = [archive(3).name]
    preserved = [
        _partial(archive(3)), _partial(manifest(archive(3))), _partial(replacement),
        _partial(archive(21)), _partial(archive(99)), directory / "unrelated.partial",
        directory / "orchestra-db-2026-01-01.sqlite.zst.json.partial",
        directory / "other-20260101-003000.db.gz.partial",
        directory / "orchestra-private-2026-01-01.json.partial",
    ]
    stamp = time.time() - 8 * 86400
    for path in obsolete + preserved:
        path.write_bytes(b"safe")
        os.utime(path, (stamp, stamp))
    symlink = _partial(archive(4))
    symlink.symlink_to(preserved[0])
    linked = _partial(archive(5))
    linked.hardlink_to(preserved[0])
    fresh = _partial(archive(6))
    fresh.write_bytes(b"safe")
    nested = _partial(archive(7))
    nested.mkdir()
    backup._laptop_retention(kind, {replacement.name: "0" * 64}, protected)
    assert all(path.exists() for path in obsolete)
    backup._laptop_retention(kind, {replacement.name: digest}, protected)
    assert all(not path.exists() for path in obsolete)
    assert all(path.read_bytes() == b"safe" for path in preserved + [symlink, linked, fresh])
    assert symlink.is_symlink() and nested.is_dir() and replacement.is_file() and sidecar.is_file()


def test_db_rotation_counts_only_published_pairs(receiver):
    oldest, previous, current = [_archive(receiver, day) for day in (1, 2, 3)]
    orphan = receiver / "orchestra-db-2026-01-04.sqlite.zst"
    orphan.write_bytes(b"pending")
    backup._laptop_retention("db", {current.name: backup._sha256(current)}, [])
    assert not oldest.exists() and not backup._manifest_path(oldest).exists()
    assert previous.exists() and current.exists() and orphan.read_bytes() == b"pending"


def test_auxiliary_rotation_gives_every_family_a_slice(receiver, tmp_path, monkeypatch, capsys):
    private = _archive(tmp_path / "backups", private=True)
    files = [tmp_path / "extras" / f"{name}-20260102-013000.db.gz" for name in ("alpha", "beta")]
    for path in files:
        path.write_bytes(gzip.compress(b"events"))
    monkeypatch.setattr(sys, "argv", ["backup", "--sync-auxiliary-laptop"])
    seen = []

    def advance(source, partial, seconds):
        seen.append(source)
        partial.write_bytes(source.read_bytes()[:8])
        return False

    monkeypatch.setattr(backup, "_rsync_to_laptop", advance)
    for hour in range(3):
        monkeypatch.setattr(backup.time, "time", lambda: hour * 3600)
        assert backup.main() == 0
    assert set(seen) == {*files, private}
    result = capsys.readouterr()
    assert result.out.count("LAPTOP_DEFERRED progress") == 3
    assert "LAPTOP_VERIFIED" not in result.out and not result.err


def test_extra_rollover_rechecks_orphan_but_skips_retesting_published_pair(
    receiver, tmp_path, monkeypatch,
):
    prior, latest = [
        tmp_path / "extras" / f"events-2026010{day}-013000.db.gz" for day in (1, 2)
    ]
    for path in (prior, latest):
        path.write_bytes(gzip.compress(path.name.encode()))
    target = receiver / "extra"
    target.mkdir()
    (target / prior.name).write_bytes(prior.read_bytes())
    selected = backup._resume_candidate(backup._extra_generations(tmp_path / "extras")[0], target)
    assert selected == prior
    manifest = backup._aux_manifest(prior)
    digest = backup._sha256(prior)
    backup._write_json_atomic(manifest, {"archive": prior.name, "sha256": digest})
    calls = []

    def observe(command):
        calls.append(command)
        return _remote(command)

    monkeypatch.setattr(backup, "_ssh", observe)
    for _ in range(2):
        assert backup._copy_auxiliary(prior, manifest, digest, "extra")
    assert len([c for c in calls if c.startswith("nice -n 15 gzip -t")]) == 1
    assert backup._resume_candidate([latest, prior], target) == latest


def test_rebuilt_source_and_corrupt_full_partial_are_retryable(receiver, tmp_path, capsys):
    source = _archive(tmp_path / "backups")
    target = receiver / source.name
    for length in (4, source.stat().st_size):
        _partial(target).write_bytes(b"x" * length)
        assert backup.main() == 1
        assert "checksum mismatch" in capsys.readouterr().err
        assert not _partial(target).exists() and not target.exists()
    assert backup.main() == 0
    assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("private", [False, True])
def test_replication_aware_retention_keeps_two_until_newest_replicates_then_keeps_one(
    receiver, tmp_path, monkeypatch, private,
):
    backups_dir = tmp_path / "backups"
    previous, current = [_archive(backups_dir, day, private=private) for day in (1, 2)]
    if private:
        monkeypatch.setattr(sys, "argv", ["backup", "--sync-auxiliary-laptop"])
        (tmp_path / "extras" / "events-20260102-013000.db.gz").write_bytes(gzip.compress(b"ok"))
        remote_dir = receiver / "private"
        remote_dir.mkdir()
    else:
        remote_dir = receiver

    # Pending previous-day partial triggers rollover resume on run 1.
    _partial(remote_dir / previous.name).write_bytes(previous.read_bytes()[:8])

    # Run 1 finishes previous (day 1). Newest (day 2) is NOT yet replicated -> both stay locally.
    assert backup.main() == 0
    assert (remote_dir / previous.name).is_file()
    assert previous.exists() and current.exists()

    # Run 2 replicates newest (day 2) -> verified & stamped -> day 1 is pruned, day 2 remains.
    assert backup.main() == 0
    assert (remote_dir / current.name).read_bytes() == current.read_bytes()
    assert current.exists()
    assert not previous.exists()

    # Next day's local archive (day 3) arrives before off-VPS sync -> keeps 2 (day 2 + day 3).
    newer = _archive(backups_dir, 3, private=private)
    if private:
        assert backup._private_retention(backups_dir, apply=True)[0] == 0
    else:
        backup._retain_local(backups_dir)
    assert current.exists() and newer.exists()

