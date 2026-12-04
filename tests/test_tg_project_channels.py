from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import json
import uuid

import pytest
from aiogram.types import Message
from fastapi.testclient import TestClient

from app import db, message_deliveries, tg_bridge, tg_project_channels as channels
from app.session import AgentSession


@pytest.fixture
def project(monkeypatch, tmp_path):
    db.init_db()
    group = -1000000023401
    binding = channels.Binding(
        session_id=uuid.uuid4(), scope=str(tmp_path), chat_id=group, thread_id=98,
        owner_id=10001, operators={"Оператор": 10002}, label="Выставка",
        enabled_after=100, targets={"stand": "Стенд"},
        symptoms={"offline": "не отвечает"}, statuses={"checking": "Идёт проверка."},
    )
    config = tmp_path / "project-channels.json"
    config.write_text(json.dumps([binding.model_dump(mode="json")]))
    monkeypatch.setattr(channels, "BINDINGS_PATH", config)
    db.save_session(AgentSession(
        id=str(binding.session_id), name="project-orchestrator", scope=str(tmp_path),
        cwd=str(tmp_path), is_orchestrator=True,
    )._to_db_dict())
    monkeypatch.setattr(message_deliveries, "ensure_target_runner", lambda _sid: None)
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda: None)
    roles = {
        binding.owner_id: "creator", binding.operators["Оператор"]: "member", 99: "administrator",
    }
    bot = NS(
        me=AsyncMock(return_value=NS(id=99, is_bot=True)),
        get_chat=AsyncMock(return_value=NS(
            id=group, type="supergroup", is_forum=True, username=None,
            active_usernames=[], linked_chat_id=None,
        )),
        get_chat_member_count=AsyncMock(return_value=3),
        get_chat_member=AsyncMock(side_effect=lambda chat, user: NS(
            status=roles[user], user=NS(id=user, is_bot=(user == 99)),
        )),
        send_message=AsyncMock(),
    )
    bridge_config = {"group_id": -2000, "topics": {"private": 98},
                     "mirrors": {"unrelated": {"chat_id": -3000, "topic_id": 98}}}
    monkeypatch.setattr(tg_bridge, "bot", bot)
    monkeypatch.setattr(tg_bridge, "config", bridge_config)
    return binding, bot, config


def _message(binding, **updates):
    args = {
        "chat": {"id": binding.chat_id, "type": "supergroup", "title": "test"},
        "message_thread_id": binding.thread_id, "is_topic_message": True,
        "from": {"id": binding.operators["Оператор"], "first_name": "Untrusted display name",
                 "is_bot": False},
        "message_id": 12,
        "date": datetime.fromtimestamp(101, timezone.utc),
        "text": "/project report stand offline",
        **updates,
    }
    return Message.model_validate(args)


@pytest.mark.asyncio
async def test_topic_report_is_attributed_and_deduplicated(project):
    binding, bot, _ = project
    legacy = AsyncMock()
    for _ in range(2):
        await tg_bridge.route_project_channel_message(legacy, _message(binding), {})
    legacy.assert_not_awaited()
    with db._conn() as conn:
        rows = conn.execute("SELECT * FROM message_deliveries").fetchall()
    assert len(rows) == 1
    assert rows[0]["target_session_id"] == str(binding.session_id)
    assert rows[0]["origin"] == "platform"
    assert rows[0]["source_name"] == "Оператор"
    assert "не отвечает" in rows[0]["message"]
    assert "Untrusted display name" not in rows[0]["message"]
    assert bot.send_message.await_count == 2
    for call in bot.send_message.await_args_list:
        assert call.args[0] == binding.chat_id
        assert call.kwargs["message_thread_id"] == binding.thread_id
        assert call.kwargs["protect_content"] is True
        assert "Оператор" in call.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", [
    "outside", "neighbor", "anonymous", "old", "forward", "arbitrary", "privileged", "file",
])
async def test_delegated_topic_rejects_without_falling_through(project, variant):
    binding, bot, _ = project
    changes = {
        "outside": {"from": {"id": 7777, "first_name": "Оператор", "is_bot": False}},
        "neighbor": {"message_thread_id": binding.thread_id + 1},
        "anonymous": {"sender_chat": {"id": binding.chat_id, "type": "supergroup"}},
        "old": {"date": datetime.fromtimestamp(99, timezone.utc)},
        "forward": {"forward_origin": {"type": "hidden_user", "date": 100, "sender_user_name": "Owner"}},
        "arbitrary": {"text": "/project report stand run arbitrary command"},
        "privileged": {"text": "/restart"},
        "file": {"text": None, "document": {"file_id": "private", "file_unique_id": "an-id"}},
    }[variant]
    legacy = AsyncMock()
    await tg_bridge.route_project_channel_message(legacy, _message(binding, **changes), {})
    legacy.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM message_deliveries").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_delegated_identity_cannot_use_owner_topic_or_callbacks(project):
    binding, bot, _ = project
    legacy = AsyncMock()
    private = {"id": tg_bridge.config["group_id"], "type": "supergroup"}
    message = _message(binding, chat=private, text="/restart")
    await tg_bridge.route_project_channel_message(legacy, message, {})
    await tg_bridge.isolate_project_channel_callbacks(
        legacy, NS(message=message, from_user=message.from_user), {},
    )
    bot.send_message.assert_not_awaited()
    legacy.assert_not_awaited()


