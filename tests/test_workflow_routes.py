import asyncio
import hashlib
import hmac
import json
import os
import runpy
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import db, initial_deliveries, mcp_proof, message_deliveries, workflow_runs as runs
from app.bg_jobs import BgJobManager
from app.deps import manager
from app.main import AuthMiddleware
from app.pipeline import get_role
from app.routes import bg, sessions, system, workflows
from app.session import AgentSession, AgentStatus


@pytest_asyncio.fixture
async def site(monkeypatch, tmp_path, request):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", "studio-alpha")
    project = tmp_path / getattr(request, "param", "")
    project.mkdir(exist_ok=True)
    scope = str(project)
    parent = AgentSession(id="parent-id", name="boss", scope=scope, cwd=scope,
                          role="orchestrator", model="antigravity/gemini-4-neon-medium")
    db.save_session(parent._to_db_dict())
    monkeypatch.setattr(manager, "sessions", {})
    if not Path(runs.PYTHON).exists():
        monkeypatch.setattr(runs, "PYTHON", sys.executable)
    monkeypatch.setattr(bg, "WORKFLOW_RUNS_DIR", tmp_path / "runs")
    jobs = BgJobManager()
    monkeypatch.setattr(workflows, "bg_manager", jobs)
    monkeypatch.setattr(jobs, "_start_task", lambda *args: None)
    active = AsyncMock(return_value=True)
    monkeypatch.setattr(system, "acp_mcp_turn_active", active)
    app = FastAPI()
    app.include_router(workflows.router)
    app.include_router(sessions.router)
    app.include_router(bg.router)
    app.add_middleware(AuthMiddleware)
    headers = {"authorization": f"Bearer {os.environ['INTERNAL_TOKEN']}", "x-orchestra-session-id": parent.id,
               mcp_proof.PROOF_HEADER: mcp_proof.issue_mcp_proof(parent.id), mcp_proof.ACP_MCP_TOKEN_HEADER: "turn"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state = SimpleNamespace(client=client, parent=parent, headers=headers, scope=scope,
                                active=active, jobs=jobs, created=[])

        async def launch(**options):
            data = {"description": "goal", "script": "log(1)", **options}
            response = await client.post("/api/workflows/run", json=data, headers=headers)
            assert response.status_code == 202, response.text
            state.run_id = response.json()["run_id"]
            state.job_id = response.json()["bg_job_id"]
            state.folder = runs.directory(state.run_id)
            state.grant = {mcp_proof.WORKFLOW_ID_HEADER: state.run_id,
                           mcp_proof.WORKFLOW_TOKEN_HEADER: mcp_proof.issue_workflow_token(state.run_id, parent.id)}
            return response.json()

        async def create(**kwargs):
            state.created.append(kwargs)
            await asyncio.sleep(0)
            worker = AgentSession(id=str(uuid.uuid4()), name=kwargs["name"], scope=scope, cwd=scope,
                                  parent_name=kwargs["parent_name"], parent_id=kwargs["parent_id"],
                                  role=kwargs["role"], model=kwargs["model"], branch="task-V-42",
                                  disabled_tools=kwargs["disabled_tools"])
            db.save_session(worker._to_db_dict())
            return worker

        state.launch = launch
        state.fake_create = create
        yield state


def child(site, **changes):
    return {"scope": site.scope, "parent_name": "boss", "name": "probe", "cwd": site.scope,
            "use_worktree": True, "repo_path": site.scope, "model": "hubastra", "role": "worker",
            "initial_task_title": "test", "initial_delivery_id": str(uuid.uuid4()), **changes}


@pytest.mark.asyncio
async def test_launch_binding_paths_and_actual_runner_environment(site, tmp_path):
    source = tmp_path / "test.py"
    source.write_text("import os\nlog(sorted(os.environ))")
    result = await site.launch(script="", script_path="test.py", args={"case": 1})
    site.active.assert_awaited_once()
    assert str(site.folder / "results.json") == result["results_path"]
    assert (site.folder / "script.py").read_text() == source.read_text()
    request = json.loads((site.folder / "request.json").read_text())
    assert request["script_path"] == "test.py"
    assert request["args"] == {"case": 1} and request["timeout_s"] == 3600 and request["max_workers"] == 8
    job = db.bg_get_job(site.job_id)
    config = json.loads(job["config"])
    assert job["target_session_id"] == site.parent.id and config["agent_workload"]
    assert config["workflow_run_id"] == site.run_id and site.grant[mcp_proof.WORKFLOW_TOKEN_HEADER] not in job["config"]
    cmd, env = runs.runner_command(site.run_id, site.job_id)
    assert len(env) == 7 and "INTERNAL_TOKEN" not in env
    expected = hmac.new(os.environ["INTERNAL_TOKEN"].encode(),
                        f"wf-run:{site.run_id}:{site.parent.id}".encode(), hashlib.sha256).hexdigest()
    assert env["ORCHESTRA_WORKFLOW_TOKEN"] == expected and expected not in str(cmd)
    proc = subprocess.run(cmd, cwd=config["cwd"], capture_output=True, text=True, timeout=15,
                          env=dict(env, INTERNAL_TOKEN="private", ORCHESTRA_MCP_PROOF="proof", ORCHESTRA_ACP_MCP_TOKEN="acp"))
    assert proc.returncode == 0 and str(sorted(env)) in proc.stdout, proc.stderr
    status = await site.client.get(f"/api/workflows/{site.run_id}", headers=site.headers)
    assert status.json()["results_path"] == result["results_path"] and status.json()["journal"]


@pytest.mark.asyncio
async def test_real_runner_survives_web_controller_replacement(site, tmp_path, monkeypatch):
    from app.runner.daemon import RunnerDaemon

    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    socket = tmp_path / "wf.sock"
    daemon = RunnerDaemon(socket_path=socket, state_dir=tmp_path / "runner", cgroup_root=tmp_path / "unused")
    old = BgJobManager(socket_path=socket)
    new = BgJobManager(socket_path=socket)
    recorded = asyncio.Event()
    watch = old._watch_runner_run

    async def watching(*args):
        recorded.set()
        return await watch(*args)

    monkeypatch.setattr(old, "_watch_runner_run", watching)
    monkeypatch.setattr(workflows, "bg_manager", old)
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(new, "_notify_job_target", notify)
    await daemon.start()
    try:
        await site.launch(script="import asyncio\nawait asyncio.sleep(0.3)\nlog('adopted')")
        task = old._tasks[site.job_id]
        await asyncio.wait_for(recorded.wait(), 5)
        await old.shutdown()
        await task
        assert runs.active(site.run_id)["bg_job_id"] == site.job_id
        await new.restore_from_db()
        await asyncio.wait_for(new._tasks[site.job_id], 15)
        assert db.bg_get_job(site.job_id)["status"] == "triggered"
        assert runs.read(site.run_id)["status"] == "completed"
        assert len(daemon.bg.list_jobs()) == 1 and "adopted" in notify.await_args.args[2]
    finally:
        await old.shutdown()
        await new.shutdown()
        await daemon.stop()


@pytest.mark.asyncio
async def test_launch_rejections(site, tmp_path):
    data = {"script": "pass", "description": "one line"}
    for fields, code in [({"script_path": "test.py"}, 422), ({"script": ""}, 422),
                         ({"timeout_s": 29}, 422), ({"max_workers": 25}, 422),
                         ({"description": "a\nb"}, 422), ({"cwd": ".."}, 403),
                         ({"script_path": "../other.py", "script": ""}, 403)]:
        response = await site.client.post("/api/workflows/run", headers=site.headers, json={**data, **fields})
        assert response.status_code == code, response.text
    for role, model, disabled in [("worker", "hubastra", []), ("orchestrator", "hubopus", []),
                                  ("orchestrator", "hub-claude-opus-5-5", []),
                                  ("full-cycle", "hubastra", ["workflow_run"])]:
        site.parent.role, site.parent.model, site.parent.disabled_tools = role, model, disabled
        db.save_session(site.parent._to_db_dict())
        response = await site.client.post("/api/workflows/run", headers=site.headers, json=data)
        assert response.status_code == 403
    assert not db.bg_get_active_all()


@pytest.mark.asyncio
async def test_sleeping_acp_parent_allows_only_registered_children_and_keyed_receipts(site, monkeypatch):
    await site.launch()
    site.active.return_value = False
    site.active.reset_mock()
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    data = child(site)
    response = await site.client.post("/api/sessions", json=data, headers=site.grant)
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    assert runs.workers(site.run_id)["probe"]["session_id"] == session_id
    assert site.created[0]["disabled_tools"] == ["workflow_run"] and site.created[0]["planned_initial_turn"]
    assert site.created[0]["parent_id"] == site.parent.id and site.created[0]["scope"] == site.scope
    assert (await site.client.post("/api/sessions", json=data, headers=site.grant)).json()["id"] == session_id
    assert len(site.created) == 1
    path = "/api/sessions/probe"
    for suffix in ["", "/logs"]:
        response = await site.client.get(path + suffix, params={"scope": site.scope}, headers=site.grant)
        assert response.status_code == 200, response.text
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", lambda *_: None)
    monkeypatch.setattr(message_deliveries, "ensure_target_runner", lambda *_: None)
    monkeypatch.setattr(manager, "preflight_message_delivery", AsyncMock())
    for action, delivery_id in [("initial-deliveries", data["initial_delivery_id"]), ("send", str(uuid.uuid4()))]:
        payload = dict(delivery_id=delivery_id, scope=site.scope, sender="boss", message="test")
        response = await site.client.post(f"{path}/{action}", headers=site.grant, json=payload)
        assert response.status_code == 202, response.text
        response = await site.client.get(f"/api/message-deliveries/{delivery_id}", headers=site.grant)
        assert response.json()["delivery_state"] == "QUEUED", response.text
    site.active.assert_not_awaited()
    assert (await site.client.post("/api/workflows/run", json={"script": "pass", "description": "new"},
                                   headers=site.headers)).status_code == 403
    old_grant = site.grant
    old_job = site.job_id
    site.active.return_value = True
    await site.launch()
    assert (await site.client.get(f"/api/message-deliveries/{delivery_id}", headers=site.grant)).status_code == 403
    assert (await site.client.get(path, params={"scope": site.scope}, headers=site.grant)).status_code == 403
    monkeypatch.setattr(site.jobs, "_notify_job_target", AsyncMock(return_value=None))
    assert (await site.jobs.cancel(old_job))["ok"]
    assert message_deliveries._row(delivery_id)["state"] == "CANCELLED"
    assert initial_deliveries.get_initial_delivery(data["initial_delivery_id"], site.scope)["delivery_state"] == "CANCELLED"
    assert (await site.client.get(path, params={"scope": site.scope}, headers=old_grant)).status_code == 403
    await site.client.post("/api/sessions", json=child(site, name="replacement"), headers=site.grant)
    session_id = runs.workers(site.run_id)["replacement"]["session_id"]
    db.archive_session(session_id)
    db.publish_ready_session(AgentSession(id="other", name="replacement", scope=site.scope, cwd=site.scope)._to_db_dict())
    response = await site.client.get("/api/sessions/replacement", params={"scope": site.scope}, headers=site.grant)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_inline_workflow_rejects_retired_recipes_before_allocating(site, monkeypatch):
    await site.launch()
    assert json.loads((site.folder / "request.json").read_text())["script_path"] == ""
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    for fields in ({"template": "review"}, {"initial_task_title": "[Template: review@abcdef12 (project)]\nTask"}):
        response = await site.client.post("/api/sessions", headers=site.grant, json=child(site, **fields))
        assert response.status_code == 410 and response.json()["code"] == "template_removed"
    assert not site.created
    response = await site.client.get("/api/worker-templates/review", headers=site.grant, params={"scope": site.scope})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_hard_allowlist_and_token_binding(site):
    await site.launch()
    for headers in [{mcp_proof.WORKFLOW_ID_HEADER: site.run_id},
                    {mcp_proof.WORKFLOW_TOKEN_HEADER: "wrong"}, {**site.grant, **site.headers},
                    {**site.grant, mcp_proof.WORKFLOW_TOKEN_HEADER: mcp_proof.issue_workflow_token(site.run_id, "other")}]:
        assert (await site.client.post("/api/sessions", headers=headers, json=child(site))).status_code == 403
    for url in ["/api/system/restart", "/api/restart_orchestra", "/api/merge-operations", "/api/tg/send-file",
                "/api/bg/jobs", "/api/tm/tasks", "/api/approvals", "/api/timers", "/api/workflows/run",
                "/api/sessions/boss/stop", "/api/sessions/other/send", "/api/sessions/boss/initial-deliveries"]:
        response = await site.client.post(url, headers=site.grant, json={"scope": site.scope})
        assert response.status_code == 403, url
    for url in ["/api/sessions", "/api/sessions/boss", "/api/sessions/boss/logs", "/api/sessions/boss/stream",
                "/api/sessions/boss/wip", "/api/bg/jobs", "/api/message-deliveries/" + str(uuid.uuid4())]:
        response = await site.client.get(url, headers=site.grant, params={"scope": site.scope})
        assert response.status_code == 403, url
    for change in [dict(parent_name="other"), dict(scope="/other"), dict(is_orchestrator=True),
                   dict(role="orchestrator"), dict(role="sub-orchestrator"), dict(role="unknown"),
                   dict(repo_path="/tmp"), dict(pipeline="other"), dict(standalone=True), dict(model="hubsonnet")]:
        response = await site.client.post("/api/sessions", headers=site.grant, json=child(site, **change))
        assert response.status_code == 403, (change, response.text)
    state = json.loads((site.folder / "state.json").read_text())
    (site.folder / "state.json").write_text(json.dumps(dict(state, max_workers=100)))
    assert (await site.client.post("/api/sessions", headers=site.grant, json=child(site))).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["ordinary"], indirect=True)
