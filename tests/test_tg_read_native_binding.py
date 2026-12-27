"""Empty ACP results, synthetic native receipts and the real file/read ledgers."""

import asyncio
import sys
import threading
import uuid
from types import SimpleNamespace

import pytest

from app import acp_tg_delivery, db, tg_bridge, tg_read_poll as poll, tg_read_registry as reads
from app.acp_tools import ToolReducer
from tests.test_tg_read_delivery import EVENT, accept, files, world  # noqa: F401
from tests.test_tg_read_registry import DEST, deliver, ledger, log, safe  # noqa: F401

pytestmark = pytest.mark.asyncio
SINGLE = "mcp__orchestra__send_file"
BATCH = SINGLE + "s"


@pytest.fixture
def native(monkeypatch, world):
    main_thread = threading.get_ident()
    calls = []

    def lookup(c, dest, entry):
        calls.append((dest, entry, threading.get_ident() != main_thread, c.in_transaction))
        return reader.result(entry)

    reader = SimpleNamespace(lookup=lookup, calls=calls, result=lambda entry: EVENT)
    monkeypatch.setitem(sys.modules, "app.tg_read_native", reader)
    monkeypatch.setattr(reads, "_NATIVE_RETRIES", (0, 0, 0))
    return reader


def empty(name=SINGLE, *, step="", failed=False):
    # The provider sends no rawOutput or display blocks. Input is not a receipt.
    tid = "call_" + uuid.uuid4().hex
    events = ToolReducer().apply({
        "toolCallId": tid, "name": name, "status": "failed" if failed else "completed",
        "rawInput": {"path": "private-input", "event_id": str(uuid.uuid4())},
    })
    kind, body, meta = events[-1]
    assert kind == "tool_result" and body == ""
    return log(kind, body, tool_name=meta["tool_name"], tool_is_error=meta["is_error"],
               tool_use_id=f"acp:{uuid.uuid4()}:{uuid.uuid4().hex}:{step}{tid}",
               tool_raw_input=meta["raw_input"])


def bindings():
    with db._conn() as c:
        return {r[0]: tuple(r[1:]) for r in c.execute(
            "SELECT substr(source,6),log_id,ack_id,complete FROM tg_read_deliveries "
            "WHERE source GLOB 'file:*'")}


async def settle():
    await asyncio.gather(*tuple(reads._tasks))


async def test_acp_pump_handles_native_failure_without_blocking_stream(native, tmp_path, caplog):
    dest, lease = acp_tg_delivery.start(*DEST)
    await accept(tmp_path)
    ack = empty()

    def lookup(entry):
        if len(native.calls) == 1:
            raise OSError("private-conversation-path")
        return EVENT

    native.result = lookup
    try:
        assert await acp_tg_delivery.pump(*DEST, dest, lease, tg_bridge) == 1
        await settle()
        assert await acp_tg_delivery.pump(*DEST, dest, lease, tg_bridge) == 0
    finally:
        acp_tg_delivery.release(dest, lease)
    assert bindings() == {EVENT: (ack, ack, 0)}
    assert len(native.calls) == 2 and "private-conversation-path" not in caplog.text


async def test_live_delayed_native_receipt_before_primary_send(native, tmp_path, world):
    await accept(tmp_path, album=True)
    await files.run_chat_deliveries(-88)
    ack = empty(BATCH, step="2:")
    original = db.get_log(ack)
    native.result = lambda _: EVENT if len(native.calls) == 3 else None
    await asyncio.gather(*(reads.link_receipt(DEST, original) for _ in range(3)))
    await settle()
    assert len(native.calls) == 3
    for dest, entry, threaded, writing in native.calls:
        assert dest == DEST and threaded and not writing
        assert entry["id"] == ack and entry["tool_use_id"] == original["tool_use_id"]
        assert "private-input" not in repr(entry)
    assert db.get_log(ack) == original
    assert list(bindings().values()) == [(ack, ack, 0)] * 3 and safe() == 0
    await files.run_chat_deliveries(-77)
    assert list(bindings().values()) == [(ack, ack, 1)] * 3
    assert safe(ack - 1) == 0 and safe(ack) == 506
    callbacks = list(world.callbacks)
    await reads.link_receipt(DEST, original)
    await settle()
    assert len(native.calls) == 3 and world.callbacks == callbacks


