"""Synthetic journal, real queue/formatter, fake provider. No Telegram credentials."""
import asyncio
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage

from app import acp_tg_delivery as acp, db, tg_bridge as bridge
from app import tg_file_deliveries as files, tg_read_registry as reads
from tests.test_tg_read_registry import DEST, deliver, ledger, log, safe


class Bot:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.reject = False
        self.fail_once = False
        self.fail_doc = False

    def receipt(self, chat_id, topic, body):
        self.sent.append((chat_id, topic, body))
        return SimpleNamespace(message_id=500 + len(self.sent), chat=SimpleNamespace(id=chat_id),
                               message_thread_id=topic)

    async def send_message(self, chat_id, text, message_thread_id, **kwargs):
        if self.reject and kwargs.get("entities"):
            self.reject = False
            raise TelegramBadRequest(method=SendMessage(chat_id=chat_id, text=text), message="entities")
        if self.fail_once and len(self.sent) == 1:
            self.fail_once = False
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text=text), message="retry")
        return self.receipt(chat_id, message_thread_id, text)

    async def send_document(self, chat_id, document, message_thread_id, **kwargs):
        if self.fail_doc:
            raise TimeoutError("synthetic delivery ambiguity")
        return self.receipt(chat_id, message_thread_id, document.filename)

    async def edit_message_text(self, text, *, chat_id, message_id, **kwargs):
        self.edits.append(message_id)
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def send_media_group(self, chat_id, media, message_thread_id):
        return [self.receipt(chat_id, message_thread_id, str(i)) for i, _ in enumerate(media)]


@pytest_asyncio.fixture
async def world(ledger, monkeypatch, tmp_path):
    bot = Bot()
    monkeypatch.setattr(bridge, "bot", bot)
    monkeypatch.setattr(bridge, "_TG_GROUP_INTERVAL", 0)
    monkeypatch.setattr(bridge, "_TG_NETWORK_RETRY_DELAY", 0)
    monkeypatch.setattr(bridge, "_schedule_topic_status", lambda *args: None)
    monkeypatch.setattr(bridge, "_any_running_in_scope", lambda scope: False)
    monkeypatch.setattr(bridge, "TG_USER_MENTION", "@synthetic")
    monkeypatch.setattr(files, "SPOOL_ROOT", tmp_path / "outbox")
    monkeypatch.setattr(files, "ensure_chat_runner", lambda chat: None)
    callbacks = []

    def changed(*dest):
        callbacks.append((dest, asyncio.get_running_loop(), safe()))

    monkeypatch.setitem(sys.modules, "app.tg_read_sync", SimpleNamespace(delivery_changed=changed))
    yield SimpleNamespace(bot=bot, callbacks=callbacks)
    await bridge._reset_tg_delivery_state()
    await asyncio.gather(*reads._tasks)


async def stream(monkeypatch):
    logs = db.get_logs("s")
    batches = iter(([], logs))

    def get_logs(*args, **kwargs):
        try:
            return next(batches)
        except StopIteration:
            raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(db, "get_logs", get_logs)
        with pytest.raises(asyncio.CancelledError):
            await bridge.stream_logs("agent", 9)
    await asyncio.gather(*reads._tasks)


def parts():
    with db._conn() as c:
        return [tuple(r) for r in c.execute(
            "SELECT message_id,kind FROM tg_read_parts ORDER BY message_id")]


@pytest.mark.asyncio
async def test_inline_document_and_entity_fallback(world, monkeypatch):
    world.bot.reject = True
    monkeypatch.setattr(bridge, "TG_MAX_INLINE_CHUNKS", 2)
    first = log("text", "**strong** " + "x" * 5000)
    second = log("text", "z" * 13000)
    await stream(monkeypatch)
    assert not world.bot.reject
    assert parts() == [(501, "text"), (502, "text"), (503, "teaser"), (504, "document")]
    assert world.bot.sent[-1][2].endswith(".md")
    assert safe(first) == 502 and safe(second) == 504
    assert {row[2] for row in world.callbacks} == {0, 502, 504}
    assert all(row[:2] == (DEST, asyncio.get_running_loop()) for row in world.callbacks)