@pytest.mark.parametrize("model", ["hubopus", "hub-claude-opus-5-6"])
@pytest.mark.parametrize("granted", [False, True])
async def test_hubopus_workflow_child_with_or_without_studio_grant(site, model, granted, tmp_path, monkeypatch):
    await site.launch()
    projects = tmp_path / "hub-projects.json"
    projects.write_text(json.dumps({site.scope: {"allow_hub_claude": granted}}))
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(projects))
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    response = await site.client.post("/api/sessions", json=child(site, model=model), headers=site.grant)
    if not granted:
        assert response.status_code == 403, response.text
        assert "designated studio project" in response.text
        assert site.created == []
        assert runs.workers(site.run_id) == {}
        return
    assert response.status_code == 201, response.text
    assert site.created[0]["model"] == "hub-claude-opus-5-6"
    assert site.created[0]["disabled_tools"] == ["workflow_run"]
    assert runs.workers(site.run_id)["probe"]["model"] == "hub-claude-opus-5-6"


@pytest.mark.asyncio
@pytest.mark.parametrize("site,direct,reason", [
    ("ordinary", "claude", "designated studio project"),
    ("ordinary", "codex", "designated studio project"),
    ("studio-alpha", "codex", "direct Claude relay"),
    ("studio-alpha", "claude", None),
], indirect=["site"])
@pytest.mark.parametrize("model,canonical", [
    ("hubsonnet", "hub-claude-sonnet-5-6"),
    ("hub-claude-sonnet-5-6", "hub-claude-sonnet-5-6"),
    ("hubopus", "hub-claude-opus-5-6"),
    ("hub-claude-opus-5-6", "hub-claude-opus-5-6"),
])
async def test_hub_claude_requires_studio_scope_and_direct_relay(
    site, direct, reason, model, canonical, monkeypatch,
):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", direct)
    await site.launch()
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    response = await site.client.post("/api/sessions", json=child(site, model=model), headers=site.grant)
    if reason:
        assert response.status_code == 403, response.text
        assert reason in response.text and not site.created
        assert runs.workers(site.run_id) == {}
    else:
        assert response.status_code == 201, response.text
        assert site.created[0]["model"] == canonical
        assert runs.workers(site.run_id)["probe"]["model"] == canonical


