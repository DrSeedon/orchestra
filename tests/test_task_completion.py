"""Non-merge completion against a temporary task repository and SQLite database."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from app import db, mcp_proof, task_completion as completion, tm
from app.routes.tm import router
from app.task_runtime import TaskRuntime, task_runtime_mode
from app.task_store import TaskStore


def row(sql, *args):
    with db._conn() as conn:
        return dict(conn.execute(sql, args).fetchone())


def write(sql, *args):
    with db._conn() as conn:
        conn.execute(sql, args)


def task():
    return row("SELECT * FROM tm_tasks WHERE ref_prefix='V'")


def assignment():
    return row("SELECT * FROM review_receipts WHERE subject_kind='task_run' ORDER BY rowid DESC")


@pytest.fixture
def bound(monkeypatch, tmp_path):
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text("version: 1\nprojects: []\n")
    monkeypatch.setenv("ORCHESTRA_PROJECT_CATALOG", str(catalog))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db()
    scope = str(tmp_path / "project")
    with db._conn() as conn:
        conn.execute("INSERT INTO tm_projects(id,name,scope,created_at,canonical_id) "
                     "VALUES ('local','Project',?,'now','project')", (scope,))
        for sid, role, parent in [("parent", "orchestrator", ""), ("other", "sub-orchestrator", ""),
                                  ("child", "worker", "parent")]:
            conn.execute("INSERT INTO sessions(id,name,scope,cwd,model,status,created_at,role,parent_id) "
                         "VALUES (?,?,?,?,'test','idle','now',?,?)", (sid, sid, scope, scope, role, parent))
    root = tmp_path / "store"
    subprocess.run(["git", "init", "--initial-branch=main", str(root)], check=True, capture_output=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
    store = TaskStore(root, origin="V")
    store.initialize()
    with task_runtime_mode(TaskRuntime(store, db.DB_PATH)) as runtime:
        runtime.create({"canonical_id": "project"}, "Example", request_key="one", evidence_refs=["prior"])
        tm.bind_task_to_session(scope, "child", "V-1")
        yield runtime


@pytest.fixture
def candidate(bound):
    from app import workflow_candidates as candidates

    worker = dict(name="child", session_id="child")
    run = dict(scope=assignment()["scope"], parent_session_id="parent")
    with db._conn() as conn:
        candidates.ensure_schema(conn)
        item = dict(workflow_run_id="workflow", parent_session_id="parent", session_id="child",
                    delivery_id=str(uuid4()), result_sha256="b" * 64,
                    **candidates.assignment(conn, run, worker))
        item["evidence_id"] = candidates.candidate_evidence_id(item)
        conn.execute(f"INSERT INTO candidate_result_receipts ({','.join(item)}) "
                     f"VALUES ({','.join(':' + key for key in item)})", item)
    return item


def close(evidence, outcome="reported", key="request", actor="parent", ref="V-1"):
    return completion.complete_task(ref, outcome, evidence, key, actor_id=actor)


@pytest.mark.parametrize("outcome,status,terminal", [
    ("reported", "done", "completed"),
    ("abandoned", "cancelled", "interrupted"),
    ("superseded", "cancelled", "interrupted"),
])
def test_parent_disposition_without_teardown(bound, outcome, status, terminal):
    evidence = tm.api_get_task("V-1", "local")["task_run_id"]
    result = close(evidence, outcome)
    assert result["outcome"] == outcome and result["status"] == status
    canonical = bound.store.get("project", "V-1")
    assert canonical["status"] == task()["status"] == status
    assert canonical["evidence_refs"] == ["prior", result["operation_id"]]
    assert bool(canonical["completed_at"]) == (status == "done")
    assert task()["worker_session_id"] is None
    assert assignment()["status"] == terminal
    assert assignment()["failure_code"] == (outcome if terminal == "interrupted" else "")
    assert assignment()["terminal_operation_id"] == result["operation_id"]
    assert row("SELECT status FROM sessions WHERE id='child'")["status"] == "idle"
    head = bound.store.head
    db.archive_session("child")
    db.init_db()
    assert close(evidence, outcome) == result
    assert bound.store.head == head
    with pytest.raises(completion.CompletionConflict):
        close(evidence, outcome, key="another")


def test_replay_key_cannot_change_intent_or_actor_scope(bound):
    evidence = assignment()["receipt_id"]
    result = close(evidence)
    for changed in [dict(outcome="superseded"), dict(evidence="other"), dict(actor="other")]:
        with pytest.raises(completion.CompletionConflict):
            close(**{"evidence": evidence, **changed})
    write("UPDATE sessions SET status='archived' WHERE id='parent'")
    with pytest.raises(PermissionError):
        close(evidence)
    assert row("SELECT * FROM task_completions")["operation_id"] == result["operation_id"]


@pytest.mark.parametrize("actor", ["child", "other", "missing"])
def test_worker_and_foreign_parent_denied(bound, actor):
    with pytest.raises(PermissionError):
        close(assignment()["receipt_id"], actor=actor)
    assert task()["status"] == "in_progress"


@pytest.mark.parametrize("change", [
    "UPDATE sessions SET role='orchestrator',parent_id=id WHERE id='child'",
    "UPDATE sessions SET scope=scope || '-foreign' WHERE id='parent'",
    "UPDATE sessions SET disabled_tools='[\"complete_task\"]' WHERE id='parent'",
    "UPDATE sessions SET task_id='V-1' WHERE id='other'",
    "UPDATE sessions SET task_id='V-2' WHERE id='child'",
    "UPDATE sessions SET needs_switch=1 WHERE id='child'",
    "UPDATE sessions SET status='interrupted' WHERE id='parent'",
    "UPDATE review_receipts SET task_stable_id='different'",
    "UPDATE review_receipts SET scope='foreign'",
    "UPDATE review_receipts SET task_snapshot_ref='stale'",
    "INSERT INTO tm_task_reservations SELECT id,'other','complete','child','now' FROM tm_tasks",
])
def test_drift_self_acceptance_and_reservations_fail_closed(bound, change):
    evidence = assignment()["receipt_id"]
    head = bound.store.head
    write(change)
    with pytest.raises((completion.CompletionConflict, PermissionError)):
        close(evidence, actor="child" if "parent_id=id" in change else "parent")
    assert bound.store.head == head
    assert assignment()["status"] == "requested"


def test_repeated_assignment_cannot_reuse_old_evidence(bound):
    previous = assignment()
    with bound.operation(), db._conn() as conn:
        tm.release_session_task_binding(conn, "child")
    tm.bind_task_to_session(previous["scope"], "child", "V-1")
    assert assignment()["receipt_id"] != previous["receipt_id"]
    with pytest.raises(completion.CompletionConflict):
        close(previous["receipt_id"])


def test_same_number_other_origin_and_git_edit_rejected(bound):
    evidence = assignment()["receipt_id"]
    bound.store.origin = ""
    bound.create({"canonical_id": "project"}, "Other", request_key="other")
    with pytest.raises(completion.CompletionConflict):
        close(evidence, ref="1")
    bound.store.update("project", "V-1", expected_revision=task()["task_revision"], title="Revised")
    with pytest.raises(completion.CompletionConflict):
        close(evidence)
    assert task()["status"] == "in_progress"


def test_one_result_for_concurrent_requests(bound):
    evidence = assignment()["receipt_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(close, (evidence, evidence))
    assert a == b
    assert row("SELECT COUNT(*) AS n FROM task_completions")["n"] == 1
    assert len(bound.store.get("project", "V-1")["evidence_refs"]) == 2


@pytest.mark.parametrize("stage", ["before_git", "after_git", "after_receipt"])
def test_recover_same_key_after_failure(bound, monkeypatch, stage):
    evidence = assignment()["receipt_id"]
    head = bound.store.head
    with monkeypatch.context() as patch:
        target, method = {
            "before_git": (bound.store, "update"),
            "after_git": (bound, "project"),
            "after_receipt": (completion, "_finish"),
        }[stage]
        original = getattr(target, method)

        def fail(*args, **kwargs):
            if stage == "after_receipt":
                original(*args, **kwargs)
            raise OSError("lost acknowledgement")

        patch.setattr(target, method, fail)
        with pytest.raises(OSError):
            close(evidence)
    pending = row("SELECT * FROM task_completions")
    assert pending["applied_at"] is None and assignment()["status"] == "requested"
    assert (bound.store.head == head) == (stage == "before_git")
    with pytest.raises(completion.CompletionConflict):
        close(evidence, outcome="abandoned")
    if stage == "after_receipt":
        db.archive_session("child")
    result = close(evidence)
    assert result["operation_id"] == pending["operation_id"]
    assert assignment()["status"] == "completed"
    assert bound.store._git("rev-list", "--count", head + "..HEAD").stdout.strip() == "1"
    assert close(evidence) == result


def test_precommit_retry_cannot_follow_a_new_task_revision(bound, monkeypatch):
    evidence = assignment()["receipt_id"]
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("store unavailable")
        patch.setattr(bound.store, "update", fail)
        with pytest.raises(OSError):
            close(evidence)
    bound.store.update("project", "V-1", expected_revision=task()["task_revision"], title="Changed")
    with pytest.raises(completion.CompletionConflict):
        close(evidence)
    assert assignment()["status"] == "requested"


def test_candidate_after_archive_and_session_retirement(bound, candidate):
    db.archive_session("child")
    interrupted = assignment()
    assert interrupted["failure_code"] == "session_archived"
    assert task()["sync_revision"] == candidate["sync_revision"] + 1
    db.delete_archived_session("child", interrupted["scope"])
    result = close(candidate["evidence_id"])
    assert task()["status"] == "done"
    assert assignment() == interrupted
    assert result["outcome"] == "reported"
    assert close(candidate["evidence_id"]) == result
    assert row("SELECT task_run_id FROM task_completions")["task_run_id"] == interrupted["receipt_id"]


@pytest.mark.parametrize("field", [
    "task_stable_id", "task_id", "task_revision", "task_run_id", "session_id",
    "parent_session_id", "contract_sha256", "result_sha256", "sync_revision",
])
def test_archived_evidence_cannot_cross_bindings(bound, candidate, field):
    db.archive_session("child")
    if field == "result_sha256":
        candidate[field] = "c" * 64  # Valid digest, different result under the same ID.
    else:
        candidate[field] = -1 if field == "sync_revision" else "wrong"
        # Even a well-formed receipt for a different assignment must fail.
        from app.workflow_candidates import candidate_evidence_id
        candidate["evidence_id"] = candidate_evidence_id(candidate)
    write(f"UPDATE candidate_result_receipts SET {field}=?, evidence_id=?",
          candidate[field], candidate["evidence_id"])
    with pytest.raises(completion.CompletionConflict):
        close(candidate["evidence_id"])
    assert task()["status"] == "new"


def test_stale_after_archive_even_when_task_is_unbound_again(bound, candidate):
    db.archive_session("child")
    tm.bind_task_to_session(assignment()["scope"], "other", "V-1")
    db.archive_session("other")
    with pytest.raises(completion.CompletionConflict):
        close(candidate["evidence_id"])
    assert task()["status"] == "new"


def test_candidate_has_report_authority_only(bound, candidate):
    for evidence in (candidate["evidence_id"], assignment()["receipt_id"], "advisory"):
        with pytest.raises(completion.CompletionConflict):
            close(evidence, "verified")
    with pytest.raises(completion.CompletionConflict):
        close(candidate["evidence_id"], "abandoned")
    assert close(candidate["evidence_id"])["outcome"] == "reported"


@pytest.mark.asyncio
async def test_http_and_mcp_scoped_proof_and_replay(bound, monkeypatch):
    from app import mcp_stdio as mcp

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setenv("INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(mcp, "_INTERNAL_TOKEN", "test-only")
    monkeypatch.setattr(mcp, "SESSION_ID", "parent")
    monkeypatch.setattr(mcp, "_MCP_PROOF", mcp_proof.issue_mcp_proof("parent"))
    monkeypatch.setattr(mcp, "ROLE", "orchestrator")
    evidence = assignment()["receipt_id"]
    body = dict(outcome="reported", evidence_id=evidence, request_key="retry")
    url = "/api/tm/tasks/V-1/complete"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test.invalid") as client:
        headers = mcp._auth_headers()
        for bad in [{}, {"Authorization": headers["Authorization"]},
                    {**headers, "X-Orchestra-Session-Id": "other"}]:
            assert (await client.post(url, headers=bad, json=body)).status_code == 403
        assert (await client.post(url, headers=headers, json={**body, "scope": "other"})).status_code == 422
        assert (await client.post(url, headers=headers, json={**body, "request_key": ""})).status_code == 422
        assert (await client.post(url, headers=headers, json={**body, "outcome": "verified"})).status_code == 409

        attempts = []

        async def send(request):
            assert request.url.path == url and json.loads(request.content) == body
            assert request.headers["Idempotency-Key"] == body["request_key"]
            response = await client.send(request)
            attempts.append(response.json())
            if len(attempts) == 1:
                raise httpx.ReadError("response lost", request=request)
            return response

        monkeypatch.setattr(mcp, "ORCHESTRA_URL", str(client.base_url))
        monkeypatch.setattr(mcp, "_transport_options", lambda path: {"transport": httpx.MockTransport(send)})
        monkeypatch.setenv("ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S", "20")
        result = await mcp.complete_task("#V-1", **body)
        assert attempts == [result, result]
        assert result == (await client.post(url, headers=headers, json=body)).json()
        monkeypatch.setattr(mcp, "ROLE", "worker")
        assert "complete_task" not in mcp.mcp._offered_names({"complete_task"})
        with pytest.raises(mcp.ApiToolError):
            await mcp.complete_task("V-1", **body)


@pytest.mark.asyncio
async def test_generic_status_edits_distinguish_agent_from_dashboard_owner(bound, monkeypatch):
    from app import auth

    monkeypatch.setenv("INTERNAL_TOKEN", "test-only")
    monkeypatch.setenv("DASHBOARD_USER", "test-user")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-only")
    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    url = "/api/tm/tasks"
    create = dict(project="local", title="Example", status="done")
    update = dict(params={"project": "local"}, json={"status": "done"})
    async with httpx.AsyncClient(transport=transport, base_url="http://test.invalid") as client:
        for headers in [{"Authorization": "Bearer test-only"},
                        {"X-Orchestra-Session-Id": "child", mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof("child")}]:
            assert (await client.post(url, headers=headers, json=create)).status_code == 403
            assert (await client.put(url + "/V-1", headers=headers, **update)).status_code == 403
        assert task()["status"] == "in_progress"
        assert row("SELECT COUNT(*) AS n FROM tm_tasks")["n"] == 1
        client.cookies.set("session", auth.create_session("test-user"))
        assert (await client.post(url, json=create)).status_code == 200
        assert (await client.put(url + "/V-1", **update)).status_code == 200
        assert task()["status"] == "done"
