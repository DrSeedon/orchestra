"""V-1025: pipeline effort survives the hub boundary; all hub calls are fake."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.backend_hub import HubBackend
from app import hub_workspace as hw
from app.pipeline import get_role, resolve_effort


def capabilities():
    def model(name, option, values):
        return {"id": name, "options": [{"id": option, "type": "select",
                "options": [{"id": v} for v in values]}]}
    return {"providers": [
        {"providerInstanceId": "codex", "models": [
            model("gpt-6.2-sol", "reasoningEffort", ["low", "medium", "high", "xhigh", "ultra"]),
            model("gpt-6-luna", "reasoningEffort", ["low", "medium", "high"])]},
        {"providerInstanceId": "claudeAgent", "models": [
            model("claude-opus-5-5", "effort", ["low", "medium", "high"])]}]}


class Hub:
    def __init__(self):
        self.calls = []
        self.catalog = capabilities()

    async def tool_call(self, name, args):
        self.calls.append((name, args))
        if name == "orchestrator_capabilities":
            return self.catalog
        return {"threadId": "thread", "runId": "run"}


@pytest.fixture
def studio_scope(tmp_path, monkeypatch):
    scope = tmp_path / "studio-alpha"
    scope.mkdir()
    monkeypatch.setenv("ORCHESTRA_STUDIO_PATH_TOKENS", scope.name)
    return str(scope)


def setup(effort="high", *, model="hub-gpt-6.2-sol", **kwargs):
    backend = HubBackend(model, ".", effort=effort, **kwargs)
    hub = Hub()
    backend._mc = hub
    state = hw.WorkspaceState("workspace", ".", "/synthetic/copy", project_id="project")
    state.save = lambda: None
    backend._state = state
    backend._ssh = SimpleNamespace(assert_file_policy=AsyncMock())
    return backend, hub, state


@pytest.mark.asyncio
async def test_launch_carries_effort():
    backend, hub, state = setup()
    assert await backend._start(hub, state, "task") == "run"
    assert hub.calls[-1] == ("t3_thread_launch", {
        "title": "workspace", "projectId": "project", "message": "task", "runtimeMode": "full-access",
        "modelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol",
                           "options": {"reasoningEffort": "high"}}})


@pytest.mark.asyncio
async def test_configure_carries_effort_and_reuses_catalog():
    backend, hub, state = setup()
    await backend._start(hub, state, "task")
    await backend.retarget_model("hub-gpt-6.2-sol")
    assert hub.calls[-1] == ("t3_thread_configure", {"threadId": "thread", "modelSelection": {
        "instanceId": "codex", "model": "gpt-6.2-sol", "options": {"reasoningEffort": "high"}}})
    assert sum(name == "orchestrator_capabilities" for name, _ in hub.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("configure", [False, True])
async def test_unknown_effort_refused_before_mutation(configure):
    backend, hub, state = setup("bogus")
    state.thread_id = "thread" if configure else ""
    with pytest.raises(ValueError, match="bogus.*allowed values: low, medium, high, xhigh, ultra"):
        if configure:
            await backend.retarget_model("hub-gpt-6.2-sol")
        else:
            await backend._start(hub, state, "task")
    assert [name for name, _ in hub.calls] == ["orchestrator_capabilities"]
    assert state.thread_id == ("thread" if configure else "")


@pytest.mark.asyncio
async def test_value_is_validated_against_target_model():
    backend, hub, state = setup("ultra")
    await backend._start(hub, state, "task")
    backend._effort_options = None
    hub.catalog["providers"][0]["models"][0]["options"][0]["options"].pop()
    with pytest.raises(ValueError, match="gpt-6.2-sol.*ultra.*allowed values: low, medium, high, xhigh$"):
        await backend.retarget_model("hub-gpt-6.2-sol")
    assert backend.model == "hub-gpt-6.2-sol" and state.thread_id == "thread"


@pytest.mark.asyncio
async def test_missing_advertised_option_is_an_error():
    backend, hub, state = setup()
    hub.catalog["providers"] = []
    with pytest.raises(ValueError, match="allowed values: \\(none advertised\\)"):
        await backend._start(hub, state, "task")
    assert len(hub.calls) == 1


@pytest.mark.asyncio
async def test_no_effort_omits_options_on_launch_and_configure():
    backend, hub, state = setup(None)
    await backend._start(hub, state, "task")
    await backend.retarget_model("hub-gpt-6.2-sol")
    assert [name for name, _ in hub.calls] == ["t3_thread_launch", "t3_thread_configure"]
    assert all("options" not in args["modelSelection"] for _, args in hub.calls)


@pytest.mark.asyncio
async def test_retarget_refuses_claude_without_changing_effort():
    backend, hub, state = setup(pipeline="default", role="worker")
    await backend._start(hub, state, "task")
    before = list(hub.calls)
    with pytest.raises(ValueError, match="hub_workers_require_sol"):
        await backend.retarget_model("hub-claude-haiku-5-5")
    assert hub.calls == before
    assert backend._effort == "high"
    await backend.retarget_model("hub-gpt-6.2-sol")
    assert hub.calls[-1][1]["modelSelection"]["options"] == {"reasoningEffort": "high"}


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
def test_hub_and_native_effort_policies(role):
    policy = get_role("default", role).effort
    assert resolve_effort(policy, "hub-gpt-6.2-sol", "hub") == "high"
    assert resolve_effort(policy, "hub-gemini-4-neon", "hub") == "high"
    for version in ("5-5", "5-6"):
        for family in ("opus", "sonnet"):
            model = f"claude-{family}-{version}"
            assert policy[f"hub-{model}"] == "high"
            assert resolve_effort(policy, f"hub-{model}", "hub") == "high"
            assert resolve_effort(policy, f"{model}[1m]", "claude") == ("xhigh" if family == "opus" else "high")


@pytest.mark.parametrize("alias", ["hubopus", "hubopus55"])
def test_opus_fallback_preserves_explicit_manifest_settings(alias):
    for policy in (None, {}, {"codex": "medium"}):
        assert resolve_effort(policy, alias, "hub") == "high"
        assert resolve_effort(policy, "opus", "claude") is None
    assert resolve_effort({"hub": "medium"}, alias, "hub") == "medium"
    assert resolve_effort("xhigh", alias, "hub") == "xhigh"


@pytest.mark.asyncio
async def test_legacy_opus_without_effort_configures_high_before_resume(studio_scope):
    _, hub, state = setup()
    state.thread_id = "original"
    backend = HubBackend("hub-claude-opus-5-5", studio_scope, scope=studio_scope, resume_session_id="original")
    await backend._start(hub, state, "resume")
    assert [name for name, _ in hub.calls] == [
        "orchestrator_capabilities", "t3_thread_configure", "t3_thread_send"]
    assert hub.calls[1][1]["modelSelection"]["options"] == {"effort": "high"}


@pytest.mark.asyncio
async def test_retarget_to_legacy_opus_without_role_uses_its_own_default(studio_scope):
    backend, hub, state = setup("medium", scope=studio_scope)
    state.thread_id = "original"
    await backend.retarget_model("hub-claude-opus-5-5")
    assert backend._effort == "high"
    assert hub.calls[-1][1]["modelSelection"]["options"] == {"effort": "high"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_effort,pipeline,role,override,expected", [
    (None, "", "", None, None),
    ("low", "default", "worker", None, "high"),
    (None, "default", "worker", "medium", "medium"),
])
async def test_retarget_from_legacy_opus_uses_destination_effort(
    source_effort, pipeline, role, override, expected, studio_scope,
):
    backend, hub, state = setup(source_effort, model="hub-claude-opus-5-5", pipeline=pipeline, role=role,
                                scope=studio_scope)
    state.thread_id = "original"
    await backend.retarget_model("hub-gpt-6.2-sol", effort=override)
    selection = {"instanceId": "codex", "model": "gpt-6.2-sol"}
    calls = []
    if expected is not None:
        selection["options"] = {"reasoningEffort": expected}
        calls.append(("orchestrator_capabilities", {}))
    calls.append(("t3_thread_configure", {"threadId": "original", "modelSelection": selection}))
    assert hub.calls == calls
    assert backend._effort == expected


@pytest.mark.asyncio
async def test_resumed_thread_receives_current_effort_before_send():
    backend, hub, state = setup("medium")
    state.thread_id = "thread"
    await backend._start(hub, state, "next turn")
    assert [name for name, _ in hub.calls] == [
        "orchestrator_capabilities", "t3_thread_configure", "t3_thread_send"]
    assert hub.calls[1][1]["modelSelection"]["options"] == {"reasoningEffort": "medium"}


@pytest.mark.asyncio
async def test_no_effort_no_thread_retarget_needs_no_connection():
    backend = HubBackend("hub-gpt-6.2-sol", ".")
    await backend.retarget_model("hub-gpt-6.2-sol")
    assert backend.model == "hub-gpt-6.2-sol" and backend._mc is None


def test_factory_keeps_effort_and_policy_context():
    from app.runtime_registry import BackendBuildContext, build_backend

    backend = build_backend("hub", BackendBuildContext(
        model="hub-gpt-6.2-sol", provider="openai", cwd=".", system_prompt="",
        resume_session_id=None, mcp_servers={}, is_orchestrator=False, scope=".",
        pipeline="default", role="worker", profile="", effort="high", context_limit=256000))
    assert backend._effort == "high"
    assert (backend._pipeline, backend._role) == ("default", "worker")


@pytest.mark.parametrize("role", ["orchestrator", "sub-orchestrator", "worker", "full-cycle"])
@pytest.mark.parametrize("model,expected", [
    ("hub-gemini-4-neon", "high"), ("hub-gemini-4-hydrogen", "high"),
])
def test_active_hub_gemini_routes_resolve_default_effort(role, model, expected):
    assert resolve_effort(get_role("default", role).effort, model, "hub") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("configure_fails", [False, True])
@pytest.mark.parametrize("initial_effort", ["low", "high"])
async def test_retarget_neon_keeps_resolved_high_effort_for_next_turn(configure_fails, initial_effort):
    backend, hub, state = setup(initial_effort, pipeline="default", role="worker")
    state.thread_id = "thread"
    hub.catalog["providers"].append({"providerInstanceId": "antigravity", "models": [{
        "id": "gemini-4-neon", "options": [{"id": "reasoningEffort", "type": "select",
            "options": [{"id": value} for value in ("medium", "high")]}],
    }]})
    if configure_fails:
        call = hub.tool_call

        async def refuse_configure(name, args):
            if name == "t3_thread_configure":
                raise RuntimeError("synthetic configure failure")
            return await call(name, args)

        hub.tool_call = refuse_configure
        with pytest.raises(RuntimeError, match="synthetic configure failure"):
            await backend.retarget_model("hub-gemini-4-neon")
        assert backend.model == "hub-gpt-6.2-sol" and backend._effort == initial_effort
        return
    await backend.retarget_model("hub-gemini-4-neon")
    assert backend.model == "hub-gemini-4-neon" and backend._effort == "high"
    await backend._start(hub, state, "next turn")
    configs = [args for name, args in hub.calls if name == "t3_thread_configure"]
    assert len(configs) == 2
    assert all(args["modelSelection"] == {
        "instanceId": "antigravity", "model": "gemini-4-neon",
        "options": {"reasoningEffort": "high"},
    } for args in configs)
