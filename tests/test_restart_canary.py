"""Offline restarts: synthetic storage, direct ASGI/HTTP, and local stdio only."""

import asyncio
import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app import main, restart_canary as rc

pytestmark = pytest.mark.asyncio

BANNER = (
    "\n⚠ INVALID_ARGUMENT (code 400): * GenerateContentRequest.tools[0]."
    "function_declarations[18].parameters.properties[effort].enum[0]: cannot be empty\n"
)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def watch(tmp_path):
    instance = rc.RestartCanary(tmp_path / "synthetic.db", "current")
    instance.since = NOW
    with closing(sqlite3.connect(instance.path)) as db:
        db.executescript("""
            CREATE TABLE logs(id INTEGER PRIMARY KEY, session_id TEXT, ts TEXT, type TEXT, content TEXT);
            CREATE TABLE turn_usage(id INTEGER PRIMARY KEY, session_id TEXT, ts TEXT, ok INT, stop_reason TEXT);
        """)
    return instance


def insert(watch, session, kind, value, ts=NOW, *, ok=False):
    with closing(sqlite3.connect(watch.path)) as db, db:
        if kind == "usage":
            db.execute("INSERT INTO turn_usage VALUES(NULL,?,?,?,?)", (session, ts.isoformat(), ok, value))
        else:
            db.execute("INSERT INTO logs VALUES(NULL,?,?,?,?)", (session, ts.isoformat(), kind, value))


def signals(watch):
    return [json.loads(p.read_text()) for p in watch.path.parent.glob("restart-canary-*.json")]


@pytest.mark.parametrize(("kind", "message"), [
    ("text", BANNER),
    ("text", BANNER.replace("[18]", "[19]").replace(" * ", " \n")),
    ("error", "HTTP 400 INVALID_ARGUMENT: GenerateContentRequest.tools[0].function_declarations[2]."
              "parameters.properties[foo].items.properties[n].items.type: opaque-payload"),
])
async def test_one_pre_ready_schema_error_alarms_once(watch, caplog, kind, message):
    await watch.arm()
    insert(watch, "private-session", kind, message)
    insert(watch, "private-session", "usage", "end_turn", ok=True)
    await watch._providers()
    first, = signals(watch)
    assert first["reason"] == "invalid_argument_400"
    assert first["generation"] == "current" and first["action"] and first["runbook"]
    insert(watch, "another", kind, message)
    await watch._providers()
    assert signals(watch) == [first]
    assert sum(r.levelno == logging.CRITICAL for r in caplog.records) == 1
    for private in ("opaque-payload", "private-session", "GenerateContentRequest", "effort"):
        assert private not in caplog.text + json.dumps(first)


async def test_ignores_old_delayed_quoted_success_interruption_and_tool_rows(watch):
    for session in ("a", "b"):
        insert(watch, session, "text", BANNER)
        insert(watch, session, "usage", "provider_error")
    await watch.arm()
    for session in ("a", "b"):
        insert(watch, session, "text", BANNER, NOW - timedelta(seconds=1))
        insert(watch, session, "usage", "provider_error", NOW - timedelta(seconds=1))
        insert(watch, session, "usage", "provider_error", ok=True)
        insert(watch, session, "usage", "interrupted")
        for kind in ("user_message", "tool_result", "thinking", "status"):
            insert(watch, session, kind, BANNER)
        for text in ("Example:" + BANNER, "> " + BANNER.strip(), BANNER + "Recovered.",
                     "```" + BANNER + "```", "⚠ Verify settings", "provider_error"):
            insert(watch, session, "text", text)
    await watch._providers()
    assert not watch.sessions and not signals(watch)


@pytest.mark.parametrize(("kind", "value"), [
    ("text", "⚠ INVALID_ARGUMENT (code 400): bad request"),
    ("error", "HTTP 400 INVALID_ARGUMENT: bad request"),
    ("text", "⚠ NOT_FOUND (code 404)"),
    ("status", "turn ended (provider_error, 1 turns, free)"),
    ("usage", "provider_error"),
    ("error", "HTTP 503 UNAVAILABLE: temporary"),
])
async def test_burst_needs_two_sessions_even_across_polls(watch, kind, value):
    await watch.arm()
    for _ in range(4):
        insert(watch, "first", kind, value)
    await watch._providers()
    assert watch.sessions == {"first"} and not signals(watch)
    insert(watch, "ok", "usage", "end_turn", ok=True)
    insert(watch, "first", "usage", "server_error")
    await watch._providers()
    assert not signals(watch)
    insert(watch, "second", "usage", "provider_error")
    await watch._providers()
    assert [s["reason"] for s in signals(watch)] == ["provider_errors"]


