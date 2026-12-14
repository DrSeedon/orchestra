"""Offline persistent worker admission, durable deadline and prompt contracts."""
import asyncio
from pathlib import Path
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import db, manager, mcp_stdio, pipeline, quota_gate, tm, turn_signals
from app.backend_codex import CodexBackend
from app.models import HUB_ASTRA_MODEL, PersistentModeError
from app.routes import sessions
from app.session import AgentStatus, PERSISTENT_PROMPT

pytestmark = pytest.mark.usefixtures("isolated_hub_env")


def limits(used=69.99, plan="Pro"):
    return {"providers": {"codex": {"active_id": "selected", "ids": [
        {"id": "other", "plan": "Pro", "windows": [{"kind": "weekly", "used_pct": 1}]},
        {"id": "selected", "plan": plan, "creds_loaded": True, "windows": [
            {"kind": "five_hour", "used_pct": 2, "window_minutes": 300},
            {"kind": "weekly", "used_pct": used, "window_minutes": 10080},
        ]},
    ]}}}


@pytest.fixture
def relay(monkeypatch, isolated_hub_env):
    state = SimpleNamespace(data=limits(), calls=[], status=200)
    client = httpx.AsyncClient

    def respond(request):
        state.calls.append(str(request.url))
        if isinstance(state.data, Exception):
            raise state.data
        if isinstance(state.data, bytes):
            return httpx.Response(state.status, content=state.data)
        return httpx.Response(state.status, json=state.data)

    def offline(**kwargs):
        assert kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", offline)
    monkeypatch.setenv("T3_VPS_RELAY_BASE", "http://fixture.invalid/")
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "codex")
    return state


@pytest.mark.asyncio
async def test_fresh_active_slot_only_and_base_precedence(monkeypatch, relay):
    await quota_gate.require_persistent_capacity()
    monkeypatch.setenv("ORCHESTRA_HUB_RELAY_BASE", "http://primary.invalid/")
    relay.data = limits(70)
    with pytest.raises(PersistentModeError, match="< 70%"):
        await quota_gate.require_persistent_capacity()
    assert relay.calls == ["http://fixture.invalid/relay/limits", "http://primary.invalid/relay/limits"]


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["Pro", "ChatGPT Pro", "  CHATGPT pro  "])
async def test_pro_plan_weekly_boundary(relay, plan):
    relay.data = limits(69.99, plan)
    await quota_gate.require_persistent_capacity()
    for used in (70, 70.01):
        relay.data = limits(used, plan)
        with pytest.raises(PersistentModeError, match="< 70%") as error:
            await quota_gate.require_persistent_capacity()
        assert error.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["plus", "ChatGPT Plus", "team", "free", " ", None])
async def test_non_pro_active_plan_refused_even_at_low_usage(relay, plan):
    relay.data = limits(10, plan)
    with pytest.raises(PersistentModeError, match="cannot confirm") as error:
        await quota_gate.require_persistent_capacity()
    assert error.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "offline", "http", "json", "missing", "unknown", "ambiguous", "plus", "no_plan", "stale",
    "no_week", "duplicate_week", "wrong_window", "rejected", "error", "unloaded",
    70, 99, -1, 120, None, "20", False,
])
async def test_refuse_unverified_or_high_weekly_utilization(relay, bad):
    codex = relay.data["providers"]["codex"]
    slot = codex["ids"][1]
    weekly = slot["windows"][1]
    if bad == "offline":
        relay.data = httpx.ConnectError("fake")
    elif bad == "http":
        relay.status = 503
    elif bad == "json":
        relay.data = b"{"
    elif bad == "missing":
        relay.data = {"providers": {}}
    elif bad == "unknown":
        codex["active_id"] = "missing"
    elif bad == "ambiguous":
        codex["ids"].append(slot)
    elif bad == "plus":
        slot["plan"] = "Plus"
    elif bad == "no_plan":
        del slot["plan"]
    elif bad == "stale":
        weekly["resets_at"] = time.time() - 10
    elif bad == "no_week":
        slot["windows"].pop()
    elif bad == "duplicate_week":
        slot["windows"].append(weekly)
    elif bad == "wrong_window":
        weekly["window_minutes"] = 300
    elif bad in ("rejected", "error"):
        slot[bad] = True
    elif bad == "unloaded":
        slot["creds_loaded"] = False
    else:
        weekly["used_pct"] = bad
    with pytest.raises(PersistentModeError) as error:
        await quota_gate.require_persistent_capacity()
    assert error.value.status_code == 403


@pytest.mark.parametrize("binding", ["persistent", *[
    {key: "persistent"} for key in ("default", "codex", "hub", "hubsol", "astra", "hubastra62", "unknown")
]])
def test_manifest_rejects_broad_or_wrong_binding(binding):
    with pytest.raises(ValueError, match="persistent"):
        pipeline.RoleSpec(label="test", kind="worker", effort=binding)