@pytest.mark.asyncio
async def test_nested_split_preserves_partial_attempt_and_retry(world):
    world.bot.fail_once = True
    delivery = reads.Delivery(DEST, 41)
    await bridge._primary_send(delivery, "text", bridge._tg_send_safe,
                               -77, "x" * 8500, 9, important=True)
    assert safe() == 0
    await delivery.finish()
    assert [r[0] for r in parts()] == [501, 502, 503, 504]
    assert safe() == 504


@pytest.mark.asyncio
async def test_failed_markdown_document_blocks_later_text(world, monkeypatch):
    world.bot.fail_doc = True
    monkeypatch.setattr(bridge, "TG_MAX_INLINE_CHUNKS", 1)
    log("text", "z" * 6000)
    log("text", "later")
    await stream(monkeypatch)
    assert parts() == [(501, "teaser"), (502, "text")]
    assert safe() == 0


@pytest.mark.asyncio
async def test_terminal_notice_links_answer_without_status_ack(world, monkeypatch):
    call = log("tool", 'mcp__orchestra__notify_user: {"reason":"check"}', tool_use_id="c")
    answer = log("text", "ready")
    end = log("status", "turn ended")
    later = log("text", "another answer")
    await stream(monkeypatch)
    assert safe(call) == 0
    entries = dict((kind, mid) for mid, kind in parts())
    assert entries["anchor"] < entries["notify"] < safe(later)
    assert safe(answer) == safe(end) == entries["notify"]
    assert "@synthetic" in world.bot.sent[entries["notify"] - 501][2]
    with db._conn() as c:
        assert tuple(c.execute("SELECT log_id,ack_id,attention_id FROM tg_read_deliveries "
                               "WHERE log_id=?", (end,)).fetchone()) == (end, answer, call)


@pytest.mark.asyncio
async def test_progress_edits_and_delayed_cosmetics_do_not_create_intent(world):
    turn = bridge._TurnState(read_dest=DEST, through_id=1)
    turn.add(1, "one")
    await bridge._update_progress(turn, 9, "agent", force=True)
    await asyncio.gather(*reads._tasks)
    turn.add(2, "two")
    turn.through_id = 2
    await bridge._update_progress(turn, 9, "agent", force=True)
    await asyncio.gather(*reads._tasks)
    assert world.bot.edits == [501]
    assert safe() == 0
    assert not world.callbacks
    with db._conn() as c:
        assert [tuple(row) for row in c.execute(
            "SELECT first_log_id,through_id,message_id FROM tg_read_progress")] == [(1, 2, 501)]
    await deliver(3, 505)
    assert safe() == 505


@pytest.mark.asyncio
async def test_delayed_future_plus_plain_fallback(world):
    world.bot.reject = True
    delivery = reads.Delivery(DEST, 41)
    result = await bridge._primary_send(delivery, "text", bridge._tg_send_safe, -77, "a", 9,
                                        entities=[object()], important=False)
    assert isinstance(result, asyncio.Future)
    await delivery.finish()
    assert safe() == 0
    await asyncio.gather(*reads._tasks)
    assert safe() == 501
    assert world.callbacks[-1][2] == 501