@pytest.mark.asyncio
async def test_unapproved_membership_prevents_ingress_and_egress(project):
    binding, bot, _ = project
    bot.get_chat_member_count.return_value = 4
    await channels.handle_message(_message(binding), binding, bot, tg_bridge.config)
    with pytest.raises(ValueError, match="group is unavailable"):
        await channels.publish_status(binding, bot, tg_bridge.config, "checking", None, None)
    bot.send_message.assert_not_awaited()
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM message_deliveries").fetchone()[0] == 0


def test_only_exact_session_can_publish_and_it_cannot_override_destination(project, monkeypatch):
    from app.main import app
    from app.mcp_proof import issue_mcp_proof

    binding, bot, _ = project
    token = uuid.uuid4().hex
    monkeypatch.setenv("INTERNAL_TOKEN", token)
    client = TestClient(app)
    scoped_id = str(binding.session_id)
    neighbor = str(uuid.uuid4())
    path = "/api/tg/project-status"

    def send(sid, proof, payload=None):
        return client.post(path, json=payload or {"status": "checking"}, headers={
            "Authorization": f"Bearer {token}", "X-Orchestra-Session-Id": sid,
            "X-Orchestra-Mcp-Proof": proof,
        })

    assert send(neighbor, issue_mcp_proof(neighbor)).status_code in (401, 403)
    assert send(scoped_id, issue_mcp_proof(neighbor)).status_code in (401, 403)
    assert send(scoped_id, issue_mcp_proof(scoped_id), {"status": "checking", "chat_id": 1}).status_code == 422
    assert send(scoped_id, issue_mcp_proof(scoped_id), {"status": "checking", "incident": 500}).status_code == 409
    bot.send_message.assert_not_awaited()
    response = send(scoped_id, issue_mcp_proof(scoped_id), {"status": "checking", "address": "Оператор"})
    assert response.json() == {"ok": True}
    call = bot.send_message.await_args
    assert call.args[0] == binding.chat_id
    assert call.kwargs["message_thread_id"] == binding.thread_id
    assert call.kwargs["entities"][0].url == f"tg://user?id={binding.operators['Оператор']}"
    assert db.kv_get(binding.principal).endswith("Идёт проверка.")


@pytest.mark.asyncio
async def test_any_current_group_member_can_report_and_receive_an_addressed_reply(project):
    original, bot, path = project
    binding = original.model_copy(update={"access_mode": "members", "operators": {}})
    path.write_text(json.dumps([binding.model_dump(mode="json")]))
    enrolled, departed = 10003, 10004
    roles = {99: "administrator", binding.owner_id: "creator", enrolled: "member", departed: "left"}
    bot.get_chat_member.side_effect = lambda chat, user: NS(
        status=roles[user], user=NS(id=user, is_bot=(user == 99)),
    )
    bot.get_chat_member_count.return_value = 4
    legacy = AsyncMock()
    for actor in (enrolled, departed):
        await tg_bridge.route_project_channel_message(legacy, _message(
            original, text="An ordinary message that must stay in Telegram",
            **{"from": {"id": actor, "first_name": "Unverified label", "is_bot": False}},
        ), {})
    legacy.assert_not_awaited()
    with db._conn() as conn:
        rows = conn.execute("SELECT * FROM message_deliveries").fetchall()
    assert len(rows) == 1
    assert str(enrolled) in rows[0]["source_name"]
    assert "An ordinary message" not in rows[0]["message"]
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.kwargs["reply_parameters"].message_id == 12
    await channels.publish_status(binding, bot, tg_bridge.config, "checking", 12, None)
    assert bot.send_message.await_args.args[0] == binding.chat_id
    assert bot.send_message.await_args.kwargs["message_thread_id"] == binding.thread_id
    assert bot.send_message.await_args.kwargs["reply_parameters"].message_id == 12


