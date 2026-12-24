"""Receipt-backed retries, projection changes and replay through the public transports."""

import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi import FastAPI

from app import db, mcp_proof, mcp_stdio as mcp, task_verification as verify
from app.routes.task_verification import router
from app.task_runtime import TaskRuntime
from app.task_store import TaskStore
from app.work_review import ReviewBudgetError
from tests.test_task_verification import case, client, git, headers, project, proof, reserve, submitted
from tests.test_verification_budget import database, finish, parallel, request, run, template


def transient(case, reason="timeout", *, submit=True):
    key = reserve(submit)
    case.engine.side_effect = [{**case.engine.return_value, "status": "inconclusive",
                                "reason": reason, "candidate_status": "inconclusive",
                                "exit_code": None, "evidence": "unknown"}]
    verify._execute(key)
    case.engine.side_effect = None
    assert db.review_receipt_get(key)["failure_code"] == reason
    return key


def test_final_slot_retry_is_atomic_and_repeated_failure_still_stops(run):
    finish(db.review_receipt_reserve(request(run, 1)))
    finish(db.review_receipt_reserve(request(run, 2)), "same")
    source = db.review_receipt_reserve(request(run, 3))["receipt_id"]
    assert db.review_receipt_finish(source, dict(status="completed", verdict_value="inconclusive",
                                                failure_code="timeout"))
    with db._conn() as conn:
        conn.execute("UPDATE tm_tasks SET title='renamed', task_revision='r2'")
    args = dict(task_revision="r2", verification_retry_of=source)
    assert db.review_receipt_reserve(request(run, 3, task_revision="r2"))["receipt_id"] == source
    retries = parallel(db.review_receipt_reserve, request(run, 3, **args), request(run, 3, **args))
    assert {row["replayed"] for row in retries} == {True, False}
    assert retries[0]["receipt_id"] == retries[1]["receipt_id"] != source
    finish(retries[0], "same")
    assert db.review_receipt_reserve(request(run, 3, **args))["replayed"]
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 4, task_revision="r2"))
    assert error.value.code == "repeated_failure"


def test_raw_receipt_cannot_claim_a_revalidated_projection(run):
    source = db.review_receipt_reserve(request(run))["receipt_id"]
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE tm_tasks SET task_revision='r2'")
        with pytest.raises(ValueError, match="active verification transaction"):
            db.review_receipt_finish(source, dict(status="completed", verdict_value="passed"),
                                     connection=conn, verified_task_revision="r2")
    assert db.review_receipt_get(source)["status"] == "requested"


def test_busy_rollback_and_concurrent_retry_leave_two_slots(case, monkeypatch):
    source = transient(case)
    with monkeypatch.context() as busy:
        busy.setattr(verify, "HOST_LIMIT", 0)
        with pytest.raises(verify.Refused, match="verification_host_busy"):
            verify._admit("parent", "worker", True, source)
    attempts = parallel(lambda key: verify._admit("parent", "worker", True, key), source, source)
    assert sorted(created for _, created in attempts) == [False, True]
    key = attempts[0][0]["operation_id"]
    assert key == attempts[1][0]["operation_id"] != source
    verify._execute(key)
    for i in range(2):
        git(case.repo, "commit", "--allow-empty", "-m", f"same tree {i}")
        case.engine.return_value["worker_head"] = git(case.repo, "rev-parse", "HEAD")
        verify._execute(reserve(True))
    git(case.repo, "commit", "--allow-empty", "-m", "fourth candidate")
    with pytest.raises(ReviewBudgetError) as error:
        reserve(True)
    assert error.value.code == "review_budget_exhausted"
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_verifications").fetchone()[0] == 4
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_repeated_failure_also_blocks_unused_retry(run):
    source = db.review_receipt_reserve(request(run, 1))["receipt_id"]
    assert db.review_receipt_finish(source, dict(status="completed", verdict_value="inconclusive",
                                                failure_code="snapshot_failed"))
    for head in (2, 3):
        finish(db.review_receipt_reserve(request(run, head)), "same")
    with pytest.raises(ReviewBudgetError) as error:
        db.review_receipt_reserve(request(run, 1, verification_retry_of=source))
    assert error.value.code == "repeated_failure"


def test_title_edits_during_and_after_execution_preserve_proof(case, tmp_path, monkeypatch):
    root = tmp_path / "store"
    records = root / "projects" / "project" / "tasks"
    records.mkdir(parents=True)
    git(root, "init", "-b", "main")
    (root / "task-store.json").write_text(json.dumps({"schema_version": 2}))
    record = dict(schema_version=2, id=case.record["id"], project_id="project", origin="V", number=1,
                  title="original", description="", priority=2, status="in_progress", assignee="", price_rub=0,
                  acceptance=case.contract, git_commits=[], evidence_refs=[], tags=[], completed_at=None,
                  created_at="now", updated_at="now", creation_key="seed", creation_fingerprint="fixture")
    path = records / (record["id"] + ".json")

    def rename(title):
        path.write_text(json.dumps({**record, "title": title}))
        git(root, "add", ".")
        git(root, "commit", "-m", title)
        return case.engine.return_value

    rename("first")
    runtime = TaskRuntime(TaskStore(root, origin="V"), db.DB_PATH)
    monkeypatch.setattr(verify, "active_runtime", lambda: runtime)
    key = reserve(True)
    original_revision = db.review_receipt_get(key)["task_revision"]
    case.engine.side_effect = lambda **kwargs: rename("during")
    verify._execute(key)
    rename("after")
    assert reserve(True) == key
    assert verify.read("parent", key)["result"]["status"] == "passed"
    assert proof(case, key)["receipt_id"] == case.run["receipt_id"]
    assert submitted(case)["receipt_id"] == key
    assert runtime.store.get("project", "V-1")["revision"] != original_revision
    assert db.review_receipt_get(key)["task_revision"] == original_revision
    case.engine.assert_called_once()


