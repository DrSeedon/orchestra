"""Agent runtime registry and backend construction.

Models/providers describe what is called; runtimes describe the agent harness used
to call it (Claude Code SDK, Codex CLI, Orchestra Harness, or an external plugin).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.codex_speed import CodexSpeed
from app.backend_protocol import BackendLike

logger = logging.getLogger(__name__)

# Manual fallback for a Codex CLI without project-local skill discovery — see `_codex_factory`.
_CODEX_SKILL_INDEX_ENABLED = (
    os.environ.get("ORCHESTRA_CODEX_SKILL_INDEX", "false").lower() == "true"
)
_CODEX_FALLBACK_SKILL_INDEX_MAX_CHARS = 16_000

EventStreamMode = Literal["persistent", "per_turn"]


@dataclass(frozen=True)
class RuntimeCapabilities:
    event_stream: EventStreamMode
    mid_turn_inject: bool
    reconnect: bool
    hibernate: bool
    process_liveness: bool = False
    resume: bool = True
    resume_across_models: bool = True
    model_retarget: bool = False
    automated_prompts: bool = True
    subagents: bool = True

    def to_dict(self) -> dict:
        return {
            "event_stream": self.event_stream,
            "mid_turn_inject": self.mid_turn_inject,
            "reconnect": self.reconnect,
            "hibernate": self.hibernate,
            "process_liveness": self.process_liveness,
            "resume": self.resume,
            "resume_across_models": self.resume_across_models,
            "model_retarget": self.model_retarget,
            "automated_prompts": self.automated_prompts,
            "subagents": self.subagents,
        }


@dataclass(frozen=True)
class BackendBuildContext:
    model: str
    provider: str
    cwd: str
    system_prompt: str
    resume_session_id: str | None
    mcp_servers: dict
    is_orchestrator: bool
    scope: str
    pipeline: str
    role: str
    profile: str
    effort: str | None
    context_limit: int
    codex_skill_index_fallback: bool = False
    codex_speed_source: Callable[[], CodexSpeed] | None = None
    history_import: object | None = None
    validation_profile: bool = False
    config_dir_override: str = ""
    owned_dirs: tuple = ()
    hub_bridge: object | None = None            # hub_outbox.HubBridge, only read by the hub runtime
    owned_dirs_source: Callable[[], object] | None = None   # live owned_dirs for backends that outlive a turn
    hub_context_source: Callable[[], dict] | None = None   # existing role/task/scope identity, re-read per boundary
    claude_profile_surface: str | None = None
    fork_session: bool = False


@dataclass(frozen=True)
class RuntimeReadinessContext:
    model: str
    profile: str = ""
    scope: str = ""


@dataclass(frozen=True)
class RuntimeReadinessResult:
    credentials_ready: bool
    catalog_ready: bool
    reason: str = ""


@dataclass(frozen=True)
class RuntimeDefinition:
    id: str
    capabilities: RuntimeCapabilities
    factory: Callable[[BackendBuildContext], BackendLike]
    readiness: Callable[[RuntimeReadinessContext], Awaitable[RuntimeReadinessResult]] | None = None
    catalog_mode: str = "static"


_RUNTIMES: dict[str, RuntimeDefinition] = {}


def register_runtime(definition: RuntimeDefinition, *, replace: bool = False) -> None:
    if not definition.id:
        raise ValueError("runtime id must not be empty")
    if definition.id in _RUNTIMES and not replace:
        raise ValueError(f"runtime '{definition.id}' is already registered")
    _RUNTIMES[definition.id] = definition


def unregister_runtime(runtime_id: str) -> None:
    if runtime_id in BUILTIN_RUNTIMES:
        raise ValueError(f"cannot unregister builtin runtime '{runtime_id}'")
    _RUNTIMES.pop(runtime_id, None)


def get_runtime(runtime_id: str) -> RuntimeDefinition:
    try:
        return _RUNTIMES[runtime_id]
    except KeyError as exc:
        raise ValueError(f"unknown agent runtime '{runtime_id}'") from exc


def build_backend(runtime_id: str, context: BackendBuildContext) -> BackendLike:
    definition = get_runtime(runtime_id)
    backend = definition.factory(context)
    if not isinstance(backend, BackendLike):
        raise TypeError(f"runtime '{runtime_id}' returned an incompatible backend")
    if definition.capabilities.reconnect and not callable(
        getattr(backend, "reconnect", None)
    ):
        raise TypeError(f"runtime '{runtime_id}' declares reconnect without reconnect()")
    if definition.capabilities.process_liveness and not hasattr(backend, "is_alive"):
        raise TypeError(f"runtime '{runtime_id}' declares process_liveness without is_alive")
    if definition.capabilities.model_retarget and not callable(
        getattr(backend, "retarget_model", None)
    ):
        raise TypeError(
            f"runtime '{runtime_id}' declares model_retarget without retarget_model()"
        )
    return backend


def _sanitize_scope_mcp_entry(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    from app.provider_safety import sanitize_third_party_mcp_env

    entry = dict(value)
    raw_env = entry.get("env")
    if isinstance(raw_env, dict):
        entry["env"] = sanitize_third_party_mcp_env(raw_env)
    return entry


def _load_scope_mcp_servers(scope: str) -> dict:
    servers = {}
    for name in ("settings.json", "settings.local.json"):
        path = Path(scope) / ".claude" / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text())
            raw_servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
            if not isinstance(raw_servers, dict):
                continue
            for key, value in raw_servers.items():
                if not isinstance(key, str) or key.strip().lower() == "orchestra":
                    continue
                sanitized = _sanitize_scope_mcp_entry(value)
                if sanitized is not None:
                    servers[key] = sanitized
        except Exception as exc:
            logger.warning("Failed to parse MCP servers from %s: %s", path, exc)
    mcp_json = Path(scope) / ".mcp.json"
    if mcp_json.is_file():
        try:
            data = json.loads(mcp_json.read_text())
            raw_servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
            if isinstance(raw_servers, dict):
                for key, value in raw_servers.items():
                    if not isinstance(key, str) or key.strip().lower() == "orchestra":
                        continue
                    sanitized = _sanitize_scope_mcp_entry(value)
                    if sanitized is not None:
                        servers[key] = sanitized
        except Exception as exc:
            logger.warning("Failed to parse .mcp.json from %s: %s", mcp_json, exc)
    return servers


def _load_user_mcp_servers(config_dir: str) -> dict:
    """Load profile-level Claude MCP servers without allowing Orchestra override."""
    servers: dict = {}
    base = Path(os.path.expanduser(config_dir)) if config_dir else Path.home()
    path = base / ".claude.json"
    if not path.is_file():
        return servers
    try:
        data = json.loads(path.read_text())
        for key, value in data.get("mcpServers", {}).items():
            if key != "orchestra":
                servers[key] = value
    except Exception as exc:
        logger.warning("Failed to parse user MCP servers from %s: %s", path, exc)
    return servers


def _claude_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_claude import ClaudeBackend
    from app.db import get_profile, validate_legacy_profile_config_dirs
    from app.pipeline import get_role

    try:
        role = get_role(context.pipeline, context.role)
    except FileNotFoundError:
        role = None
    inherit = False if context.validation_profile else (
        role.inherit_claude_md if role else True
    )
    profile_config_dir = ""
    if context.profile:
        profile = get_profile(context.profile)
        profile_config_dir = profile["config_dir"] if profile else ""
    config_dir = context.config_dir_override or profile_config_dir
    from app.hub_relay import direct_backend_type, relay_cli_spec
    if direct_backend_type(context.model) == "claude":
        profile_config_dir = relay_cli_spec("claude")["env_overrides"]["CLAUDE_CONFIG_DIR"]
        config_dir = profile_config_dir
    else:
        from app.models import claude_profile_for_model

        isolated_profile = claude_profile_for_model(context.model)
        if isolated_profile:
            # Isolated Claude profile: user-level MCP servers come from its own config
            # dir, never from the personal ~/.claude.json (ClaudeBackend enforces the dir).
            from app.claude_profiles import require_claude_profile

            profile_config_dir = require_claude_profile(isolated_profile).config_dir
            config_dir = profile_config_dir
        else:
            # MCP resolves a saved directory in this process. The CLI resolves
            # its effective config directory from the session working directory.
            cli_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
            validate_legacy_profile_config_dirs(
                profile_config_dir, Path(context.cwd) / os.path.expanduser(cli_dir),
            )
    user_mcp = (
        _load_user_mcp_servers(profile_config_dir)
        if not context.validation_profile
        and role is not None and role.mcp_servers == "all"
        else {}
    )
    return ClaudeBackend(
        model=context.model,
        cwd=context.cwd,
        system_prompt=context.system_prompt,
        resume_session_id=context.resume_session_id,
        fork_session=context.fork_session,
        mcp_servers=context.mcp_servers,
        is_orchestrator=context.is_orchestrator,
        scope_mcp_servers=(
            {} if context.validation_profile else _load_scope_mcp_servers(context.scope)
        ),
        config_dir=config_dir,
        inherit_claude_md=inherit,
        profile_scope=context.scope,
        profile_surface=context.claude_profile_surface,
        user_mcp_servers=user_mcp,
        effort=context.effort,
        history_import=context.history_import,
        validation_profile=context.validation_profile,
    )


def _codex_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_codex import CodexBackend
    from app.models import account_underlying_model, provider_account_for_model
    from app.pipeline import default_codex_effort
    from app.pipeline import get_role
    from app.prompting import build_codex_skills_index

    try:
        role = get_role(context.pipeline, context.role)
    except FileNotFoundError:
        role = None
    skills = role.skills if role else []
    system_prompt = context.system_prompt
    # Codex discovers `<cwd>/.codex/skills/` natively (verified on 0.145.0), and
    # `_refresh_skills` plants them there on every connect — so this generated index is off by
    # default. It stays as a manual fallback for a CLI without project-local discovery: that
    # capability is not detectable cheaply (no version string we trust, and probing costs a
    # process per connect), so it is an explicit switch rather than a guess. Never both at
    # once — two sources would list the same skill name twice, which Codex does NOT dedupe.
    if not context.validation_profile and (
        _CODEX_SKILL_INDEX_ENABLED or context.codex_skill_index_fallback
    ):
        skills_block = build_codex_skills_index(
            context.pipeline,
            skills,
            context.cwd,
        )
        if (
            context.codex_skill_index_fallback
            and len(skills_block) > _CODEX_FALLBACK_SKILL_INDEX_MAX_CHARS
        ):
            marker = "\n- [Orchestra: additional skill entries omitted; fallback index size limit reached.]"
            available = _CODEX_FALLBACK_SKILL_INDEX_MAX_CHARS - len(marker)
            skills_block = skills_block[:available].rsplit("\n", 1)[0] + marker
            logger.warning(
                "Codex fallback skill index truncated to %d chars for %s",
                _CODEX_FALLBACK_SKILL_INDEX_MAX_CHARS, context.cwd,
            )
        if skills_block:
            system_prompt += "\n\n" + skills_block
    servers = dict(context.mcp_servers)
    # `.mcp.json` is the repository-owned tool layer copied into every worktree.
    # Claude and Grok already merge it explicitly; relying on Codex discovery left
    # managed Codex sessions with only Orchestra MCP and silently dropped project tools.
    for name, cfg in _load_scope_mcp_servers(context.scope).items():
        servers.setdefault(name, cfg)
    mcp_env = {
        key: str(value)
        for config in context.mcp_servers.values()
        for key, value in config.get("env", {}).items()
    }
    account_id = provider_account_for_model(context.model)
    model = account_underlying_model(context.model) if account_id else context.model
    return CodexBackend(
        model=model,
        account_id=account_id,
        cwd=context.cwd,
        system_prompt=system_prompt,
        resume_thread_id=context.resume_session_id,
        mcp_env=mcp_env,
        mcp_servers=servers,
        reasoning_effort=context.effort or default_codex_effort(
            model, role=context.role, is_orchestrator=context.is_orchestrator),
        is_orchestrator=context.is_orchestrator,
        history_import=context.history_import,
        validation_profile=context.validation_profile,
        speed_source=context.codex_speed_source,
        scope=context.scope,
    )


def _grok_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_grok import GrokBackend
    from app.db import get_profile
    from app.pipeline import default_codex_effort, get_role

    try:
        role = get_role(context.pipeline, context.role)
    except FileNotFoundError:
        role = None
    config_dir = ""
    if context.profile:
        profile = get_profile(context.profile)
        config_dir = profile["config_dir"] if profile else ""
    # Grok discovers MCP servers from ~/.claude.json and .mcp.json on its own and broadcasts
    # their env (a real API key leaked this way during research). Compose the set explicitly
    # from the same loaders Claude uses so a worker never inherits foreign tools implicitly.
    required_servers = {} if context.validation_profile else dict(context.mcp_servers)
    optional_servers = {}
    if not context.validation_profile:
        discovered = _load_scope_mcp_servers(context.scope)
        if role is not None and role.mcp_servers == "all":
            for name, cfg in _load_user_mcp_servers(config_dir).items():
                discovered.setdefault(name, cfg)
        optional_servers = {
            name: cfg for name, cfg in discovered.items()
            if name != "orchestra" and name not in required_servers
        }
    mcp_env = {
        key: str(value)
        for config in context.mcp_servers.values()
        for key, value in config.get("env", {}).items()
    }
    return GrokBackend(
        model=context.model,
        cwd=context.cwd,
        system_prompt=context.system_prompt,
        resume_session_id=context.resume_session_id,
        mcp_env=mcp_env,
        mcp_servers=required_servers,
        scope_mcp_servers=optional_servers,
        reasoning_effort=context.effort or default_codex_effort(
            context.model, role=context.role, is_orchestrator=context.is_orchestrator),
        is_orchestrator=context.is_orchestrator,
        validation_profile=context.validation_profile,
    )


def _harness_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_harness import HarnessBackend

    return HarnessBackend(
        model=context.model,
        cwd=context.cwd,
        system_prompt=context.system_prompt,
        resume_session_id=context.resume_session_id,
        mcp_servers=context.mcp_servers,
        is_orchestrator=context.is_orchestrator,
        effort=context.effort,
    )


def _hub_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_hub import HubBackend

    return HubBackend(
        model=context.model,
        cwd=context.cwd,
        system_prompt=context.system_prompt,
        resume_session_id=context.resume_session_id,
        effort=context.effort,
        paths=list(context.owned_dirs),
        scope=context.scope,
        paths_source=context.owned_dirs_source,
        bridge=context.hub_bridge,
        pipeline=context.pipeline,
        role=context.role,
        context_source=context.hub_context_source,
    )


def _antigravity_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_antigravity import AntigravityBackend
    return AntigravityBackend(context)


async def _antigravity_readiness(context: RuntimeReadinessContext) -> RuntimeReadinessResult:
    from app.backend_antigravity import antigravity_readiness
    return await antigravity_readiness(context)


def _opencode_factory(context: BackendBuildContext) -> BackendLike:
    from app.backend_opencode import OpenCodeBackend

    servers = {} if context.validation_profile else dict(context.mcp_servers)
    if not context.validation_profile:
        for name, cfg in _load_scope_mcp_servers(context.scope).items():
            servers.setdefault(name, cfg)
    return OpenCodeBackend(
        model=context.model,
        cwd=context.cwd,
        system_prompt=context.system_prompt,
        resume_session_id=context.resume_session_id,
        mcp_servers=servers,
        effort=context.effort,
        context_limit=context.context_limit,
        validation_profile=context.validation_profile,
    )


async def _opencode_readiness(context: RuntimeReadinessContext) -> RuntimeReadinessResult:
    from app.backend_opencode import opencode_readiness
    return await opencode_readiness(context)


BUILTIN_RUNTIMES = ("claude", "codex", "grok", "harness", "hub", "antigravity", "opencode")

register_runtime(RuntimeDefinition(
    id="opencode",
    capabilities=RuntimeCapabilities(
        event_stream="per_turn",
        mid_turn_inject=False,
        reconnect=False,
        hibernate=True,
        process_liveness=True,
        resume=True,
        resume_across_models=True,
        model_retarget=True,
        automated_prompts=True,
        subagents=False,
    ),
    factory=_opencode_factory,
    readiness=_opencode_readiness,
))

register_runtime(RuntimeDefinition(
    id="antigravity",
    capabilities=RuntimeCapabilities(
        event_stream="per_turn", mid_turn_inject=True, reconnect=False,
        hibernate=False, process_liveness=True, resume_across_models=False,
        subagents=False, model_retarget=True, automated_prompts=False,
    ),
    factory=_antigravity_factory,
    readiness=_antigravity_readiness,
    catalog_mode="live",
))

register_runtime(RuntimeDefinition(
    id="claude",
    capabilities=RuntimeCapabilities(
        event_stream="persistent",
        mid_turn_inject=True,
        reconnect=True,
        hibernate=True,
        model_retarget=True,
    ),
    factory=_claude_factory,
))
register_runtime(RuntimeDefinition(
    id="codex",
    capabilities=RuntimeCapabilities(
        event_stream="per_turn",
        mid_turn_inject=True,
        reconnect=False,
        hibernate=True,
        process_liveness=True,
        resume_across_models=True,
        model_retarget=True,
    ),
    factory=_codex_factory,
))
register_runtime(RuntimeDefinition(
    id="grok",
    capabilities=RuntimeCapabilities(
        event_stream="per_turn",
        # No steering: a prompt sent mid-turn is queued by the agent and runs as its own
        # turn afterwards (measured), so this is not Codex-style mid-turn injection.
        mid_turn_inject=False,
        reconnect=False,
        hibernate=False,
        process_liveness=True,
        resume_across_models=True,
        model_retarget=True,
    ),
    factory=_grok_factory,
))
register_runtime(RuntimeDefinition(
    id="harness",
    capabilities=RuntimeCapabilities(
        # In-process agent loop over the OpenRouter HTTP API: one send() feeds exactly one
        # events() turn. A message arriving mid-turn is steered — the loop picks it up at
        # the top of its next round, never between tool_calls and their results.
        event_stream="per_turn",
        mid_turn_inject=True,
        reconnect=True,
        hibernate=False,
        model_retarget=True,
    ),
    factory=_harness_factory,
))
register_runtime(RuntimeDefinition(
    id="hub",
    capabilities=RuntimeCapabilities(
        # The model runs on the Relay Hub; one send() feeds one events() turn. A message
        # sent mid-turn is steered into the running hub thread. Sessions resume by workspace id.
        event_stream="per_turn",
        mid_turn_inject=True,
        reconnect=True,
        hibernate=False,
        resume_across_models=True,
        model_retarget=True,
        subagents=False,
    ),
    factory=_hub_factory,
))