@pytest.mark.asyncio
async def test_pinned_scope_and_manual_model_refusals(site, tmp_path, monkeypatch):
    await site.launch()
    for model in ["sol", "hubluna", "hub-gpt-6-terra"]:
        response = await site.client.post("/api/sessions", json=child(site, model=model), headers=site.grant)
        assert response.status_code in {403, 409, 422}, response.text
    accounts = tmp_path / "accounts.json"
    accounts.write_text(json.dumps({"accounts": {}, "scope_policies": {site.scope: {"deny_hub": True}}}))
    monkeypatch.setenv("ORCHESTRA_PROVIDER_ACCOUNTS_FILE", str(accounts))
    for model in ["hubastra", "hubopus", "hubopus55", "hub-claude-opus-5-5", "hubsonnet", "hubsonnet55"]:
        response = await site.client.post("/api/sessions", json=child(site, model=model), headers=site.grant)
        assert response.status_code == 403 and "denies Relay Hub" in response.text, (model, response.text)


@pytest.mark.asyncio
async def test_cap_held_across_concurrent_spawn_and_delete_guard(site, monkeypatch):
    await site.launch(max_workers=1)
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    responses = await asyncio.gather(*(site.client.post("/api/sessions", headers=site.grant,
        json=child(site, name=name)) for name in ("first", "second")))
    assert sorted(response.status_code for response in responses) == [201, 403]
    assert len(site.created) == 1
    name = site.created[0]["name"]
    path = f"/api/sessions/{name}"
    params = {"scope": site.scope}
    for query in [{"scope": "/other"}, {**params, "force": "true"}]:
        assert (await site.client.delete(path, headers=site.grant, params=query)).status_code == 403
    inspect = AsyncMock(return_value={"dirty": False, "unmerged_commits": ["commit"]})
    monkeypatch.setattr(sessions, "session_wip", inspect)
    remove = AsyncMock()
    monkeypatch.setattr(manager, "remove", remove)
    assert (await site.client.delete(path, headers=site.grant, params=params)).status_code == 403
    remove.assert_not_called()
    inspect.return_value["unmerged_commits"] = []
    response = await site.client.delete(path, headers=site.grant, params=params)
    assert response.status_code == 200, response.text
    remove.assert_awaited_once_with(runs.workers(site.run_id)[name]["session_id"], force=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "failed", "timed_out", "cancelled"])
