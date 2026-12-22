"""MCP tool calls leave direct-relay admission to the session API."""

import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app import db, hub_pool, initial_deliveries, mcp_proof, mcp_stdio, models, tm, workspace
from app.manager import SessionManager, _make_mcp_config
from app.routes import sessions, system
from app.session import AgentSession


DIRECT_PROVIDERS = "ORCHESTRA_HUB_DIRECT_PROVIDERS"
STUDIO_TOKENS = "ORCHESTRA_STUDIO_PATH_TOKENS"
STUDIO = "studio-example"
API_URL = "http://api.example.invalid"
BASE_MODEL = "gpt-6.3-astra"
OPUS = ("hubopus5.6", "hub-claude-opus-5-6")
SONNET_MODELS = [
    ("hubsonnet", "hub-claude-sonnet-5-6"),
    ("hubsonnet5.6", "hub-claude-sonnet-5-6"),
]
CLAUDE_MODELS = [OPUS, *SONNET_MODELS]


@pytest.fixture(autouse=True)
def _stable_worker_quota(monkeypatch):
    """Keep the real quota gates and replace their external telemetry source."""
    pool = {"accounts": 1, "usable": 1, "threshold_pct": 100}
    fetch = AsyncMock(return_value={"available": True, "providers": {"claude": pool}})
    monkeypatch.setattr(hub_pool, "_fetch_relay_limits", fetch)
    monkeypatch.setattr(hub_pool, "_cache", {"payload": None, "ts": 0.0, "ttl": 0.0})
    monkeypatch.setattr(hub_pool, "_lock", None)
    return pool, fetch


def _deny_external_call(*args, **kwargs):
    raise AssertionError("the relay boundary test must stay offline")


@pytest.fixture
def boundary(tmp_path, monkeypatch, isolated_hub_env):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv(STUDIO_TOKENS, STUDIO)
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(tmp_path / "hub-projects.json"))
    monkeypatch.setattr(socket.socket, "connect", _deny_external_call)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny_external_call)
    monkeypatch.setattr(AgentSession, "_make_backend", _deny_external_call)
    monkeypatch.setattr(workspace, "WORKTREE_ROOT", tmp_path / "worktrees")
    monkeypatch.setattr(system, "_ALLOWED_ROOTS", [str(tmp_path)])
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", lambda delivery_id: None)

    repo = tmp_path / STUDIO / "project"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Synthetic Test", "-c",
         "user.email=test@example.invalid", "commit", "-qm", "Initial snapshot", "--allow-empty"],
        check=True,
    )
    scope = str(repo)
    db.init_db()
    with tm._conn() as conn:
        tm.ensure_project(conn, "synthetic", scope=scope)

    manager = SessionManager()
    monkeypatch.setattr(sessions, "manager", manager)
    caller = AgentSession(id="test-caller", name="test-parent", scope=scope, cwd=scope,
                          model=BASE_MODEL, role="orchestrator", pipeline="default")
    caller.is_orchestrator = True
    db.save_session(caller._to_db_dict())
    manager.sessions[caller.id] = caller

    with monkeypatch.context() as server_env:
        server_env.setenv(DIRECT_PROVIDERS, "all")
        mcp_env = _make_mcp_config(caller.name, scope, role=caller.role, session_id=caller.id)["orchestra"]["env"]
    assert mcp_env[STUDIO_TOKENS] == STUDIO
    assert DIRECT_PROVIDERS not in mcp_env
    assert DIRECT_PROVIDERS not in os.environ
    monkeypatch.setattr(mcp_stdio, "SCOPE", mcp_env["ORCHESTRA_SCOPE"])
    monkeypatch.setattr(mcp_stdio, "ROLE", mcp_env["ORCHESTRA_ROLE"])
    monkeypatch.setattr(mcp_stdio, "WORKER_NAME", mcp_env["WORKER_NAME"])
    monkeypatch.setattr(mcp_stdio, "SESSION_ID", mcp_env["ORCHESTRA_SESSION_ID"])
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", mcp_env[mcp_proof.PROOF_ENV])
    monkeypatch.setattr(mcp_stdio, "ORCHESTRA_URL", API_URL)

    app = FastAPI()
    app.include_router(sessions.router)
    ctx = SimpleNamespace(scope=scope, manager=manager, direct="all", studio=STUDIO, calls=[], bodies=[])

    class ServerTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            assert DIRECT_PROVIDERS not in os.environ
            ctx.bodies.append(json.loads(request.content) if request.content else None)
            with monkeypatch.context() as server_env:
                # The tool and API normally run in different processes. Expose
                # the API's configuration only during the in-process HTTP call.
                server_env.setenv(DIRECT_PROVIDERS, ctx.direct)
                server_env.setenv(STUDIO_TOKENS, ctx.studio)
                response = await super().handle_async_request(request)
            await response.aread()
            ctx.calls.append((request.method, request.url.path, response.status_code, response.json()))
            return response

    client = httpx.AsyncClient

    def offline_client(**kwargs):
        assert kwargs["base_url"] == API_URL
        return client(transport=ServerTransport(app=app), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", offline_client)
    return ctx


async def _call_tool(boundary, operation, alias):
    if operation == "spawn":
        return await mcp_stdio.spawn_worker("test-worker", "Review synthetic code", boundary.scope, alias)
    return await mcp_stdio.change_worker_model("test-worker", alias, scope=boundary.scope)


async def _seed_worker(boundary):
    return await boundary.manager.create_session(
        "test-worker", boundary.scope, boundary.scope, BASE_MODEL,
        role="worker", parent_name=mcp_stdio.WORKER_NAME,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,canonical,studio", [
    *((alias, canonical, STUDIO) for alias, canonical in CLAUDE_MODELS),
    (*OPUS, ""),
])
@pytest.mark.parametrize("direct", ["all", "claude"])
@pytest.mark.parametrize("operation", ["spawn", "change"])
async def test_mcp_calls_accept_canonical_model(boundary, alias, canonical, studio, direct, operation):
    boundary.studio = studio
    boundary.direct = direct
    if operation == "change":
        await _seed_worker(boundary)

    result = await _call_tool(boundary, operation, alias)

    if operation == "spawn":
        assert "state=QUEUED" in result
        assert [(method, path, status) for method, path, status, _ in boundary.calls] == [
            ("POST", "/api/sessions", 201),
            ("POST", "/api/sessions/test-worker/initial-deliveries", 202),
        ]
    else:
        assert f"→ {canonical}" in result
        assert [(method, path, status) for method, path, status, _ in boundary.calls] == [
            ("POST", "/api/sessions/test-worker/change-model", 200),
        ]
    assert boundary.calls[0][3]["model"] == canonical
    worker = boundary.manager.get_by_name("test-worker", boundary.scope)
    await worker._drain_persist()
    assert db.get_session(worker.id)["model"] == canonical
    assert worker.backend_type == "claude"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,path", [
    ("spawn", "/api/sessions"), ("change", "/api/sessions/test-worker/change-model"),
])
@pytest.mark.parametrize("alias,canonical,policy,message", [
    *((a, m, "relay-disabled", "direct Claude relay") for a, m in CLAUDE_MODELS),
    *((a, m, "studio-revoked", "designated studio project") for a, m in SONNET_MODELS),
    *((a, m, "agent-disabled", "disabled for agents") for a, m in CLAUDE_MODELS),
])
async def test_server_refuses_mcp_call_after_dispatch(boundary, alias, canonical, operation, path, policy, message):
    if operation == "change":
        await _seed_worker(boundary)
    if policy == "relay-disabled":
        boundary.direct = ""
    elif policy == "studio-revoked":
        boundary.studio = ""
    else:
        models.set_model_flags(canonical, agents=False)

    with pytest.raises(mcp_stdio.ApiToolError, match=message) as refused:
        await _call_tool(boundary, operation, alias)

    assert refused.value.status == 409
    assert [(method, url, status) for method, url, status, _ in boundary.calls] == [("POST", path, 409)]
    assert message in boundary.calls[0][3]["error"]
    row = db.get_session_by_name("test-worker", boundary.scope)
    assert (row["model"] if row else None) == (BASE_MODEL if operation == "change" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [alias for alias, _ in CLAUDE_MODELS])
