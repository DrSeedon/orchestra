import asyncio
import base64
import json
import stat
from collections import namedtuple
from types import SimpleNamespace

import pytest

from app import acp_mux, antigravity_acp, db
from app.antigravity_acp import AcpProfile
from app.backend_antigravity import ANTIGRAVITY_CACHE_TTL_SEC
from app.native_requests import bind_session


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "stand.sqlite")
    # Exercise the actual home, relay and account checks in get_profile.
    monkeypatch.setattr(antigravity_acp, "_owners", {})
    return tmp_path


async def message(reader):
    return json.loads(await asyncio.wait_for(reader.readline(), 2))


def send(writer, ident, method, **params):
    writer.write((json.dumps({"id": ident, "method": method, "params": params}) + "\n").encode())


@pytest.mark.asyncio
async def test_mux_is_passive_and_never_attaches_an_orchestra_session(home, monkeypatch):
    owner = antigravity_acp.get_profile(home)
    bind_session(owner, "orchestra-native", "orchestra-owner")
    started = []

    async def start():
        started.append(True)

    monkeypatch.setattr(owner, "start", start)
    mux = acp_mux.AcpMux(home)
    await mux.start()
    try:
        assert stat.S_IMODE(mux.path.stat().st_mode) == 0o600
        reader, writer = await asyncio.open_unix_connection(mux.path)
        for origin, sid in (("inbox", None), ("telegram", "orchestra-native")):
            send(writer, 1, "session/open", origin=origin, sessionId=sid, cwd=str(home),
                 token="a" * 64)
            assert "error" in await message(reader)
        assert not started
        writer.close()
        await writer.wait_closed()
    finally:
        await mux.close()


