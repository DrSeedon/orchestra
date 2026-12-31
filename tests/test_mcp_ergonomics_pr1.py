"""Compact catalog invariants and the spawn-only, unpinned high alias."""

from copy import deepcopy
import json
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from app import db, gemini_schema, mcp_stdio as m, models, pipeline
from app.manager import SessionManager
from app.routes import sessions, system
from tests.test_mcp_relay_boundary import _stable_worker_quota, boundary


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setattr(m, "ROLE", "orchestrator")
    monkeypatch.setattr(m, "WORKER_NAME", m.ORCHESTRA_ORCHESTRATOR)
    monkeypatch.setattr(m, "SCOPE", m.ORCHESTRA_SCOPE)
    monkeypatch.setattr(m, "PARENT_NAME", "")
    monkeypatch.setattr(m, "DISABLED_TOOLS", [])
    monkeypatch.setattr(m, "ACCESS_MODE", "full")
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")


@pytest.mark.asyncio
async def test_compact_generated_titles_are_omitted(root, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    full = {t.name: deepcopy(t.inputSchema) for t in await m.mcp.list_tools()}
    meta = {"orchestra_tool_describe", "orchestra_tool_call"}
    originals = {**full, **{n: deepcopy(m.mcp._tool_manager.get_tool(n).parameters) for n in meta}}
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    compact = {t.name: t for t in await m.mcp.list_tools()}
    assert len(compact.keys() & full.keys()) == 21
    assert compact.keys() - full.keys() == meta
    assert compact["bg_create"].inputSchema == full["bg_create"]
    for name, tool in compact.items():
        expected = deepcopy(originals[name])
        if name != "bg_create":
            expected.pop("title", None)
            for prop in expected.get("properties", {}).values():
                prop.pop("title", None)
        assert tool.inputSchema == expected, name
        assert m.mcp._tool_manager.get_tool(name).parameters == originals[name]


@pytest.mark.asyncio
async def test_compact_budget_and_guidance(root, monkeypatch):
    tools = await m.mcp.list_tools()
    wire = [tool.model_dump(by_alias=True, exclude_none=True) for tool in tools]
    size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode())
    assert size < 16_000, size
    descriptions = {t.name: t.description for t in tools}
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    deferred = sorted({t.name for t in await m.mcp.list_tools()} - descriptions.keys())
    assert descriptions["orchestra_tool_call"].endswith("Deferred: " + ", ".join(deferred) + ".")
    for name, terms in {
        "spawn_worker": ("repo_path", "auto_task_title", "UUID", "auto_task_acceptance_command"),
        "send_message": ("case-sensitive", "UUID"),
        "search_logs": ("user_message,text", "tool,tool_result", "all"),
        "orchestra_tool_call": ("arguments object", "orchestra_tool_describe"),
        "task_update": ("standalone", "expected_revision", "rebase_base"),
        "merge_worker": ("continue", "complete", "next_task_id", "taskless", "auto_archive"),
        "bg_create": ("type=run", "pattern", "delay_seconds", "cron_expr"),
        "kill_worker": ("worker_wip", "stop_worker"),
    }.items():
        assert all(term.lower() in descriptions[name].lower() for term in terms), name
    assert "force" not in descriptions["kill_worker"]


@pytest.mark.asyncio
async def test_gemini_catalogs(root, monkeypatch, tmp_path):
    # The production validator exercises 9 roles x 3 access modes x 2 catalog
    # modes, plus the privileged root, deferred schemas and image registry.
    monkeypatch.chdir(tmp_path)
    assert await gemini_schema._check_catalogs()


@pytest.mark.asyncio
async def test_full_argument_guidance(root, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "0")
    docs = {t.name: " ".join(t.description.split()) for t in await m.mcp.list_tools()}
    assert "mcp_servers as JSON-encoded text containing a JSON object" in docs["spawn_worker"]
    assert 'pass "high" only' in docs["spawn_worker"]
    for name in ("send_file", "send_files"):
        assert "Omit event_id" in docs[name] and "same event_id" in docs[name]
        assert "delivery_id" not in docs[name] and "UUID" not in docs[name]


@pytest.fixture
def offline(isolated_hub_env, monkeypatch, tmp_path):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setattr(sessions, "manager", SessionManager())
    monkeypatch.setattr(system, "_is_safe_path", lambda path: path == str(tmp_path))
    monkeypatch.setattr(m, "SCOPE", str(tmp_path))
    api = AsyncMock(return_value={"worktree_path": "/wt", "branch": "task-1/w", "repo_path": "/s",
                                 "git_common_dir": "/s/.git", "ok": True})
    monkeypatch.setattr(m, "_api", api)
    return api


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["hubastra", "hubneon", "hub-gpt-6.2-sol"])
async def test_high_matches_omission_on_spawn_and_reload(offline, configured_hub, tmp_path, model):
    await m.spawn_worker("w", "task", str(tmp_path), model, task_id="1", effort="high")
    post = offline.await_args_list[0]
    assert post.args == ("POST", "/api/sessions")
    assert post.kwargs["json"]["effort"] == "high"
    for name, options in (("implicit", {}), ("explicit", {"effort": "high"})):
        req = sessions.CreateSessionRequest(name=name, cwd=str(tmp_path), model=model,
                                            parent_name="parent", **options)
        result = await sessions.create_session(req)
        assert isinstance(result, dict), result.body
        worker = sessions.manager.sessions[result["id"]]
        await worker._drain_persist()
        row = db.get_session(worker.id)
        assert (row["effort"], row["effort_pinned"], row["persistent_deadline_at"]) == ("high", 0, None)
        restored = await SessionManager()._load_from_db(row)
        assert restored.effort == "high" and not restored.effort_pinned
        assert not await restored._apply_manifest_effort()
        await restored._drain_persist()


