"""Close and inspect synthetic workers nested inside an unrelated Git checkout."""

import os
import subprocess
import uuid

import pytest

from app import db, initial_deliveries, task_runtime, workspace
from app.manager import SessionManager
from app.routes import sessions
from app.session import AgentSession
from app.session_state import TargetUnavailable


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def repository(path):
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "tracked").write_text(path.name)
    (path / ".gitignore").write_text("__pycache__/\n")
    git(path, "add", ".")
    git(path, "commit", "-m", path.name)
    return path


@pytest.fixture
def worker(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("ORCHESTRA_TASK_REPOSITORY", str(tmp_path / "tasks"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("app.hub_workspace.STATE_DIR", tmp_path / "hub-records")
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "homes")
    monkeypatch.setattr(sessions, "manager", SessionManager())
    db.init_db()
    parent = repository(tmp_path / "parent")
    repo = repository(tmp_path / ("r" * 85 + "source"))
    monkeypatch.setattr(workspace, "WORKTREE_ROOT", parent / "trees")
    wt = workspace.WORKTREE_ROOT / workspace._slugify(str(repo)) / "worker"
    git(repo, "worktree", "add", "-b", "task-1/worker", str(wt))
    session = AgentSession(
        id="worker-id", name="worker", scope=str(repo), cwd=str(wt), worktree_path=str(wt),
        branch="task-1/worker", base_branch="main", model="gpt-6-luna", backend_type="codex",
    )
    db.save_session(session._to_db_dict())
    with task_runtime.task_runtime_mode(task_runtime.production_runtime()):
        yield repo, wt, parent


def leave_residue(repo, wt):
    # Reproduce the state after Git has already dropped the registration.
    git(repo, "worktree", "remove", str(wt))
    wt.mkdir(parents=True)
    (wt / "remaining").write_text("keep until authorized")


async def resume(scope):
    delivery_id = str(uuid.uuid4())
    initial_deliveries.record_spawn_intent("worker-id", delivery_id, "task")
    return await sessions.spawn_resume("worker", sessions.SpawnResumeRequest(
        scope=str(scope), delivery_id=delivery_id, task="task",
    ))


@pytest.mark.asyncio
async def test_partial_never_reads_parent_then_force_retries(worker, monkeypatch):
    repo, wt, parent = worker
    leave_residue(repo, wt)
    head = git(parent, "rev-parse", "HEAD")
    with monkeypatch.context() as guard:
        def unexpected_git(*args, **kwargs):
            pytest.fail("partial worker must be rejected before starting a subprocess")

        guard.setattr(subprocess, "Popen", unexpected_git)
        result = await sessions.session_wip("worker", str(repo))
        assert ".git" in result["error"] and head not in str(result)
        assert result["worker_head"] is result["readiness"]["worker_head"] is None
        assert result["readiness"]["target_head"] is result["readiness"]["worker_dirty"] is None
        assert "RECHECK_WIP" in result["readiness"]["recovery_codes"]
        info = await resume(repo)
        assert info["repo_path"] == info["git_common_dir"] == ""
        with pytest.raises(TargetUnavailable, match="worktree_missing"):
            await sessions.manager._load_from_db(db.get_session("worker-id"))
        refused = await sessions.delete_session("worker", str(repo))
        assert refused.status_code == 409 and b".git" in refused.body
    assert (wt / "remaining").is_file() and db.get_session("worker-id")["status"] == "idle"
    assert await sessions.delete_session("worker", str(repo), force=True) == {"ok": True}
    assert not wt.exists() and db.get_session("worker-id")["status"] == "archived"
    assert git(parent, "rev-parse", "HEAD") == head and (parent / "tracked").read_text() == "parent"


@pytest.mark.asyncio
async def test_empty_spawn_path_does_not_probe_server_checkout(worker, monkeypatch):
    repo, _, parent = worker
    db.save_session({**db.get_session("worker-id"), "worktree_path": None})
    monkeypatch.chdir(parent)
    info = await resume(repo)
    assert info["repo_path"] == info["git_common_dir"] == ""


@pytest.mark.asyncio
async def test_dirty_and_wip_use_worker_despite_inherited_git_env(worker, monkeypatch):
    repo, wt, parent = worker
    (wt / "unique").write_text("worker data")
    head = git(wt, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(parent / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(parent))
    monkeypatch.setenv("GIT_INDEX_FILE", str(parent / ".git/index"))
    result = await sessions.session_wip("worker", str(repo))
    assert result["worker_head"] == head and result["readiness"]["worker_dirty"]
    assert (await resume(repo))["repo_path"] == str(repo)
    refused = await sessions.delete_session("worker", str(repo))
    assert refused.status_code == 400 and b"unique" in refused.body
    assert (wt / "unique").is_file() and db.get_session("worker-id")["status"] == "idle"


@pytest.mark.asyncio
async def test_nonforce_rejects_incomplete_status(worker):
    if os.geteuid() == 0:
        pytest.skip("root can read through directory permission bits")
    repo, wt, _ = worker
    hidden = wt / "locked" / "nested"
    hidden.mkdir(parents=True)
    (hidden / "unique").write_text("worker data")
    hidden.parent.chmod(0o644)
    try:
        refused = await sessions.delete_session("worker", str(repo))
        assert refused.status_code == 400
        assert db.get_session("worker-id")["status"] == "idle"
    finally:
        hidden.parent.chmod(0o755)
    assert (hidden / "unique").read_text() == "worker data"


@pytest.mark.asyncio
async def test_cold_cross_repo_close_uses_registration(worker):
    repo, wt, parent = worker
    with db._conn() as connection:
        connection.execute("UPDATE sessions SET scope=? WHERE id='worker-id'", (str(parent),))
    cache = wt / "__pycache__"
    cache.mkdir()
    (cache / "ignored").touch()
    cache.chmod(0o644)
    assert await sessions.delete_session("worker", str(parent)) == {"ok": True}
    assert db.get_session("worker-id")["status"] == "archived"
    assert not wt.exists() and str(wt) not in git(repo, "worktree", "list", "--porcelain")


@pytest.mark.asyncio
async def test_unknown_cross_repo_residue_refused_until_owner_known(worker, tmp_path):
    repo, wt, _ = worker
    leave_residue(repo, wt)
    scope = str(repository(tmp_path / ("r" * 85 + "other")))
    assert workspace._slugify(str(repo)) == workspace._slugify(scope)
    with db._conn() as connection:
        connection.execute("UPDATE sessions SET scope=? WHERE id='worker-id'", (scope,))
    refused = await sessions.delete_session("worker", scope, force=True)
    assert refused.status_code == 409 and (wt / "remaining").is_file()
    assert db.get_session("worker-id")["status"] == "idle"
    live = sessions.manager.get_by_name("worker", scope)
    live._spawn_repo_path = str(repo)
    sessions.manager.sessions[live.id] = live
    assert await sessions.delete_session("worker", scope, force=True) == {"ok": True}
    assert not wt.exists() and db.get_session(live.id)["status"] == "archived"


@pytest.mark.asyncio
async def test_residue_refused_when_retained_branch_reused(worker, tmp_path):
    repo, wt, _ = worker
    leave_residue(repo, wt)
    replacement = tmp_path / "replacement"
    git(repo, "worktree", "add", str(replacement), "task-1/worker")
    refused = await sessions.delete_session("worker", str(repo), force=True)
    assert refused.status_code == 409 and (wt / "remaining").is_file()
    assert (replacement / "tracked").exists()
    assert db.get_session("worker-id")["status"] == "idle"


@pytest.mark.asyncio
async def test_locked_worktree_cleanup_conflict_keeps_row_for_retry(worker):
    repo, wt, _ = worker
    git(repo, "worktree", "lock", str(wt))
    refused = await sessions.delete_session("worker", str(repo), force=True)
    assert refused.status_code == 409 and wt.is_dir()
    assert db.get_session("worker-id")["status"] == "idle"
    git(repo, "worktree", "unlock", str(wt))
    assert await sessions.delete_session("worker", str(repo), force=True) == {"ok": True}
    assert not wt.exists() and db.get_session("worker-id")["status"] == "archived"


@pytest.mark.asyncio
async def test_claim_during_disconnect_blocks_removal(worker, monkeypatch):
    repo, wt, parent = worker
    live = sessions.manager.get_by_name("worker", str(repo))
    live.loaded = True
    sessions.manager.sessions[live.id] = live

    async def disconnect():
        other = AgentSession(id="other", name="other", scope=str(parent), cwd=str(wt))
        db.save_session(other._to_db_dict())

    monkeypatch.setattr(live, "_disconnect_backend", disconnect)
    refused = await sessions.delete_session("worker", str(repo), force=True)
    assert refused.status_code == 409 and (wt / "tracked").is_file()
    assert db.get_session(live.id)["status"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["durable", "live", "owner", "orchestrator", "branch", "repo"])
async def test_force_refuses_conflicting_ownership(worker, tmp_path, conflict):
    repo, wt, parent = worker
    live = sessions.manager.get_by_name("worker", str(repo))
    sessions.manager.sessions[live.id] = live
    if conflict in {"durable", "live"}:
        alias = tmp_path / "alias"
        alias.symlink_to(wt, target_is_directory=True)
        other = AgentSession(id="other", name="other", scope=str(parent), cwd=str(alias / "child"))
        if conflict == "durable":
            other.worktree_path = str(alias)
            db.save_session(other._to_db_dict())
        else:
            sessions.manager.sessions[other.id] = other
    elif conflict == "owner":
        db.save_session({**db.get_session(live.id), "worktree_path": str(parent)})
    elif conflict == "orchestrator":
        live.is_orchestrator = True
    elif conflict == "branch":
        git(wt, "switch", "-c", "other")
    else:
        live._spawn_repo_path = str(parent)
    refused = await sessions.delete_session("worker", str(repo), force=True)
    assert refused.status_code == 409
    assert db.get_session(live.id)["status"] == "idle" and sessions.manager.get(live.id) is live
    assert (wt / "tracked").is_file() and (parent / "tracked").is_file()
