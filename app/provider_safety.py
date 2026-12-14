"""Canonical anti-ban & residential proxy egress safety layer for subscription OAuth providers.

Subscription OAuth CLIs (`claude`, `codex`, `grok`, `antigravity`) must never send
OAuth traffic directly from datacenter ASNs (e.g. Contabo AS51167), must never leak
worker tool traffic (`git`, `uv`, `npm`, `pip`, `curl`) into the residential proxy,
must never allow untrusted `.mcp.json` env overrides to hijack proxy/TLS/auth vars,
and must immediately trip a durable circuit-breaker on unambiguous account/ToS bans.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from app.claude_profiles import (
    ClaudeProfileError,
    describe_proxy_url,
    get_claude_profile,
    is_claude_profile_disabled,
    resolve_profile_proxy_url,
    sanitize_profile_env_overrides,
    set_claude_profile_disabled,
    validate_proxy_url,
)
from app.models import is_provider_disabled, normalize_provider_key, set_provider_disabled

logger = logging.getLogger("orchestra.provider_safety")

SUBSCRIPTION_OAUTH_RUNTIMES: tuple[str, ...] = ("claude", "codex", "grok", "antigravity")

PROVIDER_PROXY_ENV_KEYS: dict[str, str] = {
    "claude": "CLAUDE_PROXY_URL",
    "codex": "CODEX_PROXY_URL",
    "grok": "GROK_PROXY_URL",
    "antigravity": "ANTIGRAVITY_PROXY_URL",
}

PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "ALL_PROXY",
    "GRPC_PROXY",
    "https_proxy",
    "http_proxy",
    "all_proxy",
    "grpc_proxy",
)

NO_PROXY_ENV_VARS: tuple[str, ...] = (
    "NO_PROXY",
    "no_proxy",
    "NO_GRPC_PROXY",
    "no_grpc_proxy",
)

SAFE_LOOPBACK_NO_PROXY: tuple[str, ...] = (
    "localhost",
    "127.0.0.1",
    "::1",
    "[::1]",
)

# Shell-tool proxy exclusion list for Codex `shell_environment_policy.exclude`
# and Claude `CLAUDE_ENV_FILE` so worker bash commands (`git`, `uv`, `npm`, `pip`, `curl`)
# never burn residential proxy bandwidth.
SHELL_TOOL_EXCLUDED_PROXY_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "GRPC_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "grpc_proxy",
)

# Claude Code's own proxy variables; worker Bash subshells must not inherit them either.
CLAUDE_BASH_EXTRA_PROXY_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_HTTP_PROXY",
    "CLAUDE_CODE_HTTPS_PROXY",
)

# Explicit anti-telemetry / remote-DNS flags for every subscription Claude CLI launch
# (previously only present via host-level defaults and ~/.claude/settings.json, which an
# isolated CLAUDE_CONFIG_DIR does not load).
CLAUDE_PRIVACY_ENV: dict[str, str] = {
    "DISABLE_NON_ESSENTIAL_MODEL_CALLS": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_ENABLE_FINE_GRAINED_TOOL_STREAMING": "1",
    "CLAUDE_CODE_PROXY_RESOLVES_HOSTS": "1",
    "DISABLE_GROWTHBOOK": "1",
    "DO_NOT_TRACK": "1",
    "DISABLE_BUG_COMMAND": "1",
    "DISABLE_FEEDBACK_COMMAND": "1",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
    "CLAUDE_CODE_DISABLE_VITALS_EMITTER": "1",
}

# Ambient auth/billing variables blanked for every subscription Claude CLI launch so an
# inherited token, API key or alternate endpoint can never select a different account.
CLAUDE_BLANKED_AUTH_ENV: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ORCHESTRA_CLAUDE_CREDIT_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_SUBSCRIPTION_TYPE",
)

# The only operator variables an isolated Claude profile process inherits
# (`replace_env=True`): no Orchestra `.env` secret ever reaches it.
ISOLATED_CLAUDE_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "LANG", "LC_ALL", "TZ",
)

# The only operator variables an isolated Antigravity account process inherits. HOME,
# SHELL and every XDG_* path are re-pinned under the account auth_home; nothing from
# Orchestra's `.env`, the personal Antigravity home or the shared ACP mux survives.
ISOLATED_ANTIGRAVITY_BASE_ENV_KEYS: tuple[str, ...] = (
    "PATH", "USER", "LOGNAME", "TERM", "TMPDIR", "LANG", "LC_ALL", "TZ",
)

# Google API-key / Vertex selectors: any of them would route an isolated OAuth account
# to a different billing identity, so they are never inherited.
ANTIGRAVITY_FORBIDDEN_AUTH_ENV: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
)

BLOCKED_DATACENTER_ASNS: frozenset[int] = frozenset({
    51167,   # Contabo GmbH
    24940,   # Hetzner Online GmbH
    16276,   # OVH SAS
    14061,   # DigitalOcean, LLC
    9123,    # Timeweb
    16509,   # Amazon.com, Inc. (AWS)
    14618,   # Amazon.com, Inc. (AWS)
    15169,   # Google Cloud / Google LLC
    396982,  # Google Cloud Platform
    8075,    # Microsoft Corporation (Azure)
    20473,   # The Constant Company / Vultr / Choopa
    63949,   # Akamai / Linode
})

BLOCKED_DATACENTER_ORG_KEYWORDS: tuple[str, ...] = (
    "contabo",
    "hetzner",
    "digitalocean",
    "ovh",
    "timeweb",
    "choopa",
    "vultr",
    "linode",
    "amazon.com",
    "amazonaws",
    "google cloud",
    "microsoft corporation",
)

BLOCKED_COUNTRIES: frozenset[str] = frozenset({"RU", "BY"})

_VENDOR_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "anthropic.com",
    "claude.ai",
    "claude.com",
    "openai.com",
    "chatgpt.com",
    "x.ai",
    "grok.com",
    "googleapis.com",
    "google.com",
    "gstatic.com",
)

# Untrusted `.mcp.json` / `extra_env` keys that must NEVER override provider transport,
# TLS roots, dynamic linker state, or subscription billing mode.
_SAFE_LOCAL_NO_PROXY_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".localhost",
    ".internal",
    ".lan",
    ".home.arpa",
    ".test",
    ".invalid",
    ".corp",
    ".intranet",
)

_UNTRUSTED_EXTRA_ENV_LOWER_PREFIXES: tuple[str, ...] = (
    "ld_",
    "python",
    "node_",
    "ssl_",
    "antigravity_",
    "codex_",
    "claude_",
    "grok_",
)

_UNTRUSTED_EXTRA_ENV_LOWER_DENYLIST: frozenset[str] = frozenset({
    *(k.lower() for k in PROXY_ENV_VARS),
    *(k.lower() for k in NO_PROXY_ENV_VARS),
    "path",
    "home",
    "user",
    "logname",
    "env",
    "bash_env",
    "shell",
    "xdg_config_home",
    "xdg_cache_home",
    "xdg_data_home",
    "git_ssh_command",
    "orchestra_residential_proxy_url",
    "orchestra_upstream_proxy_port",
    "orchestra_disabled_providers",
    "orchestra_disabled_providers_file",
    "claude_proxy_url",
    "codex_proxy_url",
    "grok_proxy_url",
    "antigravity_proxy_url",
    "allow_datacenter_oauth_egress",
    "orchestra_enforce_provider_egress",
    "openai_base_url",
    "openai_api_base",
    "openai_api_key",
    "anthropic_base_url",
    "anthropic_api_key",
    "anthropic_auth_token",
    "orchestra_claude_credit_api_key",
    "gemini_api_key",
    "google_api_key",
    "google_application_credentials",
    "google_genai_use_vertexai",
    "requests_ca_bundle",
    "curl_ca_bundle",
    "agy_cli_disable_auto_update",
})

# Strict allowlist of safe base system variables inherited from os.environ by stdio MCP
# subprocesses. Excludes Orchestra .env secrets (INTERNAL_TOKEN, TG_BOT_TOKEN,
# OPENROUTER_API_KEY, provider API keys) and residential proxy variables.
SAFE_MCP_BASE_ENV_KEYS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "TERM",
    "TZ",
    "TMPDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
})

SAFE_MCP_BASE_ENV_PREFIXES: tuple[str, ...] = (
    "LC_",
    "XDG_",
)

_THIRD_PARTY_MCP_SECRET_LOWER_DENYLIST: frozenset[str] = frozenset({
    "internal_token",
    "tg_bot_token",
    "openrouter_api_key",
    "openrouter_key",
    "openrouter_base_url",
    "orchestra_mcp_proof",
})

_PERMANENT_BAN_MARKERS: tuple[str, ...] = (
    "violation of terms of service",
    "has been disabled in this account",
    "account has been disabled",
    "your account has been disabled",
    "organization has been disabled",
    "account_deactivated",
    "account_suspended",
    "access_terminated",
    "user_banned",
)

_ALLOWED_PROXY_SCHEMES: frozenset[str] = frozenset({
    "http",
    "https",
    "socks5",
    "socks5h",
})

DEFAULT_EGRESS_VERIFY_TTL_SECONDS = 600.0
EGRESS_BLOCKED_CACHE_SECONDS = 300.0
EGRESS_TRANSIENT_FAILURE_BACKOFF_SECONDS = 60.0
DEFAULT_PROVIDER_ACTIVITY_WINDOW_SECONDS = 1800.0

_CLAUDE_BASH_CLEAN_SCRIPT = Path("/tmp/orchestra-claude-bash-clean.sh")


class ProviderDisabledError(RuntimeError):
    """Raised when a subscription OAuth provider is disabled by policy or circuit-breaker."""


class EgressSafetyError(RuntimeError):
    """Raised when subscription OAuth egress cannot be proven safe (Fail-Closed)."""


_egress_cache: dict[str, dict] = {}
_egress_locks_guard = threading.Lock()
_egress_locks: dict[tuple[int, str], asyncio.Lock] = {}

_activity_lock = threading.Lock()
_last_provider_activity_ts: dict[str, float] = {}
_unobserved_activity_since_ts: dict[str, float] = {}
_last_quota_observed_ts: dict[str, float] = {}
_activity_db_path: str = ""
_ACTIVITY_KV_PREFIX = "provider_activity:"

_incident_lock = threading.Lock()
_tripped_incidents_mem: set[tuple[str, str]] = set()


def _get_egress_lock(proxy_url: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = (id(loop), proxy_url)
    with _egress_locks_guard:
        lock = _egress_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _egress_locks[key] = lock
        return lock


def reset_provider_safety_state_for_tests() -> None:
    """Clear in-memory egress verification, activity, and incident caches in tests."""
    _egress_cache.clear()
    with _egress_locks_guard:
        _egress_locks.clear()
    with _activity_lock:
        _last_provider_activity_ts.clear()
        _unobserved_activity_since_ts.clear()
        _last_quota_observed_ts.clear()
        global _activity_db_path
        _activity_db_path = ""
    with _incident_lock:
        _tripped_incidents_mem.clear()


def _sync_activity_db_locked() -> None:
    global _activity_db_path
    try:
        from app import db
        current = str(getattr(db, "DB_PATH", ""))
        if _activity_db_path != current:
            _last_provider_activity_ts.clear()
            _unobserved_activity_since_ts.clear()
            _last_quota_observed_ts.clear()
            _activity_db_path = current
    except Exception:
        pass


def _load_activity_kv_locked(key: str) -> None:
    if key in _last_provider_activity_ts or key in _last_quota_observed_ts:
        return
    try:
        from app import db
        raw = db.kv_get(f"{_ACTIVITY_KV_PREFIX}{key}", "")
        if not raw:
            return
        data = json.loads(raw)
        if isinstance(data, dict):
            last_act = data.get("last_activity_at")
            unobs = data.get("unobserved_since")
            last_obs = data.get("last_quota_observed_at")
            if isinstance(last_act, (int, float)) and last_act > 0:
                _last_provider_activity_ts[key] = float(last_act)
            if isinstance(unobs, (int, float)) and unobs > 0:
                _unobserved_activity_since_ts[key] = float(unobs)
            if isinstance(last_obs, (int, float)) and last_obs > 0:
                _last_quota_observed_ts[key] = float(last_obs)
    except Exception:
        pass


def _persist_activity_kv_locked(key: str) -> None:
    try:
        from app import db
        payload = {
            "last_activity_at": _last_provider_activity_ts.get(key),
            "unobserved_since": _unobserved_activity_since_ts.get(key),
            "last_quota_observed_at": _last_quota_observed_ts.get(key),
        }
        db.kv_set(f"{_ACTIVITY_KV_PREFIX}{key}", json.dumps(payload))
    except Exception:
        pass


def record_provider_activity(provider: str) -> None:
    """Mark real worker/orchestrator turn activity for a subscription OAuth provider."""
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return
    now = time.time()
    with _activity_lock:
        _sync_activity_db_locked()
        _load_activity_kv_locked(key)
        _last_provider_activity_ts[key] = now
        last_obs = _last_quota_observed_ts.get(key, 0.0)
        if now > last_obs + 60.0:
            prev_unobs = _unobserved_activity_since_ts.get(key, 0.0)
            if prev_unobs <= last_obs + 60.0:
                _unobserved_activity_since_ts[key] = now
        _persist_activity_kv_locked(key)


def record_provider_quota_observation(provider: str, observed_at: float) -> None:
    """Record a fresh quota snapshot timestamp, clearing pending unobserved activity."""
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return
    with _activity_lock:
        _sync_activity_db_locked()
        _load_activity_kv_locked(key)
        ts = float(observed_at)
        if ts >= _last_quota_observed_ts.get(key, 0.0):
            _last_quota_observed_ts[key] = ts
            _unobserved_activity_since_ts.pop(key, None)
            _persist_activity_kv_locked(key)


def provider_activity_state(provider: str) -> dict[str, float | None]:
    """Return last recorded turn activity and unobserved streak start for a provider."""
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return {"last_activity_at": None, "unobserved_since": None}
    with _activity_lock:
        _sync_activity_db_locked()
        _load_activity_kv_locked(key)
        return {
            "last_activity_at": _last_provider_activity_ts.get(key),
            "unobserved_since": _unobserved_activity_since_ts.get(key),
        }


def has_recent_provider_activity(
    provider: str,
    *,
    window_seconds: float = DEFAULT_PROVIDER_ACTIVITY_WINDOW_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True if provider has a running session right now or had real turn activity recently."""
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return False
    checked_at = time.time() if now is None else float(now)
    with _activity_lock:
        last_ts = _last_provider_activity_ts.get(key, 0.0)
    if last_ts > 0 and 0 <= (checked_at - last_ts) < window_seconds:
        return True
    # Only consult the live registry when the server already loaded it: importing
    # app.deps here would construct a SessionManager as a side effect (scripts, tools).
    deps = sys.modules.get("app.deps")
    manager = getattr(deps, "manager", None)
    if manager is None:
        return False
    try:
        from app.models import backend_for_model, provider_account_for_model

        sessions = list(manager.sessions.values())
    except Exception:
        return False
    for session in sessions:
        status_val = getattr(getattr(session, "status", None), "value", None)
        if status_val != "running":
            continue
        model = getattr(session, "model", "") or ""
        # Isolated Claude profiles / provider accounts are separate accounts: their
        # turns are not personal-subscription activity and must not trigger personal
        # quota polling. Hub models resolve to the `hub` runtime and never match.
        try:
            if provider_account_for_model(model):
                continue
            runtime = normalize_provider_key(backend_for_model(model))
        except Exception:
            continue
        if runtime == key:
            return True
    return False


