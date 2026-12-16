"""Offline primary/mirror contracts using the real per-chat dispatchers."""

import asyncio
import json
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app import db, tg_bridge as tg


pytestmark = pytest.mark.asyncio
PRIMARY = (-100111, 11)
MIRROR = (-100222, 22)
OTHER = (-100111, 33)
OTHER_MIRROR = (-100222, 44)


class RecordingBot:
    def __init__(self):
        self.events = defaultdict(list)
        self.topics = {}

    async def send_message(self, chat_id, text, *, message_thread_id, entities=None, **kwargs):
        topic = (chat_id, message_thread_id)
        message_id = len(self.topics) + 1
        self.topics[message_id] = topic
        self.events[topic].append(("send", text, entities, message_id))
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, text, *, chat_id, message_id, entities):
        topic = (chat_id, self.topics[message_id][1])
        self.events[topic].append(("edit", text, entities, message_id))
        return True

    async def send_document(self, chat_id, document, *, caption, message_thread_id):
        self.events[chat_id, message_thread_id].append(
            ("document", document.data.decode(), document.filename, caption)
        )
        return True

    async def send_file(self, chat_id, path, caption, thread_id, **kwargs):
        self.events[chat_id, thread_id].append(("file", path, caption, kwargs))
        return True


@pytest_asyncio.fixture
async def bridge(monkeypatch, tmp_path):
    bot = RecordingBot()
    monkeypatch.setattr(tg, "bot", bot)
    monkeypatch.setattr(tg, "config", {
        "group_id": PRIMARY[0],
        "topics": {"orch-a": PRIMARY[1], "orch-b": OTHER[1]},
        "mirrors": {
            "orch-a": {"chat_id": MIRROR[0], "topic_id": MIRROR[1]},
            "orch-b": {"chat_id": OTHER_MIRROR[0], "topic_id": OTHER_MIRROR[1]},
        },
    })
    for name in (
        "_mirror_outboxes", "_mirror_tasks", "_mirror_dropped", "_stream_tasks",
        "_topic_status_tasks", "_topic_status_desired", "_topic_create_tasks",
        "_tg_delivery_states", "_tg_dispatch_tasks", "_tg_queue_loops",
        "_tg_result_wrappers", "_tg_flood_until", "_tg_last_send", "_tg_tool_batches",
    ):
        monkeypatch.setattr(tg, name, {})
    monkeypatch.setattr(tg, "_tasks", [])
    monkeypatch.setattr(tg, "_mirror_stopping", set())
    monkeypatch.setattr(tg, "_tg_result_tasks", set())
    monkeypatch.setattr(tg, "_tg_call_sequence", 0)
    monkeypatch.setattr(tg, "_TG_GROUP_INTERVAL", 0.001)
    monkeypatch.setattr(tg, "UPLOADS_DIR", tmp_path)
    monkeypatch.setattr(tg, "TG_USER_MENTION", "@demo_owner")
    monkeypatch.setattr(tg, "_tg_send_file_safe", bot.send_file)
    monkeypatch.setattr(tg, "_schedule_topic_status", Mock())
    monkeypatch.setattr(tg, "_any_running_in_scope", lambda scope: False)
    monkeypatch.setattr(db, "get_all_sessions", lambda: [
        {"name": name, "scope": name, "role": "orchestrator"}
        for name in tg.config["topics"]
    ])
    monkeypatch.setattr(db, "get_session_by_name", lambda name, scope: {"id": name})
    monkeypatch.setattr(db, "_conn", lambda: SimpleNamespace(close=Mock()))
    sleep = asyncio.sleep

    async def skip_poll_delay(delay):
        await sleep(0 if delay in (2, 5) else delay)

    monkeypatch.setattr(asyncio, "sleep", skip_poll_delay)

    async def stream(rows, name="orch-a", *, drain=True):
        cursors = []

        def logs(session_id, after_id, conn):
            assert session_id == name
            cursors.append(after_id)
            if len(cursors) == 1:
                return []
            if len(cursors) == 2:
                return rows
            raise asyncio.CancelledError

        monkeypatch.setattr(db, "get_logs", logs)
        with pytest.raises(asyncio.CancelledError):
            await tg.stream_logs(name, tg.config["topics"][name])
        assert cursors == [0, 0, rows[-1]["id"]]
        if drain and name in tg._mirror_outboxes:
            await asyncio.wait_for(tg._mirror_outboxes[name].join(), 2)

    try:
        yield SimpleNamespace(events=bot.events, stream=stream)
    finally:
        for name in tg.config["topics"]:
            await tg._cancel_orch_lifecycle(name)
        await tg._reset_tg_delivery_state()


