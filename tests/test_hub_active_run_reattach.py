"""Zero-Downtime Step 2 PR-2A tests:
- Tolerant WorkspaceState/BaseState.load() & N->N-1 rollback compatibility
- Atomic active-run sidecar persistence & phase transitions
- HubBackend crash recovery matrix (watching, finalizing, may_have_sent adopt/UNKNOWN_SUBMISSION, prepared)
- Shared runtime_attachments DB CRUD, AgentSession.reattach_turn, and bounded reattach-first auto_resume_all()
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app import backend_hub as hub
from app import db
from app import hub_workspace as hw
from app.events import AgentEvent, MessageProvenance
from app.multicode_client import MultiCodeClient
from app.session import AgentSession, AgentStatus


def _ready_client(handler) -> tuple[httpx.AsyncClient, MultiCodeClient]:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    mc = MultiCodeClient("http://mock", "test-reattach-token", client=http_client)
    mc._initialized = True
    mc._session_id = "mock-session"
    return http_client, mc


def _rpc_ok(body: dict, value: dict) -> httpx.Response:
    return httpx.Response(200, json={"id": body["id"], "result": {"structuredContent": value}})


def _make_state(tmp_path: Path, ws_id: str = "hub-0123456789abcdef", **overrides) -> hw.WorkspaceState:
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    defaults = dict(
        ws_id=ws_id,
        worktree=str(wt.resolve()),
        remote_dir=f"/remote/{ws_id}",
        project_id="proj-1",
        thread_id="thread-1",
        uploaded=True,
        manifest={"a.txt": "abc"},
        activity_pos=10,
    )
    defaults.update(overrides)
    state = hw.WorkspaceState(**defaults)
    state.save()
    return state


def _fake_ssh() -> SimpleNamespace:
    return SimpleNamespace(
        assert_file_policy=AsyncMock(return_value=None),
        dir_for=AsyncMock(side_effect=lambda ws_id: f"/remote/{ws_id}"),
        get=AsyncMock(return_value=None),
        put=AsyncMock(return_value=None),
        delete_files=AsyncMock(return_value=None),
        remove=AsyncMock(return_value=None),
    )


def _setup_isolated_db(tmp_path: Path, monkeypatch) -> Path:
    db_path = tmp_path / "pr2a-test.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db()
    return db_path


# ── 1. Tolerant WorkspaceState.load() & N->N-1 rollback compatibility ──


def test_workspace_state_load_ignores_unknown_future_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path)
    raw = json.loads(state.path().read_text(encoding="utf-8"))
    raw["future_active_run_id"] = "run-future-1"
    raw["unknown_nested"] = {"a": 1}
    state.path().write_text(json.dumps(raw), encoding="utf-8")

    loaded = hw.WorkspaceState.load(state.ws_id)
    assert loaded is not None
    assert loaded.ws_id == state.ws_id
    assert loaded.thread_id == "thread-1"
    assert not hasattr(loaded, "future_active_run_id")


def test_base_state_load_ignores_unknown_future_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    scope = str((tmp_path / "repo").resolve())
    base = hw.BaseState(base_id=hw.base_id_for(scope), scope=scope, manifest={"x.py": "111"})
    base.save()
    raw = json.loads(base.path().read_text(encoding="utf-8"))
    raw["future_base_flag"] = True
    base.path().write_text(json.dumps(raw), encoding="utf-8")

    loaded = hw.BaseState.load(scope)
    assert loaded.base_id == base.base_id
    assert loaded.manifest == {"x.py": "111"}
    assert not hasattr(loaded, "future_base_flag")


def test_workspace_state_json_has_zero_sidecar_keys_for_n_minus_1_rollback(tmp_path, monkeypatch):
    """N-1 last-known-good calls strict cls(**data); sidecar stays in a separate file."""
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path)

    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-rollback1",
        session_id="sess-1",
        thread_id="thread-1",
        run_id="run-1",
        phase="watching",
        prompt_sha256="deadbeef",
        pre_cursor=10,
    )

    persisted = json.loads(state.path().read_text(encoding="utf-8"))
    allowed_fields = {f.name for f in dataclasses.fields(hw.WorkspaceState)}
    assert set(persisted.keys()) <= allowed_fields
    for forbidden in ("active_run_id", "turn_id", "phase", "prompt_sha256", "pre_cursor", "schema_version"):
        assert forbidden not in persisted

    # Simulate strict N-1 loader (`cls(**data)` without filtering): must succeed cleanly.
    strict_loaded = hw.WorkspaceState(**persisted)
    assert strict_loaded.ws_id == state.ws_id
    # Sidecar lives separately and does not pollute states_for_worktree().
    found = hw.states_for_worktree(state.worktree)
    assert [s.ws_id for s in found] == [state.ws_id]


# ── 2. Atomic sidecar persistence & normal turn lifecycle ──


def test_active_run_sidecar_atomic_write_mode_and_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    ws_id = "hub-abcdef0123456789"

    r1 = hw.write_active_run(
        ws_id,
        turn_id="turn-1",
        session_id="sess-42",
        thread_id="thread-42",
        run_id="",
        phase="prepared",
        prompt_sha256="sha-1",
        pre_cursor=7,
    )
    path = hw.active_run_path(ws_id)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert r1["schema_version"] == 1
    assert r1["phase"] == "prepared"
    assert r1["run_id"] == ""
    assert r1["pre_cursor"] == 7
    assert not list((tmp_path / "state").glob("*.tmp"))

    r2 = hw.write_active_run(ws_id, turn_id="turn-1", phase="may_have_sent", thread_id="thread-42", prompt_sha256="sha-1", pre_cursor=7)
    assert r2["started_at"] == r1["started_at"]
    assert r2["phase"] == "may_have_sent"

    r3 = hw.write_active_run(ws_id, turn_id="turn-1", phase="watching", thread_id="thread-42", run_id="run-99", prompt_sha256="sha-1", pre_cursor=7)
    assert r3["started_at"] == r1["started_at"]
    assert r3["run_id"] == "run-99"

    r4 = hw.write_active_run(ws_id, turn_id="turn-1", phase="finalizing", thread_id="thread-42", run_id="run-99", prompt_sha256="sha-1", pre_cursor=15)
    assert hw.read_active_run(ws_id) == r4

    assert hw.clear_active_run(ws_id) is True
    assert hw.read_active_run(ws_id) is None
    assert hw.clear_active_run(ws_id) is False

    # Safety: invalid ws_id and invalid phase are rejected.
    with pytest.raises(ValueError):
        hw.write_active_run("../escape", turn_id="t", phase="prepared")
    with pytest.raises(ValueError):
        hw.write_active_run(ws_id, turn_id="t", phase="bogus_phase")
    assert hw.read_active_run("../escape") is None
    assert hw.clear_active_run("../escape") is False


@pytest.mark.asyncio
async def test_hub_backend_normal_turn_records_phases_and_clears_sidecar(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path)
    recorded_phases: list[tuple[str, str]] = []
    cleared: list[str] = []

    orig_write = hw.write_active_run
    orig_clear = hw.clear_active_run

    def spy_write(ws_id, *args, **kwargs):
        rec = orig_write(ws_id, *args, **kwargs)
        recorded_phases.append((rec["phase"], rec["run_id"]))
        return rec

    def spy_clear(ws_id):
        cleared.append(ws_id)
        return orig_clear(ws_id)

    monkeypatch.setattr(hw, "write_active_run", spy_write)
    monkeypatch.setattr(hw, "clear_active_run", spy_clear)
    monkeypatch.setattr(hub, "archive_for_worktree", AsyncMock(return_value=[]))
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    import app.hub_pool as hub_pool
    monkeypatch.setattr(hub_pool, "require_hub_capacity", AsyncMock(return_value=None))

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        name = body["params"]["name"]
        if name == "t3_thread_send":
            # At dispatch time, sidecar MUST already be in may_have_sent!
            on_disk = hw.read_active_run(state.ws_id)
            assert on_disk is not None and on_disk["phase"] == "may_have_sent"
            assert on_disk["run_id"] == ""
            return _rpc_ok(body, {"runId": "run-normal-1"})
        if name == "t3_thread_wait":
            on_disk = hw.read_active_run(state.ws_id)
            assert on_disk is not None and on_disk["phase"] == "watching"
            assert on_disk["run_id"] == "run-normal-1"
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        if name == "t3_thread_read":
            view = body["params"]["arguments"].get("view")
            if view == "messages":
                return _rpc_ok(body, {"items": [{"type": "assistant_message", "runId": "run-normal-1", "text": "all done"}]})
            return _rpc_ok(body, {"items": [], "hasMore": False})
        raise AssertionError(f"unexpected tool call: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        backend._provision = AsyncMock(return_value=[])
        backend._sync_back = AsyncMock(return_value="[hub sync] changed 0, deleted 0")
        monkeypatch.setattr(hw, "plan_upload", lambda *a, **kw: hw.UploadPlan(manifest=dict(state.manifest), total_bytes=10, skipped=[]))

        await backend.send("ship it")
        events = [ev async for ev in backend.events()]

    assert any(ev.type == "text" and ev.content == "all done" for ev in events), f"unexpected events: {events!r}"
    assert any(ev.type == "turn_end" and ev.metadata["ok"] is True for ev in events)
    assert recorded_phases == [
        ("prepared", ""),
        ("may_have_sent", ""),
        ("watching", "run-normal-1"),
        ("finalizing", "run-normal-1"),
    ]
    assert cleared == [state.ws_id]
    assert hw.read_active_run(state.ws_id) is None


@pytest.mark.asyncio
async def test_hub_backend_cancelled_error_mid_watch_preserves_sidecar(tmp_path, monkeypatch):
    """A shutdown CancelledError during _watch must NEVER delete the active-run sidecar."""
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path, paths=["a.txt"])
    monkeypatch.setattr(hub, "archive_for_worktree", AsyncMock(return_value=[]))
    import app.hub_pool as hub_pool
    monkeypatch.setattr(hub_pool, "require_hub_capacity", AsyncMock(return_value=None))

    watch_entered = asyncio.Event()

    async def handler(request: httpx.Request):
        body = json.loads(request.content)
        name = body["params"]["name"]
        if name == "t3_thread_send":
            return _rpc_ok(body, {"runId": "run-cancel-1"})
        if name == "t3_thread_wait":
            watch_entered.set()
            await asyncio.sleep(30.0)
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        raise AssertionError(f"unexpected call: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        backend._provision = AsyncMock(return_value=[])
        monkeypatch.setattr(
            hw, "plan_upload",
            lambda *a, **kw: hw.UploadPlan(manifest=dict(state.manifest), total_bytes=10, skipped=[]),
        )

        await backend.send("long turn")

        async def _consume():
            async for _ in backend.events():
                pass

        task = asyncio.create_task(_consume())
        await asyncio.wait_for(watch_entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    sidecar = hw.read_active_run(state.ws_id)
    assert sidecar is not None
    assert sidecar["phase"] == "watching"
    assert sidecar["run_id"] == "run-cancel-1"


# ── 3. Crash recovery matrix ──


@pytest.mark.asyncio
async def test_crash_in_watching_reattaches_via_wait_zero_send_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    state = _make_state(tmp_path)
    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-watch-1",
        session_id="sess-w1",
        thread_id=state.thread_id,
        run_id="run-watch-1",
        phase="watching",
        prompt_sha256="abc123",
        pre_cursor=10,
    )

    calls: list[tuple[str, dict]] = []
    wait_count = 0

    def handler(request: httpx.Request):
        nonlocal wait_count
        body = json.loads(request.content)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        calls.append((name, args))
        if name == "t3_thread_wait":
            wait_count += 1
            if wait_count == 1:
                assert args["timeoutMs"] == 0
                assert args["runId"] == "run-watch-1"
                return _rpc_ok(body, {"status": "running", "timedOut": True})
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        if name == "t3_thread_read":
            if args.get("view") == "messages":
                return _rpc_ok(body, {"items": [{"type": "assistant_message", "runId": "run-watch-1", "text": "reattached ok"}]})
            return _rpc_ok(body, {"items": [], "hasMore": False})
        raise AssertionError(f"forbidden tool call during reattach: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        backend._sync_back = AsyncMock(return_value="[hub sync] changed 1, deleted 0")

        assert backend.can_reattach() is not None
        res = await backend.reattach_active_run(probe_timeout_s=2.0)
        assert res["reattached"] is True
        assert res["run_id"] == "run-watch-1"
        assert res["remote_terminal"] is False
        assert backend._turn_active is True

        events = [ev async for ev in backend.events()]

    assert any(ev.type == "text" and ev.content == "reattached ok" for ev in events)
    assert any(ev.type == "turn_end" and ev.metadata["ok"] is True for ev in events)
    assert hw.read_active_run(state.ws_id) is None
    assert not any(name in ("t3_thread_send", "t3_thread_launch") for name, _ in calls)
    assert sum(1 for name, _ in calls if name == "t3_thread_wait") == 2


@pytest.mark.asyncio
async def test_crash_in_finalizing_syncs_and_clears_without_resend(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    state = _make_state(tmp_path)
    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-fin-1",
        session_id="sess-f1",
        thread_id=state.thread_id,
        run_id="run-fin-1",
        phase="finalizing",
        prompt_sha256="abc123",
        pre_cursor=15,
    )

    calls: list[str] = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        calls.append(name)
        if name == "t3_thread_wait":
            assert args["timeoutMs"] == 0
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        if name == "t3_thread_read":
            return _rpc_ok(body, {"items": [{"type": "assistant_message", "runId": "run-fin-1", "text": "synced after finalizing"}]})
        raise AssertionError(f"forbidden tool call: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        sync_mock = AsyncMock(return_value="[hub sync] changed 2, deleted 0")
        backend._sync_back = sync_mock

        res = await backend.reattach_active_run(probe_timeout_s=2.0)
        assert res["reattached"] is True
        assert res["phase"] == "finalizing"

        events = [ev async for ev in backend.events()]

    sync_mock.assert_awaited_once()
    assert any(ev.type == "text" and ev.content == "synced after finalizing" for ev in events)
    assert any(ev.type == "turn_end" and ev.metadata["ok"] is True for ev in events)
    assert hw.read_active_run(state.ws_id) is None
    assert "t3_thread_send" not in calls
    assert "t3_thread_launch" not in calls


@pytest.mark.asyncio
async def test_crash_in_may_have_sent_correlated_match_adopts_run_id_and_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    state = _make_state(tmp_path, activity_pos=10)
    prompt = "Implement PR-2A correlation safely"
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-mhs-1",
        session_id="sess-m1",
        thread_id=state.thread_id,
        run_id="",
        phase="may_have_sent",
        prompt_sha256=prompt_sha,
        pre_cursor=10,
    )

    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        calls.append((name, args))
        if name == "t3_thread_read":
            if args.get("view") == "activity":
                return _rpc_ok(body, {
                    "items": [
                        # Earlier item <= pre_cursor must be ignored even with identical text.
                        {"itemId": "u-old", "type": "user_message", "position": 5, "text": prompt, "runId": "run-old"},
                        # Post-cursor match with unique runId -> must be adopted!
                        {"itemId": "u-new", "type": "user_message", "position": 12, "text": prompt, "runId": "run-adopted-99"},
                    ],
                    "hasMore": False,
                })
            return _rpc_ok(body, {"items": [{"type": "assistant_message", "runId": "run-adopted-99", "text": "adopted finish"}]})
        if name == "t3_thread_wait":
            assert args["runId"] == "run-adopted-99"
            assert args["timeoutMs"] == 0
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        raise AssertionError(f"forbidden tool call: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        backend._sync_back = AsyncMock(return_value="[hub sync] changed 1, deleted 0")

        res = await backend.reattach_active_run(probe_timeout_s=2.0)
        assert res["reattached"] is True
        assert res["adopted"] is True
        assert res["run_id"] == "run-adopted-99"
        # Sidecar transitioned to watching with adopted run_id before consuming events!
        sidecar = hw.read_active_run(state.ws_id)
        assert sidecar is not None
        assert sidecar["phase"] == "watching"
        assert sidecar["run_id"] == "run-adopted-99"

        events = [ev async for ev in backend.events()]

    assert any(ev.type == "text" and ev.content == "adopted finish" for ev in events)
    assert any(ev.type == "turn_end" and ev.metadata["ok"] is True for ev in events)
    assert hw.read_active_run(state.ws_id) is None
    assert not any(name in ("t3_thread_send", "t3_thread_launch") for name, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing_linkage", "no_match", "ambiguous_runs", "missing_thread_id"])
async def test_crash_in_may_have_sent_escalates_unknown_submission_zero_blind_resends(tmp_path, monkeypatch, case):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path, activity_pos=10)
    prompt = "Uncertain submission prompt"
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    hw.write_active_run(
        state.ws_id,
        turn_id=f"hubturn-unk-{case}",
        session_id="sess-u1",
        thread_id="" if case == "missing_thread_id" else state.thread_id,
        run_id="",
        phase="may_have_sent",
        prompt_sha256=prompt_sha,
        pre_cursor=10,
    )
    if case == "missing_thread_id":
        state.thread_id = ""
        state.save()

    calls: list[str] = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        name = body["params"]["name"]
        calls.append(name)
        assert name == "t3_thread_read"
        if case == "missing_linkage":
            return _rpc_ok(body, {"items": [{"itemId": "u1", "type": "user_message", "position": 12, "text": prompt}]})
        if case == "no_match":
            return _rpc_ok(body, {"items": [{"itemId": "u0", "type": "user_message", "position": 12, "text": "unrelated"}]})
        if case == "ambiguous_runs":
            return _rpc_ok(body, {
                "items": [
                    {"itemId": "u1", "type": "user_message", "position": 11, "text": prompt, "runId": "run-a"},
                    {"itemId": "u2", "type": "user_message", "position": 12, "text": prompt, "runId": "run-b"},
                ],
            })
        raise AssertionError(f"unexpected call for {case}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state

        res = await backend.reattach_active_run(probe_timeout_s=2.0)

    assert res["reattached"] is False
    assert res["status"] == "unknown_submission"
    assert res["code"] == hub.UNKNOWN_SUBMISSION_CODE
    assert "t3_thread_send" not in calls
    assert "t3_thread_launch" not in calls
    # Sidecar MUST remain intact for reconciliation (never silently discarded!).
    assert hw.read_active_run(state.ws_id) is not None
    assert hw.read_active_run(state.ws_id)["phase"] == "may_have_sent"


@pytest.mark.asyncio
async def test_crash_in_prepared_clears_cleanly_without_resend(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    state = _make_state(tmp_path)
    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-prep-1",
        session_id="sess-p1",
        thread_id=state.thread_id,
        run_id="",
        phase="prepared",
        prompt_sha256="abc",
        pre_cursor=10,
    )

    calls: list[str] = []

    def handler(request: httpx.Request):
        calls.append(json.loads(request.content)["params"]["name"])
        raise AssertionError("prepared crash must not make remote calls")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state

        res = await backend.reattach_active_run(probe_timeout_s=2.0)

    assert res["reattached"] is False
    assert res["status"] == "not_submitted"
    assert hw.read_active_run(state.ws_id) is None
    assert calls == []


# ── 4. Shared runtime_attachments DB CRUD, AgentSession.reattach_turn, auto_resume_all() ──


def test_runtime_attachments_db_crud_and_init_idempotency(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    # Second init_db on already-initialized schema v3 DB must be idempotent.
    db.init_db()

    with db._conn() as conn:
        indexes = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='runtime_attachments'"
            ).fetchall()
        }
    assert "idx_runtime_attachments_kind_phase" in indexes

    row = db.runtime_attachment_upsert(
        "sess-1", "hub", "hubturn-1", "watching", {"ws_id": "hub-0123456789abcdef", "run_id": "run-1"},
    )
    assert row["session_id"] == "sess-1"
    assert row["runtime_kind"] == "hub"
    assert row["turn_ref"] == "hubturn-1"
    assert row["phase"] == "watching"
    assert row["payload"]["run_id"] == "run-1"

    fetched = db.runtime_attachment_get("sess-1")
    assert fetched is not None
    assert fetched["created_at"] == row["created_at"]

    # Upsert same turn_ref preserves created_at and updates phase.
    updated = db.runtime_attachment_upsert(
        "sess-1", "hub", "hubturn-1", "finalizing", {"ws_id": "hub-0123456789abcdef", "run_id": "run-1"},
    )
    assert updated["created_at"] == row["created_at"]
    assert updated["phase"] == "finalizing"

    # Add second runtime kind to verify filter.
    db.runtime_attachment_upsert("sess-2", "antigravity", "step-1", "running", {"step_id": "step-1"})
    assert {r["session_id"] for r in db.runtime_attachment_list_active()} == {"sess-1", "sess-2"}
    assert [r["session_id"] for r in db.runtime_attachment_list_active(runtime_kind="hub")] == ["sess-1"]

    # turn_ref guard prevents stale delete.
    assert db.runtime_attachment_delete("sess-1", turn_ref="wrong-ref") is False
    assert db.runtime_attachment_get("sess-1") is not None
    assert db.runtime_attachment_delete("sess-1", turn_ref="hubturn-1") is True
    assert db.runtime_attachment_get("sess-1") is None


@pytest.mark.asyncio
async def test_session_reattach_turn_restores_running_and_steers_live_turn(tmp_path, monkeypatch):
    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(hw, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hw, "read_hub_turn_usage", AsyncMock(return_value=None))
    state = _make_state(tmp_path)
    hw.write_active_run(
        state.ws_id,
        turn_id="hubturn-steer-1",
        session_id="sess-steer-1",
        thread_id=state.thread_id,
        run_id="run-steer-1",
        phase="watching",
        prompt_sha256="abc",
        pre_cursor=10,
    )
    att = db.runtime_attachment_upsert(
        "sess-steer-1",
        "hub",
        "hubturn-steer-1",
        "watching",
        {"ws_id": state.ws_id, "thread_id": state.thread_id, "run_id": "run-steer-1"},
    )

    finish_gate = asyncio.Event()
    calls: list[tuple[str, dict]] = []
    wait_calls = 0

    async def handler(request: httpx.Request):
        nonlocal wait_calls
        body = json.loads(request.content)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        calls.append((name, args))
        if name == "t3_thread_wait":
            wait_calls += 1
            if wait_calls == 1:
                return _rpc_ok(body, {"status": "running", "timedOut": True})
            await finish_gate.wait()
            return _rpc_ok(body, {"status": "completed", "timedOut": False})
        if name == "t3_thread_send":
            assert args["mode"] == "steer"
            return _rpc_ok(body, {"ok": True})
        if name == "t3_thread_read":
            if args.get("view") == "messages":
                return _rpc_ok(body, {"items": [{"type": "assistant_message", "runId": "run-steer-1", "text": "steered done"}]})
            return _rpc_ok(body, {"items": [], "hasMore": False})
        raise AssertionError(f"unexpected call: {name}")

    http_client, mc = _ready_client(handler)
    async with http_client:
        backend = hub.HubBackend(
            "hub-gpt-6.2-sol", state.worktree, resume_session_id=state.ws_id, paths=["a.txt"],
        )
        backend._ssh = _fake_ssh()
        backend._mc = mc
        backend._state = state
        backend._sync_back = AsyncMock(return_value="[hub sync] changed 0, deleted 0")

        session = AgentSession(
            id="sess-steer-1",
            name="hub-worker-steer",
            scope=str(tmp_path),
            cwd=state.worktree,
            model="hub-gpt-6.2-sol",
            system_prompt="",
            session_id=state.ws_id,
            backend_type="hub",
            worktree_path=state.worktree,
        )
        session._backend = backend
        backend.app_session_id = session.id
        backend.set_attachment_hook(session._on_runtime_attachment_change)
        session._persist()

        res = await session.reattach_turn(att, probe_timeout_s=2.0)
        assert res["reattached"] is True
        # Status MUST be RUNNING immediately before returning so incoming steers target live turn!
        assert session.status == AgentStatus.RUNNING
        assert session._listen_task is not None

        # Incoming message while reattached MUST go as a steer (mode="steer"), not a new turn.
        await session.send(
            "focus on edge case",
            provenance=MessageProvenance(origin="user", senders=("owner",), subtype="dashboard"),
        )
        steer_calls = [(n, a) for n, a in calls if n == "t3_thread_send"]
        assert len(steer_calls) == 1
        assert steer_calls[0][1]["mode"] == "steer"
        assert "focus on edge case" in steer_calls[0][1]["message"]

        finish_gate.set()
        await asyncio.wait_for(session._listen_task, timeout=5.0)
        await session._drain_persist()

    assert session.status == AgentStatus.IDLE
    assert hw.read_active_run(state.ws_id) is None
    assert db.runtime_attachment_get("sess-steer-1") is None


@pytest.mark.asyncio
async def test_auto_resume_all_reattaches_before_deliveries_and_bounds_slow_reattach(tmp_path, monkeypatch):
    from app import manager as manager_module
    from app import message_deliveries

    _setup_isolated_db(tmp_path, monkeypatch)
    wt = tmp_path / "wt"
    wt.mkdir()

    def _insert_session(sid: str, name: str, status: str = "running"):
        db.save_session({
            "id": sid, "name": name, "scope": str(tmp_path), "cwd": str(wt),
            "model": "hub-gpt-6.2-sol", "system_prompt": "", "status": status,
            "session_id": f"hub-{sid[-16:].rjust(16, '0')}", "cost_usd": 0.0,
            "worktree_path": str(wt), "branch": f"task-V-1422/{name}",
            "color": "#112233", "created_at": "2026-12-09T12:00:00+00:00",
            "finished_at": None, "backend_type": "hub", "is_orchestrator": 0, "role": "worker",
        })

    _insert_session("s-fast", "hub-fast")
    _insert_session("s-unk", "hub-unk")
    _insert_session("s-slow", "hub-slow")
    _insert_session("s-cut", "hub-cut")

    db.runtime_attachment_upsert("s-fast", "hub", "turn-fast", "watching", {"ws_id": "hub-0000000000000001"})
    db.runtime_attachment_upsert("s-unk", "hub", "turn-unk", "may_have_sent", {"ws_id": "hub-0000000000000002"})
    db.runtime_attachment_upsert("s-slow", "hub", "turn-slow", "watching", {"ws_id": "hub-0000000000000003"})

    order: list[str] = []
    injected_notices: list[str] = []

    monkeypatch.setattr(manager_module.SessionManager, "reconcile_live_colors", lambda self: None)
    monkeypatch.setattr(manager_module, "list_latest_runtime_handoffs", lambda: [])
    monkeypatch.setattr(
        message_deliveries,
        "requeue_cut_turn_steers",
        lambda sid: order.append(f"requeue_cut_turn_steers:{sid}") or 0,
    )

    def fake_spawn_supervised(coro, label):
        injected_notices.append(label)
        coro.close()

    monkeypatch.setattr(manager_module, "spawn_supervised", fake_spawn_supervised)

    mgr = manager_module.SessionManager()
    assert mgr.REATTACH_PER_SESSION_TIMEOUT_S <= 3.0
    mgr.REATTACH_PER_SESSION_TIMEOUT_S = 0.25
    mgr.REATTACH_TOTAL_BUDGET_S = 1.0

    async def fake_load(row, *, recovery_handoff=None):
        sid = row["id"]

        async def _reattach(att, *, probe_timeout_s=3.0):
            order.append(f"reattach:{sid}")
            if sid == "s-fast":
                session.status = AgentStatus.RUNNING
                return {"reattached": True, "status": "reattached", "session_id": sid}
            if sid == "s-unk":
                return {
                    "reattached": False,
                    "status": "unknown_submission",
                    "code": hub.UNKNOWN_SUBMISSION_CODE,
                    "block_restart_notice": True,
                    "session_id": sid,
                }
            if sid == "s-slow":
                await asyncio.sleep(5.0)
                return {"reattached": True, "status": "reattached", "session_id": sid}
            return {"reattached": False, "status": "absent", "session_id": sid}

        session = SimpleNamespace(
            id=sid,
            name=row["name"],
            status=AgentStatus.IDLE,
            _persist=lambda: None,
            _restart_cut_pending=False,
            reattach_turn=_reattach,
        )
        mgr.sessions[sid] = session
        return session

    mgr._load_from_db = fake_load

    t0 = time.monotonic()
    await mgr.auto_resume_all()
    elapsed = time.monotonic() - t0

    # Simulate post-auto_resume_all delivery / restart_inbox drains (as in app/main.py).
    order.append("drain_message_deliveries")
    order.append("drain_restart_inbox")

    # Slow reattach MUST be bounded cleanly and never block startup/READY=1.
    assert elapsed < 1.2
    assert mgr._last_reattach_outcomes["s-slow"]["status"] == "timeout"

    # Reattach pass runs strictly BEFORE requeue_cut_turn_steers and BEFORE delivery/inbox drains!
    reattach_indices = [i for i, item in enumerate(order) if item.startswith("reattach:")]
    delivery_indices = [
        i for i, item in enumerate(order)
        if item.startswith("requeue_cut_turn_steers:") or item.startswith("drain_")
    ]
    assert reattach_indices and delivery_indices
    assert max(reattach_indices) < min(delivery_indices)

    # Reattached session is RUNNING before drains and skipped from cut-turn steer requeue & restart notice.
    assert mgr.sessions["s-fast"].status == AgentStatus.RUNNING
    assert "requeue_cut_turn_steers:s-fast" not in order
    assert not any("hub-fast" in label for label in injected_notices)

    # UNKNOWN_SUBMISSION session stays IDLE and MUST NOT receive a blind restart-continue notice!
    assert mgr.sessions["s-unk"].status == AgentStatus.IDLE
    assert not any("hub-unk" in label for label in injected_notices)

    # Ordinary cut session without reattach still gets normal cut-turn recovery.
    assert "requeue_cut_turn_steers:s-cut" in order
    assert any("hub-cut" in label for label in injected_notices)