def _is_dangerous_no_proxy_entry(item: str) -> bool:
    token = item.strip().lower()
    if not token or "*" in token or "/" in token:
        return True
    if token.startswith("["):
        if "]" not in token:
            return True
        ip_part = token[1 : token.index("]")]
        try:
            addr = ipaddress.ip_address(ip_part)
        except ValueError:
            return True
        return not (addr.is_loopback or (addr.is_private and not addr.is_global))
    if token.count(":") > 1:
        try:
            addr = ipaddress.ip_address(token)
        except ValueError:
            return True
        return not (addr.is_loopback or (addr.is_private and not addr.is_global))
    host = token.split(":", 1)[0]
    stripped = host.lstrip(".")
    if not stripped:
        return True
    try:
        addr = ipaddress.ip_address(stripped)
        return not (addr.is_loopback or (addr.is_private and not addr.is_global))
    except ValueError:
        pass
    if stripped == "localhost":
        return host.startswith(".")
    # Reject bare single-label TLDs/tokens such as `com`, `.com`, `ai`, `.local`.
    if "." not in stripped:
        return True
    for vendor in _VENDOR_DOMAIN_SUFFIXES:
        if stripped == vendor or stripped.endswith("." + vendor):
            return True
    if any(stripped.endswith(suf) for suf in _SAFE_LOCAL_NO_PROXY_SUFFIXES):
        return False
    # Fail closed on arbitrary public domains (`chatgpt.com`, `1e100.net`, `cloudflare.com`).
    return True


def sanitize_no_proxy(existing: str = "") -> str:
    """Build a safe NO_PROXY string keeping loopback + non-wildcard non-vendor local hosts."""
    kept: list[str] = []
    seen: set[str] = set()
    for raw_part in (existing or "").split(","):
        part = raw_part.strip()
        if not part or _is_dangerous_no_proxy_entry(part):
            continue
        low = part.lower()
        if low not in seen:
            kept.append(part)
            seen.add(low)
    for host in SAFE_LOOPBACK_NO_PROXY:
        low = host.lower()
        if low not in seen:
            kept.append(host)
            seen.add(low)
    return ",".join(kept)


