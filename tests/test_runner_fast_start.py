from __future__ import annotations

import asyncio
import json
import os
import threading
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from app.runner import daemon as runner_daemon
from app.runner import spool as runner_spool
from app.runner.protocol import ERR_STALE_CONTROLLER, ERR_UNKNOWN_TURN, PROTOCOL_VERSION, b64_encode, sha256_hex
from tests.test_runner_core import _JsonRpcClient


_FRAME_COUNT = 256
_MIDDLE_SEQ = 129
_NOW = 1_800_000_000.0
_RETENTION = 3600.0
_PREVIEW_READ_LIMIT = 16 * 1024
_STARTUP_RECEIPT_BUDGET = 16 * 1024 * 1024


def _legacy_turn(
    store: runner_spool.SpoolStore,
    turn_id: str,
    *,
    final_stream: str = "terminal",
    damage: str | None = None,
    count: int = _FRAME_COUNT,
    stdout_bytes: int = 1500,
    ts: float = _NOW,
    receipt: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Write the legacy JSONL and reservation directly, with no newer metadata."""
    records = []
    for seq in range(1, count + 1):
        if seq == _MIDDLE_SEQ and damage == "gap":
            continue
        stream = final_stream if seq == count else "stdout"
        data = b'{"exit_code":0}' if stream == "terminal" else f"{seq:04d} ".encode() + b"x" * stdout_bytes
        digest = sha256_hex(data)
        if seq == _MIDDLE_SEQ and damage == "corrupt":
            data = b"?" + data[1:]
        records.append({"seq": seq, "ts": ts, "stream": stream, "data_b64": b64_encode(data), "sha256": digest})
    raw = b"".join(json.dumps(record).encode() + b"\n" for record in records)
    if damage == "torn":
        raw += b'{"seq":257,"ts":'
    store.active_path(turn_id).write_bytes(raw)
    final = records[-1]
    reservation = {
        "turn_id": turn_id,
        "proc_id": f"proc-{turn_id}",
        "command_id": f"cmd-{turn_id}",
        "instance_id": "previous-instance",
        "deadline_at": ts + 120,
        "started_at": ts - 10,
        "write_state": "written",
    }
    if receipt:
        reservation["completion"] = {"seq": final["seq"], "sha256": final["sha256"]}
    store.save_reservation("turn", turn_id, reservation)
    return raw, final


class _MeasuredFile:
    def __init__(self, file, on_read):
        self.file, self.on_read = file, on_read

    def __enter__(self):
        self.file.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self.file.__exit__(*exc_info)

    def __getattr__(self, name):
        return getattr(self.file, name)

    def __iter__(self):
        for line in self.file:
            self.on_read(len(line))
            yield line

    def read(self, *args):
        data = self.file.read(*args)
        self.on_read(len(data))
        return data

    def readline(self, *args):
        line = self.file.readline(*args)
        self.on_read(len(line))
        return line


def _measure_recovery(monkeypatch, paths):
    inodes = {}
    for path in paths:
        info = path.stat()
        inodes[info.st_dev, info.st_ino] = path.stem
    bytes_read = Counter()
    validations = Counter()

    def identify(fd):
        info = os.fstat(fd)
        return inodes.get((info.st_dev, info.st_ino))

    fdopen = os.fdopen
    validate = runner_spool._validate_record

    def measured_fdopen(fd, *args, **kwargs):
        file = fdopen(fd, *args, **kwargs)
        if (turn_id := identify(fd)) is None:
            return file

        def on_read(size):
            bytes_read[turn_id] += size

        return _MeasuredFile(file, on_read)

    def measure_os_read(read):
        def measured(fd, *args, **kwargs):
            data = read(fd, *args, **kwargs)
            if (turn_id := identify(fd)) is not None:
                bytes_read[turn_id] += len(data)
            return data

        return measured

    def measured_validation(line):
        validations["records"] += 1
        return validate(line)

    monkeypatch.setattr(os, "fdopen", measured_fdopen)
    monkeypatch.setattr(os, "read", measure_os_read(os.read))
    monkeypatch.setattr(os, "pread", measure_os_read(os.pread))
    monkeypatch.setattr(runner_spool, "_validate_record", measured_validation)
    return bytes_read, validations


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner_daemon, "sd_notify", lambda message: None)
    daemon = runner_daemon.RunnerDaemon(
        Path("r.sock"), tmp_path / "spool", cgroup_root=tmp_path / "no-cgroup",
        gc_interval_s=0, unacked_retention_s=_RETENTION,
    )
    daemon.spool_store.ensure_dirs()
    return daemon


@asynccontextmanager
async def _connected(daemon):
    await daemon.start()
    try:
        client = await _JsonRpcClient.connect(daemon.socket_path)
        try:
            await client.call("hello", {"protocol_version": PROTOCOL_VERSION})
            yield client
        finally:
            await client.close()
    finally:
        await daemon.stop()


def _terminal_digest(turn_id, final):
    return runner_spool.compute_terminal_digest(turn_id, final["seq"], final["sha256"])


@asynccontextmanager
async def _pause_scan(monkeypatch, store, turn_id, after_seq):
    """Keep the caller suspended after the worker has read the snapshot."""
    loop = asyncio.get_running_loop()
    entered, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    scan = store.scan

    def paused_scan(state, cursor=None):
        result = scan(state, cursor)
        if state.turn_id == turn_id and cursor == after_seq:
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(timeout=5), "test did not release the spool scan"
            finally:
                loop.call_soon_threadsafe(exited.set)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store, "scan", paused_scan)
        try:
            yield entered
        finally:
            release.set()
            if entered.is_set():
                await asyncio.wait_for(exited.wait(), timeout=5)


@pytest.mark.asyncio
async def test_ready_and_first_inventory_bound_legacy_spool_reads(runner, monkeypatch):
    store = runner.spool_store
    specs = {
        "selected": ("terminal", "gap"),
        "other-terminal": ("terminal", None),
        "stdout": ("stdout", None),
    }
    legacy = {
        key: _legacy_turn(store, key, final_stream=stream, damage=damage)
        for key, (stream, damage) in specs.items()
    }
    stale = store.load_reservation("turn", "stdout")
    assert stale is not None
    stale["completion"] = {"seq": _FRAME_COUNT - 1, "sha256": sha256_hex(b"previous output")}
    store.save_reservation("turn", "stdout", stale)
    bytes_read, validations = _measure_recovery(monkeypatch, [store.active_path(key) for key in specs])
    ready = []

    def observe_ready(message):
        if message == "READY=1":
            ready.append((bytes_read.copy(), validations["records"]))

    monkeypatch.setattr(runner_daemon, "sd_notify", observe_ready)
    async with _connected(runner) as client:
        assert len(ready) == 1
        ready_bytes, ready_validations = ready[0]
        assert all(ready_bytes[key] <= _PREVIEW_READ_LIMIT for key in specs), ready_bytes
        assert ready_validations <= 32

        inventory = (await client.call("turn/list_active"))["turns"]
        turns = {entry["turn_id"]: entry for entry in inventory}
        assert turns.keys() == specs.keys()
        assert all(bytes_read[key] <= _PREVIEW_READ_LIMIT for key in specs), bytes_read
        assert validations["records"] <= 32
        for key, (stream, _) in specs.items():
            assert turns[key]["validation_pending"] is True
            assert turns[key]["proc_id"] == f"proc-{key}"
            assert turns[key]["instance_id"] == "previous-instance"
            assert turns[key]["deadline_at"] == _NOW + 120
            assert turns[key]["first_seq"] == 1
            assert turns[key]["last_seq"] == _FRAME_COUNT
            assert turns[key]["state"] == ("terminal_unacked" if stream == "terminal" else "active")

        before_attach = bytes_read.copy()
        after_seq = _FRAME_COUNT - 2
        info = await client.call("turn/attach", {"turn_id": "selected", "after_seq": after_seq})
        assert info["spool_gap"] is True
        assert info["gap_reason"] == f"seq_gap:{_MIDDLE_SEQ - 1}->{_MIDDLE_SEQ + 1}"
        assert not info.get("validation_pending")
        for seq, stream in ((_FRAME_COUNT - 1, "stdout"), (_FRAME_COUNT, "terminal")):
            replay = (await client.next_notification())["params"]
            assert (replay["turn_id"], replay["seq"], replay["stream"]) == ("selected", seq, stream)
            if stream == "terminal":
                digest = _terminal_digest("selected", legacy["selected"][1])
                assert replay["terminal_digest"] == info["terminal_digest"] == digest
        assert bytes_read["selected"] >= len(legacy["selected"][0])
        assert validations["records"] >= _FRAME_COUNT - 1
        assert bytes_read["other-terminal"] == before_attach["other-terminal"]
        assert bytes_read["stdout"] == before_attach["stdout"]


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["corrupt", "gap"])
async def test_cold_terminal_ack_does_not_archive_damaged_history(runner, damage):
    store = runner.spool_store
    raw, final = _legacy_turn(store, "damaged", damage=damage)
    _, clean = _legacy_turn(store, "clean")
    async with _connected(runner) as client:
        ack = await client.call_raw("turn/ack", {
            "turn_id": "damaged", "through_seq": final["seq"],
            "terminal_digest": _terminal_digest("damaged", final),
        })
        assert not ack.get("result", {}).get("released")
        assert store.active_path("damaged").read_bytes() == raw
        assert not store.done_path("damaged").exists()

        assert (await client.call("turn/ack", {
            "turn_id": "clean", "through_seq": clean["seq"],
            "terminal_digest": _terminal_digest("clean", clean),
        }))["released"]
        assert store.done_path("clean").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["corrupt", "gap"])
async def test_matching_completion_receipt_cannot_retire_damaged_history(runner, damage):
    store = runner.spool_store
    raw, _ = _legacy_turn(store, "damaged", final_stream="stdout", damage=damage, receipt=True)
    clean, _ = _legacy_turn(store, "clean", final_stream="stdout", count=2, receipt=True)
    async with _connected(runner) as client:
        assert store.done_path("clean").read_bytes() == clean
        assert store.active_path("damaged").read_bytes() == raw
        assert not store.done_path("damaged").exists()
        info = await client.call("turn/attach", {"turn_id": "damaged", "after_seq": _FRAME_COUNT - 1})
        assert info["spool_gap"] is True
        replay = (await client.next_notification())["params"]
        assert replay["seq"] == _FRAME_COUNT and replay["stream"] == "stdout"
        assert store.active_path("damaged").read_bytes() == raw
        assert not store.done_path("damaged").exists()


@pytest.mark.asyncio
async def test_ready_bounds_matching_receipt_work_and_gc_retires_deferred_spools(runner, monkeypatch):
    store = runner.spool_store
    turn_ids = [f"receipt-{idx:02d}" for idx in range(20)]
    raw, _ = _legacy_turn(store, turn_ids[0], final_stream="stdout", receipt=True, stdout_bytes=2800)
    seed = store.load_reservation("turn", turn_ids[0])
    assert seed is not None
    for turn_id in turn_ids[1:]:
        store.active_path(turn_id).write_bytes(raw)
        store.save_reservation("turn", turn_id, {**seed, "turn_id": turn_id})
    assert len(raw) * len(turn_ids) > _STARTUP_RECEIPT_BUDGET

    bytes_read, _ = _measure_recovery(monkeypatch, [store.active_path(turn_id) for turn_id in turn_ids])
    ready = []

    def observe_ready(message):
        if message == "READY=1":
            ready.append(bytes_read.total())

    monkeypatch.setattr(runner_daemon, "sd_notify", observe_ready)
    async with _connected(runner) as client:
        (ready_bytes,) = ready
        assert ready_bytes <= _STARTUP_RECEIPT_BUDGET + len(turn_ids) * _PREVIEW_READ_LIMIT
        remaining = {turn_id for turn_id in turn_ids if store.active_path(turn_id).is_file()}
        assert remaining
        assert all(not store.done_path(turn_id).exists() for turn_id in remaining)
        inventory = (await client.call("turn/list_active"))["turns"]
        assert {entry["turn_id"] for entry in inventory} == remaining
        assert all(entry["validation_pending"] for entry in inventory)

        await client.call("spool/gc")
        assert (await client.call("turn/list_active"))["turns"] == []
        for turn_id in turn_ids:
            assert not store.active_path(turn_id).exists()
            assert store.done_path(turn_id).read_bytes() == raw

        store.max_total_bytes = 1
        assert (await client.call("spool/gc"))["deleted_done"] == len(turn_ids)
        late = await client.call_raw("turn/attach", {"turn_id": min(remaining), "after_seq": 0})
        assert late["error"]["code"] == ERR_UNKNOWN_TURN


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["corrupt", "gap", "quarantined"])
async def test_gc_validates_expired_terminal_before_deleting(runner, damage):
    store = runner.spool_store
    old = _NOW - _RETENTION - 1
    raw, _ = _legacy_turn(store, "damaged", damage=damage, ts=old)
    if damage == "quarantined":
        (store.quarantine_dir / "damaged.123.torn").write_bytes(b"partial frame from an earlier recovery")
    _legacy_turn(store, "expired", ts=old)
    recent, _ = _legacy_turn(store, "recent")
    async with _connected(runner):
        stats = store.run_gc(now=_NOW)
        assert stats["deleted_unacked_expired"] == 1
        assert not store.active_path("expired").exists()
        assert store.active_path("damaged").read_bytes() == raw
        assert store.active_path("recent").read_bytes() == recent


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_proof", ["wrong-turn", "bool-seq"])
async def test_malformed_completion_receipt_cannot_retire_clean_history(runner, bad_proof):
    store = runner.spool_store
    raw, final = _legacy_turn(store, "kept", final_stream="stdout", count=1, receipt=True)
    reservation = store.load_reservation("turn", "kept")
    assert reservation is not None
    if bad_proof == "wrong-turn":
        reservation["turn_id"] = "some-other-turn"
    else:
        reservation["completion"]["seq"] = True
    store.save_reservation("turn", "kept", reservation)
    async with _connected(runner) as client:
        assert store.active_path("kept").read_bytes() == raw
        assert not store.done_path("kept").exists()
        info = await client.call("turn/attach", {"turn_id": "kept", "after_seq": 0})
        assert info["spool_gap"] is False
        assert (await client.next_notification())["params"]["sha256"] == final["sha256"]


@pytest.mark.asyncio
async def test_bad_started_at_does_not_hide_recoverable_turn(runner):
    store = runner.spool_store
    _legacy_turn(store, "kept", count=1)
    reservation = store.load_reservation("turn", "kept")
    assert reservation is not None
    store.save_reservation("turn", "kept", {**reservation, "started_at": "malformed"})
    async with _connected(runner) as client:
        (turn,) = (await client.call("turn/list_active"))["turns"]
        assert turn["turn_id"] == "kept"
        assert turn["proc_id"] == reservation["proc_id"]
        assert turn["instance_id"] == reservation["instance_id"]
        assert turn["state"] == "terminal_unacked"


@pytest.mark.asyncio
async def test_torn_legacy_tail_is_repaired_on_attach(runner):
    store = runner.spool_store
    raw, final = _legacy_turn(store, "torn", damage="torn")
    valid, tail = raw.rsplit(b"\n", 1)
    async with _connected(runner) as client:
        assert store.active_path("torn").read_bytes() == raw
        assert not list(store.quarantine_dir.iterdir())
        info = await client.call("turn/attach", {"turn_id": "torn", "after_seq": final["seq"] - 1})
        assert info["state"] == "terminal_unacked"
        assert info["last_seq"] == final["seq"]
        assert info["spool_gap"] is False
        assert not info.get("validation_pending")
        assert store.active_path("torn").read_bytes() == valid + b"\n"
        (quarantine,) = store.quarantine_dir.glob("torn.*.torn")
        assert quarantine.read_bytes() == tail
        replay = (await client.next_notification())["params"]
        assert replay["terminal_digest"] == _terminal_digest("torn", final)


@pytest.mark.asyncio
async def test_attach_racing_expiry_cannot_succeed_without_terminal_replay(runner, monkeypatch):
    store = runner.spool_store
    _, final = _legacy_turn(store, "expired", count=2, stdout_bytes=16 * 1024, ts=1)
    async with _connected(runner) as client:
        (turn,) = (await client.call("turn/list_active"))["turns"]
        assert turn["validation_pending"] is True
        params = {"turn_id": "expired", "after_seq": 1}
        async with _pause_scan(monkeypatch, store, "expired", 1) as entered:
            attach = asyncio.create_task(client.call_raw("turn/attach", params))
            await asyncio.wait_for(entered.wait(), timeout=5)
            stats = await asyncio.wait_for(runner._run_gc(), timeout=5)

        reply = await attach
        if "result" in reply:
            assert reply["result"]["last_seq"] == 2
            # The next response follows any replay notifications on this socket.
            await client.call("turn/list_active")
            frames = [event["params"] for event in client.notifications if event["method"] == "turn/frame"]
            assert len(frames) == 1, reply
            (replay,) = frames
            assert (replay["seq"], replay["stream"]) == (2, "terminal")
            assert replay["terminal_digest"] == _terminal_digest("expired", final)
            if stats["deleted_unacked_expired"] == 0:
                stats = await runner._run_gc()
        else:
            assert reply["error"]["code"] == ERR_UNKNOWN_TURN

        assert stats["deleted_unacked_expired"] == 1
        assert not store.active_path("expired").exists()
        assert (await client.call("turn/list_active"))["turns"] == []
        assert (await client.call_raw("turn/attach", params))["error"]["code"] == ERR_UNKNOWN_TURN


@pytest.mark.asyncio
async def test_cancelled_gc_cold_scan_leaves_turn_attachable_and_acknowledgeable(runner, monkeypatch):
    store = runner.spool_store
    raw, final = _legacy_turn(store, "expired", ts=1)
    async with _connected(runner) as client:
        (turn,) = (await client.call("turn/list_active"))["turns"]
        assert turn["validation_pending"] is True
        async with _pause_scan(monkeypatch, store, "expired", None) as entered:
            gc = asyncio.create_task(runner._run_gc())
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
            finally:
                gc.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await gc

        assert store.active_path("expired").read_bytes() == raw
        (turn,) = (await client.call("turn/list_active"))["turns"]
        assert turn["validation_pending"] is True
        info = await client.call("turn/attach", {"turn_id": "expired", "after_seq": final["seq"] - 1})
        replay = (await client.next_notification())["params"]
        assert replay["terminal_digest"] == info["terminal_digest"] == _terminal_digest("expired", final)
        assert (await client.call("turn/ack", {
            "turn_id": "expired", "through_seq": final["seq"], "terminal_digest": info["terminal_digest"],
        }))["released"]
        assert store.done_path("expired").read_bytes() == raw


@pytest.mark.asyncio
async def test_preempted_controller_cannot_archive_after_cold_ack_scan(runner, monkeypatch):
    store = runner.spool_store
    raw, final = _legacy_turn(store, "kept")
    async with _connected(runner) as old_client:
        (turn,) = (await old_client.call("turn/list_active"))["turns"]
        assert turn["validation_pending"] is True
        new_client = await _JsonRpcClient.connect(runner.socket_path)
        ack_params = {
            "turn_id": "kept", "through_seq": final["seq"], "terminal_digest": _terminal_digest("kept", final),
        }
        try:
            async with _pause_scan(monkeypatch, store, "kept", None) as entered:
                ack = asyncio.create_task(old_client.call_raw("turn/ack", ack_params))
                await asyncio.wait_for(entered.wait(), timeout=5)
                await new_client.call("hello", {"protocol_version": PROTOCOL_VERSION})

            assert (await ack)["error"]["code"] == ERR_STALE_CONTROLLER
            assert store.active_path("kept").read_bytes() == raw
            assert not store.done_path("kept").exists()
            assert (await new_client.call("turn/ack", ack_params))["released"]
            assert store.done_path("kept").read_bytes() == raw
        finally:
            await new_client.close()