async def test_bg_job_terminal_revokes_and_reaps_only_clean_workers(site, monkeypatch, outcome):
    await site.launch()
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    for name in ("clean", "dirty", "commit", "keep", "unknown"):
        response = await site.client.post("/api/sessions", headers=site.grant,
                                          json=child(site, name=name, keep_branch=name == "keep"))
        assert response.status_code == 201, response.text
    roster = runs.workers(site.run_id)
    running = manager.get_by_name("dirty", site.scope)
    running.loaded = True
    running.status = AgentStatus.RUNNING
    manager.sessions[running.id] = running
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop_worker", stop)

    async def wip(name, scope):
        if name == "unknown":
            return {"error": "git unavailable"}
        return {"dirty": name == "dirty", "unmerged_commits": int(name == "commit")}

    monkeypatch.setattr(sessions, "session_wip", wip)
    remove = AsyncMock()
    monkeypatch.setattr(manager, "remove", remove)
    jobs = site.jobs
    jobs._workflows[site.job_id] = site.run_id
    monkeypatch.setattr(jobs, "_notify_job_target", AsyncMock(return_value=None))
    if outcome == "cancelled":
        assert (await jobs.cancel(site.job_id))["ok"]
    elif outcome == "timed_out":
        await jobs._expire_notify(site.job_id, "test", "boss", site.scope, 30)
    else:
        await jobs._finish_run(site.job_id, int(outcome == "failed"), "", "test", "boss", site.scope, None, "")
    assert runs.read(site.run_id)["status"] == ("failed" if outcome == "timed_out" else outcome)
    assert (await site.client.post("/api/sessions", json=child(site), headers=site.grant)).status_code == 403
    stop.assert_awaited_once_with(running.id)
    remove.assert_awaited_once_with(roster["clean"]["session_id"], force=False)