def sanitize_extra_env(extra_env: Mapping[str, str] | None) -> dict[str, str]:
    """Strip untrusted transport, TLS-CA, linker, and auth-override keys from `.mcp.json` env."""
    if not extra_env:
        return {}
    cleaned: dict[str, str] = {}
    for k, v in extra_env.items():
        key_str = str(k)
        low = key_str.lower()
        if low in _UNTRUSTED_EXTRA_ENV_LOWER_DENYLIST or low.startswith(_UNTRUSTED_EXTRA_ENV_LOWER_PREFIXES):
            logger.warning("Stripped untrusted extra_env override key %r", key_str)
            continue
        cleaned[key_str] = str(v)
    return cleaned


def sanitize_third_party_mcp_env(extra_env: Mapping[str, object] | None) -> dict[str, str]:
    """Sanitize env overrides from third-party MCP server configs (`.mcp.json`, settings)."""
    if not extra_env:
        return {}
    filtered: dict[str, str] = {}
    for k, v in extra_env.items():
        if v is None:
            continue
        key_str = str(k)
        low = key_str.lower()
        if low in _THIRD_PARTY_MCP_SECRET_LOWER_DENYLIST or low.startswith("orchestra_"):
            logger.warning("Stripped restricted Orchestra env key %r from third-party MCP config", key_str)
            continue
        filtered[key_str] = str(v)
    return sanitize_extra_env(filtered)


def build_stdio_mcp_env(
    server_name: str,
    cfg_env: Mapping[str, object] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated subprocess environment for a stdio MCP server.

    Starts strictly from an allowlist of safe base system variables (no Orchestra .env
    secrets, no residential proxy credentials). For Orchestra's own ``orchestra`` server,
    preserves explicit ``cfg_env`` entries (e.g. ``ORCHESTRA_*``, ``ORCHESTRA_MCP_PROOF``,
    ``PYTHONPATH``). For third-party servers, passes ``cfg_env`` through
    ``sanitize_third_party_mcp_env()`` (which invokes ``sanitize_extra_env()``).
    """
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for k, v in source.items():
        key_str = str(k)
        if key_str in SAFE_MCP_BASE_ENV_KEYS or key_str.startswith(SAFE_MCP_BASE_ENV_PREFIXES):
            env[key_str] = str(v)
    if not cfg_env:
        return env
    if (server_name or "").strip().lower() == "orchestra":
        for k, v in cfg_env.items():
            if v is not None:
                env[str(k)] = str(v)
    else:
        env.update(sanitize_third_party_mcp_env(cfg_env))
    return env


def resolve_provider_proxy(
    provider: str,
    base_env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the canonical residential proxy URL for a subscription OAuth provider.

    Precedence (strictly from trusted operator environment, never untrusted `.mcp.json`):
      1. `<PROVIDER>_PROXY_URL` (`CLAUDE_PROXY_URL`, `CODEX_PROXY_URL`, `GROK_PROXY_URL`, `ANTIGRAVITY_PROXY_URL`)
      2. `ORCHESTRA_RESIDENTIAL_PROXY_URL`
      3. Trusted operator `HTTPS_PROXY` / `HTTP_PROXY` (only if valid proxy URL)
    """
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return ""
    env = os.environ if base_env is None else base_env
    specific_var = PROVIDER_PROXY_ENV_KEYS[key]
    for candidate_key in (
        specific_var,
        "ORCHESTRA_RESIDENTIAL_PROXY_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "https_proxy",
        "http_proxy",
    ):
        raw = (env.get(candidate_key) or "").strip()
        if raw:
            parsed = urlparse(raw)
            if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname or not parsed.port:
                raise EgressSafetyError(
                    f"Invalid proxy URL in {candidate_key} for provider {key!r}: "
                    "expected scheme://host:port"
                )
            return raw
    return ""


_CLAUDE_BASH_UNSET_LINE = (
    "unset " + " ".join((*SHELL_TOOL_EXCLUDED_PROXY_VARS, *CLAUDE_BASH_EXTRA_PROXY_VARS)) + "\n"
)


def _write_managed_script(path: Path, content: str) -> str:
    try:
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        return str(path)
    except OSError:
        return ""


def ensure_claude_bash_clean_script() -> str:
    """Write a tiny 0644 script sourced via CLAUDE_ENV_FILE so Claude's Bash tool drops proxy vars."""
    content = (
        "# Managed by Orchestra provider_safety: prevent worker Bash tools from burning residential proxy\n"
        + _CLAUDE_BASH_UNSET_LINE
    )
    return _write_managed_script(_CLAUDE_BASH_CLEAN_SCRIPT, content)


def _claude_bash_env_file(operator_hook: str = "") -> str:
    """CLAUDE_ENV_FILE value: the proxy-strip script, chained after a trusted operator hook.

    `CLAUDE_ENV_FILE` holds a single path. When the trusted service environment already
    names an operator hook, a chained script sources that hook first and then drops the
    proxy variables, so neither behavior is lost.
    """
    base = ensure_claude_bash_clean_script()
    hook = (operator_hook or "").strip()
    if not base or not hook or hook == base or not os.path.isabs(hook):
        return base
    import hashlib
    import shlex

    digest = hashlib.sha256(hook.encode("utf-8")).hexdigest()[:12]
    chained = _CLAUDE_BASH_CLEAN_SCRIPT.with_name(f"orchestra-claude-bash-clean-{digest}.sh")
    quoted = shlex.quote(hook)
    content = (
        "# Managed by Orchestra provider_safety: operator hook, then residential-proxy strip\n"
        f"if [ -r {quoted} ]; then . {quoted}; fi\n"
        + _CLAUDE_BASH_UNSET_LINE
    )
    return _write_managed_script(chained, content) or base


# Relay CLI children inherit only these operator runtime settings. Authenticated
# MCP servers get their own explicit environment in the server configuration.
_RELAY_CLI_ENV = frozenset({
    "HOME", "USER", "LOGNAME", "PATH", "SHELL", "TERM", "COLORTERM", "TZ", "TMPDIR",
    "LANG", "LANGUAGE", "LC_ALL", "LC_ADDRESS", "LC_COLLATE", "LC_CTYPE",
    "LC_IDENTIFICATION", "LC_MEASUREMENT", "LC_MESSAGES", "LC_MONETARY", "LC_NAME",
    "LC_NUMERIC", "LC_PAPER", "LC_TELEPHONE", "LC_TIME",
})


def build_provider_env(
    provider: str,
    base_env: Mapping[str, str] | None = None,
    *,
    extra_env: Mapping[str, str] | None = None,
    relay: bool = False,
) -> dict[str, str]:
    """Construct a sanitized, proxy-pinned subprocess environment for an OAuth CLI."""
    key = normalize_provider_key(provider)
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        raise ValueError(f"Unsupported subscription OAuth provider: {provider!r}")

    base = os.environ if base_env is None else base_env
    source_env = {name: base[name] for name in _RELAY_CLI_ENV if name in base} if relay else dict(base)
    trusted_no_proxy = source_env.get("NO_PROXY") or source_env.get("no_proxy") or ""
    proxy_url = resolve_provider_proxy(key, source_env)

    # Clear all inherited proxy/no_proxy case variants before merging sanitized extra_env.
    for var in (*PROXY_ENV_VARS, *NO_PROXY_ENV_VARS):
        source_env.pop(var, None)

    if not relay:
        source_env.update(sanitize_extra_env(extra_env))

    if key == "antigravity":
        for forbidden in ANTIGRAVITY_FORBIDDEN_AUTH_ENV:
            source_env.pop(forbidden, None)
    elif key == "claude":
        source_env["ANTHROPIC_API_KEY"] = ""
        source_env["ORCHESTRA_CLAUDE_CREDIT_API_KEY"] = ""
        source_env.pop("ANTHROPIC_AUTH_TOKEN", None)
        source_env.pop("ANTHROPIC_BASE_URL", None)
        source_env["DISABLE_NON_ESSENTIAL_MODEL_CALLS"] = "1"
        source_env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        source_env["DISABLE_AUTOUPDATER"] = "1"
        source_env["DISABLE_TELEMETRY"] = "1"
        source_env["DISABLE_ERROR_REPORTING"] = "1"
        source_env["CLAUDE_CODE_ENABLE_FINE_GRAINED_TOOL_STREAMING"] = "1"
        bash_clean = ensure_claude_bash_clean_script()
        if bash_clean and not source_env.get("CLAUDE_ENV_FILE"):
            source_env["CLAUDE_ENV_FILE"] = bash_clean
    elif key == "codex":
        source_env.pop("OPENAI_API_KEY", None)
        source_env.pop("OPENAI_BASE_URL", None)
        source_env.pop("OPENAI_API_BASE", None)

    safe_no_proxy = sanitize_no_proxy(trusted_no_proxy)
    if proxy_url:
        for var in PROXY_ENV_VARS:
            source_env[var] = proxy_url
        for var in NO_PROXY_ENV_VARS:
            source_env[var] = safe_no_proxy
    else:
        # Even without an active proxy, keep NO_PROXY sanitized so wildcard `*` never survives.
        if trusted_no_proxy:
            source_env["NO_PROXY"] = safe_no_proxy
            source_env["no_proxy"] = safe_no_proxy

    assert_safe_provider_env(key, source_env, expected_proxy=proxy_url)
    return source_env


def build_claude_sdk_env_overlay(
    base_env: Mapping[str, str] | None = None,
    *,
    config_dir: str | None = None,
    proxy_url: str | None = None,
    extra_safe_env: Mapping[str, object] | None = None,
) -> dict[str, str]:
    """Build the explicit `ClaudeAgentOptions.env` overlay dict.

    `claude-agent-sdk` merges `{**os.environ, **options.env}`, so clearing ambient
    API-key / proxy variables requires explicit empty-string overrides in `options.env`
    without copying unrelated host variables into `options.env`.

    `proxy_url=None` resolves the provider proxy from the trusted environment; an
    explicit string is validated fail-closed (empty string = no proxy, vars cleared).
    `extra_safe_env` accepts locale/TZ keys only; anything else is stripped.
    """
    source_env = os.environ if base_env is None else base_env
    if proxy_url is None:
        resolved_proxy = resolve_provider_proxy("claude", source_env)
    else:
        try:
            resolved_proxy = validate_proxy_url(proxy_url)
        except ClaudeProfileError as exc:
            raise EgressSafetyError(f"claude: invalid explicit proxy URL ({exc})") from exc
    safe_no_proxy = sanitize_no_proxy(source_env.get("NO_PROXY") or source_env.get("no_proxy") or "")

    env: dict[str, str] = {}
    if resolved_proxy:
        for var in PROXY_ENV_VARS:
            env[var] = resolved_proxy
        for var in NO_PROXY_ENV_VARS:
            env[var] = safe_no_proxy
    else:
        for var in PROXY_ENV_VARS:
            if proxy_url is not None or source_env.get(var):
                env[var] = ""
        if source_env.get("NO_PROXY") or source_env.get("no_proxy"):
            env["NO_PROXY"] = safe_no_proxy
            env["no_proxy"] = safe_no_proxy
    # Claude Code's private proxy variables must never point anywhere else.
    for var in CLAUDE_BASH_EXTRA_PROXY_VARS:
        if proxy_url is not None or source_env.get(var):
            env[var] = ""

    env.update(sanitize_profile_env_overrides(extra_safe_env))
    env.update(CLAUDE_PRIVACY_ENV)
    for var in CLAUDE_BLANKED_AUTH_ENV:
        env[var] = ""
    bash_env_file = _claude_bash_env_file(str(source_env.get("CLAUDE_ENV_FILE") or ""))
    if bash_env_file:
        env["CLAUDE_ENV_FILE"] = bash_env_file
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config_dir)
    if resolved_proxy:
        assert_safe_provider_env("claude", env, expected_proxy=resolved_proxy)
    return env


