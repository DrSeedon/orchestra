"""Durable attention: единственное, что пережило портфельный слой (#418, V-576)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def attention_app(tmp_path, monkeypatch):
    from app import db
    from app.routes.attention import router

    isolated = tmp_path / "attention.sqlite"
    production = db._DEFAULT_DB_PATH.resolve()
    real_connect = sqlite3.connect

    def guarded_connect(database, *args, **kwargs):
        raw = str(database)
        if raw.startswith("file:"):
            raw = raw.removeprefix("file:").split("?", 1)[0]
        if raw != ":memory:" and Path(raw).resolve() == production:
            raise AssertionError(f"attention test attempted production DB: {production}")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(db, "DB_PATH", isolated)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(isolated))
    monkeypatch.setattr(sqlite3, "connect", guarded_connect)
    db.init_db()
    owner = "owner-attention-418"
    db.save_session(_session_row(owner, role="orchestrator", is_orchestrator=True))
    app = FastAPI()
    app.include_router(router)
    return db, owner, app


def _session_row(name: str, *, role: str, is_orchestrator: bool, parent: str = "") -> dict:
    return {
        "id": name, "name": name, "scope": "/attention", "cwd": "/attention",
        "model": "test", "system_prompt": "", "status": "idle", "session_id": None,
        "cost_usd": 0.0, "worktree_path": "", "branch": "", "base_branch": "main",
        "needs_switch": 0, "is_orchestrator": is_orchestrator, "color": "", "role": role,
        "parent_id": parent, "parent_name": parent,
        "created_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
    }


def test_attention_route_commits_before_bridge_marker_is_eligible(attention_app):
    db, owner, app = attention_app
    from app import tg_bridge

    with TestClient(app) as client:
        response = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": owner},
            json={"reason": "Production incident", "kind": "incident"},
        )
    assert response.status_code == 201, response.text
    event_id = response.json()["event_id"]
    with db._conn() as conn:
        row = conn.execute("SELECT * FROM attention_events WHERE id=?", (event_id,)).fetchone()
        assert (row["reason"], row["kind"]) == ("Production incident", "incident")

    marker = f"ATTENTION_DURABLE:{event_id}"
    event = tg_bridge._durable_attention_from_tool_result(marker, owner)
    assert event is not None and event["id"] == event_id
    assert tg_bridge._durable_attention_from_tool_result(marker, "other-session") is None
    assert tg_bridge._durable_attention_from_tool_result(
        "ATTENTION_DURABLE:missing-event", owner
    ) is None
    assert tg_bridge._notify_attention_from_tool_result(marker, owner, tool_name="Bash") is None
    assert tg_bridge._notify_attention_from_tool_result(
        marker, owner, resolved_tool_name="mcp__orchestra__notify_user",
    )["id"] == event_id


def test_a_foreign_durable_marker_is_never_attention(attention_app):
    _db, owner, _app = attention_app
    from app import tg_bridge

    for marker in ("PROJECT_WAIT_DURABLE:wait-1", "WATCHDOG_WAKE_DURABLE:wake-1"):
        assert tg_bridge._attention_from_tool_result(marker) is None
        assert tg_bridge._durable_attention_from_tool_result(marker, owner) is None


def test_attention_is_orchestrator_only(attention_app):
    db, owner, app = attention_app
    worker = "worker-attention-418"
    db.save_session(_session_row(worker, role="worker", is_orchestrator=False, parent=owner))

    with TestClient(app) as client:
        denied = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": worker},
            json={"reason": "worker asks for tag", "kind": "legacy"},
        )
        anonymous = client.post("/api/attention", json={"reason": "no identity"})
    assert denied.status_code == 403
    assert anonymous.status_code == 403


def test_waiting_records_a_blocked_decision(attention_app):
    """Замена project_wait: оркестратор обязан иметь способ зафиксировать ожидание."""
    db, owner, app = attention_app
    with TestClient(app) as client:
        accepted = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": owner},
            json={"reason": "Нужно решение: сносим ли второй ICP", "kind": "waiting"},
        )
        refused = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": owner},
            json={"reason": "typo", "kind": "not-a-kind"},
        )
    assert accepted.status_code == 201, accepted.text
    assert refused.status_code == 422
    with db._conn() as conn:
        assert conn.execute(
            "SELECT kind FROM attention_events WHERE id=?", (accepted.json()["event_id"],)
        ).fetchone()[0] == "waiting"


def test_deferred_orchestra_tool_call_notify_user_triggers_tg_attention(attention_app):
    """V-1438: notify_user invoked via deferred orchestra_tool_call preserves Telegram @mention delivery."""
    _db, owner, app = attention_app
    import json
    from app import tg_bridge
    from app.acp_tg_delivery import parts

    with TestClient(app) as client:
        response = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": owner},
            json={"reason": "Deploy approval: PR #2", "kind": "waiting"},
        )
    assert response.status_code == 201, response.text
    event_id = response.json()["event_id"]
    marker = f"ATTENTION_DURABLE:{event_id}\n{json.dumps(response.json(), ensure_ascii=False)}"

    # Direct call (bare JSON body & prefixed content)
    assert tg_bridge._notify_reason_from_args('mcp__orchestra__notify_user: {"reason": "Deploy approval: PR #2"}') == "Deploy approval: PR #2"
    assert tg_bridge._notify_reason_from_args('{"reason": "Deploy approval: PR #2"}') == "Deploy approval: PR #2"

    # Deferred orchestra_tool_call variants (canonical, hashed ACP wire name, default_api prefix, JSON-string arguments)
    wrapped_logs = [
        {
            "tool_name": "mcp__orchestra__orchestra_tool_call",
            "content": 'mcp__orchestra__orchestra_tool_call: {"tool": "notify_user", "arguments": {"reason": "Deploy approval: PR #2", "kind": "waiting"}}',
        },
        {
            "tool_name": "mcp_orchestra_17bc9ad85b0f_orchestra_tool_call",
            "content": 'mcp_orchestra_17bc9ad85b0f_orchestra_tool_call: {"tool": "notify_user", "arguments": "{\\"reason\\": \\"Deploy approval: PR #2\\"}"}',
        },
        {
            "tool_name": "default_api:mcp_orchestra_17bc9ad85b0f_orchestra_tool_call",
            "content": '{"tool": "mcp__orchestra__notify_user", "arguments": {"reason": "Deploy approval: PR #2"}}',
        },
    ]
    for log in wrapped_logs:
        resolved_name, resolved_body = tg_bridge._unwrap_orchestra_tool_call(*parts(log))
        assert resolved_name == tg_bridge.TG_NOTIFY_TOOL
        assert tg_bridge._notify_reason_from_args(resolved_body) == "Deploy approval: PR #2"
        event = tg_bridge._notify_attention_from_tool_result(
            marker,
            owner,
            tool_name="mcp__orchestra__orchestra_tool_call",
            resolved_tool_name=resolved_name,
        )
        assert event is not None and event["id"] == event_id

    # Non-notify deferred calls and malformed wrapper payloads must never trigger attention
    other_name, _ = tg_bridge._unwrap_orchestra_tool_call(
        "mcp__orchestra__orchestra_tool_call",
        '{"tool": "task_list", "arguments": {}}',
    )
    assert other_name == "mcp__orchestra__task_list"
    assert tg_bridge._notify_attention_from_tool_result(
        marker, owner, tool_name="mcp__orchestra__orchestra_tool_call", resolved_tool_name=other_name,
    ) is None

    for bad_body in ('{"tool": ""}', '{"tool": "orchestra_tool_call"}', '{"tool": "notify_user", "arguments": [1, 2]}', "not json"):
        unchanged_name, unchanged_body = tg_bridge._unwrap_orchestra_tool_call(
            "mcp__orchestra__orchestra_tool_call", bad_body,
        )
        assert unchanged_name == "mcp__orchestra__orchestra_tool_call"
        assert unchanged_body == bad_body


@pytest.mark.asyncio
async def test_stream_logs_sends_mention_for_deferred_notify_user_and_streaming_tool_update(attention_app, monkeypatch):
    """End-to-end stream_logs check for deferred orchestra_tool_call(notify_user) and ACP tool_update."""
    import asyncio
    import json
    from app import tg_bridge as tb

    _db, owner, app = attention_app
    with TestClient(app) as client:
        resp = client.post(
            "/api/attention",
            headers={"x-orchestra-session-id": owner},
            json={"reason": "Approve rollout", "kind": "waiting"},
        )
    assert resp.status_code == 201
    event_id = resp.json()["event_id"]
    marker = f"ATTENTION_DURABLE:{event_id}\n{json.dumps(resp.json(), ensure_ascii=False)}"

    async def run_stream(log_rows):
        calls = 0

        def get_logs(session_id, after_id=0, conn=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return []
            if calls == 2:
                return log_rows
            raise asyncio.CancelledError

        async def no_sleep(_delay):
            return None

        sent = []

        async def capture_send(_chat, text, _thread, **kw):
            sent.append({"text": text, **kw})

        monkeypatch.setattr(tb, "config", {"group_id": -1001, "topics": {}})
        monkeypatch.setattr(tb, "TG_USER_MENTION", "@DrSeedon")
        monkeypatch.setattr("app.db.get_logs", get_logs)
        monkeypatch.setattr(tb, "_schedule_topic_status", lambda *a, **kw: None)
        monkeypatch.setattr(tb, "_any_running_in_scope", lambda _s: False)
        monkeypatch.setattr(tb, "_update_progress", lambda *a, **kw: asyncio.sleep(0))
        monkeypatch.setattr(tb, "_tg_send_safe", capture_send)
        monkeypatch.setattr(tb, "_mirror_send", lambda *a, **kw: asyncio.sleep(0))
        monkeypatch.setattr(tb.asyncio, "sleep", no_sleep)
        with pytest.raises(asyncio.CancelledError):
            await tb.stream_logs(owner, 42)
        return sent

    turn_end = {"id": 90, "type": "status", "content": "turn ended (end_turn, 1 turns, $0.01 turn)"}

    # 1) Direct deferred tool row -> tool_result (durable marker overrides reason from DB) -> turn ended
    sent_direct = await run_stream([
        {
            "id": 1, "type": "tool", "tool_name": "mcp__orchestra__orchestra_tool_call",
            "tool_use_id": "tu-1",
            "content": 'mcp__orchestra__orchestra_tool_call: {"tool": "notify_user", "arguments": {"reason": "stale", "kind": "waiting"}}',
        },
        {
            "id": 2, "type": "tool_result", "tool_name": "mcp__orchestra__orchestra_tool_call",
            "tool_use_id": "tu-1", "content": marker,
        },
        turn_end,
    ])
    mentions_direct = [m for m in sent_direct if "@DrSeedon" in m["text"]]
    assert len(mentions_direct) == 1 and "Approve rollout" in mentions_direct[0]["text"]

    # 2) ACP streaming: empty tool row -> tool_update with notify_user args -> tool_result -> turn ended
    sent_streaming = await run_stream([
        {
            "id": 10, "type": "tool", "tool_name": "mcp__orchestra__orchestra_tool_call",
            "tool_use_id": "tu-2",
            "content": "mcp__orchestra__orchestra_tool_call: {}",
        },
        {
            "id": 11, "type": "tool_update", "tool_name": "mcp__orchestra__orchestra_tool_call",
            "tool_use_id": "tu-2",
            "content": 'mcp__orchestra__orchestra_tool_call: {"tool": "notify_user", "arguments": {"reason": "Approve rollout", "kind": "waiting"}}',
        },
        {
            "id": 12, "type": "tool_result", "tool_name": "mcp__orchestra__orchestra_tool_call",
            "tool_use_id": "tu-2", "content": marker,
        },
        turn_end,
    ])
    mentions_streaming = [m for m in sent_streaming if "@DrSeedon" in m["text"]]
    assert len(mentions_streaming) == 1 and "Approve rollout" in mentions_streaming[0]["text"]
