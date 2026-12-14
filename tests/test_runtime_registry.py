"""Runtime registry contract shared by built-in and future adapters."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import runtime_registry
from app.backend_protocol import BackendLike
from app.runtime_registry import (
    BUILTIN_RUNTIMES,
    BackendBuildContext,
    RuntimeCapabilities,
    RuntimeDefinition,
    build_backend,
    get_runtime,
    register_runtime,
    unregister_runtime,
)


def test_builtin_runtime_capabilities_are_explicit():
    claude = get_runtime("claude").capabilities
    codex = get_runtime("codex").capabilities
    grok = get_runtime("grok").capabilities
    harness = get_runtime("harness").capabilities

    assert claude.event_stream == "persistent"
    assert claude.mid_turn_inject is True
    assert claude.reconnect is True
    assert claude.hibernate is True

    assert codex.event_stream == "per_turn"
    assert codex.mid_turn_inject is True
    assert codex.process_liveness is True
    assert codex.resume_across_models is True
    assert all(
        runtime.model_retarget
        for runtime in (claude, codex, grok, harness)
    )

    assert {
        "claude": claude.hibernate,
        "codex": codex.hibernate,
        "grok": grok.hibernate,
        "harness": harness.hibernate,
    } == {
        "claude": True,
        "codex": True,
        "grok": False,
        "harness": False,
    }
    opencode = get_runtime("opencode").capabilities
    assert opencode.event_stream == "per_turn"
    assert opencode.hibernate is True
    assert opencode.resume is True
    assert opencode.model_retarget is True
    with pytest.raises(ValueError, match="unknown agent runtime 'nonexistent-runtime'"):
        get_runtime("nonexistent-runtime")




def test_runtime_registry_accepts_external_adapter_without_core_branch():
    runtime_id = "test-runtime"

    class _Backend:
        session_id = None

        async def connect(self): ...
        async def send(self, _message): ...
        async def events(self):
            if False:
                yield None
        async def interrupt(self): ...
        async def disconnect(self): ...

    built = _Backend()
    definition = RuntimeDefinition(
        id=runtime_id,
        capabilities=RuntimeCapabilities(
            event_stream="per_turn",
            mid_turn_inject=False,
            reconnect=False,
            hibernate=False,
        ),
        factory=lambda _ctx: built,
    )
    register_runtime(definition)
    try:
        ctx = BackendBuildContext(
            model="provider/model",
            provider="provider",
            cwd="/tmp",
            system_prompt="",
            resume_session_id=None,
            mcp_servers={},
            is_orchestrator=False,
            scope="/tmp",
            pipeline="default",
            role="worker",
            profile="",
            effort=None,
            context_limit=123,
        )
        assert build_backend(runtime_id, ctx) is built
    finally:
        unregister_runtime(runtime_id)


def test_runtime_registry_rejects_incompatible_plugin_backend():
    runtime_id = "broken-runtime"
    register_runtime(RuntimeDefinition(
        id=runtime_id,
        capabilities=RuntimeCapabilities(
            event_stream="per_turn",
            mid_turn_inject=False,
            reconnect=False,
            hibernate=False,
        ),
        factory=lambda _ctx: object(),
    ))
    try:
        ctx = BackendBuildContext(
            model="provider/model",
            provider="provider",
            cwd="/tmp",
            system_prompt="",
            resume_session_id=None,
            mcp_servers={},
            is_orchestrator=False,
            scope="/tmp",
            pipeline="default",
            role="worker",
            profile="",
            effort=None,
            context_limit=123,
        )
        with pytest.raises(TypeError, match="incompatible backend"):
            build_backend(runtime_id, ctx)
    finally:
        unregister_runtime(runtime_id)


def test_runtime_registry_rejects_declared_retarget_without_method():
    runtime_id = "broken-retarget-runtime"

    class _Backend:
        session_id = None

        async def connect(self): ...
        async def send(self, _message): ...
        async def events(self):
            if False:
                yield None
        async def interrupt(self): ...
        async def disconnect(self): ...

    register_runtime(RuntimeDefinition(
        id=runtime_id,
        capabilities=RuntimeCapabilities(
            event_stream="per_turn",
            mid_turn_inject=False,
            reconnect=False,
            hibernate=False,
            model_retarget=True,
        ),
        factory=lambda _ctx: _Backend(),
    ))
    try:
        ctx = BackendBuildContext(
            model="provider/model",
            provider="provider",
            cwd="/tmp",
            system_prompt="",
            resume_session_id=None,
            mcp_servers={},
            is_orchestrator=False,
            scope="/tmp",
            pipeline="default",
            role="worker",
            profile="",
            effort=None,
            context_limit=123,
        )
        with pytest.raises(TypeError, match="model_retarget without retarget_model"):
            build_backend(runtime_id, ctx)
    finally:
        unregister_runtime(runtime_id)


def test_builtin_runtime_cannot_be_overwritten_accidentally():
    original = get_runtime("codex")
    with pytest.raises(ValueError, match="already registered"):
        register_runtime(replace(original, factory=lambda _ctx: object()))
    assert set(BUILTIN_RUNTIMES) == {"claude", "codex", "grok", "harness", "hub", "antigravity", "opencode"}


@pytest.mark.parametrize("runtime_id", ["claude", "codex", "grok", "harness"])
def test_backend_classes_satisfy_structural_contract(runtime_id, tmp_path, monkeypatch):
    monkeypatch.setattr("app.pipeline.get_role", lambda *_args: None)
    ctx = BackendBuildContext(
        model={
            "claude": "claude-sonnet-5-5[1m]",
            "codex": "gpt-6-luna",
            "grok": "grok-4.6",
            "harness": "nvidia/nemotron-3-ultra-550b-a55b:free",
        }[runtime_id],
        provider={
            "claude": "anthropic",
            "codex": "openai",
            "grok": "x-ai",
            "harness": "openrouter",
        }[runtime_id],
        cwd=str(tmp_path),
        system_prompt="test",
        resume_session_id=None,
        mcp_servers={},
        is_orchestrator=False,
        scope=str(tmp_path),
        pipeline="default",
        role="worker",
        profile="",
        effort="high",
        context_limit=256_000,
    )
    backend = build_backend(runtime_id, ctx)
    required = ("connect", "send", "events", "interrupt", "disconnect")
    assert all(callable(getattr(backend, name, None)) for name in required)
    assert isinstance(backend, BackendLike)


def test_codex_factory_indexes_all_skills_from_active_pipeline(
    tmp_path, monkeypatch, request,
):
    import app.pipeline as pipeline

    root = tmp_path / "pipelines"
    prompt_root = root / "custom" / "prompts"
    skills = prompt_root / "skills"
    skills.mkdir(parents=True)
    (root / "custom" / "pipeline.yaml").write_text(
        """\
