"""Offline assignment, durable verification, evidence and transport contracts."""

import asyncio
from contextlib import nullcontext
import json
import subprocess
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from app import db, mailbox, mcp_proof, task_verification as verify
from app.routes.task_verification import router
from app.work_review import ReviewBudgetError


def git(path, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=path, text=True, capture_output=True, check=True, timeout=5,
    ).stdout.strip()


def project(record):
    contract = record["acceptance"]
    oracle = {k: v for k, v in contract.items() if k != "command"}
    with db._conn() as conn:
        conn.execute("""UPDATE tm_tasks SET task_revision=?,acceptance_command=?,
                        acceptance_oracle_json=? WHERE stable_id=?""",
                     (record["revision"], contract["command"], json.dumps(oracle), record["id"]))


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic")
    db.init_db()
    db.init_db()  # existing-version migration must also preserve the operation ledger
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=topic")
    (repo / "test_check.py").write_text("from feature import value\ndef test_value(): assert value == 2\n")
    (repo / "feature.py").write_text("value = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "feature.py").write_text("value = 2\n")
    git(repo, "commit", "-am", "candidate")
    head = git(repo, "rev-parse", "HEAD")
    scope = str(repo)
    acceptance = dict(
        version=2, revision=1, env="default", base_sha=base, criterion="check",
        command=".venv/bin/pytest -q test_check.py", manifest_paths=["test_check.py"], required=False,
        absent_at_base=[], pinned_inputs={"test_check.py": git(repo, "rev-parse", "HEAD:test_check.py")},
        updated_by=dict(session_id="parent", role="orchestrator", scope=scope, name="parent"),
    )
    record = dict(id=str(uuid4()), revision="a" * 64, acceptance=acceptance, status="in_progress")
    with db._conn() as conn:
        conn.execute("""INSERT INTO tm_projects(id,name,canonical_id,scope,created_at)
                        VALUES ('p','p','project',?,'now')""", (scope,))
        conn.execute("""INSERT INTO tm_tasks(project_id,stable_id,par_number,ref_prefix,title,
                        status,worker_session_id,created_at,updated_at)
                        VALUES ('p',?,1,'V','test','in_progress','worker','now','now')""", (record["id"],))
        for name in ("worker", "other", "parent", "stranger", "foreign"):
            parent = name in {"parent", "stranger", "foreign"}
            conn.execute("""INSERT INTO sessions(id,name,scope,cwd,model,status,worktree_path,
                            branch,task_id,role,is_orchestrator,parent_id,created_at)
                            VALUES(?,?,?,'','synthetic','idle',?,'topic','V-1',?,?,?,'now')""",
                         (name, name, scope if name != "foreign" else str(tmp_path), scope,
                          "orchestrator" if parent else "worker", int(parent), "" if parent else "parent"))
    project(record)
    run = db.task_run_receipt_open(
        session_id="worker", worker_name="worker", task_id="V-1", scope=scope,
        task_stable_id=record["id"], task_snapshot_ref="snapshot",
    )
    runtime = SimpleNamespace(operation=nullcontext, store=SimpleNamespace(get=Mock(return_value=record)))
    monkeypatch.setattr(verify, "active_runtime", lambda: runtime)
    monkeypatch.setattr(verify, "_enabled", lambda: True)
    engine = Mock(return_value=dict(
        status="passed", reason="", candidate_status="passed", base_status="failed",
        provenance="pinned", evidence="red_green", worker_head=head, base_sha=base,
        raw="never return this", exit_code=0, base_exit_code=1,
    ))
    monkeypatch.setattr(verify, "_evaluate", engine)
    wake = AsyncMock()
    monkeypatch.setattr(mailbox, "wake_recipient", wake)
    return SimpleNamespace(repo=repo, scope=scope, record=record, engine=engine, wake=wake,
                           run=run, head=head, contract=acceptance)


def headers(actor):
    return {"Authorization": "Bearer synthetic", "X-Orchestra-Session-Id": actor,
            mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(actor)}


def client():
    app = FastAPI()
    app.include_router(router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def proof(case, key):
    with verify.active_runtime().operation(), db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = dict(conn.execute("SELECT * FROM tm_tasks").fetchone())
        return verify.verified_run(conn, task, "parent", case.scope, key)


def reserve(submit=False):
    return verify._admit("parent" if submit else "worker", "worker", submit)[0]["operation_id"]


def submitted(case, **overrides):
    from app.tm import merge_contract

    with verify.active_runtime().operation(), db._conn() as conn:
        conn.execute("BEGIN")
        task = dict(conn.execute("SELECT * FROM tm_tasks").fetchone())
        fields = dict(scope=case.scope, task_stable_id=task["stable_id"],
                      task_run_id=case.run["receipt_id"], worker_session_id="worker",
                      parent_session_id="parent", contract=merge_contract(task), worker_head=case.head)
        return verify.submitted_gate(connection=conn, **{**fields, **overrides})


def test_pinned_oracle_in_disposable_git_repository(case, monkeypatch, tmp_path):
    from app.goal_oracle import evaluate_candidate
    from app.task_runtime import TaskRuntime
    from app.task_store import TaskStore

    # Read a synthetic pre-existing Git record without activating the v2 writer.
    root = tmp_path / "store"
    records = root / "projects" / "project" / "tasks"
    records.mkdir(parents=True)
    git(root, "init", "--initial-branch=main")
    (root / "task-store.json").write_text(json.dumps({"schema_version": 2}))
    record = dict(
        schema_version=2, id=case.record["id"], project_id="project", origin="V", number=1,
        title="check", description="", priority=2, status="in_progress", assignee="", price_rub=0,
        acceptance=case.contract, git_commits=[], evidence_refs=[], tags=[], completed_at=None,
        created_at="now", updated_at="now", creation_key="seed", creation_fingerprint="fixture",
    )
    (records / (record["id"] + ".json")).write_text(json.dumps(record))
    git(root, "add", ".")
    git(root, "commit", "-m", "fixture")
    runtime = TaskRuntime(TaskStore(root, origin="V"), db.DB_PATH)
    monkeypatch.setattr(verify, "active_runtime", lambda: runtime)
    monkeypatch.setattr(verify, "_evaluate", evaluate_candidate)
    key = reserve(True)
    assert verify._execute(key) == [("parent", case.scope)]
    result = verify.read("parent", key)["result"]
    assert result["evidence"] == "red_green" and result["provenance"] == "pinned"
    assert proof(case, key)["receipt_id"] == case.run["receipt_id"]
    pinned = submitted(case)
    assert pinned["independent"] and pinned["receipt_id"] == key
    assert pinned["tree_id"] == git(case.repo, "rev-parse", "HEAD^{tree}")
    assert pinned["merge_contract"]["digest"] != pinned["contract_digest"]
    assert reserve(True) == key
    with db._conn() as conn:
        conn.execute("UPDATE tm_tasks SET acceptance_command='tampered'")
    assert verify.read("parent", key)["stale"]
    assert submitted(case) is None
    with pytest.raises(verify.Refused):
        proof(case, key)


@pytest.mark.asyncio
async def test_proof_and_scope_required_even_for_status(case):
    path = "/api/task-verifications"
    key = reserve()
    async with client() as api:
        for actor in ("other", "stranger", "foreign"):
            assert (await api.post(path, headers=headers(actor), json={"worker": "worker"})).status_code == 403
            assert (await api.get(f"{path}/{key}", headers=headers(actor))).status_code == 403
        for bad in ({}, {**headers("worker"), mcp_proof.PROOF_HEADER: ""},
                    {**headers("parent"), "X-Orchestra-Session-Id": "worker"},
                    {**headers("worker"), "Authorization": ""}):
            assert (await api.post(path, headers=bad, json={})).status_code == 403
            assert (await api.get(f"{path}/{key}", headers=bad)).status_code == 403
        assert (await api.post(path, headers=headers("worker"), json={"submit": True})).status_code == 403
        for payload in ({"submit": "false"}, {"command": "private text"}, {"scope": "x"}, {"env": {}}):
            response = await api.post(path, headers=headers("worker"), json=payload)
            assert response.status_code == 422 and "private text" not in response.text
        assert (await api.get(f"{path}/{key}", headers=headers("parent"))).status_code == 200
        with db._conn() as conn:
            conn.execute("UPDATE sessions SET status='archived' WHERE id='worker'")
        assert (await api.get(f"{path}/{key}", headers=headers("worker"))).status_code == 403
    case.engine.assert_not_called()


@pytest.mark.asyncio
async def test_short_rpc_coalesces_subscribers_and_rejects_concurrent_gate(case):
    path = "/api/task-verifications"
    started, release = Event(), Event()

    def hold(**kwargs):
        started.set()
        assert release.wait(5)
        return case.engine.return_value

    case.engine.side_effect = hold
    async with client() as api:
        try:
            first = await api.post(path, headers=headers("worker"), json={})
            assert first.status_code == 200 and first.json()["state"] == "requested"
            key = first.json()["operation_id"]
            assert await asyncio.to_thread(started.wait, 3)
            replay, gate = await asyncio.gather(*(
                api.post(path, headers=headers("parent"), json={"worker": "worker", "submit": submit})
                for submit in (False, True)
            ))
            assert replay.json()["operation_id"] == key and replay.json()["cached"]
            assert gate.status_code == 409 and gate.json()["detail"] == "verification_in_progress"
            with db._conn() as conn:
                assert conn.execute("SELECT COUNT(*) FROM review_receipts WHERE mode='gate_verify'").fetchone()[0] == 0
        finally:
            release.set()
            await asyncio.gather(*verify._RUNNING)
        response = await api.get(f"{path}/{key}", headers=headers("worker"))
        assert response.json()["result"]["status"] == "passed"
        assert "never return" not in response.text and "pytest" not in response.text
        assert reserve() == key
        case.engine.assert_called_once_with(acceptance=case.contract, worktree_path=case.scope, worker_head=case.head)
        for name in ("parent", "worker"):
            assert len(mailbox.pending(name, case.scope)) == 1
            case.wake.assert_any_await(name, case.scope)
        with pytest.raises(verify.Refused):
            proof(case, key)
        assert submitted(case) is None


@pytest.mark.parametrize("change", ["dirty", "head", "contract", "task", "closed", "profile"])
def test_check_before_execution_and_after_suspended_oracle(case, change):
    key = reserve(True)

    def drift(**kwargs):
        if change == "dirty":
            (case.repo / "untracked").touch()
        elif change == "head":
            git(case.repo, "commit", "--allow-empty", "-m", "same tree different commit")
        elif change == "closed":
            with db._conn() as conn:
                conn.execute("UPDATE review_receipts SET status='interrupted' WHERE subject_kind='task_run'")
        else:
            if change == "task":
                case.record["revision"] = "b" * 64
            elif change == "contract":
                case.contract["criterion"] = "changed"
            else:
                case.contract["env"] = "other"
            project(case.record)
        return case.engine.return_value

    case.engine.side_effect = drift
    verify._execute(key)
    assert db.review_receipt_get(key)["status"] == "interrupted"
    with pytest.raises(ValueError):
        proof(case, key)
    if change in {"head", "task", "contract"}:
        assert reserve(True) != key
    elif change in {"dirty", "profile", "closed"}:
        with pytest.raises(verify.Refused):
            reserve()


def test_preflight_refuses_changed_head_and_bad_contract(case, monkeypatch):
    key = reserve()
    git(case.repo, "commit", "--allow-empty", "-m", "next")
    verify._execute(key)
    case.engine.assert_not_called()
    assert db.review_receipt_get(key)["status"] == "interrupted"
    case.contract["absent_at_base"] = ["../escape"]
    project(case.record)
    with pytest.raises(ValueError):
        reserve()
    monkeypatch.setattr(verify, "_enabled", lambda: False)
    with pytest.raises(verify.Refused, match="verification_disabled"):
        reserve()


@pytest.mark.parametrize("signature", ["same", "different", "missing", "malformed"])
def test_gate_failures_charge_once_and_advisory_remains_separate(case, signature):
    case.engine.return_value.update(status="failed", candidate_status="failed", base_status="skipped",
                                    reason="candidate_failed", evidence="unknown",
                                    exit_code=1, base_exit_code=None)
    for i in range(2):
        digest = {"same": "a" * 64, "different": str(i + 1) * 64, "malformed": "untrusted"}.get(signature)
        if digest:
            case.engine.return_value["failure_signature"] = digest
        key = reserve(True)
        verify._execute(key)
        receipt = db.review_receipt_get(key)
        assert receipt["verdict_value"] == "failed"
        assert receipt["failure_signature"] == (digest if signature in {"same", "different"} else "")
        assert key == reserve(True)
        (case.repo / "feature.py").write_text(f"value = {i + 3}\n")
        git(case.repo, "commit", "-am", "revision")
        case.engine.return_value["worker_head"] = git(case.repo, "rev-parse", "HEAD")
    assert reserve() != key
    verify._recover()
    if signature == "same":
        with pytest.raises(ReviewBudgetError) as refusal:
            reserve(True)
        assert refusal.value.code == "repeated_failure"
    else:
        assert reserve(True) != key
    assert case.engine.call_count == 2


@pytest.mark.asyncio
async def test_runner_and_delivery_errors_leave_one_durable_notice(case):
    case.engine.side_effect = RuntimeError("never return this")
    case.wake.side_effect = RuntimeError("delivery offline")
    response = await verify.start("worker")
    await asyncio.gather(*verify._RUNNING)
    key = response["operation_id"]
    status = verify.read("worker", key)
    assert status["state"] == "interrupted" and status["result"]["status"] == "inconclusive"
    assert "never return" not in json.dumps(status)
    await verify.restore()
    assert len(mailbox.pending("worker", case.scope)) == 1
    case.engine.assert_called_once()


@pytest.mark.parametrize("variant", ["independent", "invariant", "authored", "collection", "unbound"])
def test_only_independent_pinned_current_evidence_can_close(case, variant):
    result = case.engine.return_value
    if variant == "invariant":
        result.update(evidence="invariant", base_status="passed", base_exit_code=0)
    elif variant == "authored":
        case.contract["absent_at_base"] = ["new.py"]
        project(case.record)
        result["provenance"] = "author_tested"
    elif variant == "collection":
        result["evidence"] = "red_at_collection"
    elif variant == "unbound":
        result["worker_head"] = "0" * 40
    key = reserve(True)
    assert submitted(case) is None
    verify._execute(key)
    gate = submitted(case)
    if variant == "independent":
        assert gate["independent"]
        assert proof(case, key)["receipt_id"] == case.run["receipt_id"]
        git(case.repo, "commit", "--allow-empty", "-m", "changed")
        status = verify.read("parent", key)
        assert status["stale"] and "result" not in status
        assert submitted(case) is None
    elif variant in {"authored", "invariant"}:
        assert gate["receipt_id"] == key and not gate["independent"]
    else:
        assert gate is None
    with pytest.raises(ValueError):
        proof(case, key)


def test_merge_lookup_pins_exact_parent_assignment_and_contract(case):
    key = reserve(True)
    verify._execute(key)
    pinned = submitted(case)
    assert pinned == submitted(case)
    for field in ("scope", "task_stable_id", "task_run_id", "worker_session_id",
                  "parent_session_id", "worker_head"):
        assert submitted(case, **{field: "different"}) is None
    for drift in ({"revision": 2}, {"digest": pinned["contract_digest"]}):
        assert submitted(case, contract={**pinned["merge_contract"], **drift}) is None
    (case.repo / "dirty").touch()
    assert submitted(case) is None
    git(case.repo, "add", "dirty")
    git(case.repo, "commit", "-m", "new candidate")
    assert submitted(case) is None


def test_same_parent_name_cannot_inherit_submission(case):
    key = reserve(True)
    verify._execute(key)
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET id='replacement' WHERE id='parent'")
        conn.execute("UPDATE sessions SET parent_id='replacement' WHERE id='worker'")
    assert submitted(case) is None
    assert submitted(case, parent_session_id="replacement") is None


@pytest.mark.asyncio
async def test_restart_finishes_once_without_replay_and_releases_capacity(case, monkeypatch):
    monkeypatch.setattr(verify, "HOST_LIMIT", 1)
    key = reserve()
    second = {**case.record, "id": str(uuid4())}
    verify.active_runtime().store.get.side_effect = lambda _, ref: second if ref == "V-2" else case.record
    with db._conn() as conn:
        conn.execute("UPDATE sessions SET task_id='V-2' WHERE id='other'")
        conn.execute("""INSERT INTO tm_tasks(project_id,stable_id,par_number,ref_prefix,title,
                        status,worker_session_id,created_at,updated_at)
                        VALUES ('p',?,2,'V','test','in_progress','other','now','now')""", (second["id"],))
    project(second)
    db.task_run_receipt_open(session_id="other", worker_name="other", task_id="V-2", scope=case.scope,
                             task_stable_id=second["id"], task_snapshot_ref="other")
    with pytest.raises(verify.Refused, match="verification_host_busy"):
        verify._admit("other", "", False)
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM review_receipts WHERE mode='advisory_check'").fetchone()[0] == 1
    await verify.restore()
    await asyncio.gather(*verify._RUNNING)
    await verify.restore()
    verify._execute(key)
    case.engine.assert_not_called()
    case.wake.assert_awaited_once_with("worker", case.scope)
    assert len(mailbox.pending("worker", case.scope)) == 1
    assert verify.read("worker", key)["result"] == {"status": "inconclusive", "reason": "restart"}
    assert verify._admit("other", "", False)[1]


@pytest.mark.asyncio
async def test_mcp_deferred_worker_access_and_no_command(monkeypatch):
    from app import mcp_stdio as m
    monkeypatch.setattr(m, "ROLE", "worker")
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    api = AsyncMock(return_value={"state": "requested"})
    monkeypatch.setattr(m, "_api", api)
    tools = {t.name: t for t in await m.mcp.list_tools()}
    assert "verify_task" in tools["orchestra_tool_call"].description
    assert set(m.mcp._tool_manager.get_tool("verify_task").parameters["properties"]) == {
        "worker", "operation_id", "submit"}
    result = await m.mcp.call_tool("orchestra_tool_call", {"tool": "verify_task", "arguments": {}})
    assert not result.isError
    api.assert_awaited_once_with("POST", "/api/task-verifications", json={"worker": "", "submit": False})
    await m.verify_task(operation_id="1" * 32)
    api.assert_awaited_with("GET", "/api/task-verifications/" + "1" * 32)
    with pytest.raises(m.ToolError):
        await m.verify_task(operation_id="../other")