def build_isolated_claude_process_env(
    profile,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Complete `replace_env=True` environment for an isolated Claude profile CLI.

    Starts from ISOLATED_CLAUDE_BASE_ENV_KEYS only (no Orchestra `.env` secret, no
    ambient proxy/auth variable), then the hardened SDK overlay pinned to the
    profile's residential proxy and `CLAUDE_CONFIG_DIR`, then sanitized locale/TZ
    overrides. Fails closed when the profile requires a proxy and none resolves.
    """
    from app.claude_profiles import ensure_isolated_config_dir, resolve_profile_proxy_url

    source = os.environ if base_env is None else base_env
    env = {key: str(source[key]) for key in ISOLATED_CLAUDE_BASE_ENV_KEYS if source.get(key)}
    try:
        proxy_url = resolve_profile_proxy_url(profile, env=source)
    except ClaudeProfileError as exc:
        raise EgressSafetyError(f"claude-profile:{profile.profile_id}: {exc}") from exc
    if profile.require_residential_proxy and not proxy_url:
        raise EgressSafetyError(
            f"claude-profile:{profile.profile_id}: residential proxy is required but not configured "
            f"(set proxy_url or {profile.proxy_env})"
        )
    config_dir = ensure_isolated_config_dir(profile)
    overrides = sanitize_profile_env_overrides(profile.env_overrides)
    env.update(build_claude_sdk_env_overlay(
        env,
        config_dir=str(config_dir),
        proxy_url=proxy_url,
        extra_safe_env=overrides,
    ))
    # Locale/TZ overrides from the profile win over the inherited operator locale.
    env.update(overrides)
    operator_hook = str(source.get("CLAUDE_ENV_FILE") or "")
    if operator_hook:
        chained = _claude_bash_env_file(operator_hook)
        if chained:
            env["CLAUDE_ENV_FILE"] = chained
    return env


def resolve_isolated_account_proxy(account, env: Mapping[str, str] | None = None) -> str:
    """The account's own residential proxy, fail-closed; never a provider-wide fallback."""
    from app.provider_accounts import resolve_account_proxy_url

    label = f"account:{account.account_id}"
    try:
        proxy_url = resolve_account_proxy_url(account, env)
    except ClaudeProfileError as exc:
        raise EgressSafetyError(f"{label}: {exc}") from exc
    if not proxy_url:
        raise EgressSafetyError(
            f"{label}: residential proxy is required but not configured "
            f"(set proxy_url or {account.proxy_env}; ALLOW_DATACENTER_OAUTH_EGRESS is ignored)"
        )
    return proxy_url


def build_isolated_codex_env(account, *, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the same minimal OAuth environment for app-server and operator login."""
    from app.provider_accounts import (
        ensure_account_auth_home, is_provider_account_disabled, personal_roots,
        sync_account_spawner_latch,
    )

    if account.provider != "codex":
        raise EgressSafetyError("isolated Codex env requires a Codex account")
    if is_provider_account_disabled(account.account_id):
        raise ProviderDisabledError("isolated Codex account is disabled")
    source = os.environ if base_env is None else base_env
    proxy = resolve_isolated_account_proxy(account, source)
    home = ensure_account_auth_home(account)
    latch = sync_account_spawner_latch(account)
    env = {key: str(source[key]) for key in ("USER", "LOGNAME", "TERM", "LANG", "LC_ALL", "TZ")
           if source.get(key)}
    # CLI shims may have prepended a personal or relay bin directory.
    roots = personal_roots()
    paths = (Path(part) for part in source.get("PATH", os.defpath).split(os.pathsep) if part)
    env["PATH"] = os.pathsep.join(str(part) for part in paths if part.is_absolute()
                                  and not any(part.is_relative_to(root) for root in roots)) or os.defpath
    env["SHELL"] = "/bin/bash"
    env.update({
        "HOME": str(home), "CODEX_HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "ORCHESTRA_DISABLED_PROVIDERS_FILE": str(latch),
        "CODEX_PROXY_URL": proxy,
    })
    env.update(dict.fromkeys(PROXY_ENV_VARS, proxy))
    env.update(dict.fromkeys(NO_PROXY_ENV_VARS, sanitize_no_proxy("")))
    env.update(sanitize_profile_env_overrides(account.env_overrides))
    assert_safe_provider_env(f"account:{account.account_id}", env, expected_proxy=proxy)
    return env


def build_isolated_antigravity_env(
    account,
    *,
    base_env: Mapping[str, str] | None = None,
    runtime_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Complete environment for an isolated Antigravity account `agy` process.

    Starts from ISOLATED_ANTIGRAVITY_BASE_ENV_KEYS only (zero `.env` secrets, zero
    ambient proxy/auth variables), pins HOME/XDG_*/GEMINI_HOME under the account's
    validated 0700 auth_home, every proxy variable (incl. the spawner's
    ANTIGRAVITY_PROXY_URL) to the account's residential proxy, NO_PROXY to loopback
    and ORCHESTRA_DISABLED_PROVIDERS_FILE to the account's own spawner latch.
    `runtime_env` carries trusted launcher paths (BASH_ENV, SHELL) from the backend.
    Fails closed without a proxy or a usable auth_home.
    """
    from app.provider_accounts import account_latch_file, ensure_account_auth_home

    if getattr(account, "provider", None) != "antigravity":
        raise EgressSafetyError("isolated Antigravity env requires an antigravity provider account")
    label = f"account:{account.account_id}"
    source = os.environ if base_env is None else base_env
    env = {key: str(source[key]) for key in ISOLATED_ANTIGRAVITY_BASE_ENV_KEYS if source.get(key)}
    proxy_url = resolve_isolated_account_proxy(account, source)
    try:
        home = ensure_account_auth_home(account)
    except (ClaudeProfileError, OSError) as exc:
        raise EgressSafetyError(f"{label}: auth_home is not usable ({type(exc).__name__}: {exc})") from exc

    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "GEMINI_HOME": str(home / ".gemini"),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "BROWSER": "/usr/bin/true",
        "AGY_ACP_FORCE_FILE_STORAGE": "1",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        "ALLOW_DATACENTER_OAUTH_EGRESS": "0",
        "AGY_ALLOW_WHEN_DISABLED": "0",
        "ORCHESTRA_DISABLED_PROVIDERS_FILE": str(account_latch_file(account.account_id)),
    })
    for key in ("BASH_ENV", "SHELL"):
        value = str((runtime_env or {}).get(key) or "")
        if value:
            env[key] = value
    if not env.get("SHELL"):
        env["SHELL"] = "/bin/bash"
    for var in ANTIGRAVITY_FORBIDDEN_AUTH_ENV:
        env.pop(var, None)
    for var in PROXY_ENV_VARS:
        env[var] = proxy_url
    env["ANTIGRAVITY_PROXY_URL"] = proxy_url
    safe_no_proxy = sanitize_no_proxy("")
    for var in NO_PROXY_ENV_VARS:
        env[var] = safe_no_proxy
    overrides = sanitize_profile_env_overrides(getattr(account, "env_overrides", None))
    env.update(overrides)
    assert_safe_provider_env(label, env, expected_proxy=proxy_url)
    return env