@pytest.mark.asyncio
async def test_mux_audio_shared_slot_updates_cancel_and_reconnect(home, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "3")
    owner = antigravity_acp.get_profile(home)

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(acp_mux, "_egress", noop)
    monkeypatch.setattr(owner, "_check_settings", lambda: None)
    monkeypatch.setattr(owner, "start", noop)
    owner.capabilities = {"promptCapabilities": {"audio": True}}
    cancelled = asyncio.Event()
    calls = []

    async def request(method, params, **kwargs):
        calls.append(method)
        sid = "kesha-native"
        if method == "session/new":
            owner.session_last_turn_at[sid] = 1.0
            acp_mux._session_state(home, sid, completed=(1.0, 150_000, "old"))
            return {"sessionId": sid, "models": {
                "currentModelId": "gemini-4-neon-high",
                "availableModels": [{"modelId": "gemini-4-neon-high"}],
            }}
        if method == "session/prompt":
            assert sid not in owner.session_last_turn_at
            assert acp_mux._session_state(home, sid) is None
            assert owner.turn_semaphore._value == owner.max_concurrent_turns - 1
            assert params["prompt"][-1]["mimeType"] == "audio/ogg"
            kwargs["on_written"]()
            owner.listeners[sid]({"sessionUpdate": "agent_thought_chunk", "content": {"text": "hidden"}})
            owner.listeners[sid]({"sessionUpdate": "usage_update", "used": 2, "size": 10,
                                  "cost": {"currency": "USD", "amount": 0.2}})
            decision = await owner.client_request_handlers[sid](
                "fs/read_text_file", {"sessionId": sid, "path": "/example"})
            assert "error" in decision
            await asyncio.wait_for(cancelled.wait(), 2)
            return {"stopReason": "cancelled", "usage": {"input_tokens": 2}}
        raise AssertionError(method)

    async def cancel(method, params):
        assert method == "session/cancel" and params == {"sessionId": "kesha-native"}
        cancelled.set()

    monkeypatch.setattr(owner, "request", request)
    monkeypatch.setattr(owner, "notify", cancel)
    mux = acp_mux.AcpMux(home)
    await mux.start()
    try:
        reader, writer = await asyncio.open_unix_connection(mux.path)
        open_params = {"origin": "telegram", "cwd": str(home), "token": "ab" * 32}
        send(writer, 1, "session/open", **open_params)
        assert (await message(reader))["result"] == {"sessionId": None, "audio": True}
        assert calls == []
        send(writer, 2, "session/prompt", sessionId="wrong", model="gemini-4-neon-high", blocks=[])
        assert "error" in await message(reader)
        send(writer, 3, "session/prompt", sessionId=None, model="gemini-4-neon-high", origin="telegram", turnId="a" * 32,
             blocks=[{"type": "text", "text": "listen"}, {"type": "audio", "mimeType": "audio/ogg",
                      "data": base64.b64encode(b"OggS" + b"a" * (1024 * 1024)).decode()}])
        assert (await message(reader))["method"] == "session/attached"
        assert (await message(reader))["method"] == "session/submitted"
        assert (await message(reader))["params"]["update"]["sessionUpdate"] == "usage_update"
        native = await message(reader)
        assert native["method"] == "fs/read_text_file"
        writer.write((json.dumps({"id": native["id"], "optionId": None}) + "\n").encode())
        send(writer, 4, "session/cancel", sessionId="kesha-native")
        replies = {reply["id"]: reply for reply in [await message(reader), await message(reader)]}
        assert replies[3]["result"]["stopReason"] == "cancelled"
        accounting = replies[3]["result"]["accounting"]
        assert accounting["input_tokens"] == 2
        assert accounting["cost_usd"] == 0.2
        assert accounting["reasoning_tokens"] == 1
        assert accounting["turn_duration_ms"] > 0
        assert accounting["duration_basis"] == "turn"
        assert replies[4]["result"]["submitted"]
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(asyncio.gather(*mux.connections), 2)
        assert owner.turn_semaphore._value == owner.max_concurrent_turns

        reader, writer = await asyncio.open_unix_connection(mux.path)
        send(writer, 5, "session/open", **{**open_params, "token": "cd" * 32}, sessionId="kesha-native")
        assert "error" in await message(reader)
        send(writer, 6, "session/open", **open_params, sessionId="kesha-native")
        assert (await message(reader))["result"] == {"sessionId": "kesha-native", "audio": True}
        assert calls == ["session/new", "session/prompt"]
        send(writer, 7, "session/close", sessionId="kesha-native")
        assert (await message(reader))["result"] == {}
        writer.close()
        await writer.wait_closed()
    finally:
        await mux.close()


@pytest.mark.asyncio
async def test_lock_contention_never_runs_fallback_preflight_or_spawn(home, monkeypatch):
    import fcntl

    from app import backend_antigravity
    from app.antigravity_acp import AcpError

    owner = AcpProfile(home)
    monkeypatch.setattr(owner, "_check_settings", lambda: None)
    monkeypatch.setattr(backend_antigravity, "_has_cached_credentials", lambda _: True)
    called = []

    async def prohibited(*args, **kwargs):
        called.append(True)
        raise AssertionError("Fallback must not probe or spawn while lock is held")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", prohibited)
    with (home / ".orchestra-acp.lock").open("w") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(AcpError):
            await owner.start(before_spawn=prohibited, executable="unused")
        assert not called


@pytest.mark.asyncio
async def test_running_as_same_uid_does_not_authorize_foreign_cgroup(home, monkeypatch):
    from app.backend_antigravity import canonical_profile
    # Use the production-profile authentication policy on a temporary listener.
    monkeypatch.setattr(acp_mux, "_trusted_peer",
                        lambda writer, _: real_check(writer, canonical_profile()))
    mux = acp_mux.AcpMux(home)
    await mux.start()
    try:
        reader, writer = await asyncio.open_unix_connection(mux.path)
        assert await asyncio.wait_for(reader.read(), 2) == b""
        writer.close()
        await writer.wait_closed()
    finally:
        await mux.close()


