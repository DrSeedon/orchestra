"""V-1398 (PR 4): auto_task_title, merge auto_archive, and cross-scope admin tools."""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app import db, manager as manager_mod, mcp_proof, mcp_stdio as m, merge_operations as ops
from app import project_catalog, tm
from app.main import app
from app.quota_gate import QuotaDecision, QuotaGateError
from app.routes import sessions as sessions_route
from app.task_runtime import TaskRuntime, task_runtime_mode
from app.task_store import TaskStore


def _blocked_quota_error(reason: str = "quota closed") -> QuotaGateError:
    return QuotaGateError(
        QuotaDecision(
            state="blocked",
            model="hub-gpt-6.2-sol",
            provider="codex",
            provider_label="Codex",
            lane="weekly",
            gated=True,
            utilization=95.0,
            progress=50.0,
            tolerance_pp=10.0,
            limit_pct=60.0,
            observed_at=1.0,
            valid_until=2.0,
            reset_at=None,
            window_starts_at=None,
            reason=reason,
        )
    )


def _configure_synthetic_hub_env(tmp_path: Path, monkeypatch) -> None:
    """Keep Hub admission checks self-contained in clean CI without host .env."""
    key_file = tmp_path / "synthetic-hub-ssh-key"
    key_file.write_text("synthetic-test-key\n", encoding="utf-8")
    monkeypatch.setenv("ORCHESTRA_HUB_MCP_BASE", "http://hub.invalid")
    monkeypatch.setenv("ORCHESTRA_HUB_MCP_TOKEN", "pytest-synthetic-hub-val")
    monkeypatch.delenv("ORCHESTRA_HUB_MCP_TOKEN_FILE", raising=False)
    monkeypatch.delenv("ORCHESTRA_HUB_LOCAL", raising=False)
    monkeypatch.setenv("ORCHESTRA_HUB_SSH", "pytest@hub.invalid")
    monkeypatch.setenv("ORCHESTRA_HUB_SSH_KEY", str(key_file))


def _client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


def _make_session_row(
    session_id: str,
    name: str,
    scope: str,
    *,
    role: str = "worker",
    is_orchestrator: int = 0,
    parent_id: str = "",
    parent_name: str = "",
    status: str = "idle",
    worktree_path: str = "",
    branch: str = "task-1/worker",
    base_branch: str = "main",
    task_id: str = "",
) -> dict:
    return {
        "id": session_id,
        "name": name,
        "scope": scope,
        "cwd": scope,
        "model": "hub-gpt-6.2-sol",
        "system_prompt": "",
        "status": status,
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": worktree_path,
        "branch": branch,
        "base_branch": base_branch,
        "is_orchestrator": is_orchestrator,
        "role": role,
        "parent_id": parent_id,
        "parent_name": parent_name,
        "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "task_id": task_id,
        "needs_switch": 0,
    }