async def test_startup_past_checkpoint_exact_reverse_order_both_directions(native, tmp_path, world):
    path = tmp_path / "same.txt"
    path.write_text("same")
    expected = {}
    for i in range(8):
        event = str(uuid.uuid4())
        send = files.accept_file_batch if i == 0 else files.accept_file_delivery
        kwargs = {"source_paths": [str(path)] * 2} if i == 0 else {"source_path": str(path)}
        _, status, _ = await send(
            event_id=event, source_session_id="s", source_name="agent", source_scope="/scope",
            orch_name="agent", caption="", as_document=True,
            targets=[dict(target_kind="primary", chat_id=-77, thread_id=9)], **kwargs)
        assert status == 202
        expected[event] = None
    await files.run_chat_deliveries(-77)
    for i, event in enumerate(reversed(expected)):
        expected[event] = empty(BATCH if i == 7 else SINGLE)
    events = {ack: event for event, ack in expected.items()}
    native.result = lambda entry: events[entry["id"]]
    root = next(iter(expected))
    expected[files._batch_child_id(root, 1)] = expected[root]
    answer = log("text", "later")
    await deliver(answer, 510)
    await reads.checkpoint(DEST, answer)
    target = poll.Target("agent", "/scope", DEST, answer)
    assert safe(answer) == 0
    with db._conn() as c:
        assert not poll._registered(c, target, 0)
    await reads.startup()
    await settle()
    assert bindings() == {event: (ack, ack, 1) for event, ack in expected.items()}
    assert safe(answer) == 510 and reads.read_state(-77, 9) == (0, 0.0)
    with db._conn() as c:
        assert poll._registered(c, target, 0)
        assert poll._prefix(c, target, 0, 509)[1] == 0
        assert poll._prefix(c, target, 0, 510)[1] == answer
    assert len(world.bot.sent) == 9
    await reads.startup()
    await settle()
    assert len(native.calls) == 8


@pytest.mark.parametrize("case", ["missing", "foreign", "topic", "archive", "profile", "child", "conflict",
                                  "unknown", "invalid_mid", "wrong_topic", "wrong_root",
                                  "wrong_tool", "failed", "non_acp", "other", "disabled"])
async def test_no_guess_or_partial_binding(native, tmp_path, monkeypatch, case):
    await accept(tmp_path, album=True)
    await files.run_chat_deliveries(-77)
    ack = empty({"wrong_tool": SINGLE, "other": "read_file"}.get(case, BATCH), failed=case == "failed")
    if case == "non_acp":
        ack = log("tool_result", "", tool_name=BATCH, tool_use_id="elsewhere", tool_is_error=False)
    if case == "disabled":
        monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_CMD")
    child = files._batch_child_id(EVENT, 1)

    def lookup(entry):
        # A concurrent commit while native evidence is being read.
        with db._conn() as c:
            if case == "archive":
                c.execute("UPDATE sessions SET status='archived'")
            elif case == "profile":
                c.execute("UPDATE sessions SET profile='other'")
            elif case == "topic":
                tg_bridge.config["topics"]["agent"] = 10
            elif case == "unknown":
                c.execute("UPDATE tg_file_delivery_targets SET state='UNKNOWN' WHERE event_id=?", (child,))
            elif case == "invalid_mid":
                c.execute("UPDATE tg_file_delivery_targets SET message_id=0 WHERE event_id=?", (child,))
            elif case == "wrong_topic":
                c.execute("UPDATE tg_file_delivery_targets SET thread_id=10 WHERE event_id=?", (child,))
            elif case == "foreign":
                c.execute("UPDATE tg_file_deliveries SET source_session_id='other' WHERE event_id=?", (child,))
            elif case == "conflict":
                c.execute("UPDATE tg_read_deliveries SET log_id=55,ack_id=55 WHERE source=?", ("file:" + child,))
        return {"missing": None, "child": child, "wrong_root": str(uuid.uuid4())}.get(case, EVENT)

    native.result = lookup
    await reads.link_receipt(DEST, db.get_log(ack))
    await settle()
    expected = {files._batch_child_id(EVENT, i): (0, 0, 1) for i in range(3)}
    if case == "conflict":
        expected[child] = (55, 55, 1)
    assert bindings() == expected and safe() == 0
    if case in {"failed", "non_acp", "other", "disabled"}:
        assert not native.calls


