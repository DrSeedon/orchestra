"""Recover a persisted primary-file barrier from a personal ACP conversation WAL."""

import uuid
from types import SimpleNamespace

import pytest

from app import db, mcp_stdio, native_requests, tg_read_poll as poll, tg_read_registry as reads
from tests.test_tg_read_native import _NATIVE, _insert, _log, _metadata, store  # noqa: F401
from tests.test_tg_read_native_binding import (
    DEST, bindings, deliver, files, ledger, log, safe, settle, world,  # noqa: F401
)

_TIMES = b"Created At: 2026-01-01T10:00:00+00:00\nCompleted At: 2026-01-01T10:00:01+00:00\n"


async def _submit(path, batch):
    send = files.accept_file_batch if batch else files.accept_file_delivery
    sources = {"source_paths": [str(path)] * 2} if batch else {"source_path": str(path)}
    receipt, status, _ = await send(
        event_id=str(uuid.uuid4()), source_session_id=DEST[0], source_name="agent",
        source_scope="/scope", orch_name="agent", caption="", as_document=True,
        targets=[dict(target_kind="primary", chat_id=DEST[1], thread_id=DEST[2])], **sources)
    assert status == 202 and receipt["delivery_state"] == "QUEUED"
    return receipt


def _inbox(target, watermark, *, registered, cursor):
    with db._conn() as c:
        assert target.bound(c)
        assert poll._registered(c, target, 0) is registered
    poll._apply([target], {str(DEST[2]): {"read_inbox_max_id": watermark, "top_message": 510}})
    with db._conn() as c:
        assert poll._cursor(c, target) == cursor


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_proof", ["valid", "missing", "malformed"])
async def test_startup_recovers_past_cursor_from_personal_wal(world, store, tmp_path, monkeypatch, batch_proof):
    monkeypatch.setenv("ORCHESTRA_TG_READ_POLL_CMD", "synthetic-disabled-helper")
    if batch_proof != "valid":
        monkeypatch.setattr(reads, "_NATIVE_RETRIES", (0,))
    _, native, path = store
    path.chmod(0o600)
    assert native.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    native.execute("PRAGMA wal_autocheckpoint=0")
    home = path.parents[3]
    owner = SimpleNamespace(home=home, epoch=native_requests.profile_epoch(home))
    native_requests.bind_session(owner, _NATIVE, DEST[0])
    with db._conn() as c:
        c.execute("""UPDATE sessions SET profile='personal', backend_type='antigravity',
                     model='antigravity/gemini-4-neon-medium', session_id=? WHERE id=?""",
                  (_NATIVE, DEST[0]))

    await reads.checkpoint(DEST, 0, recover=True)
    source = tmp_path / "same.txt"
    source.write_text("synthetic")
    receipts = [await _submit(source, batch=i == 0) for i in range(8)]
    await files.run_chat_deliveries(DEST[1])
    expected = {}
    # Physical delivery order is the reverse of the journal. Only exact call IDs
    # and accepted event IDs establish a correspondence.
    for i, receipt in enumerate(reversed(receipts)):
        batch = "files" in receipt
        tool = "send_files" if batch else "send_file"
        call = f"call_A{i:018d}".encode()
        entry = _log(call, tool=tool, step=f"{i}:" if i % 2 else "")
        ack = log("tool_result", "", tool_is_error=False, tool_name=entry["tool_name"],
                  tool_use_id=entry["tool_use_id"])
        proven = not batch or batch_proof == "valid"
        for item in receipt.get("files", [receipt]):
            expected[item["event_id"]] = (ack, ack, 1) if proven else (0, 0, 1)
        if batch and batch_proof == "missing":
            continue
        formatter = mcp_stdio._file_batch_receipt_text if batch else mcp_stdio._file_delivery_receipt_text
        result = _TIMES + formatter(receipt).encode()
        if batch and batch_proof == "malformed":
            result += b"\n"
        _insert(native, i, metadata=_metadata(call, b"mcp_orchestra_deadbeef_" + tool.encode()),
                result=result)

    answer = log("text", "Fresh confirmed answer")
    await deliver(answer, 510)
    await reads.checkpoint(DEST, answer)
    target = poll.Target("agent", "/scope", DEST, answer)
    with db._conn() as c:
        assert c.execute("SELECT through_id FROM tg_read_streams").fetchone()[0] == answer
        sent = c.execute("""SELECT event_id,message_id FROM tg_file_delivery_targets
                            WHERE target_kind='primary' AND state='SENT' AND chat_id=? AND thread_id=?
                            ORDER BY message_id""", DEST[1:]).fetchall()
    assert [row[1] for row in sent] == list(range(501, 510))
    assert bindings() == {row[0]: (0, 0, 1) for row in sent}
    assert safe(answer) == 0
    _inbox(target, 509, registered=False, cursor=0)

    assert path.with_name(path.name + "-wal").stat().st_size > 0
    await reads.startup()
    await settle()
    assert bindings() == expected
    assert len(world.bot.sent) == 9
    assert reads.read_state(*DEST[1:]) == (0, 0.0)
    if batch_proof != "valid":
        assert safe(answer) == 0
        _inbox(target, 510, registered=False, cursor=0)
        return
    assert safe(answer - 2) == 0  # The first physical messages belong to the last tool result.
    assert safe(answer - 1) == 509 and safe(answer) == 510
    _inbox(target, 509, registered=True, cursor=0)
    _inbox(target, 510, registered=True, cursor=answer)