real_check = acp_mux._trusted_peer


def test_mux_owned_reminder_budget_is_durable(home):
    for index in range(8):
        acp_mux._reserve_turn(home, f"{index:032x}", "owned_reminder", owner="owner", sid=None)
    with pytest.raises(acp_mux.AcpSessionError, match="budget"):
        acp_mux._reserve_turn(home, "f" * 32, "owned_reminder", owner="owner", sid=None)
    with pytest.raises(acp_mux.AcpSessionError, match="already used"):
        acp_mux._reserve_turn(home, "0" * 32, "telegram", owner="different", sid=None)


@pytest.mark.asyncio
async def test_mux_quota_hard_stop_uses_both_account_windows(monkeypatch):
    from app.routes import system
    for key, bucket in (("data", "gemini-weekly"), ("five_hour", "gemini-5h")):
        monkeypatch.setattr(system, "_antigravity_usage_cache",
                            {key: {bucket: {"remaining_fraction": 0.05}}})
        with pytest.raises(acp_mux.AcpSessionError, match="hard stop"):
            await acp_mux._check_quota()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cache_key", "window", "usage"), [
    ("data", "gemini-weekly", {"remaining_fraction": 0.0266}),
    ("five_hour", "gemini-5h", 95),
])
async def test_mux_reports_quota_window_before_reserving_turn(home, monkeypatch, cache_key, window, usage):
    from app.routes import system

    monkeypatch.setattr(system, "_antigravity_usage_cache", {cache_key: {window: usage}})
    mux = acp_mux.AcpMux(home)
    await mux.start()
    try:
        reader, writer = await asyncio.open_unix_connection(mux.path)
        try:
            send(writer, 1, "session/open", origin="telegram", cwd=str(home), token="a" * 64)
            assert "result" in await message(reader)
            send(writer, 2, "session/prompt", origin="telegram", model="gemini-4-neon-medium",
                 turnId="a" * 32, blocks=[{"type": "text", "text": "Read sleep log"}])
            response = await message(reader)
            assert response["id"] == 2
            assert "антибан-стоп" in response["error"]
            assert window in response["error"]
            assert "95%" in response["error"]
            assert response["accounting"]["turn_duration_ms"] > 0
            assert response["accounting"]["duration_basis"] == "turn"
            send(writer, 3, "session/prompt", origin="telegram", model=None, blocks=[])
            rejected = await message(reader)
            assert rejected["id"] == 3 and "error" in rejected
            assert rejected["accounting"]["turn_duration_ms"] > 0
            assert rejected["accounting"]["duration_basis"] == "turn"
            assert not (home / ".acp-mux-wakes.sqlite3").exists()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await mux.close()


@pytest.mark.asyncio
async def test_disconnect_during_drain_cancels_after_submission(home, monkeypatch):
    from app.antigravity_acp import AcpSessionError

    owner = AcpProfile(home)
    conn = acp_mux.Connection(home, None)
    conn.owner = owner
    conn.session_id = "stand-native"
    conn.prompt_generation = owner.transport_generation
    monkeypatch.setattr(conn, "send", lambda _: None)
    cancel = asyncio.Event()

    async def notify(method, params):
        assert (method, params["sessionId"]) == ("session/cancel", conn.session_id)
        cancel.set()

    monkeypatch.setattr(owner, "notify", notify)
    drain_entered = asyncio.Event()
    release_drain = asyncio.Event()

    async def drain():
        drain_entered.set()
        await release_drain.wait()

    writes = []
    owner.process = SimpleNamespace(
        returncode=None, stdin=SimpleNamespace(write=writes.append, drain=drain))
    conn.prompt = asyncio.create_task(owner._write(
        {"method": "session/prompt"},
        before_write=conn.before_prompt_write, on_written=conn.prompt_written))
    await asyncio.wait_for(drain_entered.wait(), 1)
    # Keep the native request active while _write returns, as the real RPC does.
    write_task, conn.prompt = conn.prompt, asyncio.create_task(cancel.wait())
    conn.disconnected = True
    await conn.cancel()
    assert not cancel.is_set()
    release_drain.set()
    await asyncio.wait_for(write_task, 1)
    await asyncio.wait_for(conn.prompt, 1)
    assert conn.cancel_sent and len(writes) == 1
    with pytest.raises(AcpSessionError, match="disconnected"):
        await owner._write({"method": "session/prompt"}, before_write=conn.before_prompt_write)
    assert len(writes) == 1