async def test_atomic_rollback_and_reattachment_recovery(native, tmp_path, caplog):
    await accept(tmp_path, album=True)
    ack = empty(BATCH)
    with db._conn() as c:
        c.execute("""CREATE TRIGGER reject_second BEFORE UPDATE OF ack_id ON tg_read_deliveries
                     WHEN (SELECT count(*) FROM tg_read_deliveries WHERE ack_id>0)>0
                     BEGIN SELECT RAISE(ABORT,'private-error'); END""")
    await reads.link_receipt(DEST, db.get_log(ack))
    await settle()
    assert list(bindings().values()) == [(0, 0, 0)] * 3
    assert "private-error" not in caplog.text
    with db._conn() as c:
        c.execute("DROP TRIGGER reject_second")
    await reads.checkpoint(DEST, ack, recover=True)
    await settle()
    assert list(bindings().values()) == [(ack, ack, 0)] * 3


async def test_late_text_receipt_wins_during_native_read(native, tmp_path):
    await accept(tmp_path)
    ack = empty()
    text = log("tool_result", f"File accepted; event_id={EVENT}; state=QUEUED.", tool_name=SINGLE)

    def during_lookup(entry):
        reads._link_receipt(DEST, text, "")
        return EVENT

    native.result = during_lookup
    await reads.link_receipt(DEST, db.get_log(ack))
    await settle()
    assert bindings() == {EVENT: (text, text, 0)}


async def test_live_result_before_outbox_and_native_write(native, tmp_path, monkeypatch):
    seen = asyncio.Event()
    accepted = threading.Event()
    lookup = reads._native_lookup

    def observe(dest, log_id):
        response = lookup(dest, log_id)
        loop.call_soon_threadsafe(seen.set)
        accepted.wait(timeout=2)
        return response

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(reads, "_native_lookup", observe)
    ack = empty()
    await reads.link_receipt(DEST, db.get_log(ack))
    await asyncio.wait_for(seen.wait(), 2)
    assert not native.calls and not bindings()
    await accept(tmp_path)
    accepted.set()
    await settle()
    assert bindings() == {EVENT: (ack, ack, 0)}


async def test_shutdown_cancels_wait_and_startup_obeys_window(native, tmp_path, monkeypatch):
    await accept(tmp_path)
    ack = empty()
    native.result = lambda _: None
    monkeypatch.setattr(reads, "_NATIVE_RETRIES", (0, 60))
    await reads.link_receipt(DEST, db.get_log(ack))
    await reads.drain_observers()
    assert not reads._native_pending and not reads._tasks
    assert bindings() == {EVENT: (0, 0, 0)}
    log("thinking", "later")
    native.calls.clear()
    native.result = lambda _: EVENT
    monkeypatch.setattr(reads, "_MAX_WINDOW", 1)
    await reads.startup()
    await settle()
    assert not native.calls
    monkeypatch.setattr(reads, "_MAX_WINDOW", 2)
    await reads.startup()
    await settle()
    assert bindings() == {EVENT: (ack, ack, 0)}


