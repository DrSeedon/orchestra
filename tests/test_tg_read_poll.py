"""Offline inbox polling through the HTTP boundary and the real SQLite receipt ledger."""
import asyncio
import json
import os
import shlex
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from app import auth, db, tg_bridge, tg_read_poll as poll, tg_read_registry as reads, tg_read_sync as sync
from app.routes import system
from tests.test_message_delivery_receipts_380 import _session_record
from tests.test_tg_read_delivery import EVENT, accept, files, parts, stream, world  # noqa: F401
from tests.test_tg_read_registry import DEST, ledger, log  # noqa: F401
from tests.test_tg_read_sync import _until

CHAT = -77
A = ("a", CHAT, 9)
B = ("b", CHAT, 10)
ACTIVE = {"X-Dashboard-Active": "1"}
URL = "/api/orchestrators"
CMD = "ORCHESTRA_TG_READ_POLL_CMD"
WRITE = "ORCHESTRA_TG_READ_SYNC_CMD"
pytestmark = pytest.mark.asyncio

_FAKE = r"""
import json, os, sys, time
from pathlib import Path
assert set(os.environ) <= {"LANG", "PATH", "LC_ALL", "LC_CTYPE"}
root = Path(sys.argv[1])
raw = sys.stdin.buffer.read()
assert raw.count(b"\n") == 1 and raw.endswith(b"\n")
body = json.loads(raw.decode("utf-8"))
assert body["chat_id"] == -77
if "topic_ids" in body:
    assert set(body) == {"chat_id", "topic_ids"}
    assert all(type(i) is int and i > 1 for i in body["topic_ids"])
else:
    assert set(body) == {"chat_id", "topic_id", "read_max_id"}
with (root / "calls").open("a") as out:
    print(json.dumps([os.getpid(), body]), file=out)
reply, rc, hold = json.loads((root / "action").read_text())
while hold and not (root / "release").exists():
    time.sleep(.01)
print("private-stderr", file=sys.stderr)
print(reply)
sys.exit(rc)
"""


def item(read, top=300, unread=0):
    return {"read_inbox_max_id": read, "top_message": top, "unread_count": unread}


def ok(*values):
    return {"ok": True, "topics": {str(9+i): item(n) for i, n in enumerate(values)}}


def add(dest=A, kind="text"):
    return db.add_log(dest[0], datetime.now(timezone.utc), kind, "example")


async def receipt(log_id, *mids, dest=A, finish=True, **kwargs):
    delivery = reads.Delivery(dest, log_id, **kwargs)
    await delivery.begin()
    for mid in mids:
        await delivery.part(SimpleNamespace(message_id=mid), "text")
    if finish:
        await delivery.finish()
    return delivery


@pytest_asyncio.fixture
async def web(tmp_path, monkeypatch):
    from app.main import app
    from app.deps import manager

    monkeypatch.setattr(manager, "sessions", {})
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "example.db")
    monkeypatch.setattr(tg_bridge, "config", {"group_id": CHAT, "topics": {"a": 9, "b": 10}})
    db.init_db()
    for name in ("a", "b"):
        db.save_session(_session_record(session_id=name, name=name, scope="/" + name, role="orchestrator"))
    script = tmp_path / "fake private helper.py"
    script.write_text(_FAKE)
    command = shlex.join([sys.executable, "-I", str(script), str(tmp_path)])
    for key in (WRITE, "ORCHESTRA_TG_READ_SYNC_TOPICS"):
        monkeypatch.delenv(key, raising=False)
    for k, v in {CMD: command, "DASHBOARD_USER": "sample", "DASHBOARD_PASSWORD": "sample-pass",
                 "OWNER_MODE": "1", "INTERNAL_TOKEN": "synthetic-bearer"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sync, "_DISPATCH_SPACING", 0)

    def action(reply, rc=0, hold=False):
        stdout = reply if isinstance(reply, str) else json.dumps(reply)
        (tmp_path / "action").write_text(json.dumps([stdout, rc, hold]))

    def calls():
        path = tmp_path / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://dashboard.example.test") as client:
        client.cookies.set("session", auth.create_session("sample"))
        try:
            yield SimpleNamespace(client=client, action=action, calls=calls, command=command,
                                  release=lambda: (tmp_path / "release").touch())
        finally:
            await sync.shutdown()


