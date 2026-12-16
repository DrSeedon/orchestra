"""Offline subprocess, dispatcher and browser-authenticated read acknowledgement."""

import asyncio
import json
import os
import shlex
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app import db, tg_read_sync
from app.auth import create_csrf_token, create_session

CHAT = -123456
FIRST = (CHAT, 20)
SECOND = (CHAT, 21)
SCOPE = "/example/project"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

_HELPER = """\
import json, os, sys, time
from pathlib import Path

assert len(sys.argv) == 2 and "TEST_HELPER_PRIVATE" not in os.environ
root = Path(sys.argv[1])
raw = sys.stdin.buffer.read()
assert raw.endswith(b"\\n") and raw.count(b"\\n") == 1
request = json.loads(raw.decode("utf-8"))
assert set(request) == {"chat_id", "topic_id", "read_max_id"}
assert all(type(value) is int for value in request.values())
assert request["chat_id"] < 0 and request["topic_id"] > 1 and request["read_max_id"] > 0
record = root / "invocations"
index = len(record.read_text().splitlines()) if record.exists() else 0
with record.open("a") as out:
    out.write(json.dumps({**request, "pid": os.getpid(), "at": time.time()}) + "\\n")
script = json.loads((root / "script.json").read_text())
action = script[min(index, len(script) - 1)]
if action.get("gate"):
    while not (root / "release").exists():
        time.sleep(0.01)
if action.get("sleep"):
    time.sleep(action["sleep"])
print(action.get("stderr", ""), file=sys.stderr)
sys.stdout.buffer.write(action["stdout"].encode("utf-8"))
sys.exit(action.get("rc", 0))
"""


@pytest.fixture
def helper(tmp_path, monkeypatch):
    script = tmp_path / "fake helper.py"
    script.write_text(_HELPER, encoding="utf-8")
    argv = [sys.executable, "-I", str(script), str(tmp_path)]
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", shlex.join(argv))
    monkeypatch.setenv("TEST_HELPER_PRIVATE", "synthetic-private-value")

    def actions(*values):
        (tmp_path / "script.json").write_text(json.dumps(values), encoding="utf-8")

    def calls():
        file = tmp_path / "invocations"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    actions({"stdout": '{"ok":true}'})
    return SimpleNamespace(argv=argv, actions=actions, calls=calls, release=lambda: (tmp_path / "release").touch())


@pytest.fixture
def store(monkeypatch):
    db.init_db()
    from app.deps import manager

    monkeypatch.setattr(manager, "sessions", {})
    for name in ("alpha", "beta"):
        db.save_session({
            "id": f"sid-{name}", "name": name, "scope": SCOPE, "cwd": SCOPE,
            "model": "sample", "system_prompt": "", "status": "idle", "session_id": None,
            "cost_usd": 0.0, "worktree_path": None, "branch": None, "is_orchestrator": False,
            "color": "", "created_at": NOW.isoformat(), "finished_at": None,
        })
    return {name: db.add_log(f"sid-{name}", NOW, "text", name) for name in ("alpha", "beta")}


@pytest.fixture
def registry(monkeypatch):
    bindings = {"alpha": FIRST, "beta": SECOND}
    deliveries = {}
    state = {}
    writes = []

    def eligible(chat, topic):
        return tg_read_sync.enabled() and chat == CHAT and topic > 1

    def safe(session, chat, topic, frontier):
        known = deliveries.get((session, chat, topic), {})
        return max((mid for log_id, mid in known.items() if log_id <= frontier), default=0)

    def save(chat, topic, **changes):
        writes.append(changes)
        old_id, old_retry = state.get((chat, topic), (0, 0.0))
        state[chat, topic] = (max(old_id, changes.get("marked_id", 0)),
                              max(old_retry, changes.get("retry_not_before", 0.0)))

    repo = SimpleNamespace(
        eligible_topic=eligible, primary_topic=bindings.get, safe_read_max_id=safe,
        read_state=lambda *topic: state.get(topic, (0, 0.0)),
        global_retry_not_before=lambda: max((wait for _, wait in state.values()), default=0.0),
        save_state=save, bindings=bindings, deliveries=deliveries, writes=writes,
    )
    monkeypatch.setitem(sys.modules, "app.tg_read_registry", repo)
    return repo


