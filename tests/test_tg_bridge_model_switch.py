"""Unit tests for Telegram `/gemini` and `/codex` model switch commands (V-1316)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import quota_queue


GROUP_ID = -100123456
MIRROR_CHAT_ID = -100777888
FOREIGN_CHAT_ID = -100999000
TOPIC_ID = 42
OWNER_ID = 1001
OTHER_USER_ID = 2002


@pytest.fixture
def tb(tmp_path, monkeypatch):
    cfg_path = tmp_path / "tg_bridge.json"
    monkeypatch.setattr("app.tg_bridge.CONFIG_PATH", cfg_path)
    from app import main as app_main
    from app import tg_bridge

    monkeypatch.setattr(app_main, "_mutating_admission_open", True)
    monkeypatch.setattr(quota_queue, "release_waiting", AsyncMock(return_value=0))
    tg_bridge.config = {
        "group_id": GROUP_ID,
        "topics": {"proj-orch": TOPIC_ID},
        "mirrors": {"proj-orch": {"chat_id": MIRROR_CHAT_ID, "topic_id": 77}},
        "token": "test",
    }
    tg_bridge.bot = AsyncMock()
    tg_bridge.bot.me = AsyncMock(return_value=SimpleNamespace(username="orchestra_bot"))
    tg_bridge.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="creator"),
    )
    tg_bridge._manager = None
    yield tg_bridge
    tg_bridge.bot = None
    tg_bridge._manager = None


def _make_msg(
    text: str,
    *,
    chat_id: int = GROUP_ID,
    chat_type: str = "supergroup",
    thread_id: int | None = TOPIC_ID,
    user_id: int = OWNER_ID,
    is_bot: bool = False,
    sender_chat=None,
):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        message_thread_id=thread_id,
        from_user=SimpleNamespace(id=user_id, first_name="Owner", is_bot=is_bot),
        sender_chat=sender_chat,
        reply=AsyncMock(),
    )


def _make_session(
    *,
    name: str = "proj-orch",
    scope: str = "/srv/proj",
    model: str = "gpt-6.2-sol",
    change_result: dict | None = None,
    change_exc: Exception | None = None,
    tg_topic: bool = True,
    is_orchestrator: bool = True,
):
    if change_exc is not None:
        change_mock = AsyncMock(side_effect=change_exc)
    else:
        change_mock = AsyncMock(
            return_value=change_result
            if change_result is not None
            else {
                "ok": True,
                "model": "antigravity/gemini-4-neon-medium",
                "old_model": model,
                "changed": True,
            },
        )
    return SimpleNamespace(
        id="sess-1",
        name=name,
        scope=scope,
        model=model,
        tg_topic=tg_topic,
        is_orchestrator=is_orchestrator,
        change_model=change_mock,
    )


def _wire_manager(tb, session):
    manager = SimpleNamespace(
        ensure_loaded_any=AsyncMock(return_value=session),
        tg_topic_updater=AsyncMock(),
        update_session_fields=AsyncMock(),
    )
    tb._manager = manager
    return manager


@pytest.mark.asyncio
async def test_gemini_switches_topic_session_and_replies(tb):
    session = _make_session(
        model="gpt-6.2-sol",
        change_result={
            "ok": True,
            "model": "antigravity/gemini-4-neon-medium",
            "old_model": "gpt-6.2-sol",
            "changed": True,
        },
    )
    manager = _wire_manager(tb, session)
    msg = _make_msg("/gemini")

    await tb.handle_model_switch(msg)

    tb.bot.get_chat_member.assert_awaited_once_with(GROUP_ID, OWNER_ID)
    manager.ensure_loaded_any.assert_awaited_once_with("proj-orch")
    session.change_model.assert_awaited_once_with("antigravity/gemini-4-neon-medium")
    manager.tg_topic_updater.assert_awaited_once_with("proj-orch")
    quota_queue.release_waiting.assert_awaited_once()
    msg.reply.assert_awaited_once()
    reply_text = msg.reply.await_args.args[0]
    assert "✅" in reply_text
    assert "proj-orch" in reply_text
    assert "antigravity/gemini-4-neon-medium" in reply_text


@pytest.mark.asyncio
async def test_codex_switches_topic_session_and_replies(tb):
    session = _make_session(
        model="antigravity/gemini-4-neon-medium",
        change_result={
            "ok": True,
            "model": "gpt-6.2-sol",
            "old_model": "antigravity/gemini-4-neon-medium",
            "changed": True,
        },
    )
    manager = _wire_manager(tb, session)
    msg = _make_msg("/codex")

    await tb.handle_model_switch(msg)

    manager.ensure_loaded_any.assert_awaited_once_with("proj-orch")
    session.change_model.assert_awaited_once_with("gpt-6.2-sol")
    manager.tg_topic_updater.assert_awaited_once_with("proj-orch")
    quota_queue.release_waiting.assert_awaited_once()
    reply_text = msg.reply.await_args.args[0]
    assert "✅" in reply_text
    assert "gpt-6.2-sol" in reply_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_text", "expected_model"),
    [
        ("/GEMINI", "antigravity/gemini-4-neon-medium"),
        ("  /Gemini@orchestra_bot  ", "antigravity/gemini-4-neon-medium"),
        ("/GEMINI@ORCHESTRA_BOT", "antigravity/gemini-4-neon-medium"),
        ("/Codex", "gpt-6.2-sol"),
        ("/CODEX@Orchestra_Bot", "gpt-6.2-sol"),
    ],
)
async def test_bot_mention_and_case_insensitive_commands(tb, raw_text, expected_model):
    other_model = (
        "gpt-6.2-sol"
        if expected_model != "gpt-6.2-sol"
        else "antigravity/gemini-4-neon-medium"
    )
    session = _make_session(
        model=other_model,
        change_result={
            "ok": True,
            "model": expected_model,
            "old_model": other_model,
            "changed": True,
        },
    )
    _wire_manager(tb, session)
    msg = _make_msg(raw_text)

    await tb.handle_model_switch(msg)

    session.change_model.assert_awaited_once_with(expected_model)
    assert "✅" in msg.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_command_for_another_bot_is_ignored(tb):
    session = _make_session(model="gpt-6.2-sol")
    _wire_manager(tb, session)
    msg = _make_msg("/gemini@another_bot")

    await tb.handle_model_switch(msg)

    session.change_model.assert_not_awaited()
    msg.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_on_target_model_replies_shortly_without_switching(tb):
    session = _make_session(model="antigravity/gemini-4-neon-medium")
    manager = _wire_manager(tb, session)
    msg = _make_msg("/gemini")

    await tb.handle_model_switch(msg)

    session.change_model.assert_not_awaited()
    manager.tg_topic_updater.assert_not_awaited()
    quota_queue.release_waiting.assert_not_awaited()
    reply_text = msg.reply.await_args.args[0]
    assert "уже на модели" in reply_text
    assert "antigravity/gemini-4-neon-medium" in reply_text


@pytest.mark.asyncio
async def test_already_on_model_reported_when_change_model_returns_changed_false(tb):
    session = _make_session(
        model="alias-or-stale",
        change_result={"ok": True, "model": "gpt-6.2-sol", "changed": False},
    )
    manager = _wire_manager(tb, session)
    msg = _make_msg("/codex")

    await tb.handle_model_switch(msg)

    session.change_model.assert_awaited_once_with("gpt-6.2-sol")
    manager.tg_topic_updater.assert_not_awaited()
    quota_queue.release_waiting.assert_not_awaited()
    assert "уже на модели" in msg.reply.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_status", ["member", "administrator", "restricted", "left"])
async def test_non_owner_in_primary_group_is_denied(tb, member_status):
    tb.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=member_status))
    session = _make_session(model="gpt-6.2-sol")
    manager = _wire_manager(tb, session)
    msg = _make_msg("/gemini", user_id=OTHER_USER_ID)

    await tb.handle_model_switch(msg)

    manager.ensure_loaded_any.assert_not_awaited()
    session.change_model.assert_not_awaited()
    msg.reply.assert_awaited_once()
    assert "⛔" in msg.reply.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "thread_id"),
    [
        (MIRROR_CHAT_ID, 77),
        (FOREIGN_CHAT_ID, TOPIC_ID),
    ],
)
async def test_mirror_or_foreign_chat_is_denied_even_for_owner_id(tb, chat_id, thread_id):
    session = _make_session(model="gpt-6.2-sol")
    manager = _wire_manager(tb, session)
    msg = _make_msg("/gemini", chat_id=chat_id, thread_id=thread_id, user_id=OWNER_ID)

    await tb.handle_model_switch(msg)

    tb.bot.get_chat_member.assert_not_awaited()
    manager.ensure_loaded_any.assert_not_awaited()
    session.change_model.assert_not_awaited()
    msg.reply.assert_awaited_once()
    assert "⛔" in msg.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_owner_lookup_error_fails_closed(tb):
    tb.bot.get_chat_member = AsyncMock(side_effect=RuntimeError("tg down"))
    session = _make_session(model="gpt-6.2-sol")
    _wire_manager(tb, session)
    msg = _make_msg("/gemini")

    await tb.handle_model_switch(msg)

    session.change_model.assert_not_awaited()
    assert "⛔" in msg.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_running_session_error_reported_cleanly(tb):
    session = _make_session(
        model="gpt-6.2-sol",
        change_result={"ok": False, "error": "cannot change model while running"},
    )
    manager = _wire_manager(tb, session)
    msg = _make_msg("/gemini")

    await tb.handle_model_switch(msg)

    session.change_model.assert_awaited_once_with("antigravity/gemini-4-neon-medium")
    manager.tg_topic_updater.assert_not_awaited()
    reply_text = msg.reply.await_args.args[0]
    assert "❌" in reply_text
    assert "cannot change model while running" in reply_text


@pytest.mark.asyncio
async def test_change_model_exception_reported_without_crashing_bridge(tb):
    session = _make_session(
        model="antigravity/gemini-4-neon-medium",
        change_exc=RuntimeError("handoff disk full"),
    )
    manager = _wire_manager(tb, session)
    msg = _make_msg("/codex")

    await tb.handle_model_switch(msg)

    session.change_model.assert_awaited_once_with("gpt-6.2-sol")
    manager.tg_topic_updater.assert_not_awaited()
    reply_text = msg.reply.await_args.args[0]
    assert "❌" in reply_text
    assert "handoff disk full" in reply_text


@pytest.mark.asyncio
async def test_disabled_model_validation_error_reported_cleanly(tb, monkeypatch):
    from app import models as app_models

    monkeypatch.setattr(
        app_models,
        "ensure_dashboard_visible",
        lambda model_id: (_ for _ in ()).throw(ValueError(f"{model_id} disabled")),
    )
    session = _make_session(model="gpt-6.2-sol")
    _wire_manager(tb, session)
    msg = _make_msg("/gemini")

    await tb.handle_model_switch(msg)

    session.change_model.assert_not_awaited()
    reply_text = msg.reply.await_args.args[0]
    assert "❌" in reply_text
    assert "disabled" in reply_text


@pytest.mark.asyncio
async def test_unmapped_topic_or_no_thread_reports_clear_warning(tb):
    session = _make_session(model="gpt-6.2-sol")
    _wire_manager(tb, session)

    no_thread = _make_msg("/gemini", thread_id=None)
    await tb.handle_model_switch(no_thread)
    assert "⚠️" in no_thread.reply.await_args.args[0]

    unmapped = _make_msg("/gemini", thread_id=99999)
    await tb.handle_model_switch(unmapped)
    assert "⚠️" in unmapped.reply.await_args.args[0]
    session.change_model.assert_not_awaited()


def test_dispatcher_registers_model_switch_before_group_message_and_filters_accurately(tb):
    handlers = [h.callback.__name__ for h in tb.dp.message.handlers]
    assert "handle_model_switch" in handlers
    assert "handle_group_message" in handlers
    assert handlers.index("handle_model_switch") < handlers.index("handle_group_message")

    assert tb._parse_model_switch_command("/gemini") == ("gemini", None)
    assert tb._parse_model_switch_command("/CODEX@orch_bot") == ("codex", "orch_bot")
    assert tb._parse_model_switch_command("  /Gemini@Bot123  ") == ("gemini", "Bot123")
    assert tb._parse_model_switch_command("/gemini расскажи") is None
    assert tb._parse_model_switch_command("/gemini2") is None
    assert tb._parse_model_switch_command("обычный текст") is None


@pytest.mark.asyncio
async def test_dispatcher_routes_gemini_to_model_switch_not_agent_message(tb, monkeypatch):
    from datetime import datetime, timezone
    from aiogram.types import Chat, Message, Update, User

    monkeypatch.setattr("app.tg_project_channels.load_bindings", lambda: ())
    send_to_agent = AsyncMock()
    monkeypatch.setattr(tb, "_send_to_agent", send_to_agent)
    reply_safe = AsyncMock()
    monkeypatch.setattr(tb, "_reply_command_safe", reply_safe)

    session = _make_session(
        model="gpt-6.2-sol",
        change_result={
            "ok": True,
            "model": "antigravity/gemini-4-neon-medium",
            "old_model": "gpt-6.2-sol",
            "changed": True,
        },
    )
    _wire_manager(tb, session)

    update = Update(
        update_id=101,
        message=Message(
            message_id=501,
            date=datetime(2026, 11, 28, tzinfo=timezone.utc),
            chat=Chat(id=GROUP_ID, type="supergroup"),
            message_thread_id=TOPIC_ID,
            is_topic_message=True,
            from_user=User(id=OWNER_ID, is_bot=False, first_name="Owner"),
            text="/GEMINI@orchestra_bot",
        ),
    )

    await tb.dp.feed_update(tb.bot, update)

    session.change_model.assert_awaited_once_with("antigravity/gemini-4-neon-medium")
    send_to_agent.assert_not_awaited()
    reply_safe.assert_awaited_once()
    assert "✅" in reply_safe.await_args.args[1]


@pytest.mark.asyncio
async def test_dispatcher_routes_denied_mirror_command_without_forwarding_to_agent(tb, monkeypatch):
    from datetime import datetime, timezone
    from aiogram.types import Chat, Message, Update, User

    monkeypatch.setattr("app.tg_project_channels.load_bindings", lambda: ())
    send_to_agent = AsyncMock()
    monkeypatch.setattr(tb, "_send_to_agent", send_to_agent)
    reply_safe = AsyncMock()
    monkeypatch.setattr(tb, "_reply_command_safe", reply_safe)

    session = _make_session(model="gpt-6.2-sol")
    _wire_manager(tb, session)

    update = Update(
        update_id=102,
        message=Message(
            message_id=502,
            date=datetime(2026, 11, 28, tzinfo=timezone.utc),
            chat=Chat(id=MIRROR_CHAT_ID, type="supergroup"),
            message_thread_id=77,
            is_topic_message=True,
            from_user=User(id=OTHER_USER_ID, is_bot=False, first_name="Guest"),
            text="/codex",
        ),
    )

    await tb.dp.feed_update(tb.bot, update)

    session.change_model.assert_not_awaited()
    send_to_agent.assert_not_awaited()
    reply_safe.assert_awaited_once()
    assert "⛔" in reply_safe.await_args.args[1]