async def test_read_failure_retries_without_losing_watermark(watch, monkeypatch, caplog):
    await watch.arm()
    insert(watch, "one", "text", BANNER)
    with monkeypatch.context() as patch:
        def broken(*args):
            raise sqlite3.OperationalError("private diagnostic")

        patch.setattr(rc, "_failures", broken)
        await watch._providers()
        await watch._providers()
    assert watch.cursor == (0, 0)
    await watch._providers()
    assert {s["reason"] for s in signals(watch)} == {"observation_failed", "invalid_argument_400"}
    assert "private diagnostic" not in caplog.text


async def test_failed_baseline_rechecks_recent_rows_and_retains_journal(watch, monkeypatch, caplog):
    def broken(*args):
        raise OSError("private diagnostic")

    insert(watch, "old", "text", BANNER, NOW - timedelta(seconds=2))
    monkeypatch.setattr(rc, "_baseline", broken)
    monkeypatch.setattr(rc, "_publish", broken)
    await watch.arm()
    await watch._providers()
    assert watch.alerted == {"baseline_unavailable"}
    insert(watch, "new", "text", BANNER)
    await watch._providers()
    assert watch.alerted == {"baseline_unavailable", "invalid_argument_400"}
    assert sum(r.levelno == logging.CRITICAL for r in caplog.records) == 2
    assert not signals(watch) and "private diagnostic" not in caplog.text


async def test_real_stdio_wire_catalog_and_shared_validator(watch, monkeypatch):
    from app import gemini_schema

    spawn = asyncio.create_subprocess_exec
    validate = gemini_schema.validate_tools
    seen = []

    async def isolated(*args, **kwargs):
        assert args[-2:] == ("-m", "app.mcp_stdio")
        assert set(kwargs["env"]) == {"PYTHONPATH"}
        assert not list(Path(kwargs["cwd"]).iterdir())
        return await spawn(*args, **kwargs)

    def verify(tools):
        validate(tools)
        seen.extend(tools)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", isolated)
    monkeypatch.setattr(gemini_schema, "validate_tools", verify)
    await watch._mcp()
    assert not signals(watch)
    assert any(t["name"] == "spawn_worker" and isinstance(t["inputSchema"], dict) for t in seen)


async def test_schema_rejected_without_leaking_validator_message(watch, monkeypatch, caplog):
    tools = [{"name": "spawn_worker", "inputSchema": {"type": "object", "properties": {
        "private_field": {"type": "string", "enum": ["", "valid"]},
    }}}]
    monkeypatch.setattr(rc, "_discover", AsyncMock(return_value=tools))
    await watch._mcp()
    assert [s["reason"] for s in signals(watch)] == ["mcp_schema_invalid"]
    assert "private_field" not in caplog.text + str(signals(watch))