@pytest.mark.asyncio
@pytest.mark.parametrize("model,default", [
    ("agy-helium-medium", "medium"), ("gpt-6.2-sol", "medium"),
    ("claude-opus-5-6[1m]", "xhigh"), ("free", "medium"), ("agy-neon-orch", None),
])
async def test_high_requires_high_worker_default(offline, tmp_path, model, default):
    canonical = models.resolve_model(model)
    spec = pipeline.get_role("default", "worker")
    assert pipeline.resolve_effort(spec.effort, canonical, models.backend_for_model(canonical),
                                   at_spawn=True) == default
    with pytest.raises(m.ApiToolError, match="high"):
        await m.spawn_worker("w", "task", str(tmp_path), model, task_id="1", effort="high")
    offline.assert_not_awaited()
    args = dict(name="w", cwd=str(tmp_path), model=model, effort="high")
    with pytest.raises(ValueError, match="high"):
        sessions.CreateSessionRequest(**args)
    with pytest.raises(ValueError, match="high"):
        await sessions.manager.create_session("w", str(tmp_path), str(tmp_path), model, effort_override="high")
    api = FastAPI()
    api.include_router(sessions.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        response = await client.post("/api/sessions", json=args)
    assert response.status_code == 400
    assert not db.get_all_sessions()


@pytest.mark.asyncio
async def test_high_preserves_deadline_and_model_change_guards(offline, tmp_path):
    args = dict(effort="high", persistent_deadline_seconds=7200)
    with pytest.raises(m.ApiToolError, match="persistent_deadline_seconds"):
        await m.spawn_worker("w", "task", str(tmp_path), "hubastra", task_id="1", **args)
    offline.assert_not_awaited()
    req = sessions.CreateSessionRequest(name="w", cwd=str(tmp_path), model="hubastra", **args)
    response = await sessions.create_session(req)
    assert response.status_code == 400
    assert not db.get_all_sessions()
    for model in ("hubopus", "hubastra"):
        with pytest.raises(ValueError):
            models.validate_model_change_effort(model, "high")


@pytest.mark.asyncio
async def test_unknown_local_model_keeps_high_for_server_validation(offline, tmp_path):
    await m.spawn_worker("w", "task", str(tmp_path), "unregistered-test-model", task_id="1", effort="high")
    assert offline.await_args_list[0].kwargs["json"]["effort"] == "high"
    with pytest.raises(ValueError, match="unknown model"):
        sessions.CreateSessionRequest(name="w", cwd=str(tmp_path), model="unregistered-test-model", effort="high")


def test_high_uses_requested_role_and_preserves_standalone_policy(offline, tmp_path):
    args = dict(name="w", cwd=str(tmp_path), model="gpt-6.2-sol", effort="high")
    assert sessions.CreateSessionRequest(**args, is_orchestrator=True).effort == "high"
    assert sessions.CreateSessionRequest(**args, standalone=True).effort == "high"
    with pytest.raises(ValueError):
        sessions.CreateSessionRequest(**args, role="worker")
    with pytest.raises(ValueError):
        sessions.CreateSessionRequest(**{**args, "model": "hubastra"}, standalone=True)


@pytest.mark.asyncio
async def test_high_rechecked_against_inherited_manifest_before_allocation(offline, tmp_path, monkeypatch):
    from app.session import AgentSession

    parent = AgentSession(id="parent", name="parent", scope=str(tmp_path), cwd=str(tmp_path),
                          model="gpt-6.3-astra", role="orchestrator", pipeline="custom")
    parent.is_orchestrator = True
    sessions.manager.sessions[parent.id] = parent
    root = tmp_path / "pipelines"
    manifest = root / "custom" / "pipeline.yaml"
    manifest.parent.mkdir(parents=True)
    source = """name: custom
roles:
  orchestrator: {kind: orchestrator, label: Parent, can_spawn: [worker]}
  worker: {kind: worker, label: Worker, effort: high}
"""
    manifest.write_text(source)
    monkeypatch.setattr(pipeline, "PIPELINES_DIR", root)
    args = dict(name="child", cwd=str(tmp_path), parent_name="parent", role="worker",
                model="hubastra", effort="high")
    req = sessions.CreateSessionRequest(**args)
    manifest.write_text(source.replace("effort: high", "effort: medium"))
    with pytest.raises(ValueError, match="high"):
        sessions.CreateSessionRequest(**args)
    response = await sessions.create_session(req)
    assert response.status_code == 400 and b"high" in response.body
    assert not db.get_all_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_available", [True, False])
async def test_registered_high_spawn_keeps_server_admission(boundary, _stable_worker_quota, quota_available):
    pool, fetch = _stable_worker_quota
    pool["usable"] = int(quota_available)
    result = await m.mcp.call_tool("spawn_worker", {
        "name": "worker", "task": "Review code", "repo_path": boundary.scope,
        "model": "hubopus", "effort": "high", "auto_task_title": "Review",
    })
    fetch.assert_awaited_once()
    (status, body), = [(call[2], body) for call, body in zip(boundary.calls, boundary.bodies, strict=True)
                       if call[:2] == ("POST", "/api/sessions")]
    assert body["effort"] == "high"
    if not quota_available:
        assert result.isError and status == 429
        assert db.get_session_by_name("worker", boundary.scope) is None
        return
    assert status == 201 and not result.isError, result.structuredContent
    worker = boundary.manager.get_by_name("worker", boundary.scope)
    await worker._drain_persist()
    row = db.get_session(worker.id)
    assert (row["effort"], row["effort_pinned"]) == ("high", 0)
