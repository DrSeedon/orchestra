"""Real Git and in-process HTTP/MCP for nested source worker creation."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_source_layout_spawn_v1130 import add_state, create, env, git, snapshot


@pytest.fixture
def nested(env, monkeypatch):
    from app import initial_deliveries, tm

    scope = env.repo.parent
    workers = scope / ".orchestra/workers"
    workers.mkdir(parents=True)
    (workers / "w.md").write_text("PARENT MEMORY")
    (workers.parent / "layout.json").write_text(json.dumps({
        "schema_version": 1, "layout": ".orchestra", "managed_paths": ["workers"],
    }))
    monkeypatch.setenv("ORCHESTRA_OVERLAY_DIR", "")
    monkeypatch.setattr(env.m, "SCOPE", str(scope))
    with tm._conn() as conn:
        tm.ensure_project(conn, "portfolio", scope=str(scope))
    # Keep durable delivery acceptance real, stop before a provider turn.
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", Mock())
    git(env.repo, "branch", "plain")
    git(env.repo, "checkout", "-qb", "reference")
    add_state(env, ".orchestra/kb/README.md")
    add_state(env, ".orchestra/kb/topic.md")
    git(env.repo, "checkout", "-q", "main")
    add_state(env, ".orchestra/tasks/report.md")
    env.scope = scope
    return env


async def spawn(case, branch):
    return await case.m.spawn_worker(
        name="w", task="Check sources", model="hubsol", repo_path=str(case.repo),
        auto_task_title="Synthetic checks", owned_dirs=["qa"], base_branch=branch,
        delivery_id="11111111-1111-4111-8111-111111111111",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["plain", "main", "reference"])
async def test_nested_spawn_accepts_delivery_without_parent_memory(nested, branch):
    case = nested
    parent_before = snapshot_files(case.scope / ".orchestra")
    primary_before = snapshot_files(case.repo / ".orchestra")
    await spawn(case, branch)
    case.start.assert_awaited_once()
    assert case.calls == [("POST", "/api/sessions"), ("POST", "/api/sessions/w/initial-deliveries")]
    assert case.allocate_task.call_count == case.create_worktree.call_count == 1
    row = case.db.get_session_by_name("w", str(case.scope))
    wt = Path(row["worktree_path"])
    assert row["cwd"] == str(wt) and row["task_id"]
    assert row["base_branch"] == branch
    assert json.loads(row["owned_dirs"]) == ["qa"]
    assert "- qa/" in row["system_prompt"]
    assert "PARENT MEMORY" not in row["system_prompt"]
    assert "<worker-memory>" not in row["system_prompt"]
    assert git(wt, "rev-parse", "HEAD") == git(case.repo, "rev-parse", branch)
    assert git(wt, "status", "--porcelain") == ""
    assert not (wt / ".orchestra/layout.json").exists()
    assert not (wt / ".orchestra/private").exists()
    assert snapshot_files(case.scope / ".orchestra") == parent_before
    assert snapshot_files(case.repo / ".orchestra") == primary_before
    with case.db._conn() as conn:
        assert conn.execute("SELECT count(*) FROM initial_deliveries").fetchone()[0] == 1


def snapshot_files(root):
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [
    ".orchestra/workers/w.md", ".orchestra/.layout-migration.json",
    ".orchestra/unknown/note", ".orchestra/pipelines/misc", ".orchestra/tasks",
    "docs/workers/w.md", "pipelines/config", "git-parent", "linked-marker",
    "link-kb", "invalid-parent", "unrelated-parent", "same-repo",
])
async def test_selected_conflict_refused_before_allocation(nested, conflict, monkeypatch):
    case = nested
    branch = "reference"
    if conflict == "invalid-parent":
        (case.scope / ".orchestra/layout.json").write_text("{}")
    elif conflict == "git-parent":
        git(case.scope, "init", "-q", "-b", "main")
    elif conflict == "linked-marker":
        marker = case.scope / ".orchestra/layout.json"
        saved = marker.rename(case.scope / "layout.json")
        marker.symlink_to(saved)
    elif conflict == "unrelated-parent":
        from app import tm

        other = case.scope / "other"
        (other / ".orchestra").mkdir(parents=True)
        (other / ".orchestra/layout.json").write_text(json.dumps({
            "schema_version": 1, "layout": ".orchestra", "managed_paths": [],
        }))
        with tm._conn() as conn:
            tm.ensure_project(conn, "other", scope=str(other))
        monkeypatch.setattr(case.m, "SCOPE", str(other))
    elif conflict == "same-repo":
        monkeypatch.setattr(case.m, "SCOPE", str(case.repo))
    else:
        # Cover both independent branch-only conflicts and conflicts alongside a KB.
        if conflict in {".orchestra/workers/w.md", ".orchestra/.layout-migration.json",
                        ".orchestra/unknown/note"}:
            branch = "managed"
            git(case.repo, "checkout", "-qb", branch, "plain")
        else:
            git(case.repo, "checkout", "-q", "reference")
        if conflict == "link-kb":
            kb = case.repo / ".orchestra/kb"
            kb.rename(case.repo / "notes")
            kb.symlink_to("../notes")
            git(case.repo, "add", ".")
            git(case.repo, "commit", "-qm", "linked notes")
        else:
            add_state(case, conflict)
        git(case.repo, "checkout", "-q", "main")
    before = snapshot(case.repo)
    for _ in range(2):
        with pytest.raises(case.m.ApiToolError) as caught:
            await spawn(case, branch)
        error = caught.value
        assert error.status == 409 and error.code == "ORCHESTRA_LAYOUT_MISSING"
        assert not error.outcome_unknown and not error.retryable
        assert branch in error.message and str(case.repo) in error.message
    assert case.calls == [("POST", "/api/sessions")] * 2
    case.allocate_task.assert_not_called()
    case.create_worktree.assert_not_called()
    case.start.assert_not_awaited()
    assert case.mgr.sessions == {}
    with case.db._conn() as conn:
        for table in ("sessions", "tm_tasks", "tm_task_reservations", "initial_deliveries"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert snapshot(case.repo) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_conflict", [False, True])
async def test_existing_task_uses_worker_ref_before_base(nested, reuse_conflict):
    from app import tm
    from app.workspace import _worker_branch

    case = nested
    git(case.repo, "checkout", "-qb", "broken", "plain")
    add_state(case, ".orchestra/workers/w.md")
    git(case.repo, "checkout", "-q", "main")
    task = tm.create_task_for_scope(str(case.scope), "Existing task")
    case.allocate_task.reset_mock()
    task_ref = task.get("par") or str(task["par_number"])
    branch = _worker_branch(case.repo, "w", task_ref)
    git(case.repo, "branch", branch, "broken" if reuse_conflict else "reference")
    before = snapshot(case.repo)
    response = await create(case, scope=str(case.scope), owned_dirs=["qa"], task_id=task_ref,
                            base_branch="plain" if reuse_conflict else "broken")
    case.allocate_task.assert_not_called()
    if reuse_conflict:
        assert response.status_code == 409
        assert response.json()["code"] == "ORCHESTRA_LAYOUT_MISSING"
        assert branch in response.json()["error"]
        case.create_worktree.assert_not_called()
        assert snapshot(case.repo) == before
    else:
        assert response.status_code == 201, response.text
        assert response.json()["branch"] == branch
        assert git(Path(response.json()["worktree_path"]), "rev-parse", "HEAD") == git(
            case.repo, "rev-parse", "reference",
        )


@pytest.mark.asyncio
async def test_local_branch_is_not_shadowed_by_same_named_tag(nested):
    case = nested
    git(case.repo, "checkout", "-qb", "broken", "plain")
    add_state(case, ".orchestra/workers/w.md")
    git(case.repo, "tag", "reference")
    git(case.repo, "checkout", "-q", "main")
    await spawn(case, "reference")
    row = case.db.get_session_by_name("w", str(case.scope))
    assert git(row["cwd"], "rev-parse", "HEAD") == git(case.repo, "rev-parse", "refs/heads/reference")


@pytest.mark.asyncio
async def test_prepared_worktree_checked_again_after_preflight(nested, monkeypatch):
    from app import manager

    case = nested

    def change_after_preflight(*args, **kwargs):
        wt = case.create_worktree(*args, **kwargs)
        git(wt.path, "reset", "-q", "plain", "--", ".orchestra/kb")
        return wt

    monkeypatch.setattr(manager, "create_worktree", change_after_preflight)
    with pytest.raises(case.m.ApiToolError) as caught:
        await spawn(case, "reference")
    error = caught.value
    assert error.status == 500 and error.code == "http_5xx" and error.outcome_unknown
    assert "ORCHESTRA_LAYOUT_MISSING" in error.message
    assert case.allocate_task.call_count == case.create_worktree.call_count == 1
    case.start.assert_not_awaited()
    assert case.mgr.sessions == {}
    assert case.db.get_all_sessions(str(case.scope)) == []
    assert git(case.repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert git(case.repo, "branch", "--list", "task-*") == ""
