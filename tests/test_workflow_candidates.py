"""Offline workflow candidate issuance, interruption and automatic teardown."""

import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import db, mcp_proof, task_runtime, workflow_candidates as candidates
from app import workflow_runs as runs, workflow_sdk as sdk
from app.deps import manager
from app.main import AuthMiddleware
from app.routes import bg, sessions, workflows
from app.session import AgentSession
from app.task_refs import task_ref

ANSWER = "synthetic reply π\n"
RUN = "wf-1234567890"
PATH = f"/api/workflows/{RUN}/candidate-result"


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def log(kind, content, subtype=""):
    with db._conn() as c:
        return c.execute(
            "INSERT INTO logs(session_id,ts,type,content,origin_detail) VALUES ('child','2026-01-01',?,?,?)",
            (kind, content, json.dumps({"subtype": subtype})),
        ).lastrowid


def proof_rows():
    with db._conn() as c:
        return [dict(row) for row in c.execute("SELECT * FROM candidate_result_receipts")]


@pytest_asyncio.fixture
async def site(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("ORCHESTRA_TASK_REPOSITORY", str(tmp_path / "tasks"))
    monkeypatch.setenv("INTERNAL_TOKEN", "synthetic")
    monkeypatch.setenv("ORCHESTRA_URL", "http://test")
    monkeypatch.setattr(bg, "WORKFLOW_RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(manager, "sessions", {})
    db.init_db()
    scope = str(tmp_path)
    run = dict(run_id=RUN, description="test", parent_session_id="owner", parent_name="parent",
               scope=scope, cwd=scope, status="active", bg_job_id="job")
    name = f"{RUN}-sample-1"
    delivery = str(uuid.uuid4())
    with db._conn() as c:
        c.execute("INSERT INTO tm_projects(id,name,canonical_id,scope,created_at) VALUES ('p','p','p',?,'2026-01-01')",
                  (scope,))
        c.execute("INSERT INTO bg_jobs(id,type,target_session_id,target_name,target_scope,expires_at,created_at) "
                  "VALUES ('job','run','owner','parent',?,'later','2026-01-01')", (scope,))
    db.save_session(AgentSession(id="owner", name="parent", cwd=scope, scope=scope,
                                 role="orchestrator")._to_db_dict())
    runtime = task_runtime.production_runtime()
    with task_runtime.task_runtime_mode(runtime):
        task = runtime.create(dict(canonical_id="p"), "test task", request_key="one")
        child = AgentSession(id="child", name=name, cwd=scope, scope=scope, task_id=task_ref(task),
                             parent_name="parent", parent_id="owner")
        db.publish_ready_session(child._to_db_dict(), task)
        runs.save(RUN, "state.json", run)
        runs.save(RUN, "workers.json", {"workers": {}})
        req = sessions.CreateSessionRequest(name=name, cwd=scope, scope=scope, initial_delivery_id=delivery)
        runs.register(run, child, req)
        worker = runs.workers(RUN)[name]
        anchor = log("user_message", "input")
        with db._conn() as c:
            c.execute("""INSERT INTO initial_deliveries
                (delivery_id,schema_version,session_id,worker_name,scope,sender,message,payload_hash,
                 state,user_log_id,created_at,updated_at)
                VALUES (?,1,'child',?,?,'parent','input','hash','SUBMITTED',?,'2026-01-01','2026-01-01')""",
                      (delivery, name, scope, anchor))
        token = mcp_proof.issue_workflow_token(RUN, "owner")
        monkeypatch.setenv("ORCHESTRA_WORKFLOW_TOKEN", token)
        app = FastAPI()
        app.include_router(workflows.router)
        app.include_router(sessions.router)
        app.add_middleware(AuthMiddleware)
        headers = {mcp_proof.WORKFLOW_ID_HEADER: RUN, mcp_proof.WORKFLOW_TOKEN_HEADER: token}
        async with httpx.AsyncClient(base_url="http://test", headers=headers,
                                    transport=httpx.ASGITransport(app=app)) as client:
            yield SimpleNamespace(run=run, worker=worker, client=client, name=name, scope=scope,
                                  claim=dict(scope=scope, name=name, delivery_id=delivery,
                                             result_sha256=digest(ANSWER)))


def success():
    log("text", "progress")
    log("text", ANSWER)
    log("status", "turn ended (end_turn, 1 turns)")


@pytest.mark.asyncio
async def test_sdk_persists_before_delete_and_survives_archive_and_name_reuse(site, monkeypatch):
    success()
    workflow = sdk.Workflow(runs.directory(RUN), site.run)
    await workflow.client.aclose()
    sdk.configure(workflow)
    order = []

    async def transport(request):
        path = request.url.path
        if path == "/api/sessions":
            assert json.loads(request.content)["initial_delivery_id"] == site.claim["delivery_id"]
            return httpx.Response(201, json={"id": "child"})
        if path.endswith("/initial-deliveries"):
            return httpx.Response(202, json={"delivery_state": "SUBMITTED"})
        if path.endswith("/stream"):
            with db._conn() as c:
                rows = c.execute("SELECT id,type,content FROM logs ORDER BY id").fetchall()
            return httpx.Response(200, text="".join(f"data: {json.dumps(dict(r))}\n\n" for r in rows))
        if path.endswith("/wip"):
            return httpx.Response(200, json={"dirty": False, "unmerged_commits": []})
        if path == PATH:
            order.append("submit")
            assert json.loads(request.content) == site.claim
        if request.method == "DELETE":
            assert len(proof_rows()) == 1
            order.append("delete")
        return await site.client.send(request)

    async def archive(session_id, force):
        assert not force
        db.archive_session(session_id)

    monkeypatch.setattr(manager, "remove", archive)
    monkeypatch.setattr(sessions, "session_wip", AsyncMock(return_value={"dirty": False, "unmerged_commits": []}))
    workflow.client = httpx.AsyncClient(base_url="http://test", headers=site.client.headers,
                                        transport=httpx.MockTransport(transport))
    worker = sdk.agent("input", model="sample")
    with monkeypatch.context() as patch:
        patch.setattr(sdk, "uuid", SimpleNamespace(uuid4=lambda: site.claim["delivery_id"]))
        result = await worker
    await workflow.close()
    assert result.ok and result.text == ANSWER and not result.kept
    assert order == ["submit", "delete"]
    proof, = proof_rows()
    assert result.candidate_result_receipt == proof
    assert proof["result_sha256"] == digest(ANSWER) and proof["parent_session_id"] == "owner"
    assert proof["workflow_run_id"] == RUN and proof["session_id"] == "child"
    assert site.worker["assignment"].items() <= proof.items()
    assert "synthetic" not in json.dumps(proof) and site.scope not in json.dumps(proof)
    db.publish_ready_session(AgentSession(id="replacement", name=site.name, scope=site.scope,
                                          cwd=site.scope)._to_db_dict())
    db.init_db()
    with db._conn() as c:
        assert candidates.get_candidate(c, proof["evidence_id"]) == proof
        task = c.execute("SELECT * FROM tm_tasks").fetchone()
        assert task["sync_revision"] == proof["sync_revision"] + 1 and task["status"] == "new"
        assert candidates.contract_sha256(task) == proof["contract_sha256"]
        assert tuple(c.execute("SELECT status,failure_code FROM review_receipts WHERE receipt_id=?",
                               (proof["task_run_id"],)).fetchone()) == ("interrupted", "session_archived")


@pytest.mark.asyncio
async def test_callback_replay_conflict_and_grant(site):
    success()
    post = site.client.post
    for headers in [{mcp_proof.WORKFLOW_TOKEN_HEADER: "invalid"}, {"authorization": "wrong"}]:
        assert (await post(PATH, headers=headers, json=site.claim)).status_code == 403
    for fields in [dict(name="parent"), dict(scope="wrong")]:
        assert (await post(PATH, json={**site.claim, **fields})).status_code == 403
    assert (await post(PATH, json=dict(site.claim, ok=True))).status_code == 422
    assert (await post(PATH, json=dict(site.claim, delivery_id=str(uuid.uuid4())))).status_code == 409
    assert (await post(PATH, json=dict(site.claim, result_sha256=digest("progress")))).status_code == 409
    assert not proof_rows()
    first = await post(PATH, json=site.claim)
    assert first.status_code == 200
    db.init_db()
    assert (await post(PATH, json=site.claim)).json() == first.json()
    assert (await post(PATH, json=dict(site.claim, result_sha256=digest("changed")))).status_code == 409
    assert len(proof_rows()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["cut", "failed", "partial", "changed", "foreign", "rebound", "queued", "banner"])
async def test_unconfirmed_reply_never_issues_proof(site, event):
    text = "⚠ NOT_FOUND (code 404)" if event == "banner" else ANSWER
    log("text", text)
    if event != "partial":
        log("status", "turn ended (interrupted_by_restart)" if event == "failed" else "turn ended (ok)")
    if event == "foreign":
        log("user_message", "different input")
    with db._conn() as c:
        if event == "cut":
            c.execute("INSERT INTO restart_cut_turns VALUES ('child')")
        if event == "changed":
            c.execute("UPDATE tm_tasks SET sync_revision=sync_revision+1")
        if event == "rebound":
            c.execute("UPDATE review_receipts SET receipt_id='other'")
        if event == "queued":
            c.execute("UPDATE initial_deliveries SET state='QUEUED'")
    response = await site.client.post(PATH, json=dict(site.claim, result_sha256=digest(text)))
    assert response.status_code == 409
    assert not proof_rows()


@pytest.mark.asyncio
async def test_late_cleanup_recovers_validated_digest_before_archive(site, monkeypatch):
    log("text", "partial")
    log("user_message", "resume", "restart")
    success()
    hint = runs.directory(RUN) / f"candidate-{site.claim['delivery_id']}.json"
    hint.write_text(json.dumps({key: site.claim[key] for key in ("delivery_id", "result_sha256")}))
    monkeypatch.setattr(sessions, "session_wip", AsyncMock(return_value={"dirty": False, "unmerged_commits": []}))

    async def archive(name, scope, force, expected_id):
        assert proof_rows()[0]["result_sha256"] == digest(ANSWER)
        assert not force and expected_id == "child"
        db.archive_session(expected_id)
        return {"ok": True}

    monkeypatch.setattr(sessions, "archive_session_checked", archive)
    runs.save(RUN, "state.json", dict(site.run, status="completed", cleanup_pending=True))
    await runs.finish(RUN, "job", "completed")
    assert db.get_session("child")["status"] == "archived"
    await runs.finish(RUN, "job", "completed")
    assert len(proof_rows()) == 1
    assert (await site.client.post(PATH, json=site.claim)).status_code == 403


@pytest.mark.asyncio
async def test_followup_requires_workflow_source_and_current_output(site):
    success()
    anchor = log("user_message", "next")
    log("text", "second")
    log("status", "turn ended (ok)")
    delivery = str(uuid.uuid4())
    claim = dict(site.claim, delivery_id=delivery, result_sha256=digest("second"))
    with db._conn() as c:
        c.execute("""INSERT INTO message_deliveries
            (delivery_id,schema_version,source_session_id,source_principal,source_name,source_scope,
             source_task_id,target_session_id,target_name,target_scope,target_task_id,target_generation,
             message,rendered_message,wake,payload_hash,state,user_log_id,created_at,updated_at)
            VALUES (?,1,'owner','other','parent',?,'','child',?,?,'','','next','next',1,'hash',
                    'SUBMITTED',?,'2026-01-01','2026-01-01')""", (delivery, site.scope, site.name, site.scope, anchor))
    for body in (site.claim, claim):
        assert (await site.client.post(PATH, json=body)).status_code == 409
    with db._conn() as c:
        c.execute("UPDATE message_deliveries SET source_principal=?", (f"workflow:{RUN}",))
    response = await site.client.post(PATH, json=claim)
    assert response.status_code == 200
    proof, = proof_rows()
    assert proof["delivery_id"] == delivery and proof["result_sha256"] == digest("second")
    assert candidates.candidate_evidence_id(proof) == proof["evidence_id"]
    assert candidates.candidate_evidence_id(dict(proof, result_sha256=digest(ANSWER))) != proof["evidence_id"]


@pytest.mark.asyncio
async def test_bad_late_claim_cannot_mint_proof_or_remove_worker(site, monkeypatch):
    success()
    hint = runs.directory(RUN) / f"candidate-{site.claim['delivery_id']}.json"
    hint.write_text(json.dumps(dict(delivery_id=site.claim["delivery_id"], result_sha256=digest("invented"))))
    archive = AsyncMock()
    monkeypatch.setattr(sessions, "archive_session_checked", archive)
    with pytest.raises(ValueError, match="result mismatch"):
        await runs.cleanup_worker(site.run, site.worker)
    response = await site.client.delete(f"/api/sessions/{site.name}", params={"scope": site.scope})
    assert response.status_code == 403
    archive.assert_not_awaited()
    assert not proof_rows()