@pytest.mark.parametrize("reason", ["timeout", "snapshot_failed"])
@pytest.mark.asyncio
async def test_http_and_mcp_retry_replay_after_lost_response(case, reason, monkeypatch):
    source = transient(case, reason)
    path = "/api/task-verifications"
    payload = {"worker": "worker", "submit": True, "retry_of": source}
    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(mcp, "_transport_options", lambda _: {"transport": httpx.ASGITransport(app=app)})
    monkeypatch.setattr(mcp, "ORCHESTRA_URL", "http://test.invalid")
    monkeypatch.setattr(mcp, "_INTERNAL_TOKEN", "synthetic")
    monkeypatch.setattr(mcp, "_MCP_PROOF", mcp_proof.issue_mcp_proof("parent"))
    monkeypatch.setattr(mcp, "SESSION_ID", "parent")
    started, release = Event(), Event()

    def hold(**kwargs):
        started.set()
        assert release.wait(5)
        return case.engine.return_value

    case.engine.side_effect = hold
    retry = dict(worker="worker", submit=True, operation_id=f"retry:{source}")
    async with client() as api:
        assert reserve(True) == source
        for bad in ("", True, "retry:" + source):
            response = await api.post(path, headers=headers("parent"), json={**payload, "retry_of": bad})
            assert response.status_code == 422
        for actor in ("worker", "stranger"):
            assert (await api.post(path, headers=headers(actor), json=payload)).status_code == 403
        assert (await api.post(path, headers=headers("worker"), json={"retry_of": source})).status_code == 409
        with pytest.raises(mcp.ToolError):
            await mcp.verify_task(operation_id="retry:")
        try:
            first = await api.post(path, headers=headers("parent"), json=payload)
            assert first.status_code == 200 and not first.json()["cached"]
            assert await asyncio.to_thread(started.wait, 3)
            replay = json.loads(await mcp.verify_task(**retry))
            key = replay["operation_id"]
            assert replay["cached"] and first.json()["operation_id"] == key != source
            assert reserve(True) == key
        finally:
            release.set()
            await asyncio.gather(*verify._RUNNING)
        db.init_db()
        assert json.loads(await mcp.verify_task(**retry))["operation_id"] == key
        assert json.loads(await mcp.verify_task(operation_id=key))["result"]["status"] == "passed"
        assert json.loads(await mcp.verify_task(operation_id=source))["result"]["reason"] == reason
        assert proof(case, key)["receipt_id"] == case.run["receipt_id"]
        assert submitted(case)["receipt_id"] == key
        with db._conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM task_verifications").fetchone()[0] == 2
        assert case.engine.call_count == 2


@pytest.mark.parametrize("interrupted", [False, True])
def test_retry_itself_cannot_be_retried_even_after_restart_or_edit(case, interrupted):
    source = transient(case, submit=False)
    retry, created = verify._admit("worker", "", False, source)
    assert created
    key = retry["operation_id"]
    if interrupted:
        verify._recover()
    else:
        assert transient(case, "snapshot_failed", submit=False) == key
    case.record["revision"] = "b" * 64
    project(case.record)
    assert reserve() == key
    replay, created = verify._admit("worker", "", False, source)
    assert not created and replay["operation_id"] == key
    with pytest.raises(ReviewBudgetError) as error:
        verify._admit("worker", "", False, key)
    assert error.value.code == "verification_retry_unavailable"


@pytest.mark.parametrize("drift", ["head", "contract", "run", "parent", "dirty"])
def test_explicit_retry_never_moves_to_a_different_subject(case, drift):
    source = transient(case)
    if drift == "head":
        git(case.repo, "commit", "--allow-empty", "-m", "new commit, identical tree")
    elif drift == "contract":
        case.contract["command"] += " -v"
        project(case.record)
    elif drift == "run":
        db.task_run_receipt_finish(session_id="worker", task_id="V-1", status="interrupted",
                                   prompt_template_end="")
        db.task_run_receipt_open(session_id="worker", worker_name="worker", task_id="V-1",
                                 scope=case.scope, task_stable_id=case.record["id"], task_snapshot_ref="new")
    elif drift == "parent":
        with db._conn() as conn:
            conn.execute("UPDATE sessions SET parent_id='stranger' WHERE id='worker'")
    else:
        (case.repo / "dirty").touch()
    with pytest.raises(verify.Refused):
        verify._admit("stranger" if drift == "parent" else "parent", "worker", True, source)
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_verifications").fetchone()[0] == 1
    if drift == "head":
        assert reserve(True) != source


@pytest.mark.parametrize("reason", ["runner_error", "candidate_inconclusive", "base_inconclusive", ""])
def test_only_transient_inconclusive_qualifies(case, reason):
    source = transient(case, reason) if reason else reserve(True)
    if not reason:
        verify._execute(source)
    with pytest.raises(ReviewBudgetError):
        verify._admit("parent", "worker", True, source)
    assert reserve(True) == source
    case.engine.assert_called_once()