@pytest.mark.asyncio
async def test_disabled_and_observation_errors_never_stop_delivery(world, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_CMD")
    log("text", "no tracking")
    await stream(monkeypatch)
    assert not parts() and not world.callbacks
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", "synthetic-disabled-helper")
    monkeypatch.setattr(reads, "_start_log", lambda *args: 1 / 0)
    await stream(monkeypatch)
    assert len(world.bot.sent) == 2 and not parts()


@pytest.mark.asyncio
async def test_acp_restart_uses_existing_accepted_chunk(world, monkeypatch):
    dest, lease = acp.start(*DEST)
    row = log("text", "x" * 5000)
    send = bridge._acp_send_once

    async def fail_second(*args, **kwargs):
        if world.bot.sent:
            raise TimeoutError
        return await send(*args, **kwargs)

    monkeypatch.setattr(bridge, "_acp_send_once", fail_second)
    with pytest.raises(TimeoutError):
        await acp.pump(*DEST, dest, lease, bridge)
    assert parts() == [(501, "acp")] and safe(row) == 0
    acp.release(dest, lease)
    dest, lease = acp.start(*DEST)
    with pytest.raises(acp.UnknownSend):
        await acp.pump(*DEST, dest, lease, bridge)
    acp.release(dest, lease)
    assert safe(row) == 0 and len(world.bot.sent) == 1


EVENT = "00000000-0000-4000-8000-000000000001"


async def accept(tmp_path, album=False):
    paths = []
    for i in range(3 if album else 1):
        path = tmp_path / f"synthetic-{i}.txt"
        path.write_text(f"part {i}")
        paths.append(str(path))
    kwargs = dict(event_id=EVENT, source_session_id="s", source_name="agent", source_scope="/scope",
                  orch_name="agent", caption="", as_document=True, targets=[
                      dict(target_kind="primary", chat_id=-77, thread_id=9),
                      dict(target_kind="mirror", chat_id=-88, thread_id=9),
                  ])
    if album:
        result, status, _ = await files.accept_file_batch(source_paths=paths, **kwargs)
    else:
        result, status, _ = await files.accept_file_delivery(source_path=paths[0], **kwargs)
    assert status == 202
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("album,log_first", [(False, True), (True, False), (True, True)])
async def test_file_outbox_order_mirror_and_album_child(world, tmp_path, monkeypatch, album, log_first):
    await accept(tmp_path, album)
    await files.run_chat_deliveries(-88)
    assert not parts() and safe() == 0
    event = files._batch_child_id(EVENT, 1) if album else EVENT
    count = 3 if album else 1
    name = "send_files" if album else "send_file"
    text = f"File{'s' if album else ''} accepted; event_id={event}; state=QUEUED."
    if log_first:
        ack = log("tool_result", text, tool_name="mcp__orchestra__" + name)
        await stream(monkeypatch)
        assert not parts() and safe() == 0
    await files.run_chat_deliveries(-77)
    if not log_first:
        assert safe() == 0
        ack = log("tool_result", text, tool_name="mcp__orchestra__" + name)
        await stream(monkeypatch)
    assert len(parts()) == count
    assert safe(ack - 1) == 0
    assert safe(ack) == 500 + 2 * count
    assert world.callbacks[-1][2] == safe(ack)
    assert set(row[2] for row in world.callbacks) == {0, safe(ack)}


@pytest.mark.asyncio
async def test_unknown_file_and_forged_receipts_cannot_advance(world, tmp_path, monkeypatch):
    await accept(tmp_path)
    world.bot.fail_doc = True
    await files.run_chat_deliveries(-77)
    text = f"File accepted; event_id={EVENT}; state=SENT."
    log("text", text)
    log("tool_result", text, tool_name="some_other_tool")
    log("tool_result", text, tool_name="send_file", tool_is_error=True)
    await stream(monkeypatch)
    with db._conn() as c:
        assert c.execute("SELECT log_id FROM tg_read_deliveries WHERE source LIKE 'file:%'").fetchone()[0] == 0
        assert c.execute("SELECT state FROM tg_file_delivery_targets WHERE target_kind='primary'").fetchone()[0] == "UNKNOWN"
    assert safe() == 0


@pytest.mark.asyncio
async def test_failed_registration_keeps_checkpoint_behind_for_recovery(world, monkeypatch):
    await reads.checkpoint(DEST, 0, recover=True)
    missed = log("text", "lost registration")
    with monkeypatch.context() as patch:
        patch.setattr(reads, "_start_log", lambda *args: 1 / 0)
        await stream(patch)
    assert len(world.bot.sent) == 1
    later = log("text", "next delivery")
    await deliver(later, 502)
    await reads.checkpoint(DEST, later)
    assert safe(later) == 0
    with db._conn() as c:
        assert c.execute("SELECT through_id FROM tg_read_streams").fetchone()[0] == 0
    monkeypatch.setattr(reads, "_uncertain_topics", set())
    await reads.checkpoint(DEST, later, recover=True)
    assert safe(later) == 0
    await deliver(missed, 503)
    assert safe(later) == 503


@pytest.mark.asyncio
async def test_direct_unbound_no_crossing_no_record_for_validation_error(world, tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(reads, "_reported_stops", set())
    assert "error" in await bridge.send_text_to_tg(" ", scope="/scope", sender="agent")
    assert "error" in await bridge.send_file_to_tg(str(tmp_path / "missing"), "", "/scope", "agent")
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM tg_read_deliveries").fetchone()[0] == 0
    await deliver(1, 499)
    await bridge.send_text_to_tg("direct", scope="/scope", sender="agent")
    sample = tmp_path / "example.txt"
    sample.write_text("synthetic")
    await bridge.send_file_to_tg(str(sample), "", "/scope", "agent", as_document=True)
    await deliver(3, 505)
    assert parts() == [(499, "text"), (501, "direct"), (502, "direct"), (505, "text")]
    assert safe(3) == safe(3) == 499
    assert caplog.text.count("unbound or foreign primary") == 1


@pytest.mark.asyncio
async def test_verified_artifact_route_and_tool_result_link_no_payload(world, tmp_path, monkeypatch):
    from app.routes import artifacts as routes
    from tests.test_artifacts import SECRET_TEXT

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))
    monkeypatch.setenv("ARTIFACT_PUBLIC_LINKS_ENABLED", "1")
    monkeypatch.setenv("ARTIFACT_LINK_SECRET", SECRET_TEXT)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    monkeypatch.setattr(routes, "_publisher", lambda _: {
        "id": "s", "name": "agent", "scope": "/scope", "cwd": str(tmp_path),
    })
    path = tmp_path / "example.html"
    path.write_text("<!doctype html><p>synthetic</p>")
    result = await routes.publish_artifact(None, routes.PublishRequest(path=str(path)))
    assert result["message_id"] == 501
    locator = result["artifact_id"]
    assert parts() == [(501, "artifact")] and safe() == 0
    text = f"Artifact published (id={locator}, expires_at=123)."
    log("tool_result", text, tool_name="different_tool")
    await stream(monkeypatch)
    assert safe() == 0
    ack = log("tool_result", text, tool_name="mcp__orchestra__publish_artifact")
    await stream(monkeypatch)
    assert safe(ack - 1) == 0 and safe(ack) == 501
    with db._conn() as c:
        row = dict(c.execute("SELECT * FROM tg_read_deliveries").fetchone())
        assert row["source"] == "artifact:" + locator
        assert world.bot.sent[0][2].split("#")[1] not in repr(row)
        assert "https://" not in repr(row)


