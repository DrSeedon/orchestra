"""#80 — сквозной сценарий залипания на НАСТОЯЩЕМ git-репозитории.

Воспроизводит инциденты 6c226777 и b876ac54: git прошёл целиком, часть привязок
применилась, одна ссылка указывает на несуществующий номер. До #80 такая операция
оставалась PARTIAL и держала воркера: следующий вызов с НОВЫМ operation_id возвращал
результат ПЕРВОЙ операции, и новые коммиты в main не попадали никогда.
"""

from tests.task_seeds import create_task as seed_task

import asyncio
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest


def _git(*args, cwd) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
    )
    return done.stdout.strip()


def _commit(worktree, message: str, filename: str) -> None:
    (Path(worktree) / filename).write_text(message)
    _git("add", ".", cwd=worktree)
    _git("commit", "-m", message, cwd=worktree)


@pytest.fixture
def live_merge(tmp_path, monkeypatch):
    """Настоящий репозиторий + worktree + БД сессий и задач. Мокается только обвязка
    сессий: сам мерж делает git, привязку — tm."""
    import app.db as dbmod
    import app.merge_operations as operations
    import app.tm as tm
    import app.workspace as workspace

    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", cwd=repo)
    # Свежий init даёт master: без переименования ветка target не совпадёт с base_branch.
    _git("branch", "-M", "main", cwd=repo)
    _git("config", "user.email", "test@test.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    (repo / "README.md").write_text("# test")
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "init", cwd=repo)

    worktree_root = tmp_path / "worktrees"
    worktree_root.mkdir()
    monkeypatch.setattr(workspace, "WORKTREE_ROOT", worktree_root)
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "orchestra.db")
    dbmod.init_db()
    operations._runner_tasks.clear()

    worktree = workspace.create_worktree(str(repo), "worker", base_branch="main")
    _git("config", "user.email", "test@test.com", cwd=worktree.path)
    _git("config", "user.name", "Test", cwd=worktree.path)

    dbmod.save_session({
        "id": "stuck-session",
        "name": "worker",
        "scope": str(repo),
        "cwd": str(repo),
        "model": "model",
        "system_prompt": "",
        "status": "idle",
        "session_id": None,
        "cost_usd": 0.0,
        "worktree_path": worktree.path,
        "branch": worktree.branch,
        "base_branch": "main",
        "is_orchestrator": False,
        "color": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "task_id": "24",
        "needs_switch": 0,
    })

    # Существует только задача 24. Номер 25 не существует — ровно как в инцидентах.
    with dbmod._conn() as connection:
        project = tm.ensure_project(connection, "proj", "proj", scope=str(repo))
        seed_task(connection, project["id"], "живая задача", par_number=24)

    async def fake_execute(*, session_id, expected_name, expected_scope,
                           expected_branch, expected_head, expected_target_head,
                           req):
        """Тонкая обвязка вокруг тех же двух НАСТОЯЩИХ функций, что зовёт прод:
        `merge_worktree_to_main` и `tm.link_commits_to_task` (app/routes/sessions.py)."""
        outcome = dict(workspace.merge_worktree_to_main(
            worktree.path,
            str(repo),
            target_branch=req.get("target") or "main",
            expected_worker_branch=expected_branch,
            expected_worker_head=expected_head,
            expected_target_head=expected_target_head,
        ))
        if not outcome.get("ok"):
            return outcome
        links = {}
        for task_ref, commits in outcome.pop("merged_commits", {}).items():
            links[task_ref] = await asyncio.to_thread(
                tm.link_commits_to_task, task_ref, commits, project["id"],
            )
        if links:
            outcome["linked_tasks"] = links
        outcome["lifecycle_status"] = {"ok": True}
        outcome["rag_backfill_status"] = "accepted"
        return outcome

    monkeypatch.setattr("app.routes.sessions.execute_merge_session", fake_execute)
    return {"repo": repo, "worktree": worktree, "operations": operations}


async def _merge(operations, operation_id: str, scope: str):
    worker = operations.get_session_by_name("worker", scope)
    head = _git("rev-parse", "HEAD", cwd=worker["worktree_path"])
    result, status = await operations.accept_merge_operation(
        operation_id=operation_id, name="worker", scope=scope, target="main",
        expected_head=head,
        acceptance_note="Accepted the current worker result after inspecting its full HEAD.",
    )
    if operations._runner_tasks:
        await asyncio.gather(*list(operations._runner_tasks.values()))
        result = operations.get_operation_result(
            result["operation_id"]
        ) or result
    return result, status