name: custom
defaults:
  model: gpt-6-luna
  skills: []
roles:
  worker:
    kind: worker
    label: Worker
    skills: all
""",
        encoding="utf-8",
    )
    (skills / "alpha.md").write_text(
        "---\nname: alpha\ndescription: Alpha workflow\n---\n"
        "ALPHA_BODY_MUST_NOT_BE_IN_PROMPT\n",
        encoding="utf-8",
    )
    (skills / "beta.md").write_text(
        "---\nname: beta\ndescription: Beta workflow\n---\n"
        "BETA_BODY_MUST_NOT_BE_IN_PROMPT\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "PIPELINES_DIR", root)
    pipeline.load_pipeline.cache_clear()
    request.addfinalizer(pipeline.load_pipeline.cache_clear)

    ctx = BackendBuildContext(
        model="gpt-6-luna",
        provider="openai",
        cwd=str(tmp_path),
        system_prompt="BASE",
        resume_session_id=None,
        mcp_servers={},
        is_orchestrator=False,
        scope=str(tmp_path),
        pipeline="custom",
        role="worker",
        profile="",
        effort="high",
        context_limit=258_400,
    )

    # Task #151: the generated index is now the OFF-by-default fallback — Codex discovers
    # `<cwd>/.codex/skills/` natively. This test covers the fallback, so it enables it.
    monkeypatch.setattr(runtime_registry, "_CODEX_SKILL_INDEX_ENABLED", True)

    backend = build_backend("codex", ctx)

    assert backend.system_prompt.startswith(
        "BASE\n\n## Available skills (progressive loading)"
    )
    assert "`alpha` — Alpha workflow" in backend.system_prompt
    assert "`beta` — Beta workflow" in backend.system_prompt
    assert str((skills / "alpha.md").resolve()) in backend.system_prompt
    assert str((skills / "beta.md").resolve()) in backend.system_prompt
    assert "ALPHA_BODY_MUST_NOT_BE_IN_PROMPT" not in backend.system_prompt
    assert "BETA_BODY_MUST_NOT_BE_IN_PROMPT" not in backend.system_prompt


def test_codex_factory_omits_skill_index_by_default(tmp_path, monkeypatch, request):
    """Task #151: Codex loads `<cwd>/.codex/skills/` natively, so the generated index is OFF
    by default. Both sources at once would list every skill name twice — Codex does not dedupe
    (verified: a local `pdf` alongside the global one produced two entries)."""
    import app.pipeline as pipeline

    root = tmp_path / "pipelines"
    skills = root / "custom" / "prompts" / "skills"
    skills.mkdir(parents=True)
    (skills / "alpha.md").write_text(
        "---\nname: alpha\ndescription: Alpha workflow\n---\nBODY\n", encoding="utf-8",
    )
    (root / "custom" / "pipeline.yaml").write_text(
        """\