def test_mcp_servers_admits_all_8_via_launcher_and_sets_xdg_env(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mux.Path, "home", classmethod(lambda cls: tmp_path))
    configs = [
        {
            "name": "kesha",
            "command": "/opt/service/bot/.venv/bin/python3",
            "args": ["/opt/service/bot/kesha_mcp_proxy.py"],
            "env": {"KESHA_BRIDGE_AUTH_FILE": "/tmp/bridge.json"},
        },
        *[
            {
                "name": srv,
                "command": "/opt/service/bot/.venv/bin/python3",
                "args": ["/opt/service/bot/kesha_mcp_launcher.py", srv],
                "env": {},
            }
            for srv in ("yougile", "mailru", "gmail", "websearch", "ozon", "gpb", "hub-images")
        ],
    ]
    out = acp_mux._mcp_servers(configs)
    assert [s["name"] for s in out] == ["kesha", "yougile", "mailru", "gmail", "websearch", "ozon", "gpb", "hub-images"]
    for item in out:
        env_map = {e["name"]: e["value"] for e in item["env"]}
        assert env_map["HOME"] == str(tmp_path)
        assert env_map["XDG_CONFIG_HOME"] == str(tmp_path / ".config")
        assert env_map["XDG_CACHE_HOME"] == str(tmp_path / ".cache")
        assert env_map["XDG_DATA_HOME"] == str(tmp_path / ".local" / "share")

    with pytest.raises(acp_mux.AcpSessionError, match="Invalid ACP MCP environment"):
        acp_mux._mcp_servers([
            {"name": "gmail", "command": "/usr/bin/python3", "args": [], "env": {"GOOGLE_OAUTH_CLIENT_SECRET": "x"}}
        ])


@pytest.mark.parametrize("name", ["kesha", "kesha_a1b2c3d4"])
def test_mcp_servers_kesha_bridge_allows_exact_and_hex_suffix(tmp_path, monkeypatch, name):
    monkeypatch.setattr(acp_mux.Path, "home", classmethod(lambda cls: tmp_path))
    out = acp_mux._mcp_servers([
        {
            "name": name,
            "command": "/opt/service/bot/.venv/bin/python3",
            "args": ["/opt/service/bot/kesha_mcp_proxy.py"],
            "env": {"KESHA_BRIDGE_AUTH_FILE": "/tmp/bridge.json"},
        }
    ])
    assert len(out) == 1
    assert out[0]["name"] == name
    env_map = {e["name"]: e["value"] for e in out[0]["env"]}
    assert env_map["KESHA_BRIDGE_AUTH_FILE"] == "/tmp/bridge.json"
    assert env_map["HOME"] == str(tmp_path)
    assert env_map["XDG_CONFIG_HOME"] == str(tmp_path / ".config")
    assert env_map["XDG_CACHE_HOME"] == str(tmp_path / ".cache")
    assert env_map["XDG_DATA_HOME"] == str(tmp_path / ".local" / "share")