def row(log_id, kind, content, **kwargs):
    return {"id": log_id, "type": kind, "content": content, **kwargs}


def owner(log_id, source, body):
    detail = {"subtype": "telegram", "senders": ["user"]}
    if source:
        detail["ref"] = f"{source[0]}:{source[1]}"
    return row(log_id, "user_message", f"[10:11 TG] {body}", origin="user", origin_detail=detail)


async def test_progress_edits_and_turn_boundaries_are_fifo(bridge):
    await bridge.stream([
        row(1, "tool", 'Bash: {"command":"first"}', tool_use_id="a"),
        row(2, "tool_update", 'Bash: {"command":"updated"}', tool_use_id="a"),
        row(3, "tool_result", "ok", tool_use_id="a"),
        row(4, "text", "**Full reply**"),
        row(5, "tool", 'Bash: {"command":"second"}', tool_use_id="b"),
        row(6, "status", "turn ended"),
        row(7, "tool", 'Bash: {"command":"next"}', tool_use_id="c"),
        row(8, "status", "turn ended"),
    ])
    primary, mirror = bridge.events[PRIMARY], bridge.events[MIRROR]
    assert [e[:3] for e in mirror] == [e[:3] for e in primary]
    for events in (primary, mirror):
        first, edit, reply, second, anchor, next_turn, end = events
        assert first[0] == "send" and first[1].startswith("⚙️") and "first" in first[1]
        assert edit[0] == "edit" and "updated" in edit[1] and "✓" in edit[1]
        assert first[3] == edit[3]
        assert all(e[2][0].type == "expandable_blockquote" for e in (first, edit, second, next_turn))
        assert reply[1] == "💬\nFull reply" and reply[2]
        assert second[0] == next_turn[0] == "send"
        assert "second" in second[1] and "next" in next_turn[1]
        assert len({first[3], second[3], next_turn[3]}) == 3
        assert anchor[1].startswith("━") and end[1].startswith("━")


async def test_long_markdown_and_teaser(bridge, monkeypatch):
    monkeypatch.setattr(tg, "TG_MAX_INLINE_CHUNKS", 1)
    body = "**Report**\n" + "detail 🌟\n" * 520
    await bridge.stream([row(1, "text", body)])
    teaser, document = bridge.events[PRIMARY]
    mirror_teaser, mirror_doc = bridge.events[MIRROR]
    assert teaser[:3] == mirror_teaser[:3] and teaser[2]
    assert document == mirror_doc
    assert document[1] == body and document[2].endswith(".md")
    assert document[2] in teaser[1] and document[3] == "📄 Полный ответ (2 ч.)"


@pytest.mark.parametrize("source,destination", [(PRIMARY, MIRROR), (MIRROR, PRIMARY)])
async def test_owner_text_photo_voice_only_cross_to_peer(bridge, tmp_path, source, destination):
    voice = tmp_path / "demo.ogg"
    photo = tmp_path / "demo.jpg"
    voice.touch()
    photo.touch()
    await bridge.stream([
        owner(1, source, "**hello**"),
        owner(2, source, f"[voice: {voice} (3s)]"),
        owner(3, source, f"[photo: {photo}]\ncaption"),
        owner(4, None, "legacy"),
        owner(5, OTHER, "foreign"),
        owner(6, OTHER_MIRROR, "foreign mirror"),
    ])
    assert set(bridge.events) == {destination}
    text, audio, image = bridge.events[destination]
    assert text[1] == "👤\nhello" and text[2]
    assert audio[1:3] == (str(voice), "👤 🎙") and audio[3]["is_voice"]
    assert image[1] == str(photo) and "caption" in image[2] and image[3]["is_photo"]
    assert audio[3]["important"] and image[3]["important"]