@pytest_asyncio.fixture
async def dispatcher(helper, monkeypatch):
    monkeypatch.setattr(tg_read_sync, "_DISPATCH_SPACING", 0.015)
    monkeypatch.setattr(tg_read_sync, "_BACKOFF", (0.03, 0.05))
    monkeypatch.setattr(tg_read_sync, "_INTENT_TTL", 2.0)
    try:
        yield helper
    finally:
        await tg_read_sync.shutdown()


async def _until(check, timeout=1.5):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def _submit(name, topic, frontier):
    tg_read_sync.submit(f"sid-{name}", name, *topic, frontier)


def _changed(name, topic):
    tg_read_sync.delivery_changed(f"sid-{name}", *topic)


def _deliver(registry, name, topic, log_id, message_id):
    registry.deliveries.setdefault((f"sid-{name}", *topic), {})[log_id] = message_id


@pytest.mark.asyncio
@pytest.mark.parametrize(("output", "rc", "expected"), [
    ('{"ok":true}', 0, (True, 0)),
    ('{"ok":true}', 1, (False, 0)),
    ('{"ok":false}', 0, (False, 0)),
    ('{"ok":1}', 0, (False, 0)),
    ('{"ok":false,"retry_after":0.5}', 1, (False, 0.5)),
    ('{"ok":false,"retry_after":true}', 1, (False, 0)),
    ('{"ok":false,"retry_after":1e999}', 1, (False, 0)),
    ('{"ok":true}\n{"ok":true}', 0, (False, 0)),
    ('é' * 3000, 0, (False, 0)),
])
async def test_helper_reply_validation(helper, output, rc, expected, caplog):
    helper.actions({"stdout": output, "rc": rc, "stderr": "synthetic-private-stderr"})
    assert await tg_read_sync._call_helper(helper.argv, *FIRST, 42) == expected
    assert len(helper.calls()) == 1
    assert "synthetic-private-stderr" not in caplog.text
    assert "fake helper.py" not in caplog.text


