from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from app.runner.daemon import RunnerDaemon
from app.runner.protocol import b64_decode, b64_encode
from app.runner.spool import SpoolStore
from tests.test_runner_core import _JsonRpcClient


@pytest.mark.asyncio
@pytest.mark.parametrize("trailing_frame", [False, True])
async def test_committed_ack_keeps_idle_output_and_rotates_at_handoff(tmp_path: Path, trailing_frame: bool):
    sock = Path(os.path.relpath(tmp_path / "r.sock"))
    daemon = RunnerDaemon(sock, tmp_path / "spool", cgroup_root=tmp_path / "no-cgroup", gc_interval_s=0.01)
    await daemon.start()
    client = await _JsonRpcClient.connect(sock)
    try:
        await client.call("hello", {"protocol_version": 1})
        await client.call("proc/spawn", {
            "proc_id": "p",
            "cmd": [sys.executable, "-u", "-c", "import sys;\nfor line in sys.stdin: print(line.strip())"],
        })
        await client.call("turn/start", {
            "turn_id": "first", "proc_id": "p", "stdin_frame_b64": b64_encode(b"result\n"),
            "deadline_at": time.time() + 3600,
        })
        await client.call("turn/attach", {"turn_id": "first", "after_seq": 0})
        first = (await client.next_notification())["params"]
        ack = {"turn_id": "first", "through_seq": first["seq"]}
        assert not (await client.call("turn/ack", ack))["released"]
        assert not (await client.call("turn/ack", {**ack, "committed_sha256": "0" * 64})).get("committed")
        committed = await client.call("turn/ack", {**ack, "committed_sha256": first["sha256"]})
        assert committed["committed"] and not committed["released"]
        deadline = daemon.procs._turns["first"].deadline_task
        assert deadline is not None and deadline.cancelling()
        spool = daemon.spool_store
        assert spool.active_path("first").is_file()
        contender = RunnerDaemon(sock, spool.state_dir, cgroup_root=tmp_path / "no-cgroup")
        with pytest.raises(BlockingIOError):
            await contender.start()
        await contender.stop()
        assert sock.is_socket() and spool.active_path("first").is_file()
        if trailing_frame:
            await client.call("proc/write", {"proc_id": "p", "command_id": "idle", "data_b64": b64_encode(b"idle reply\n")})
            idle = (await client.next_notification())["params"]
            assert b64_decode(idle["data_b64"]) == b"idle reply\n"
            assert idle["turn_id"] == "first"

        await client.call("turn/start", {"turn_id": "second", "proc_id": "p", "stdin_frame_b64": b64_encode(b"next\n")})
        await client.call("turn/attach", {"turn_id": "second", "after_seq": 0})
        next_frame = (await client.next_notification())["params"]
        assert b64_decode(next_frame["data_b64"]) == b"next\n"
        assert next_frame["turn_id"] == "second"
        if trailing_frame:
            assert spool.active_path("first").is_file()
            assert [r["seq"] for r in spool.read_after("first", 0)] == [1, 2]
        else:
            assert not spool.active_path("first").exists()
            assert [r["seq"] for r in spool.read_after("first", 0)] == [1]
            mtime = spool.done_path("first").stat().st_mtime
            assert spool.run_gc(now=mtime + spool.done_retention_s - 1)["deleted_done"] == 0
            assert spool.run_gc(now=mtime + spool.done_retention_s + 1)["deleted_done"] == 1
        assert spool.active_path("second").is_file()
    finally:
        await client.close()
        await daemon.stop()


