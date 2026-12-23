"""Exercise archive and WIP for a cold, unmerged legacy task checkout."""

import json
import os
import py_compile
import shutil
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio


WORKER = "writer"
PARENT = "coordinator"
TASK = "Update the sample module.\nKeep its interface intact."


def git(repo, *args, env=None):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def session_row(sid, name, scope, created_at, **fields):
    return {
        "id": sid,
        "name": name,
        "scope": str(scope),
        "cwd": str(scope),
        "model": "gpt-6.3-astra",
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": None,
        "branch": None,
        "created_at": created_at,
        "finished_at": None,
        "color": "",
        **fields,
    }


@contextmanager
def read_cache(cache):
    """Inspect bytes without leaving the fixture's directory traversable."""
    mode = stat.S_IMODE(cache.stat().st_mode)
    cache.chmod(mode | stat.S_IXUSR)
    try:
        yield mode
    finally:
        cache.chmod(mode)


def file_snapshot(root, *, cache=None, exclude=()):
    def scan(path):
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            if path == cache:
                with read_cache(cache):
                    return mode, children(path)
            return mode, children(path)
        return mode, path.read_bytes()

    def children(path):
        return {entry.name: scan(entry) for entry in path.iterdir()
                if entry not in exclude}

    return scan(root)


@dataclass
class LegacyCheckout:
    scope: Path
    repo: Path
    path: Path
    cache: Path
    branch: str
    head: str
    base: str
    sid: str
    parent_id: str
    task_id: int
    delivery_id: str

    async def close(self, *, force):
        from app.routes.sessions import delete_session

        return await delete_session(WORKER, str(self.scope), force=force)

    def drop_cache(self):
        self.cache.chmod(0o755)
        (self.cache / "module.pyc").unlink()
        self.cache.rmdir()
        self.cache.parent.rmdir()

    def refs(self, repo):
        return (
            git(repo, "show-ref"),
            git(repo, "worktree", "list", "--porcelain"),
            git(repo, "reflog", "show", "--format=%gD %H %gs", self.branch),
            file_snapshot(repo, exclude=(repo / ".git",)),
        )

    def snapshot(self, *repos):
        from app import db, tm

        with db._conn() as connection:
            rows = tuple(connection.iterdump())
        return (rows, tm.active_runtime().store.head,
                file_snapshot(self.path, cache=self.cache),
                tuple(self.refs(repo) for repo in repos))