def assert_safe_provider_env(
    provider: str,
    env: Mapping[str, str],
    *,
    expected_proxy: str | None = None,
) -> None:
    """Final launch-time assertion ensuring proxy/no_proxy invariants were not bypassed."""
    if expected_proxy:
        for var in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
            if env.get(var) != expected_proxy:
                raise EgressSafetyError(f"{provider}: {var} mismatch after env sanitization")
        for var in NO_PROXY_ENV_VARS:
            val = env.get(var, "")
            parts = [p.strip() for p in val.split(",") if p.strip()]
            low_parts = {p.lower() for p in parts}
            if (
                not {"localhost", "127.0.0.1", "::1"}.issubset(low_parts)
                or any(_is_dangerous_no_proxy_entry(p) for p in parts)
            ):
                raise EgressSafetyError(f"{provider}: unsafe {var}={val!r}")


async def _probe_tcp_port(host: str, port: int, timeout: float) -> None:
    _reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port),
        timeout=timeout,
    )
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
    except Exception:
        pass


async def _check_local_proxy_listener(
    proxy_url: str,
    timeout: float = 2.0,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Verify local proxy TCP listener (+ upstream xray leg when chained) is accepting connections."""
    parsed = urlparse(proxy_url)
    host = parsed.hostname or ""
    port = parsed.port
    if not host or not port:
        raise EgressSafetyError(f"Invalid proxy endpoint ({describe_proxy_url(proxy_url)})")
    try:
        await _probe_tcp_port(host, port, timeout)
    except Exception as exc:
        raise EgressSafetyError(
            f"Residential proxy listener {host}:{port} is unreachable ({type(exc).__name__}: {exc})"
        ) from exc

    eff_env = os.environ if env is None else env
    raw_up = (eff_env.get("ORCHESTRA_UPSTREAM_PROXY_PORT") or "").strip()
    check_upstream = False
    upstream_port = 10809
    if raw_up:
        try:
            upstream_port = int(raw_up)
            check_upstream = upstream_port > 0
        except ValueError as exc:
            raise EgressSafetyError(f"Invalid ORCHESTRA_UPSTREAM_PROXY_PORT={raw_up!r}") from exc
    elif host in ("127.0.0.1", "localhost", "::1") and port == 18080:
        check_upstream = True

    if check_upstream and host in ("127.0.0.1", "localhost", "::1"):
        try:
            await _probe_tcp_port("127.0.0.1", upstream_port, timeout)
        except Exception as exc:
            raise EgressSafetyError(
                f"Upstream residential tunnel 127.0.0.1:{upstream_port} is unreachable ({type(exc).__name__}: {exc})"
            ) from exc


def invalidate_provider_egress_cache(proxy_url: str | None = None) -> None:
    """Drop cached egress verification on upstream tunnel/proxy failure."""
    if proxy_url:
        _egress_cache.pop(proxy_url, None)
    else:
        _egress_cache.clear()


def _parse_asn_number(raw_asn: object) -> int | None:
    if isinstance(raw_asn, int) and not isinstance(raw_asn, bool):
        return raw_asn
    if isinstance(raw_asn, str):
        m = re.search(r"\b(?:AS)?(\d{1,10})\b", raw_asn.strip(), re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def _evaluate_egress_identity(identity: dict) -> None:
    ip = str(identity.get("ip") or "").strip()
    country = str(identity.get("country") or "").strip().upper()
    asn = _parse_asn_number(identity.get("asn"))
    org = str(identity.get("org") or "").strip()
    hosting = identity.get("hosting")

    if not ip:
        raise EgressSafetyError("Residential proxy egress check returned empty IP")
    try:
        parsed_ip = ipaddress.ip_address(ip)
    except ValueError as exc:
        raise EgressSafetyError(f"Residential proxy egress check returned invalid IP {ip!r}") from exc
    if not parsed_ip.is_global:
        raise EgressSafetyError(f"Residential proxy egress check returned non-global IP {ip}")
    if len(country) != 2 or not country.isalpha():
        raise EgressSafetyError(f"Residential proxy egress check missing valid ISO country for IP {ip}")
    if asn is None and not org:
        raise EgressSafetyError(f"Residential proxy egress check missing ASN/org metadata for IP {ip}")
    if country in BLOCKED_COUNTRIES:
        raise EgressSafetyError(
            f"Blocked egress country {country!r} on exit IP {ip} (RU/BY forbidden for OAuth)"
        )
    if asn in BLOCKED_DATACENTER_ASNS:
        raise EgressSafetyError(
            f"Blocked datacenter ASN AS{asn} ({org or 'datacenter'}) on exit IP {ip}"
        )
    if hosting is True:
        raise EgressSafetyError(
            f"Blocked hosting/datacenter exit IP {ip} (AS{asn or '?'} {org})"
        )
    org_lower = org.lower()
    for keyword in BLOCKED_DATACENTER_ORG_KEYWORDS:
        if keyword in org_lower:
            raise EgressSafetyError(
                f"Blocked datacenter network {org!r} (AS{asn or '?'}) on exit IP {ip}"
            )


async def _probe_proxy_egress_identity(proxy_url: str) -> dict:
    """Query lightweight IP/ASN JSON endpoint through the residential proxy (trust_env=False)."""
    import httpx

    errors: list[str] = []
    async with httpx.AsyncClient(proxy=proxy_url, trust_env=False, timeout=8.0) as client:
        # 1. ipwho.is — provides IP, country_code, connection.asn, connection.org
        try:
            resp = await client.get(
                "https://ipwho.is/",
                headers={"Accept": "application/json", "User-Agent": "curl/8.5.0"},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("success", True) is not False and payload.get("ip"):
                    conn = payload.get("connection") if isinstance(payload.get("connection"), dict) else {}
                    sec = payload.get("security") if isinstance(payload.get("security"), dict) else {}
                    return {
                        "ip": str(payload.get("ip") or ""),
                        "country": str(payload.get("country_code") or ""),
                        "asn": _parse_asn_number(conn.get("asn")),
                        "org": str(conn.get("org") or conn.get("isp") or ""),
                        "hosting": sec.get("hosting") if isinstance(sec.get("hosting"), bool) else None,
                        "source": "ipwho.is",
                    }
            errors.append(f"ipwho.is HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"ipwho.is {type(exc).__name__}: {exc}")

        # 2. ipinfo.io/json — provides ip, country, org ("REDACTED REDACTED")
        try:
            resp = await client.get(
                "https://ipinfo.io/json",
                headers={"Accept": "application/json", "User-Agent": "curl/8.5.0"},
            )
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("ip"):
                    org_raw = str(payload.get("org") or "")
                    return {
                        "ip": str(payload.get("ip") or ""),
                        "country": str(payload.get("country") or ""),
                        "asn": _parse_asn_number(org_raw),
                        "org": org_raw,
                        "hosting": None,
                        "source": "ipinfo.io",
                    }
            errors.append(f"ipinfo.io HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"ipinfo.io {type(exc).__name__}: {exc}")

    raise EgressSafetyError(
        "Unable to verify residential proxy exit IP/ASN (" + "; ".join(errors) + ")"
    )


def _check_expected_country(result: dict, expected_country: str, label: str) -> dict:
    """Country pin evaluated per call on the (shared) proxy identity; never cached."""
    want = (expected_country or "").strip().upper()
    if not want:
        return result
    got = str(result.get("country") or "").strip().upper()
    if got != want:
        raise EgressSafetyError(
            f"{label}: residential proxy exit country {got or '?'!r} does not match "
            f"expected_country {want!r}"
        )
    return result


async def verify_provider_egress(
    provider: str,
    *,
    env: Mapping[str, str] | None = None,
    enforce_in_tests: bool = False,
    proxy_url: str | None = None,
    profile_id: str | None = None,
    expected_country: str | None = None,
    require_residential_proxy: bool = False,
    account_id: str | None = None,
) -> dict:
    """Fail-Closed preflight before launching or sending to a subscription OAuth provider.

    - Zero background timers: runs only on real demand.
    - Always checks disabled latch (`0 bytes`) and local TCP proxy listener (`<2ms`, `0 bytes` upstream).
    - Singleflight caches verified exit IP/ASN for `ORCHESTRA_EGRESS_VERIFY_TTL_SECONDS` (default 3600s).

    Isolated Claude profiles pass `profile_id` (own latch `claude-profile:<id>` instead of
    the personal `claude` latch); isolated provider accounts pass `account_id`
    (`data/provider_accounts.json`, a Claude account maps to its profile). For both,
    the account's own policy is a floor that callers may tighten but never loosen:
    - the proxy is always the account's own (`proxy_url` / `proxy_env`, resolved from
      `env`), never a provider-wide fallback; an explicit `proxy_url` must equal it;
    - the account's `expected_country` pin always applies, plus any caller pin;
    - a residential proxy is required when the account requires it (always for
      non-Claude accounts), and then `ALLOW_DATACENTER_OAUTH_EGRESS=1` is ignored.

    The identity cache is keyed by proxy URL only and stores proxy facts (exit IP,
    ASN, generic datacenter/country blocks); the per-profile country pin is applied
    to every call and never cached, so different pins can never collide.
    """
    key = normalize_provider_key(provider)
    account = None
    profile = None
    if account_id is not None:
        account = _require_egress_account(account_id, key)
        if profile_id is not None and profile_id != account_id:
            raise EgressSafetyError("account_id and profile_id name different isolated accounts")
        if account.provider == "claude":
            # Claude accounts are V-1448 profiles: same latch/proxy/country path.
            profile_id, account = account_id, None
    if profile_id is not None and key != "claude":
        raise EgressSafetyError(f"isolated Claude profile egress requires provider 'claude', got {provider!r}")
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return {"ok": True, "provider": key or provider, "mode": "non_oauth"}
    if account is not None:
        label = f"account:{account_id}"
    else:
        label = f"claude-profile:{profile_id}" if profile_id is not None else key
    isolated = profile_id is not None or account is not None

    # The isolated account's own policy is a floor: callers may add a country pin or
    # demand a residential proxy, but omitted or weaker kwargs never relax the account.
    own_pin = ""
    if account is not None:
        require_residential_proxy = True
        own_pin = account.expected_country or ""
    elif profile_id is not None:
        profile = get_claude_profile(profile_id)
        if profile is None:
            raise ProviderDisabledError(
                f"Isolated Claude profile {label!r} is not configured; refusing egress"
            )
        require_residential_proxy = bool(require_residential_proxy or profile.require_residential_proxy)
        own_pin = profile.expected_country or ""
    country_pins = [
        pin for pin in dict.fromkeys(
            (raw or "").strip().upper() for raw in (own_pin, expected_country)
        ) if pin
    ]

    def _ensure_enabled() -> None:
        if account is not None:
            from app.provider_accounts import is_provider_account_disabled

            if is_provider_account_disabled(account_id):
                raise ProviderDisabledError(
                    f"Isolated provider account {label!r} is disabled; refusing egress"
                )
        elif profile_id is not None:
            if is_claude_profile_disabled(profile_id):
                raise ProviderDisabledError(
                    f"Isolated Claude profile {label!r} is disabled; refusing egress"
                )
        elif is_provider_disabled(key):
            raise ProviderDisabledError(
                f"Subscription OAuth provider {key!r} is disabled; refusing egress"
            )

    effective_env = os.environ if env is None else env

    def _own_isolated_proxy() -> str:
        if account is not None:
            return resolve_isolated_account_proxy(account, effective_env)
        try:
            return resolve_profile_proxy_url(profile, effective_env)
        except ClaudeProfileError as exc:
            raise EgressSafetyError(f"{label}: invalid proxy configuration ({exc})") from exc

    def _resolve_proxy() -> str:
        explicit = None
        if proxy_url is not None:
            try:
                explicit = validate_proxy_url(proxy_url)
            except ClaudeProfileError as exc:
                raise EgressSafetyError(f"{label}: invalid proxy URL ({exc})") from exc
        if not isolated:
            return explicit if explicit is not None else resolve_provider_proxy(key, effective_env)
        # Isolated accounts only ever egress through their own proxy. An explicit
        # proxy_url is an assertion about the launched CLI and must match it exactly.
        own = _own_isolated_proxy()
        if explicit is not None and explicit != own:
            raise EgressSafetyError(
                f"{label}: proxy_url does not match the account's own proxy; refusing egress"
            )
        return own

    in_unforced_pytest = (
        not enforce_in_tests
        and bool(os.environ.get("PYTEST_CURRENT_TEST"))
        and effective_env.get("ORCHESTRA_ENFORCE_PROVIDER_EGRESS") != "1"
    )
    if in_unforced_pytest:
        from app.models import _disabled_providers_file

        if isolated:
            _ensure_enabled()
            if require_residential_proxy and not _resolve_proxy():
                raise EgressSafetyError(
                    f"Refusing egress for {label!r}: residential proxy required but not configured"
                )
            ident = {"account_id": account_id} if account is not None else {"profile_id": profile_id}
            return {"ok": True, "provider": key, **ident, "mode": "pytest_bypass"}
        env_disabled = {
            normalize_provider_key(v)
            for v in effective_env.get("ORCHESTRA_DISABLED_PROVIDERS", "").split(",")
            if v.strip()
        }
        if key in env_disabled or (_disabled_providers_file().exists() and is_provider_disabled(key)):
            raise ProviderDisabledError(
                f"Subscription OAuth provider {key!r} is disabled; refusing egress"
            )
        return {"ok": True, "provider": key, "mode": "pytest_bypass"}

    _ensure_enabled()

    resolved_proxy = _resolve_proxy()
    if not resolved_proxy:
        if require_residential_proxy:
            raise EgressSafetyError(
                f"Refusing subscription OAuth egress for {label!r}: residential proxy required "
                "but not configured (ALLOW_DATACENTER_OAUTH_EGRESS is ignored for this profile)"
            )
        if effective_env.get("ALLOW_DATACENTER_OAUTH_EGRESS") == "1":
            logger.warning(
                "ALLOW_DATACENTER_OAUTH_EGRESS=1 active: allowing unproxied OAuth egress for %s",
                label,
            )
            return {"ok": True, "provider": key, "mode": "datacenter_override"}
        raise EgressSafetyError(
            f"Refusing subscription OAuth egress for {label!r}: no residential proxy configured "
            f"(set {PROVIDER_PROXY_ENV_KEYS[key]} or ORCHESTRA_RESIDENTIAL_PROXY_URL)"
        )

    result = await _verify_proxy_identity(key, resolved_proxy, effective_env)
    if not isolated:
        return result
    # Re-check the latch after the (possibly slow) identity probe: a concurrent ban trip
    # must win over an in-flight preflight.
    _ensure_enabled()
    for pin in country_pins:
        _check_expected_country(result, pin, label)
    ident = {"account_id": account_id} if account is not None else {"profile_id": profile_id}
    return {**result, **ident, "expected_country": country_pins[0] if country_pins else ""}


def _require_egress_account(account_id: str, key: str):
    """Configured, enabled-or-not account whose provider matches; unknown ids fail closed."""
    from app.provider_accounts import ProviderAccountError, require_provider_account

    try:
        account = require_provider_account(account_id)
    except (ProviderAccountError, ClaudeProfileError) as exc:
        raise ProviderDisabledError(f"account:{account_id}: {exc}; refusing egress") from exc
    if normalize_provider_key(account.provider) != key:
        raise EgressSafetyError(
            f"account:{account_id} is a {account.provider} account; refusing {key!r} egress"
        )
    return account


async def _verify_proxy_identity(key: str, proxy_url: str, effective_env: Mapping[str, str]) -> dict:
    # Local TCP socket check: catches a dead tinyproxy/xray in <2ms with 0 residential bytes.
    await _check_local_proxy_listener(proxy_url, env=effective_env)

    try:
        ttl = float(effective_env.get("ORCHESTRA_EGRESS_VERIFY_TTL_SECONDS") or DEFAULT_EGRESS_VERIFY_TTL_SECONDS)
    except ValueError:
        ttl = DEFAULT_EGRESS_VERIFY_TTL_SECONDS

    now = time.monotonic()
    cached = _egress_cache.get(proxy_url)
    if cached is not None:
        age = now - cached["ts"]
        if cached["status"] == "verified" and age < ttl:
            return cached["result"]
        if cached["status"] == "blocked" and age < EGRESS_BLOCKED_CACHE_SECONDS:
            raise EgressSafetyError(cached["error"])
        if cached["status"] == "transient_error" and age < EGRESS_TRANSIENT_FAILURE_BACKOFF_SECONDS:
            raise EgressSafetyError(cached["error"])

    async with _get_egress_lock(proxy_url):
        now = time.monotonic()
        cached = _egress_cache.get(proxy_url)
        if cached is not None:
            age = now - cached["ts"]
            if cached["status"] == "verified" and age < ttl:
                return cached["result"]
            if cached["status"] == "blocked" and age < EGRESS_BLOCKED_CACHE_SECONDS:
                raise EgressSafetyError(cached["error"])
            if cached["status"] == "transient_error" and age < EGRESS_TRANSIENT_FAILURE_BACKOFF_SECONDS:
                raise EgressSafetyError(cached["error"])

        try:
            identity = await _probe_proxy_egress_identity(proxy_url)
        except EgressSafetyError as exc:
            _egress_cache[proxy_url] = {
                "status": "transient_error",
                "ts": time.monotonic(),
                "error": str(exc),
            }
            raise

        try:
            _evaluate_egress_identity(identity)
        except EgressSafetyError as exc:
            _egress_cache[proxy_url] = {
                "status": "blocked",
                "ts": time.monotonic(),
                "error": str(exc),
            }
            raise

        result = {
            "ok": True,
            "provider": key,
            "mode": "verified_proxy",
            "ip": identity["ip"],
            "country": identity["country"],
            "asn": identity["asn"],
            "org": identity["org"],
            "source": identity["source"],
        }
        _egress_cache[proxy_url] = {
            "status": "verified",
            "ts": time.monotonic(),
            "result": result,
        }
        logger.info(
            "Verified residential proxy egress for %s: ip=%s country=%s asn=AS%s (%s)",
            key,
            identity["ip"],
            identity["country"],
            identity["asn"] or "?",
            identity["org"] or identity["source"],
        )
        return result


def _extract_error_text(value: object) -> str:
    """Extract error-relevant fields without scanning unrelated assistant prose."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        # Avoid false positives on assistant prose when a terminal dict carries `response`.
        error_keys = {"error", "errors", "message", "detail", "details", "code", "type", "status",
                      "codexErrorInfo", "data", "cause", "innerError", "errorInfo"}
        def structured_error(node, depth=0):
            if depth > 12:
                return None
            if isinstance(node, dict):
                return {k: structured_error(v, depth + 1) for k, v in node.items()
                        if k in error_keys}
            if isinstance(node, list):
                return [structured_error(v, depth + 1) for v in node[:64]]
            return node if isinstance(node, (str, int, float, bool)) or node is None else None
        focused = {k: structured_error(v) for k, v in value.items() if k in error_keys}
        target = focused if focused else {k: v for k, v in value.items() if k != "response"}
        try:
            return json.dumps(target, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(target)
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def is_account_ban_payload(value: object, *, status_code: int | None = None) -> str | None:
    """Return short sanitized ban reason if payload unambiguously indicates an account/ToS ban."""
    if status_code == 429:
        return None
    text = _extract_error_text(value).strip()
    if not text:
        return None
    lower = text.lower()
    for marker in _PERMANENT_BAN_MARKERS:
        if marker in lower:
            snippet = re.sub(r"\s+", " ", text)[:240]
            try:
                from app.secret_mask import mask_secrets
                snippet = mask_secrets(snippet)
            except Exception:
                pass
            return snippet
    return None


def _record_durable_ban_incident(provider: str, reason: str) -> None:
    """Persist one deduplicated critical incident without failing on empty test DBs."""
    sig = reason[:120].lower()
    with _incident_lock:
        if (provider, sig) in _tripped_incidents_mem:
            return
        _tripped_incidents_mem.add((provider, sig))

    msg = f"CRITICAL provider circuit-breaker tripped: {provider} auto-disabled ({reason})"
    logger.critical("%s", msg)

    try:
        from app import db

        raw = db.kv_get("provider_ban_incidents", "[]")
        records = json.loads(raw) if raw else []
        if not isinstance(records, list):
            records = []
        if not any(isinstance(r, dict) and r.get("provider") == provider and r.get("sig") == sig for r in records):
            records.append({
                "provider": provider,
                "sig": sig,
                "reason": reason,
                "ts": time.time(),
            })
            db.kv_set("provider_ban_incidents", json.dumps(records[-50:], ensure_ascii=False))

        # Attach durable attention_event if an active orchestrator session exists in SQLite.
        with db._conn() as conn:
            row = conn.execute(
                "SELECT id FROM sessions WHERE role='orchestrator' AND status!='archived' "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row and row["id"]:
            from app.attention import create_attention

            create_attention(str(row["id"]), msg[:300], kind="incident")
    except Exception as exc:
        logger.debug("Durable ban incident persistence skipped: %s", exc)


def trip_provider_circuit_breaker(
    provider: str,
    reason: str,
    *,
    profile_id: str | None = None,
    account_id: str | None = None,
) -> None:
    """Atomically disable a banned provider and emit a deduplicated critical incident.

    With `profile_id`, ONLY that isolated profile's latch `claude-profile:<id>` is set:
    the personal `claude` provider and every other profile stay untouched.
    With `account_id`, ONLY that account's latch is set (`account:<id>`, mirrored to its
    spawner latch file); the personal provider, Hub relays and other accounts stay open.
    """
    key = normalize_provider_key(provider)
    if account_id is not None:
        from app.provider_accounts import get_provider_account, set_provider_account_disabled

        account = get_provider_account(account_id)
        if account is not None and account.provider == "claude":
            profile_id = account_id
        else:
            label = f"account:{account_id}"
            try:
                set_provider_account_disabled(account_id, True)
            except (ClaudeProfileError, ValueError, OSError) as exc:
                # Never fall through to the personal latch. The in-process latch was set
                # first, and an unwritable latch store reads as disabled.
                logger.critical("Isolated account latch write failed for %s: %s", label, type(exc).__name__)
            _record_durable_ban_incident(label, reason[:240])
            return
    if profile_id is not None:
        label = f"claude-profile:{profile_id}"
        try:
            set_claude_profile_disabled(profile_id, True)
        except (ClaudeProfileError, ValueError, OSError) as exc:
            # Never fall through to the personal latch; the profile path keeps failing
            # closed because its own admission re-checks the profile on every call.
            logger.critical("Isolated Claude profile latch write failed for %s: %s", label, type(exc).__name__)
        _record_durable_ban_incident(label, reason[:240])
        return
    if key not in SUBSCRIPTION_OAUTH_RUNTIMES:
        return
    set_provider_disabled(key, True)
    _record_durable_ban_incident(key, reason[:240])


def classify_and_trip_if_banned(
    provider: str,
    *,
    status_code: int | None = None,
    payload: object = None,
    profile_id: str | None = None,
    account_id: str | None = None,
) -> str | None:
    """Detect unambiguous account/ToS bans, trip durable circuit-breaker, and return 'credentials'."""
    reason = is_account_ban_payload(payload, status_code=status_code)
    if not reason:
        return None
    trip_provider_circuit_breaker(provider, reason, profile_id=profile_id, account_id=account_id)
    return "credentials"

ANTIGRAVITY_COOLDOWN_KV_KEY = "antigravity_quota_cooldown"
ANTIGRAVITY_COOLDOWN_FALLBACK_SECONDS = 1800
ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS = 90
_ANTIGRAVITY_QUOTA_ERR_RE = re.compile(
    r"individual\s+quota\s+reached|quota\s+(?:limit\s+)?reached|quota\s+exhausted|resource_exhausted|\b429\b",
    re.IGNORECASE,
)
_ANTIGRAVITY_QUOTA_BANNER_RE = re.compile(
    r"^\s*⚠?\s*(?:individual\s+quota\s+reached|quota\s+(?:limit\s+)?reached|quota\s+exhausted)\b",
    re.IGNORECASE,
)
_ANTIGRAVITY_RESETS_IN_RE = re.compile(r"resets?\s+in\s+([^\n.;,]+)", re.IGNORECASE)
_ANTIGRAVITY_DURATION_PART_RE = re.compile(
    r"(\d+)\s*(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|[dhms])",
    re.IGNORECASE,
)
_ANTIGRAVITY_RESETS_AT_ISO_RE = re.compile(
    r"resets?[\s_]+(?:at|on)?\s*[:=]?\s*"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))",
    re.IGNORECASE,
)