@pytest.mark.asyncio
async def test_restart_requires_exact_clean_completion_and_gc_preserves_unknown(tmp_path: Path):
    spool = SpoolStore(tmp_path / "spool")
    spool.ensure_dirs()
    for turn_id in ("proven", "stale", "torn", "quarantined", "bad-reservation"):
        spool.save_reservation("turn", turn_id, {"turn_id": turn_id})
        frame = spool.append(turn_id, "stdout", b"provider end")
        assert spool.ack_turn(turn_id, 1, committed_sha256=frame["sha256"])["committed"]
    spool.append("stale", "stdout", b"needs replay")
    with spool.active_path("torn").open("ab") as file:
        file.write(b"incomplete")
    (spool.quarantine_dir / "quarantined.123.torn").write_bytes(b"evidence")
    (spool.reservations_dir / "turn-bad-reservation.json").write_bytes(b"\xff")
    spool.active_path("unknown").touch()
    os.utime(spool.active_path("unknown"), (0, 0))
    sentinel = tmp_path / "sentinel"
    sentinel.write_bytes(b"external")
    spool.active_path("link").symlink_to(sentinel)
    spool.done_path("link").symlink_to(sentinel)

    sock = Path(os.path.relpath(tmp_path / "r.sock"))
    restarted = RunnerDaemon(sock, spool.state_dir, cgroup_root=tmp_path / "no-cgroup")
    await restarted.start()
    try:
        assert spool.done_path("proven").exists()
        active = {entry["turn_id"] for entry in restarted.procs.list_active_turns()}
        assert active == {"stale", "torn", "quarantined", "bad-reservation", "unknown"}
        assert restarted.spool_store.read_after("stale", 1)[0]["seq"] == 2
        stats = restarted.spool_store.run_gc(now=spool.done_path("proven").stat().st_mtime + spool.done_retention_s + 1)
        assert stats["deleted_done"] == 1
        assert stats["deleted_unacked_expired"] == stats["deleted_quarantine"] == 0
        assert spool.active_path("unknown").is_file()
        assert spool.active_path("link").is_symlink() and spool.done_path("link").is_symlink()
        assert sentinel.read_bytes() == b"external"
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_cancelled_gc_inventory_has_no_unlink_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    daemon = RunnerDaemon(state_dir=tmp_path / "spool")
    spool = daemon.spool_store
    spool.ensure_dirs()
    frame = spool.append("done", "terminal", b'{"exit_code":0}')
    terminal_digest = spool.open_turn("done").terminal_digest
    assert spool.ack_turn("done", frame["seq"], terminal_digest)["released"]
    os.utime(spool.done_path("done"), (0, 0))
    scan_entered, release_scan, scan_finished = threading.Event(), threading.Event(), threading.Event()
    inventory = spool.gc_inventory

    def blocked_inventory():
        snapshot = inventory()
        scan_entered.set()
        release_scan.wait(timeout=3)
        scan_finished.set()
        return snapshot

    monkeypatch.setattr(spool, "gc_inventory", blocked_inventory)
    gc = asyncio.create_task(daemon._run_gc())
    try:
        assert await asyncio.to_thread(scan_entered.wait, 3)
        gc.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gc
    finally:
        release_scan.set()
    assert await asyncio.to_thread(scan_finished.wait, 3)
    assert spool.done_path("done").exists()


@pytest.mark.asyncio
async def test_gc_serializes_snapshots_and_preserves_a_replaced_active_spool(tmp_path: Path):
    daemon = RunnerDaemon(state_dir=tmp_path / "spool", max_spool_bytes=200)
    spool = daemon.spool_store
    spool.ensure_dirs()
    spool.append("replaced", "terminal", b'{"exit_code":0}')
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"unknown successor content")
    os.replace(replacement, spool.active_path("replaced"))
    assert spool.run_gc(now=spool.open_turn("replaced").terminal_ts + spool.unacked_retention_s + 1)["deleted_unacked_expired"] == 0
    assert spool.active_path("replaced").read_bytes() == b"unknown successor content"
    for tid in ("d1", "d2", "d3"):
        spool.done_path(tid).write_bytes(b"x" * 85)
    total = sum(result["deleted_done"] for result in await asyncio.gather(daemon._run_gc(), daemon._run_gc()))
    assert total == 1


def test_gc_refuses_symlinked_turns_directory(tmp_path: Path):
    spool = SpoolStore(tmp_path / "spool", max_total_bytes=1)
    spool.ensure_dirs()
    spool.done_path("keep").write_bytes(b"archived bytes")
    turns = spool.state_dir / "turns"
    redirected = tmp_path / "unmanaged"
    turns.rename(redirected)
    turns.symlink_to(redirected, target_is_directory=True)
    assert spool.run_gc()["deleted_done"] == 0
    assert (redirected / "done" / "keep.jsonl").read_bytes() == b"archived bytes"


@pytest.mark.asyncio
async def test_gc_counts_handoff_inode_once_in_mixed_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    daemon = RunnerDaemon(state_dir=tmp_path / "spool")
    spool = daemon.spool_store
    spool.ensure_dirs()
    spool.save_reservation("turn", "handoff", {"turn_id": "handoff"})
    frame = spool.append("handoff", "stdout", b"provider end")
    assert spool.ack_turn("handoff", frame["seq"], committed_sha256=frame["sha256"])["committed"]
    size = spool.active_path("handoff").stat().st_size
    spool.max_total_bytes = size + 1
    reservation = spool.load_reservation("turn", "handoff")
    assert reservation is not None
    active_scanned, handoff_finished = threading.Event(), threading.Event()
    dir_entries = spool._dir_entries

    def scan_with_handoff(directory):
        entries = dir_entries(directory)
        if directory == spool.active_dir:
            active_scanned.set()
            assert handoff_finished.wait(timeout=3)
        return entries

    monkeypatch.setattr(spool, "_dir_entries", scan_with_handoff)
    gc = asyncio.create_task(daemon._run_gc())
    try:
        assert await asyncio.to_thread(active_scanned.wait, 3)
        assert spool.retire_committed(spool.open_turn("handoff"), reservation)
    finally:
        handoff_finished.set()
        stats = await gc

    assert stats["deleted_done"] == 0
    assert stats["total_bytes"] == size
    assert not stats["over_cap"]
    assert spool.done_path("handoff").is_file()
