"""Offline contracts for changing a session to an explicit Hub Opus effort."""

import asyncio
import json
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from starlette.requests import Request

from app import db, hub_pool
from app.events import MessageProvenance
from app.manager import SessionManager
from app.models import (
    HUB_ASTRA_MODEL, HUB_NEON_MODEL, HUB_OPUS55_MODEL, HUB_OPUS56_MODEL, HUB_SONNET56_MODEL, set_model_flags,
)
from app.routes import sessions
from app.session import AgentSession, AgentStatus


@pytest.fixture(autouse=True)
def offline(isolated_hub_env, tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setattr(sessions, "manager", SessionManager())


def stored_session(tmp_path, model=HUB_OPUS56_MODEL, effort="high", pinned=False, pipeline="default"):
    session = AgentSession(
        id="worker-id", name="worker", scope=str(tmp_path), cwd=str(tmp_path),
        pipeline=pipeline, model=model, effort=effort, effort_pinned=pinned,
        session_id="native-session",
    )
    db.save_session(session._to_db_dict())
    return session


def saved_selection(session):
    row = db.get_session(session.id)
    return row["model"], row["effort"], bool(row["effort_pinned"]), row["session_id"]


def client_selection(session):
    options = session._make_backend()._make_client().options
    return options.model, options.effort, options.resume


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [HUB_ASTRA_MODEL, HUB_SONNET56_MODEL])
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_route_switches_model_and_pins_effort(tmp_path, monkeypatch, source, effort):
    from tests.mcp_request import verified_mcp_request

    original = stored_session(tmp_path, source)
    db.add_log(original.id, datetime.now(timezone.utc), "user_message", "Carry this dialogue forward.",
               provenance=MessageProvenance(origin="user", senders=("owner",)))
    result = await sessions.change_model(original.name, {
        "scope": original.scope, "model": "hubopus", "effort": effort, "via": "mcp",
    }, verified_mcp_request(monkeypatch, original.scope))

    assert result["ok"] and result["changed"] and result["effort"] == effort
    assert result["runtime_changed"] is (source == HUB_ASTRA_MODEL)
    assert result["history_transfer"]["mode"] == "chat_history_v1"
    current = sessions.manager.sessions[original.id]
    assert current.session_id_history[-1]["session_id"] == original.session_id
    assert "Carry this dialogue forward." in current.runtime_handoff
    assert saved_selection(original) == (HUB_OPUS56_MODEL, effort, True, "")
    assert client_selection(current) == ("claude-opus-5-6", effort, None)
    await current._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "after"), [("high", "xhigh"), ("max", "xhigh"), ("xhigh", "max")])
async def test_same_model_reconnects_with_effort_and_keeps_native_session(tmp_path, before, after):
    worker = stored_session(tmp_path, effort=before, pinned=before != "high")
    original_context = {"percentage": 5, "total_tokens": 50_000, "max_tokens": 1_000_000}
    worker._last_context = original_context
    backend = worker._make_backend()
    backend.disconnect = AsyncMock()
    worker._backend = backend

    result = await worker.change_model("hubopus", effort=after)

    assert result["ok"] and result["changed"] and result["effort"] == after
    assert result["native_session_reset"] is False
    backend.disconnect.assert_awaited_once()
    assert worker._backend is None and worker._last_context == original_context
    assert worker.session_id_history == [] and worker.runtime_handoff == ""
    assert saved_selection(worker) == (HUB_OPUS56_MODEL, after, True, "native-session")
    restored = await SessionManager().ensure_loaded(worker.name, worker.scope)
    assert not await restored._apply_manifest_effort()
    assert client_selection(restored) == ("claude-opus-5-6", after, "native-session")
    assert not (await restored.change_model(HUB_OPUS56_MODEL, effort=after))["changed"]
    assert not (await restored.change_model(HUB_OPUS56_MODEL))["changed"]
    await restored._drain_persist()
    assert saved_selection(restored) == (HUB_OPUS56_MODEL, after, True, "native-session")
    await worker._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize(("effort", "pinned", "pipeline", "local_effort"), [
    ("xhigh", True, "", None), ("max", True, "", None),
    ("max", True, "default", "xhigh"), ("high", False, "", None),
])
async def test_switch_away_resolves_effort_for_the_destination(tmp_path, effort, pinned, pipeline, local_effort):
    worker = stored_session(tmp_path, effort=effort, pinned=pinned, pipeline=pipeline)
    local_model = "claude-opus-5-6[1m]"
    assert (await worker.change_model(local_model))["ok"]
    assert worker.effort == local_effort
    await worker._drain_persist()
    assert saved_selection(worker)[:3] == (local_model, worker.effort or "", False)
    assert (await worker.change_model(HUB_OPUS56_MODEL))["ok"]
    await worker._drain_persist()
    assert saved_selection(worker)[:3] == (HUB_OPUS56_MODEL, "high", False)
    await worker._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["worker", "sub-orchestrator"])
