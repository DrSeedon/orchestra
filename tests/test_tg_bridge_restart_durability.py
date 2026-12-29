"""Offline restarts using the real SQLite inbox, read ledger and chat dispatcher."""
import asyncio
import inspect
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from app import db, restart_inbox, tg_bridge as tg, tg_read_registry as reads
from app.tg_bridge import stop_bridge as stop

pytestmark = pytest.mark.asyncio
DEST = ("s", -100123, 42)


@pytest_asyncio.fixture(autouse=True)
async def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "bridge.sqlite")
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", "offline")
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_TOPICS", raising=False)
    monkeypatch.delenv("ORCHESTRA_TG_READ_POLL_CMD", raising=False)
    monkeypatch.setattr(reads, "changed", Mock())
    monkeypatch.setattr(tg, "config", {"group_id": DEST[1], "topics": {"agent": DEST[2]}})
    monkeypatch.setattr(tg, "_manager", None)
    monkeypatch.setattr(tg, "_buffers", {})
    monkeypatch.setattr(tg, "_media_groups", {})
    monkeypatch.setattr(tg, "MEDIA_GROUP_COALESCE_SEC", 60)
    monkeypatch.setattr(tg, "bot", AsyncMock())
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0)
    monkeypatch.setattr(tg, "_TG_RETRY_AFTER_MARGIN", 0)
    monkeypatch.setattr(tg, "_TG_NETWORK_RETRY_DELAY", 0)
    monkeypatch.setattr(tg, "_schedule_topic_status", Mock())
    monkeypatch.setattr(tg, "_any_running_in_scope", lambda scope: False)
    monkeypatch.setattr(tg, "_update_progress", AsyncMock())
    monkeypatch.setattr("app.message_deliveries.ensure_target_runner", Mock())
    db.init_db()
    with db._conn() as c:
        c.execute("""INSERT INTO sessions(id,name,scope,cwd,model,created_at)
                     VALUES ('s','agent',?,?,'offline','2026-09-08')""", (str(tmp_path), str(tmp_path)))
    try:
        yield tg.bot
    finally:
        tasks = [g.timer_task for g in tg._media_groups.values()]
        tasks.extend(b.debounce_task for b in tg._buffers.values())
        for task in filter(None, tasks):
            task.cancel()
        await asyncio.gather(*filter(None, tasks), return_exceptions=True)
        await tg._reset_tg_delivery_state()


def message(mid, topic=42, **fields):
    return SimpleNamespace(chat=SimpleNamespace(id=DEST[1]), message_thread_id=topic,
                           from_user=None, message_id=mid, update_id=mid + 100, **fields)


async def test_stop_parks_debounce_by_topic_and_transfers_once():
    for mid, topic in [(7, 42), (8, 43), (9, 42)]:
        await tg._send_to_agent(message(mid, topic), SimpleNamespace(id="s"), f"body {mid}")
    await stop()
    await stop()
    rows = restart_inbox.pending()
    assert [(r["session_id"], r["chat_id"], r["thread_id"]) for r in rows] == [DEST, ("s", -100123, 43)]
    for mid, index in [(7, 0), (8, 1), (9, 0)]:
        body = rows[index]["body"]
        assert body.count(f"body {mid}") == 1
        assert f"message_id={mid}" in body and f"update_id={100 + mid}" in body
    assert await restart_inbox.deliver_pending(None) == 2
    assert await restart_inbox.deliver_pending(None) == 0
    with db._conn() as c:
        delivered = c.execute("SELECT message FROM message_deliveries").fetchall()
    assert sorted(r[0] for r in delivered) == sorted(r["body"] for r in rows)