async def refresh(web, headers=None):
    response = await web.client.get(URL, headers=ACTIVE if headers is None else headers)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return {row["name"]: row["tg_read_log_id"] for row in response.json()}


async def test_batch_coalesces_returns_previous_then_reads_poll_only(web, monkeypatch):
    assert not sync.enabled() and reads.primary_topic("a") == A[1:]
    html = (await web.client.get("/")).text
    assert 'name="tg-read-poll"' in html and 'name="tg-read-sync"' not in html
    assert "fake private helper" not in html
    a, b = add(), add(B)
    await receipt(a, 100, 103)
    await receipt(b, 101, dest=B)
    reads.save_state(*A[1:], marked_id=103)
    web.action(ok(103, 101), hold=True)
    results = await asyncio.wait_for(asyncio.gather(*(refresh(web) for _ in range(3))), 3)
    assert results == [{"a": 0, "b": 0}] * 3
    await _until(web.calls)
    assert [body for _, body in web.calls()] == [{"chat_id": CHAT, "topic_ids": [9, 10]}]
    web.release()
    await poll._task
    assert await refresh(web) == {"a": a, "b": b}
    assert [reads.read_state(*dest[1:]) for dest in (A, B)] == [(103, 0), (0, 0)]
    assert not sync._pending and not sync._task
    await sync.shutdown()
    await refresh(web)
    assert poll._task is None
    await receipt(add(), 105)
    await refresh(web)
    await poll._task
    assert len(web.calls()) == 1


async def test_no_idle_unregistered_hidden_bearer_or_ambiguous_request(web, monkeypatch):
    await refresh(web)
    log = add()
    await refresh(web)
    await receipt(log, 100)
    assert await system.list_orchestrators()
    await refresh(web, {})
    await refresh(web, {"X-Dashboard-Active": "0"})
    await refresh(web, {**ACTIVE, "Authorization": "Bearer synthetic-bearer"})
    monkeypatch.setenv("OWNER_MODE", "0")
    await refresh(web)
    monkeypatch.setenv("OWNER_MODE", "1")
    for value in ("10", "9,1", "bad"):
        monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_TOPICS", value)
        await refresh(web)
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_TOPICS", "")
    for config in ({"topics": {"a": 1}}, {"topics": {"b": 9, "a": 9}}, {"topics": {}},
                   {"topics": {"a": 9}, "mirrors": {"other": {"chat_id": CHAT, "topic_id": 9}}}):
        with monkeypatch.context() as patch:
            patch.setattr(tg_bridge, "config", {"group_id": CHAT, **config})
            await refresh(web)
    monkeypatch.delenv(CMD)
    await refresh(web)
    assert not reads.configured()
    monkeypatch.setenv(CMD, web.command)
    web.client.cookies.clear()
    assert (await web.client.get(URL, headers=ACTIVE)).status_code == 401
    await refresh(web, {**ACTIVE, "Authorization": "Bearer synthetic-bearer"})
    monkeypatch.delenv("DASHBOARD_USER")
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    await refresh(web)
    assert poll._task is None and not web.calls()


async def test_missing_earlier_text_and_all_grouped_parts_even_after_web_mark(web):
    history = add()
    await reads.checkpoint(A, history, recover=True)
    first, missing, newer = add(), add(), add()
    await receipt(first, 101, 105)
    await receipt(newer, 107, 109)
    notice = await receipt(add(kind="status"), 110, 117, ack_id=first, finish=False)
    reads.save_state(*A[1:], marked_id=200)
    target = poll.Target("a", "/a", A, newer)

    async def apply(mid, top=300):
        poll._apply([target], {"9": item(mid, top)})
        return (await refresh(web, {}))["a"]

    assert await apply(115) == 0
    await notice.finish()
    assert await apply(116) == 0
    assert await apply(117) == first
    pending = await receipt(missing, 121, finish=False)
    assert await apply(121) == first
    await pending.finish()
    await receipt(add(kind="status"), 125, ack_id=first)
    assert await apply(123) == first
    assert await apply(125, 299) == first
    assert await apply(125) == newer
    assert await apply(90) == newer
    assert reads.read_state(*A[1:]) == (200, 0)


