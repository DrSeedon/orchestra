"""Narrow R3 receipt boundary regressions over actual HTTP/SessionManager/stdio."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
import uuid

import httpx
import pytest
import pytest_asyncio

from tests.test_antigravity_acp import stand, turn, end, USER, wait_prompt
from app.events import InjectedMessage
from tests.test_antigravity_acp_r2 import real_session


@pytest_asyncio.fixture
async def http_stand(real_session, monkeypatch):
    from fastapi import FastAPI
    import uvicorn
    from app.manager import SessionManager
    from app.routes import sessions
    from app import deps
    manager = SessionManager(); s = real_session
    manager.sessions[s.id] = s
    monkeypatch.setattr(deps,"manager",manager)
    monkeypatch.setattr(sessions,"manager",manager)
    monkeypatch.setattr("app.auth.validate_session", lambda value:value=="submission-operator")
    @asynccontextmanager
    async def lifespan(app): yield
    app = FastAPI(lifespan=lifespan); app.include_router(sessions.router)
    # Keep the port reserved until Uvicorn takes over, even with parallel workers.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
        runner = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    await asyncio.sleep(.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5,
                cookies={"session": "submission-operator"},
            ) as client:
                yield s, client, manager
        finally:
            server.should_exit = True
            await asyncio.wait_for(runner, 3)


async def settle(delivery_id, s, *, timeout=4):
    from app import message_deliveries
    async with asyncio.timeout(timeout):
        while True:
            row=message_deliveries._row(delivery_id)
            if row and row["state"] in {"SUBMITTED","FAILED_BEFORE_SUBMIT","DELIVERY_UNKNOWN"}: break
            await asyncio.sleep(.01)
        if s._backend and s._backend._task: await s._backend._task
        if s._listen_task: await s._listen_task
    return message_deliveries._row(delivery_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode",["missing-model","config-mismatch"])
async def test_http_pre_submit_refusal_is_not_a_submitted_receipt(stand,http_stand,monkeypatch,mode):
    s,client,_=http_stand
    if mode=="missing-model":
        # Keep registered route; the fake peer omits this model in its new-session metadata.
        monkeypatch.setenv("AGY_MOCK_MODE","only-argon")
    else: monkeypatch.setenv("AGY_MOCK_MODE",mode)
    delivery_id=str(uuid.uuid4())
    body={"scope":s.scope,"message":"must refuse before prompt","delivery_id":delivery_id}
    response=await client.post("/api/sessions/"+s.name+"/send",json=body)
    assert response.status_code in (200,202),response.text
    row=await settle(delivery_id,s)
    # On the old implementation this is SUBMITTED with zero session/prompt calls.
    assert Counter(r["method"] for r in stand.trace())["session/prompt"] == 0
    assert row["state"] == "FAILED_BEFORE_SUBMIT"
    status=await client.get("/api/message-deliveries/"+delivery_id)
    assert status.json()["error"]["outcome_unknown"] is False
    repeat=await client.post("/api/sessions/"+s.name+"/send",json=body)
    assert repeat.status_code in (200,202)
    again=await settle(delivery_id,s)
    assert again["state"] == "FAILED_BEFORE_SUBMIT"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"] == 0
    sibling=stand.backend(model="gemini-4-argon-medium")
    assert end(await turn(sibling,"healthy sibling")).metadata["ok"]
    assert Counter(r["method"] for r in stand.trace())["spawn"] == 1


async def wait_receipt(delivery_id, states, *, timeout=4):
    from app import message_deliveries
    async with asyncio.timeout(timeout):
        while True:
            row=message_deliveries._row(delivery_id)
            if row and row["state"] in states:return row
            await asyncio.sleep(.01)


def payload(s,message):
    return {"scope":s.scope,"message":message,"delivery_id":str(uuid.uuid4())}


@pytest.mark.asyncio
async def test_successful_transport_submission_does_not_wait_for_turn_and_duplicates_once(stand,http_stand):
    s,client,_=http_stand
    body=payload(s,"HTTP_BLOCK"); url="/api/sessions/"+s.name+"/send"
    assert (await client.post(url,json=body)).status_code in (200,202)
    row=await wait_receipt(body["delivery_id"],{"SUBMITTED"})
    await wait_prompt(stand)
    assert not s._backend._task.done()  # still blocked inside inference, not send()
    assert (await client.post(url,json=body)).json()["delivery_state"]=="SUBMITTED"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1
    response=await client.post("/api/sessions/"+s.name+"/interrupt",json={"scope":s.scope})
    assert response.status_code==200
    await s._listen_task
    assert not s._last_turn_ok
    assert (await client.get("/api/message-deliveries/"+body["delivery_id"])).json()["delivery_state"]=="SUBMITTED"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1


@pytest.mark.asyncio
async def test_cancel_receipt_waiting_for_other_profile_turn_remains_known_not_submitted(stand,http_stand,monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS","1")
    s,client,_=http_stand
    other=stand.backend()
    await other.send(InjectedMessage("BLOCK",USER,"other"))
    await wait_prompt(stand)
    body=payload(s,"queued behind profile lock")
    assert (await client.post("/api/sessions/"+s.name+"/send",json=body)).status_code in (200,202)
    await wait_receipt(body["delivery_id"],{"PREPARING"})
    # HTTP interrupt must acquire the lifecycle lock while submit awaits the profile lock.
    response=await client.post("/api/sessions/"+s.name+"/interrupt",json={"scope":s.scope})
    assert response.status_code==200
    row=await settle(body["delivery_id"],s)
    assert row["state"]=="FAILED_BEFORE_SUBMIT"
    assert json.loads(row["error_json"])["outcome_unknown"] is False
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1
    assert other.is_alive and not other._task.done()
    await other.interrupt(); [e async for e in other.events()]
    assert end(await turn(other,"after queued cancellation")).metadata["ok"]
    assert Counter(r["method"] for r in stand.trace())["spawn"]==1


@pytest.mark.asyncio
async def test_pre_send_egress_failure_is_a_known_failed_receipt(stand,http_stand):
    s,client,_=http_stand
    stand.egress.side_effect=RuntimeError("synthetic preflight denial")
    body=payload(s,"cannot start transport")
    assert (await client.post("/api/sessions/"+s.name+"/send",json=body)).status_code in (200,202)
    row=await settle(body["delivery_id"],s)
    assert row["state"]=="FAILED_BEFORE_SUBMIT"
    assert not stand.trace()


@pytest.mark.asyncio
async def test_post_write_rpc_refusal_is_sent_once_not_model_success(stand,http_stand):
    s,client,_=http_stand
    body=payload(s,"HTTP_RPC_MODEL")
    url="/api/sessions/"+s.name+"/send"
    assert (await client.post(url,json=body)).status_code in (200,202)
    row=await settle(body["delivery_id"],s)
    assert row["state"]=="SUBMITTED" and not s._last_turn_ok
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1
    assert (await client.post(url,json=body)).json()["delivery_state"]=="SUBMITTED"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1
    assert s._backend.is_alive
    assert end(await turn(stand.backend(),"healthy sibling after RPC refusal")).metadata["ok"]
    assert Counter(r["method"] for r in stand.trace())["spawn"]==1


@pytest.mark.asyncio
async def test_lost_post_write_confirmation_is_unknown_and_duplicate_never_replays(stand,http_stand,monkeypatch):
    from app.antigravity_acp import AcpProfile
    original=AcpProfile._write
    async def lose_confirmation(owner,message,**kwargs):
        if message.get("method")!="session/prompt":return await original(owner,message,**kwargs)
        # Actual bytes go through real stdio; fault suppresses only local write proof.
        await original(owner,message,before_write=kwargs.get("before_write"),on_written=None)
        await wait_prompt(stand)
        raise ConnectionError("synthetic transport confirmation loss after write")
    monkeypatch.setattr(AcpProfile,"_write",lose_confirmation)
    s,client,_=http_stand; body=payload(s,"HTTP_BLOCK"); url="/api/sessions/"+s.name+"/send"
    assert (await client.post(url,json=body)).status_code in (200,202)
    row=await settle(body["delivery_id"],s)
    assert row["state"]=="DELIVERY_UNKNOWN"
    assert json.loads(row["error_json"])["outcome_unknown"] is True
    assert (await client.post(url,json=body)).json()["delivery_state"]=="DELIVERY_UNKNOWN"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==1
    (stand.evidence/"unknown-post-write.json").write_text(json.dumps({
        "receipt_state":row["state"],"error":json.loads(row["error_json"]),
        "methods":dict(Counter(r["method"] for r in stand.trace()))},indent=2))


@pytest.mark.asyncio
async def test_cancel_during_backpressured_write_is_unknown_and_bounded(stand,http_stand,monkeypatch):
    from app.antigravity_acp import AcpProfile
    original=AcpProfile._write
    blocked=asyncio.Event()
    async def backpressure(owner,message,**kwargs):
        if message.get("method")!="session/prompt":return await original(owner,message,**kwargs)
        drain=owner.process.stdin.drain
        async def hold_drain():
            blocked.set()
            await asyncio.Event().wait()
        owner.process.stdin.drain=hold_drain
        try:return await original(owner,message,**kwargs)
        finally:owner.process.stdin.drain=drain
    monkeypatch.setattr(AcpProfile,"_write",backpressure)
    s,client,_=http_stand;body=payload(s,"HTTP_BLOCK");url="/api/sessions/"+s.name+"/send"
    assert (await client.post(url,json=body)).status_code in (200,202)
    async with asyncio.timeout(3):await blocked.wait()
    await wait_receipt(body["delivery_id"],{"DISPATCHING"})
    # Cancel waits at most the ACP cancellation bound even though the write lock is held.
    response=await client.post("/api/sessions/"+s.name+"/interrupt",json={"scope":s.scope})
    assert response.status_code==200
    row=await settle(body["delivery_id"],s)
    assert row["state"]=="DELIVERY_UNKNOWN" and s._backend._owner.failure
    before=Counter(r["method"] for r in stand.trace())["session/prompt"]
    assert (await client.post(url,json=body)).json()["delivery_state"]=="DELIVERY_UNKNOWN"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==before


@pytest.mark.asyncio
@pytest.mark.parametrize("refused",[False,True])
async def test_initial_receipt_uses_same_actual_transport_boundary(stand,http_stand,monkeypatch,refused):
    from app import initial_deliveries
    s,_,_=http_stand
    if refused:monkeypatch.setenv("AGY_MOCK_MODE","only-argon")
    delivery_id=str(uuid.uuid4())
    resource,status=await initial_deliveries.accept_initial_delivery(
        delivery_id=delivery_id,session_id=s.id,worker_name=s.name,scope=s.scope,
        sender="operator",message="initial synthetic user task",provenance=USER)
    assert status in (200,202)
    async with asyncio.timeout(4):
        await asyncio.gather(initial_deliveries._runner_tasks[delivery_id],return_exceptions=True)
        if s._listen_task:await s._listen_task
    receipt=initial_deliveries.get_initial_delivery(delivery_id,s.scope)
    assert receipt["delivery_state"]==("FAILED_BEFORE_SUBMIT" if refused else "SUBMITTED")
    assert Counter(r["method"] for r in stand.trace())["session/prompt"]==int(not refused)

@pytest.mark.asyncio
async def test_mcp_send_accepts_while_recipient_awaits_profile_slot(stand, http_stand, monkeypatch):
    from app import db, mcp_stdio, message_deliveries
    from app.mcp_proof import issue_mcp_proof
    from app.session import AgentStatus

    monkeypatch.setenv("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "1")
    recipient, client, manager = http_stand
    worker = stand.backend()
    await worker.send(InjectedMessage("BLOCK", USER, "worker"))
    try:
        await wait_prompt(stand)
        url = f"/api/sessions/{recipient.name}/send"
        first = payload(recipient, "recipient is waiting for its provider slot")
        assert (await client.post(url, json=first)).status_code == 202
        async with asyncio.timeout(3):
            while recipient.status != AgentStatus.RUNNING:
                await asyncio.sleep(.01)
        assert manager.get_session_lock(recipient.id).locked()
        assert message_deliveries._row(first["delivery_id"])["state"] == "PREPARING"

        worker_id, worker_name = "mcp-worker", "mcp-worker"
        db.save_session({
            **db.get_session(recipient.id), "id": worker_id, "name": worker_name,
            "is_orchestrator": False, "role": "worker", "status": "running",
            "parent_id": recipient.id, "parent_name": recipient.name,
        })
        client.cookies.clear()
        monkeypatch.setattr(mcp_stdio, "WORKER_NAME", worker_name)
        monkeypatch.setattr(mcp_stdio, "SCOPE", recipient.scope)
        headers = {
            "x-orchestra-session-id": worker_id,
            "x-orchestra-mcp-proof": issue_mcp_proof(worker_id),
        }

        async def post(method, path, *, json):
            response = await client.request(method, path, json=json, headers=headers, timeout=.5)
            assert response.status_code == 202, response.text
            return response.json()

        monkeypatch.setattr(mcp_stdio, "_api", post)
        delivery_id = str(uuid.uuid4())
        for _ in range(2):
            receipt = await mcp_stdio.send_message(recipient.name, "worker report", delivery_id)
            assert "QUEUED" in receipt and delivery_id in receipt
        row = message_deliveries._row(delivery_id)
        assert row["source_session_id"] == worker_id and row["state"] == "QUEUED"
        assert not worker._task.done()
        assert Counter(r["method"] for r in stand.trace())["session/prompt"] == 1
    finally:
        await worker.interrupt()
        [event async for event in worker.events()]

    assert (await wait_receipt(first["delivery_id"], {"SUBMITTED"}))["state"] == "SUBMITTED"
    assert (await settle(delivery_id, recipient))["state"] == "SUBMITTED"
    starts = [r["text"] for r in stand.trace() if r["method"] == "prompt_start"]
    assert sum("worker report" in text for text in starts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["shutdown", "profile", "interrupt", "transport"])
async def test_open_tool_steer_receipt_at_teardown(stand, http_stand, stop):
    from app import antigravity_acp, message_deliveries as deliveries
    from app.session import AgentStatus

    session, client, manager = http_stand
    # Persist a native session before the interrupted turn so the new fake
    # process resumes it instead of reusing its first synthetic session ID.
    async with asyncio.timeout(20):
        await session.send("warmup", provenance=USER)
        await session._listen_task
        await session._drain_persist()
    assert session.status == AgentStatus.IDLE
    url = f"/api/sessions/{session.name}/send"
    first = payload(session, "HTTP_BLOCK")
    followup = payload(session, "pending steer")
    key = followup["delivery_id"]
    assert (await client.post(url, json=first, timeout=20)).status_code == 202
    await wait_receipt(first["delivery_id"], {"SUBMITTED"}, timeout=20)
    await wait_prompt(stand, 2)
    backend = session._backend
    backend._update({
        "sessionUpdate": "tool_call", "toolCallId": "busy", "name": "run_command",
        "status": "in_progress",
    })
    assert (await client.post(url, json=followup, timeout=20)).status_code == 202
    async with asyncio.timeout(20):
        await backend._steer_event.wait()
        runner = deliveries._target_runner_tasks[session.id]
        prepared = deliveries._row(key)
        assert prepared["state"] == "PREPARING" and prepared["user_log_id"]
        deliveries.pause_delivery_runners(True)
        if stop == "shutdown":
            await manager.shutdown_all()
        elif stop == "profile":
            await antigravity_acp.shutdown_profiles()
            await manager.shutdown_all()
        elif stop == "interrupt":
            await session.interrupt()
        else:
            await backend._owner.close("synthetic transport failure")
        await runner
        if session._listen_task:
            await session._listen_task
    row = deliveries._row(key)
    if stop in ("interrupt", "transport"):
        assert row["state"] == "FAILED_BEFORE_SUBMIT"
        assert json.loads(row["error_json"])["code"] == "DELIVERY_NOT_SUBMITTED"
        return

    assert row["state"] in {"PREPARING", "QUEUED"} and not row["error_json"]
    assert deliveries._failure_notice(key) is None
    assert deliveries._row(first["delivery_id"])["state"] == "SUBMITTED"
    assert Counter(r["method"] for r in stand.trace())["session/prompt"] == 2
    deliveries.ensure_target_runner(session.id)
    assert session.id not in deliveries._target_runner_tasks
    await session._drain_persist()
    manager.sessions[session.id] = session
    deliveries.pause_delivery_runners(False)
    await deliveries.recover_message_deliveries()
    recovered = await settle(key, session, timeout=20)
    assert recovered["state"] == "SUBMITTED", recovered["error_json"]
    assert recovered["user_log_id"] == prepared["user_log_id"]
    await deliveries.recover_message_deliveries()
    starts = [r["text"] for r in stand.trace() if r["method"] == "prompt_start"]
    assert len(starts) == 3 and "pending steer" in starts[2]