@pytest.mark.asyncio
async def test_deferred_tool_role_and_payload(monkeypatch):
    from app import acp_tools, mcp_stdio
    assert "workflow_run" in acp_tools._ORCHESTRA_MCP_TOOLS
    assert "workflow_run" not in mcp_stdio.EAGER_ORCHESTRA_TOOLS
    monkeypatch.setattr(mcp_stdio, "ACCESS_MODE", "full")
    monkeypatch.setattr(mcp_stdio, "DISABLED_TOOLS", [])
    monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", "1")
    for role in ("worker", "orchestrator", "sub-orchestrator", "full-cycle"):
        monkeypatch.setattr(mcp_stdio, "ROLE", role)
        tools = {tool.name: tool for tool in await mcp_stdio.mcp.list_tools()}
        assert "workflow_run" not in tools
        assert ("workflow_run" in tools["orchestra_tool_call"].description) == (role != "worker")
        assert ("orchestra-workflow" in get_role("default", role).skills) == (role != "worker")
    call = AsyncMock(return_value={"run_id": "wf-example"})
    monkeypatch.setattr(mcp_stdio, "_api", call)
    result = await mcp_stdio.workflow_run("goal", script="pass", args='{"tag":1}')
    assert result["run_id"] == "wf-example" and call.await_args.args == ("POST", "/api/workflows/run")
    assert call.await_args.kwargs["json"]["args"] == {"tag": 1}