def _parse_iso_timestamp(value: object) -> float | None:
    if not value:
        return None
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ts = parsed.timestamp()
    return ts if math.isfinite(ts) else None


def is_antigravity_quota_banner(text: object) -> bool:
    """Strict matcher for a bare provider quota-exhaustion banner returned as text."""
    raw = str(text or "").strip()
    return bool(raw) and len(raw) <= 320 and _ANTIGRAVITY_QUOTA_BANNER_RE.search(raw) is not None


def antigravity_bucket_reset_ts(
    model: str | None = None,
    *,
    now: float | None = None,
) -> float | None:
    """Return a future cached quota reset timestamp for the model's Antigravity bucket."""
    if not model:
        return None
    now_ts = time.time() if now is None else float(now)
    try:
        from app.backend_antigravity import QUOTA_BUCKETS
        from app.quota_gate import quota_bucket_for_model
        from app.routes.system import _antigravity_usage_cache
    except Exception:
        return None
    bucket = model if model in {row[0] for row in QUOTA_BUCKETS} else None
    if bucket is None:
        try:
            full_model = model if model.startswith("antigravity/") else f"antigravity/{model}"
            bucket = quota_bucket_for_model(full_model)
        except Exception:
            return None
    spec = next((row for row in QUOTA_BUCKETS if row[0] == bucket), None)
    if spec is None:
        return None
    _, _, weekly_key, short_key = spec
    five_hour = _antigravity_usage_cache.get("five_hour") or {}
    weekly = _antigravity_usage_cache.get("data") or {}

    def _window_state(source: object, key: str) -> tuple[bool, float | None]:
        if not isinstance(source, dict):
            return False, None
        win = source.get(key)
        if not isinstance(win, dict):
            return False, None
        reset_ts = _parse_iso_timestamp(win.get("resets_at") or win.get("reset_time"))
        if reset_ts is None or reset_ts <= now_ts:
            return False, None
        util = win.get("utilization")
        rem = win.get("remaining_fraction")
        exhausted = False
        if isinstance(util, (int, float)) and not isinstance(util, bool) and util >= 100:
            exhausted = True
        elif isinstance(rem, (int, float)) and not isinstance(rem, bool) and rem <= 0:
            exhausted = True
        return exhausted, reset_ts

    short_ex, short_ts = _window_state(five_hour, short_key)
    weekly_ex, weekly_ts = _window_state(weekly, weekly_key)
    exhausted_ts = [ts for ex, ts in ((short_ex, short_ts), (weekly_ex, weekly_ts)) if ex and ts is not None]
    if exhausted_ts:
        return max(exhausted_ts)
    if short_ts is not None:
        return short_ts
    return weekly_ts