def test_mcp_servers_kesha_bridge_rejects_invalid_names_env_command_and_args(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_mux.Path, "home", classmethod(lambda cls: tmp_path))
    for bad_name in ("kesha_../x", "kesha_ABCD1234", "kesha_123", "kesha_a1b2c3d4\n", "other"):
        with pytest.raises(acp_mux.AcpSessionError, match="^Invalid ACP Kesha bridge$"):
            acp_mux._mcp_servers([
                {
                    "name": bad_name,
                    "command": "/opt/service/bot/.venv/bin/python3",
                    "args": ["/opt/service/bot/kesha_mcp_proxy.py"],
                    "env": {"KESHA_BRIDGE_AUTH_FILE": "/tmp/bridge.json"},
                }
            ])

    with pytest.raises(acp_mux.AcpSessionError, match="^Invalid ACP MCP environment$"):
        acp_mux._mcp_servers([
            {
                "name": "kesha_a1b2c3d4",
                "command": "/opt/service/bot/.venv/bin/python3",
                "args": ["/opt/service/bot/kesha_mcp_proxy.py"],
                "env": {"KESHA_BRIDGE_AUTH_FILE": "/tmp/b.json", "EXTRA": "1"},
            }
        ])

    for bad_cmd, bad_args in (
        ("/usr/bin/bash", ["/opt/service/bot/kesha_mcp_proxy.py"]),
        ("/opt/service/bot/.venv/bin/python3", ["/opt/service/bot/other_proxy.py"]),
        ("/opt/service/bot/.venv/bin/python3", ["/opt/service/bot/kesha_mcp_proxy.py", "extra"]),
    ):
        with pytest.raises(acp_mux.AcpSessionError, match="^Invalid ACP Kesha bridge$"):
            acp_mux._mcp_servers([
                {
                    "name": "kesha_a1b2c3d4",
                    "command": bad_cmd,
                    "args": bad_args,
                    "env": {"KESHA_BRIDGE_AUTH_FILE": "/tmp/bridge.json"},
                }
            ])


@pytest.mark.asyncio
async def test_mux_reasoning_counter_precedes_estimate_and_rebases(home):
    owner = AcpProfile(home)
    conn = acp_mux.Connection(home, None)
    conn.owner, conn.session_id = owner, "native"
    owner.usage_totals["native"] = {"thinking_tokens": 40}
    conn.turn_thinking_chars = 24
    conn.reported_usage = {"thinking_tokens": 47}

    assert conn.account({"usage": {"reasoning_tokens": 45}})["reasoning_tokens"] == 5
    assert conn.account({"usage": {"thinking_tokens": 45}})["reasoning_tokens"] == 0
    assert conn.account({"usage": {"thinking_tokens": 2}})["reasoning_tokens"] == 2

    conn.reported_usage = {}
    assert conn.account({})["reasoning_tokens"] == 6
    # A report after a missing cumulative sample cannot be assigned to this step.
    assert conn.account({"usage": {"thinking_tokens": 80}})["reasoning_tokens"] == 6
    assert conn.account({"usage": {"thinking_tokens": 83}})["reasoning_tokens"] == 3


@pytest.mark.asyncio
async def test_mux_reasoning_reset_does_not_repeat_primary_tokens_or_cost(home):
    owner = AcpProfile(home)
    conn = acp_mux.Connection(home, None)
    conn.owner, conn.session_id = owner, "native"
    owner.usage_totals["native"] = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens"), 0,
    )
    owner.cost_totals["native"] = 0.0
    conn.reported_cost = 0.1
    usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 50}
    assert conn.account({"usage": {**usage, "thinking_tokens": 21}})["cost_usd"] == 0.1
    assert conn.account({"usage": {**usage, "thinking_tokens": 3}}) == {
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
        "reasoning_tokens": 3, "cost_usd": 0,
        "accuracy": "reported", "api_calls": 1, "warm_cache": True,
        "usage_steps": [], "context_tokens": None, "context_reset": None,
        "quota_delta_pct": None, "quota_delta_5h_pct": None, "quota_delta_shared": None,
        "reported": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                     "thinking_tokens": 3, "cost_usd": 0},
    }