def _mcp_headers(session_id: str, proof: str | None = None) -> dict[str, str]:
    return {
        "X-Orchestra-Session-Id": session_id,
        "X-Orchestra-Mcp-Proof": mcp_proof.issue_mcp_proof(session_id) if proof is None else proof,
    }


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolated SQLite DB, Git TaskStore runtime, project catalog, and test repo."""
    db_path = tmp_path / "orchestra.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    _configure_synthetic_hub_env(tmp_path, monkeypatch)
    db.init_db()

    repo = _init_repo(tmp_path / "proj-main")
    scope = str(repo)

    cat_file = tmp_path / "projects.yaml"
    cat_root = tmp_path / "catalog-scopes"
    cat_root.mkdir()
    cat_file.write_text(
        "version: 1\n"
        "projects:\n"
        "- tag: proj-main\n"
        "  name: Main Project\n"
        f"  scope: {scope}\n"
        "  write_namespace: proj-main\n"
        "  namespaces:\n"
        "    proj-main: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(cat_file))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(cat_root))
    project_catalog.reset_cache()

    task_repo = tmp_path / "tasks-store"
    task_repo.mkdir()
    _git(task_repo, "init", "-b", "main")
    _git(task_repo, "config", "user.name", "Test")
    _git(task_repo, "config", "user.email", "test@example.com")
    store = TaskStore(task_repo, origin="V")
    store.initialize()

    with db._conn() as conn:
        tm.sync_catalog(conn)

    runtime = TaskRuntime(store, db_path)
    with task_runtime_mode(runtime):
        ops._runner_tasks.clear()
        yield SimpleNamespace(
            tmp_path=tmp_path,
            db_path=db_path,
            repo=repo,
            scope=scope,
            runtime=runtime,
            cat_file=cat_file,
        )
    project_catalog.reset_cache()


def _task_count() -> int:
    with db._conn() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM tm_tasks").fetchone()[0])


def _all_tasks() -> list[dict]:
    with db._conn() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM tm_tasks ORDER BY id").fetchall()]


# ── Part 1: spawn_worker(..., auto_task_title=...) ──────────────────────────


@pytest.mark.asyncio
async def test_auto_task_title_mutually_exclusive_with_task_id(isolated_env, monkeypatch):
    api = AsyncMock()
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "SCOPE", isolated_env.scope)

    with pytest.raises(m.ApiToolError) as exc_info:
        await m.spawn_worker(
            name="w-excl",
            task="do stuff",
            repo_path=isolated_env.scope,
            model="hubsol",
            task_id="V-1",
            auto_task_title="Auto task",
        )
    assert exc_info.value.code == "invalid_argument"
    assert exc_info.value.status == 400
    api.assert_not_awaited()

    monkeypatch.setattr("app.routes.system._is_safe_path", lambda *_: True)
    client = _client()
    try:
        resp = client.post(
            "/api/sessions",
            json={
                "name": "w-excl",
                "cwd": isolated_env.scope,
                "scope": isolated_env.scope,
                "model": "hub-gpt-6.2-sol",
                "task_id": "V-1",
                "auto_task_title": "Auto task",
            },
        )
    finally:
        client.close()
    assert resp.status_code == 400
    body = resp.json()
    assert body["code"] == "invalid_argument"
    assert _task_count() == 0


@pytest.mark.asyncio
async def test_auto_task_title_creates_task_with_priority_and_acceptance_command(
    isolated_env, monkeypatch
):
    orch_id = "orch-auto-task"
    db.save_session(
        _make_session_row(
            orch_id, "proj-orch", isolated_env.scope, role="orchestrator", is_orchestrator=1
        )
    )
    worker_id = "worker-plain"
    db.save_session(
        _make_session_row(worker_id, "plain-w", isolated_env.scope, role="worker", is_orchestrator=0)
    )

    monkeypatch.setattr("app.routes.system._is_safe_path", lambda *_: True)
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    monkeypatch.setattr(
        "app.manager.AgentSession.start", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("app.manager.SessionManager.assemble_prompt", lambda *a, **kw: ("sys", ""))

    # 1. Non-orchestrator HTTP call with auto_task_acceptance_command -> 403
    client = _client()
    try:
        forbidden = client.post(
            "/api/sessions",
            headers=_mcp_headers(worker_id),
            json={
                "name": "w-forb",
                "cwd": isolated_env.scope,
                "scope": isolated_env.scope,
                "model": "hub-gpt-6.2-sol",
                "auto_task_title": "Unauthorized cmd",
                "auto_task_acceptance_command": "pytest -q",
            },
        )
        assert forbidden.status_code == 403
        assert _task_count() == 0

        # 2. Verified orchestrator HTTP call creates task with priority=1 & acceptance_command
        delivery_id = str(uuid.uuid4())
        created = client.post(
            "/api/sessions",
            headers=_mcp_headers(orch_id),
            json={
                "name": "w-auto",
                "cwd": isolated_env.scope,
                "scope": isolated_env.scope,
                "model": "hub-gpt-6.2-sol",
                "use_worktree": True,
                "repo_path": isolated_env.scope,
                "parent_name": "proj-orch",
                "planned_initial_turn": True,
                "initial_task_title": "Detailed prompt body",
                "initial_delivery_id": delivery_id,
                "auto_task_title": "Auto-created PR4 task",
                "auto_task_priority": 1,
                "auto_task_acceptance_command": "pytest tests/test_ok.py",
            },
        )
    finally:
        client.close()
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["task"]["title"] == "Auto-created PR4 task"
    assert payload["task"]["auto_created"] is True
    assert payload["task"]["ref"].startswith("V-")
    assert payload["task_id"] == payload["task"]["ref"]

    tasks = _all_tasks()
    assert len(tasks) == 1
    assert tasks[0]["title"] == "Auto-created PR4 task"
    assert tasks[0]["priority"] == 1
    assert tasks[0]["acceptance_command"] == "pytest tests/test_ok.py"

    # 3. MCP spawn_worker strips acceptance_command for non-orchestrators and prints Task ref
    api = AsyncMock(
        side_effect=[
            {
                "worktree_path": "/tmp/wt",
                "branch": "task-V-1/w-mcp",
                "repo_path": isolated_env.scope,
                "git_common_dir": f"{isolated_env.scope}/.git",
                "task": {"ref": "V-1", "par_number": 1, "status": "in_progress"},
            },
            {
                "ok": True,
                "delivery_id": delivery_id,
                "delivery_state": "ACCEPTED",
                "acceptance": "ACCEPTED",
            },
        ]
    )
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m, "SCOPE", isolated_env.scope)
    monkeypatch.setattr(m, "ROLE", "worker")
    out = await m.spawn_worker(
        name="w-mcp",
        task="implement feature",
        repo_path=isolated_env.scope,
        model="hubsol",
        auto_task_title="Feature task",
        auto_task_priority=1,
        auto_task_acceptance_command="pytest -q",
        delivery_id=delivery_id,
    )
    post_body = api.await_args_list[0].kwargs["json"]
    assert post_body["auto_task_title"] == "Feature task"
    assert post_body["auto_task_priority"] == 1
    assert "auto_task_acceptance_command" not in post_body
    assert "Task: #V-1 [in_progress]" in out


@pytest.mark.asyncio
async def test_auto_task_title_idempotent_retry_with_same_delivery_id(isolated_env, monkeypatch):
    mgr = manager_mod.SessionManager()
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    monkeypatch.setattr("app.manager.AgentSession.start", AsyncMock(return_value=None))
    monkeypatch.setattr(mgr, "assemble_prompt", lambda *a, **kw: ("sys", ""))

    delivery_id = str(uuid.uuid4())
    real_create_worktree = manager_mod.create_worktree
    attempts = {"n": 0}

    def flaky_worktree(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient worktree failure")
        return real_create_worktree(*args, **kwargs)

    monkeypatch.setattr(manager_mod, "create_worktree", flaky_worktree)

    # First attempt creates task with request_key=f"spawn:{delivery_id}" then fails in create_worktree
    with pytest.raises(RuntimeError, match="transient worktree failure"):
        await mgr.create_session(
            name="w-retry",
            scope=isolated_env.scope,
            cwd=isolated_env.scope,
            model="hub-gpt-6.2-sol",
            use_worktree=True,
            repo_path=isolated_env.scope,
            planned_initial_turn=True,
            initial_delivery_id=delivery_id,
            auto_task_title="Idempotent spawn task",
            auto_task_priority=1,
        )
    assert _task_count() == 1
    first_task = _all_tasks()[0]

    # Retry with the exact same delivery_id reuses the same task without duplicating it
    session = await mgr.create_session(
        name="w-retry",
        scope=isolated_env.scope,
        cwd=isolated_env.scope,
        model="hub-gpt-6.2-sol",
        use_worktree=True,
        repo_path=isolated_env.scope,
        planned_initial_turn=True,
        initial_delivery_id=delivery_id,
        auto_task_title="Idempotent spawn task",
        auto_task_priority=1,
    )
    assert _task_count() == 1
    reused = _all_tasks()[0]
    assert reused["id"] == first_task["id"]
    assert reused["par_number"] == first_task["par_number"]
    assert reused["status"] == "in_progress"
    assert reused["worker_session_id"] == session.id
    assert session.task_id == f"V-{reused['par_number']}"


@pytest.mark.asyncio
async def test_auto_task_title_leaves_zero_tasks_on_quota_or_conflict(isolated_env, monkeypatch):
    mgr = manager_mod.SessionManager()
    monkeypatch.setattr("app.manager.AgentSession.start", AsyncMock(return_value=None))
    monkeypatch.setattr(mgr, "assemble_prompt", lambda *a, **kw: ("sys", ""))

    # 1. Quota gate refuses spawn -> 0 tasks created
    monkeypatch.setattr(
        "app.quota_gate.session_requires_quota", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        "app.quota_gate.get_worker_admission", AsyncMock(return_value={"allowed": False})
    )
    monkeypatch.setattr(
        "app.quota_gate.require_worker_admission",
        MagicMock(side_effect=_blocked_quota_error("quota closed")),
    )
    with pytest.raises(QuotaGateError):
        await mgr.create_session(
            name="w-quota",
            scope=isolated_env.scope,
            cwd=isolated_env.scope,
            model="hub-gpt-6.2-sol",
            use_worktree=True,
            repo_path=isolated_env.scope,
            planned_initial_turn=True,
            initial_delivery_id=str(uuid.uuid4()),
            auto_task_title="Should not exist on quota",
        )
    assert _task_count() == 0

    # 2. Hub capacity refuses spawn -> 0 tasks created
    monkeypatch.setattr("app.quota_gate.session_requires_quota", lambda *a, **kw: False)
    monkeypatch.setattr(
        "app.hub_pool.require_hub_capacity",
        AsyncMock(side_effect=_blocked_quota_error("hub busy")),
    )
    with pytest.raises(QuotaGateError):
        await mgr.create_session(
            name="w-cap",
            scope=isolated_env.scope,
            cwd=isolated_env.scope,
            model="hub-gpt-6.2-sol",
            use_worktree=True,
            repo_path=isolated_env.scope,
            planned_initial_turn=True,
            initial_delivery_id=str(uuid.uuid4()),
            auto_task_title="Should not exist on capacity",
        )
    assert _task_count() == 0

    # 3. Name conflict refuses spawn -> 0 tasks created
    monkeypatch.setattr("app.hub_pool.require_hub_capacity", AsyncMock())
    db.save_session(_make_session_row("existing-id", "w-taken", isolated_env.scope))
    with pytest.raises(manager_mod.SpawnConflict):
        await mgr.create_session(
            name="w-taken",
            scope=isolated_env.scope,
            cwd=isolated_env.scope,
            model="hub-gpt-6.2-sol",
            use_worktree=True,
            repo_path=isolated_env.scope,
            planned_initial_turn=True,
            initial_delivery_id=str(uuid.uuid4()),
            auto_task_title="Should not exist on name conflict",
        )
    assert _task_count() == 0


# ── Part 2: merge_worker(..., auto_archive=True) ────────────────────────────


@pytest.mark.asyncio
async def test_auto_archive_intake_validation_rejects_next_task_and_continue(isolated_env):
    client = _client()
    try:
        for extra in (
            {"next_task_id": "V-99"},
            {"task_outcome": "continue", "merge_schema_version": 2},
        ):
            resp = client.post(
                "/api/merge-operations",
                json={
                    "operation_id": str(uuid.uuid4()),
                    "name": "worker",
                    "scope": isolated_env.scope,
                    "auto_archive": True,
                    **extra,
                },
            )
            assert resp.status_code == 400
            body = resp.json()
            assert body["error"]["code"] == "INVALID_AUTO_ARCHIVE"
            assert body["result"]["operation_state"] == "FAILED"
    finally:
        client.close()

    # Also verified directly via accept_merge_operation
    res, code = await ops.accept_merge_operation(
        operation_id=str(uuid.uuid4()),
        name="worker",
        scope=isolated_env.scope,
        task_outcome="continue",
        merge_schema_version=2,
        auto_archive=True,
    )
    assert code == 400
    assert res["error"]["code"] == "INVALID_AUTO_ARCHIVE"


def test_auto_archive_persisted_in_request_json_without_breaking_legacy_hash():
    legacy = ops.normalize_request(name="w", scope="/scope", target="main")
    assert "auto_archive" not in legacy
    with_false = ops.normalize_request(name="w", scope="/scope", target="main", auto_archive=False)
    assert ops.request_hash(legacy) == ops.request_hash(with_false)

    with_true = ops.normalize_request(name="w", scope="/scope", target="main", auto_archive=True)
    assert with_true["auto_archive"] is True
    assert ops.request_hash(with_true) != ops.request_hash(legacy)


def _setup_merge_worktree(repo: Path, tmp_path: Path, name: str = "worker") -> tuple[Path, str, str]:
    wt = tmp_path / f"wt-{name}"
    branch = f"task-1/{name}"
    _git(repo, "worktree", "add", "-b", branch, str(wt), "main")
    (wt / "feature.txt").write_text("feature work\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "add feature")
    head = _git(wt, "rev-parse", "HEAD")
    return wt, branch, head


@pytest.mark.asyncio
async def test_auto_archive_post_commit_on_succeeded_and_idempotent_replay(
    isolated_env, monkeypatch
):
    wt, branch, head = _setup_merge_worktree(isolated_env.repo, isolated_env.tmp_path, "w-arch")
    sid = "sess-arch-1"
    db.save_session(
        _make_session_row(
            sid, "w-arch", isolated_env.scope, worktree_path=str(wt), branch=branch, task_id="V-1"
        )
    )
    target_before = _git(isolated_env.repo, "rev-parse", "main")
    target_after = "a" * 40

    req = ops.normalize_request(
        name="w-arch",
        scope=isolated_env.scope,
        target="main",
        task_outcome="complete",
        merge_schema_version=2,
        expected_head=head,
        acceptance_note="Verified all unit tests and diff before merge",
        auto_archive=True,
    )
    op_id = str(uuid.uuid4())
    accepted = {
        "session_id": sid,
        "name": "w-arch",
        "scope": isolated_env.scope,
        "base_branch": "main",
        "worker_branch": branch,
        "worker_head": head,
        "task_id": "V-1",
        "needs_switch": False,
        "worktree_path": str(wt),
        "admission": {
            "target": {"branch": "main", "sha": target_before},
            "oracle": {"source": "none", "required": False},
        },
    }
    _, created, status = ops.accept_operation_snapshot(
        operation_id=op_id, request=req, accepted=accepted
    )
    assert created and status == 202

    monkeypatch.setattr(
        "app.merge_test_gate.evaluate_test_gate",
        lambda *a, **kw: {"status": "PASSED", "reason": "ok", "mapped_files": []},
    )
    monkeypatch.setattr(
        "app.routes.sessions.execute_merge_session",
        AsyncMock(
            return_value={
                "ok": True,
                "state": "merged",
                "commit_point": "target_committed",
                "target_branch": "main",
                "target_before": target_before,
                "target_after": target_after,
                "worker_branch": branch,
                "worker_head": head,
                "commits_merged": 1,
                "finalization": {"stage": "APPLIED"},
            }
        ),
    )

    # Redundant branch_content_status MUST be skipped when worker_head == merged_worker_head
    branch_content_spy = MagicMock(side_effect=AssertionError("should skip redundant branch_content_status"))
    monkeypatch.setattr("app.workspace.branch_content_status", branch_content_spy)

    removed_calls: list[tuple[str, bool]] = []

    async def fake_remove(session_id: str, force: bool = False):
        removed_calls.append((session_id, force))
        with db._conn() as conn:
            conn.execute("UPDATE sessions SET status='archived' WHERE id=?", (session_id,))

    monkeypatch.setattr(sessions_route.manager, "get", lambda _sid: None)
    monkeypatch.setattr(sessions_route.manager, "_live_children", lambda *_: [])
    monkeypatch.setattr(sessions_route.manager, "remove", fake_remove)

    await ops._run_operation(op_id)

    record = ops.get_operation_record(op_id)
    assert record is not None
    assert record["state"] == "SUCCEEDED"
    assert record["request"]["auto_archive"] is True
    assert record["result"]["operation_state"] == "SUCCEEDED"
    assert record["result"]["archive"] == {"status": "ARCHIVED"}
    assert removed_calls == [(sid, False)]
    branch_content_spy.assert_not_called()

    # Replaying the exact same operation_id after archive returns 200 SUCCEEDED (no replay drift)
    replay_res, replay_status = await ops.accept_merge_operation(
        operation_id=op_id,
        name="w-arch",
        scope=isolated_env.scope,
        target="main",
        task_outcome="complete",
        merge_schema_version=2,
        expected_head=head,
        acceptance_note="Verified all unit tests and diff before merge",
        auto_archive=True,
    )
    assert replay_status == 200
    assert replay_res["operation_state"] == "SUCCEEDED"
    assert replay_res["archive"] == {"status": "ARCHIVED"}


@pytest.mark.asyncio
async def test_auto_archive_never_touches_worker_on_conflict_or_failed(isolated_env, monkeypatch):
    wt, branch, head = _setup_merge_worktree(isolated_env.repo, isolated_env.tmp_path, "w-conf")
    sid = "sess-conf-1"
    db.save_session(
        _make_session_row(
            sid, "w-conf", isolated_env.scope, worktree_path=str(wt), branch=branch, task_id="V-2"
        )
    )
    target_before = _git(isolated_env.repo, "rev-parse", "main")
    remove_mock = AsyncMock()
    monkeypatch.setattr(sessions_route.manager, "remove", remove_mock)
    monkeypatch.setattr(
        "app.merge_test_gate.evaluate_test_gate",
        lambda *a, **kw: {"status": "PASSED", "reason": "ok", "mapped_files": []},
    )

    for raw_outcome, expected_state in (
        (
            {
                "ok": False,
                "state": "conflict",
                "commit_point": "not_reached",
                "error": "merge conflict in feature.txt",
                "conflicts": ["feature.txt"],
            },
            "FAILED",
        ),
        (
            {
                "ok": False,
                "state": "partial",
                "commit_point": "target_committed",
                "error": "finalization pending",
                "finalization": {"stage": "PENDING"},
            },
            "PARTIAL",
        ),
    ):
        op_id = str(uuid.uuid4())
        req = ops.normalize_request(
            name="w-conf",
            scope=isolated_env.scope,
            target="main",
            expected_head=head,
            acceptance_note="Verified all unit tests and diff before merge",
            auto_archive=True,
        )
        ops.accept_operation_snapshot(
            operation_id=op_id,
            request=req,
            accepted={
                "session_id": sid,
                "name": "w-conf",
                "scope": isolated_env.scope,
                "base_branch": "main",
                "worker_branch": branch,
                "worker_head": head,
                "task_id": "V-2",
                "needs_switch": False,
                "worktree_path": str(wt),
                "admission": {
                    "target": {"branch": "main", "sha": target_before},
                    "oracle": {"source": "none", "required": False},
                },
            },
        )
        monkeypatch.setattr(
            "app.routes.sessions.execute_merge_session",
            AsyncMock(return_value=raw_outcome),
        )
        await ops._run_operation(op_id)
        rec = ops.get_operation_record(op_id)
        assert rec["state"] == expected_state
        assert "archive" not in rec["result"]
        remove_mock.assert_not_awaited()
        # Clear blocking partial row so second iteration runs cleanly
        with db._conn() as conn:
            conn.execute("DELETE FROM merge_operations WHERE operation_id=?", (op_id,))


@pytest.mark.asyncio
async def test_auto_archive_non_fatal_failure_preserves_succeeded_and_mcp_output(
    isolated_env, monkeypatch
):
    wt, branch, head = _setup_merge_worktree(isolated_env.repo, isolated_env.tmp_path, "w-failarch")
    sid = "sess-failarch-1"
    db.save_session(
        _make_session_row(
            sid, "w-failarch", isolated_env.scope, worktree_path=str(wt), branch=branch, task_id="V-3"
        )
    )
    target_before = _git(isolated_env.repo, "rev-parse", "main")
    op_id = str(uuid.uuid4())
    req = ops.normalize_request(
        name="w-failarch",
        scope=isolated_env.scope,
        target="main",
        expected_head=head,
        acceptance_note="Verified all unit tests and diff before merge",
        auto_archive=True,
    )
    ops.accept_operation_snapshot(
        operation_id=op_id,
        request=req,
        accepted={
            "session_id": sid,
            "name": "w-failarch",
            "scope": isolated_env.scope,
            "base_branch": "main",
            "worker_branch": branch,
            "worker_head": head,
            "task_id": "V-3",
            "needs_switch": False,
            "worktree_path": str(wt),
            "admission": {
                "target": {"branch": "main", "sha": target_before},
                "oracle": {"source": "none", "required": False},
            },
        },
    )
    monkeypatch.setattr(
        "app.merge_test_gate.evaluate_test_gate",
        lambda *a, **kw: {"status": "PASSED", "reason": "ok", "mapped_files": []},
    )
    monkeypatch.setattr(
        "app.routes.sessions.execute_merge_session",
        AsyncMock(
            return_value={
                "ok": True,
                "state": "merged",
                "commit_point": "target_committed",
                "target_branch": "main",
                "target_before": target_before,
                "target_after": "c" * 40,
                "worker_branch": branch,
                "worker_head": head,
                "commits_merged": 1,
                "finalization": {"stage": "APPLIED"},
            }
        ),
    )
    # Simulate live child blocking archive (safety invariant from delete_session)
    monkeypatch.setattr(sessions_route.manager, "get", lambda _sid: None)
    monkeypatch.setattr(sessions_route.manager, "_live_children", lambda *_: ["child-a"])
    remove_mock = AsyncMock()
    monkeypatch.setattr(sessions_route.manager, "remove", remove_mock)

    await ops._run_operation(op_id)
    rec = ops.get_operation_record(op_id)
    assert rec["state"] == "SUCCEEDED"
    assert rec["result"]["operation_state"] == "SUCCEEDED"
    assert rec["result"]["archive"]["status"] == "FAILED"
    assert "child-a" in rec["result"]["archive"]["error"]
    remove_mock.assert_not_awaited()

    # Verify MCP merge_worker formats both ARCHIVED and FAILED archive outcomes cleanly
    api = AsyncMock(
        side_effect=[
            {"merge_schema_version": 2, "capabilities": ["operation-v1", "task-lifecycle-v2", "work-review-v2"]},
            {"result": rec["result"], "error": None},
        ]
    )
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m, "SCOPE", isolated_env.scope)
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    tool_res = await m.merge_worker(
        name="w-failarch",
        expected_head=head,
        acceptance_note="Verified all unit tests and diff before merge",
        auto_archive=True,
    )
    assert not tool_res.isError
    assert api.await_args_list[1].kwargs["json"]["auto_archive"] is True
    assert tool_res.structuredContent["result"]["operation_state"] == "SUCCEEDED"
    assert tool_res.structuredContent["result"]["archive"]["status"] == "FAILED"
    assert "SUCCEEDED" in tool_res.content[0].text
    assert "Archive FAILED:" in tool_res.content[0].text


@pytest.mark.asyncio
async def test_auto_archive_drift_runs_full_branch_content_status(isolated_env, monkeypatch):
    wt, branch, head = _setup_merge_worktree(isolated_env.repo, isolated_env.tmp_path, "w-drift")
    sid = "sess-drift-1"
    db.save_session(
        _make_session_row(
            sid, "w-drift", isolated_env.scope, worktree_path=str(wt), branch=branch, task_id="V-4"
        )
    )
    # Add a new unmerged commit after merged_worker_head
    (wt / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(wt, "add", "extra.txt")
    _git(wt, "commit", "-m", "extra unmerged commit")

    called = {"checked": False}

    def fake_content_status(worktree, base_branch):
        called["checked"] = True
        return {"content_merged": False, "commits_ahead": 1, "reason": "unmerged commit"}

    monkeypatch.setattr("app.workspace.branch_content_status", fake_content_status)
    monkeypatch.setattr(sessions_route.manager, "get", lambda _sid: None)
    monkeypatch.setattr(sessions_route.manager, "_live_children", lambda *_: [])
    remove_mock = AsyncMock()
    monkeypatch.setattr(sessions_route.manager, "remove", remove_mock)

    outcome = await ops._auto_archive_after_merge(
        {"operation_id": "op-drift", "session_id": sid, "worker_name": "w-drift", "scope": isolated_env.scope, "accepted_worker_head": head},
        {"git": {"worker_head": head, "target_branch": "main"}},
    )
    assert called["checked"] is True
    assert outcome["status"] == "FAILED"
    assert "not verified" in outcome["error"]
    remove_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_archive_deferred_resume_finalization_honors_persisted_flag(
    isolated_env, monkeypatch
):
    wt, branch, head = _setup_merge_worktree(isolated_env.repo, isolated_env.tmp_path, "w-def")
    sid = "sess-def-1"
    db.save_session(
        _make_session_row(
            sid, "w-def", isolated_env.scope, worktree_path=str(wt), branch=branch, task_id="V-5"
        )
    )
    target_before = _git(isolated_env.repo, "rev-parse", "main")
    op_id = str(uuid.uuid4())
    req = ops.normalize_request(
        name="w-def",
        scope=isolated_env.scope,
        target="main",
        expected_head=head,
        acceptance_note="Verified all unit tests and diff before merge",
        auto_archive=True,
    )
    ops.accept_operation_snapshot(
        operation_id=op_id,
        request=req,
        accepted={
            "session_id": sid,
            "name": "w-def",
            "scope": isolated_env.scope,
            "base_branch": "main",
            "worker_branch": branch,
            "worker_head": head,
            "task_id": "V-5",
            "needs_switch": False,
            "worktree_path": str(wt),
            "admission": {
                "target": {"branch": "main", "sha": target_before},
                "oracle": {"source": "none", "required": False},
            },
        },
    )
    # Simulate crash post-Git-commit with finalization still PENDING
    ops.checkpoint_merge_commit(op_id, {"stage": "PENDING", "links": []})
    with db._conn() as conn:
        conn.execute(
            "UPDATE merge_operations SET state='PENDING', owner_token='' WHERE operation_id=?",
            (op_id,),
        )
    monkeypatch.setattr(
        "app.routes.sessions.apply_merge_finalization",
        AsyncMock(return_value={"linked_tasks": []}),
    )
    removed: list[tuple[str, bool]] = []

    async def fake_remove(session_id: str, force: bool = False):
        removed.append((session_id, force))
        with db._conn() as conn:
            conn.execute("UPDATE sessions SET status='archived' WHERE id=?", (session_id,))

    monkeypatch.setattr(sessions_route.manager, "get", lambda _sid: None)
    monkeypatch.setattr(sessions_route.manager, "_live_children", lambda *_: [])
    monkeypatch.setattr(sessions_route.manager, "remove", fake_remove)

    await ops._run_operation(op_id)
    rec = ops.get_operation_record(op_id)
    assert rec["state"] == "SUCCEEDED"
    assert rec["result"]["archive"] == {"status": "ARCHIVED"}
    assert removed == [(sid, False)]


# ── Part 3: Cross-scope admin tools & auth matrix ───────────────────────────


@pytest.fixture
def cross_scope_env(tmp_path, monkeypatch):
    db_path = tmp_path / "cross.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setenv("ORCHESTRA_DB_PATH", str(db_path))
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    _configure_synthetic_hub_env(tmp_path, monkeypatch)
    db.init_db()

    orch_scope = tmp_path / "orchestra-root"
    seedon_scope = tmp_path / "projects" / "seedon"
    alpha_a_scope = tmp_path / "projects" / "alpha-one"
    alpha_b_scope = tmp_path / "projects" / "alpha-two"
    for p in (orch_scope, seedon_scope, alpha_a_scope, alpha_b_scope):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mcp_proof, "ORCHESTRA_SCOPE", str(orch_scope))

    cat_file = tmp_path / "projects.yaml"
    cat_root = tmp_path / "catalog-scopes"
    cat_root.mkdir()
    cat_file.write_text(
        "version: 1\n"
        "projects:\n"
        "- tag: orchestra\n"
        "  name: Orchestra\n"
        f"  scope: {orch_scope}\n"
        "  write_namespace: orchestra\n"
        "  namespaces:\n"
        "    orchestra: ''\n"
        "- tag: seedon\n"
        "  name: Seedon\n"
        f"  scope: {seedon_scope}\n"
        "  write_namespace: seedon\n"
        "  namespaces:\n"
        "    seedon: ''\n"
        "- tag: alpha-one\n"
        "  name: Alpha One\n"
        f"  scope: {alpha_a_scope}\n"
        "  write_namespace: alpha-one\n"
        "  namespaces:\n"
        "    alpha-one: ''\n"
        "- tag: alpha-two\n"
        "  name: Alpha Two\n"
        f"  scope: {alpha_b_scope}\n"
        "  write_namespace: alpha-two\n"
        "  namespaces:\n"
        "    alpha-two: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(cat_file))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(cat_root))
    project_catalog.reset_cache()

    # Create actors in DB
    db.save_session(
        _make_session_row(
            "root-id",
            "Orchestra-orchestrator",
            str(orch_scope),
            role="orchestrator",
            is_orchestrator=1,
            parent_id="",
            parent_name="",
        )
    )
    db.save_session(
        _make_session_row(
            "other-orch-id",
            "alpha-orchestrator",
            str(alpha_a_scope),
            role="orchestrator",
            is_orchestrator=1,
            parent_id="",
            parent_name="",
        )
    )
    db.save_session(
        _make_session_row(
            "lookalike-id",
            "Orchestra-orchestrator",
            str(alpha_b_scope),
            role="orchestrator",
            is_orchestrator=1,
            parent_id="",
            parent_name="",
        )
    )
    db.save_session(
        _make_session_row(
            "sub-orch-id",
            "orchestra-cto",
            str(orch_scope),
            role="sub-orchestrator",
            is_orchestrator=1,
            parent_id="root-id",
            parent_name="Orchestra-orchestrator",
        )
    )
    db.save_session(
        _make_session_row(
            "worker-id",
            "orch-worker",
            str(orch_scope),
            role="worker",
            is_orchestrator=0,
            parent_id="root-id",
            parent_name="Orchestra-orchestrator",
        )
    )
    db.save_session(
        _make_session_row(
            "seedon-orch-id",
            "seedon-orchestrator",
            str(seedon_scope),
            role="orchestrator",
            is_orchestrator=1,
        )
    )
    db.save_session(
        _make_session_row(
            "target-w-id",
            "target-w",
            str(seedon_scope),
            role="worker",
            is_orchestrator=0,
            parent_id="seedon-orch-id",
            parent_name="seedon-orchestrator",
        )
    )
    db.add_log("target-w-id", datetime.now(timezone.utc), "text", "hello from seedon worker")

    # Stub loaded worker actions so stop/compact/change-model/delete don't spawn real CLIs
    fake_worker = SimpleNamespace(
        id="target-w-id",
        name="target-w",
        scope=str(seedon_scope),
        loaded=True,
        status=SimpleNamespace(value="idle"),
        backend_type="codex",
        worktree_path="",
        tg_topic=False,
        to_dict=lambda: _make_session_row("target-w-id", "target-w", str(seedon_scope)),
        compact=AsyncMock(return_value={"ok": True, "before_pct": 50, "after_pct": 20}),
        change_model=AsyncMock(
            return_value={"ok": True, "changed": True, "old_model": "hub-gpt-6.2-sol", "model": "hub-gpt-6.2-astra"}
        ),
    )

    real_get_by_name = sessions_route.manager.get_by_name

    def stub_get_by_name(name: str, scope: str):
        if name == "target-w" and scope.rstrip("/") == str(seedon_scope):
            return fake_worker
        return real_get_by_name(name, scope)

    async def stub_ensure_loaded(name: str, scope: str):
        if name == "target-w" and scope.rstrip("/") == str(seedon_scope):
            return fake_worker
        return None

    monkeypatch.setattr(sessions_route.manager, "get_by_name", stub_get_by_name)
    monkeypatch.setattr(sessions_route.manager, "ensure_loaded", stub_ensure_loaded)
    monkeypatch.setattr(sessions_route.manager, "stop_worker", AsyncMock())
    monkeypatch.setattr(sessions_route.manager, "_live_children", lambda *_: [])
    monkeypatch.setattr(sessions_route.manager, "remove", AsyncMock())
    monkeypatch.setattr("app.quota_queue.release_waiting", AsyncMock())

    yield SimpleNamespace(
        orch_scope=str(orch_scope),
        seedon_scope=str(seedon_scope),
        alpha_a_scope=str(alpha_a_scope),
        alpha_b_scope=str(alpha_b_scope),
    )
    project_catalog.reset_cache()


def test_cross_scope_auth_matrix_all_seven_routes_and_slug_resolution(cross_scope_env):
    seedon_full = cross_scope_env.seedon_scope
    root_headers = _mcp_headers("root-id")
    seedon_orch_headers = _mcp_headers("seedon-orch-id")

    denied_actors = [
        ("forged-proof", _mcp_headers("root-id", proof="0" * 64)),
        ("missing-proof", {"X-Orchestra-Session-Id": "root-id"}),
        ("non-root-orch", _mcp_headers("other-orch-id")),
        ("lookalike-wrong-scope", _mcp_headers("lookalike-id")),
        ("sub-orchestrator", _mcp_headers("sub-orch-id")),
        ("worker", _mcp_headers("worker-id")),
    ]

    def call_all_seven(client: TestClient, scope_val: str, headers: dict[str, str]):
        return {
            "list_agents": client.get("/api/sessions", params={"scope": scope_val}, headers=headers),
            "get_worker_info": client.get("/api/sessions/target-w", params={"scope": scope_val}, headers=headers),
            "get_worker_logs": client.get(
                "/api/sessions/target-w/logs", params={"scope": scope_val, "limit": 10}, headers=headers
            ),
            "stop_worker": client.post("/api/sessions/target-w/stop", json={"scope": scope_val}, headers=headers),
            "compact_worker": client.post("/api/sessions/target-w/compact", json={"scope": scope_val}, headers=headers),
            "change_worker_model": client.post(
                "/api/sessions/target-w/change-model",
                json={"scope": scope_val, "model": "hub-gpt-6.2-astra", "via": "mcp"},
                headers=headers,
            ),
            "kill_worker": client.delete(
                "/api/sessions/target-w", params={"scope": scope_val, "force": "false"}, headers=headers
            ),
        }

    client = _client()
    try:
        # 1. All unauthorized actors get strict 403 cross_scope_forbidden on every route (full path & slug)
        for label, headers in denied_actors:
            for scope_input in (seedon_full, "seedon"):
                for route_name, resp in call_all_seven(client, scope_input, headers).items():
                    assert resp.status_code == 403, f"{label} / {route_name} / {scope_input}: {resp.status_code} {resp.text}"
                    assert resp.json().get("code") == "cross_scope_forbidden"

        # Non-root caller with ambiguous slug gets 403 (never leaks candidate project scopes)
        leak_check = client.get("/api/sessions", params={"scope": "alpha"}, headers=_mcp_headers("other-orch-id"))
        assert leak_check.status_code == 403
        assert leak_check.json().get("code") == "cross_scope_forbidden"
        assert "candidates" not in leak_check.json()

        # 2. Same-scope orchestrator accessing its OWN project (path & slug) -> 200
        for scope_input in (seedon_full, "seedon"):
            resp = client.get("/api/sessions/target-w", params={"scope": scope_input}, headers=seedon_orch_headers)
            assert resp.status_code == 200

        # 3. Owner UI (no MCP headers) -> 200
        for route_name, resp in call_all_seven(client, seedon_full, {}).items():
            assert resp.status_code == 200, f"owner / {route_name}: {resp.status_code} {resp.text}"

        # 4. Verified root Orchestra-orchestrator -> 200 across all 7 routes with full path AND slug
        for scope_input in (seedon_full, "seedon"):
            responses = call_all_seven(client, scope_input, root_headers)
            for route_name, resp in responses.items():
                assert resp.status_code == 200, f"root / {route_name} / {scope_input}: {resp.status_code} {resp.text}"
            names = {row["name"] for row in responses["list_agents"].json()}
            assert "target-w" in names
            assert responses["get_worker_info"].json()["name"] == "target-w"
            assert any("hello from seedon worker" in item["content"] for item in responses["get_worker_logs"].json())

        # 5. Verified root Orchestra-orchestrator with ambiguous slug -> 400 with candidates
        amb = client.get("/api/sessions", params={"scope": "alpha"}, headers=root_headers)
        assert amb.status_code == 400
        body = amb.json()
        assert body["code"] == "ambiguous_scope"
        assert set(body["candidates"]) == {cross_scope_env.alpha_a_scope, cross_scope_env.alpha_b_scope}
    finally:
        client.close()


@pytest.mark.asyncio
async def test_mcp_cross_scope_admin_tools_forward_scope(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "SCOPE", "/home/exampleuser/orchestra")
    monkeypatch.setattr(m, "WORKER_NAME", "Orchestra-orchestrator")

    calls: list[tuple[str, str, dict]] = []

    async def fake_api(method: str, path: str, **kwargs):
        calls.append((method, path, kwargs))
        if path == "/api/sessions":
            return []
        if path == "/api/role-icons":
            return {}
        if path == "/api/tm/tasks":
            return {"tasks": []}
        if path.endswith("/logs"):
            return []
        return {"ok": True, "changed": True, "old_model": "a", "model": "b"}

    monkeypatch.setattr(m, "_api", fake_api)

    await m.list_agents(scope="seedon")
    assert any(p == "/api/sessions" and kw.get("params") == {"scope": "seedon"} for _, p, kw in calls)
    assert any(p == "/api/tm/tasks" and kw.get("params") == {"project": "seedon"} for _, p, kw in calls)

    calls.clear()
    await m.get_worker_info("w1", scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1"
    assert calls[-1][2]["params"] == {"scope": "seedon"}

    calls.clear()
    await m.get_worker_logs("w1", limit=15, scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1/logs"
    assert calls[-1][2]["params"] == {"scope": "seedon", "after_id": 0, "limit": 15}

    calls.clear()
    await m.stop_worker("w1", scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1/stop"
    assert calls[-1][2]["json"] == {"scope": "seedon"}

    calls.clear()
    await m.kill_worker("w1", force=False, scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1"
    assert calls[-1][2]["params"] == {"scope": "seedon", "force": "false"}

    calls.clear()
    await m.compact_worker("w1", scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1/compact"
    assert calls[-1][2]["json"] == {"scope": "seedon"}

    calls.clear()
    await m.change_worker_model("w1", model="hubsol", scope="seedon")
    assert calls[-1][1] == "/api/sessions/w1/change-model"
    assert calls[-1][2]["json"]["scope"] == "seedon"
