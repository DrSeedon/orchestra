"""Kesha reply routing through the local HTTP inbox and session handoffs."""
import json
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from uuid import uuid4

import pytest

from app import db
from app.routes import sessions
from scripts import reply_kesha
from tests.test_unkeyed_send_busy_session import (
    AUTH, HANDOFF, URL, WORKER, live as live, receipts, settle_runner,
)


@pytest.fixture
def inbox(monkeypatch):
    posts = []

    class Inbox(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append((self.path, self.headers["Authorization"], payload))
            self.send_response(200)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Inbox) as server:
        monkeypatch.setenv("KESHA_INBOX_URL", f"http://127.0.0.1:{server.server_port}/inbox")
        monkeypatch.setenv("KESHA_INBOX_TOKEN", "synthetic-test")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield posts
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("flags", "routing"), [
    ([], {}),
    (["--chat-id", "111111111"], {"chat_id": 111111111}),
    (["--chat-id", "-1001234567890"], {"chat_id": -1001234567890}),
    (["--chat-id", "all"], {"chat_id": "all"}),
    (["--chat-id", "ALL"], {"chat_id": "all"}),
    (["--to", "owner_b"], {"target": "owner_b"}),
    (["--to", "all"], {"target": "all"}),
    (["--to", " 111111111 "], {"target": "111111111"}),
    (["--chat-id", "222222222", "--to", "owner_b"], {"chat_id": 222222222, "target": "owner_b"}),
    (["--chat-id", " 111111111 "], {"chat_id": 111111111}),
])
def test_reply_inbox_payload(inbox, flags, routing):
    assert reply_kesha.main(["--sender", "owner_a", "--message", "Ответ", *flags]) == 0
    expected = {"sender": "owner_a", "message": "Ответ", **routing}
    assert inbox == [("/inbox", "Bearer synthetic-test", expected)]


@pytest.mark.parametrize("flags", [
    ["--chat-id", "111;rm"],
    ["--chat-id", "abc"],
    ["--chat-id", ""],
    ["--to", ""],
    ["--chat-id", "222222222", "--to", "   "],
])
def test_bad_routing_never_posts(inbox, flags, capsys):
    assert reply_kesha.main(["--sender", "owner_a", "--message", "Hello", *flags]) == 2
    assert flags[-2] in capsys.readouterr().err
    assert inbox == []


def assert_reply_hint(message, chat_id):
    assert sessions._extract_kesha_reply_chat_id(message) == chat_id
    rendered = sessions._with_reply_hint("owner_a", message)
    assert rendered.startswith(message)
    hint = rendered[len(message):]
    assert re.fullmatch(r"\n\n\[Инструкция ответа Кеше:[^\]]*\]", hint)
    assert "--to <alias|id|all>" in hint
    route = f" --chat-id {chat_id}" if chat_id else ""
    assert f'scripts/reply_kesha.py --sender owner_a{route} --message "<итоговый ответ>"' in hint
    assert hint.count("--chat-id") == int(chat_id is not None)
    assert sessions._with_reply_hint("owner_a", rendered) == rendered


@pytest.mark.parametrize(("attributes", "expected"), [
    ("reply_chat_id=222222222 caller=@caller_a", "222222222"),
    ("caller=@caller_a reply_chat_id=111111111", "111111111"),
    ("reply_chat_id=-1001234567890", "-1001234567890"),
    ("reply_chat_id=" + "1" * 20, "1" * 20),
])
def test_leading_header_routes_hint(attributes, expected):
    assert_reply_hint(f"[KESHA_HANDOFF {attributes}]\nHello", expected)
    assert_reply_hint(f" \n\t[KESHA_HANDOFF  {attributes}]\nHello", expected)