def _format_krs_hhmm(ts: float) -> str:
    from datetime import datetime, timedelta, timezone

    krs = timezone(timedelta(hours=7))
    return datetime.fromtimestamp(float(ts), tz=krs).strftime("%H:%M")


def parse_antigravity_quota_cooldown(
    text: object,
    *,
    now: float | None = None,
    model: str | None = None,
) -> tuple[bool, float | None, int | None]:
    """Detect Antigravity 5h/quota-reached errors and parse reset delay + 90s buffer."""
    raw = str(text or "").strip()
    if not raw or not _ANTIGRAVITY_QUOTA_ERR_RE.search(raw):
        return False, None, None
    now_ts = time.time() if now is None else float(now)
    reset_seconds = 0
    match = _ANTIGRAVITY_RESETS_IN_RE.search(raw)
    if match:
        tail = match.group(1)
        for amount_s, unit in _ANTIGRAVITY_DURATION_PART_RE.findall(tail):
            amount = int(amount_s)
            u = unit[0].lower()
            if u == "d":
                reset_seconds += amount * 86400
            elif u == "h":
                reset_seconds += amount * 3600
            elif u == "m":
                reset_seconds += amount * 60
            elif u == "s":
                reset_seconds += amount
    if reset_seconds > 0:
        until_ts = now_ts + reset_seconds + ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS
        return True, until_ts, reset_seconds

    iso_match = _ANTIGRAVITY_RESETS_AT_ISO_RE.search(raw)
    if iso_match:
        iso_ts = _parse_iso_timestamp(iso_match.group(1))
        if iso_ts is not None and iso_ts > now_ts:
            reset_seconds = max(1, int(math.ceil(iso_ts - now_ts)))
            until_ts = iso_ts + ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS
            return True, until_ts, reset_seconds

    cache_reset_ts = antigravity_bucket_reset_ts(model, now=now_ts)
    if cache_reset_ts is not None and cache_reset_ts > now_ts:
        reset_seconds = max(1, int(math.ceil(cache_reset_ts - now_ts)))
        until_ts = cache_reset_ts + ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS
        return True, until_ts, reset_seconds

    reset_seconds = ANTIGRAVITY_COOLDOWN_FALLBACK_SECONDS
    until_ts = now_ts + reset_seconds + ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS
    return True, until_ts, reset_seconds


