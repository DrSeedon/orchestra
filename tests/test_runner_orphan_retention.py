"""Orphan retention uses durable handoff evidence, independently of terminal ACK."""
import asyncio
import os
import time

import pytest

from app.runner.daemon import RunnerDaemon
from app.runner.protocol import sha256_hex
from app.runner.spool import SpoolStore

TTL = 72 * 3600
PROC = "codex-12345678-9ab-aaaaaaaaaaaa"
BOOT = f"boot-{PROC}"
NEXT = "codex-12345678-9ab-bbbbbbbbbbbb"
INSTANCE = "c" * 32


def test_ack_then_cap_drop_is_not_a_clean_prefix_on_restart(tmp_path):
    store = SpoolStore(tmp_path, max_turn_bytes=512)
    store.ensure_dirs()
    store.save_reservation("turn", "t", {"turn_id": "t"})
    frame = store.append("t", "stdout", b"result")
    assert store.ack_turn("t", 1, committed_sha256=frame["sha256"])["committed"]
    store.append("t", "stdout", b"x" * 1024)
    assert store.open_turn("t").spool_gap
    daemon = RunnerDaemon(state_dir=tmp_path)
    daemon.procs.reload_active_spools(archive_completed=True)
    assert store.active_path("t").exists()
    assert daemon.spool_store.open_turn("t").spool_gap
    assert not daemon.spool_store.ack_turn("t", 1, committed_sha256=frame["sha256"]).get("committed")


def legacy(store, size=32):
    store.ensure_dirs()
    now = time.time()
    owner = dict(instance_id=INSTANCE, proc_id=PROC)
    store.save_reservation("turn", BOOT, dict(
        owner, command_id=f"turn-start:{BOOT}", turn_id=BOOT, deadline_at=None,
        started_at=now - 50, stdin_sha256=sha256_hex(b""), write_state="none",
    ))
    store.append(BOOT, "stdout", b"x" * size)
    command = f"start-{NEXT}"
    digest = sha256_hex(b"payload")
    store.save_reservation("turn", NEXT, dict(
        owner, command_id=command, turn_id=NEXT, deadline_at=now + 100,
        started_at=time.time(), stdin_sha256=digest, write_state="written",
    ))
    store.save_reservation("proc", PROC, dict(
        owner, status="exited", pid=42, exit_code=0,
        commands={command: dict(status="written", bytes=7, sha256=digest, ts=time.time())},
    ))


@pytest.mark.asyncio
async def test_old_handshake_after_written_handoff_has_separate_ttl(tmp_path, monkeypatch):
    legacy(SpoolStore(tmp_path), 14000)
    daemon = RunnerDaemon(state_dir=tmp_path, max_spool_bytes=1)
    daemon.procs.reload_active_spools(archive_completed=True)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + TTL - 1)
    await daemon._run_gc()
    store = daemon.spool_store
    assert store.active_path(BOOT).exists()
    monkeypatch.setattr(time, "time", lambda: now + TTL + 1)
    stats = await daemon._run_gc()
    assert not store.active_path(BOOT).exists()
    assert stats["deleted_orphan_expired"] == 1
    assert stats["deleted_done"] == stats["deleted_unacked_expired"] == 0
    assert not store.done_path(BOOT).exists()
    assert "completion" not in store.load_reservation("turn", BOOT)
    assert not daemon.procs.list_active_turns()
    assert (await daemon._run_gc())["deleted_orphan_expired"] == 0