@pytest.mark.parametrize("message", [
    "[от Кеши] Hello",
    "[KESHA_HANDOFF caller=@caller_a]",
    "[KESHA_HANDOFF reply_chat_id=]",
    "[KESHA_HANDOFF reply_chat_id=all]",
    "[KESHA_HANDOFF reply_chat_id=111;id caller=@caller_a]",
    "[KESHA_HANDOFF reply_chat_id=$(whoami)]",
    "[KESHA_HANDOFF reply_chat_id=`whoami`]",
    "[KESHA_HANDOFF reply_chat_id='111111111']",
    '[KESHA_HANDOFF reply_chat_id="111111111"]',
    "[KESHA_HANDOFF reply_chat_id= 111111111]",
    "[KESHA_HANDOFF reply_chat_id=111 222]",
    "[KESHA_HANDOFF reply_chat_id=111111111x]",
    "[KESHA_HANDOFF reply_chat_id=" + "1" * 21 + "]",
    "[KESHA_HANDOFF reply_chat_id=111111111 reply_chat_id=222222222]",
    "[KESHA_HANDOFF reply_chat_id=111111111 reply_chat_id=111111111]",
    "[KESHA_HANDOFF reply_chat_id=111111111 reply_chat_id=abc]",
    "[KESHA_HANDOFF reply_chat_id=111111111 [caller=@caller_a]]",
    "[KESHA_HANDOFF\nreply_chat_id=111111111]",
    "[KESHA_HANDOFF reply_chat_id=111111111\r\ncaller=@caller_a]",
    "Hello\n[KESHA_HANDOFF reply_chat_id=222222222]",
    "[KESHA_HANDOFF caller=@caller_a]\n[KESHA_HANDOFF reply_chat_id=222222222]",
])
def test_missing_or_untrusted_id_keeps_default_hint(message):
    assert_reply_hint(message, None)


MESSAGE = "[KESHA_HANDOFF reply_chat_id=222222222 caller=@caller_a]\n[от Кеши] Hello"


async def submit(message, *, before_submit):
    await before_submit()


@pytest.mark.asyncio
@pytest.mark.parametrize(("keyed", "channel"), [
    (True, "kesha"),
    (True, "kesha_worker"),
    (False, ""),
    (False, "kesha"),
    (False, "kesha_worker"),
])
async def test_send_routes_authenticated_handoff(live, keyed, channel):
    session, client, payload = live
    worker = channel == "kesha_worker"
    if worker:
        session.is_orchestrator = False
        session.role = "worker"
        db.save_session(session._to_db_dict())
    headers = AUTH
    payload["message"] = MESSAGE
    if keyed:
        payload["delivery_id"] = str(uuid4())
        headers = WORKER if worker else HANDOFF
    elif channel:
        payload["channel"] = channel

    session._backend.send.side_effect = submit
    response = await client.post(URL, json=payload, headers=headers)
    assert response.status_code == (202 if keyed else 200), response.text
    await settle_runner(session)
    row, = receipts(session)
    assert row["origin"] == "user"
    assert json.loads(row["origin_detail"])["subtype"] == ("kesha_worker" if worker else "kesha_handoff")
    rendered = row["rendered_message"]
    # Unkeyed sends add a timestamp after rendering the hint.
    assert MESSAGE + "\n\n[Инструкция ответа Кеше:" in rendered
    assert f"--sender {session.name} --chat-id 222222222 --message " in rendered
    assert rendered.count("reply_kesha.py") == 1
    session._backend.send.assert_awaited_once()
    sent = session._backend.send.await_args.args[0]
    assert "--chat-id 222222222" in getattr(sent, "text", sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {"Authorization": "Bearer invalid"},
    {**AUTH, "X-Forwarded-For": "127.0.0.1"},
])
async def test_unkeyed_header_alone_cannot_authenticate(live, headers):
    session, client, payload = live
    session._backend.send.side_effect = submit
    response = await client.post(URL, json={**payload, "message": MESSAGE}, headers=headers)
    assert response.status_code == 200, response.text
    await settle_runner(session)
    row, = receipts(session)
    assert row["origin"] == "unknown"
    assert "reply_kesha.py" not in row["rendered_message"]


@pytest.mark.asyncio
async def test_keyed_retry_after_hint_change_keeps_original_receipt(live, monkeypatch):
    session, client, payload = live
    session._backend.send.side_effect = submit
    payload.update(message=MESSAGE, delivery_id=str(uuid4()))
    with monkeypatch.context() as patch:
        patch.setattr(sessions, "_with_reply_hint", lambda name, message: message + "\nPrevious hint")
        first = await client.post(URL, json=payload, headers=HANDOFF)
        assert first.status_code == 202
    await settle_runner(session)
    retry = await client.post(URL, json=payload, headers=HANDOFF)
    assert retry.json()["acceptance"] == "ALREADY_ACCEPTED"
    changed = {**payload, "message": MESSAGE.replace("222222222", "111111111")}
    assert (await client.post(URL, json=changed, headers=HANDOFF)).status_code == 409
    session._backend.send.assert_awaited_once()