@pytest_asyncio.fixture
async def legacy_checkout(tmp_path, monkeypatch):
    from app import db, hub_workspace, initial_deliveries, mcp_stdio, task_runtime, tm, workspace
    from app.events import MessageProvenance
    from app.manager import SessionManager
    from app.routes import sessions

    assert tmp_path.is_relative_to(Path("/tmp"))
    assert not tmp_path.is_relative_to(Path(__file__).resolve().parents[1])
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sessions.db")
    monkeypatch.setattr(workspace, "WORKTREE_ROOT", tmp_path / "worktrees")
    monkeypatch.setattr(hub_workspace, "STATE_DIR", tmp_path / "hub-state")
    monkeypatch.setenv("ORCHESTRA_TASK_REPOSITORY", str(tmp_path / "tasks"))
    monkeypatch.setenv("ORCHESTRA_TASK_PREFIX", "V")
    local_manager = SessionManager()
    monkeypatch.setattr(sessions, "manager", local_manager)
    # Seed a historical receipt without starting its live dispatch runner.
    scheduled = []
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", scheduled.append)
    db.init_db()

    scope = tmp_path / "portfolio"
    repo = scope / "sample-repo"
    repo.mkdir(parents=True)
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Fixture Author")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg/module.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add sample module")
    base = git(repo, "rev-parse", "HEAD")

    with task_runtime.task_runtime_mode(task_runtime.production_runtime()):
        with db._conn() as connection:
            tm.ensure_project(connection, "portfolio", scope=str(scope))
        sid, parent_id, delivery_id = (str(uuid4()) for _ in range(3))
        task = tm.create_task_for_scope(str(scope), TASK, request_key=f"spawn:{delivery_id}")
        created_at = datetime.now(timezone.utc).isoformat()
        checkout = workspace.create_worktree(str(repo), WORKER, task["par"], base_branch="main")
        path, branch = Path(checkout.path), checkout.branch
        db.save_session(session_row(
            parent_id, PARENT, scope, created_at, is_orchestrator=True, role="orchestrator",
        ))
        db.save_session(session_row(
            sid, WORKER, scope, created_at, cwd=str(path), worktree_path=str(path),
            branch=branch, base_branch="main", task_id=task["par"], is_orchestrator=False,
            parent_name=PARENT, parent_id=parent_id, spawn_repo_path="", spawn_git_common_dir="",
        ))
        tm.bind_task_to_session(str(scope), sid, task["par"], current_branch=branch)
        initial_deliveries.record_spawn_intent(sid, delivery_id, TASK)
        note = mcp_stdio._cross_repo_note(str(scope), {
            "worktree_path": str(path), "branch": branch,
            "repo_path": str(repo), "git_common_dir": str(repo / ".git"),
        })
        assert note and str(repo) in note
        message = f"{TASK}\n\n{note}"
        provenance = MessageProvenance(
            origin="agent", senders=(PARENT,), subtype="initial_delivery", ref=delivery_id,
        )
        _, accepted = await initial_deliveries.accept_initial_delivery(
            delivery_id=delivery_id, session_id=sid, worker_name=WORKER,
            scope=str(scope), sender=PARENT, message=message, provenance=provenance,
        )
        assert accepted == 202 and scheduled == [delivery_id]
        prepared = initial_deliveries.prepare_initial_delivery(delivery_id)
        assert prepared["history_user_message"] == message and prepared["user_log_id"]
        initial_deliveries.mark_initial_delivery_dispatching(delivery_id)
        submitted = initial_deliveries.mark_initial_delivery_submitted(delivery_id)
        assert submitted["delivery_state"] == "SUBMITTED"

        module = path / "pkg/module.py"
        module.write_text("VALUE = 2\n", encoding="utf-8")
        git(path, "add", "pkg/module.py")
        git(path, "commit", "-m", "Update sample module")
        head = git(path, "rev-parse", "HEAD")
        assert git(repo, "rev-list", f"main..{branch}") == head
        assert str(path) in git(repo, "worktree", "list", "--porcelain")
        bytecode = Path(py_compile.compile(str(module), str(tmp_path / "module.pyc"), doraise=True))
        git(repo, "worktree", "remove", str(path))
        assert str(path) not in git(repo, "worktree", "list", "--porcelain")
        assert not os.path.lexists(path / ".git")

        # Reproduce the filesystem left after a partial removal independently of Git version and UID.
        cache = path / "pkg/__pycache__"
        cache.mkdir(parents=True)
        shutil.copyfile(bytecode, cache / "module.pyc").chmod(0o644)
        cache.chmod(0o644)
        assert not (scope / ".git").exists() and repo.parent == scope
        assert not local_manager.sessions and not local_manager.get_by_name(WORKER, str(scope)).loaded
        with db._conn() as connection:
            assert connection.execute("SELECT COUNT(*) FROM merge_operations").fetchone()[0] == 0
        try:
            yield LegacyCheckout(scope, repo, path, cache, branch, head, base,
                                 sid, parent_id, task["id"], delivery_id)
        finally:
            if cache.is_dir():
                cache.chmod(0o755)


