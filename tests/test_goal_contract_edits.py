"""Contract changes on synthetic assignments, including diverged local branches."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db, goal_merge, goal_writer, task_verification, tm
from app.routes import tm as routes
from tests.test_goal_writer import CMD, FLAG, author, caller, git


DRAIN = "ORCHESTRA_GOAL_V2_DRAIN"


@pytest.fixture
def assigned(author, caller, monkeypatch):
    monkeypatch.delenv(DRAIN, raising=False)
    repo = author.repo
    child = repo.parent / "child"
    task = tm.api_create_task("sample", "Original", request_key="first")
    ref = task["par"]
    scope = str(repo)
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "feature.py").write_text("value = 1\n")
    (repo / "test_value.py").write_text("from feature import value\n\ndef test_value(): assert value == 2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline test")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "worktree", "add", "-b", "topic", str(child))
    (child / "feature.py").write_text("value = 2\n")
    git(child, "commit", "-am", "candidate")
    (repo / "tests/unit/test_old.py").write_text("upstream")
    git(repo, "commit", "-am", "upstream")
    target = git(repo, "rev-parse", "HEAD")
    head = git(child, "rev-parse", "HEAD")
    with db._conn() as conn:
        conn.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,created_at,role,parent_id,parent_name,
                        branch,base_branch,worktree_path,spawn_repo_path,spawn_git_common_dir)
                        VALUES ('child','child',?,?,'test','idle','now','worker','parent','parent',
                                'topic','main',?,?,?)""",
                     (scope, str(child), str(child), scope, str(repo / ".git")))
    tm.bind_task_to_session(scope, "child", ref, expected_parent="parent", current_branch="topic")

    def get():
        return author.store.get("sample", ref)

    def update(**fields):
        return tm.api_update_task(ref, project="sample", acceptance_actor=author.actor, **fields)

    return SimpleNamespace(repo=repo, child=child, head=head, target=target, base=base, ref=ref,
                           get=get, update=update, scope=scope, task_id=task["id"])


def test_upgrade_rebase_and_clear(assigned, author):
    a = assigned
    (a.child / "tests/unit/test_old.py").write_text("worker")
    git(a.child, "commit", "-am", "change a selected test")
    a.head = git(a.child, "rev-parse", "HEAD")
    # Neither a lookalike tag nor the checkout used to host the worktrees
    # may select the worker's own changes as the new oracle.
    git(a.repo, "tag", "main", a.head)
    git(a.repo, "checkout", "--detach", a.head)
    first = a.get()
    a.update(accept_command=CMD)
    original = a.get()
    path = "tests/unit/test_old.py"
    assert original["acceptance"]["base_sha"] == a.base
    assert original["acceptance"]["pinned_inputs"][path] == git(a.repo, "rev-parse", f"{a.base}:{path}")
    action = dict(accept_action="rebase_base", expected_revision=original["revision"])
    for value in (a.base, a.head, a.target[:12], "main", "HEAD", "refs/heads/main",
                  git(a.repo, "rev-parse", f"{a.target}^{{tree}}")):
        with pytest.raises(ValueError):
            a.update(**action, rebase_base=value)
    assert a.get() == original
    a.update(**action, rebase_base=a.target)
    rebased = a.get()
    oracle = rebased["acceptance"]
    assert oracle["base_sha"] == a.target
    assert oracle["pinned_inputs"][path] == git(a.repo, "rev-parse", f"{a.target}:{path}")
    assert oracle["revision"] == 2 and oracle["command"] == CMD
    assert oracle["updated_by"] == dict(author.actor, action="rebase_base")
    with pytest.raises(ValueError, match="expected_revision"):
        a.update(accept_action="clear", expected_revision=original["revision"])
    with pytest.raises(ValueError):  # reachable on target, but older than the current base
        a.update(accept_action="rebase_base", expected_revision=rebased["revision"], rebase_base=a.base)
    a.update(accept_action="clear", expected_revision=rebased["revision"])
    cleared = a.get()
    assert cleared["acceptance"] == dict(
        version=1, revision=3, command="", required=False, manifest_paths=[],
        updated_by=dict(author.actor, action="clear"), updated_at=cleared["acceptance"]["updated_at"],
    )
    for field in ("id", "creation_key", "creation_fingerprint"):
        assert cleared[field] == first[field]
    a.update(accept_command=CMD)
    assert a.get()["acceptance"]["revision"] == 4


