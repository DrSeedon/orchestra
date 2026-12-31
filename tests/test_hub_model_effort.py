"""Offline session, transport and recovery tests for model-scoped effort choices."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from fastapi import Response

from app import acp_mux, db, hub_relay, mcp_stdio, models, pipeline
from app.acp_mux_client import MuxTurnEnd
from app.antigravity_acp import AcpProfile, AcpSessionError, select_model
from app.backend_antigravity import AntigravityBackend
from app.backend_claude import ClaudeBackend
from app.backend_codex import CodexBackend
from app.backend_hub import HUB_MODELS, HubBackend, HubError
from app.manager import SessionManager
from app.routes import sessions, system
from tests.test_hub_effort import setup

PAIRS = [
    ("hubopus", "hub-claude-opus-5-6", "max", "effort"),
    ("hubastra", "hub-gpt-6.3-astra", "max", "reasoningEffort"),
    ("hubneon", "hub-gemini-4-neon", "xhigh", "reasoningEffort"),
]
LEGACY_PAIRS = [
    ("hubopus55", "hub-claude-opus-5-5", "max", "effort"),
    ("hubopus55", "hub-claude-opus-5-5", "xhigh", "effort"),
    *PAIRS[1:],
]
NEON = "gemini-4-neon-xhigh"


@pytest.fixture(autouse=True)
def offline(isolated_hub_env, tmp_path, monkeypatch):
    db.init_db()
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "all")
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", tmp_path.name)
    monkeypatch.setattr(sessions, "manager", SessionManager())
    monkeypatch.setattr(system, "_is_safe_path", lambda path: path == str(tmp_path))
    monkeypatch.setattr(mcp_stdio, "SCOPE", str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,model,level,selector,direct", [
    ("hubopus", "hub-claude-opus-5-6", level, "effort", True)
    for level in ("xhigh", "max")
] + [
    (*pair, True) for pair in PAIRS
] + [
    (*pair, False) for pair in PAIRS[1:]
])
async def test_spawn_route_mcp_and_reload(alias, model, level, selector, direct, tmp_path, monkeypatch, configured_hub):
    if not direct:
        monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    spec = pipeline.RoleSpec(label="test", kind="worker", effort={alias: level})
    assert spec.effort == {model: level}
    assert pipeline.resolve_effort(spec.effort, alias, "hub") == level
    assert pipeline.resolve_effort(pipeline.get_role("default", "worker").effort, model, "hub") == "high"
    api = AsyncMock(return_value={"worktree_path": "/wt", "branch": "task-1/w", "repo_path": "/s",
                                 "git_common_dir": "/s/.git", "ok": True})
    monkeypatch.setattr(mcp_stdio, "_api", api)
    await mcp_stdio.spawn_worker("w", "task", str(tmp_path), alias, task_id="1", effort=level)
    assert api.await_args_list[0].kwargs["json"]["effort"] == level
    request = sessions.CreateSessionRequest(name="worker", cwd=str(tmp_path), model=alias,
                                            effort=level, parent_name="parent")
    result = await sessions.create_session(request)
    assert isinstance(result, dict), result.body
    worker = sessions.manager.sessions[result["id"]]
    await worker._drain_persist()
    row = db.get_session(worker.id)
    assert row["model"] == model and row["effort"] == level and row["effort_pinned"]
    assert row["persistent_deadline_at"] is None
    assert SessionManager._hydrate_row(row).to_dict()["effort"] == level
    restored = await SessionManager()._load_from_db(row)
    for session in (worker, restored):
        assert not await session._apply_manifest_effort()
        assert session.to_dict()["effort"] == level
        backend = session._make_backend()
        if not direct:
            assert isinstance(backend, HubBackend) and backend._effort == level
        elif alias == "hubneon":
            assert (backend.model, backend.effort) == (NEON, level)
        elif alias == "hubastra":
            assert backend.reasoning_effort == level
        else:
            assert (backend._make_client().options.model, backend._effort) == ("claude-opus-5-6", level)
        await session._drain_persist()


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True])
async def test_legacy_opus_refreshes_only_unpinned_effort(tmp_path, pinned):
    from app.session import AgentSession

    original = AgentSession(
        id="legacy", name="legacy", scope=str(tmp_path), cwd=str(tmp_path),
        model=models.HUB_OPUS55_MODEL, backend_type="claude", session_id="original",
        pipeline="default", role="worker", effort="xhigh", effort_pinned=pinned,
    )
    db.save_session(original._to_db_dict())
    restored = await SessionManager()._load_from_db(db.get_session(original.id))
    assert await restored._apply_manifest_effort() == (not pinned)
    opts = restored._make_backend()._make_client().options
    expected = "xhigh" if pinned else "high"
    assert (opts.model, opts.resume, opts.effort) == ("claude-opus-5-5", "original", expected)
    await restored._drain_persist()
    assert db.get_session(original.id)["effort"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,level", [
    ("hubneon", "max"), ("hubhelium", "xhigh"), ("hubhelium", "max"),
    ("hubastra62", "max"), ("hubsol", "max"), ("astra", "max"), ("opus", "max"),
    ("agy-neon", "xhigh"), ("hubhydrogen", "xhigh"), ("hubastra", "xhigh"),
    *(("hubastra", level) for level in ("medium", "low", "", "ultra")),
])
async def test_other_overrides_rejected_before_allocation(alias, level, tmp_path, monkeypatch):
    api = AsyncMock()
    monkeypatch.setattr(mcp_stdio, "_api", api)
    with pytest.raises(mcp_stdio.ApiToolError):
        await mcp_stdio.spawn_worker("w", "task", str(tmp_path), alias, task_id="1", effort=level)
    api.assert_not_awaited()
    with pytest.raises(ValueError):
        sessions.CreateSessionRequest(name="w", cwd=str(tmp_path), model=alias, effort=level)
    with pytest.raises(ValueError):
        await sessions.manager.create_session("w", str(tmp_path), str(tmp_path), alias, effort_override=level)
    assert not db.get_all_sessions()


@pytest.mark.asyncio
async def test_schema_access_and_deadline_guards(tmp_path, monkeypatch):
    for compact in ("0", "1"):
        monkeypatch.setenv("ORCHESTRA_MCP_COMPACT", compact)
        tool = next(t for t in await mcp_stdio.mcp.list_tools() if t.name == "spawn_worker")
        effort_prop = tool.inputSchema["properties"]["effort"]
        enum_vals = effort_prop.get("enum") or next(
            branch["enum"] for branch in effort_prop.get("anyOf", []) if "enum" in branch
        )
        assert set(enum_vals) == {"high", "max", "xhigh", "persistent"}
        assert "" not in enum_vals
    args = dict(name="worker", cwd=str(tmp_path), model="hubastra", effort="max")
    response = await sessions.create_session(sessions.CreateSessionRequest(**args, persistent_deadline_seconds=7200))
    assert response.status_code == 400
    models.set_model_flags(models.HUB_ASTRA_MODEL, agents=False)
    response = await sessions.create_session(sessions.CreateSessionRequest(**args, parent_name="parent"))
    assert response.status_code == 409 and b"disabled" in response.body
    assert not db.get_all_sessions()
    assert (await sessions.change_model("worker", {"scope": str(tmp_path), "model": "hubastra",
                                                     "effort": "max"})).status_code == 400


@pytest.mark.parametrize("resume", [None, "original"])
@pytest.mark.parametrize("capture", ["0", "1"])
@pytest.mark.parametrize("level", [None, "xhigh", "max"])
@pytest.mark.parametrize("model,underlying", [
    ("hub-claude-opus-5-6", "claude-opus-5-6"),
    ("hub-claude-opus-5-5", "claude-opus-5-5"),
])
def test_native_claude_effort_cold_and_warm(tmp_path, monkeypatch, resume, capture, level, model, underlying):
    monkeypatch.setenv("ORCHESTRA_CAPTURE_THINKING", capture)
    claude = ClaudeBackend(model, str(tmp_path), effort=level, resume_session_id=resume)
    opts = claude._make_client().options
    assert (opts.model, opts.effort, opts.resume) == (underlying, level or "high", resume)
    if level:
        assert opts.thinking["type"] == "adaptive"
    argv = SubprocessCLITransport(prompt="task", options=opts)._build_command()
    assert argv[argv.index("--effort") + 1] == (level or "high")


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [None, "original"])
@pytest.mark.parametrize("capture", ["0", "1"])
async def test_native_cli_cold_and_warm(tmp_path, monkeypatch, resume, capture):
    monkeypatch.setenv("ORCHESTRA_CAPTURE_THINKING", capture)
    codex = CodexBackend(models.HUB_ASTRA_MODEL, str(tmp_path), reasoning_effort="max", resume_thread_id=resume)
    assert 'model_reasoning_effort="max"' in codex._codex_command()
    codex._reload_stale_managed_config_before_turn = AsyncMock()
    codex._proc = SimpleNamespace(returncode=None)
    codex._thread_id = resume or "new"
    codex._request = AsyncMock(return_value={"turn": {"id": "turn"}})
    await codex.send("task")
    assert codex._request.await_args.args == ("turn/start", {
        "threadId": resume or "new", "model": "gpt-6.3-astra",
        "effort": "max", "input": [{"type": "text", "text": "task"}],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,model,level,selector", LEGACY_PAIRS)
async def test_legacy_requires_fresh_capabilities_and_exact_selector(alias, model, level, selector, tmp_path):
    _, hub, state = setup()
    assert models.resolve_model(alias) == model
    backend = HubBackend(model, str(tmp_path), scope=str(tmp_path), effort=level)
    with pytest.raises(ValueError, match="unsupported"):
        HubBackend(model, ".", effort="unsupported")
    with pytest.raises(ValueError, match="unsupported"):
        hub_relay.relay_effort(model, "unsupported")
    instance, remote = HUB_MODELS[model]
    option = {"id": selector, "type": "select", "options": [{"id": level}]}
    provider = {"providerInstanceId": instance, "models": [{"id": remote, "options": [option]}]}
    hub.catalog = {"providers": []}
    with pytest.raises(ValueError):
        await backend._start(hub, state, "task")
    hub.catalog["providers"].append(provider)
    assert await backend._start(hub, state, "task") == "run"
    assert await backend._start(hub, state, "resume") == "run"
    calls = [(name, args["modelSelection"]) for name, args in hub.calls if "modelSelection" in args]
    assert calls == [(name, {"model": remote, "instanceId": instance, "options": {selector: level}})
                     for name in ("t3_thread_launch", "t3_thread_configure")]
    backend._mc = hub
    await backend.retarget_model(model, effort="high")
    assert backend._effort == level
    hub.calls.clear()
    option["id"] = "effort" if selector == "reasoningEffort" else "reasoningEffort"
    with pytest.raises(ValueError):
        await backend._start(hub, state, "task")
    option.update(id=selector, options=[{"id": "high"}])
    with pytest.raises(ValueError):
        await backend._start(hub, state, "task")
    assert [name for name, _ in hub.calls] == ["orchestrator_capabilities"] * 2
    option["options"].append({"id": level})
    hub.tool_call = AsyncMock(side_effect=[hub.catalog, HubError("effort refused")])
    with pytest.raises(HubError):
        await backend._start(hub, state, "task")
    assert hub.tool_call.await_count == 2 and state.thread_id == "thread"


def neon_context(tmp_path, model=models.HUB_NEON_MODEL):
    return SimpleNamespace(model=model, effort="xhigh", profile="", cwd=str(tmp_path), system_prompt="",
                           mcp_servers={}, context_limit=1_000_000, resume_session_id="sid")


def split(level, levels=("high", "xhigh")):
    return {"configOptions": [
        {"id": "model", "currentValue": "gemini-4-neon", "options": [{"value": "gemini-4-neon"}]},
        {"id": "thought_level", "currentValue": level, "options": [{"value": v} for v in levels]},
    ]}


@pytest.mark.asyncio
async def test_neon_exact_relay_acp_and_mux(tmp_path):
    backend = AntigravityBackend(neon_context(tmp_path))
    assert backend.model == NEON and backend.effort == "xhigh"
    end = backend._end(ok=True, reason="end_turn", terminal={}, usage={
        "input_tokens": 1_000_000, "cache_read_tokens": 1_000_000, "output_tokens": 100_000,
    }).metadata
    assert end["api_equivalent_usd"] == 4.65 and end["cost_usd"] == 0
    assert acp_mux._model_request(backend.model, backend.effort, hub_relay=True) == (NEON, "xhigh")
    owner = backend._owner = AcpProfile(tmp_path, relay_spec={})
    owner.remember_model_state("sid", split("high"))
    owner.request = AsyncMock(return_value=split("xhigh"))
    await backend._select_model()
    await backend._select_model()
    owner.request.assert_awaited_once_with("session/set_config_option", {
        "configId": "thought_level", "sessionId": "sid", "value": "xhigh"})
    assert backend._selected_model == NEON
    owner.remember_model_state("sid", split("high", ["high"]))
    with pytest.raises(AcpSessionError, match="not advertised"):
        await backend._select_model()
    owner.remember_model_state("sid", split("high"))
    owner.request.return_value = split("high")
    with pytest.raises(AcpSessionError, match="not confirmed"):
        await backend._select_model()
    backend._mux = AsyncMock(connected=False)
    backend._mux.prepare_session.return_value = dict(sessionId="sid", model=NEON, epoch=1, generation=1,
                                                     mcpGrantToken="fixture", status="resumed")
    await backend._prepare_mux()
    request = backend._mux.prepare_session.await_args.kwargs
    assert (request["model"], request["effort"], request["resume_session_id"]) == (NEON, "xhigh", "sid")

    async def prompt(**kwargs):
        assert (kwargs["model"], kwargs["effort"]) == (NEON, "xhigh")
        yield MuxTurnEnd({"stopReason": "end_turn"})

    backend._mux.minor = 0
    backend._mux.prompt_turn = prompt
    assert await backend._mux_prompt([], "turn", "step", False, "user", None, None) == {"stopReason": "end_turn"}
    backend._mux.prepare_session.return_value["model"] = "gemini-4-neon-high"
    with pytest.raises(AcpSessionError, match="not confirmed"):
        await backend._prepare_mux(new=True)
    assert backend._mux_lease is None


@pytest.mark.asyncio
async def test_no_local_or_helium_widening(tmp_path):
    for model in ("agy-neon", "hubhelium", "agy-helium"):
        canonical = models.resolve_model(model)
        with pytest.raises(ValueError, match="xhigh"):
            pipeline.RoleSpec(label="test", kind="worker", effort={model: "xhigh"})
        with pytest.raises(ValueError, match="xhigh"):
            pipeline.resolve_effort("xhigh", canonical, "antigravity")
        with pytest.raises(ValueError, match="xhigh"):
            AntigravityBackend(neon_context(tmp_path, canonical))
    for model, relay in ((NEON, False), ("gemini-4-neon-high", False), ("gemini-helium-high", True),
                         ("gemini-4-hydrogen-high", True), ("gemini-helium-xhigh", True)):
        with pytest.raises(AcpSessionError):
            acp_mux._model_request(model, "xhigh", hub_relay=relay)
    local = AcpProfile(tmp_path)
    local.remember_model_state("sid", split("xhigh"))
    with pytest.raises(AcpSessionError):
        await select_model(local, "sid", "gemini-4-neon-high", "xhigh")
    with pytest.raises(ValueError):
        models.resolve_model("antigravity/" + NEON)
    with pytest.raises(ValueError, match="max"):
        hub_relay.relay_effort("hubneon", "max")
    with pytest.raises(ValueError, match="max"):
        HubBackend(models.HUB_NEON_MODEL, ".", effort="max")


@pytest.mark.asyncio
@pytest.mark.parametrize("old,new,level", [
    ("hubneon", "hubhelium", "xhigh"), ("hubastra", "hubsol", "max"), ("hubopus", "hubneon", "max"),
    ("hubopus", "hubneon", "xhigh"),
])
async def test_switch_drops_only_previous_model_override(tmp_path, old, new, level):
    worker = await sessions.manager.create_session("worker", str(tmp_path), str(tmp_path), old,
                                                   effort_override=level)
    worker._backend = worker._make_backend()
    outcome = await worker.change_model(models.resolve_model(new), clean_handoff=old == "hubopus")
    assert outcome["ok"], outcome
    await worker._drain_persist()
    assert worker.effort == "high" and not worker.effort_pinned
    assert db.get_session(worker.id)["effort_pinned"] == 0
    if old == "hubneon":
        assert (worker._backend.model, worker._backend.effort) == ("gemini-helium-high", "high")
    await worker.abort_unpublished()


@pytest.mark.asyncio
async def test_switch_rollback_restores_neon_override(tmp_path, monkeypatch):
    worker = await sessions.manager.create_session("worker", str(tmp_path), str(tmp_path), "hubneon",
                                                   effort_override="xhigh")
    await worker._drain_persist()
    worker._backend = worker._make_backend()

    def fail_write(*args):
        raise OSError("synthetic database failure")

    with monkeypatch.context() as patch:
        patch.setattr("app.session.save_session", fail_write)
        result = await worker.change_model(models.HUB_HELIUM_MODEL)
    assert result["error_code"] == "antigravity_in_place_switch_persistence_failed"
    assert worker.model == models.HUB_NEON_MODEL and worker.effort_pinned
    assert (worker._backend.model, worker._backend.effort) == (NEON, "xhigh")
    assert db.get_session(worker.id)["effort_pinned"] == 1
    await worker.abort_unpublished()


def test_additive_column_defaults_to_manifest_on_existing_rows():
    with db._conn() as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN effort_pinned")
        conn.execute("INSERT INTO sessions(id,name,scope,cwd,model,created_at,effort) "
                     "VALUES ('w','w','/s','/s',?,'2026-01-01','high')", (models.HUB_NEON_MODEL,))
    db.init_db()
    db.init_db()
    assert db.get_session("w")["effort_pinned"] == 0


@pytest.mark.asyncio
async def test_dashboard_only_offers_direct_opt_ins_and_resets_on_model_change(monkeypatch):
    catalog = (await system.list_models(Response()))["models"]
    choices = {m["id"]: m["orchestrator_effort"] for m in catalog if "orchestrator_effort" in m}
    assert choices == {model: level for _, model, level, _ in PAIRS}
    monkeypatch.setenv("ORCHESTRA_HUB_DIRECT_PROVIDERS", "")
    assert not any("orchestrator_effort" in m for m in (await system.list_models(Response()))["models"])
    source = (Path(__file__).resolve().parents[1] / "app/static/js/app.js").read_text()
    script = source[source.index("function _renderOrchEffort("):source.index("async function _loadModelsNow(")]
    script += source[source.index("async function createOrchestrator("):source.index("async function restartServer(")]
    script += """