@pytest.mark.asyncio
@pytest.mark.parametrize("residue", ["cache", "cache_and_tracked_file", "empty"])
async def test_force_archives_cold_worker_and_preserves_unmerged_branch(
    legacy_checkout, monkeypatch, residue,
):
    from app import db, initial_deliveries, mcp_stdio, tm
    from app.routes.sessions import session_wip

    case = legacy_checkout
    if residue == "cache_and_tracked_file":
        (case.path / "pkg/module.py").write_text("VALUE = 2\n", encoding="utf-8")
    elif residue == "empty":
        case.drop_cache()
    refs_before = case.refs(case.repo)
    parent_before = db.get_session(case.parent_id)
    receipt_before = initial_deliveries.get_initial_delivery(case.delivery_id, str(case.scope))
    wip = await session_wip(WORKER, str(case.scope))
    assert wip["worker_head"] is None and wip["readiness"]["worker_head"] is None
    assert "RECHECK_WIP" in wip["readiness"]["recovery_codes"]

    async def route_wip(method, path, *, params):
        assert method == "GET" and path == f"/api/sessions/{WORKER}/wip"
        return await session_wip(WORKER, **params)

    monkeypatch.setattr(mcp_stdio, "SCOPE", str(case.scope))
    monkeypatch.setattr(mcp_stdio, "_api", route_wip)
    assert "RECHECK_WIP" in await mcp_stdio.worker_wip(WORKER)

    result = await case.close(force=True)
    assert result == {"ok": True}, getattr(result, "body", result)
    assert not case.path.exists()
    assert db.get_session(case.sid)["status"] == "archived"
    assert db.get_session(case.parent_id) == parent_before
    assert initial_deliveries.get_initial_delivery(case.delivery_id, str(case.scope)) == receipt_before
    with db._conn() as connection:
        task = tm.get_task_by_id(connection, case.task_id)
        assert task["status"] == "new" and task["worker_session_id"] is None
        assert connection.execute("SELECT COUNT(*) FROM merge_operations").fetchone()[0] == 0
    assert case.refs(case.repo) == refs_before
    assert git(case.repo, "rev-list", f"{case.base}..{case.branch}") == case.head
    assert git(case.repo, "show", f"{case.branch}:pkg/module.py") == "VALUE = 2"


@pytest.mark.asyncio
async def test_nonforce_leaves_legacy_worker_alone(legacy_checkout):
    case = legacy_checkout
    before = case.snapshot(case.repo)
    result = await case.close(force=False)
    assert result.status_code == 409, result.body
    assert case.snapshot(case.repo) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [
    "nested_git", "foreign_only", "foreign_alongside_cache", "modified_tracked_file",
    "cache_unignored_at_worker_tip", "modified_tracked_bytecode", "forged_bytecode",
    "other_owner", "branch_checked_out_elsewhere", "wrong_repo", "ambiguous_repo",
    "altered_intent", "altered_delivery_log", "reused_branch",
])
async def test_force_refuses_unproven_residue(legacy_checkout, tmp_path, conflict):
    from app import db, initial_deliveries, workspace

    case = legacy_checkout
    repos = [case.repo]
    if conflict == "nested_git":
        nested = case.path / "nested"
        nested.mkdir()
        git(nested, "init", "--initial-branch=main")
        (nested / "private.txt").write_text("Preserve this repository.\n", encoding="utf-8")
    elif conflict in {"foreign_only", "foreign_alongside_cache"}:
        if conflict == "foreign_only":
            case.drop_cache()
        (case.path / "draft.txt").write_text("Preserve this draft.\n", encoding="utf-8")
    elif conflict == "modified_tracked_file":
        (case.path / "pkg/module.py").write_text("VALUE = 3\n", encoding="utf-8")
    elif conflict in {"cache_unignored_at_worker_tip", "modified_tracked_bytecode"}:
        linked = tmp_path / "retained-checkout"
        git(case.repo, "worktree", "add", str(linked), case.branch)
        relative = "pkg/__pycache__/module.pyc"
        assert git(case.repo, "check-ignore", "--no-index", relative) == relative
        if conflict == "cache_unignored_at_worker_tip":
            (linked / ".gitignore").write_text("# Retain bytecode in this branch.\n", encoding="utf-8")
            git(linked, "add", ".gitignore")
        else:
            tracked = linked / relative
            tracked.parent.mkdir()
            with read_cache(case.cache):
                tracked.write_bytes((case.path / relative).read_bytes() + b"tracked revision")
            git(linked, "add", "--force", relative)
        git(linked, "commit", "-m", "Change bytecode policy on the task branch")
        git(case.repo, "worktree", "remove", str(linked))
    elif conflict == "forged_bytecode":
        with read_cache(case.cache):
            (case.cache / "module.pyc").write_bytes(
                b"AB\r\n" + bytes(12) + b"not a python cache; keep this data",
            )
    elif conflict == "other_owner":
        db.save_session(session_row(
            str(uuid4()), "observer", case.scope, datetime.now(timezone.utc).isoformat(),
            cwd=str(case.path / "pkg"), is_orchestrator=False,
        ))
    elif conflict == "branch_checked_out_elsewhere":
        other = tmp_path / "other-checkout"
        git(case.repo, "worktree", "add", str(other), case.branch)
        repos.append(other)
    elif conflict in {"wrong_repo", "ambiguous_repo"}:
        collision = case.repo.with_name("sample_repo")
        assert workspace._slugify(str(case.repo)) == workspace._slugify(str(collision))
        shutil.copytree(case.repo, collision)
        with workspace.repo_mutation_lock(collision):
            pass
        assert case.refs(case.repo)[0] == case.refs(collision)[0]
        if conflict == "wrong_repo":
            original = tmp_path / "original"
            case.repo.rename(original)
            repos = [original]
            assert list(case.scope.iterdir()) == [collision]
        repos.append(collision)
    elif conflict == "altered_intent":
        initial_deliveries.record_spawn_intent(case.sid, case.delivery_id, "Different assignment")
    elif conflict == "altered_delivery_log":
        with db._conn() as connection:
            connection.execute(
                "UPDATE logs SET content=? WHERE id=(SELECT user_log_id FROM initial_deliveries "
                "WHERE delivery_id=?)", ("Different assignment", case.delivery_id),
            )
    elif conflict == "reused_branch":
        git(case.repo, "branch", "-D", case.branch)
        later = datetime.now(timezone.utc) + timedelta(days=1)
        git(case.repo, "update-ref", f"refs/heads/{case.branch}", case.head, "",
            env={**os.environ, "GIT_COMMITTER_DATE": later.isoformat()})
        assert git(case.repo, "rev-parse", case.branch) == case.head

    before = case.snapshot(*repos)
    cache_mode = stat.S_IMODE(case.cache.stat().st_mode) if case.cache.exists() else None
    result = await case.close(force=True)
    assert result.status_code == 409, result.body
    assert json.loads(result.body)["error"]
    if cache_mode is not None:
        assert stat.S_IMODE(case.cache.stat().st_mode) == cache_mode
    assert case.snapshot(*repos) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["after-inspection-add", "after-inspection-edit"])