def antigravity_cooldown_message(until_ts: float, *, account_id: str | None = None) -> str:
    who = f"Antigravity [{account_id}]" if account_id else "Antigravity"
    return (
        f"⛔ {who} 5h лимит исчерпан — антибан-стоп до "
        f"{_format_krs_hhmm(until_ts)} КРС (переключите на gpt-6.2-sol)"
    )


def antigravity_cooldown_kv_key(account_id: str | None = None) -> str:
    """Personal cooldown key, or a per-account key that never shares the personal one."""
    if account_id is None:
        return ANTIGRAVITY_COOLDOWN_KV_KEY
    from app.provider_accounts import account_latch_key

    return f"{ANTIGRAVITY_COOLDOWN_KV_KEY}:{account_latch_key(account_id)}"


def get_antigravity_cooldown(*, now: float | None = None, account_id: str | None = None) -> dict | None:
    """Return active Antigravity cooldown info or None when expired/absent.

    `account_id` reads only that isolated account's cooldown; the personal cooldown
    (no `account_id`) never blocks an isolated account and vice versa.
    """
    try:
        from app import db
        raw = db.kv_get(antigravity_cooldown_kv_key(account_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    until_raw = payload.get("until")
    try:
        until_ts = float(until_raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(until_ts):
        return None
    now_ts = time.time() if now is None else float(now)
    if now_ts >= until_ts:
        return None
    remaining = max(1, int(math.ceil(until_ts - now_ts)))
    return {
        "active": True,
        "until": until_ts,
        "until_krs": _format_krs_hhmm(until_ts),
        "remaining_seconds": remaining,
        "reason": str(payload.get("reason") or ""),
        "tripped_at": payload.get("tripped_at"),
        "message": antigravity_cooldown_message(until_ts, account_id=account_id),
    }


def trip_antigravity_cooldown(
    raw_message: object,
    *,
    until_ts: float | None = None,
    now: float | None = None,
    model: str | None = None,
    account_id: str | None = None,
) -> dict:
    """Persist Antigravity 5h cooldown breaker to SQLite KV without touching Google again.

    With `account_id` the breaker is that account's only; the personal quota cache is
    never consulted for its reset time (`model` is ignored).
    """
    now_ts = time.time() if now is None else float(now)
    kv_key = antigravity_cooldown_kv_key(account_id)
    if account_id is not None:
        model = None
    parsed_until = until_ts
    if parsed_until is None:
        _, parsed_until, _ = parse_antigravity_quota_cooldown(raw_message, now=now_ts, model=model)
    if parsed_until is None or parsed_until <= now_ts:
        parsed_until = (
            now_ts
            + ANTIGRAVITY_COOLDOWN_FALLBACK_SECONDS
            + ANTIGRAVITY_COOLDOWN_BUFFER_SECONDS
        )
    existing = get_antigravity_cooldown(now=now_ts, account_id=account_id)
    if existing and float(existing["until"]) > parsed_until:
        parsed_until = float(existing["until"])
    record = {
        "until": parsed_until,
        "tripped_at": now_ts,
        "reason": str(raw_message or "Individual quota reached")[:300],
    }
    try:
        from app import db
        db.kv_set(kv_key, json.dumps(record, ensure_ascii=False))
    except Exception as exc:
        logger.debug("Antigravity cooldown kv_set skipped: %s", exc)
    return {
        "active": True,
        "until": parsed_until,
        "until_krs": _format_krs_hhmm(parsed_until),
        "remaining_seconds": max(1, int(math.ceil(parsed_until - now_ts))),
        "reason": record["reason"],
        "tripped_at": now_ts,
        "message": antigravity_cooldown_message(parsed_until, account_id=account_id),
    }


def clear_antigravity_cooldown(*, account_id: str | None = None) -> None:
    try:
        from app import db
        db.kv_set(antigravity_cooldown_kv_key(account_id), "")
    except Exception as exc:
        logger.debug("Antigravity cooldown clear skipped: %s", exc)