async def test_files_unbound_and_page_cut(web, monkeypatch):
    tool = add(kind="tool_result")
    answer = add()
    await receipt(tool, 80, source="file:one")
    await receipt(tool, 85, source="file:two")
    await receipt(answer, 81)
    await receipt(add(kind="status"), 90, ack_id=answer)
    target = poll.Target("a", "/a", A, answer)
    monkeypatch.setattr(reads, "_MAX_WINDOW", 3)
    for mid in (82, 85, 89):
        poll._apply([target], {"9": item(mid)})
        assert (await refresh(web, {}))["a"] == 0
    poll._apply([target], {"9": item(90)})
    assert (await refresh(web, {}))["a"] == answer
    await receipt(0, 92, dest=("", CHAT, 9), source="unbound:unknown")
    latest = add()
    await receipt(latest, 93)
    poll._apply([poll.Target("a", "/a", A, latest)], {"9": item(93)})
    assert (await refresh(web, {}))["a"] == answer


@pytest.mark.parametrize("change", ["topic", "archive", "session", "newer", "late"])
async def test_revalidate_after_await(web, change):
    first = add()
    await receipt(first, 80)
    web.action(ok(100), hold=True)
    await refresh(web)
    await _until(web.calls)
    if change == "topic":
        tg_bridge.config["topics"]["a"] = 20
    elif change == "archive":
        with db._conn() as c:
            c.execute("UPDATE sessions SET status='archived' WHERE id='a'")
    elif change == "session":
        from app.deps import manager
        manager.sessions["a"] = SimpleNamespace(id="new", scope="/a", name="a", status="idle")
    elif change == "newer":
        await receipt(add(), 99)
    else:
        await receipt(add(kind="status"), 105, ack_id=first)
    web.release()
    await poll._task
    with db._conn() as c:
        actual = c.execute("SELECT COALESCE(MAX(tg_read_log_id),0) FROM tg_read_inbox").fetchone()[0]
    assert actual == (first if change == "newer" else 0)


@pytest.mark.parametrize(("reply", "rc"), [
    ("private-bad-json", 0), (ok(90), 3), ({"ok": 1, "topics": {"9": item(90)}}, 0),
    ({"ok": True, "topics": {}}, 0), (ok(90, 91), 0), (ok(True), 0), (ok(-1), 0),
    (ok(301), 0), (ok(0), 0), ({"ok": True, "topics": {"9": item(90, 91, 2)}}, 0),
    ({"ok": True, "topics": {"9": item(90, 100, False)}}, 0),
    ({"ok": True, "topics": {"9": {**item(90), "error": "failure"}}}, 0),
    ('{"ok":false,"ok":true,"topics":{"9":{"read_inbox_max_id":90,"top_message":90,"unread_count":0}}}', 0),
    ("x" * (poll._MAX_STDOUT + 1), 0),
], ids=lambda v: "oversize" if isinstance(v, str) and len(v) > 1000 else None)
async def test_invalid_or_insufficient_batch_never_marks_and_still_rate_limited(web, reply, rc, caplog):
    await receipt(add(), 80)
    web.action(reply, rc)
    await refresh(web)
    await poll._task
    web.action(ok(100))
    assert (await refresh(web))["a"] == 0
    assert len(web.calls()) == 1
    assert not any(key in caplog.text for key in ("private-stderr", "private-bad-json", "fake private helper"))


async def test_timeout_shutdown_and_rate_persistence(web, monkeypatch):
    await receipt(add(), 80)
    web.action(ok(100), hold=True)
    monkeypatch.setattr(sync, "_HELPER_TIMEOUT", .35)
    await refresh(web)
    await poll._task
    with pytest.raises(ProcessLookupError):
        os.kill(web.calls()[0][0], 0)
    await sync.shutdown()
    assert (await refresh(web))["a"] == 0
    await poll._task
    assert len(web.calls()) == 1
    with db._conn() as c:
        c.execute("UPDATE tg_read_poll_clock SET next_at=0")
    await refresh(web)
    await _until(lambda: len(web.calls()) == 2)
    await sync.shutdown()
    with pytest.raises(ProcessLookupError):
        os.kill(web.calls()[1][0], 0)


