"""Cold archive must use the spawned checkout's Git ownership."""

import os
import subprocess
from pathlib import Path

import pytest

from app import db, task_runtime, workspace
from app.manager import SessionManager
from app.routes import sessions


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def repository(path):
    path.mkdir()
    git(path, "init", "--template=", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "tracked").write_text(path.name)
    git(path, "add", "tracked")
    git(path, "commit", "-m", "Initial fixture")
    return path


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("ORCHESTRA_TASK_REPOSITORY", str(tmp_path / "tasks"))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("app.hub_workspace.STATE_DIR", tmp_path / "hub-records")
    monkeypatch.setattr("app.backend_codex._CODEX_HOME_ROOT", tmp_path / "codex-homes")
    enclosing = repository(tmp_path / "enclosing")
    monkeypatch.setattr(workspace, "WORKTREE_ROOT", enclosing / "trees")
    db.init_db()
    with task_runtime.task_runtime_mode(task_runtime.production_runtime()):
        yield tmp_path, enclosing


async def spawn_cold(monkeypatch, repo, scope):
    spawner = SessionManager()
    worker = await spawner.create_session(
        name="worker", scope=str(scope), cwd=str(repo), model="gpt-6-luna",
        use_worktree=True, repo_path=str(repo), base_branch="main",
    )
    row = db.get_session(worker.id)
    assert row["scope"] == str(scope)
    assert row["worktree_path"] == worker.worktree_path
    cold = SessionManager()
    monkeypatch.setattr(sessions, "manager", cold)
    assert not cold.sessions
    detached = cold.get_by_name(worker.name, str(scope))
    assert detached is not worker and detached.id == worker.id and not detached.loaded
    return worker, Path(worker.worktree_path)


def deregister(repo, wt):
    residue = wt / "remaining"
    residue.write_text("worker data")
    assert str(wt) in git(repo, "worktree", "list", "--porcelain")
    (wt / ".git").unlink()
    git(repo, "worktree", "prune", "--expire", "now")
    assert str(wt) not in git(repo, "worktree", "list", "--porcelain")
    assert not (wt / ".git").exists() and residue.is_file()
    return residue


def record_git(monkeypatch):
    calls = []
    popen = subprocess.Popen

    def observe(args, *pos, **kwargs):
        if isinstance(args, (list, tuple)) and Path(args[0]).name == "git":
            directory = args[args.index("-C") + 1] if "-C" in args else kwargs.get("cwd")
            calls.append(Path(directory or Path.cwd()))
        return popen(args, *pos, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    return calls


def copy_branch(repo, scope, branch):
    ref = f"refs/heads/{branch}"
    git(scope, "fetch", "--no-tags", str(repo), f"{ref}:{ref}")
    assert git(scope, "rev-parse", ref) == git(repo, "rev-parse", ref)


def check_conflict(response, worker, retained):
    assert getattr(response, "status_code", None) == 409, response
    assert retained.is_file()
    assert db.get_session(worker.id)["status"] == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_kind", ["non-git", "repo-child", "separate-repo", "colliding-repo"])
async def test_cold_force_archives_deregistered_spawn(sandbox, monkeypatch, scope_kind):
    root, enclosing = sandbox
    repo = repository(root / "source-repo")
    if scope_kind == "repo-child":
        scope = repo / "subdirectory"
        scope.mkdir()
    elif scope_kind == "non-git":
        scope = root / "routing"
        scope.mkdir()
    else:
        scope = repository(root / ("source_repo" if scope_kind == "colliding-repo" else "routing"))
    worker, wt = await spawn_cold(monkeypatch, repo, scope)
    branch_ref = f"refs/heads/{worker.branch}"
    if scope_kind == "colliding-repo":
        assert workspace._slugify(str(scope)) == workspace._slugify(str(repo))
        copy_branch(repo, scope, worker.branch)
    residue = deregister(repo, wt)
    owner_head = git(repo, "rev-parse", branch_ref)
    enclosing_head = git(enclosing, "rev-parse", "HEAD")

    with monkeypatch.context() as observe:
        calls = record_git(observe)
        result = await sessions.session_wip(worker.name, str(scope))
        assert ".git" in result["error"]
        readiness = result["readiness"]
        assert result["worker_head"] is readiness["worker_head"] is readiness["target_head"] is None
        assert readiness["worker_dirty"] is readiness["target_dirty"] is None
        assert "RECHECK_WIP" in readiness["recovery_codes"]
        check_conflict(await sessions.delete_session(worker.name, str(scope)), worker, residue)
        assert not calls

        response = await sessions.delete_session(worker.name, str(scope), force=True)
        assert response == {"ok": True}, getattr(response, "body", response)
        assert repo in calls
        assert set(calls) <= {repo, root / "tasks"}

    assert not wt.exists()
    assert db.get_session(worker.id)["status"] == "archived"
    assert git(repo, "rev-parse", branch_ref) == owner_head
    assert git(enclosing, "rev-parse", "HEAD") == enclosing_head
    if scope_kind in {"separate-repo", "colliding-repo"}:
        assert (scope / "tracked").read_text() == scope.name


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_owner", ["spawn", "foreign"])
async def test_cold_archive_checks_linked_marker_identity(sandbox, monkeypatch, marker_owner):
    root, _ = sandbox
    repo = repository(root / "source-repo")
    scope = repository(root / "source_repo")
    worker, wt = await spawn_cold(monkeypatch, repo, scope)
    assert workspace._slugify(str(scope)) == workspace._slugify(str(repo))
    if marker_owner == "foreign":
        git(repo, "worktree", "remove", str(wt), "--force")
        git(scope, "worktree", "add", "-b", worker.branch, str(wt))
        assert git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir") == str(scope / ".git")

    response = await sessions.delete_session(worker.name, str(scope), force=True)
    if marker_owner == "foreign":
        check_conflict(response, worker, wt / "tracked")
        assert str(wt) in git(scope, "worktree", "list", "--porcelain")
        assert (wt / "tracked").read_text() == scope.name
    else:
        assert response == {"ok": True}, getattr(response, "body", response)
        assert not wt.exists()
        assert str(wt) not in git(repo, "worktree", "list", "--porcelain")
        assert db.get_session(worker.id)["status"] == "archived"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["repository", "common-dir"])