@pytest.mark.parametrize("change", [
    "task_id='1'", "parent_id='someone-else'", "scope='elsewhere'", "status='archived'",
    "branch='other'", "needs_switch=1", "base_branch='topic'", "base_branch=''",
    "base_branch='refs/tags/main'", "spawn_git_common_dir='elsewhere'", "spawn_repo_path='..'",
])
def test_bad_assignment_never_falls_back_to_checkout(assigned, change):
    with db._conn() as conn:
        conn.execute(f"UPDATE sessions SET {change} WHERE id='child'")
    before = assigned.get()
    with pytest.raises(ValueError):
        assigned.update(accept_command=CMD)
    assert assigned.get() == before


def test_symbolic_target_and_wrong_run(assigned):
    a = assigned
    git(a.repo, "symbolic-ref", "refs/heads/indirect", "refs/heads/topic")
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET base_branch='indirect' WHERE id='child'")
    with pytest.raises(ValueError):
        a.update(accept_command=CMD)
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET base_branch='main' WHERE id='child'")
        conn.execute("UPDATE review_receipts SET task_stable_id='other' WHERE subject_kind='task_run'")
    with pytest.raises(ValueError):
        a.update(accept_command=CMD)


@pytest.mark.parametrize("action", ["clear", "rebase_base"])
def test_edit_auth_revision_reservation_and_drain(assigned, monkeypatch, action):
    a = assigned
    a.update(accept_command=CMD)
    before = a.get()
    opts = dict(accept_action=action, expected_revision=before["revision"],
                rebase_base=a.target if action == "rebase_base" else "")
    for extra in (dict(expected_revision=""), dict(accept_command="pytest"), dict(status="cancelled"),
                  dict(acceptance_required=False), dict(accept_action="other")):
        with pytest.raises(ValueError):
            a.update(**{**opts, **extra})
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='another' WHERE id='child'")
    with pytest.raises(ValueError):
        a.update(**opts)
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET parent_id='parent' WHERE id='child'")
        tm._reserve_task(conn, a.task_id, "merge", "complete", "child")
    with pytest.raises(ValueError, match="reserved"):
        a.update(**opts)
    monkeypatch.delenv(FLAG)
    monkeypatch.setenv(DRAIN, "1")
    with pytest.raises(ValueError, match="read-only"):
        a.update(**opts)
    assert a.get() == before


@pytest.mark.asyncio
async def test_http_and_mcp_explicit_clear_replay(author, caller, monkeypatch):
    from app import mcp_stdio as mcp

    opts = dict(accept_command=CMD, acceptance_actor=author.actor, request_key="create")
    task = tm.api_create_task("sample", "Created", **opts)
    ref = task["par"]
    before = author.store.get("sample", ref)
    fields = dict(accept_action="clear", expected_revision=before["revision"])
    req = routes.TmTaskUpdate(**fields)
    forged = SimpleNamespace(headers={"x-orchestra-session-id": "parent"}, cookies={})
    assert (await routes.tm_update_task(ref, req, forged)).status_code == 403
    assert (await routes.tm_update_task(ref, req, caller, project="other")).status_code == 400
    api = AsyncMock(return_value={})
    monkeypatch.setattr(mcp, "_api", api)
    monkeypatch.setattr(mcp, "ROLE", "worker")
    with pytest.raises(mcp.ApiToolError):
        await mcp.task_update(ref, **fields)
    api.assert_not_awaited()
    monkeypatch.setattr(mcp, "ROLE", "orchestrator")
    await mcp.task_update(ref, **fields)
    body = api.await_args.kwargs["json"]
    assert body == {**fields, "rebase_base": ""}
    response = await routes.tm_update_task(ref, routes.TmTaskUpdate(**body), caller)
    assert response["updated"] == ["acceptance_oracle"]
    current = author.store.get("sample", ref)
    assert current["acceptance"]["version"] == 1
    assert tm.api_create_task("sample", "Created", **opts) == task
    assert author.store.list() == [current]
    with pytest.raises(tm.TaskCreateRequestError):
        tm.api_create_task("sample", "Changed", **opts)


