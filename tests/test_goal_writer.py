"""Offline v2 writer contracts. Git and the projection use separate temporary roots."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db, goal_writer, tm
from app.task_runtime import TaskRuntime, task_runtime_mode
from app.task_store import TaskStore


FLAG = "ORCHESTRA_GOAL_V2_WRITES"
CMD = "python -m pytest ./tests/unit/test_old.py::test_case tests/test_new.py"
FIELDS = {"accept_criterion": "Keep the old case green", "accept_command": CMD, "accept_env": "default"}


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def author(tmp_path, monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("version: 1\nprojects: []\n")
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(catalog))
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG_ROOT", str(tmp_path))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "projection.db")
    db.init_db()
    repo, tasks = tmp_path / "repo", tmp_path / "tasks"
    for root in repo, tasks:
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.name", "Goal Test")
        git(root, "config", "user.email", "test@example.invalid")
    for filename in ["pytest.ini", "tests/conftest.py", "tests/unit/conftest.py",
                     "tests/unit/test_old.py", "tests/test_unrelated.py", "extra.txt"]:
        path = repo / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(filename)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    with db._conn() as conn:
        tm.ensure_project(conn, "sample", scope=str(repo))
        tm.ensure_project(conn, "other", scope=str(tmp_path / "other"))
    store = TaskStore(tasks, origin="V")
    store.initialize()
    actor = dict(session_id="parent", role="orchestrator", name="parent", scope=str(repo))
    with task_runtime_mode(TaskRuntime(store, db.DB_PATH)):
        yield SimpleNamespace(repo=repo, store=store, actor=actor)


def test_git_selectors_and_absent_paths_are_literal(author):
    repo = author.repo
    sha = git(repo, "rev-parse", "HEAD")
    result = goal_writer.resolve_inputs(repo=str(repo), base_sha=sha, command=CMD, manifest_paths=["extra.txt"])
    expected = ["tests/unit/test_old.py", "tests/conftest.py", "tests/unit/conftest.py", "pytest.ini", "extra.txt"]
    assert result["pinned_inputs"] == {p: git(repo, "rev-parse", f"{sha}:{p}") for p in expected}
    assert result["absent_at_base"] == ["tests/test_new.py"]
    for config in ("-c extra.txt", "--config-file=extra.txt"):
        explicit = goal_writer.resolve_inputs(repo=str(repo), base_sha=sha, command=f"{CMD} {config}",
                                              manifest_paths=[])
        assert explicit == result
    (repo / "linked").symlink_to("tests")
    git(repo, "add", "linked")
    git(repo, "commit", "-m", "link")
    for unsafe in ["../test_out.py", "tests/*.py", "linked/test_missing.py", "tests/missing.cfg",
                   ".git/test_bad.py", ":(glob)tests/*.py"]:
        with pytest.raises(ValueError):
            goal_writer.resolve_inputs(repo=str(repo), base_sha=git(repo, "rev-parse", "HEAD"),
                                       command="pytest " + unsafe, manifest_paths=[unsafe])


def test_default_off_preserves_legacy_and_refuses_new_writes(author, monkeypatch):
    old = tm.api_create_task("sample", "Legacy", acceptance_command=CMD, request_key="one")
    assert author.store.get("sample", old["par"])["acceptance"] == {
        "command": CMD, "manifest_paths": [], "required": False,
    }
    for value in ("", "yes", "0"):
        monkeypatch.setenv(FLAG, value)
        with pytest.raises(ValueError, match="read-only"):
            tm.api_create_task("sample", "New", **FIELDS, acceptance_actor=author.actor)
        with pytest.raises(ValueError, match="read-only"):
            tm.api_update_task(old["par"], project="sample", **FIELDS, acceptance_actor=author.actor)
    assert len(author.store.list()) == 1


def test_refuse_invalid_requests_before_allocation(author, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    for changes in ({"accept_env": "X=invalid"}, {"acceptance_command": "different"},
                    {"accept_command": "pytest ../test_bad.py"}, {"acceptance_required": True},
                    {"acceptance_actor": {**author.actor, "role": "worker"}},
                    {"acceptance_actor": {**author.actor, "scope": "elsewhere"}},
                    {"accept_criterion": "", "accept_command": ""}):
        with pytest.raises(ValueError):
            tm.api_create_task("sample", "New", **{**FIELDS, "acceptance_actor": author.actor, **changes})
    with pytest.raises(ValueError, match="outside"):
        tm.api_create_task("sample", "New", **FIELDS, acceptance_actor=author.actor,
                           goal_source=goal_writer.Source(str(author.repo.parent)))
    assert author.store.list() == []


def test_spawn_replay_uses_original_git_resolution(author, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    repo = author.repo
    source = goal_writer.Source(str(repo), "refs/heads/main")
    opts = dict(request_key="spawn:lost", acceptance_actor=author.actor, goal_source=source, **FIELDS)
    sha = git(repo, "rev-parse", "HEAD")
    first = tm.create_task_for_scope(str(repo), "Goal", **opts)
    record = author.store.get("sample", first["par"])
    contract = record["acceptance"]
    assert contract["version"] == record["schema_version"] == 2
    assert contract["base_sha"] == sha and contract["revision"] == 1
    assert contract["updated_by"] == author.actor
    assert contract["absent_at_base"] == ["tests/test_new.py"]
    assert contract["command"] == CMD and contract["env"] == "default"
    (repo / "tests/test_new.py").write_text("new")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "later")
    monkeypatch.setattr(goal_writer, "resolve", lambda *_: pytest.fail("resolved a replay"))
    retry = {**opts, "goal_source": goal_writer.Source(str(repo), "refs/heads/inferred")}
    assert tm.create_task_for_scope(str(repo), "Goal", **retry) == first
    assert author.store.get("sample", first["par"]) == record
    for changes in ({"accept_criterion": "changed"}, {"accept_command": "different"}, {"accept_env": ""},
                    {"goal_source": goal_writer.Source(str(repo), "HEAD", "different")}):
        with pytest.raises(tm.TaskCreateRequestError) as error:
            tm.create_task_for_scope(str(repo), "Goal", **{**opts, **changes})
        assert error.value.reason == "IDEMPOTENCY_FINGERPRINT_MISMATCH"


def test_revisions_and_downgrade_protection(author, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    task = tm.api_create_task("sample", "Goal", acceptance_command=CMD, acceptance_actor=author.actor,
                              accept_criterion="Original")
    ref = task["par"]
    opts = {"project": "sample", "acceptance_actor": author.actor}
    old = author.store.get("sample", ref)["acceptance"]
    assert not tm.api_update_task(ref, accept_command=CMD, **opts)["updated"]
    git(author.repo, "commit", "--allow-empty", "-m", "later")
    tm.api_update_task(ref, acceptance_command="pytest tests/test_new.py", **opts)
    tm.api_update_task(ref, accept_criterion="Revised", **opts)
    record = author.store.get("sample", ref)
    live = record["acceptance"]
    assert live["version"] == 2 and live["revision"] == 3 and live["criterion"] == "Revised"
    assert live["base_sha"] == old["base_sha"] and live["absent_at_base"] == old["absent_at_base"]
    assert "tests/unit/test_old.py" not in live["pinned_inputs"]
    with pytest.raises(ValueError):
        author.store.update("sample", ref, expected_revision=record["revision"],
                            acceptance={"command": "", "manifest_paths": [], "required": False})
    for changes in ({"acceptance_command": ""}, {"accept_env": "unknown"},
                    {"acceptance_command": "other", "accept_command": CMD}):
        with pytest.raises(ValueError):
            tm.api_update_task(ref, **opts, **changes)
    monkeypatch.delenv(FLAG)
    with pytest.raises(ValueError, match="read-only"):
        tm.api_update_task(ref, acceptance_command="other", **opts)
    tm.api_update_task(ref, title="Renamed", project="sample")
    assert author.store.get("sample", ref)["acceptance"] == live


@pytest.mark.asyncio
async def test_mcp_keeps_flat_fields_and_restricts_workers(monkeypatch):
    from app import mcp_stdio as mcp
    tools = {t.name: t for t in mcp.mcp._tool_manager.list_tools()}
    for name in ("spawn_worker", "task_create", "task_update"):
        properties = tools[name].parameters["properties"]
        assert all(properties[field]["type"] == "string" for field in FIELDS)
    api = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(mcp, "_api", api)
    monkeypatch.setattr(mcp, "ROLE", "worker")
    for tool in (mcp.task_create, mcp.task_update):
        with pytest.raises(mcp.ApiToolError):
            await tool("1", **FIELDS)
    api.assert_not_awaited()
    monkeypatch.setattr(mcp, "ROLE", "orchestrator")
    for tool in (mcp.task_create, mcp.task_update):
        with pytest.raises(mcp.ApiToolError, match="conflicting"):
            await tool("1", acceptance_command="other", **FIELDS)
        await tool("1", **FIELDS)
        payload = api.await_args.kwargs["json"]
        assert {k: payload[k] for k in FIELDS} == FIELDS


@pytest.fixture
def caller(author, monkeypatch):
    from app import mcp_proof

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic")
    actor = author.actor
    db.save_session(dict(id=actor["session_id"], name=actor["name"], scope=actor["scope"],
                         cwd=str(author.repo), model="dummy", system_prompt="", status="idle",
                         session_id=None, cost_usd=0, worktree_path="", branch="", is_orchestrator=True,
                         color="", created_at=tm._now(), finished_at=None, role=actor["role"]))
    return SimpleNamespace(headers={"x-orchestra-session-id": actor["session_id"],
                                    mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(actor["session_id"])},
                           cookies={})


@pytest.mark.asyncio
async def test_api_proof_scope_and_criterion_only_upgrade(author, caller):
    from app.routes import tm as routes

    request = caller
    body = routes.TmTaskCreate(title="Goal", accept_criterion="Declared")
    forged = SimpleNamespace(headers={"x-orchestra-session-id": "parent"}, cookies={})
    assert (await routes.tm_create_task(body, forged)).status_code == 403
    foreign = body.model_copy(update={"project": "other"})
    assert (await routes.tm_create_task(foreign, request)).status_code == 400
    result = await routes.tm_create_task(body, request)
    ref = result["par"]
    goal = author.store.get("sample", ref)["acceptance"]
    assert goal["criterion"] == "Declared" and goal["command"] == ""
    update = routes.TmTaskUpdate(accept_command=CMD)
    assert (await routes.tm_update_task(ref, update, request, project="other")).status_code == 400
    await routes.tm_update_task(ref, update, request)
    assert author.store.get("sample", ref)["acceptance"]["command"] == CMD
    assert (await routes.tm_update_task(ref, routes.TmTaskUpdate(clear_acceptance_oracle=True),
                                        request)).status_code == 400


def test_lost_reply_after_canonical_commit_recovers_projection(author, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    opts = dict(request_key="spawn:lost", accept_command=CMD, acceptance_actor=author.actor)
    with monkeypatch.context() as patch:
        def lose_reply(*args):
            raise RuntimeError("interrupted projection")

        patch.setattr(tm.active_runtime(), "project", lose_reply)
        with pytest.raises(RuntimeError, match="interrupted projection"):
            tm.api_create_task("sample", "Goal", **opts)
    original, = author.store.list()
    git(author.repo, "commit", "--allow-empty", "-m", "advance")
    retry = tm.api_create_task("sample", "Goal", **opts)
    assert retry["stable_id"] == original["id"]
    assert author.store.list() == [original]
    with db._conn() as conn:
        row = tm.get_task_by_id(conn, retry["id"])
    oracle = tm.parse_acceptance_oracle(row["acceptance_oracle_json"])
    assert {"command": row["acceptance_command"], **oracle} == original["acceptance"]


def test_v1_upgrade_is_scoped_and_reserved_edits_fail(author, monkeypatch):
    task = tm.api_create_task("sample", "Legacy", acceptance_command=CMD)
    monkeypatch.setenv(FLAG, "1")
    opts = dict(project="sample", acceptance_actor=author.actor)
    tm.api_update_task(task["par"], accept_criterion="Upgrade", **opts)
    record = author.store.get("sample", task["par"])
    assert record["acceptance"]["command"] == CMD and record["acceptance"]["version"] == 2
    with db._conn() as conn:
        tm._reserve_task(conn, task["id"], "merge", "complete", "worker")
    with pytest.raises(ValueError, match="reserved"):
        tm.api_update_task(task["par"], accept_criterion="Changed", **opts)
    assert author.store.get("sample", task["par"]) == record


@pytest.mark.asyncio
async def test_spawn_route_forwards_verified_actor_and_flat_fields(author, caller, monkeypatch):
    from app.routes import sessions, system
    from pydantic import ValidationError

    scope = str(author.repo)
    data = dict(name="child", cwd=scope, scope=scope, repo_path=scope, use_worktree=True,
                auto_task_title="Goal", **FIELDS)
    with pytest.raises(ValidationError):
        sessions.CreateSessionRequest(**{**data, "accept_env": {"X": "unsafe"}})
    req = sessions.CreateSessionRequest(**data)
    monkeypatch.setattr(system, "_is_safe_path", lambda path: path == scope)
    # Stop at the admission boundary. No provider, quota call or worker starts.
    boundary = AsyncMock(side_effect=ValueError("test boundary"))
    monkeypatch.setattr(sessions.manager, "_create_session_locked", boundary)
    assert (await sessions._create_session(req, None)).status_code == 403
    mismatch = req.model_copy(update={"scope": str(author.repo.parent)})
    assert (await sessions._create_session(mismatch, caller)).status_code == 403
    boundary.assert_not_awaited()
    assert (await sessions._create_session(req, caller)).status_code == 409
    args = boundary.await_args.kwargs
    assert args["acceptance_actor"] == author.actor
    assert {k: args[k] for k in FIELDS} == FIELDS