@pytest.mark.asyncio
async def test_missing_task_ref_does_not_freeze_the_branch_forever(live_merge):
    repo = live_merge["repo"]
    worktree = live_merge["worktree"]
    operations = live_merge["operations"]

    _commit(worktree.path, "#24: applied link", "a.txt")
    _commit(worktree.path, "#25: link to a number that does not exist", "b.txt")

    first_id = str(uuid.uuid4())
    first, _status = await _merge(operations, first_id, str(repo))

    # Смешанный исход: применённая привязка остаётся, ненайденная — предупреждение.
    assert first["operation_state"] == "SUCCEEDED", first["error"]
    assert first["commit_point"] == "REACHED"
    assert first["task_links"]["status"] == "WARNED"
    assert first["task_links"]["items"]["24"]["ok"] is True
    assert first["task_links"]["items"]["25"]["ok"] is False
    warnings = " ".join(warning["message"] for warning in first["warnings"])
    assert "25" in warnings and "24:" not in warnings
    assert "applied link" in _git("log", "--format=%B", "main", cwd=repo)

    # Воркер уходит на новую задачу и делает новые коммиты.
    _git("checkout", "-b", "task-80/worker", cwd=worktree.path)
    _commit(worktree.path, "#24: work after the stuck merge", "c.txt")
    _commit(worktree.path, "#24: more work", "d.txt")

    second_id = str(uuid.uuid4())
    second, _second_status = await _merge(operations, second_id, str(repo))

    # Новый operation_id обязан создать НОВУЮ операцию и слить НОВУЮ ветку.
    assert second["operation_id"] == second_id
    assert second["operation_id"] != first["operation_id"]
    assert second["operation_state"] == "SUCCEEDED", second["error"]
    assert second["git"]["worker_branch"] == "task-80/worker"
    # Полное сообщение squash сохраняет оба исходных subject.
    main_log = _git("log", "--format=%B", "main", cwd=repo)
    assert "work after the stuck merge" in main_log
    assert "more work" in main_log
    assert second["git"]["commits_merged"] == 2