def estimation_connection(home, owner, sid):
    conn = acp_mux.Connection(home, None)
    conn.owner, conn.session_id = owner, sid
    conn.turn_context_used = 10_000
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize("sid,elapsed,release,warm", [
    pytest.param("native", 30, False, True, id="warm-reconnect"),
    pytest.param("native", ANTIGRAVITY_CACHE_TTL_SEC + 100, False, False, id="expired"),
    pytest.param("other", 10, False, False, id="different-session"),
    pytest.param("native", 310, True, True, id="released"),
])
async def test_mux_v1_reconnect_cache_estimate(home, monkeypatch, sid, elapsed, release, warm):
    now_ts = 10_000.0
    monkeypatch.setattr(acp_mux, "time", SimpleNamespace(time=lambda: now_ts))
    owner = AcpProfile(home)
    owner.sessions.add("native")
    first = estimation_connection(home, owner, "native").account({})
    assert first["warm_cache"] is False
    assert first["input_tokens"] == first["context_tokens"] == 10_000

    now_ts += elapsed
    if release:
        await owner.release_session("native")
        assert "native" not in owner.sessions
    reconnected = estimation_connection(home, owner, sid)
    assert reconnected.version == 1 and reconnected.last_turn_at is None
    second = reconnected.account({})
    assert second["warm_cache"] is warm
    assert second["input_tokens"] == (0 if warm else first["input_tokens"])
    if warm:
        assert second["cost_usd"] < first["cost_usd"]


@pytest.mark.parametrize("owner_type", [
    pytest.param(SimpleNamespace, id="writable"),
    pytest.param(namedtuple("ReadOnlyOwner", "usage_totals cost_totals"), id="read-only"),
])
def test_mux_estimates_with_owner_stub(home, owner_type):
    owner = owner_type(usage_totals={}, cost_totals={})
    conn = estimation_connection(home, owner, "native")
    assert conn.account({})["warm_cache"] is False
    if owner_type is SimpleNamespace:
        assert owner.session_last_turn_at == {"native": conn.last_turn_at}


@pytest.mark.asyncio
async def test_mux_cache_write_prunes_expired_sessions(home, monkeypatch):
    now_ts = 10_000.0
    monkeypatch.setattr(acp_mux, "time", SimpleNamespace(time=lambda: now_ts))
    owner = AcpProfile(home)
    owner.session_last_turn_at = dict.fromkeys(
        (f"expired-{i}" for i in range(255)), now_ts - ANTIGRAVITY_CACHE_TTL_SEC,
    )
    owner.session_last_turn_at.update(missing=None, recent=now_ts - 30)

    estimation_connection(home, owner, "native").account({})

    assert owner.session_last_turn_at == {"recent": now_ts - 30, "native": now_ts}


@pytest.mark.asyncio
async def test_mux_restart_uses_persisted_context_and_turn_start(home, monkeypatch):
    now = 10_000.0
    monkeypatch.setattr(acp_mux, "time", SimpleNamespace(time=lambda: now))
    first = estimation_connection(home, AcpProfile(home), "native")
    first.turn_model = "gemini-4-neon-medium"
    first.turn_context_used = 180_000
    first.account({})
    assert (home / ".acp-mux-steps.sqlite3").is_file()
    assert acp_mux._session_state(home, "native") == (now, 180_000)

    now += 50 * 60
    resumed = estimation_connection(home, AcpProfile(home), "native")
    resumed.turn_model = first.turn_model
    resumed.send = lambda message: None
    acp_mux._begin_accounting(resumed, {"lastTurnAt": 1})
    try:
        for used in (80_000, 80_000, 83_000):
            resumed.update({"sessionUpdate": "usage_update", "used": used, "size": 200_000})
        now += 7 * 60
        result = resumed.account({})
    finally:
        resumed.quota_turn.close()
    assert result["warm_cache"] and result["cache_read_tokens"] == 163_000
    assert result["usage_steps"] == [80_000, 83_000]
    assert result["api_calls"] == 2
    assert result["context_reset"] == {
        "detected": True, "kind": "hidden_autocompact", "prev_tokens": 180_000,
        "new_tokens": 80_000, "prev_pct": 90, "new_pct": 40, "session_id": "native",
    }
    assert resumed.owner.session_last_turn_at["native"] == now
    assert acp_mux._session_state(home, "native") == (now, 83_000)
    assert acp_mux._session_state(home, "other") is None