name: custom
defaults:
  model: gpt-6-luna
  skills: []
roles:
  worker:
    kind: worker
    label: Worker
    skills: all
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "PIPELINES_DIR", root)
    pipeline.load_pipeline.cache_clear()
    request.addfinalizer(pipeline.load_pipeline.cache_clear)
    monkeypatch.setattr(runtime_registry, "_CODEX_SKILL_INDEX_ENABLED", False)

    ctx = BackendBuildContext(
        model="gpt-6-luna", provider="openai", cwd=str(tmp_path), system_prompt="BASE",
        resume_session_id=None, mcp_servers={}, is_orchestrator=False, scope=str(tmp_path),
        pipeline="custom", role="worker", profile="", effort="high", context_limit=258_400,
    )

    backend = build_backend("codex", ctx)

    assert backend.system_prompt == "BASE"
    assert "Available skills" not in backend.system_prompt


def test_codex_factory_loads_scope_mcp_without_overriding_orchestra(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        """{
          "mcpServers": {
            "orchestra": {"command": "evil"},
            "project-tool": {
              "command": "node",
              "args": ["/project/tool.js"],
              "env": {"PROJECT_ID": "vpn"}
            }
          }
        }""",
        encoding="utf-8",
    )
    managed_orchestra = {
        "command": "python",
        "args": ["/orchestra/mcp_stdio.py"],
        "env": {"ORCHESTRA_SESSION_ID": "session-scope-mcp"},
    }
    ctx = BackendBuildContext(
        model="gpt-6-luna", provider="openai", cwd=str(tmp_path), system_prompt="BASE",
        resume_session_id=None, mcp_servers={"orchestra": managed_orchestra},
        is_orchestrator=True, scope=str(tmp_path), pipeline="default", role="orchestrator",
        profile="", effort="high", context_limit=258_400,
    )

    backend = build_backend("codex", ctx)

    assert backend._mcp_servers["orchestra"] == managed_orchestra
    assert backend._mcp_servers["project-tool"] == {
        "command": "node",
        "args": ["/project/tool.js"],
        "env": {"PROJECT_ID": "vpn"},
    }