async def test_cold_force_refuses_inconsistent_spawn_owner(sandbox, monkeypatch, changed):
    root, _ = sandbox
    repo = repository(root / "source-repo")
    scope = repository(root / "source_repo")
    worker, wt = await spawn_cold(monkeypatch, repo, scope)
    assert workspace._slugify(str(scope)) == workspace._slugify(str(repo))
    copy_branch(repo, scope, worker.branch)
    residue = deregister(repo, wt)
    row = db.get_session(worker.id)
    # The base schema has neither field. With that schema the same collision
    # exercises removal with no recorded spawn ownership at all.
    if "spawn_repo_path" in row:
        assert row["spawn_repo_path"] == str(repo)
        assert row["spawn_git_common_dir"] == str(repo / ".git")
        with db._conn() as connection:
            if changed == "repository":
                connection.execute(
                    "UPDATE sessions SET spawn_repo_path=? WHERE id=?", (str(scope), worker.id),
                )
            else:
                connection.execute(
                    "UPDATE sessions SET spawn_git_common_dir=? WHERE id=?",
                    (str(scope / ".git"), worker.id),
                )

    response = await sessions.delete_session(worker.name, str(scope), force=True)
    check_conflict(response, worker, residue)
    assert residue.read_text() == "worker data"
    assert (scope / "tracked").read_text() == scope.name


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["worktree", "branch", "session"])
async def test_cold_force_keeps_residue_on_owner_conflict(sandbox, monkeypatch, conflict):
    root, _ = sandbox
    repo = repository(root / "source-repo")
    scope = root / "routing"
    scope.mkdir()
    worker, wt = await spawn_cold(monkeypatch, repo, scope)
    if conflict == "worktree":
        (wt / ".git").unlink()
        assert str(wt) in git(repo, "worktree", "list", "--porcelain")
        residue = wt / "tracked"
    else:
        residue = deregister(repo, wt)
        if conflict == "branch":
            git(repo, "worktree", "add", str(root / "replacement"), worker.branch)
        else:
            await SessionManager().create_session(
                name="other", scope=str(scope), cwd=str(wt), model="gpt-6-luna",
            )

    response = await sessions.delete_session(worker.name, str(scope), force=True)
    check_conflict(response, worker, residue)
    if conflict == "branch":
        assert (root / "replacement" / "tracked").is_file()
