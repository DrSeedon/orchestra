"""Opt-in native relay routing, independent of catalog and quota identity."""
from __future__ import annotations

import os
from pathlib import Path

_MODELS = {
    "hub-gpt-6.2-sol": "codex",
    "hub-gpt-6.2-astra": "codex",
    "hub-gpt-6.3-astra": "codex",
    "hub-gpt-6-luna": "codex",
    "hub-claude-haiku-5-5": "claude",
    "hub-claude-sonnet-5-5": "claude",
    "hub-claude-opus-5-5": "claude",
    "hub-grok-4.7": "grok",
    "hub-gemini-4-neon": "antigravity",
    "hub-gemini-4-hydrogen": "antigravity",
    "hub-gemini-4-helium": "antigravity",
    "hub-gemini-4-carbon": "antigravity",
    "hub-gemini-4-argon": "antigravity",
}


def _relay_provider(model_id: str) -> str | None:
    from app.models import HUB_CLAUDE56_MODELS

    return "claude" if model_id in HUB_CLAUDE56_MODELS else _MODELS.get(model_id)


def enabled_providers() -> frozenset[str]:
    enabled = {p.strip().lower() for p in
               os.environ.get("ORCHESTRA_HUB_DIRECT_PROVIDERS", "").split(",")}
    known = frozenset(_MODELS.values())
    return known if "all" in enabled else known.intersection(enabled)


def relay_base_url() -> str:
    return (os.environ.get("ORCHESTRA_HUB_RELAY_BASE", "").strip()
            or os.environ.get("T3_VPS_RELAY_BASE", "").strip()
            or "http://127.0.0.1:18180").rstrip("/")


def direct_backend_type(model_id: str) -> str | None:
    enabled = enabled_providers()
    provider = _relay_provider(model_id)
    if provider in enabled:
        return provider
    return None


def is_hub_direct_enabled(model_id: str) -> bool:
    return direct_backend_type(model_id) is not None


def relay_underlying_model(model_id: str, *, effort: str | None = None) -> str:
    from app.models import HELIUM_FAMILY, HUB_HELIUM_MODEL, HUB_NEON_MODEL, HUB_NEON_XHIGH

    if model_id == HUB_NEON_MODEL and effort == "xhigh":
        return HUB_NEON_XHIGH

    provider = _relay_provider(model_id)
    if provider is None:
        return model_id
    model = HELIUM_FAMILY if model_id == HUB_HELIUM_MODEL else model_id.removeprefix("hub-")
    return model + "-high" if provider == "antigravity" else model


def relay_effort(model_id: str, effort: str | None) -> str:
    from app.models import HUB_OPUS_MODELS, validate_model_effort

    validate_model_effort(model_id, effort)
    return effort or ("xhigh" if model_id in HUB_OPUS_MODELS else "high")


def relay_root() -> Path:
    return Path(os.environ.get("T3_VPS_ROOT", str(Path.home() / ".local/share/t3-vps")))


def relay_codex_home() -> Path:
    return relay_root() / "codex-home"


def relay_agy_proxy_port() -> str:
    return os.environ.get("T3_VPS_AGY_PROXY_PORT", "").strip() or "18186"


def relay_agy_proxy_url() -> str:
    return f"http://127.0.0.1:{relay_agy_proxy_port()}"


def relay_cli_spec(provider: str) -> dict:
    root = relay_root()
    base = relay_base_url()
    if provider == "codex":
        binary = "codex"
        env = {"CODEX_HOME": str(relay_codex_home()),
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
        proxy_port = relay_agy_proxy_port()
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        gateway_url = f"{base}/p/antigravity"
        wrapper_path = root / "bin" / "agy-wrapper"
        server_path = root / "bin" / "agy_acp_server.par"
        harness_path = root / "bin" / "localharness_external"
        relay_home = root / "antigravity-home"
        binary_path = (
            wrapper_path
            if wrapper_path.is_file() or not server_path.is_file()
            else server_path
        )
        env = {
            "T3_VPS_ROOT": str(root),
            "T3_VPS_AGY_PROXY_PORT": proxy_port,
            "HTTPS_PROXY": proxy_url,
            "https_proxy": proxy_url,
            "SSL_CERT_FILE": str(root / "config" / "ca-bundle.pem"),
            "NODE_EXTRA_CA_CERTS": str(root / "config" / "antigravity-ca.pem"),
            "AGY_ACP_ENABLE_GATEWAY_AUTH": "1",
            "AGY_LLM_GATEWAY_URL": gateway_url,
            "ANTIGRAVITY_HARNESS_PATH": str(harness_path),
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            "AGY_ACP_FORCE_FILE_STORAGE": "1",
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        }
        return {
            "binary_path": str(binary_path),
            "wrapper_path": str(wrapper_path),
            "acp_server_path": str(server_path),
            "harness_path": str(harness_path),
            "relay_home": str(relay_home),
            "gateway_url": gateway_url,
            "proxy_url": proxy_url,
            "env_overrides": env,
        }
    else:
        raise ValueError(f"unknown relay provider {provider!r}")
    env["T3_VPS_ROOT"] = str(root)
    return {"binary_path": str(root / "bin" / binary), "env_overrides": env}


def relay_cli_env(provider: str, spec: dict) -> dict[str, str]:
    from app.provider_safety import build_provider_env, sanitize_no_proxy

    env = build_provider_env(provider, relay=True)
    env.update(spec["env_overrides"])
    no_proxy = sanitize_no_proxy("")
    env.update(NO_PROXY=no_proxy, no_proxy=no_proxy)
    return env