const assert = require('node:assert/strict');
const _MODELS = JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const input = {type:'checkbox', dataset:{}}, model = {}, row = {};
const controls = {'#orch-model':model, '#orch-effort':input, '#orch-effort-row':row};
const $ = id => controls[id] ||= {value:'fixture', classList:{add(){}, remove(){}}};
let bodies = [];
function api(path, args) { bodies.push(JSON.parse(args.body)); }
const T = s => s, _modelReasonForSelection = () => '', closeModal = () => {},
      loadOrchestrators = () => {}, selectOrchestrator = () => {};
(async () => {
    for (const m of _MODELS.filter(m => m.orchestrator_effort)) {
        $('#orch-name').value = $('#orch-cwd').value = 'fixture';
        _renderOrchEffort(model.value = m.id);
        assert.equal(input.checked, false);
        assert.equal(row.hidden, false);
        input.checked = true;
        _renderOrchEffort(model.value);
        await createOrchestrator();
        assert.equal(bodies.at(-1).effort, m.orchestrator_effort);
        _renderOrchEffort(model.value = 'hub-gemini-4-helium');
        assert.equal(row.hidden, true);
        assert.equal(input.checked, false);
        $('#orch-name').value = $('#orch-cwd').value = 'fixture';
        await createOrchestrator();
        assert.ok(!('effort' in bodies.at(-1)));
    }
})().catch(err => {console.error(err); process.exitCode = 1;});
"""
    subprocess.run(["node", "-e", script], input=json.dumps(catalog), text=True, check=True, timeout=10)