@pytest.mark.asyncio
async def test_owner_message_enters_same_session_as_normal_text_without_ticket_ack(project):
    original, bot, path = project
    binding = original.model_copy(update={"mirror_from_log_id": 0})
    path.write_text(json.dumps([binding.model_dump(mode="json")]))
    owner = {"id": binding.owner_id, "first_name": "owner", "is_bot": False}
    await tg_bridge.route_project_channel_message(
        AsyncMock(), _message(original, text="ау", **{"from": owner}), {},
    )
    with db._conn() as conn:
        row = conn.execute("SELECT * FROM message_deliveries").fetchone()
    assert row["target_session_id"] == str(binding.session_id)
    assert row["origin"] == "user"
    assert row["message"] == "ау"
    assert json.loads(row["origin_detail"])["subtype"] == channels.OWNER_PROVENANCE
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_relay_starts_at_opt_in_and_is_scoped_and_redacted(project, monkeypatch):
    original, bot, path = project
    sid = str(original.session_id)
    now = datetime.now(timezone.utc)
    db.add_log(sid, now, "text", "старый личный текст")
    with db._conn() as conn:
        floor = conn.execute("SELECT MAX(id) FROM logs WHERE session_id=?", (sid,)).fetchone()[0]
    binding = original.model_copy(update={"mirror_from_log_id": floor})
    path.write_text(json.dumps([binding.model_dump(mode="json")]))
    secret = uuid.uuid4().hex
    monkeypatch.setattr(channels, "literal_rules", lambda scope: [("test", secret)])
    db.add_log(sid, now, "user_message", "Проверим площадку",
               provenance=channels.MessageProvenance(origin="user", senders=("user",)))
    db.add_log(sid, now, "user_message", "уже видно в проектной группе",
               provenance=channels.MessageProvenance(origin="user", senders=("user",),
                                                     subtype=channels.OWNER_PROVENANCE))
    db.add_log(sid, now, "text", "[[ORCHESTRA:SILENT_TURN]]")
    db.add_log(sid, now, "tool_result", "вывод команды")
    db.add_log(sid, now, "text", f"Ответ {secret} и [photo: /data/uploads/image.png]")
    db.add_log(sid, now, "text", "сводка из соседнего проекта",
               provenance=channels.MessageProvenance(origin="agent", senders=("another-agent",), subtype="http_send"))
    another = AgentSession(id=str(uuid.uuid4()), name="another", scope=original.scope,
                           cwd=original.scope, is_orchestrator=True)
    db.save_session(another._to_db_dict())
    db.add_log(another.id, now, "text", "сообщение другого оркестратора")

    def formatter(text):
        return [(text, None)]

    await channels.relay_project_text(bot, binding, tg_bridge.config, formatter)
    await channels.relay_project_text(bot, binding, tg_bridge.config, formatter)
    calls = bot.send_message.await_args_list
    assert [call.args[1] for call in calls] == [
        "👤\nПроверим площадку",
        "💬\n[[ORCHESTRA:SILENT_TURN]]",
        "💬\nОтвет [redacted] и [Вложение в личной переписке]",
    ]
    assert all(call.args[0] == binding.chat_id and call.kwargs["message_thread_id"] == binding.thread_id
               and call.kwargs["protect_content"] is True for call in calls)


def test_session_binding_import_skips_heavy_bot_and_db_modules():
    import subprocess, sys
    code = (
        "import sys; "
        "from app.tg_project_channels import session_binding; "
        "assert 'aiogram' not in sys.modules, 'aiogram imported on session_binding'; "
        "assert 'app.message_deliveries' not in sys.modules, 'message_deliveries imported on session_binding'; "
        "assert 'app.db' not in sys.modules, 'app.db imported on session_binding'"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout
