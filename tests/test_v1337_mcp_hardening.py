"""MCP wire contracts and read-only lifecycle preflights for V-1337."""
import json
import sqlite3
import subprocess
import threading
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db, manager, mcp_stdio as m
from app.routes import sessions


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "LOOP_DETECT_ENABLED", False)
    mock = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(m, "_api", mock)
    return mock


async def call(tool, args, deferred):
    if deferred:
        return await m.mcp.call_tool("orchestra_tool_call", {"tool": tool, "arguments": args})
    return await m.mcp.call_tool(tool, args)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("tool", ["set_worker_owned_dirs", "spawn_worker"])
async def test_owned_dirs_wire(api, tool, deferred):
    args = {"name": "worker"}
    if tool == "spawn_worker":
        args.update(task="job", repo_path="/repo", model="hubsol")
        # Stop after create so the test observes exactly the HTTP boundary.
        api.side_effect = m.ApiToolError(code="quota", message="no capacity", status=429)
    for value in (["src"], '["src"]', []):
        result = await call(tool, dict(args, owned_dirs=value), deferred)
        assert api.await_args.kwargs["json"]["owned_dirs"] == ([] if value == [] else ["src"])
        assert result.isError == (tool == "spawn_worker")
    api.reset_mock()
    for value in ("invalid", "{}", [17], "[false]"):
        result = await call(tool, dict(args, owned_dirs=value), deferred)
        assert result.isError
        if isinstance(value, str) and value == "invalid":
            assert '["app", "tests"]' in result.structuredContent["error"]["message"]
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,method", [("temp_rule_update", "PUT"), ("temp_rule_remove", "DELETE")])
@pytest.mark.parametrize("deferred", [False, True])
async def test_rule_alias(api, tool, method, deferred):
    api.return_value = {"id": "r", "expires_at": ""}
    for args in ({"id": "r"}, {"rule_id": "r"}, {"id": "r", "rule_id": "r"}):
        assert not (await call(tool, args, deferred)).isError
        assert api.await_args.args == (method, "/api/temp-rules/r")
    api.reset_mock()
    assert (await call(tool, {"id": "a", "rule_id": "b"}, deferred)).isError
    api.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", ["", "other"])
async def test_send_legacy_success_includes_generated_id(api, parent):
    api.return_value = {"parent_name": parent}
    text = await m.send_message("peer", "hello")
    used = api.await_args.kwargs["json"]["delivery_id"]
    assert str(uuid.UUID(used)) == used and used in text


@pytest.mark.asyncio
async def test_archive_unknown(api):
    api.side_effect = m.ApiToolError(code="transport_timeout", message="ReadTimeout", outcome_unknown=True)
    result = await call("kill_worker", {"name": "peer"}, True)
    assert api.await_args.kwargs["timeout"] == 90
    assert api.await_args.kwargs["params"]["force"] == "false"
    error = result.structuredContent["error"]
    assert error["outcome_unknown"] and 'get_worker_info(name="peer")' in error["message"]


@pytest.mark.asyncio
async def test_archive_route_logs_preflight_and_removal(monkeypatch, caplog):
    import logging
    worker = SimpleNamespace(loaded=False, id="sid", scope="s", worktree_path="")
    remove = AsyncMock()
    monkeypatch.setattr(sessions.manager, "get_by_name", lambda *_: worker)
    monkeypatch.setattr(sessions.manager, "_live_children", lambda *_: [])
    monkeypatch.setattr(sessions.manager, "remove", remove)
    with caplog.at_level(logging.INFO, logger="orchestra.sessions"):
        assert await sessions.delete_session("peer", "s") == {"ok": True}
    remove.assert_awaited_once_with("sid", force=False)
    assert "preflight_seconds=" in caplog.text and "removal_seconds=" in caplog.text


@pytest.mark.asyncio
async def test_wip_no_review_uses_checkout_and_offloads_git(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-b", "main")
    git("-c", "user.name=test", "-c", "user.email=t@example.org", "commit", "--allow-empty", "-m", "root")
    wt = tmp_path / "worker"
    git("worktree", "add", "-b", "worker", str(wt))
    head = git("rev-parse", "HEAD")
    shared = repo / ".orchestra/private"
    shared.mkdir(parents=True)
    (wt / ".orchestra").mkdir()
    (wt / ".orchestra/private").symlink_to(shared, target_is_directory=True)
    found = SimpleNamespace(id="w-1", worktree_path=str(wt), base_branch="main",
                            to_dict=lambda: {"status": "waiting"})
    monkeypatch.setattr(sessions.manager, "get_by_name", lambda *_: found)
    monkeypatch.setattr(sessions.manager, "lifecycle_quarantine", lambda *_: None)
    monkeypatch.setattr("app.work_review.assignment", lambda *_: None)
    main_thread = threading.get_ident()
    run = subprocess.run
    def bounded(*args, **kwargs):
        assert threading.get_ident() != main_thread and 0 < kwargs["timeout"] <= 5
        return run(*args, **kwargs)
    monkeypatch.setattr(subprocess, "run", bounded)
    # 1. Clean target & worker
    result = await sessions.session_wip("w", "s")
    r = result["readiness"]
    assert result["worker_head"] == r["worker_head"] == r["target_head"] == head
    assert r["worker_status"] == "waiting"
    assert r["worker_dirty"] is False and r["target_dirty"] is False
    assert r["target_unrelated_dirty_count"] == 0
    assert "FINISH_WAIT_THEN_NEW_OPERATION" in r["recovery_codes"]
    assert "CLEAN_TARGET_THEN_NEW_OPERATION" not in r["recovery_codes"]

    # 2. Non-overlapping dirty file in target does NOT flag target_dirty
    (repo / "target-only").touch()
    (wt / "worker-only").touch()
    result = await sessions.session_wip("w", "s")
    r = result["readiness"]
    assert r["worker_dirty"] is True and r["target_dirty"] is False
    assert r["target_unrelated_dirty_count"] == 1
    assert "COMMIT_WORKER_THEN_NEW_OPERATION" in r["recovery_codes"]
    assert "CLEAN_TARGET_THEN_NEW_OPERATION" not in r["recovery_codes"]

    # 3. Overlapping dirty file in target DOES flag target_dirty + CLEAN_TARGET_THEN_NEW_OPERATION
    (wt / "worker-only").unlink()
    (wt / "overlap.txt").write_text("worker change\n")
    run(["git", "-C", str(wt), "add", "overlap.txt"], text=True, capture_output=True, check=True)
    run(
        ["git", "-C", str(wt), "-c", "user.name=test", "-c", "user.email=t@example.org",
         "commit", "-m", "worker overlap"],
        text=True, capture_output=True, check=True,
    )
    worker_head = run(
        ["git", "-C", str(wt), "rev-parse", "HEAD"], text=True, capture_output=True, check=True,
    ).stdout.strip()
    (repo / "overlap.txt").write_text("target dirty\n")
    result = await sessions.session_wip("w", "s")
    r = result["readiness"]
    assert result["worker_head"] == r["worker_head"] == worker_head
    assert r["target_head"] == head
    assert r["worker_dirty"] is False and r["target_dirty"] is True
    assert r["target_unrelated_dirty_count"] == 1
    assert "CLEAN_TARGET_THEN_NEW_OPERATION" in r["recovery_codes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_scope", [False, True])
async def test_spawn_conflicts_scoped(monkeypatch, same_scope, tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""CREATE TABLE tm_tasks(id,project_id,worker_session_id,acceptance_command);
        CREATE TABLE sessions(id,name,status,scope);
        INSERT INTO tm_tasks VALUES(7,2,'other-id','');""")
    conn.execute("INSERT INTO sessions VALUES('other-id','holder','running',?)",
                 ("project" if same_scope else "another",))
    monkeypatch.setattr(db, "_conn", lambda: nullcontext(conn))
    identity = dict(id=7, project_id=2, par_number=3)
    with pytest.raises(manager.SpawnConflict) as caught:
        manager._check_spawn_task_owner(identity, "project")
    monkeypatch.setattr("app.routes.system._is_safe_path", lambda *_: True)
    for error in (caught.value, manager._name_conflict("peer", {"name": "peer", "status": "idle"})):
        monkeypatch.setattr(sessions.manager, "create_session", AsyncMock(side_effect=error))
        response = await sessions.create_session(sessions.CreateSessionRequest(name="peer", cwd=str(tmp_path)))
        body = json.loads(response.body)
        assert response.status_code == 409
        action = body["result"]["next_action"]
        if error is caught.value:
            assert action["tool"] == "task_create"
            if same_scope:
                assert body["result"]["existing_worker"] == {"name": "holder", "status": "running"}
            else:
                assert "holder" not in response.body.decode()
        else:
            assert action["arguments"] == {"to": "peer"}
            assert body["result"]["existing_worker"]["status"] == "idle"
    conn.close()


@pytest.mark.asyncio
async def test_spawn_different_delivery_surfaces_conflict_after_resume(api):
    conflict = manager._name_conflict("peer", {"name": "peer", "status": "idle"})
    api.side_effect = [
        m.ApiToolError(code="WORKER_NAME_IN_USE", message=str(conflict),
                       status=409, result=conflict.result),
        m.ApiToolError(code="SPAWN_DELIVERY_ID_MISMATCH", message="different intent", status=409),
    ]
    result = await call("spawn_worker", dict(name="peer", task="job", repo_path="/repo",
                                             model="hubsol"), True)
    assert result.isError and result.structuredContent["result"] == conflict.result
    assert api.await_args_list[1].args[1].endswith("/peer/spawn-resume")


@pytest.mark.asyncio
async def test_generated_id_on_ambiguous_send(api):
    api.side_effect = [m.ApiToolError(code="transport_timeout", message="ReadTimeout", outcome_unknown=True),
                       m.ApiToolError(code="connect_error", message="connection lost")]
    result = await call("send_message", {"to": "peer", "message": "test"}, False)
    used = api.await_args_list[0].kwargs["json"]["delivery_id"]
    assert str(uuid.UUID(used)) == used
    assert api.await_args_list[1].args[1].endswith("/" + used)
    assert result.structuredContent["result"]["next_action"]["delivery_id"] == used


@pytest.mark.asyncio
async def test_owned_dirs_schema_lists_native_first(api):
    for name in ("spawn_worker", "set_worker_owned_dirs"):
        contract = await m.mcp.orchestra_tool_describe(name)
        alternatives = contract["inputSchema"]["properties"]["owned_dirs"]["anyOf"]
        assert alternatives[0] == {"items": {"type": "string"}, "type": "array"}


@pytest.mark.asyncio
async def test_git_timeout_preserves_unknown_dirty_state(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    found = SimpleNamespace(id="w-1", worktree_path=str(tmp_path), base_branch="main",
                            to_dict=lambda: {"status": "idle"})
    monkeypatch.setattr(sessions.manager, "get_by_name", lambda *_: found)
    monkeypatch.setattr(sessions.manager, "lifecycle_quarantine", lambda *_: None)
    def timeout(args, **kwargs):
        assert 0 < kwargs["timeout"] <= 5
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    monkeypatch.setattr(subprocess, "run", timeout)
    result = await sessions.session_wip("w", "s")
    assert result["error"]
    readiness = result["readiness"]
    assert readiness["worker_dirty"] is readiness["target_dirty"] is None
    assert readiness["target_unrelated_dirty_count"] is None
    assert readiness["worker_head"] is readiness["target_head"] is None
    assert "RECHECK_WIP" in readiness["recovery_codes"]


@pytest.mark.asyncio
async def test_omitting_ownership_cannot_clear_it(api):
    for arguments in ({"name": "worker"}, {"name": "worker", "owned_dirs": None}):
        result = await call("set_worker_owned_dirs", arguments, True)
        assert not result.isError and "unchanged" in result.structuredContent["result"].lower()
    api.assert_not_awaited()