@pytest.mark.asyncio
async def test_helper_timeout_and_cancel_reap_process(helper, monkeypatch):
    helper.actions({"stdout": '{"ok":true}', "sleep": 30})
    monkeypatch.setattr(tg_read_sync, "_HELPER_TIMEOUT", 0.3)
    assert await tg_read_sync._call_helper(helper.argv, *FIRST, 42) == (False, 0)
    with pytest.raises(ProcessLookupError):
        os.kill(helper.calls()[0]["pid"], 0)

    monkeypatch.setattr(tg_read_sync, "_HELPER_TIMEOUT", 5)
    running = asyncio.create_task(tg_read_sync._call_helper(helper.argv, *FIRST, 43))
    await _until(lambda: len(helper.calls()) == 2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    with pytest.raises(ProcessLookupError):
        os.kill(helper.calls()[1]["pid"], 0)


@pytest.mark.asyncio
async def test_late_prefix_and_newer_ack_during_helper(dispatcher, registry, store):
    dispatcher.actions({"stdout": '{"ok":true}', "gate": True}, {"stdout": '{"ok":true}'})
    _changed("alpha", FIRST)
    _deliver(registry, "alpha", FIRST, 10, 100)
    _changed("alpha", FIRST)
    await asyncio.sleep(0.06)
    assert dispatcher.calls() == []

    for frontier in (20, 20, 19):
        _submit("alpha", FIRST, frontier)
    await _until(lambda: len(dispatcher.calls()) == 1)
    _submit("alpha", FIRST, 30)
    _deliver(registry, "alpha", FIRST, 20, 200)
    _changed("alpha", FIRST)
    dispatcher.release()
    await _until(lambda: registry.read_state(*FIRST)[0] == 200)
    _deliver(registry, "alpha", FIRST, 30, 300)
    _changed("alpha", FIRST)
    await _until(lambda: registry.read_state(*FIRST)[0] == 300)
    _submit("alpha", FIRST, 29)
    _changed("alpha", FIRST)
    await asyncio.sleep(0.1)
    assert [call["read_max_id"] for call in dispatcher.calls()] == [100, 200, 300]


@pytest.mark.asyncio
async def test_pending_intent_expiry_and_dispatch_rebinding(dispatcher, registry, store, monkeypatch):
    monkeypatch.setattr(tg_read_sync, "_INTENT_TTL", 0.12)
    _submit("alpha", FIRST, 10)
    await _until(lambda: not tg_read_sync._pending)
    _deliver(registry, "alpha", FIRST, 10, 100)
    _changed("alpha", FIRST)
    assert not dispatcher.calls()

    registry.save_state(*SECOND, retry_not_before=time.time() + 0.08)
    _submit("alpha", FIRST, 10)
    await asyncio.sleep(0.03)
    registry.bindings["alpha"] = SECOND
    await _until(lambda: not tg_read_sync._pending)
    assert not dispatcher.calls()


@pytest.mark.asyncio
async def test_ordinary_failure_is_bounded_and_topic_local(dispatcher, registry, store):
    dispatcher.actions(
        {"stdout": "", "rc": 3}, {"stdout": '{"ok":true}'}, {"stdout": '{"ok":false}'},
    )
    _deliver(registry, "alpha", FIRST, 10, 100)
    _deliver(registry, "beta", SECOND, 10, 200)
    _submit("alpha", FIRST, 10)
    _submit("beta", SECOND, 10)
    await _until(lambda: len(dispatcher.calls()) == 4)
    _submit("alpha", FIRST, 10)
    _changed("alpha", FIRST)
    await asyncio.sleep(0.12)
    assert [call["topic_id"] for call in dispatcher.calls()] == [20, 21, 20, 20]
    assert registry.writes == [{"marked_id": 200}]


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_flood_wait_applies_to_queued_topic_and_after_restart(dispatcher, registry, store, restart):
    dispatcher.actions({"stdout": '{"ok":false,"retry_after":0.4}', "rc": 7}, {"stdout": '{"ok":true}'})
    _deliver(registry, "alpha", FIRST, 10, 100)
    _deliver(registry, "beta", SECOND, 10, 200)
    _submit("alpha", FIRST, 10)
    if not restart:
        _submit("beta", SECOND, 10)
    await _until(lambda: registry.global_retry_not_before() > 0)
    deadline = registry.global_retry_not_before()
    if restart:
        await tg_read_sync.shutdown()
        _submit("beta", SECOND, 10)
    assert len(dispatcher.calls()) == 1
    await _until(lambda: registry.read_state(*SECOND)[0] == 200)
    assert all(call["at"] >= deadline for call in dispatcher.calls()[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ['{"ok":true}', '{"ok":false,"retry_after":0.6}'])
async def test_confirmation_write_retried_separately(dispatcher, registry, store, monkeypatch, reply):
    dispatcher.actions({"stdout": reply})
    save = registry.save_state
    attempts = []

    def flaky(*topic, **changes):
        attempts.append(changes)
        if len(attempts) == 1:
            raise OSError("synthetic write failure")
        save(*topic, **changes)

    monkeypatch.setattr(registry, "save_state", flaky)
    _deliver(registry, "alpha", FIRST, 10, 100)
    _submit("alpha", FIRST, 10)
    await _until(lambda: bool(registry.writes))
    assert len(dispatcher.calls()) == 1
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    if reply == '{"ok":true}':
        assert registry.read_state(*FIRST) == (100, 0.0)
    else:
        assert registry.global_retry_not_before() > time.time()


@pytest.mark.asyncio
async def test_same_ack_rechecks_next_safe_page_after_durable_mark(dispatcher, registry, store, monkeypatch):
    def safe_page(*args):
        marked = registry.read_state(*FIRST)[0]
        return {0: 100, 100: 200}.get(marked, 0)

    monkeypatch.setattr(registry, "safe_read_max_id", safe_page)
    _submit("alpha", FIRST, 10)
    await _until(lambda: registry.read_state(*FIRST)[0] == 200)
    await asyncio.sleep(0.1)
    assert [call["read_max_id"] for call in dispatcher.calls()] == [100, 200]


@pytest.fixture
def browser_api(monkeypatch):
    from app.main import app

    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "OWNER_MODE", "ORCHESTRA_TG_READ_SYNC_CMD"):
        monkeypatch.delenv(key, raising=False)
    return TestClient(app, base_url="https://dashboard.example.test")


def test_read_ack_disabled_has_no_work_or_flag(browser_api, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", " \t ")
    monkeypatch.setattr(tg_read_sync, "_registry", Mock(side_effect=AssertionError))
    assert browser_api.post("/api/sessions/absent/read-ack", content=b"{").json() == {"ok": True}
    assert 'name="tg-read-sync"' not in browser_api.get("/").text


def test_read_ack_validates_owner_csrf_and_current_scoped_log(browser_api, registry, store, monkeypatch):
    path = "/api/sessions/alpha/read-ack"
    body = {"scope": SCOPE, "session_id": "sid-alpha", "last_seen_log_id": store["alpha"]}
    monkeypatch.setenv("ORCHESTRA_TG_READ_SYNC_CMD", "fake-command")
    submit = Mock()
    monkeypatch.setattr(tg_read_sync, "submit", submit)
    assert browser_api.post(path, json=body).status_code == 403
    assert 'name="tg-read-sync"' not in browser_api.get("/").text

    monkeypatch.setenv("DASHBOARD_USER", "sample")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-password")
    monkeypatch.setenv("INTERNAL_TOKEN", "test-agent-token")
    bearer = {"Authorization": "Bearer test-agent-token"}
    assert browser_api.post(path, headers=bearer, json=body).status_code == 403
    assert browser_api.post(path, json=body).status_code == 401
    browser_api.cookies.set("session", create_session("sample"))
    headers = {"X-CSRF-Token": create_csrf_token("sample")}
    assert browser_api.post(path, headers=headers, json=body).status_code == 403
    monkeypatch.setenv("OWNER_MODE", "1")
    assert browser_api.post(path, json=body).status_code == 403
    assert browser_api.post(path, headers={**headers, **bearer}, json=body).status_code == 403
    assert browser_api.post(path, headers={**headers, "Origin": "https://other.example.test"}, json=body).status_code == 403
    assert browser_api.post(path, headers=headers, json={**body, "session_id": "stale"}).status_code == 404
    assert browser_api.post(path, headers=headers, json={**body, "last_seen_log_id": store["beta"]}).status_code == 404
    assert browser_api.post(path, headers=headers, json={**body, "scope": "/example/other"}).status_code == 404
    for invalid_id in (True, "1", 1.0, 0, -1, 2**64):
        invalid = {**body, "last_seen_log_id": invalid_id}
        assert browser_api.post(path, headers=headers, json=invalid).status_code == 422
    assert browser_api.post(path, headers=headers, json={**body, "topic_id": FIRST[1]}).status_code == 422
    submit.assert_not_called()
    page = browser_api.get("/").text
    assert 'name="tg-read-sync" content="enabled"' in page and "fake-command" not in page
    assert browser_api.post(path, headers=headers, json=body).json() == {"ok": True}
    submit.assert_called_once_with("sid-alpha", "alpha", *FIRST, store["alpha"])
    registry.bindings.pop("alpha")
    submit.reset_mock()
    assert browser_api.post(path, headers=headers, json=body).json() == {"ok": True}
    submit.assert_not_called()


@pytest.mark.asyncio
async def test_real_registry_ack_before_delivery_and_late_notice(dispatcher, store, monkeypatch):
    registry = pytest.importorskip("app.tg_read_registry")
    monkeypatch.setitem(sys.modules, "app.tg_bridge", SimpleNamespace(config={
        "group_id": CHAT, "topics": {"alpha": FIRST[1]}, "mirrors": {},
    }))
    monkeypatch.delenv("ORCHESTRA_TG_READ_SYNC_TOPICS", raising=False)
    answer = store["alpha"]
    notice = db.add_log("sid-alpha", NOW, "status", "Synthetic terminal notice")
    unseen = db.add_log("sid-alpha", NOW, "text", "Unseen newer reply")
    dest = ("sid-alpha", *FIRST)
    _submit("alpha", FIRST, answer)
    await asyncio.sleep(0.06)
    assert not dispatcher.calls()

    async def delivered(log_id, mid, **kwargs):
        delivery = registry.Delivery(dest, log_id, **kwargs)
        await delivery.begin()
        await delivery.part(SimpleNamespace(message_id=mid), "text")
        await delivery.finish()

    await delivered(answer, 100)
    await _until(lambda: registry.read_state(*FIRST)[0] == 100)
    await delivered(notice, 101, ack_id=answer, attention_id=notice)
    await delivered(unseen, 102)
    await _until(lambda: registry.read_state(*FIRST)[0] == 101)
    await asyncio.sleep(0.08)
    assert [call["read_max_id"] for call in dispatcher.calls()] == [100, 101]
