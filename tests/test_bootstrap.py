import asyncio
import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

from app import bootstrap, db, local_git


@pytest.fixture(autouse=True)
def fresh_database(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_AGENT_UID", raising=False)
    monkeypatch.setenv("DEFAULT_MODEL", "sonnet")
    monkeypatch.delenv("BOOTSTRAP_ORCH_NAME", raising=False)
    db.init_db()


@pytest.mark.asyncio
async def test_bootstrap_creates_one_private_committed_repository(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOTSTRAP_ORCH_NAME", "starter")
    assert db.DB_PATH.parent == tmp_path
    existing = tmp_path / "starter-project-existing"
    existing.mkdir()
    local_git.init_local_git(existing)
    existing_git_config = (existing / ".git" / "config").read_bytes()
    (existing / "notes.md").write_text("My project\n", encoding="utf-8")
    # Inherited Git environment must not redirect writes into this other repo.
    monkeypatch.setenv("GIT_DIR", str(existing / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(existing))
    global_config = tmp_path / "gitconfig"
    global_config.write_text("[init]\n\ttemplateDir = missing\n[commit]\n\tgpgSign = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    original_global_config = global_config.read_bytes()

    await asyncio.gather(bootstrap.ensure_bootstrap(), bootstrap.ensure_bootstrap())
    (session,) = db.get_all_sessions(include_archived=True)
    workspace = Path(session["scope"])
    assert session["name"] == "starter" and session["role"] == "orchestrator"
    assert session["cwd"] == str(workspace)
    assert workspace.parent == tmp_path and workspace != existing
    assert workspace.stat().st_uid == os.geteuid()
    assert not stat.S_IMODE(workspace.stat().st_mode) & 0o077
    head = local_git.run_local_git(workspace, "rev-parse", "HEAD")
    assert local_git.run_local_git(workspace, "ls-tree", "--name-only", "HEAD").splitlines() == [
        ".gitignore", "CLAUDE.md",
    ]
    assert not local_git.run_local_git(workspace, "status", "--porcelain")
    assert (existing / ".git" / "config").read_bytes() == existing_git_config
    assert (existing / "notes.md").read_text() == "My project\n"
    assert global_config.read_bytes() == original_global_config

    await bootstrap.ensure_bootstrap()
    assert db.get_all_sessions(include_archived=True) == [session]
    assert local_git.run_local_git(workspace, "rev-parse", "HEAD") == head
    assert set(tmp_path.glob("starter-project-*")) == {workspace, existing}


@pytest.mark.parametrize("role, status, is_orchestrator", [
    ("orchestrator", "idle", 0), ("orchestrator", "archived", 1), ("worker", "idle", 0),
])
@pytest.mark.asyncio
async def test_existing_database_sessions_skip_even_with_bad_bootstrap_settings(
    tmp_path, monkeypatch, role, status, is_orchestrator,
):
    with sqlite3.connect(db.DB_PATH) as connection:
        connection.execute(
            "INSERT INTO sessions(id, name, scope, cwd, model, status, role, is_orchestrator, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("existing", "existing", str(tmp_path), str(tmp_path), "sonnet", status, role,
             is_orchestrator, "2026-01-01"),
        )
    db.kv_set("user-preference", "keep me")
    old_sessions = db.get_all_sessions(include_archived=True)
    monkeypatch.setenv("DEFAULT_MODEL", "invalid-test-model")
    monkeypatch.setenv("ORCHESTRA_AGENT_UID", "invalid-test-user")
    await bootstrap.ensure_bootstrap()
    assert db.get_all_sessions(include_archived=True) == old_sessions
    assert db.kv_get("user-preference") == "keep me"
    assert not list(tmp_path.glob("starter-project-*"))


@pytest.mark.parametrize("git_operation", ["init", "commit"])
@pytest.mark.asyncio
async def test_failed_git_leaves_no_session_and_next_start_retries(tmp_path, monkeypatch, git_operation):
    run = subprocess.run

    def fail_command(args, *other, **kwargs):
        if args[:2] == ["git", "-c"] and args[3] == git_operation:
            raise subprocess.CalledProcessError(1, args, stderr="simulated Git error")
        return run(args, *other, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(local_git.subprocess, "run", fail_command)
        with pytest.raises(RuntimeError, match=rf"git {git_operation} failed .*simulated Git error"):
            await bootstrap.ensure_bootstrap()
    assert not db.get_all_sessions()
    assert not list(tmp_path.glob("starter-project-*"))
    await bootstrap.ensure_bootstrap()
    assert len(db.get_all_sessions()) == 1
    assert len(list(tmp_path.glob("starter-project-*"))) == 1


@pytest.mark.asyncio
async def test_session_write_failure_rolls_back_project(tmp_path):
    with sqlite3.connect(db.DB_PATH) as connection:
        connection.execute("CREATE TRIGGER stop_bootstrap BEFORE INSERT ON sessions "
                           "BEGIN SELECT RAISE(ABORT, 'unable to save session'); END")
    with pytest.raises(RuntimeError, match="unable to save session"):
        await bootstrap.ensure_bootstrap()
    assert not db.get_all_sessions()
    assert not list(tmp_path.glob("starter-project-*"))
    with sqlite3.connect(db.DB_PATH) as connection:
        connection.execute("DROP TRIGGER stop_bootstrap")
    await bootstrap.ensure_bootstrap()
    assert len(db.get_all_sessions()) == 1


@pytest.mark.asyncio
async def test_agent_running_as_another_user_fails_without_widening_access(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_AGENT_UID", str(os.geteuid() + 1))
    with pytest.raises(RuntimeError, match="run as the same user"):
        await bootstrap.ensure_bootstrap()
    assert not db.get_all_sessions()
    assert not list(tmp_path.glob("starter-project-*"))