@pytest.mark.asyncio
async def test_primary_failure_blocks_until_it_is_explicitly_resolved(live_merge, monkeypatch):
    """Инвариант 1 на живом репозитории: настоящий PARTIAL блокирует до закрытия."""
    repo = live_merge["repo"]
    worktree = live_merge["worktree"]
    operations = live_merge["operations"]

    import app.routes.sessions as sessions

    original = sessions.execute_merge_session

    async def failing_lifecycle(**kwargs):
        outcome = await original(**kwargs)
        if outcome.get("ok"):
            outcome["lifecycle_status"] = {"ok": False, "error": "sqlite unavailable"}
        return outcome

    monkeypatch.setattr("app.routes.sessions.execute_merge_session", failing_lifecycle)

    _commit(worktree.path, "#24: first", "a.txt")
    first_id = str(uuid.uuid4())
    first, _status = await _merge(operations, first_id, str(repo))
    assert first["operation_state"] == "PARTIAL"
    assert "resolve_merge_operation" in first["next_action"]["message"]

    _git("checkout", "-b", "task-80/worker", cwd=worktree.path)
    _commit(worktree.path, "#24: blocked work", "b.txt")
    blocked_id = str(uuid.uuid4())
    blocked, _blocked_status = await _merge(operations, blocked_id, str(repo))
    assert blocked["operation_id"] == first_id
    assert "resolve_merge_operation" in blocked["next_action"]["message"]
    assert "blocked work" not in _git("log", "--oneline", "main", cwd=repo)

    operations.resolve_operation(first_id, reason="session row repaired by hand")
    monkeypatch.setattr("app.routes.sessions.execute_merge_session", original)
    after_id = str(uuid.uuid4())
    after, _after_status = await _merge(operations, after_id, str(repo))
    assert after["operation_id"] == after_id
    assert after["operation_state"] == "SUCCEEDED", after["error"]
    assert "blocked work" in _git("log", "--oneline", "main", cwd=repo)


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_link", [False, True], ids=["untouched", "removed"])
async def test_merge_with_absolute_symlink_on_target(live_merge, remove_link):
    repo = live_merge["repo"]
    worker = Path(live_merge["worktree"].path)
    operations = live_merge["operations"]
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("")
    (repo / "app" / "widget.py").write_text("VALUE = 1\n")
    (repo / "links").mkdir()
    (repo / "links" / "old_abs").symlink_to("/nonexistent/abs/target")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "Add widget and legacy link", cwd=repo)
    target_before = _git("rev-parse", "main", cwd=repo)
    _git("merge", "--ff-only", "main", cwd=worker)

    (worker / "app" / "widget.py").write_text("VALUE = 2\n")
    (worker / "tests").mkdir()
    (worker / "tests" / "test_widget.py").write_text(
        "from app.widget import VALUE\n\ndef test_widget():\n    assert VALUE == 2\n",
    )
    if remove_link:
        (worker / "links" / "old_abs").unlink()
    _git("add", "-A", cwd=worker)
    _git("commit", "-m", "Update widget", cwd=worker)

    operation_id = str(uuid.uuid4())
    result, status = await _merge(operations, operation_id, str(repo))

    assert status == 202
    assert result["operation_id"] == operation_id
    assert result["operation_state"] == "SUCCEEDED", result
    assert result["commit_point"] == "REACHED"
    assert result["test_gate"]["mutation_gate"]["reason"] == "guarded_source_change"
    assert _git("rev-list", "--parents", "-1", "main", cwd=repo).split()[1:] == [target_before]
    assert _git("show", "main:app/widget.py", cwd=repo) == "VALUE = 2"
    if remove_link:
        assert not _git("ls-tree", "main", "links/old_abs", cwd=repo)
        assert not (repo / "links" / "old_abs").is_symlink()
    else:
        assert _git("show", "main:links/old_abs", cwd=repo) == "/nonexistent/abs/target"
        assert (repo / "links" / "old_abs").is_symlink()


@pytest.mark.asyncio
async def test_resolved_unknown_allows_fresh_merge_of_same_head(live_merge, monkeypatch):
    import json

    from app import merge_test_gate as gate
    from app.routes.merge_operations import resolve_merge_operation

    repo = live_merge["repo"]
    worker = live_merge["worktree"]
    operations = live_merge["operations"]
    _commit(worker.path, "Work to retry", "work.txt")
    worker_head = _git("rev-parse", "HEAD", cwd=worker.path)
    target_before = _git("rev-parse", "main", cwd=repo)

    def interrupted_gate(*_args, **_kwargs):
        raise RuntimeError("synthetic interruption before Git mutation")

    first_id = str(uuid.uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(gate, "evaluate_test_gate", interrupted_gate)
        first, _ = await _merge(operations, first_id, str(repo))
    assert first["operation_state"] == "UNKNOWN", first
    assert _git("rev-parse", "main", cwd=repo) == target_before

    blocked_id = str(uuid.uuid4())
    blocked, _ = await _merge(operations, blocked_id, str(repo))
    assert blocked["operation_id"] == first_id
    assert blocked["next_action"]["code"] == "RESOLVE_BLOCKING_OPERATION"
    assert operations.get_operation_record(blocked_id) is None

    response = await resolve_merge_operation(first_id, {"reason": "Verified main did not move"})
    assert response.status_code == 200
    resolved = json.loads(response.body)["result"]
    assert resolved["operation_state"] == "UNKNOWN"
    assert resolved["resolution"]["reason"] == "Verified main did not move"
    replay, status = await _merge(operations, first_id, str(repo))
    assert status == 200
    assert replay == resolved
    assert _git("rev-parse", "HEAD", cwd=worker.path) == worker_head
    assert _git("rev-parse", "main", cwd=repo) == target_before

    fresh_id = str(uuid.uuid4())
    retried, status = await _merge(operations, fresh_id, str(repo))
    assert status == 202
    assert retried["operation_id"] == fresh_id
    assert retried["operation_state"] == "SUCCEEDED", retried
    assert retried["git"]["worker_head"] == worker_head
    assert operations.get_operation_result(first_id) == resolved
    assert _git("show", "main:work.txt", cwd=repo) == "Work to retry"