def test_manifest_exact_binding_only_at_worker_spawn():
    binding = {"hubastra": "persistent"}
    with pytest.raises(ValueError, match="worker"):
        pipeline.RoleSpec(label="test", kind="orchestrator", effort=binding)
    spec = pipeline.RoleSpec(label="test", kind="worker", effort=binding)
    assert pipeline.resolve_effort(spec.effort, "hubastra", "codex", at_spawn=True) == "persistent"
    assert pipeline.resolve_effort(spec.effort, "hubastra", "codex") is None
    assert pipeline.resolve_effort(spec.effort, "astra", "codex", at_spawn=True) is None


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(tmp_path, relay, configured_hub, monkeypatch):
    db.init_db()
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "--allow-empty", "-qm", "root")
    with tm._conn() as conn:
        tm.ensure_project(conn, "fixture", scope=str(repo))
    mgr = manager.SessionManager()
    monkeypatch.setattr(sessions, "manager", mgr)
    monkeypatch.setattr("app.routes.system._is_safe_path", lambda path: path == str(repo))
    return SimpleNamespace(repo=repo, mgr=mgr, relay=relay)


async def create(project, **kwargs):
    args = dict(name="test-worker", scope=str(project.repo), cwd=str(project.repo),
                model="hubastra", role="worker", parent_name="parent", effort="persistent",
                planned_initial_turn=True, auto_task_acceptance_command="python -m pytest",
                use_worktree=True, repo_path=str(project.repo))
    return await sessions.create_session(sessions.CreateSessionRequest(**(args | kwargs)))


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs,code", [
    *[({"model": model}, 403) for model in ("astra", "gpt-6.3-astra", "hubastra62", "hubsol", "luna", "hubneon")],
    ({"is_orchestrator": True}, 403), ({"role": "orchestrator"}, 403),
    ({"role": "reviewer"}, 403), ({"name": "night-cron"}, 403), ({"name": "svc-watchdog"}, 403),
    ({"standalone": True, "parent_name": ""}, 403),
    ({"persistent_deadline_seconds": 599}, 400), ({"persistent_deadline_seconds": 21601}, 400),
    ({"effort": None, "persistent_deadline_seconds": 600}, 400),
    ({"planned_initial_turn": False}, 400),
    ({"auto_task_acceptance_command": "  "}, 400), ({"auto_task_acceptance_command": "''"}, 400),
    ({"task_id": "42"}, 400),
])
async def test_reject_before_allocation(project, kwargs, code):
    response = await create(project, **kwargs)
    assert response.status_code == code, response.body
    assert not db.get_all_sessions() and not project.mgr.sessions
    assert git(project.repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not project.relay.calls
    with tm._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tm_tasks").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_quota_refusal_before_allocation_and_retry(project):
    project.relay.data = limits(70)
    response = await create(project)
    assert response.status_code == 403 and b"70%" in response.body
    assert not db.get_all_sessions()
    assert git(project.repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    with tm._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tm_tasks").fetchone()[0] == 0
    project.relay.data = limits(0)
    result = await create(project)
    assert isinstance(result, dict), result.body
    worker = project.mgr.sessions[result["id"]]
    worker.cancel_persistent_timer()
    assert worker.model == HUB_ASTRA_MODEL and worker.effort == "persistent"
    assert worker.persistent_deadline_at == pytest.approx(time.time() + 7200, abs=10)
    assert db.get_session(worker.id)["persistent_deadline_at"] == worker.persistent_deadline_at
    assert worker.system_prompt.count(PERSISTENT_PROMPT.strip()) == 1
    for term in ("git commit", "acceptance_command exits 0", "3 consecutive", "BLOCKER.md", "weaken"):
        assert term in worker.system_prompt
    assert not await worker._apply_manifest_effort()
    assert worker._make_backend().reasoning_effort == "persistent"
    rename = await sessions.rename_session(worker.name, {"scope": worker.scope, "new_name": "agent-watch"})
    assert rename.status_code == 403
    switch = await sessions.change_model(worker.name, {"scope": worker.scope, "model": "astra"})
    assert switch.status_code == 403
    for target in ("gpt-6.3-astra", "hub-gpt-6.2-sol"):
        assert not (await worker.change_model(target))["ok"]
        assert worker.model == HUB_ASTRA_MODEL
    normal = await create(project, name="regular", effort=None)
    assert isinstance(normal, dict), normal.body
    assert PERSISTENT_PROMPT.strip() not in project.mgr.sessions[normal["id"]].system_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [600, 21600])
async def test_bound_task_owns_oracle_and_deadline(project, seconds):
    missing = tm.create_task_for_scope(str(project.repo), "missing oracle")
    response = await create(project, task_id=str(missing["par_number"]))
    assert response.status_code == 400 and b"acceptance_command" in response.body
    bound = tm.create_task_for_scope(str(project.repo), "test", acceptance_command="pytest")
    result = await create(project, task_id=str(bound["par_number"]), auto_task_acceptance_command="",
                          persistent_deadline_seconds=seconds)
    assert isinstance(result, dict), result.body
    worker = project.mgr.sessions[result["id"]]
    worker.cancel_persistent_timer()
    assert worker.persistent_deadline_at == pytest.approx(time.time() + seconds, abs=10)


@pytest.mark.asyncio
async def test_concurrent_spawns_global_and_unloaded_cap(project):
    first, second = await asyncio.gather(create(project), create(project, name="second"))
    success, conflict = (first, second) if isinstance(first, dict) else (second, first)
    assert isinstance(success, dict), success.body
    assert conflict.status_code == 409 and len(project.relay.calls) == 1
    worker = project.mgr.sessions.pop(success["id"])
    duplicate = worker._to_db_dict() | {"id": "other", "scope": "/other"}
    with pytest.raises(sqlite3.IntegrityError, match="sessions.effort"):
        db.save_session(duplicate)
    worker.cancel_persistent_timer()
    assert (await create(project, name="third")).status_code == 409
    db.archive_session(worker.id)
    result = await create(project, name="fourth")
    assert isinstance(result, dict), result.body
    project.mgr.sessions[result["id"]].cancel_persistent_timer()


@pytest.mark.asyncio
async def test_deadline_interrupt_preserves_git_and_reports(project, monkeypatch):
    result = await create(project)
    assert isinstance(result, dict), result.body
    worker = project.mgr.sessions[result["id"]]
    wt = Path(worker.worktree_path)
    (wt / "done").write_text("milestone")
    git(wt, "add", "done")
    git(wt, "commit", "-qm", "green")
    head = git(wt, "rev-parse", "HEAD")
    (wt / "wip").write_text("unfinished")
    worker.status = AgentStatus.RUNNING
    worker.persistent_deadline_at = time.time() + 0.02
    parent = SimpleNamespace(id="parent-id", name="parent")
    lookup = AsyncMock(return_value=parent)
    deliver = AsyncMock()
    monkeypatch.setattr(project.mgr, "ensure_loaded", lookup)
    monkeypatch.setattr(project.mgr, "send", deliver)
    monkeypatch.setattr("app.report_holds.ensure_runner", lambda _: None)
    project.mgr._arm_persistent_deadline(worker)
    await asyncio.wait_for(worker._persistent_timer, timeout=3)
    await worker._drain_persist()
    assert worker._manually_interrupted and worker.status == AgentStatus.IDLE
    assert git(wt, "rev-parse", "HEAD") == head and (wt / "wip").read_text() == "unfinished"
    lookup.assert_awaited_once_with("parent", worker.scope)
    deliver.assert_awaited_once()
    assert deliver.await_args.args[0] == parent.id
    assert "Persistent deadline expired" in deliver.await_args.args[1]
    await project.mgr._watch_persistent_deadline(worker)
    deliver.assert_awaited_once()
    with db._conn() as conn:
        row = conn.execute("SELECT * FROM turn_signals WHERE worker_session_id=?", (worker.id,)).fetchone()
        assert row["stop_reason"] == "persistent_deadline"
    with pytest.raises(PersistentModeError, match="expired"):
        worker._start_turn_state()


@pytest.mark.asyncio
async def test_mcp_passes_opt_in_only(monkeypatch):
    api = AsyncMock(return_value={"worktree_path": "/wt", "branch": "task-1/w", "repo_path": "/s",
                                 "git_common_dir": "/s/.git", "ok": True})
    monkeypatch.setattr(mcp_stdio, "_api", api)
    monkeypatch.setattr(mcp_stdio, "SCOPE", "/s")
    await mcp_stdio.spawn_worker("w", "task", "/s", "hubastra", task_id="1",
                                 effort="persistent", persistent_deadline_seconds=999)
    body = api.await_args_list[0].kwargs["json"]
    assert body["effort"] == "persistent" and body["persistent_deadline_seconds"] == 999


def test_backend_rejects_persistent_on_other_models_and_retarget(relay, tmp_path, monkeypatch):
    for model in ("gpt-6.3-astra", "hub-gpt-6.2-astra", "hub-gpt-6.2-sol"):
        with pytest.raises(PersistentModeError):
            CodexBackend(model, str(tmp_path), reasoning_effort="persistent")
    backend = CodexBackend(HUB_ASTRA_MODEL, str(tmp_path), reasoning_effort="persistent")
    with pytest.raises(PersistentModeError):
        backend.retarget_model("gpt-6.3-astra")
    with pytest.raises(PersistentModeError):
        CodexBackend("hubastra", str(tmp_path), reasoning_effort="persistent", is_orchestrator=True)
    monkeypatch.delenv("ORCHESTRA_HUB_DIRECT_PROVIDERS")
    with pytest.raises(PersistentModeError, match="relay"):
        CodexBackend("hubastra", str(tmp_path), reasoning_effort="persistent")


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_runner_web_restart_adopts_then_enforces_original_deadline(project, tmp_path, monkeypatch, expired):
    from app import backend_codex
    from app.runner.daemon import RunnerDaemon
    from app.runner_client import close_shared_runner_client
    from tests.test_runner_codex_grok_adopt import (
        USER_PROV, _patch_provider_safety_offline, _setup_fake_codex, _wait_for_file,
    )

    _patch_provider_safety_offline(monkeypatch, tmp_path)
    gates = _setup_fake_codex(tmp_path, monkeypatch, scenario="simple")
    relay = tmp_path / "relay"
    (relay / "bin").mkdir(parents=True)
    (relay / "bin" / "codex").symlink_to(backend_codex.CODEX_BIN)
    (relay / "codex-home").mkdir()
    (relay / "codex-home" / "config.toml").write_text(
        'model_provider = "fixture"\n[model_providers.fixture]\nbase_url = "http://127.0.0.1:1"\n'
    )
    sock = tmp_path / "runner.sock"
    monkeypatch.setenv("ORCHESTRA_RUNNER_SOCKET", str(sock))
    monkeypatch.setenv("ORCHESTRA_RUNNER_RUNTIMES", "codex")
    monkeypatch.setattr(turn_signals, "deliver_due", AsyncMock())
    daemon = RunnerDaemon(socket_path=sock, state_dir=tmp_path / "state", gc_interval_s=0)
    await daemon.start()
    try:
        result = await create(project)
        assert isinstance(result, dict), result.body
        sid = result["id"]
        before = project.mgr.sessions[sid]
        await before.send("work", provenance=USER_PROV)
        await _wait_for_file(gates / "turn_active")
        await before._drain_persist()
        first = db.runtime_attachment_get(sid)
        assert first["runtime_kind"] == "runner_jsonrpc"
        assert before._backend.reasoning_effort == "persistent"
        assert before._backend._relay_spec is not None
        deadline = before.persistent_deadline_at
        assert db.get_session(sid)["persistent_deadline_at"] == deadline
        await before.stop()
        await before._drain_persist()
        assert before._persistent_timer is None
        await close_shared_runner_client()
        if expired:
            # Simulate the web process being down beyond the absolute cutoff.
            deadline = time.time() - 1
            with db._conn() as conn:
                conn.execute("UPDATE sessions SET persistent_deadline_at=? WHERE id=?", (deadline, sid))
        after = manager.SessionManager()
        await after.auto_resume_all()
        worker = after.sessions[sid]
        assert after._last_reattach_outcomes[sid]["reattached"] is True
        assert worker._backend.runner_proc_id == first["payload"]["proc_id"]
        assert worker.effort == "persistent" and worker._backend.reasoning_effort == "persistent"
        assert worker.persistent_deadline_at == deadline
        if expired:
            assert worker.status == AgentStatus.IDLE and worker._manually_interrupted
            turn_signals.deliver_due.assert_awaited_once()
        else:
            assert worker.status == AgentStatus.RUNNING and not worker._persistent_timer.done()
            await worker.interrupt()
        worker.cancel_persistent_timer()
        await worker._drain_persist()
        assert db.get_session(sid)["persistent_deadline_at"] == deadline
        await worker._disconnect_backend()
    finally:
        await close_shared_runner_client()
        await daemon.stop()


def test_additive_migration_existing_sessions():
    db.init_db()
    with db._conn() as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN persistent_deadline_at")
    db.init_db()
    db.init_db()
    with db._conn() as conn:
        assert sum(row[1] == "persistent_deadline_at" for row in conn.execute("PRAGMA table_info(sessions)")) == 1


@pytest.mark.asyncio
async def test_restart_rearms_idle_worker_without_native_thread(project):
    result = await create(project)
    worker = project.mgr.sessions[result["id"]]
    worker.cancel_persistent_timer()
    assert not db.get_session(worker.id)["session_id"]
    mgr = manager.SessionManager()
    await mgr.auto_resume_all()
    recovered = mgr.sessions[worker.id]
    assert recovered.persistent_deadline_at == worker.persistent_deadline_at
    assert not recovered._persistent_timer.done()
    assert recovered.system_prompt.count(PERSISTENT_PROMPT.strip()) == 1
    recovered.cancel_persistent_timer()
    await recovered._drain_persist()