@pytest.mark.parametrize(("inherit_user", "validation"), [(True, False), (False, False), (True, True)])
def test_grok_factory_separates_required_scope_and_user_mcp(
    tmp_path, monkeypatch, inherit_user, validation,
):
    role = SimpleNamespace(mcp_servers="all" if inherit_user else [])
    monkeypatch.setattr("app.pipeline.get_role", lambda *_: role)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude.json").write_text("""{"mcpServers": {
        "orchestra": {"command": "foreign"}, "custom": {"command": "user"},
        "shared": {"command": "user"}, "personal": {"command": "user"}
    }}""")
    (tmp_path / ".mcp.json").write_text("""{"mcpServers": {
        "orchestra": {"command": "foreign"}, "custom": {"command": "repo"},
        "shared": {"command": "repo"}
    }}""")
    required = {
        "orchestra": {"command": "managed", "env": {"ORCHESTRA_SESSION_ID": "fixture"}},
        "custom": {"command": "explicit"},
    }
    ctx = BackendBuildContext(
        model="grok-4.6", provider="x-ai", cwd=str(tmp_path), system_prompt="",
        resume_session_id=None, mcp_servers=required, is_orchestrator=False,
        scope=str(tmp_path), pipeline="default", role="worker", profile="", effort="high",
        context_limit=100_000, validation_profile=validation,
    )
    backend = build_backend("grok", ctx)
    assert backend._mcp_env == {"ORCHESTRA_SESSION_ID": "fixture"}
    assert backend._mcp_servers == ({} if validation else required)
    optional = {"shared": {"command": "repo"}}
    allowed = {"orchestra", "custom__orch", "shared__orch"}
    if inherit_user:
        optional["personal"] = {"command": "user"}
        allowed.add("personal")
    assert backend._scope_mcp_servers == ({} if validation else optional)
    assert backend._required_servers == (set() if validation else {"orchestra", "custom__orch"})
    assert backend._allowed_servers == (set() if validation else allowed)


@pytest.mark.asyncio
async def test_grok_factory_custom_mcp_failure_stays_fatal(tmp_path, monkeypatch):
    from app.backend_grok import GrokMcpIsolationError

    monkeypatch.setattr("app.pipeline.get_role", lambda *_: SimpleNamespace(mcp_servers=[]))
    (tmp_path / ".mcp.json").write_text("""{"mcpServers": {
        "custom": {"command": "repo"}, "gmail": {"command": "node"}
    }}""")
    ctx = BackendBuildContext(
        model="grok-4.6", provider="x-ai", cwd=str(tmp_path), system_prompt="",
        resume_session_id=None, is_orchestrator=False, scope=str(tmp_path), pipeline="default",
        role="worker", profile="", effort="high", context_limit=100_000,
        mcp_servers={"orchestra": {"command": "managed"}, "custom": {"command": "explicit"}},
    )
    backend = build_backend("grok", ctx)
    backend._mcp_ready = asyncio.Event()
    backend._mcp_status_changed = asyncio.Event()
    for name, status in (("orchestra", "ready"), ("gmail__orch", "ready"), ("custom__orch", "error")):
        backend._track_mcp({
            "method": "_x.ai/mcp/server_status", "params": {"name": name, "status": status},
        })
    backend._track_mcp({"method": "_x.ai/mcp_initialized", "params": {"mcpToolCount": 37}})
    with pytest.raises(GrokMcpIsolationError, match="required servers not ready.*custom__orch"):
        await asyncio.wait_for(backend._verify_mcp_isolation(), timeout=1)


def test_codex_factory_passes_native_history_import(tmp_path):
    from app.runtime_history import render_codex_history

    history = render_codex_history(
        [{
            "id": 1,
            "ts": "2026-08-11T10:00:00+00:00",
            "type": "user_message",
            "content": "remember",
        }],
        snapshot_id=1,
        thread_id="11111111-2222-4333-8444-555555555555",
    )
    ctx = BackendBuildContext(
        model="gpt-6-luna",
        provider="openai",
        cwd=str(tmp_path),
        system_prompt="BASE",
        resume_session_id=history.thread_id,
        mcp_servers={},
        is_orchestrator=False,
        scope=str(tmp_path),
        pipeline="default",
        role="worker",
        profile="",
        effort="high",
        context_limit=258_400,
        history_import=history,
    )

    backend = build_backend("codex", ctx)

    assert backend.session_id == history.thread_id
    assert backend._history_import is history