async def test_bind_session_resume_skips_write_lock_when_valid_binding_exists(tmp_path, monkeypatch):
    import sqlite3
    from app import native_requests

    db_path = tmp_path / "bindings.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(db, "SQLITE_BUSY_TIMEOUT_MS", 150)
    monkeypatch.setattr(native_requests, "_schema_initialized", set())

    home = tmp_path / "profile"
    home.mkdir()
    epoch = native_requests.profile_epoch(home)
    owner = SimpleNamespace(home=home, epoch=epoch)
    native_requests.bind_session(owner, "native-1", "app-1")

    conn_calls = []
    real_conn = db._conn

    def track_conn(*args, **kwargs):
        conn_calls.append((args, kwargs))
        return real_conn(*args, **kwargs)

    monkeypatch.setattr(db, "_conn", track_conn)

    locker = sqlite3.connect(str(db_path), timeout=0.1, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        native_requests.bind_session(owner, "native-1", "app-1", resume=True)
        assert conn_calls == []
    finally:
        locker.execute("ROLLBACK")
        locker.close()


async def test_bind_session_resume_rejects_mismatched_binding_and_unbound(tmp_path, monkeypatch):
    import sqlite3
    from app import native_requests

    db_path = tmp_path / "bindings.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(db, "SQLITE_BUSY_TIMEOUT_MS", 150)
    monkeypatch.setattr(native_requests, "_schema_initialized", set())

    home = tmp_path / "profile"
    home.mkdir()
    epoch = native_requests.profile_epoch(home)
    owner = SimpleNamespace(home=home, epoch=epoch)
    native_requests.bind_session(owner, "native-1", "app-1")

    # Under an exclusive lock, mismatched owner on resume must still be rejected.
    locker = sqlite3.connect(str(db_path), timeout=0.1, isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(ValueError, match="Stale or foreign"):
            native_requests.bind_session(owner, "native-1", "other-app", resume=True)
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    # require_unbound=True must still reject an existing binding even with resume=True.
    with pytest.raises(ValueError, match="Stale or foreign"):
        native_requests.bind_session(owner, "native-1", "app-1", resume=True, require_unbound=True)

    # Unbound resume must still fail closed.
    with pytest.raises(ValueError, match="Unbound ACP resume"):
        native_requests.bind_session(owner, "missing-native", "app-1", resume=True)


async def test_bind_session_retries_transient_write_lock_on_insert(tmp_path, monkeypatch):
    import sqlite3
    from app import native_requests

    db_path = tmp_path / "bindings.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(native_requests, "_schema_initialized", set())

    home = tmp_path / "profile"
    home.mkdir()
    epoch = native_requests.profile_epoch(home)
    owner = SimpleNamespace(home=home, epoch=epoch)

    real_conn = db._conn
    attempts = {"count": 0}
    rollbacks = {"count": 0}

    class FlakyConn:
        def __init__(self, inner):
            self._inner = inner
            self._in_tx = False

        @property
        def in_transaction(self):
            return self._in_tx or self._inner.in_transaction

        def execute(self, sql, *args, **kwargs):
            if sql == "BEGIN IMMEDIATE":
                attempts["count"] += 1
                if attempts["count"] <= 2:
                    self._in_tx = True
                    raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, *args, **kwargs)

        def rollback(self):
            rollbacks["count"] += 1
            self._in_tx = False
            if self._inner.in_transaction:
                self._inner.rollback()

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    monkeypatch.setattr(db, "_conn", lambda *a, **kw: FlakyConn(real_conn(*a, **kw)))
    monkeypatch.setattr(native_requests, "_BIND_WRITE_BACKOFF_S", 0.001, raising=False)

    native_requests.bind_session(owner, "native-retry", "app-retry")
    assert attempts["count"] == 3
    assert rollbacks["count"] == 2
    with real_conn() as c:
        row = c.execute(
            "SELECT owner_id, epoch FROM acp_session_bindings WHERE native_id=?",
            ("native-retry",),
        ).fetchone()
    assert tuple(row) == ("app-retry", epoch)


async def test_bind_session_does_not_retry_non_lock_operational_error(tmp_path, monkeypatch):
    import sqlite3
    from app import native_requests

    db_path = tmp_path / "bindings.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(native_requests, "_schema_initialized", set())

    home = tmp_path / "profile"
    home.mkdir()
    epoch = native_requests.profile_epoch(home)
    owner = SimpleNamespace(home=home, epoch=epoch)

    real_conn = db._conn
    attempts = {"count": 0}

    class BrokenConn:
        def __init__(self, inner):
            self._inner = inner

        @property
        def in_transaction(self):
            return self._inner.in_transaction

        def execute(self, sql, *args, **kwargs):
            if sql == "BEGIN IMMEDIATE":
                attempts["count"] += 1
                raise sqlite3.OperationalError("disk I/O error")
            return self._inner.execute(sql, *args, **kwargs)

        def rollback(self):
            if self._inner.in_transaction:
                self._inner.rollback()

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    monkeypatch.setattr(db, "_conn", lambda *a, **kw: BrokenConn(real_conn(*a, **kw)))
    monkeypatch.setattr(native_requests, "_BIND_WRITE_BACKOFF_S", 0.001, raising=False)

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        native_requests.bind_session(owner, "native-broken", "app-broken")
    assert attempts["count"] == 1