def test_gap_marker_must_persist_before_skipping_even_if_sync_fails(tmp_path, monkeypatch):
    from app.runner import spool

    store = SpoolStore(tmp_path, max_turn_bytes=512)
    store.ensure_dirs()
    store.save_reservation("turn", "t", {"turn_id": "t"})
    frame = store.append("t", "stdout", b"result")
    assert store.ack_turn("t", 1, committed_sha256=frame["sha256"])["committed"]

    def fail_sync(path):
        raise OSError("no space")

    with monkeypatch.context() as m:
        m.setattr(spool.os, "fsync", fail_sync)
        with pytest.raises(OSError):
            store.append("t", "stdout", b"x" * 1024)
    state = store.open_turn("t")
    assert state.spool_gap and state.last_seq == 1
    assert not store.retire_committed(state, store.load_reservation("turn", "t"))
    restarted = RunnerDaemon(state_dir=tmp_path)
    restarted.procs.reload_active_spools(archive_completed=True)
    state = restarted.spool_store.open_turn("t")
    assert state.spool_gap and state.last_seq == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "proc-running", "wrong-instance", "wrong-successor", "wrong-digest", "intent", "missing-command",
    "boot-completion", "boot-stdin", "missing-boot", "quarantine", "mixed", "gap", "torn",
    "hardlink", "symlink-reservation", "hardlink-reservation", "late-frame", "old-frame-new-exit",
    "live", "subscriber", "reader", "cap-changed", "renamed", "bad-record", "bool-start", "empty", "large-proc", "deadline", "bad-proc-status", "missing-instance",
])
async def test_bootstrap_retention_vetoes(tmp_path, monkeypatch, reason):
    import json
    from types import SimpleNamespace

    writer = SpoolStore(tmp_path)
    legacy(writer, 14000)
    boot = writer.load_reservation("turn", BOOT)
    successor = writer.load_reservation("turn", NEXT)
    proc = writer.load_reservation("proc", PROC)
    path = writer.active_path(BOOT)
    if reason == "proc-running":
        proc["status"] = "running"
    elif reason == "large-proc":
        proc["pad"] = "x" * 262144
    elif reason == "deadline":
        boot["deadline_at"] = time.time()
    elif reason == "bad-proc-status":
        proc["exit_code"] = False
    elif reason == "missing-instance":
        boot.pop("instance_id")
    elif reason == "wrong-instance":
        proc["instance_id"] = "0" * 32
    elif reason == "wrong-successor":
        successor["proc_id"] = PROC + "x"
    elif reason == "wrong-digest":
        successor["stdin_sha256"] = sha256_hex(b"")
    elif reason == "intent":
        successor["write_state"] = "intent"
    elif reason == "missing-command":
        proc["commands"] = {}
    elif reason == "boot-completion":
        boot["completion"] = {"seq": 1, "sha256": "0" * 64}
    elif reason == "boot-stdin":
        boot["stdin_sha256"] = successor["stdin_sha256"]
    elif reason == "quarantine":
        (writer.quarantine_dir / f"{BOOT}.1.torn").touch()
    elif reason == "late-frame":
        writer.append(BOOT, "stderr", b"late")
    elif reason == "old-frame-new-exit":
        proc["commands"][f"start-{NEXT}"]["ts"] += TTL
    elif reason == "mixed":
        writer.append(BOOT, "meta", b"unexpected")
        successor["started_at"] = proc["commands"][f"start-{NEXT}"]["ts"] = time.time()
    elif reason == "torn":
        with path.open("ab") as file:
            file.write(b'incomplete')
    elif reason == "hardlink":
        os.link(path, tmp_path / "other")
    elif reason in ("bad-record", "gap"):
        rec = json.loads(path.read_bytes())
        rec["seq" if reason == "gap" else "sha256"] = 3
        path.write_text(json.dumps(rec) + "\n" + json.dumps(rec) + "\n")
    elif reason == "bool-start":
        boot["started_at"] = True
    elif reason == "empty":
        path.write_bytes(b"")
    writer.save_reservation("turn", BOOT, boot)
    writer.save_reservation("turn", NEXT, successor)
    writer.save_reservation("proc", PROC, proc)
    if reason in ("symlink-reservation", "hardlink-reservation", "missing-boot"):
        reservation = writer.reservations_dir / f"turn-{BOOT}.json"
        target = tmp_path / "reserved"
        reservation.rename(target)
        if reason == "symlink-reservation":
            reservation.symlink_to(target)
        if reason == "hardlink-reservation":
            os.link(target, reservation)
    daemon = RunnerDaemon(state_dir=tmp_path, max_spool_bytes=1)
    daemon.procs.reload_active_spools(archive_completed=True)
    store = daemon.spool_store
    if reason == "reader":
        store._spools[BOOT].readers += 1
    if reason == "subscriber":
        daemon.procs.attach_turn(turn_id=BOOT, after_seq=0, generation=1, send_frame=lambda *_: None)
    if reason == "live":
        daemon.procs._procs[PROC] = SimpleNamespace(state="running", active_turn=daemon.procs._turns[BOOT])
    if reason == "cap-changed":
        store.max_turn_bytes = 2 ** 29
    if reason == "renamed":
        path.rename(tmp_path / "original")
        path.write_bytes((tmp_path / "original").read_bytes())
    original = path.read_bytes()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + TTL + 5)
    assert (await daemon._run_gc())["deleted_orphan_expired"] == 0
    assert path.read_bytes() == original and not store.done_path(BOOT).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["attach", "replace", "cancel", "reservation", "quarantine", "detach"])