async def test_force_preserves_residue_changed_after_inspection(legacy_checkout, monkeypatch, mutation):
    from app import worktree_owner

    case = legacy_checkout
    tracked = case.path / "pkg/module.py"
    tracked.write_bytes(b"VALUE = 2\n")
    initial_inode = tracked.stat()
    database, task_head, (root_mode, expected_files), repo_state = case.snapshot(case.repo)
    if mutation == "after-inspection-add":
        late_file = case.path / "late.txt"
        late_bytes = b"A late edit must survive.\n"
        expected_files[late_file.name] = (0o644, late_bytes)
    else:
        late_file = tracked
        late_bytes = b"VALUE = 3\n"
        _, package_files = expected_files["pkg"]
        package_files[tracked.name] = (stat.S_IMODE(initial_inode.st_mode), late_bytes)

    inspect = getattr(worktree_owner, "verify_spawn_residue", None)
    injected = []

    def inspect_then_mutate(*args, **kwargs):
        assert inspect is not None
        inspect(*args, **kwargs)
        late_file.write_bytes(late_bytes)
        if late_file == tracked:
            assert os.path.samestat(initial_inode, tracked.stat())
        else:
            late_file.chmod(0o644)
        injected.append(late_file)

    monkeypatch.setattr(worktree_owner, "verify_spawn_residue", inspect_then_mutate, raising=False)
    result = await case.close(force=True)
    assert injected == [late_file], getattr(result, "body", result)
    assert result.status_code == 409, result.body
    assert tracked.read_bytes() == (late_bytes if late_file == tracked else b"VALUE = 2\n")
    assert late_file.read_bytes() == late_bytes
    assert stat.S_IMODE(case.cache.stat().st_mode) == 0o644
    assert case.snapshot(case.repo) == (database, task_head, (root_mode, expected_files), repo_state)