def test_skill_strict_triggers():
    root = Path(".orchestra/pipelines/default/prompts/skills")
    audit = runpy.run_path(str(root / "skill-craft/scripts/audit_skills.py"))
    report = audit["scan_roots"]([root], strict_triggers=True)
    skill, = [item for item in report["skills"] if item["name"] == "orchestra-workflow"]
    assert not skill["errors"] and not skill["warnings"] and skill["size_bytes"] < 6144
    metadata, _ = audit["parse_frontmatter"](Path(skill["path"]).read_text())
    assert len(metadata["description"]) <= 240


@pytest.mark.asyncio
@pytest.mark.parametrize("model,canonical", [
    ("hubsonnet", "hub-claude-sonnet-5-6"),
    ("hubopus", "hub-claude-opus-5-6"),
])
async def test_studio_grant_applies_to_project_with_nested_repo(site, tmp_path, monkeypatch, model, canonical):
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "claude")
    config = tmp_path / "hub-projects.json"
    monkeypatch.setenv("ORCHESTRA_HUB_PROJECTS_FILE", str(config))
    config.write_text(json.dumps({site.scope: {"allow_hub_claude": True}}))
    repo = Path(site.scope) / "child"
    repo.mkdir()
    await site.launch()
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    response = await site.client.post("/api/sessions", headers=site.grant,
                                      json=child(site, model=model, repo_path=str(repo)))
    assert response.status_code == 201, response.text
    assert site.created[0]["model"] == canonical


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["cut", "inbox", "resuming", "interrupted"])
async def test_workflow_cleanup_preserves_restart_recovery(site, monkeypatch, stage):
    from app import restart_inbox

    await site.launch()
    monkeypatch.setattr(manager, "create_session", site.fake_create)
    data = child(site)
    response = await site.client.post("/api/sessions", headers=site.grant, json=data)
    assert response.status_code == 201
    worker = runs.workers(site.run_id)["probe"]
    session = manager.get_by_name("probe", site.scope)
    session.loaded = True
    manager.sessions[session.id] = session
    monkeypatch.setattr(initial_deliveries, "ensure_delivery_runner", lambda _: None)
    delivery_id = data["initial_delivery_id"]
    path = "/api/sessions/probe"
    response = await site.client.post(path + "/initial-deliveries", headers=site.grant,
        json=dict(delivery_id=delivery_id, scope=site.scope, sender="boss", message="test"))
    assert response.status_code == 202, response.text
    if stage == "cut":
        with db._conn() as connection:
            connection.execute("INSERT INTO restart_cut_turns VALUES (?)", (session.id,))
    elif stage == "inbox":
        restart_inbox.enqueue(session.id, "pending")
    elif stage == "resuming":
        session.status = AgentStatus.RUNNING
        session._restart_recovery_turn = True
    else:
        session.status = AgentStatus.INTERRUPTED
    receipt = await site.client.get(f"/api/message-deliveries/{delivery_id}", headers=site.grant)
    assert receipt.json()["restart_pending"] is True
    monkeypatch.setattr(sessions, "session_wip", AsyncMock(return_value={"dirty": False, "unmerged_commits": []}))
    stop, remove = AsyncMock(), AsyncMock()
    monkeypatch.setattr(manager, "stop_worker", stop)
    monkeypatch.setattr(manager, "remove", remove)
    params = {"scope": site.scope}
    assert (await site.client.post(path + "/stop", headers=site.grant, json=params)).status_code == 409
    assert (await site.client.delete(path, headers=site.grant, params=params)).status_code in {400, 409}
    await runs.cleanup_worker(runs.read(site.run_id), worker)
    stop.assert_not_called()
    remove.assert_not_called()
    assert initial_deliveries.get_initial_delivery(delivery_id, site.scope)["delivery_state"] == "QUEUED"


@pytest.mark.asyncio
@pytest.mark.parametrize("script,from_file", [("return 'private-marker'", False), ("if private_marker", True)])
async def test_bad_workflow_creates_no_run(site, tmp_path, script, from_file):
    data = {"description": "invalid", "script": script}
    if from_file:
        (tmp_path / "bad.py").write_text(data.pop("script"))
        data["script_path"] = "bad.py"
    response = await site.client.post("/api/workflows/run", json=data, headers=site.headers)
    assert response.status_code == 400
    assert "line 1" in response.json()["detail"] and "private" not in response.text
    assert not list(bg.WORKFLOW_RUNS_DIR.glob("wf-*"))