@pytest.mark.parametrize("write_first", [False, True])
async def test_shared_serialization_and_persisted_flood_even_nonzero(web, monkeypatch, write_first):
    monkeypatch.setenv(WRITE, web.command)
    a, b = add(), add(B)
    await receipt(a, 82)
    await receipt(b, 81, dest=B)
    web.action({"ok": False, "retry_after": 120}, 7, hold=True)

    def write():
        sync.submit("b", "b", *B[1:], b)

    if write_first:
        write()
        await _until(web.calls)
        await refresh(web)
        assert poll._task is None
    else:
        await refresh(web)
        await _until(web.calls)
        write()
    web.release()
    await _until(lambda: reads.global_retry_not_before() > time.time())
    await sync.shutdown()
    with db._conn() as c:
        c.execute("UPDATE tg_read_poll_clock SET next_at=0")
    if write_first:
        await refresh(web)
        await poll._task
    else:
        write()
        await _until(lambda: sync._flood_until > time.time())
    assert len(web.calls()) == 1
    assert reads.read_state(*B[1:])[0] == 0


async def test_upgrade_preserves_phase_one_marks_and_excludes_prior_history(web):
    from pathlib import Path

    # Create the pre-inbox schema in the fixture's isolated directory.
    old = db.DB_PATH.with_name("upgrade.db")
    schema = Path(db.__file__).with_name("schema.sql").read_text().split("-- Inbox evidence")[0]
    with db._conn(old) as c:
        c.executescript(schema)
        c.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
        c.execute("INSERT INTO tg_read_state VALUES(-77,9,65,123.5)")
    db.init_db(old)
    db.init_db(old)
    with db._conn(old) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert tuple(c.execute("SELECT * FROM tg_read_state").fetchone()) == (CHAT, 9, 65, 123.5)
        assert not c.execute("SELECT * FROM tg_read_inbox").fetchall()
        assert not c.execute("SELECT * FROM tg_read_poll_clock").fetchall()

    old_text = add()
    await reads.checkpoint(A, old_text, recover=True)
    await refresh(web)
    assert poll._task is None
    gap, latest = add(), add()
    await receipt(latest, 80)
    target = poll.Target("a", "/a", A, latest)
    poll._apply([target], {"9": item(100)})
    assert (await refresh(web, {}))["a"] == 0
    await receipt(gap, 81)
    poll._apply([target], {"9": item(100)})
    assert (await refresh(web, {}))["a"] == latest


async def test_partial_batch_error_rejects_all_then_fresh_demand_after_deadline(web, monkeypatch):
    first, second = add(), add(B)
    await receipt(first, 9)
    await receipt(second, 10, dest=B)
    web.action({"ok": True, "topics": {"9": item(12), "10": {"error": "failed"}}})
    await refresh(web)
    await poll._task
    assert await refresh(web) == {"a": 0, "b": 0}
    assert len(web.calls()) == 1
    with db._conn() as c:
        assert 55 < c.execute("SELECT next_at FROM tg_read_poll_clock").fetchone()[0] - time.time() <= 60
        c.execute("UPDATE tg_read_poll_clock SET next_at=0")
    monkeypatch.setattr(poll, "_next_poll", 0)
    web.action(ok(12, 12))
    await refresh(web, {})
    assert len(web.calls()) == 1
    await refresh(web)
    await poll._task
    assert await refresh(web) == {"a": first, "b": second}
    assert len(web.calls()) == 2


async def test_real_stream_teaser_document_notice_and_late_album(world, tmp_path, monkeypatch):
    from app.deps import manager

    monkeypatch.setattr(manager, "sessions", {})
    monkeypatch.delenv(WRITE)
    monkeypatch.setenv(CMD, "synthetic")
    monkeypatch.setattr(tg_bridge, "TG_MAX_INLINE_CHUNKS", 1)
    await accept(tmp_path, album=True)
    log("tool_result", f"Files accepted; event_id={EVENT}; state=QUEUED.",
        tool_name="mcp__orchestra__send_files")
    log("tool", 'mcp__orchestra__notify_user: {"reason":"check"}', tool_use_id="c")
    answer = log("text", "z" * 12000)
    log("status", "turn ended")
    await stream(monkeypatch)
    assert {"teaser", "document", "anchor", "notify"} <= {kind for _, kind in parts()}
    target = poll.Target("agent", "/scope", DEST, answer)

    def cursor(mid):
        poll._apply([target], {"9": item(mid, 800)})
        with db._conn() as c:
            return poll._cursor(c, target)

    assert cursor(max(mid for mid, _ in parts())) == 0
    await files.run_chat_deliveries(CHAT)
    album = [mid for mid, kind in parts() if kind == "file"]
    assert len(album) == 3
    assert cursor(max(album) - 1) == 0
    assert cursor(max(album)) == answer
    assert reads.read_state(*DEST[1:]) == (0, 0)