async def test_activity_during_validation_blocks_expiry(tmp_path, monkeypatch, action):
    import threading

    writer = SpoolStore(tmp_path)
    legacy(writer, 10000)
    daemon = RunnerDaemon(state_dir=tmp_path)
    daemon.procs.reload_active_spools(archive_completed=True)
    store = daemon.spool_store
    started, release = threading.Event(), threading.Event()
    real = store.scan

    def scan(st, after_seq=None):
        value = real(st, after_seq)
        started.set()
        assert release.wait(5)
        return value

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + TTL + 5)
    monkeypatch.setattr(store, "scan", scan)
    task = asyncio.create_task(daemon._run_gc())
    path = store.active_path(BOOT)
    try:
        assert await asyncio.to_thread(started.wait, 3)
        if action in ("attach", "detach"):
            daemon.procs.attach_turn(turn_id=BOOT, after_seq=0, generation=1, send_frame=lambda *_: None,
                                     records=store.read_after(BOOT, 0) if not store._spools[BOOT].validation_pending else [])
            if action == "detach":
                daemon.procs.detach_controller(1)
        if action == "cancel":
            task.cancel()
        if action == "replace":
            path.rename(tmp_path / "original")
            path.write_bytes(b"keep")
        if action == "reservation":
            writer.save_reservation("turn", NEXT, {})
        if action == "quarantine":
            (writer.quarantine_dir / f"{BOOT}.proof.torn").touch()
    finally:
        release.set()
    if action == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task)["deleted_orphan_expired"] == 0
    assert path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["stderr", "meta", "stdout"])
async def test_stale_user_completion_never_expires_on_its_own(tmp_path, monkeypatch, stream):
    store = SpoolStore(tmp_path)
    legacy(store)
    frame = store.append(NEXT, "stdout", b"result")
    assert store.ack_turn(NEXT, 1, committed_sha256=frame["sha256"])["committed"]
    store.append(NEXT, stream, b"extra")
    daemon = RunnerDaemon(state_dir=tmp_path, max_spool_bytes=1)
    daemon.procs.reload_active_spools(archive_completed=True)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + TTL * 2)
    await daemon._run_gc()
    assert daemon.spool_store.read_after(NEXT, 1)[0]["seq"] == 2
    assert store.active_path(NEXT).exists()


@pytest.mark.parametrize("retry_drop", [True, False])
def test_gap_marker_creation_error_retries_before_next_drop_or_terminal(tmp_path, monkeypatch, retry_drop):
    from app.runner.protocol import ERR_SPOOL_GAP, RpcError

    store = SpoolStore(tmp_path, max_turn_bytes=512)
    store.ensure_dirs()
    store.save_reservation("turn", "t", {"turn_id": "t"})
    frame = store.append("t", "stdout", b"result")
    real_open = os.open

    def unavailable(name, *args, **kwargs):
        if str(name).endswith(".cap.torn"):
            raise OSError("no space")
        return real_open(name, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", unavailable)
        with pytest.raises(OSError):
            store.append("t", "stderr", b"x" * 512)
    st = store.open_turn("t")
    assert st.spool_gap and st.last_seq == 1
    assert not store.ack_turn("t", 1, committed_sha256=frame["sha256"]).get("committed")
    if retry_drop:
        assert store.append("t", "stderr", b"x" * 512)["seq"] == 2
    store.append("t", "terminal", b'{"exit_code":0}')
    assert (store.quarantine_dir / "t.cap.torn").is_file()
    restarted = SpoolStore(tmp_path)
    st = restarted.recover_turn("t")
    with pytest.raises(RpcError) as error:
        restarted.ack_turn("t", st.last_seq, st.terminal_digest)
    assert error.value.code == ERR_SPOOL_GAP
    assert restarted.run_gc(now=time.time() + 2 * TTL)["deleted_unacked_expired"] == 0
    assert store.active_path("t").exists()


@pytest.mark.asyncio
async def test_batch_is_bounded_and_moves_past_ambiguous_bootstraps(tmp_path, monkeypatch):
    writer = SpoolStore(tmp_path)
    writer.ensure_dirs()
    for i in range(16):
        writer.append(f"boot-unknown-{i}", "stdout", b"no reservation")
    legacy(writer)
    daemon = RunnerDaemon(state_dir=tmp_path)
    daemon.procs.reload_active_spools(archive_completed=True)
    store = daemon.spool_store
    original = store.scan
    checked = []

    def scan(st):
        checked.append(st.turn_id)
        return original(st)

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + TTL + 5)
    monkeypatch.setattr(store, "scan", scan)
    first, second = await asyncio.gather(daemon._run_gc(), daemon._run_gc())
    assert first["deleted_orphan_expired"] + second["deleted_orphan_expired"] == 1
    assert not store.active_path(BOOT).exists()
    assert len(checked) <= 32 and checked.count(BOOT) == 1