@pytest.mark.parametrize("reply", [
    {"id": 2, "error": {"message": "opaque"}},
    {"id": 99, "result": {"tools": []}},
    {"id": 2, "result": {"tools": []}},
    {"id": 2, "result": {"tools": [{"name": "spawn_worker"}], "nextCursor": "partial"}},
    None,
])
async def test_bad_or_hung_stdio_is_reaped(watch, monkeypatch, caplog, reply):
    spawn = asyncio.create_subprocess_exec
    children = []

    async def bad_child(*args, **kwargs):
        source = """
import json,sys
def send(row):
    print(json.dumps(dict(jsonrpc="2.0", **row)), flush=True)
request = json.loads(input())
assert request["method"] == "initialize"
send(dict(id=1, result=dict(protocolVersion="2025-06-18",capabilities=dict(tools={}))))
assert json.loads(input())["method"] == "notifications/initialized"
assert json.loads(input())["method"] == "tools/list"
reply = json.loads(sys.argv[1])
if reply:
    send(reply)
input()
"""
        child = await spawn(args[0], "-I", "-c", source, json.dumps(reply), **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", bad_child)
    monkeypatch.setattr(rc, "MCP_TIMEOUT", 1)
    await watch._mcp()
    assert children[0].returncode is not None
    assert [s["reason"] for s in signals(watch)] == ["mcp_discovery_failed"]
    assert "opaque" not in caplog.text


@pytest.mark.parametrize(("host", "headers", "code"), [
    ("127.0.0.1", {}, 200), ("192.0.2.1", {}, 401),
    ("127.0.0.1", {"x-forwarded-for": "127.0.0.1"}, 401),
    ("127.0.0.1", {"x-real-ip": "192.0.2.1"}, 401),
])
async def test_health_route_keeps_dashboard_auth(monkeypatch, host, headers, code):
    monkeypatch.setenv("DASHBOARD_USER", "synthetic")
    local = httpx.ASGITransport(app=main.app, client=(host, 4567))
    async with httpx.AsyncClient(transport=local, headers=headers) as client:
        response = await client.get(rc.HEALTH_URL)
        assert response.status_code == code
        if code == 200:
            assert response.json() == {"status": "ok"}
            assert response.headers["x-orchestra-generation"] == main._PROCESS_GENERATION
        assert (await client.post(rc.HEALTH_URL)).status_code == 401
        assert (await client.get(rc.HEALTH_URL + "/")).status_code == 401


async def test_real_loopback_probe_retries_resets_and_checks_generation(watch, monkeypatch):
    requests = []
    replies = iter(["old", "old", "current", "old", "old", "old"])

    async def serve(reader, writer):
        requests.append(await reader.readuntil(b"\r\n\r\n"))
        response = (
            "HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
            f"X-Orchestra-Generation: {next(replies)}\r\n\r\n" + '{"status":"ok"}'
        )
        writer.write(response.encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr(rc, "POLL", 0)
    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(rc, "HEALTH_URL", f"http://127.0.0.1:{port}/api/health")
        await asyncio.wait_for(watch._health(), 3)
    assert len(requests) == 6
    assert all(r.startswith(b"GET /api/health ") and b"authorization" not in r.lower() for r in requests)
    assert [s["reason"] for s in signals(watch)] == ["health_failed"]


async def test_service_gate_and_pre_ready_exception(watch, monkeypatch, caplog):
    from app import startup_migration

    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setenv("NOTIFY_SOCKET", "synthetic-unused")
    assert rc.service_canary(watch.path, "g", under_pytest=True) is None
    assert rc.service_canary(watch.path, "g", under_pytest=False) is not None
    monkeypatch.setenv("SYSTEMD_EXEC_PID", "0")
    assert rc.service_canary(watch.path, "g", under_pytest=False) is None
    monkeypatch.delenv("NOTIFY_SOCKET")

    def fail(*args):
        raise RuntimeError("private startup failure")

    monkeypatch.setattr(startup_migration, "migrate_v576", fail)
    with pytest.raises(RuntimeError, match="private startup failure"):
        async with main.lifespan(main.app):
            pytest.fail("unexpected readiness")
    assert not signals(watch)
    monkeypatch.setattr(rc, "service_canary", lambda *args, **kwargs: watch)
    with pytest.raises(RuntimeError, match="private startup failure"):
        async with main.lifespan(main.app):
            pytest.fail("unexpected readiness")
    assert [s["reason"] for s in signals(watch)] == ["startup_failed"]
    assert "private startup failure" not in caplog.text


@pytest.mark.parametrize("shutdown", [True, False])
async def test_window_is_bounded_and_shutdown_cancels_children(watch, monkeypatch, shutdown):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hold():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    loop = asyncio.get_running_loop()
    original = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: original() + offset)
    monkeypatch.setattr(watch, "_mcp", hold)
    monkeypatch.setattr(watch, "_health", AsyncMock())
    monkeypatch.setattr(watch, "_providers", AsyncMock())
    assert 120 <= rc.WINDOW <= 180
    watch.start()
    await started.wait()
    if shutdown:
        await watch.stop()
    else:
        offset += rc.WINDOW + 1
        await asyncio.sleep(0)
        await asyncio.wait_for(watch.task, 1)
    assert cancelled.is_set() and watch.task.done()
    assert not signals(watch)