@pytest.mark.parametrize("fallback", [False, True])
async def test_batch_splits_only_when_source_changes(bridge, monkeypatch, fallback):
    send = AsyncMock()
    monkeypatch.setattr(tg, "_manager", SimpleNamespace(send=send))
    monkeypatch.setattr("app.main.mutating_admission_open", lambda: not fallback)
    monkeypatch.setattr("app.owner_activity.note_owner_activity", Mock())
    monkeypatch.setattr("app.restart_inbox.enqueue", Mock(side_effect=RuntimeError("busy")))

    def entry(topic, number):
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=topic[0]), message_thread_id=topic[1], message_id=number,
        )
        return msg, f"line {number}", None

    await tg._flush_batch("orch-a", [
        entry(PRIMARY, 1), entry(PRIMARY, 2), entry(MIRROR, 3), entry(PRIMARY, 4),
    ])
    calls = send.await_args_list
    assert len(calls) == 3
    assert "line 1" in calls[0].args[1] and "line 2" in calls[0].args[1]
    rows = []
    for i, call in enumerate(calls):
        provenance = call.kwargs["provenance"]
        assert provenance.origin == "user" and provenance.senders == ("user",)
        assert provenance.subtype == "telegram"
        rows.append(row(i+1, "user_message", call.args[1], origin="user", origin_detail=provenance.detail()))
    await bridge.stream(rows)
    assert [e[1] for e in bridge.events[PRIMARY]] == ["👤\nline 3"]
    crossed = [e[1] for e in bridge.events[MIRROR]]
    assert len(crossed) == 2 and "line 1" in crossed[0] and "line 2" in crossed[0]
    assert crossed[1] == "👤\nline 4"


@pytest.mark.parametrize("tool", ["Read", "read_file", "view_file"])
async def test_preview_question_direct_text_and_turn_mention(bridge, tmp_path, tool):
    image = tmp_path / "demo.png"
    image.touch()
    question = {"id": "q1", "kind": "question", "title": "**Ready?**", "options": []}
    await bridge.stream([
        row(1, "tool", json.dumps({"file_path": str(image)}), tool_name=tool, tool_use_id="img"),
        row(2, "tool_result", '{"type": "image"}', tool_use_id="img"),
        row(3, "native_request", json.dumps(question)),
        row(4, "tool", '{"reason":"review needed"}', tool_name=tg.TG_NOTIFY_TOOL),
        row(5, "status", "turn ended"),
    ])
    result = await tg.send_text_to_tg("notice", scope="demo", sender="orch-a")
    assert result["ok"] and result["chat_id"] == PRIMARY[0]
    await tg._mirror_outboxes["orch-a"].join()
    primary, mirror = bridge.events[PRIMARY], bridge.events[MIRROR]
    assert [e[:3] for e in mirror] == [e[:3] for e in primary]
    for events in (primary, mirror):
        preview, = [e for e in events if e[0] == "file"]
        assert preview[1:3] == (str(image), "📷 demo.png")
        assert all(preview[3][k] for k in ("important", "is_photo", "isolated_preview"))
        question, = [e for e in events if "Ready?" in e[1]]
        assert question[2]
        assert events[-3][1].startswith("━")
        assert "@demo_owner" in events[-2][1] and "review needed" in events[-2][1]
        assert events[-1][1] == "notice"