async def test_failed_snapshot_is_atomic_and_retryable():
    for topic in (42, 43):
        await tg._send_to_agent(message(topic, topic), SimpleNamespace(id="s"), "keep")
    with db._conn() as c:
        c.execute("""CREATE TRIGGER reject_second BEFORE INSERT ON restart_inbox
                     WHEN NEW.thread_id=43 BEGIN SELECT RAISE(ABORT, 'busy'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="busy"):
        await stop()
    assert not restart_inbox.pending()
    with db._conn() as c:
        c.execute("DROP TRIGGER reject_second")
    await stop()
    assert [row["thread_id"] for row in restart_inbox.pending()] == [42, 43]


async def report_after_start(monkeypatch, bridge):
    # The ordinary inbox drain can run before the bot is initialized.
    assert await restart_inbox.deliver_pending(None) == 0
    monkeypatch.setattr(tg, "bot", bridge)
    bridge.send_message.return_value = receipt(91)
    await tg._report_pending_media()
    await tg._report_pending_media()
    bridge.send_message.assert_awaited_once()
    call = bridge.send_message.await_args
    assert (call.args[0], call.kwargs["message_thread_id"]) == DEST[1:]
    assert "⚠" in call.args[1] and "file_id" not in call.args[1]
    assert not restart_inbox.pending()
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM restart_inbox WHERE failed_at IS NOT NULL "
                         "AND delivered_at IS NULL").fetchone()[0] == 1
        assert c.execute("SELECT content FROM logs WHERE type='system'").fetchone()[0] == call.args[1]
    return call.args[1]


async def test_stop_reports_single_interrupted_download(bridge, monkeypatch):
    ready, started = asyncio.Event(), asyncio.Event()

    async def download():
        started.set()
        await ready.wait()
        return "late.jpg"

    msg = message(17, caption="check", photo=[SimpleNamespace(file_id="photo-id")])
    task = asyncio.create_task(tg._handle_coalesced_media(msg, SimpleNamespace(id="s"), download, str))
    try:
        await started.wait()
        await stop()
    finally:
        ready.set()
        await task
    await stop()
    notice = await report_after_start(monkeypatch, bridge)
    assert "17" in notice and "photo-id" not in notice
    with db._conn() as c:
        assert c.execute("SELECT count(*) FROM message_deliveries").fetchone()[0] == 0


async def test_stop_parks_ready_album_and_reports_unresolved_items(bridge, monkeypatch):
    session = SimpleNamespace(id="s")
    token = await tg._register_media(message(12, voice=SimpleNamespace(file_id="voice-id")), session)
    ready = asyncio.Event()
    started = asyncio.Event()

    async def download():
        started.set()
        await ready.wait()
        return "late.jpg"

    def album(mid):
        return message(mid, media_group_id="set", caption=f"caption {mid}",
                       photo=[SimpleNamespace(file_id=f"image-{mid}")])

    await tg._handle_coalesced_media(album(13), session, AsyncMock(return_value="last.jpg"), str)
    await tg._handle_coalesced_media(album(11), session, AsyncMock(return_value="saved.jpg"), str)
    pending = asyncio.create_task(tg._handle_coalesced_media(album(10), session, download, str))
    try:
        await started.wait()
        await stop()
    finally:
        ready.set()
        await pending
    await tg._resolve_media(token, "late voice")
    assert not tg._buffers and not tg._media_groups
    assert await restart_inbox.deliver_pending(None) == 1
    with db._conn() as c:
        row, = c.execute("SELECT message FROM message_deliveries").fetchall()
    body = row["message"]
    for field in ("saved.jpg", "last.jpg", "caption 11", "caption 13",
                  "message_id=11", "message_id=13", "media_group_id=set"):
        assert field in body
    assert body.index("caption 11") < body.index("caption 13")
    assert all(field not in body for field in ("voice-id", "image-10", "file_id", "late voice"))
    notice = await report_after_start(monkeypatch, bridge)
    assert "10" in notice and "12" in notice


def log(kind, text):
    return db.add_log("s", datetime.now(timezone.utc), kind, text)


def receipt(mid):
    return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=DEST[1]), message_thread_id=42)


def through():
    with db._conn() as c:
        return c.execute("SELECT through_id FROM tg_read_streams WHERE session_id=? AND chat_id=? "
                         "AND topic_id=?", DEST).fetchone()[0]


async def stream(monkeypatch, *live, polls=5):
    """Advance the real stream by a fixed number of polls without wall-clock sleeps."""
    checkpoint, sleep = reads.checkpoint, asyncio.sleep
    checkpoints = []
    task = asyncio.current_task()

    async def attach(dest, last_id, *, recover=False):
        await checkpoint(dest, last_id, recover=recover)
        if recover:
            for row in live:
                log(*row)

    async def tick(delay):
        if asyncio.current_task() is task and delay in (2, 5):
            checkpoints.append(through())
            if len(checkpoints) >= polls:
                raise asyncio.CancelledError
        await sleep(0)

    with monkeypatch.context() as patch:
        patch.setattr(reads, "checkpoint", attach)
        patch.setattr(asyncio, "sleep", tick)
        with pytest.raises(asyncio.CancelledError):
            await tg.stream_logs("agent", 42)
    return checkpoints


async def test_cursor_uses_explicit_tail_and_does_not_rewind(bridge, monkeypatch):
    assert not hasattr(db, "_REAL_GET_LOGS")
    assert "_REAL_GET_LOGS" not in inspect.getsource(tg.stream_logs)
    await reads.checkpoint(DEST, 0, recover=True)
    old = log("text", "history")
    tail = Mock(wraps=db.get_last_log_id)
    monkeypatch.setattr(db, "get_last_log_id", tail)
    bridge.send_message.return_value = receipt(5)
    await stream(monkeypatch, ("text", "live"))
    tail.assert_called_once()
    bridge.send_message.assert_awaited_once()
    assert bridge.send_message.await_args.args[1] == "💬\nlive"
    assert through() > old


async def test_flood_retries_are_not_stacked(bridge, monkeypatch):
    flood = TelegramRetryAfter(method=SendMessage(chat_id=DEST[1], text="x"),
                               message="retry", retry_after=0)
    bridge.send_message.side_effect = [flood, flood, flood, receipt(123)]
    await stream(monkeypatch, ("text", "answer"))
    assert bridge.send_message.await_count == 3
    with db._conn() as c:
        assert tuple(c.execute("SELECT complete,attempt_state FROM tg_read_deliveries").fetchone()) == (0, "unsent")


@pytest.mark.parametrize("overload", [False, True])
async def test_ambiguous_partial_response_is_not_replayed(bridge, monkeypatch, overload):
    if overload:
        # A mirror admission rollback must not repeat either primary call.
        monkeypatch.setattr(tg, "_mirror_send", AsyncMock(side_effect=[
            True, tg._TgDeliveryOverloaded("mirror"), True, True,
        ]))
    monkeypatch.setattr(tg, "_formatted_chunks", lambda *a, **k: [("one", []), ("two", [])])
    bridge.send_message.side_effect = [receipt(10), TimeoutError(), receipt(11)]
    await stream(monkeypatch, ("text", "split"))
    await stream(monkeypatch)
    assert [a.args[1] for a in bridge.send_message.await_args_list] == ["one", "two"]
    with db._conn() as c:
        assert tuple(c.execute("SELECT complete,attempt_state FROM tg_read_deliveries").fetchone()) == (0, "failed")
        assert [r[0] for r in c.execute("SELECT message_id FROM tg_read_parts")] == [10]


async def test_flood_retry_skips_confirmed_nested_split(bridge, monkeypatch):
    flood = TelegramRetryAfter(method=SendMessage(chat_id=DEST[1], text="x"),
                               message="retry", retry_after=0)
    monkeypatch.setattr(tg, "_formatted_chunks", lambda *a, **k: [("a" * 4100, [])])
    bridge.send_message.side_effect = [receipt(10), flood, receipt(11)]
    await stream(monkeypatch, ("text", "split"))
    assert [len(a.args[1]) for a in bridge.send_message.await_args_list] == [4096, 4, 4]


async def test_ambiguous_part_cannot_be_downgraded_to_safe_rejection():
    delivery = reads.Delivery(DEST, log("text", "mixed"))
    await delivery.begin()
    await delivery.rejected()
    await delivery.rejected(ambiguous=True)
    await delivery.rejected()
    await delivery.finish()
    with db._conn() as c:
        assert tuple(c.execute("SELECT complete,attempt_state FROM tg_read_deliveries").fetchone()) == (0, "failed")


async def test_coalesced_media_and_shutdown_skip_missing_session_id(monkeypatch):
    monkeypatch.setattr(tg, "_single_downloads", {})
    send = AsyncMock()
    monkeypatch.setattr(tg, "_send_to_agent", send)
    stub = SimpleNamespace(name="agent", scope="/scope", model="hub-gemini-4-neon")

    # Normal single-media delivery works when session lacks `.id`.
    await tg._handle_coalesced_media(
        message(21, caption="hi"),
        stub,
        AsyncMock(return_value="voice.ogg"),
        lambda p: f"[audio: {p}]",
    )
    send.assert_awaited_once()
    assert "[audio: voice.ogg]\nhi" in send.await_args.args[2]
    assert not tg._single_downloads

    # Shutdown parking skips empty session_id for single and album media without AttributeError.
    send.reset_mock()
    ready, started = asyncio.Event(), asyncio.Event()
    album_ready, album_started = asyncio.Event(), asyncio.Event()

    async def single_download():
        started.set()
        await ready.wait()
        return "single-late.ogg"

    async def album_download():
        album_started.set()
        await album_ready.wait()
        return "album-late.jpg"

    single_task = asyncio.create_task(tg._handle_coalesced_media(message(22), stub, single_download, str))
    await tg._handle_coalesced_media(
        message(23, media_group_id="no-id", caption="ready"),
        stub,
        AsyncMock(return_value="ready.jpg"),
        str,
    )
    album_task = asyncio.create_task(
        tg._handle_coalesced_media(
            message(24, media_group_id="no-id"),
            stub,
            album_download,
            str,
        )
    )
    try:
        await asyncio.gather(started.wait(), album_started.wait())
        await stop()
    finally:
        ready.set()
        album_ready.set()
        await asyncio.gather(single_task, album_task)

    assert not restart_inbox.pending()
    assert not tg._single_downloads and not tg._media_groups
    send.assert_not_awaited()