@pytest.mark.asyncio
async def test_real_handoff_with_synthetic_child_and_replay_interest(tmp_path, monkeypatch):
    import sys

    from app.runner.protocol import b64_encode

    proc = PROC.replace("codex", "grok")
    boot = f"boot-{proc}"
    user = NEXT.replace("codex", "grok")
    daemon = RunnerDaemon(state_dir=tmp_path, cgroup_root=tmp_path / "absent")
    store = daemon.spool_store
    store.ensure_dirs()
    manager = daemon.procs
    try:
        await manager.spawn(proc_id=proc, cmd=[sys.executable, "-uc", "import sys; print('hello'); sys.stdin.readline(); sys.stdin.readline()"])
        await manager.start_turn(turn_id=boot, proc_id=proc)
        got = asyncio.Event()
        _, frames = manager.attach_turn(turn_id=boot, after_seq=0, generation=1, send_frame=lambda *_: got.set())
        if not frames:
            await asyncio.wait_for(got.wait(), 3)
        await manager.start_turn(turn_id=user, proc_id=proc, command_id=f"start-{user}",
                                 stdin_frame_b64=b64_encode(b"payload\n"), deadline_at=time.time() + 30)
        manager.attach_turn(turn_id=user, after_seq=0, generation=1, send_frame=lambda *_: None)
        await manager.write_stdin(proc_id=proc, command_id="finish", data_b64=b64_encode(b"finish\n"))
        await asyncio.wait_for(manager._procs[proc].wait_task, 3)
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 75 * 3600)
        stats = await daemon._run_gc()
        assert stats["deleted_unacked_expired"] == 1
        assert not stats["deleted_orphan_expired"]
        assert store.active_path(boot).is_file() and not store.active_path(user).exists()
        manager.detach_controller(1)
        assert not (await daemon._run_gc())["deleted_orphan_expired"]
        monkeypatch.setattr(time, "time", lambda: now + 150 * 3600)
        assert (await daemon._run_gc())["deleted_orphan_expired"] == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_shutdown_after_detach_reaps_even_with_cancelled_wait_task(tmp_path):
    import sys

    daemon = RunnerDaemon(state_dir=tmp_path, cgroup_root=tmp_path / "absent")
    daemon.spool_store.ensure_dirs()
    manager = daemon.procs
    await manager.spawn(proc_id=PROC, cmd=[sys.executable, "-c", "import sys; sys.stdin.readline()"])
    child = manager._procs[PROC]
    try:
        await manager.shutdown(kill_children=False)
        await asyncio.gather(child.wait_task, return_exceptions=True)
        assert child.wait_task.cancelled()
        await manager.shutdown(kill_children=True)
        assert child.process.returncode is not None
    finally:
        if child.process.returncode is None:
            child.process.kill()
        await child.process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["prior", "reader", "writer", "same", "unknown", "changed", "wrong-hash", "tail"])
async def test_deferred_receipt_after_replay_releases_only_proven_prior_subscriber(tmp_path, case):
    from types import SimpleNamespace

    daemon = RunnerDaemon(state_dir=tmp_path)
    writer = SpoolStore(tmp_path)
    writer.ensure_dirs()
    writer.append(NEXT, "stdout", b"a" * 10000)
    final = writer.append(NEXT, "stdout", b"completed")
    reservation = dict(turn_id=NEXT, proc_id=PROC, command_id=f"start-{NEXT}",
                       completion=dict(seq=2, sha256=final["sha256"]))
    if case != "unknown":
        reservation["instance_id"] = daemon.instance_id if case == "same" else INSTANCE
    writer.save_reservation("turn", NEXT, reservation)
    raw = writer.active_path(NEXT).read_bytes()
    store = daemon.spool_store
    store.receipt_budget = 0
    daemon.procs.reload_active_spools(archive_completed=True)
    turn = daemon.procs._turns[NEXT]
    assert NEXT in store.deferred and turn.spool.validation_pending

    def replay():
        return daemon.procs.attach_turn(turn_id=NEXT, after_seq=1, generation=2, send_frame=lambda *_: None)

    assert replay()[1] == [final]
    subscriber = turn.subscriber
    assert subscriber and not turn.spool.validation_pending
    if case == "reader":
        turn.spool.readers += 1
    elif case == "writer":
        daemon.procs._procs[PROC] = SimpleNamespace(state="running", active_turn=turn)
    elif case == "changed":
        writer.save_reservation("turn", NEXT, dict(reservation, instance_id="other"))
    elif case == "wrong-hash":
        writer.save_reservation("turn", NEXT, dict(reservation, completion=dict(seq=2, sha256="0" * 64)))
    elif case == "tail":
        writer.append(NEXT, "stderr", b"late")

    await daemon._run_gc()
    if case != "prior":
        assert turn.subscriber is subscriber and turn.state == "active"
        assert store.active_path(NEXT).exists() and not store.done_path(NEXT).exists()
        if case != "reader":
            return
        turn.spool.readers -= 1
        await daemon._run_gc()
    assert turn.subscriber is None and turn.state == "done"
    assert NEXT not in store.deferred and not store.active_path(NEXT).exists()
    assert store.done_path(NEXT).read_bytes() == raw
    assert replay()[1] == [final] and turn.subscriber is None