async def test_failed_or_stalled_mirror_never_rewinds_primary(bridge, monkeypatch):
    send = tg._tg_send_safe
    release = asyncio.Event()
    stalled = asyncio.Event()
    attempts = []

    async def flaky(chat, text, *args, **kwargs):
        if chat == MIRROR[0]:
            attempts.append(text)
            if len(attempts) == 1:
                return None
            if len(attempts) == 2:
                raise tg._TgDeliveryOverloaded("mirror busy")
            if len(attempts) == 3:
                stalled.set()
                await release.wait()
        return await send(chat, text, *args, **kwargs)

    monkeypatch.setattr(tg, "_tg_send_safe", flaky)
    await asyncio.wait_for(bridge.stream([
        row(1, "tool", "Bash: {}"),
        row(2, "tool_result", "ok"),
        row(3, "text", "one"),
        row(4, "text", "two"),
        row(5, "status", "turn ended"),
    ], drain=False), 2)
    await asyncio.wait_for(stalled.wait(), 1)
    events = bridge.events[PRIMARY]
    assert [e[1] for e in events[2:4]] == ["💬\none", "💬\ntwo"]
    assert events[-1][1].startswith("━")
    release.set()
    await asyncio.wait_for(tg._mirror_outboxes["orch-a"].join(), 2)
    assert len(attempts) == 5
    assert [e[1] for e in bridge.events[MIRROR]] == [e[1] for e in events[2:]]


async def test_queued_edits_coalesce_and_cancel_discards_old_id(bridge, monkeypatch):
    gate = asyncio.Event()
    send = tg._tg_send_safe

    async def delayed(chat_id, *args, **kwargs):
        if chat_id == MIRROR[0]:
            await gate.wait()
        return await send(chat_id, *args, **kwargs)

    monkeypatch.setattr(tg, "_tg_send_safe", delayed)
    state = tg._TurnState()
    state.add(1, "first")
    for line in ("first", "intermediate", "latest", "latest"):
        state.actions[1] = line
        await tg._update_progress(state, PRIMARY[1], "orch-a", force=True)
    gate.set()
    await tg._mirror_outboxes["orch-a"].join()
    events = bridge.events[MIRROR]
    assert [e[0] for e in events] == ["send", "edit"]
    assert events[-1][1].endswith("latest")
    assert events[0][3] == events[-1][3]
    await tg._cancel_orch_lifecycle("orch-a")
    assert "orch-a" not in tg._mirror_outboxes
    state.actions[1] = "after cancellation"
    await tg._update_progress(state, PRIMARY[1], "orch-a", force=True)
    await tg._mirror_outboxes["orch-a"].join()
    assert events[-1][0] == "send" and events[-1][3] != events[0][3]


async def test_sessions_same_chats_and_block_numbers_are_independent(bridge):
    for name in ("orch-a", "orch-b"):
        await bridge.stream([
            row(1, "tool", f'Bash: {{"command":"{name}"}}'),
            row(2, "tool_result", "ok"),
            row(3, "text", name),
        ], name=name)
    for topic, name in ((PRIMARY, "orch-a"), (MIRROR, "orch-a"), (OTHER, "orch-b"), (OTHER_MIRROR, "orch-b")):
        events = bridge.events[topic]
        assert [e[0] for e in events] == ["send", "edit", "send"]
        assert all(name in e[1] for e in events)
        assert events[0][3] == events[1][3]


@pytest.mark.parametrize("invalid", [PRIMARY, OTHER, OTHER_MIRROR, (MIRROR[0], None), None])
async def test_invalid_mirror_skips_echo_and_never_targets_general_chat(bridge, invalid):
    if invalid:
        tg.config["mirrors"]["orch-a"] = {"chat_id": invalid[0], "topic_id": invalid[1]}
    else:
        del tg.config["mirrors"]["orch-a"]
    await bridge.stream([owner(1, PRIMARY, "ignore"), row(2, "text", "reply")])
    assert not await tg._mirror_send_file("orch-a", "test.txt", "", False)
    assert set(bridge.events) == {PRIMARY}
    assert [e[1] for e in bridge.events[PRIMARY]] == ["💬\nreply"]


@pytest.mark.parametrize("mirror_chat", [PRIMARY[0], MIRROR[0]])
async def test_mirror_commands_do_not_reach_privileged_handlers(bridge, mirror_chat, monkeypatch):
    tg.config["mirrors"]["orch-a"]["chat_id"] = mirror_chat
    member = AsyncMock(return_value=SimpleNamespace(status="creator"))
    monkeypatch.setattr(tg.bot, "get_chat_member", member, raising=False)
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=mirror_chat, get_member=member),
        from_user=SimpleNamespace(id=1), message_thread_id=MIRROR[1], reply=AsyncMock(),
    )
    restart = AsyncMock()
    monkeypatch.setattr("app.routes.system.restart_server", restart)
    await tg.handle_restart(msg)
    assert not await tg._is_primary_group_owner(msg)
    member.assert_not_awaited()
    restart.assert_not_awaited()