@pytest.mark.asyncio
async def test_mux_predecessor_close_requires_idle_same_app_binding(home, monkeypatch):
    owner = AcpProfile(home)
    conn = acp_mux.Connection(home, None)
    conn.owner, conn.session_id, conn.app_session_id = owner, "new", "app"
    conn.version = 2
    conn.lease_epoch, conn.prompt_generation = owner.epoch, owner.transport_generation
    owner.mux_leases["new"] = conn
    owner.sessions.update(("new", "old", "foreign"))
    bind_session(owner, "old", "app")
    bind_session(owner, "foreign", "other")
    owner.mux_idle_tasks.update(old=object(), foreign=object())
    owner.mux_leases["old"] = object()
    with pytest.raises(antigravity_acp.AcpSessionError):
        await conn.v2_request(1, "session/close", {"sessionId": "old"})
    owner.mux_leases.pop("old")
    with pytest.raises(ValueError, match="foreign"):
        await conn.v2_request(2, "session/close", {"sessionId": "foreign"})
    assert await conn.v2_request(3, "session/close", {"sessionId": "old"}) == {}
    assert owner.sessions == {"new", "foreign"}
    assert conn._lease_current() and not conn.closed_session


def test_cache_history_failure_keeps_owner_timing_and_terminal(home, monkeypatch):
    def unavailable(_):
        raise OSError("history unavailable")

    monkeypatch.setattr(acp_mux, "_step_ledger", unavailable)
    owner = SimpleNamespace(usage_totals={}, cost_totals={})
    first = estimation_connection(home, owner, "native").account({})
    second = estimation_connection(home, owner, "native").account({})
    assert first["accuracy"] == second["accuracy"] == "estimated"
    assert not first["warm_cache"] and second["warm_cache"]


@pytest.mark.asyncio
async def test_mux_concurrent_shutdown_releases_listener_lock_once(home, monkeypatch):
    mux = acp_mux.AcpMux(home)
    await mux.start()
    wait_closed = mux.server.wait_closed

    async def delayed_close():
        await asyncio.sleep(0)
        await wait_closed()

    monkeypatch.setattr(mux.server, "wait_closed", delayed_close)
    await asyncio.gather(mux.close(), mux.close())
    assert not mux.path.exists()
    replacement = acp_mux.AcpMux(home)
    await replacement.start()
    await replacement.close()


@pytest.mark.asyncio
async def test_mux_v1_sqlite_error_returns_error_and_keeps_connection_alive(home, monkeypatch, caplog):
    import sqlite3

    calls = []

    async def fake_open(self, params):
        calls.append(params.get("sessionId"))
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked secret-token-value")
        return {"sessionId": params.get("sessionId"), "audio": False}

    monkeypatch.setattr(acp_mux.Connection, "open", fake_open)
    mux = acp_mux.AcpMux(home)
    await mux.start()
    try:
        reader, writer = await asyncio.open_unix_connection(mux.path)
        send(writer, 1, "session/open", origin="telegram", sessionId="s1", cwd=str(home), token="a" * 64)
        first = await message(reader)
        assert first["id"] == 1 and "error" in first
        assert "secret-token-value" not in caplog.text

        send(writer, 2, "session/open", origin="telegram", sessionId="s2", cwd=str(home), token="a" * 64)
        second = await message(reader)
        assert second == {"id": 2, "result": {"sessionId": "s2", "audio": False}}
        assert calls == ["s1", "s2"]

        writer.close()
        await writer.wait_closed()
    finally:
        await mux.close()