@pytest.mark.parametrize("executable", [False, True])
def test_execution_only_drain(assigned, author, monkeypatch, executable):
    a = assigned
    a.update(accept_criterion="Check", accept_command=".venv/bin/pytest -q test_value.py" if executable else "")
    contract = a.get()["acceptance"]
    run = tm.api_get_task(a.ref, "sample")["task_run_id"]
    accepted = dict(session_id="child", scope=a.scope, task_id=a.ref, worker_head=a.head)
    monkeypatch.delenv(FLAG)
    for value in ("", "yes", "0"):
        monkeypatch.setenv(DRAIN, value)
        with pytest.raises(ValueError, match="disabled"):
            goal_merge.admit(accepted, run)
        with pytest.raises(task_verification.Refused, match="verification_disabled"):
            task_verification._admit("parent", "child", True)
    monkeypatch.setenv(DRAIN, "1")
    with pytest.raises(ValueError, match="read-only"):
        a.update(accept_criterion="Changed")
    with pytest.raises(ValueError, match="read-only"):
        tm.api_create_task("sample", "Other", accept_command=CMD, acceptance_actor=author.actor)
    with pytest.raises(ValueError, match="read-only"):
        author.store.update("sample", a.ref, expected_revision=a.get()["revision"],
                            acceptance={**contract, "revision": 2, "criterion": "Changed"})
    if executable:
        key = task_verification._admit("parent", "child", True)[0]["operation_id"]
        assert task_verification._execute(key)
        assert task_verification.read("parent", key)["result"]["evidence"] == "red_green"
        with tm.active_runtime().operation(), db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = tm.get_task_by_id(conn, a.task_id)
            assert task_verification.verified_run(conn, task, "parent", a.scope, key)["receipt_id"] == run
    admitted = goal_merge.admit(accepted, run)
    assert ("gate" in admitted["goal"]) == executable
    assert a.get()["acceptance"] == contract
    if executable:
        monkeypatch.setenv(FLAG, "1")
        a.update(accept_action="rebase_base", rebase_base=a.target, expected_revision=a.get()["revision"])
        assert task_verification.read("parent", key)["stale"]
        with pytest.raises(ValueError):
            goal_merge.admit(accepted, run)


@pytest.mark.parametrize("rebase", [False, True])
def test_recheck_target_before_publication(assigned, monkeypatch, rebase):
    a = assigned
    if rebase:
        a.update(accept_command=CMD)
    before = a.get()
    resolve = goal_writer.resolve

    def move_after_pinning(contract, source):
        pinned = resolve(contract, source)
        # Simulate the independent code repository moving mid-edit. For the
        # upgrade case the new common ancestor is the worker's own commit.
        git(a.repo, "update-ref", "refs/heads/main", a.base if rebase else a.head, a.target)
        return pinned

    monkeypatch.setattr(goal_writer, "resolve", move_after_pinning)
    with pytest.raises(ValueError, match="reachable|merge base changed"):
        if rebase:
            a.update(accept_action="rebase_base", expected_revision=before["revision"], rebase_base=a.target)
        else:
            a.update(accept_command=CMD)
    assert a.get() == before
    assert tm.api_get_task(a.ref, "sample")["task_revision"] == before["revision"]


@pytest.mark.asyncio
async def test_bound_http_rebase_and_version(assigned, caller):
    a = assigned
    legacy = a.get()
    fields = dict(accept_action="rebase_base", rebase_base=a.target)
    req = routes.TmTaskUpdate(expected_revision=legacy["revision"], **fields)
    assert (await routes.tm_update_task(a.ref, req, caller)).status_code == 400
    assert a.get() == legacy
    a.update(accept_command=CMD)
    req = routes.TmTaskUpdate(expected_revision=a.get()["revision"], **fields)
    result = await routes.tm_update_task(a.ref, req, caller)
    assert result["updated"] == ["acceptance_oracle"]
    assert a.get()["acceptance"]["base_sha"] == a.target