async def test_pin_existing_effort_without_disconnecting(tmp_path, role):
    worker = stored_session(tmp_path, effort="xhigh")
    worker.role = role
    worker.parent_name = "parent"
    worker._backend = SimpleNamespace(disconnect=AsyncMock())
    result = await worker.change_model(HUB_OPUS56_MODEL, effort="xhigh")
    assert result["ok"] and result["changed"] and result["effort"] == "xhigh"
    worker._backend.disconnect.assert_not_awaited()
    assert saved_selection(worker) == (HUB_OPUS56_MODEL, "xhigh", True, "native-session")
    await worker._await_log_futures()


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "effort"), [
    ("hubopus", "high"), ("hubopus", "persistent"), ("hubopus", ""),
    ("hubopus", True), ("hubopus", {"level": "xhigh"}), ("hubopus55", "max"),
    ("hubastra", "max"), ("opus", "xhigh"), (42, "max"),
])
async def test_invalid_requests_never_load_or_change_sessions(tmp_path, monkeypatch, model, effort):
    worker = stored_session(tmp_path)
    loader = AsyncMock()
    monkeypatch.setattr(sessions.manager, "ensure_loaded", loader)
    response = await sessions.change_model(worker.name, {
        "scope": worker.scope, "model": model, "effort": effort,
    })
    assert response.status_code == 400
    loader.assert_not_awaited()
    assert not (await worker.change_model(model, effort=effort))["ok"]
    assert saved_selection(worker) == (HUB_OPUS56_MODEL, "high", False, "native-session")


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [
    "scope", "deny_hub", "catalog", "relay", "capacity", "running", "compacting", "recovery", "persistent",
    "legacy_runtime", "non_studio",
])
async def test_explicit_effort_preserves_admission(tmp_path, monkeypatch, gate):
    from tests.mcp_request import verified_mcp_request

    worker = stored_session(tmp_path, model=HUB_ASTRA_MODEL if gate == "persistent" else HUB_OPUS56_MODEL,
                            effort="persistent" if gate == "persistent" else "high")
    before = saved_selection(worker)
    worker._backend = SimpleNamespace(disconnect=AsyncMock())
    sessions.manager.sessions[worker.id] = worker
    request = verified_mcp_request(monkeypatch, worker.scope)
    expected_status = 409
    if gate == "scope":
        request = Request({"type": "http", "headers": [(b"x-orchestra-session-id", b"bad-proof")]})
        expected_status = 403
    elif gate == "deny_hub":
        account_file = tmp_path / "provider_accounts.json"
        account_file.write_text(json.dumps({"scope_policies": {worker.scope: {"deny_hub": True}}}), encoding="utf-8")
        monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(account_file))
    elif gate == "catalog":
        set_model_flags(HUB_OPUS56_MODEL, agents=False)
    elif gate == "relay":
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    elif gate == "non_studio":
        monkeypatch.delenv("ORCHESTRA_STUDIO_PATH_TOKENS")
    elif gate == "capacity":
        monkeypatch.setattr(hub_pool, "_fetch_relay_limits", AsyncMock(return_value={
            "available": True, "providers": {"claude": {"accounts": 1, "usable": 0, "threshold_pct": 90}},
        }))
    elif gate == "running":
        worker.status = AgentStatus.RUNNING
    elif gate == "compacting":
        worker._compacting = True
    elif gate == "recovery":
        worker._handoff_recovery_required = True
    elif gate == "persistent":
        expected_status = 403
    elif gate == "legacy_runtime":
        worker.backend_type = "hub"

    response = await sessions.change_model(worker.name, {
        "scope": worker.scope, "model": "hubopus", "effort": "max", "via": "mcp",
    }, request)
    assert response.status_code == expected_status
    if gate == "non_studio":
        assert "designated studio project" in json.loads(response.body)["error"]
    worker._backend.disconnect.assert_not_awaited()
    assert saved_selection(worker) == before
    assert (worker.model, worker.effort, worker.effort_pinned, worker.session_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("same_model", [True, False])
@pytest.mark.parametrize("failure", ["disconnect", "save"])
async def test_failed_switch_can_retry_with_original_state(tmp_path, monkeypatch, same_model, failure):
    source = HUB_OPUS56_MODEL if same_model else HUB_ASTRA_MODEL
    worker = stored_session(tmp_path, source, effort="max", pinned=True)
    worker._backend = SimpleNamespace(disconnect=AsyncMock())
    before = saved_selection(worker)
    with monkeypatch.context() as patch:
        if failure == "disconnect":
            patch.setattr(worker._backend.disconnect, "side_effect", OSError("synthetic disconnect failure"))
        else:
            def fail_write(_snapshot):
                raise OSError("synthetic database failure")

            patch.setattr("app.session.save_session", fail_write)
        result = await worker.change_model(HUB_OPUS56_MODEL, effort="xhigh")
    assert not result["ok"]
    assert saved_selection(worker) == before
    assert (worker.model, worker.effort, worker.effort_pinned, worker.session_id) == before
    if same_model:
        assert client_selection(worker) == ("claude-opus-5-6", "max", "native-session")

    assert (await worker.change_model(HUB_OPUS56_MODEL, effort="xhigh"))["ok"]
    assert saved_selection(worker) == (HUB_OPUS56_MODEL, "xhigh", True, "native-session" if same_model else "")
    await worker._await_log_futures()


@pytest.mark.asyncio
async def test_legacy_hub_rollback_reapplies_the_pinned_opus_effort(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    worker = stored_session(tmp_path, model=HUB_OPUS55_MODEL, effort="xhigh", pinned=True)
    retarget = AsyncMock()
    worker._backend = SimpleNamespace(session_id=worker.session_id, retarget_model=retarget)

    def fail_write(_snapshot):
        raise OSError("synthetic database failure")

    monkeypatch.setattr("app.session.save_session", fail_write)
    result = await worker.change_model(HUB_NEON_MODEL)
    assert result["error_code"] == "hub_in_place_switch_persistence_failed"
    assert retarget.await_args_list == [call(HUB_NEON_MODEL), call(HUB_OPUS55_MODEL, effort="xhigh")]
    assert saved_selection(worker) == (HUB_OPUS55_MODEL, "xhigh", True, "native-session")


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_away", [False, True])
async def test_cancelled_request_finishes_commit_before_releasing_session_lock(tmp_path, monkeypatch, switch_away):
    worker = stored_session(tmp_path, effort="xhigh" if switch_away else "high", pinned=switch_away)
    before = saved_selection(worker)
    target = HUB_SONNET56_MODEL if switch_away else HUB_OPUS56_MODEL
    effort = None if switch_away else "max"
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release = Event()

    def wait_then_save(snapshot):
        loop.call_soon_threadsafe(writing.set)
        assert release.wait(timeout=5)
        db.save_session(snapshot)

    monkeypatch.setattr("app.session.save_session", wait_then_save)
    change = asyncio.create_task(worker.change_model(target, effort=effort))
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        change.cancel()
        await asyncio.sleep(0)
        change.cancel()
        await asyncio.sleep(0)
        assert worker._lifecycle_lock.locked()
        assert saved_selection(worker) == before
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await change
    expected = ((HUB_SONNET56_MODEL, "high", False, "") if switch_away else
                (HUB_OPUS56_MODEL, "max", True, "native-session"))
    assert saved_selection(worker) == expected
    assert worker.model == expected[0]
    assert (worker.effort, worker.effort_pinned) == expected[1:3]
    assert not worker._lifecycle_lock.locked()
    await worker._await_log_futures()
