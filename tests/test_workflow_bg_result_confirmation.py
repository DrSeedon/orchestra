"""Offline workflow receipts for background steers and subsequent turns."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app import bg_jobs, db, mcp_proof, message_deliveries, restart_drain
from app import workflow_runs as runs, workflow_sdk as sdk
from app.routes import bg
from tests.test_workflow_candidates import ANSWER, PATH, RUN, digest, proof_rows, site

pytestmark = pytest.mark.asyncio


def log(kind, content, *, origin="unknown", detail=None, event="", tool=None):
    with db._conn() as c:
        c.execute("""
            INSERT INTO logs(session_id,ts,type,content,origin,origin_detail,event_id,
                             tool_name,tool_use_id,tool_is_error)
            VALUES ('child','2099-01-03',?,?,?,?,?,?,?,0)
        """, (kind, content, origin, json.dumps(detail or {"senders": ["unknown"]}),
              event, tool, "call" if tool else None))


def end(text=ANSWER, *, waiting=False):
    if text:
        log("text", text)
    log("status", "turn ended (end_turn, 1 turns)")
    if waiting:
        log("status", "waiting for bg jobs")


def job(site, jid, *, creator="child", status="triggered", created="2026-01-02", target="child"):
    config = {} if creator is None else {"_creator_session_id": creator}
    with db._conn() as c:
        c.execute("""
            INSERT INTO bg_jobs(id,type,target_session_id,target_name,target_scope,created_by_name,
                                config,status,created_at,expires_at)
            VALUES (?,'run',?,?,?,?,?,?,?,'2026-01-04')
        """, (jid, target, site.name, site.scope, site.name, json.dumps(config), status, created))


def creation_receipt(site, jid, **extra):
    tool = "mcp__orchestra__bg_create"
    log("tool", tool + ': {"type": "run"}', tool=tool)
    receipt = dict(id=jid, type="run", target_name=site.name, target_scope=site.scope,
                   status="active", **extra)
    log("tool_result", "Background job created: " + json.dumps(receipt), tool=tool)


def wake(jid, outcome="completed", *, event=None):
    notice = bg_jobs.BgJobManager._terminal_message(jid, outcome, "job result")
    log("user_message", notice.text, origin=notice.provenance.origin,
        detail=notice.provenance.detail(), event=notice.event_id if event is None else event)


async def confirm(site, status=200, text=ANSWER):
    response = await site.client.post(PATH, json=dict(site.claim, result_sha256=digest(text)))
    assert response.status_code == status, response.text
    if status == 409:
        assert not proof_rows()
    else:
        proof, = proof_rows()
        assert response.json()["candidate_result_receipt"] == proof
        assert proof["result_sha256"] == digest(text)


async def test_two_in_turn_steers_with_legacy_creation_receipts(site):
    for jid in ("bg-first", "bg-second"):
        job(site, jid, creator=None)
        creation_receipt(site, jid)
    for jid in ("bg-second", "bg-first"):
        log("text", "progress")
        wake(jid)
        log("status", "message steered into active Codex turn")
    end()
    await confirm(site)
    await confirm(site)


@pytest.mark.parametrize("principal", ["platform:drain-park", "other"])
async def test_parked_job_requires_submitted_platform_receipt(site, principal):
    jid = "bg-parked"
    job(site, jid)
    end("progress", waiting=True)
    worker = SimpleNamespace(**db.get_session("child"))
    notice = bg_jobs.BgJobManager._terminal_message(jid, "completed", "done")
    parked = await restart_drain.park_execution(
        worker, notice, provenance=notice.provenance, origin_key=f"bg:{jid}:completed",
        message_kind="background_task", source_principal=principal,
    )
    message_deliveries.prepare_message_delivery(parked.delivery_id)
    message_deliveries.mark_message_delivery_dispatching(parked.delivery_id)
    end()
    await confirm(site, 409)
    message_deliveries.mark_message_delivery_submitted(parked.delivery_id)
    await confirm(site, 200 if principal == "platform:drain-park" else 409)


@pytest.mark.parametrize("outcome,status", [
    ("completed", "triggered"), ("failed", "failed"), ("timed_out", "expired"),
    ("interrupted", "failed"), ("expired", "expired"),
])
async def test_successive_jobs_and_restart_use_only_last_window(site, outcome, status):
    job(site, "bg-first")
    end("draft", waiting=True)
    wake("bg-first")
    log("user_message", "restart", origin="system", detail={"subtype": "restart", "senders": ["system"]})
    job(site, "bg-next", status=status)
    end("progress", waiting=True)
    wake("bg-next", outcome)
    end()
    await confirm(site, 409, "progress")
    await confirm(site)


@pytest.mark.parametrize("case", [
    "user", "send_message", "steer", "parent", "old", "other_target", "unproved", "dedup",
    "wrong_event", "wrong_outcome", "missing", "no_new_text", "still_waiting", "replayed",
])
async def test_foreign_or_unfinished_continuation_rejected(site, case):
    jid = "bg-example"
    if case != "missing":
        creator = {"dedup": None, "unproved": None, "parent": "owner"}.get(case, "child")
        job(site, jid, creator=creator,
            created="2025-12-31" if case == "old" else "2026-01-02",
            target="owner" if case == "other_target" else "child")
    if case in {"dedup", "parent"}:
        creation_receipt(site, jid, deduplicated=case == "dedup")
    end(waiting=True)
    if case != "still_waiting":
        if case in {"user", "send_message", "steer"}:
            log("user_message", "different input", origin="user" if case == "user" else "agent",
                detail={"senders": ["parent"], "subtype": case})
        wake(jid, "failed" if case == "wrong_outcome" else "completed",
             event="" if case == "wrong_event" else None)
        if case == "replayed":
            wake(jid)
        end("" if case == "no_new_text" else ANSWER)
    await confirm(site, 409)


@pytest.mark.parametrize("caller", ["child", "owner", "unverified"])
async def test_only_authenticated_self_creation_can_prove_ownership(site, monkeypatch, caller):
    jobs = bg_jobs.BgJobManager()
    monkeypatch.setattr(bg_jobs, "bg_manager", jobs)
    monkeypatch.setattr(jobs, "_start_task", lambda *args: None)
    headers = {"x-orchestra-session-id": "child" if caller == "unverified" else caller,
               mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(caller)}
    request = bg.BgJobCreateRequest(type="run", target_name=site.name, target_scope=site.scope,
                                    created_by=site.name, config={"command": "true", "_creator_session_id": "child"})
    result = await bg.bg_job_create(request, SimpleNamespace(headers=headers))
    jid = result["id"]
    end("draft", waiting=True)
    assert db.bg_claim_trigger(jid)
    wake(jid)
    db.bg_finish_trigger(jid)
    end()
    await confirm(site, 200 if caller == "child" else 409)


@pytest.mark.parametrize("live", [True, False])
async def test_sdk_waits_for_second_turn_and_posts_confirmed_answer(site, monkeypatch, live):
    job(site, "bg-example")
    end("draft", waiting=True)
    wake("bg-example")
    end()
    workflow = sdk.Workflow(runs.directory(RUN), site.run)
    await workflow.client.aclose()
    sdk.configure(workflow)
    monkeypatch.setattr(sdk, "uuid", SimpleNamespace(uuid4=lambda: site.claim["delivery_id"]))

    async def transport(request):
        path = request.url.path
        if path == "/api/sessions":
            return httpx.Response(201, json={"id": "child"})
        if path.endswith("/initial-deliveries"):
            return httpx.Response(202, json={"delivery_state": "SUBMITTED"})
        if path.endswith("/stream"):
            with db._conn() as c:
                anchor = c.execute("SELECT user_log_id FROM initial_deliveries").fetchone()[0]
            rows = db.get_logs("child", after_id=max(anchor, int(request.url.params["after_id"])))
            for row in rows:
                row["agent_status"] = "idle"
                if live and row["content"] == "turn ended (end_turn, 1 turns)":
                    row["agent_status"] = "waiting"
                    break
            return httpx.Response(200, text="".join(f"data: {json.dumps(row)}\n\n" for row in rows))
        if path.endswith("/wip"):
            return httpx.Response(200, json={"dirty": False, "unmerged_commits": []})
        if live and "/message-deliveries/" in path:
            # The live waiting status can precede persistence of its log row.
            receipt = (await site.client.send(request)).json()
            receipt.pop("background_wait_log_id", None)
            return httpx.Response(200, json=receipt)
        return await site.client.send(request)

    workflow.client = httpx.AsyncClient(base_url="http://test", headers=site.client.headers,
                                        transport=httpx.MockTransport(transport))
    worker = sdk.agent("input", model="sample", keep_branch=True, timeout=5)
    try:
        result = await worker
        assert result.ok and result.text == ANSWER and not worker.candidate_pending
        assert result.candidate_result_receipt == proof_rows()[0]
    finally:
        await workflow.close()
