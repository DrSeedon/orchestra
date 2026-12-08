"""Opt-in native relay routing, independent of catalog and quota identity."""
from __future__ import annotations

import os
from pathlib import Path

_MODELS = {
    "hub-gpt-6.2-sol": "codex",
    "hub-gpt-6.2-astra": "codex",
    "hub-gpt-6-luna": "codex",
    "hub-claude-haiku-5-5": "claude",
    "hub-claude-sonnet-5-5": "claude",
    "hub-claude-opus-5-5": "claude",
    "hub-grok-4.7": "grok",
    "hub-gemini-4-neon": "antigravity",
    "hub-gemini-4-hydrogen": "antigravity",
    "hub-gemini-4-carbon": "antigravity",
    "hub-gemini-4-argon": "antigravity",
}


def enabled_providers() -> frozenset[str]:
    enabled = {p.strip().lower() for p in
               os.environ.get("ORCHESTRA_HUB_DIRECT_PROVIDERS", "").split(",")}
    known = frozenset(_MODELS.values())
    return known if "all" in enabled else known.intersection(enabled)


def relay_base_url() -> str:
    return (os.environ.get("MULTICODE_RELAY_BASE", "").strip()
            or "http://127.0.0.1:18180").rstrip("/")


def direct_backend_type(model_id: str) -> str | None:
    enabled = enabled_providers()
    provider = _MODELS.get(model_id)
    if provider in enabled:
        return provider
    return None


def is_hub_direct_enabled(model_id: str) -> bool:
    return direct_backend_type(model_id) is not None


def relay_underlying_model(model_id: str) -> str:
    if model_id not in _MODELS:
        return model_id
    model = model_id.removeprefix("hub-")
    return model + "-high" if _MODELS[model_id] == "antigravity" else model


def relay_effort(model_id: str, effort: str | None) -> str:
    return effort or ("xhigh" if model_id == "hub-claude-opus-5-5" else "high")


def relay_cli_spec(provider: str) -> dict:
    root = Path(os.environ.get("T3_VPS_ROOT", "/home/kesha/.local/share/t3-vps"))
    base = relay_base_url()
    if provider == "codex":
        binary = "codex"
        env = {"CODEX_HOME": str(root / "codex-home"),
               "PATH": str(root / "bin") + os.pathsep + os.environ.get("PATH", "")}
    elif provider == "claude":
        binary = "claude"
        env = {"ANTHROPIC_BASE_URL": base,
               "CLAUDE_CODE_OAUTH_TOKEN": "RELAY_MANAGED_DUMMY",
               "CLAUDE_CODE_SUBSCRIPTION_TYPE": "max",
               "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-1",
               "CLAUDE_CONFIG_DIR": str(root / "claude-home")}
    elif provider == "grok":
        binary = "grok-wrapper"
        env = {"GROK_CLI_CHAT_PROXY_BASE_URL": f"{base}/grok/v1",
               "GROK_XAI_API_BASE_URL": f"{base}/grok-media/v1",
               "GROK_DISABLE_AUTOUPDATER": "1"}
    elif provider == "antigravity":
        # Wave 2 will wire this into the ACP backend.
        binary = "agy_acp_server.par"
        env = {}
    else:
        raise ValueError(f"unknown relay provider {provider!r}")
    return {"binary_path": str(root / "bin" / binary), "env_overrides": env}


def apply_relay_env(env: dict, spec: dict) -> dict:
    from app.provider_safety import sanitize_no_proxy

    env.update(spec["env_overrides"])
    no_proxy = sanitize_no_proxy(env.get("NO_PROXY") or env.get("no_proxy") or "")
    env.update(NO_PROXY=no_proxy, no_proxy=no_proxy)
    return env