async def test_cancelled_mirror_send_does_not_cancel_worker(bridge, monkeypatch):
    send = tg._tg_send_safe

    async def cancelled(chat_id, text, *args, **kwargs):
        if chat_id == MIRROR[0] and text.startswith("⚙️"):
            completion = asyncio.get_running_loop().create_future()
            completion.cancel()
            return completion
        return await send(chat_id, text, *args, **kwargs)

    monkeypatch.setattr(tg, "_tg_send_safe", cancelled)
    await bridge.stream([row(1, "tool", "Bash: {}"), row(2, "text", "reply")])
    assert [e[1] for e in bridge.events[MIRROR]] == ["💬\nreply"]


@pytest.mark.parametrize("role,allowed", [("administrator", False), ("creator", True)])
async def test_paired_primary_restart_requires_owner(bridge, monkeypatch, role, allowed):
    member = AsyncMock(return_value=SimpleNamespace(status=role))
    monkeypatch.setattr(tg.bot, "get_chat_member", member, raising=False)
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=PRIMARY[0]), from_user=SimpleNamespace(id=1),
        message_thread_id=PRIMARY[1], reply=AsyncMock(),
    )
    restart = AsyncMock()
    monkeypatch.setattr("app.routes.system.restart_server", restart)
    await tg.handle_restart(msg)
    assert restart.await_count == int(allowed)


async def test_direct_mirror_file_respects_delivery_options(bridge):
    await tg._mirror_send_file("orch-a", "report.txt", "report", False)
    await tg._mirror_send_file("orch-a", "demo.jpg", "optional", True, important=False)
    await tg._mirror_outboxes["orch-a"].join()
    document, photo = bridge.events[MIRROR]
    assert document[3]["important"] is True and document[3]["is_photo"] is False
    assert photo[3]["important"] is False and photo[3]["is_photo"] is True
    assert photo[3]["isolated_preview"] is False


@pytest.mark.parametrize("source,destination", [(PRIMARY, MIRROR), (MIRROR, PRIMARY)])
async def test_owner_long_text_sends_document_only_to_peer(bridge, source, destination, monkeypatch):
    monkeypatch.setattr(tg, "TG_MAX_INLINE_CHUNKS", 1)
    body = "demo text " * 480
    await bridge.stream([owner(1, source, body)])
    assert set(bridge.events) == {destination}
    teaser, document = bridge.events[destination]
    assert document[1] == f"👤\n{body.strip()}"
    assert document[2] in teaser[1]


async def test_mixed_owner_media_batch_preserves_order_and_full_caption(bridge, tmp_path):
    files = [tmp_path / name for name in ("first.jpg", "demo.ogg", "last.png")]
    for path in files:
        path.touch()
    caption = "🌟" * 550
    body = f"[photo: {files[0]}]\n[voice: {files[1]}]\n[photo: {files[2]}]\n{caption}"
    await bridge.stream([owner(1, MIRROR, body)])
    assert set(bridge.events) == {PRIMARY}
    *media, text = bridge.events[PRIMARY]
    assert [e[1] for e in media] == [str(path) for path in files]
    assert [e[3]["is_voice"] for e in media] == [False, True, False]
    assert all(str(tmp_path) not in e[2] for e in media)
    assert text[1] == f"👤\n{caption}"


async def test_telegram_media_cannot_select_files_outside_uploads(bridge, tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(tg, "UPLOADS_DIR", uploads)
    outside = tmp_path / "outside.png"
    outside.touch()
    link = uploads / "link.png"
    link.symlink_to(outside)
    await bridge.stream([owner(1, PRIMARY, f"[photo: {link}]")])
    event, = bridge.events[MIRROR]
    assert event[0] == "send" and str(tmp_path) not in event[1]
