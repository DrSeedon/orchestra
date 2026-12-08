"""V-1358 regression suite for Antigravity ACP mux, watchdog, steer, delivery, and diagnostics."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import acp_mux, antigravity_acp as acp, backend_antigravity as agy, db, message_deliveries
from app.acp_mux_client import AcpMuxClient, MuxRefused
from app.events import InjectedMessage, MessageProvenance
from tests.test_acp_mux_v2_daemon_v1349 import MODEL, connect, listener, short_path, vendor  # noqa: F401

USER = MessageProvenance("user", ("owner",))


class _FakePipeProcess:
    """In-memory stdio subprocess stub for exercising real AcpProfile._read / request."""

    def __init__(self):
        self.pid = 999999
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.written: list[dict] = []
        self._write_event = asyncio.Event()
        self._wait_future = asyncio.get_running_loop().create_future()
        self.stdin = SimpleNamespace(write=self._on_write, drain=self._drain)

    def _on_write(self, data: bytes):
        for line in data.decode().splitlines():
            if line.strip():
                msg = json.loads(line)
                self.written.append(msg)
                if msg.get("method") == "session/resume" and "id" in msg:
                    sid = (msg.get("params") or {}).get("sessionId", "sid-live")
                    self.push({
                        "id": msg["id"],
                        "result": {
                            "sessionId": sid,
                            "models": {
                                "currentModelId": MODEL,
                                "availableModels": [{"modelId": MODEL}],
                            },
                        },
                    })
        self._write_event.set()

    async def _drain(self):
        await asyncio.sleep(0)

    def push(self, payload: dict):
        self.stdout.feed_data((json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode())

    def push_eof(self):
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = 1
        if not self._wait_future.done():
            self._wait_future.set_result(1)

    async def wait(self):
        if self.returncode is not None:
            return self.returncode
        self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        if not self._wait_future.done():
            self._wait_future.set_result(0)
        return 0

    async def wait_for_method(self, method: str, *, count: int = 1, timeout: float = 2.0) -> dict:
        async with asyncio.timeout(timeout):
            while True:
                matches = [m for m in self.written if m.get("method") == method]
                if len(matches) >= count:
                    return matches[count - 1]
                self._write_event.clear()
                await self._write_event.wait()


def _make_live_profile(tmp_path: Path, monkeypatch) -> tuple[acp.AcpProfile, _FakePipeProcess]:
    home = tmp_path / "profile"
    home.mkdir(mode=0o700, exist_ok=True)
    owner = acp.AcpProfile(home)
    proc = _FakePipeProcess()
    owner.process = proc
    owner.sessions.add("sid-live")
    owner.capabilities = {"sessionCapabilities": {"resume": {}, "close": {}}}
    owner._reader = asyncio.create_task(owner._read())
    owner._stderr = asyncio.create_task(owner._drain_stderr())
    monkeypatch.setattr(acp.os, "killpg", lambda _pid, _sig: None)
    return owner, proc


def _open_steps(home: Path) -> list[sqlite3.Row]:
    path = home / ".acp-mux-steps.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM steps").fetchall()


def _sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# RC-1 (P0): Confirmed terminal in cancel window must NOT become uncertain_session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rc1_deadline_cancel_confirmed_result_raises_typed_and_settles_mux_step(
    tmp_path, monkeypatch, caplog,
):
    caplog.set_level(logging.WARNING)
    with short_path(tmp_path) as sock_root:
        owner, proc = _make_live_profile(sock_root, monkeypatch)
        home = owner.home
        owner.prompt_idle_timeout = 0.08
        owner.prompt_cancel_timeout = 1.0
        owner._prompt_start_interval = 0.0
        owner.epoch = "epoch"
        owner.model_states["sid-live"] = {
            "config_id": None, "current": MODEL, "available": {MODEL},
            "thought_config_id": None, "current_thought": None,
            "thought_available": set(), "legacy_available": set(),
            "model_present": True, "thought_present": False,
        }

        monkeypatch.setattr(acp_mux, "get_profile", lambda _h: owner)
        monkeypatch.setattr(acp_mux, "cached_profile", lambda _h: owner)
        monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
        monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
        monkeypatch.setattr(acp_mux, "record_provider_activity", lambda _: None)
        monkeypatch.setattr(acp_mux, "profile_epoch", lambda _: "epoch")
        monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
        monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
        monkeypatch.setattr(owner, "_check_settings", lambda: None)
        monkeypatch.setattr(owner, "start", AsyncMock())

        bindings = {"sid-live": "app-rc1"}

        def fake_bind(_owner, sid, app_id, *, resume=False, require_unbound=False):
            if resume and bindings.get(sid) != app_id:
                raise acp.AcpSessionError("wrong durable owner")
            bindings[sid] = app_id

        monkeypatch.setattr(acp_mux, "bind_session", fake_bind)

        async def respond_on_cancel():
            prompt_msg = await proc.wait_for_method("session/prompt")
            await proc.wait_for_method("session/cancel")
            proc.push({"id": prompt_msg["id"], "result": {"stopReason": "cancelled"}})

        responder = asyncio.create_task(respond_on_cancel())
        try:
            async with listener(home, "orchestra"):
                client = AcpMuxClient(home)
                await client.connect()
                try:
                    # Force config hash match so attach uses existing sid-live directly.
                    lease = await client.prepare_session(
                        app_session_id="app-rc1", cwd=home, model=MODEL, resume_session_id="sid-live",
                    )
                    assert lease["sessionId"] == "sid-live"
                    with pytest.raises(MuxRefused) as exc_info:
                        async for _ in client.prompt_turn(
                            session_id="sid-live", logical_turn_id="lt-1", step_id="st-1",
                            blocks=[{"type": "text", "text": "hello"}], model=MODEL,
                        ):
                            pass
                    assert exc_info.value.code == "cancelled"
                    assert exc_info.value.submission == "written"
                    assert "sid-live" not in owner.uncertain_sessions

                    rows = _open_steps(home)
                    assert len(rows) == 1
                    assert rows[0]["step_id"] == "st-1"
                    assert rows[0]["terminal"] == 1
                finally:
                    await client.disconnect()

                # Next session/prepare(resumeSessionId=sid-live) MUST succeed (SID not poisoned!).
                client2 = AcpMuxClient(home)
                await client2.connect()
                try:
                    lease2 = await client2.prepare_session(
                        app_session_id="app-rc1", cwd=home, model=MODEL, resume_session_id="sid-live",
                    )
                    assert lease2["sessionId"] == "sid-live"
                finally:
                    await client2.disconnect()

            await asyncio.wait_for(responder, 2)
        finally:
            responder.cancel()
            await asyncio.gather(responder, return_exceptions=True)
            await owner.close("test done")

    assert any("reason=deadline_cancelled" in rec.message and _sid_hash("sid-live") in rec.message
               for rec in caplog.records)


@pytest.mark.asyncio
async def test_rc1_deadline_cancel_confirmed_rpc_rejected_raises_typed_and_settles_step(
    tmp_path, monkeypatch,
):
    owner, proc = _make_live_profile(tmp_path, monkeypatch)
    owner.prompt_idle_timeout = 0.08
    owner.prompt_cancel_timeout = 1.0
    owner._prompt_start_interval = 0.0
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)

    async def reject_on_cancel():
        prompt_msg = await proc.wait_for_method("session/prompt")
        await proc.wait_for_method("session/cancel")
        proc.push({"id": prompt_msg["id"], "error": {"code": -32001, "message": "cancelled by peer"}})

    responder = asyncio.create_task(reject_on_cancel())
    try:
        with pytest.raises(acp.AcpCancelledAfterDeadline) as exc_info:
            await owner.request(
                "session/prompt",
                {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "ping"}]},
            )
        assert exc_info.value.terminal_confirmed is True
        assert isinstance(exc_info.value.rpc_error, acp.AcpRPCRejected)
        assert exc_info.value.rpc_error.code == -32001
        assert "sid-live" not in owner.uncertain_sessions
        await asyncio.wait_for(responder, 2)
    finally:
        responder.cancel()
        await asyncio.gather(responder, return_exceptions=True)
        await owner.close("test done")


# ---------------------------------------------------------------------------
# RC-2 (P0): Stop .acp-mux-steps.sqlite3 from permanently poisoning native SIDs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rc2_dead_generation_settled_automatically_while_live_generation_still_blocks(vendor):
    fake, home = vendor
    async with listener(home, "orchestra") as mux:
        async with connect(mux) as client:
            await client.hello()
            prepared = await client.prepare(home)
            sid = prepared["sessionId"]
            live_gen = prepared["generation"]

        # 1. Insert an unsettled step from a DEAD generation -> prepare MUST auto-settle & succeed.
        dead_step = ("orch", "lt-dead", "step-dead", "dead-generation-0000")
        acp_mux._record_step(home, "epoch", sid, dead_step)
        async with connect(mux) as client:
            await client.hello()
            resumed = await client.prepare(home, resumeSessionId=sid)
            assert resumed["sessionId"] == sid
        rows = {r["step_id"]: r["terminal"] for r in _open_steps(home)}
        assert rows["step-dead"] == 1

        # 2. Insert an unsettled step from the LIVE generation -> prepare MUST reject with uncertain_session.
        live_step = ("orch", "lt-live", "step-live", live_gen)
        acp_mux._record_step(home, "epoch", sid, live_step)
        async with connect(mux) as client:
            await client.hello()
            reply = await client.call(
                "session/prepare", appSessionId="orch", cwd=str(home), model=MODEL, resumeSessionId=sid,
            )
            assert reply["error"]["code"] == "uncertain_session"

        # 3. Simulate agy process exit/failure -> dead generation is settled & prepare succeeds!
        owner = acp_mux.cached_profile(home)
        owner.failure = "ACP stream ended/invalid; operator recovery required"
        owner.process = None

        async def restart_owner():
            owner.failure = ""
            owner.transport_generation = uuid.uuid4().hex
            await fake.start(owner)

        owner.start = restart_owner
        async with connect(mux) as client:
            await client.hello()
            recovered = await client.prepare(home, resumeSessionId=sid)
            assert recovered["sessionId"] == sid
        rows = {r["step_id"]: r["terminal"] for r in _open_steps(home)}
        assert rows["step-live"] == 1


@pytest.mark.asyncio
async def test_rc2_late_terminal_in_profile_settles_mux_sqlite_step_row(tmp_path, monkeypatch):
    with short_path(tmp_path) as sock_root:
        owner, proc = _make_live_profile(sock_root, monkeypatch)
        home = owner.home
        owner.prompt_idle_timeout = 0.06
        owner.prompt_cancel_timeout = 0.05
        owner._prompt_start_interval = 0.0
        owner.epoch = "epoch"
        owner.model_states["sid-live"] = {
            "config_id": None, "current": MODEL, "available": {MODEL},
            "thought_config_id": None, "current_thought": None,
            "thought_available": set(), "legacy_available": set(),
            "model_present": True, "thought_present": False,
        }

        monkeypatch.setattr(acp_mux, "get_profile", lambda _h: owner)
        monkeypatch.setattr(acp_mux, "cached_profile", lambda _h: owner)
        monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
        monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
        monkeypatch.setattr(acp_mux, "record_provider_activity", lambda _: None)
        monkeypatch.setattr(acp_mux, "profile_epoch", lambda _: "epoch")
        monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
        monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)
        monkeypatch.setattr(owner, "_check_settings", lambda: None)
        monkeypatch.setattr(owner, "start", AsyncMock())
        monkeypatch.setattr(acp_mux, "bind_session", lambda *a, **k: None)

        try:
            async with listener(home, "orchestra"):
                client = AcpMuxClient(home)
                await client.connect()
                try:
                    await client.prepare_session(
                        app_session_id="app-late", cwd=home, model=MODEL, resume_session_id="sid-live",
                    )
                    # Prompt hits idle timeout and cancel window expires without reply -> quarantined + terminal=0.
                    with pytest.raises(MuxRefused) as exc_info:
                        async for _ in client.prompt_turn(
                            session_id="sid-live", logical_turn_id="lt-late", step_id="st-late",
                            blocks=[{"type": "text", "text": "hang"}], model=MODEL,
                        ):
                            pass
                    assert exc_info.value.code == "uncertain_session"
                finally:
                    await client.disconnect()

                assert "sid-live" in owner.uncertain_sessions
                rows = _open_steps(home)
                assert len(rows) == 1 and rows[0]["terminal"] == 0

                # While still unconfirmed, resume MUST be blocked.
                client_blocked = AcpMuxClient(home)
                await client_blocked.connect()
                try:
                    with pytest.raises(MuxRefused) as blocked_exc:
                        await client_blocked.prepare_session(
                            app_session_id="app-late", cwd=home, model=MODEL, resume_session_id="sid-live",
                        )
                    assert blocked_exc.value.code == "uncertain_session"
                finally:
                    await client_blocked.disconnect()

                # Now late terminal response arrives in AcpProfile._read!
                prompt_msg = next(m for m in proc.written if m.get("method") == "session/prompt")
                proc.push({"id": prompt_msg["id"], "result": {"stopReason": "cancelled"}})
                for _ in range(50):
                    if "sid-live" not in owner.uncertain_sessions:
                        break
                    await asyncio.sleep(0.01)

                assert "sid-live" not in owner.uncertain_sessions
                rows = _open_steps(home)
                assert len(rows) == 1 and rows[0]["terminal"] == 1

                # Resume now SUCCEEDS!
                client_ok = AcpMuxClient(home)
                await client_ok.connect()
                try:
                    resumed = await client_ok.prepare_session(
                        app_session_id="app-late", cwd=home, model=MODEL, resume_session_id="sid-live",
                    )
                    assert resumed["sessionId"] == "sid-live"
                finally:
                    await client_ok.disconnect()
        finally:
            await owner.close("test done")


@pytest.mark.asyncio
async def test_rc2_cancelled_error_during_mux_drain_leaves_no_ghost_open_rows(vendor):
    fake, home = vendor
    mux = acp_mux.AcpMux(home, peer_auth=lambda *_: "orchestra")
    await mux.start()
    client = AcpMuxClient(home)
    await client.connect()
    turn_task = None
    try:
        lease = await client.prepare_session(app_session_id="orch-drain", cwd=home, model=MODEL)
        sid = lease["sessionId"]
        submitted = asyncio.Event()

        async def run_turn():
            async for _ in client.prompt_turn(
                session_id=sid, logical_turn_id="lt-drain", step_id="st-drain",
                blocks=[{"type": "text", "text": "in-flight"}], model=MODEL,
                on_submitted=submitted.set,
            ):
                pass

        turn_task = asyncio.create_task(run_turn())
        await asyncio.wait_for(submitted.wait(), 3)
        rows = _open_steps(home)
        assert len(rows) == 1 and rows[0]["terminal"] == 0

        # Trigger mux shutdown/drain while prompt is still in flight.
        await mux.close()
        rows_after = _open_steps(home)
        assert all(r["terminal"] == 1 for r in rows_after)
    finally:
        if turn_task is not None and not turn_task.done():
            turn_task.cancel()
        if turn_task is not None:
            await asyncio.gather(turn_task, return_exceptions=True)
        await client.disconnect()
        if mux.server is not None:
            await mux.close()


# ---------------------------------------------------------------------------
# RC-3 (P0): Tool-aware idle watchdog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rc3_open_native_tool_suspends_idle_watchdog_and_resumes_after_close(tmp_path, monkeypatch):
    owner, proc = _make_live_profile(tmp_path, monkeypatch)
    owner.prompt_idle_timeout = 0.12
    owner.prompt_max_timeout = 2.0
    owner.prompt_cancel_timeout = 0.2
    owner._prompt_start_interval = 0.0
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)

    async def driver_ok():
        prompt_msg = await proc.wait_for_method("session/prompt", count=1)
        # Open tool 1 (in_progress) and stay silent well beyond prompt_idle_timeout (0.12s).
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call", "toolCallId": "ffmpeg-1", "status": "in_progress"},
            },
        })
        await asyncio.sleep(0.28)
        # Open tool 2 (missing status -> treated as open), close tool 1 -> still open!
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call", "toolCallId": "ffmpeg-2"},
            },
        })
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call_update", "toolCallId": "ffmpeg-1", "status": "completed"},
            },
        })
        await asyncio.sleep(0.22)
        assert not any(m.get("method") == "session/cancel" for m in proc.written)
        # Close tool 2 and complete turn.
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call_update", "toolCallId": "ffmpeg-2", "status": "completed"},
            },
        })
        proc.push({"id": prompt_msg["id"], "result": {"stopReason": "end_turn"}})

    driver = asyncio.create_task(driver_ok())
    try:
        res = await owner.request(
            "session/prompt",
            {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "run ffmpeg"}]},
        )
        assert res["stopReason"] == "end_turn"
        assert not owner._open_tools.get("sid-live")
        await asyncio.wait_for(driver, 2)

        # Second prompt: tool opens, closes, then model goes silent -> idle watchdog MUST fire!
        async def driver_idle_after_close():
            prompt_msg = await proc.wait_for_method("session/prompt", count=2)
            proc.push({
                "method": "session/update",
                "params": {
                    "sessionId": "sid-live",
                    "update": {"sessionUpdate": "tool_call", "toolCallId": "cmd-1", "status": "pending"},
                },
            })
            await asyncio.sleep(0.20)  # longer than idle_timeout, still alive
            assert not any(m.get("method") == "session/cancel" for m in proc.written)
            proc.push({
                "method": "session/update",
                "params": {
                    "sessionId": "sid-live",
                    "update": {"sessionUpdate": "tool_call_update", "toolCallId": "cmd-1", "status": "completed"},
                },
            })
            # Now silent -> wait for session/cancel and confirm it.
            await proc.wait_for_method("session/cancel", count=1)
            proc.push({"id": prompt_msg["id"], "result": {"stopReason": "cancelled"}})

        driver2 = asyncio.create_task(driver_idle_after_close())
        try:
            with pytest.raises(acp.AcpCancelledAfterDeadline):
                await owner.request(
                    "session/prompt",
                    {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "hang after tool"}]},
                )
            await asyncio.wait_for(driver2, 2)
        finally:
            driver2.cancel()
            await asyncio.gather(driver2, return_exceptions=True)
    finally:
        driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)
        await owner.close("test done")


@pytest.mark.asyncio
async def test_rc3_open_native_tool_still_respects_hard_max_timeout_cap(tmp_path, monkeypatch):
    owner, proc = _make_live_profile(tmp_path, monkeypatch)
    owner.prompt_idle_timeout = 0.08
    owner.prompt_max_timeout = 0.25
    owner.prompt_cancel_timeout = 0.5
    owner._prompt_start_interval = 0.0
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)

    async def driver():
        prompt_msg = await proc.wait_for_method("session/prompt")
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call", "toolCallId": "stuck-tool", "status": "in_progress"},
            },
        })
        await proc.wait_for_method("session/cancel")
        proc.push({"id": prompt_msg["id"], "result": {"stopReason": "cancelled"}})

    task = asyncio.create_task(driver())
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(acp.AcpCancelledAfterDeadline):
            await owner.request(
                "session/prompt",
                {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "forever"}]},
            )
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed >= 0.20, f"should wait for hard max cap (0.25s), not idle (0.08s); got {elapsed:.3f}s"
        assert not owner._open_tools.get("sid-live")
        await asyncio.wait_for(task, 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await owner.close("test done")


@pytest.mark.asyncio
async def test_rc3_already_terminal_tool_call_does_not_suspend_idle_watchdog(tmp_path, monkeypatch):
    owner, proc = _make_live_profile(tmp_path, monkeypatch)
    owner.prompt_idle_timeout = 0.10
    owner.prompt_max_timeout = 2.0
    owner.prompt_cancel_timeout = 0.5
    owner._prompt_start_interval = 0.0
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)

    async def driver():
        prompt_msg = await proc.wait_for_method("session/prompt")
        proc.push({
            "method": "session/update",
            "params": {
                "sessionId": "sid-live",
                "update": {"sessionUpdate": "tool_call", "toolCallId": "instant-fail", "status": "failed"},
            },
        })
        await proc.wait_for_method("session/cancel")
        proc.push({"id": prompt_msg["id"], "result": {"stopReason": "cancelled"}})

    task = asyncio.create_task(driver())
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(acp.AcpCancelledAfterDeadline):
            await owner.request(
                "session/prompt",
                {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "instant fail tool"}]},
            )
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 0.8, f"already-terminal tool must not hold idle watchdog to max cap; got {elapsed:.3f}s"
        await asyncio.wait_for(task, 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await owner.close("test done")


# ---------------------------------------------------------------------------
# RC-4 (P0): Early steer must not orphan the first sender's Future
# ---------------------------------------------------------------------------


class _DelayedStartOwner:
    """Fake owner whose start() blocks on a gate so an early steer arrives before batching."""

    def __init__(self, *, fail_start: Exception | None = None):
        self.home = Path("/tmp/synthetic-rc4")
        self.epoch = 1
        self.capabilities = {"sessionCapabilities": {"resume": {}}}
        self.sessions = {"sid-rc4"}
        self.listeners = {}
        self.permission_handlers = {}
        self.uncertain_sessions = set()
        self.recovery_cleanup_needed = False
        self.cost_totals = {"sid-rc4": 0.0}
        self.usage_totals = {"sid-rc4": {"input_tokens": 0, "output_tokens": 0}}
        self.model_states = {
            "sid-rc4": {
                "current": MODEL, "available": {MODEL}, "config_id": None,
                "thought_config_id": None, "current_thought": None,
                "thought_available": set(), "legacy_available": set(),
            }
        }
        self.failure = ""
        self._permanent_failure = False
        self._setup_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._session_locks = {}
        self.process = SimpleNamespace(returncode=None)
        self.start_entered = asyncio.Event()
        self.release_start = asyncio.Event()
        self.fail_start = fail_start
        self.prompts = []

    def published_models(self, _state=None):
        return {MODEL}

    def session_lock(self, sid):
        return self._session_locks.setdefault(sid, asyncio.Lock())

    def turn_slot(self, _backend):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _slot():
            yield lambda: None

        return _slot()

    async def start(self):
        self.start_entered.set()
        await self.release_start.wait()
        if self.fail_start is not None:
            raise self.fail_start

    async def notify(self, _method, _params):
        return None

    async def request(self, method, params, *, before_write=None, on_written=None, steered=False):
        if method == "session/prompt":
            if before_write is not None:
                await before_write()
            self.prompts.append(params)
            if on_written is not None:
                on_written()
            return {"stopReason": "end_turn"}
        return {}


def _make_rc4_backend(owner, monkeypatch):
    from app import native_requests, provider_safety

    monkeypatch.setattr(provider_safety, "verify_provider_egress", AsyncMock())
    monkeypatch.setattr(provider_safety, "record_provider_activity", lambda *_: None)
    monkeypatch.setattr(provider_safety, "get_antigravity_cooldown", lambda: None)
    monkeypatch.setattr(agy, "canonical_profile", lambda _p="": owner.home)
    monkeypatch.setattr(native_requests, "profile_epoch", lambda _h: 1)
    monkeypatch.setattr(native_requests, "bind_session", lambda *a, **k: None)
    ctx = SimpleNamespace(
        model="antigravity/" + MODEL, cwd="/tmp", system_prompt="",
        mcp_servers={}, context_limit=1000, resume_session_id="sid-rc4", profile="", effort=None,
    )
    b = agy.AntigravityBackend(ctx)
    b.home = owner.home
    b._owner = owner
    return b


@pytest.mark.asyncio
async def test_rc4_early_steer_before_first_write_resolves_both_futures_and_callbacks(monkeypatch):
    owner = _DelayedStartOwner()
    backend = _make_rc4_backend(owner, monkeypatch)
    callbacks = []

    async def cb1():
        callbacks.append("cb1")

    async def cb2():
        callbacks.append("cb2")

    await backend.send(InjectedMessage("first msg", USER, "e1"), before_submit=cb1)
    fut1 = backend._submission
    w1 = asyncio.create_task(backend.wait_for_submission())
    await asyncio.wait_for(owner.start_entered.wait(), 2)

    # Second send arrives BEFORE first prompt batch is even assembled/written!
    await backend.send(InjectedMessage("second early steer", USER, "e2"), before_submit=cb2)
    fut2 = backend._submission
    w2 = asyncio.create_task(backend.wait_for_submission())
    assert fut1 is not fut2

    owner.release_start.set()
    await asyncio.wait_for(asyncio.gather(w1, w2), 2)
    assert fut1.done() and fut1.exception() is None
    assert fut2.done() and fut2.exception() is None
    assert callbacks == ["cb1", "cb2"]
    assert len(owner.prompts) == 1
    sent_text = owner.prompts[0]["prompt"][-1]["text"]
    assert "first msg" in sent_text and "second early steer" in sent_text

    events = [e async for e in backend.events()]
    await backend._task
    assert any(e.type == "turn_end" and e.metadata["ok"] for e in events)


@pytest.mark.asyncio
async def test_rc4_early_steer_start_failure_settles_both_futures(monkeypatch):
    owner = _DelayedStartOwner(fail_start=acp.AcpSessionError("start failed"))
    backend = _make_rc4_backend(owner, monkeypatch)

    await backend.send(InjectedMessage("first msg", USER, "e1"))
    fut1 = backend._submission
    await asyncio.wait_for(owner.start_entered.wait(), 2)

    await backend.send(InjectedMessage("second early steer", USER, "e2"))
    fut2 = backend._submission

    owner.release_start.set()
    results = await asyncio.wait_for(asyncio.gather(fut1, fut2, return_exceptions=True), 2)
    assert [type(r) for r in results] == [acp.AcpSessionError, acp.AcpSessionError]
    assert [str(r) for r in results] == ["start failed", "start failed"]

    [e async for e in backend.events()]
    await backend._task


@pytest.mark.asyncio
async def test_rc4_early_steer_interrupt_before_write_settles_both_futures(monkeypatch):
    owner = _DelayedStartOwner()
    backend = _make_rc4_backend(owner, monkeypatch)

    await backend.send(InjectedMessage("first msg", USER, "e1"))
    fut1 = backend._submission
    await asyncio.wait_for(owner.start_entered.wait(), 2)

    await backend.send(InjectedMessage("second early steer", USER, "e2"))
    fut2 = backend._submission

    assert await backend.interrupt() is True
    results = await asyncio.wait_for(asyncio.gather(fut1, fut2, return_exceptions=True), 2)
    assert all(isinstance(r, acp.AcpError) for r in results)
    [e async for e in backend.events()]


# ---------------------------------------------------------------------------
# RC-6 (P1): Stop infinite 60s message_delivery_failed -> antigravity_interactive_only loop
# ---------------------------------------------------------------------------


def _session_row(sid: str, name: str, scope: str, *, model: str = "antigravity/" + MODEL):
    return {
        "id": sid,
        "name": name,
        "scope": scope,
        "cwd": "/tmp/" + name,
        "model": model,
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": "/tmp/" + name,
        "branch": "main",
        "base_branch": "main",
        "needs_switch": 0,
        "task_id": "V-1358",
        "role": "orchestrator",
        "is_orchestrator": True,
        "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "parent_name": "",
    }


@pytest.mark.asyncio
async def test_rc6_verified_delivery_failure_admitted_and_stops_infinite_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "rc6.sqlite")
    db.init_db()
    scope = str(tmp_path)
    src = _session_row("agy-orch-1", "agy-orch", scope)
    other = _session_row("agy-other-2", "agy-other", scope)
    dst = _session_row("worker-1", "worker", scope, model="gpt-6-luna")
    db.save_session(src)
    db.save_session(other)
    db.save_session(dst)

    monkeypatch.setattr(message_deliveries, "ensure_target_runner", lambda _t: None)
    delivery_id = str(uuid.uuid4())
    await message_deliveries.accept_message_delivery(
        delivery_id=delivery_id,
        source_session_id=src["id"],
        source_principal=f"mcp:{src['id']}",
        source_name=src["name"],
        source_scope=scope,
        source_task_id="V-1358",
        target_session_id=dst["id"],
        target_name=dst["name"],
        target_scope=scope,
        target_task_id="V-1358",
        target_generation="gen-1",
        message="hello worker",
        rendered_message="[from:agy-orch] hello worker",
        provenance=MessageProvenance("agent", (src["name"],), subtype="direct_message", ref=delivery_id),
    )

    # While still QUEUED (not failed), message_delivery_failed MUST be rejected.
    prov = MessageProvenance("platform", ("Orchestra",), subtype="message_delivery_failed", ref=delivery_id)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(src["model"], prov, target_session=src)

    # Once failed, ensure_interactive_input MUST admit for the owning source_session_id!
    message_deliveries.mark_message_delivery_failed_before_submit(
        delivery_id, RuntimeError("target archived"),
    )
    acp.ensure_interactive_input(src["model"], prov, target_session=src)

    # Mismatched recipient, forged ref, wrong senders, arbitrary platform subtype, or allow_child_agent=False MUST fail.
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(other["model"], prov, target_session=other)
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(
            src["model"],
            MessageProvenance("platform", ("Orchestra",), subtype="message_delivery_failed", ref=str(uuid.uuid4())),
            target_session=src,
        )
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(
            src["model"],
            MessageProvenance("platform", ("Spoofer",), subtype="message_delivery_failed", ref=delivery_id),
            target_session=src,
        )
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(
            src["model"],
            MessageProvenance("platform", ("Orchestra",), subtype="rate_limit_retry", ref=delivery_id),
            target_session=src,
        )
    with pytest.raises(ValueError, match="antigravity_interactive_only"):
        acp.ensure_interactive_input(src["model"], prov, target_session=src, allow_child_agent=False)

    # End-to-end failure notice delivery settles delivered_at -> next 60s sweep sends 0 notices!
    delivered = []

    class _Mgr:
        async def send(self, session_id, msg, *, provenance):
            row = db.get_session(session_id)
            acp.ensure_interactive_input(row["model"], provenance, target_session=row)
            delivered.append((session_id, msg.text))

    assert await message_deliveries.recover_message_delivery_failure_notices(_Mgr()) == 1
    assert len(delivered) == 1 and delivery_id in delivered[0][1]
    assert message_deliveries._failure_notice(delivery_id)["delivered_at"] is not None
    assert await message_deliveries.recover_message_delivery_failure_notices(_Mgr()) == 0


# ---------------------------------------------------------------------------
# RC-7 (P2): Concrete diagnostics in mux/profile logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rc7_concrete_diagnostics_logged_for_eof_unconfirmed_and_sqlite_error(
    tmp_path, monkeypatch, caplog,
):
    caplog.set_level(logging.WARNING)
    owner, proc = _make_live_profile(tmp_path, monkeypatch)
    owner.prompt_idle_timeout = 0.05
    owner.prompt_cancel_timeout = 0.04
    owner._prompt_start_interval = 0.0
    monkeypatch.setattr("app.models.is_provider_disabled", lambda _: False)
    monkeypatch.setattr("app.provider_safety.get_antigravity_cooldown", lambda: None)

    try:
        # 1. cancel_unconfirmed warning
        with pytest.raises(acp.AcpSessionError, match="cancellation unconfirmed"):
            await owner.request(
                "session/prompt",
                {"sessionId": "sid-live", "prompt": [{"type": "text", "text": "hang"}]},
            )
        assert any(
            "reason=cancel_unconfirmed" in rec.message and _sid_hash("sid-live") in rec.message
            for rec in caplog.records
        )

        # 2. transport_eof warning
        proc.push_eof()
        for _ in range(50):
            if owner.failure:
                break
            await asyncio.sleep(0.01)
        assert any("reason=transport_eof" in rec.message for rec in caplog.records)
    finally:
        await owner.close("test done")

    # 3. sqlite_error in run_v2_prompt warning (with sid_hash and step_id)
    with short_path(tmp_path) as sock_root:
        home2 = sock_root / "profile-sql"
        home2.mkdir(mode=0o700, exist_ok=True)
        owner2 = acp.AcpProfile(home2)
        owner2.epoch = "epoch"
        owner2.process = SimpleNamespace(returncode=None)
        owner2.sessions.add("sid-sql")
        owner2.capabilities = {"sessionCapabilities": {"resume": {}}}
        owner2.model_states["sid-sql"] = {
            "config_id": None, "current": MODEL, "available": {MODEL},
            "thought_config_id": None, "current_thought": None,
            "thought_available": set(), "legacy_available": set(),
            "model_present": True, "thought_present": False,
        }
        monkeypatch.setattr(acp_mux, "get_profile", lambda _h: owner2)
        monkeypatch.setattr(acp_mux, "cached_profile", lambda _h: owner2)
        monkeypatch.setattr(acp_mux, "_egress", AsyncMock())
        monkeypatch.setattr(acp_mux, "_check_quota", AsyncMock())
        monkeypatch.setattr(acp_mux, "record_provider_activity", lambda _: None)
        monkeypatch.setattr(acp_mux, "profile_epoch", lambda _: "epoch")
        monkeypatch.setattr(acp_mux, "bind_session", lambda *a, **k: None)
        monkeypatch.setattr(owner2, "_check_settings", lambda: None)
        monkeypatch.setattr(owner2, "start", AsyncMock())

        real_record_step = acp_mux._record_step

        def fail_on_insert(home, epoch, sid, step=None, *, terminal=False, generation=acp_mux._UNSET):
            if step is not None and not terminal:
                raise sqlite3.OperationalError("database is locked")
            return real_record_step(home, epoch, sid, step, terminal=terminal, generation=generation)

        monkeypatch.setattr(acp_mux, "_record_step", fail_on_insert)

        async def fake_request(method, params, *, before_write=None, on_written=None, **kw):
            if method == "session/resume":
                return {
                    "sessionId": params["sessionId"],
                    "models": {"currentModelId": MODEL, "availableModels": [{"modelId": MODEL}]},
                }
            if before_write is not None:
                await before_write()
            if on_written is not None:
                on_written()
            return {"stopReason": "end_turn"}

        monkeypatch.setattr(owner2, "request", fake_request)

        async with listener(home2, "orchestra"):
            client = AcpMuxClient(home2)
            await client.connect()
            try:
                await client.prepare_session(
                    app_session_id="app-sql", cwd=home2, model=MODEL, resume_session_id="sid-sql",
                )
                with pytest.raises(MuxRefused):
                    async for _ in client.prompt_turn(
                        session_id="sid-sql", logical_turn_id="lt-sql", step_id="st-sql-42",
                        blocks=[{"type": "text", "text": "hi"}], model=MODEL,
                    ):
                        pass
            finally:
                await client.disconnect()

    assert any(
        "reason=sqlite_error" in rec.message
        and _sid_hash("sid-sql") in rec.message
        and "step_id=st-sql-42" in rec.message
        for rec in caplog.records
    )