@pytest.mark.parametrize("invalid_proof", [False, True], ids=["cross-scope", "invalid-proof"])
async def test_change_model_requires_authorized_scope(boundary, alias, invalid_proof, monkeypatch):
    original = await _seed_worker(boundary)
    if invalid_proof:
        monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", "invalid-proof")
    else:
        other = str(Path(boundary.scope).with_name("other-project"))
        caller = AgentSession(id="other-caller", name="other-parent", scope=other, cwd=other,
                              model=BASE_MODEL, role="orchestrator", pipeline="default")
        caller.is_orchestrator = True
        db.save_session(caller._to_db_dict())
        monkeypatch.setattr(mcp_stdio, "SESSION_ID", caller.id)
        monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", mcp_proof.issue_mcp_proof(caller.id))
        monkeypatch.setattr(mcp_stdio, "SCOPE", other)

    with pytest.raises(mcp_stdio.ApiToolError) as refused:
        await _call_tool(boundary, "change", alias)

    assert refused.value.status == 403
    assert refused.value.code == "cross_scope_forbidden"
    [(method, path, status, payload)] = boundary.calls
    assert (method, path, status) == ("POST", "/api/sessions/test-worker/change-model", 403)
    assert payload["code"] == "cross_scope_forbidden"
    assert db.get_session(original.id)["model"] == BASE_MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [alias for alias, _ in CLAUDE_MODELS])
async def test_spawn_requires_proof_for_orchestrator_privilege(boundary, alias, monkeypatch):
    monkeypatch.setattr(mcp_stdio, "_MCP_PROOF", "invalid-proof")

    with pytest.raises(mcp_stdio.ApiToolError, match="orchestrator-only") as refused:
        await mcp_stdio.spawn_worker(
            "test-worker", "Review synthetic code", boundary.scope, alias,
            auto_task_title="Synthetic task", auto_task_acceptance_command="true",
        )

    assert refused.value.status == 403
    [(method, path, status, _)] = boundary.calls
    assert (method, path, status) == ("POST", "/api/sessions", 403)
    assert db.get_session_by_name("test-worker", boundary.scope) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", [alias for alias, _ in CLAUDE_MODELS])
async def test_spawn_keeps_real_quota_admission(boundary, alias, _stable_worker_quota):
    pool, fetch = _stable_worker_quota
    pool["usable"] = 0

    with pytest.raises(mcp_stdio.ApiToolError, match="0/1 usable accounts") as refused:
        await _call_tool(boundary, "spawn", alias)

    fetch.assert_awaited_once()
    [(method, path, status, _)] = boundary.calls
    assert (method, path, status) == ("POST", "/api/sessions", refused.value.status)
    assert status == 429
    assert db.get_session_by_name("test-worker", boundary.scope) is None
