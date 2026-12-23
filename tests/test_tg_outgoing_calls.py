"""Outbound tool notices through the real journal stream and offline Bot API sinks."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiogram.enums import MessageEntityType

from app import db, tg_bridge as bridge, tg_read_registry as reads
from tests.test_message_delivery_receipts_380 import _session_record


SESSION = "outgoing-session"
SENDER = "test-coordinator"
RECIPIENT = "review-helper"
PRIMARY = (-701, 41)
MIRROR = (-702, 52)
MESSAGE = "**literal** _format_ <tag> 🧪\n> quote https://example.test/task"
OTHER_ARGUMENT = "unrelated argument must stay in the journal"
FIELDS = {"send_message": ("to", "message"), "spawn_worker": ("name", "task")}


class OfflineBot:
    def __init__(self):
        self.sent = []
        self.edits = []

    async def send_message(self, chat_id, text, *, message_thread_id, **options):
        receipt = SimpleNamespace(
            message_id=100 + len(self.sent),
            chat=SimpleNamespace(id=chat_id),
            message_thread_id=message_thread_id,
        )
        self.sent.append(SimpleNamespace(
            destination=(chat_id, message_thread_id), text=text, options=options,
            message_id=receipt.message_id,
        ))
        return receipt

    async def edit_message_text(self, text, *, chat_id, message_id, **options):
        self.edits.append(SimpleNamespace(text=text, message_id=message_id))
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    def notices(self, destination):
        return [
            item for item in self.sent
            if item.destination == destination and item.text.startswith("📨 ")
        ]


@pytest_asyncio.fixture
async def stream_world(monkeypatch, tmp_path):
    bot = OfflineBot()
    monkeypatch.setattr(bridge, "bot", bot)
    monkeypatch.setattr(bridge, "CONFIG_PATH", tmp_path / "bridge.json")
    monkeypatch.setattr(bridge, "config", {
        "group_id": PRIMARY[0], "topics": {SENDER: PRIMARY[1]},
        "mirrors": {SENDER: {"chat_id": MIRROR[0], "topic_id": MIRROR[1]}},
    })
    monkeypatch.setattr(bridge, "_mirror_outboxes", {})
    monkeypatch.setattr(bridge, "_mirror_tasks", {})
    monkeypatch.setattr(bridge, "_mirror_stopping", set())
    monkeypatch.setattr(bridge, "_schedule_topic_status", lambda *args: None)
    monkeypatch.setattr(bridge, "_any_running_in_scope", lambda scope: False)
    monkeypatch.setattr(bridge, "_TG_GROUP_INTERVAL", 0)
    monkeypatch.setattr(bridge, "TG_USER_MENTION", "")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "journal.db")
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", "synthetic-read-tracking")
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_TOPICS", raising=False)
    monkeypatch.delenv("ORCHESTRA_TG_READ_POLL_CMD", raising=False)
    db.init_db()

    async def flush():
        outbox = bridge._mirror_outboxes.get(SENDER)
        if outbox is not None:
            await asyncio.wait_for(outbox.join(), timeout=3)
        await asyncio.gather(*reads._tasks)

    async def run(*rows, role="orchestrator"):
        if db.get_session(SESSION) is None:
            db.save_session(_session_record(
                session_id=SESSION, name=SENDER, scope=str(tmp_path), role=role,
            ))
        ids = []
        checkpoint = reads.checkpoint
        draining = set()

        async def feed_after_checkpoint(dest, last_id, *, recover=False):
            await checkpoint(dest, last_id, recover=recover)
            if recover:
                # Append live input once the stream has observed its startup watermark.
                for kind, content, fields in rows:
                    ids.append(db.add_log(
                        SESSION, datetime.now(timezone.utc), kind, content, **fields,
                    ))
            elif last_id >= ids[-1]:
                draining.add(asyncio.current_task())

        with monkeypatch.context() as patch:
            patch.setattr(reads, "checkpoint", feed_after_checkpoint)
            patch.setattr(bridge, "_draining_streams", draining)
            await asyncio.wait_for(bridge.stream_logs(SENDER, PRIMARY[1]), timeout=6)
        await flush()
        return ids

    yield bot, run
    try:
        await flush()
    finally:
        tasks = list(bridge._mirror_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bridge._reset_tg_delivery_state()


def row(kind, content, **fields):
    return kind, content, fields


def tool(name, args, *, kind="tool", call_id="request", wire="direct", **fields):
    if wire == "wrapped":
        arguments = json.dumps(args, ensure_ascii=False) if name == "spawn_worker" else args
        args = {"tool": name, "arguments": arguments}
        name = "mcp__orchestra__orchestra_tool_call"
    elif wire == "acp":
        name = f"mcp_orchestra_a1b2c3d4_{name}"
    elif wire == "mcp":
        name = f"mcp__orchestra__{name}"
    content = json.dumps(args, ensure_ascii=False)
    if wire == "direct":
        content = f"{name}: {content}"
    else:
        fields["tool_name"] = name
    return row(kind, content, tool_use_id=call_id, **fields)


def args_for(name, body=MESSAGE):
    target, payload = FIELDS[name]
    return {target: RECIPIENT, payload: body}


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def assert_notice(item, recipient=RECIPIENT, body=MESSAGE):
    header = f"📨 {SENDER} → {recipient}"
    assert item.text == f"{header}\n{body}"
    assert item.options["parse_mode"] is None
    assert item.options["link_preview_options"].is_disabled
    quote, = item.options["entities"]
    assert quote.type == MessageEntityType.EXPANDABLE_BLOCKQUOTE
    assert quote.offset == utf16_len(header) + 1
    assert quote.length == utf16_len(body)


def assert_notice_pair(bot, recipient=RECIPIENT, body=MESSAGE):
    primary_notices, mirror_notices = bot.notices(PRIMARY), bot.notices(MIRROR)
    assert len(primary_notices) == len(mirror_notices) == 1
    primary, = primary_notices
    mirror, = mirror_notices
    assert_notice(primary, recipient, body)
    assert_notice(mirror, recipient, body)
    return primary


def read_through(log_id):
    return reads.safe_read_max_id(SESSION, *PRIMARY, log_id)


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator"])
@pytest.mark.parametrize("name", FIELDS)
@pytest.mark.parametrize("wire", ["direct", "mcp", "acp", "wrapped"])
@pytest.mark.asyncio
async def test_outgoing_tool_notice_is_literal_and_tracks_primary(stream_world, role, name, wire):
    bot, run = stream_world
    args = {**args_for(name), "system_prompt": OTHER_ARGUMENT}
    (call,) = await run(tool(name, args, wire=wire), role=role)

    primary = assert_notice_pair(bot)
    assert read_through(call) == primary.message_id
    assert reads.safe_read_max_id(SESSION, *MIRROR, call) == 0
    progress = [item for item in bot.sent if item.text.startswith("⚙️")]
    assert {item.destination for item in progress} == {PRIMARY, MIRROR}
    assert all(RECIPIENT in item.text and MESSAGE not in item.text for item in progress)
    assert all(OTHER_ARGUMENT not in item.text for item in bot.sent + bot.edits)


@pytest.mark.asyncio
async def test_worker_outgoing_calls_still_only_appear_in_progress(stream_world):
    bot, run = stream_world
    await run(
        tool("send_message", args_for("send_message"), call_id="send"),
        tool("spawn_worker", args_for("spawn_worker"), call_id="spawn"),
        row("status", "turn ended"), role="worker",
    )
    assert bot.sent
    assert all(item.text.startswith(("⚙️", "━")) for item in bot.sent)
    progress = [item.text for item in bot.sent + bot.edits if item.text.startswith("⚙️")]
    assert any(text.count(RECIPIENT) == 2 for text in progress)
    assert all(MESSAGE not in item.text for item in bot.sent + bot.edits)


@pytest.mark.asyncio
async def test_outgoing_empty_foreign_and_system_calls_stay_quiet(stream_world):
    from app.events import MessageProvenance

    bot, run = stream_world
    system = MessageProvenance(
        origin="system", senders=("scheduler",), subtype="wake",
    )
    await run(
        tool("send_message", {"to": RECIPIENT, "message": " \n "}, call_id="empty"),
        tool("spawn_worker", {"name": "", "task": MESSAGE}, call_id="no-target"),
        tool("spawn_worker", {"name": RECIPIENT, "task": {"text": MESSAGE}}, call_id="non-string"),
        tool("mcp__other__send_message", args_for("send_message"), call_id="foreign"),
        tool("send_message_archive", args_for("send_message"), wire="wrapped", call_id="wrapper"),
        tool("send_message", args_for("send_message"), call_id="system", provenance=system),
        tool("send_message", {}, call_id="system", kind="tool_update"),
        tool("send_message", args_for("send_message"), call_id="orphan", kind="tool_update"),
        row("thinking", MESSAGE),
        row("tool_result", MESSAGE, tool_name="spawn_worker", tool_use_id="missing"),
    )
    assert bot.sent
    assert all(item.text.startswith("⚙️") for item in bot.sent)
    assert all(MESSAGE not in item.text for item in bot.sent + bot.edits)


@pytest.mark.parametrize("name", FIELDS)
@pytest.mark.asyncio
async def test_partial_call_delivers_once_when_update_supplies_body(stream_world, name):
    bot, run = stream_world
    target, payload = FIELDS[name]
    call, updated, *_ = await run(
        tool(name, {target: RECIPIENT}, wire="wrapped"),
        tool("mcp__orchestra__orchestra_tool_call", {"arguments": {payload: MESSAGE}},
             kind="tool_update"),
        tool(name, args_for(name, "A repeated update"), kind="tool_update"),
        row("tool_result", "done", tool_use_id="request"),
        tool(name, args_for(name, "A late update"), kind="tool_update"),
    )
    primary = assert_notice_pair(bot)
    assert read_through(call) == 0
    assert read_through(updated) == primary.message_id
    assert all(MESSAGE not in item.text for item in bot.sent + bot.edits
               if item.text.startswith("⚙️"))


@pytest.mark.asyncio
async def test_wrapper_update_with_foreign_inner_tool_does_not_inherit_recipient(stream_world):
    bot, run = stream_world
    await run(
        tool("send_message", {"to": RECIPIENT}, wire="wrapped"),
        tool("mcp__orchestra__orchestra_tool_call", {
            "tool": "send_message_archive", "arguments": {"message": "Unrelated body"},
        }, kind="tool_update"),
        row("tool_result", "done", tool_use_id="request"),
    )
    assert not bot.notices(PRIMARY)
    assert not bot.notices(MIRROR)
    assert all("Unrelated body" not in item.text for item in bot.sent + bot.edits)


@pytest.mark.parametrize("name", FIELDS)
@pytest.mark.asyncio
async def test_restart_delivers_update_without_replaying_historical_call(stream_world, name):
    bot, run = stream_world
    await run(tool("tool", {}))
    assert not bot.notices(PRIMARY)
    (completed,) = await run(tool(name, args_for(name), wire="acp", kind="tool_update"))
    primary = assert_notice_pair(bot)
    assert read_through(completed) == primary.message_id

    await run(
        tool(name, args_for(name, "Repeated after restart"), wire="acp", kind="tool_update"),
        row("status", "turn ended"),
    )
    await run(tool(name, args_for(name, "Late after restart"), wire="acp", kind="tool_update"))
    assert assert_notice_pair(bot).message_id == primary.message_id


@pytest.mark.asyncio
async def test_retry_after_primary_receipt_keeps_one_notice_per_topic(stream_world, monkeypatch):
    bot, run = stream_world
    mirror_send = bridge._mirror_send
    attempts = []

    async def retry_once(name, text, **options):
        if text.startswith("📨 "):
            attempts.append(text)
            if len(attempts) == 1:
                assert len(bot.notices(PRIMARY)) == 1
                raise bridge._TgDeliveryOverloaded("synthetic mirror admission retry")
        return await mirror_send(name, text, **options)

    monkeypatch.setattr(bridge, "_mirror_send", retry_once)
    (call,) = await run(tool("send_message", args_for("send_message")))

    assert len(attempts) == 2
    primary = assert_notice_pair(bot)
    assert read_through(call) == primary.message_id


@pytest.mark.asyncio
async def test_long_unicode_uses_one_bounded_expandable_notice_per_topic(stream_world):
    bot, run = stream_world
    body = "🧪漢字 **literal** <tag>\n" * 280
    await run(row(
        "tool", 'spawn_worker: {"name":',
        tool_name="spawn_worker", tool_use_id="long", tool_raw_input=args_for("spawn_worker", body),
    ))

    primary, = bot.notices(PRIMARY)
    mirror, = bot.notices(MIRROR)
    assert primary.text == mirror.text
    header, _, clipped = primary.text.partition("\n")
    prefix, _, notice = clipped.partition("\n\n")
    assert prefix.startswith("🧪漢字 **literal** <tag>\n")
    assert body.startswith(prefix)
    assert "дашборде" in notice
    assert utf16_len(primary.text) <= 4096
    assert_notice(primary, body=clipped)
    assert_notice(mirror, body=clipped)
    assert all("🧪漢字" not in item.text for item in bot.sent + bot.edits
               if item.text.startswith("⚙️"))


@pytest.mark.asyncio
async def test_unpaired_stream_keeps_progress_before_outgoing_calls_and_reply(
    stream_world, monkeypatch,
):
    bot, run = stream_world
    bridge.config["mirrors"].clear()
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_CMD")
    monkeypatch.setattr(bridge, "_TG_GROUP_INTERVAL", 0.02)

    await run(
        tool("tool", {}, call_id="send"),
        tool("send_message", args_for("send_message"), call_id="send", kind="tool_update"),
        tool("spawn_worker", {"name": "build-helper", "task": "Check the build"}, call_id="spawn"),
        row("text", "Operator reply"),
    )

    primary = [item.text for item in bot.sent if item.destination == PRIMARY]
    assert sum(text.startswith("⚙️") for text in primary) == 1
    assert primary[0].startswith("⚙️")
    assert [text.splitlines()[0] for text in primary[1:]] == [
        f"📨 {SENDER} → {RECIPIENT}", f"📨 {SENDER} → build-helper", "💬",
    ]
    assert "Operator reply" in primary[-1]
    assert not bot.notices(MIRROR)
