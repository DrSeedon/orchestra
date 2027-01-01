"""One-release compatibility for retired worker recipes."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
import httpx
import pytest

from app import gemini_schema, initial_deliveries as deliveries, mcp_stdio as m
from app.manager import SessionManager
from app.routes import sessions
from tests.test_initial_deliveries import (
    DELIVERY_ID, MESSAGE, SCOPE, SENDER, SESSION_ID, WORKER, _accept, delivery_db,
)
from tests.test_mcp_ergonomics_pr1 import root


RENDERED = "[Template: review@abcdef12 (project)]\n\nChecklist\n\n## Inputs\nitem: one"
INDEX = "<worker-templates-index>\n## Worker templates\nreview\n</worker-templates-index>"
INLINE = "Read <worker-templates-index> here and </worker-templates-index> there."
CONTEXT = "<overlay-context>retain</overlay-context>\n## Project knowledge base\nretain"


@pytest.fixture
def api(delivery_db, monkeypatch):
    worker = SimpleNamespace(id=SESSION_ID, name=WORKER, loaded=False, model="hubastra",
                             is_orchestrator=False, db_row={"id": SESSION_ID, "status": "idle"})
    manager = SimpleNamespace(get_by_name=Mock(return_value=worker), create_session=AsyncMock(),
                              preflight_message_delivery=AsyncMock())
    monkeypatch.setattr(sessions, "manager", manager)
    manager.wake = Mock()
    monkeypatch.setattr(deliveries, "ensure_delivery_runner", manager.wake)
    app = FastAPI()
    app.include_router(sessions.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def assert_removed(response):
    assert response.status_code == 410, response.text
    data = response.json()
    assert data["code"] == data["error"]["code"] == "template_removed"
    assert data["error"]["retryable"] is False
    assert "skill" in data["error"]["message"].lower()
    assert "workflow_run" in data["error"]["message"]


@pytest.mark.asyncio
async def test_create_refuses_before_allocation(api, tmp_path):
    async with api:
        response = await api.post("/api/sessions", json={
            "name": WORKER, "cwd": str(tmp_path), "template": "review@abcdef12",
        })
    assert_removed(response)
    sessions.manager.create_session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True])
async def test_resume_rejects_explicit_and_saved_reference(api, delivery_db, saved):
    deliveries.record_spawn_intent(SESSION_ID, DELIVERY_ID, MESSAGE)
    if saved:
        save_legacy_intent(delivery_db)
    async with api:
        response = await api.post(f"/api/sessions/{WORKER}/spawn-resume", json={
            "scope": SCOPE, "delivery_id": DELIVERY_ID, "task": MESSAGE,
            "template": "" if saved else "review",
        })
    assert_removed(response)


def save_legacy_intent(db):
    intent = deliveries.get_spawn_intent(SESSION_ID)
    intent.update(template_id="review", template_sha8="abcdef12")
    db.kv_set(f"spawn_intent:{SESSION_ID}", json.dumps(intent))


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["intent", "payload", "record", "explicit"])
async def test_retry_initial_delivery_is_terminal(api, delivery_db, source):
    deliveries.record_spawn_intent(SESSION_ID, DELIVERY_ID, MESSAGE)
    payload = dict(scope=SCOPE, sender=SENDER, delivery_id=DELIVERY_ID, message=MESSAGE)
    if source in {"intent", "record"}:
        await _accept(deliveries)
        with delivery_db._conn() as conn:
            conn.execute("UPDATE initial_deliveries SET state='FAILED_BEFORE_SUBMIT', message=? "
                         "WHERE delivery_id=?", (RENDERED if source == "record" else MESSAGE, DELIVERY_ID))
        if source == "intent":
            save_legacy_intent(delivery_db)
        sessions.manager.wake.reset_mock()
    elif source == "payload":
        payload["message"] = RENDERED
    else:
        payload["template"] = "review"
    async with api:
        for _ in range(2):
            assert_removed(await api.post(f"/api/sessions/{WORKER}/initial-deliveries", json=payload))
    sessions.manager.preflight_message_delivery.assert_not_awaited()
    sessions.manager.wake.assert_not_called()
    receipt = deliveries.get_initial_delivery(DELIVERY_ID, SCOPE)
    if source in {"intent", "record"}:
        assert receipt["delivery_state"] == "FAILED_BEFORE_SUBMIT"
        assert receipt["next_action"]["retryable"] is False
        assert receipt["next_action"]["tool"] is None
        mapping = dict(worktree_path="/wt", repo_path="/repo", git_common_dir="/git", branch="work")
        text = m._delivery_receipt_text(WORKER, "hubastra", mapping, receipt)
        assert "retry_initial_delivery" not in text and "workflow_run" in text
    else:
        assert receipt is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
async def test_restart_cannot_dispatch_legacy_delivery(api, delivery_db, prepared):
    deliveries.record_spawn_intent(SESSION_ID, DELIVERY_ID, MESSAGE)
    await _accept(deliveries)
    if prepared:
        deliveries.prepare_initial_delivery(DELIVERY_ID)
    save_legacy_intent(delivery_db)
    manager = SimpleNamespace(send_initial_delivery=AsyncMock())
    await deliveries.run_initial_delivery(DELIVERY_ID, manager=manager)
    manager.send_initial_delivery.assert_not_awaited()
    receipt = deliveries.get_initial_delivery(DELIVERY_ID, SCOPE)
    assert receipt["delivery_state"] == "FAILED_BEFORE_SUBMIT"
    assert receipt["error"]["code"] == "template_removed"
    assert receipt["next_action"]["retryable"] is False
    _, status = await _accept(deliveries)
    assert status == 410


@pytest.mark.asyncio
async def test_normal_task_can_discuss_rendered_headers(api):
    async with api:
        response = await api.post(f"/api/sessions/{WORKER}/initial-deliveries", json={
            "scope": SCOPE, "sender": SENDER, "delivery_id": DELIVERY_ID,
            "message": "Discuss this historical example\n" + RENDERED,
        })
    assert response.status_code == 202
    sessions.manager.preflight_message_delivery.assert_awaited_once_with(SESSION_ID)
    sessions.manager.wake.assert_called_once_with(DELIVERY_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["create", "resume", "retry"])
async def test_mcp_gone_overrides_retry_hints(root, monkeypatch, tmp_path, phase):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if phase == "create":
            assert json.loads(request.content)["template"] == "review"
        if phase == "resume" and len(calls) == 1:
            return httpx.Response(409, json={"error": "worker already exists"})
        return httpx.Response(410, headers={"Retry-After": "1"}, json={"error": {
            "code": "template_removed", "message": "Use project Skills or workflow_run.",
            "outcome_unknown": True, "retryable": True,
        }})

    monkeypatch.setattr(m, "_transport_options", lambda path: {"transport": httpx.MockTransport(respond)})
    if phase == "retry":
        with pytest.raises(m.ApiToolError) as caught:
            await m.retry_initial_delivery(WORKER, MESSAGE, DELIVERY_ID)
        error = caught.value.envelope()
        assert calls == [f"/api/sessions/{WORKER}/initial-deliveries"]
    else:
        args = dict(name=WORKER, task=MESSAGE, model="hubastra", repo_path=str(tmp_path),
                    delivery_id=DELIVERY_ID)
        if phase == "create":
            args["template"] = "review"
        result = await m.mcp.call_tool("spawn_worker", args)
        error = result.structuredContent["error"]
        assert calls == ["/api/sessions"] + ([f"/api/sessions/{WORKER}/spawn-resume"] if phase == "resume" else [])
    assert error["status"] == 410 and error["code"] == "template_removed"
    assert not error["retryable"] and not error["outcome_unknown"]
    assert error["retry_after_seconds"] is None and "next_action" not in error["details"]
    assert "workflow_run" in error["message"]


@pytest.mark.parametrize("overlay", [False, True])
def test_saved_prompt_strips_only_standalone_blocks(tmp_path, monkeypatch, overlay):
    monkeypatch.delenv("ORCHESTRA_OVERLAY_DIR", raising=False)
    saved = f"{INLINE}\n{CONTEXT}\n\n{INDEX}\nEnd\n\n{INDEX}"
    prompt, restored = SessionManager().assemble_prompt(
        pipeline="default", role="orchestrator", scope=str(tmp_path), is_orch=True, name="parent",
        owned_dirs=[], branch="", stored_overlay=saved if overlay else None, old_prompt=saved,
    )
    for text in [prompt, restored] if overlay else [prompt]:
        assert f"{INLINE}\n{CONTEXT}\nEnd" in text
        assert INDEX not in text


@pytest.mark.asyncio
async def test_catalog_retirement(root, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    wire = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in await m.mcp.list_tools()]
    gemini_schema.validate_tools(wire)
    assert await gemini_schema._check_catalogs()
    size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    print(f"compact root {len(wire)} tools, {size} bytes")
    assert size < 15_503
    spawn = next(tool for tool in wire if tool["name"] == "spawn_worker")
    assert "template" not in spawn["description"].lower()
    assert "template" not in spawn["inputSchema"]["properties"]