@pytest.mark.asyncio
async def test_foreign_publisher_cannot_be_bound_to_parent(world, monkeypatch):
    locator = "a" * 22
    await bridge.send_text_to_tg("synthetic", sender="agent", scope="/scope",
                                 read_artifact=("child", locator))
    log("tool_result", f"Artifact published (id={locator}, expires_at=123).",
        tool_name="publish_artifact")
    log("text", "later")
    await stream(monkeypatch)
    assert safe() == 0


@pytest.mark.asyncio
async def test_delayed_queue_drains_all_nested_split_receipts(world):
    delivery = reads.Delivery(DEST, 17)
    queued = await bridge._primary_send(delivery, "text", bridge._tg_send_safe,
                                        -77, "x" * 8500, 9, important=False)
    assert isinstance(queued, asyncio.Future)
    await delivery.finish()
    await asyncio.gather(*reads._tasks)
    assert parts() == [(501, "split"), (502, "split"), (503, "split")]
    assert safe(17) == 503


@pytest.mark.asyncio
async def test_image_preview_marker_alone_cannot_seal_failed_edit(world, tmp_path, monkeypatch):
    from PIL import Image

    path = tmp_path / "example.png"
    Image.new("RGB", (8, 8)).save(path)

    async def failed_edit(**kwargs):
        return None

    monkeypatch.setattr(world.bot, "edit_message_media", failed_edit, raising=False)
    delivery = reads.Delivery(DEST, 17)
    await bridge._primary_send(delivery, "media", bridge._tg_send_file_safe, -77, str(path),
                               "preview", 9, is_photo=True, important=True, isolated_preview=True)
    await delivery.finish()
    await asyncio.gather(*reads._tasks)
    assert parts() == [(501, "preview")]
    await deliver(18, 502)
    assert safe(18) == 0
