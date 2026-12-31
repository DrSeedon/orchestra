"""Passive Antigravity observations and session adapter for app-owned ACP."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import tempfile
import time
import uuid
from contextlib import aclosing, asynccontextmanager, closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from app.acp_mux_client import (
    MAX_TEXT_BLOCK, AcpMuxClient, MuxConnectionLost, MuxRefused, MuxTurnEnd, MuxUpdate, external_acp_mux_enabled,
)
from app.antigravity_acp import (
    EXECUTION_UPDATES, REQUEST_TOO_LARGE, TERMINAL_TOOL_STATUSES, AcpMcpNotReady, AcpRelayOAuthError, AcpShutdown, acp_stop_reason, is_acp_error_banner,
    _sid_hash, is_compact_recovery_session, native_session_params, orchestra_mcp_revision, request_prompt,
)
from app.antigravity_auth import (
    TOKEN_RELATIVE_PATH,
    atomic_private_write,
    prepare_acp_token_store,
    private_directory,
)
from app.events import AgentEvent, InjectedMessage
from app.mcp_proof import ACP_MCP_TOKEN_ENV
from app.models import (
    ANTIGRAVITY_CATALOG_PRICES, ANTIGRAVITY_NEON_TOKEN_PRICES, HUB_NEON_XHIGH,
    ANTIGRAVITY_NEON_RAW_MODELS as ANTIGRAVITY_NEON_RAW_MODELS,
    validate_model_effort,
)
from app.usage_contract import (
    AggregateUsage, KnownContext, TurnUsage, UnknownContext, current_context,
)

logger = logging.getLogger(__name__)

#: Backoff (seconds) before the single pre-submission retry when cold ACP setup
#: hits `ACP setup request timed out` (strictly `submission=none`; never quota/429).
_SETUP_TIMEOUT_RETRY_DELAY_S = 1.5

MAX_MCP_STARTUP_ATTEMPTS = 4
MCP_STARTUP_BUDGET_S = 60.0
MCP_STARTUP_BACKOFF = (1.0, 3.0, 6.0)

# Distinct from every ordinary MCP digest, including an empty server list.
_COMPACT_ACK_CONFIG = b"compact-ack"


def _is_pre_submit_setup_timeout(exc: BaseException) -> bool:
    """Match ONLY a pre-submission ACP setup timeout (never RPC/quota/429/cancel errors)."""
    from app.antigravity_acp import AcpCancelledAfterDeadline, AcpRPCRejected, AcpSessionError

    return (
        isinstance(exc, AcpSessionError)
        and not isinstance(exc, (AcpRPCRejected, AcpCancelledAfterDeadline))
        and "ACP setup request timed out" in str(exc)
    )
ROOT = Path(__file__).resolve().parents[1]
ANTIGRAVITY_BIN = os.environ.get("ANTIGRAVITY_BIN", "agy")
ANTIGRAVITY_AUTH_HOME = Path(os.environ.get("ANTIGRAVITY_AUTH_HOME", str(ROOT / "data/antigravity-auth-home")))
ANTIGRAVITY_HOME_ROOT = ROOT / "data/antigravity-homes"
ANTIGRAVITY_CLEAN_SHELL = os.environ.get(
    "ANTIGRAVITY_CLEAN_SHELL", str(Path.home() / ".local/bin/agy-clean-shell")
)
ANTIGRAVITY_BASH_ENV = os.environ.get(
    "ANTIGRAVITY_BASH_ENV", str(Path.home() / ".local/share/orchestra/agy-bash-clean-env.sh")
)
_OPERATOR_AUTO_COMPACT_ENV = "ORCHESTRA_AGY_AUTO_COMPACT_OVERRIDE"
_VENDOR_AUTO_COMPACT_ENV = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_CLEAN_SHELL_SNIPPET = (
    "unset HTTP_PROXY HTTPS_PROXY ALL_PROXY GRPC_PROXY "
    "http_proxy https_proxy all_proxy grpc_proxy NO_PROXY no_proxy NO_GRPC_PROXY no_grpc_proxy "
    "ANTIGRAVITY_PROXY_URL ORCHESTRA_RESIDENTIAL_PROXY_URL BASH_ENV\n"
)
QUOTA_KEYS = ("gemini-weekly", "gemini-argon-wtu-weekly", "3p-weekly")
FIVE_HOUR_QUOTA_KEYS = ("gemini-5h", "3p-5h")
QUOTA_BUCKETS = (
    ("antigravity_gemini", "Gemini", "gemini-weekly", "gemini-5h"),
    ("antigravity_argon", "Argon", "gemini-argon-wtu-weekly", "gemini-argon-wtu-5h"),
    ("antigravity_3p", "Claude/3P", "3p-weekly", "3p-5h"),
)
QUOTA_CACHE_TTL = 900.0
QUOTA_FORCE_COOLDOWN = 60.0
ANTIGRAVITY_CACHE_TTL_SEC = 3300.0

# Official Google AI Studio / Vertex AI API-equivalent rates per 1M tokens
# (Nov 2026 promo through Nov 30, 2026: Carbon/Argon $2/$10, cached 95% off = $0.10;
# Hydrogen $1.50/$7.50, cached $0.075). Note: agy usage.output_tokens already includes
# thinking_tokens, and usage.input_tokens excludes cache_read_tokens.
ANTIGRAVITY_TOKEN_PRICES: dict[str, dict[str, float]] = {
    **ANTIGRAVITY_CATALOG_PRICES,
    HUB_NEON_XHIGH: ANTIGRAVITY_NEON_TOKEN_PRICES,
    "gemini-4-carbon-high": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-carbon-medium": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-carbon-low": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-pro-orchestrator": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-pro-orchestrator-g1-pro": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-argon-high": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-argon-medium": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-argon-low": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-pro-orchestrator-argon": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "gemini-4-hydrogen-xhigh": {"input": 1.5, "cached": 0.075, "output": 7.5},
    "gemini-4-hydrogen-high": {"input": 1.5, "cached": 0.075, "output": 7.5},
    "gemini-4-hydrogen-medium": {"input": 1.5, "cached": 0.075, "output": 7.5},
    "gemini-4-hydrogen-low": {"input": 1.5, "cached": 0.075, "output": 7.5},
    "gemini-3.8-flash-high": {"input": 0.30, "cached": 0.03, "output": 2.50},
    "gemini-3.8-flash-medium": {"input": 0.30, "cached": 0.03, "output": 2.50},
    "gemini-3.8-flash-low": {"input": 0.30, "cached": 0.03, "output": 2.50},
    "claude-opus-5-5-high": {"input": 4.0, "cached": 0.20, "output": 20.0},
    "claude-opus-5-5-medium": {"input": 4.0, "cached": 0.20, "output": 20.0},
    "claude-opus-5-5-low": {"input": 4.0, "cached": 0.20, "output": 20.0},
    "claude-sonnet-5-5-high": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "claude-sonnet-5-5-medium": {"input": 2.0, "cached": 0.10, "output": 10.0},
    "claude-sonnet-5-5-low": {"input": 2.0, "cached": 0.10, "output": 10.0},
}


def _estimated_reasoning_tokens(thinking_chars: int) -> int:
    return max(1, thinking_chars // 4) if thinking_chars > 0 else 0


def _acp_reasoning_tokens(usage: dict) -> int | None:
    value = _cumulative_value(usage.get("thinking_tokens"))
    return value if value is not None else _cumulative_value(usage.get("reasoning_tokens"))


_ACP_PRIMARY_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens")


def _acp_counter_delta(values: dict, baseline: dict | None) -> tuple[dict, dict]:
    """Only primary token counters can reset the whole accounting epoch."""
    previous = baseline or {}
    reset = any(key in values and values[key] < previous.get(key, 0)
                for key in _ACP_PRIMARY_COUNTERS)
    if reset:
        previous = {}
    deltas = {
        key: value - previous[key] if key in previous and value >= previous[key] else value
        for key, value in values.items() if reset or key in previous
    }
    # Only adjacent samples are attributable. An absent field has to rebase
    # independently, including when a terminal reports no counters at all.
    return deltas, dict(values)


def _acp_usage_snapshot(result: dict, streamed: dict | None) -> dict | None:
    terminal = result.get("usage")
    if not isinstance(terminal, dict):
        return streamed
    snapshot = {**(streamed or {}), **terminal}
    thinking = _acp_reasoning_tokens(terminal)
    if thinking is not None:
        snapshot["thinking_tokens"] = thinking
    return snapshot


def _cache_warm(last_turn_at: float | None, started: float) -> bool:
    return last_turn_at is not None and 0 <= started - last_turn_at < ANTIGRAVITY_CACHE_TTL_SEC


def _observe_usage_step(steps: list[int], used) -> None:
    tokens = _cumulative_value(used)
    if tokens and (not steps or steps[-1] != tokens):
        steps.append(tokens)


def _context_reset(sid, previous, steps, limit):
    if not sid:
        return None
    for used in steps:
        if (previous and previous >= 120_000 and 0 < used <= 0.65 * previous
                and previous - used >= 50_000):
            return {
                "detected": True, "kind": "hidden_autocompact", "session_id": sid,
                "prev_tokens": previous, "new_tokens": used,
                "prev_pct": round(100 * previous / limit, 1) if limit else None,
                "new_pct": round(100 * used / limit, 1) if limit else None,
            }
        previous = used
    return None


def estimate_antigravity_turn_usage(
    raw_model: str,
    *,
    context_tokens: int | None,
    tool_calls: int = 0,
    output_chars: int = 0,
    thinking_chars: int = 0,
    last_turn_at: float | None = None,
    now: float | None = None,
    quota_delta_pct: float | None = None,
    quota_delta_5h_pct: float | None = None,
    quota_delta_shared: bool | None = None,
    usage_steps: list[int] | None = None,
) -> dict | None:
    """Estimate API-equivalent tokens and USD when ACP omits per-turn token counters."""
    try:
        ctx = int(context_tokens or 0)
    except (TypeError, ValueError):
        ctx = 0
    steps = []
    for used in usage_steps or ():
        _observe_usage_step(steps, used)
    if steps:
        ctx = steps[-1]
    total_out_chars = max(0, int(output_chars or 0)) + max(0, int(thinking_chars or 0))
    if ctx <= 0 and total_out_chars <= 0:
        return None
    now_ts = time.time() if now is None else float(now)
    warm = _cache_warm(last_turn_at, now_ts)
    ctx_safe = max(0, ctx)
    # Prefer observed calls. Only extrapolate the last size for missing tool steps.
    api_calls = max(1, len(steps), int(tool_calls or 0) + 1)
    prompt_total = sum(steps) + ctx_safe * (api_calls - len(steps))
    # Even on a cold turn, tool-loop calls after the first reuse the prefix.
    input_tokens = 0 if warm else (steps[0] if steps else ctx_safe)
    cache_read_tokens = prompt_total - input_tokens
    output_tokens = max(1, total_out_chars // 4) if total_out_chars > 0 else 0
    cost_usd = _antigravity_cost(
        raw_model.removeprefix("antigravity/"),
        input_tokens,
        cache_read_tokens,
        output_tokens,
        fallback_prices={"input": 2.00, "cached": 0.50, "output": 12.00},
    )
    normalized = AggregateUsage.normalized(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_create_tokens=0,
        model_calls=api_calls,
        accuracy="estimated",
    ).derived()
    if quota_delta_pct is not None and math.isfinite(float(quota_delta_pct)):
        normalized["quota_delta_pct"] = round(float(quota_delta_pct), 4)
    if quota_delta_5h_pct is not None and math.isfinite(float(quota_delta_5h_pct)):
        normalized["quota_delta_5h_pct"] = round(float(quota_delta_5h_pct), 4)
    normalized["quota_delta_shared"] = quota_delta_shared
    normalized["warm_cache"] = bool(warm)
    normalized["context_tokens"] = ctx
    normalized["api_calls"] = api_calls
    normalized["cost_usd"] = cost_usd
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": _estimated_reasoning_tokens(max(0, int(thinking_chars or 0))),
        "cache_read_tokens": cache_read_tokens,
        "cache_create_tokens": 0,
        "prompt_total": prompt_total,
        "context_tokens": ctx,
        "api_calls": api_calls,
        "warm": bool(warm),
        "cost_usd": cost_usd,
        "quota_delta_pct": normalized.get("quota_delta_pct"),
        "quota_delta_5h_pct": normalized.get("quota_delta_5h_pct"),
        "quota_delta_shared": quota_delta_shared,
        "usage_steps": steps,
        "normalized": normalized,
        "accuracy": "estimated",
    }


def _quota_pool(model):
    if model:
        from app.quota_gate import quota_bucket_for_model
        try:
            return quota_bucket_for_model("antigravity/" + model.removeprefix("antigravity/"))
        except ValueError:
            pass
    return None


def _current_quota_snapshot(model, *, standalone=False):
    """Copy scalar observations so in-place updates cannot change the baseline."""
    return _pool_snapshot(_quota_pool(model), standalone=standalone)


def _pool_snapshot(pool, *, standalone):
    keys = next((row[2:] for row in QUOTA_BUCKETS if row[0] == pool), None)
    if not keys:
        return None, None
    if standalone:
        cache = standalone_quota_cache
    else:
        from app.routes.system import _antigravity_usage_cache as cache

    def window(section, key):
        data = cache.get(section)
        entry = data.get(key) if isinstance(data, dict) else None
        if not isinstance(entry, dict):
            return None
        fraction = _cumulative_value(entry.get("remaining_fraction"), integer=False)
        if fraction is not None and fraction <= 1:
            used = round(100 * (1 - fraction), 4)
        else:
            used = _cumulative_value(entry.get("utilization"), integer=False)
        if used is None or used > 100:
            return None
        fetched = entry.get("fetched_at", cache.get("ts", cache.get("fetched_at")))
        return used, entry.get("reset_time"), _cumulative_value(fetched, integer=False)

    return window("data", keys[0]), window("five_hour", keys[1])


def _current_seven_day_utilization(model: str) -> float | None:
    weekly, _ = _current_quota_snapshot(model)
    return weekly[0] if weekly else None


def _quota_delta(before, after):
    if not before or not after or before == after or before[1] != after[1] or after[0] < before[0]:
        return None
    if before[2] is not None and after[2] is not None and after[2] < before[2]:
        return None
    return round(after[0] - before[0], 4)


class _QuotaTurn:
    """Track overlap on the event loop, including peers that finish first."""

    _active: dict[str, set[_QuotaTurn]] = {}

    def __init__(self, model, *, standalone=False):
        self.standalone = standalone
        self.pool = _quota_pool(model)
        self.before = _pool_snapshot(self.pool, standalone=standalone)
        self.shared = False
        if self.pool:
            peers = self._active.setdefault(self.pool, set())
            if peers:
                self.shared = True
                for peer in peers:
                    peer.shared = True
            peers.add(self)

    def close(self):
        if self.pool:
            self._active[self.pool].discard(self)

    def deltas(self):
        weekly, short = _pool_snapshot(self.pool, standalone=self.standalone)
        delta = _quota_delta(self.before[0], weekly)
        delta_5h = _quota_delta(self.before[1], short)
        return {
            "quota_delta_pct": delta, "quota_delta_5h_pct": delta_5h,
            "quota_delta_shared": self.shared if delta is not None or delta_5h is not None else None,
        }


def _mux_turn_accounting(steps):
    """Fold native step deltas once, including steers and reattached terminals."""
    if len(steps) == 1:
        return steps[0]
    result = {"accuracy": "reported", "context_tokens": steps[-1].get("context_tokens")}
    result["warm_cache"] = steps[0].get("warm_cache")
    result["context_reset"] = next((s["context_reset"] for s in steps if s.get("context_reset")), None)
    result["usage_steps"] = []
    for step in steps:
        for used in step.get("usage_steps", ()):
            _observe_usage_step(result["usage_steps"], used)
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens", "api_calls"):
        result[key] = sum(s.get(key) or 0 for s in steps)
    result["output_complete"] = all("output_tokens" in step for step in steps)
    for key in ("turn_duration_ms", "cost_usd", "quota_delta_pct", "quota_delta_5h_pct"):
        values = [s.get(key) for s in steps]
        result[key] = round(sum(values), 8) if None not in values else None
    result["quota_delta_shared"] = (
        any(s.get("quota_delta_shared") for s in steps)
        if result["quota_delta_pct"] is not None or result["quota_delta_5h_pct"] is not None else None
    )
    if any(s.get("accuracy") == "unknown" for s in steps):
        result["accuracy"] = "unknown"
    elif any(s.get("accuracy") == "estimated" for s in steps):
        result["accuracy"] = "estimated"
    return result


def _antigravity_cost(
    raw_model: str,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    *,
    fallback_prices: dict[str, float] | None = None,
) -> float | None:
    prices = ANTIGRAVITY_TOKEN_PRICES.get(raw_model, fallback_prices)
    if prices is None:
        return None
    fresh_in = max(0, input_tokens)
    cached_in = max(0, cache_read_tokens)
    out = max(0, output_tokens)
    return round(
        (fresh_in * prices["input"] + cached_in * prices["cached"] + out * prices["output"])
        / 1_000_000,
        6,
    )


def _protobuf_fields(data: bytes) -> dict[int, int | bytes]:
    """Decode the small metadata envelope without a generated protobuf dependency."""
    offset = 0

    def varint() -> int:
        nonlocal offset
        value = 0
        for shift in range(0, 70, 7):
            if offset >= len(data):
                break
            byte = data[offset]
            offset += 1
            if shift == 63 and byte > 1:
                break
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("invalid metadata varint")

    fields = {}
    while offset < len(data):
        tag = varint()
        field, wire = tag >> 3, tag & 7
        if not 0 < field < 2**29:
            raise ValueError("invalid metadata field")
        if wire == 0:
            fields[field] = varint()
        elif wire in {1, 2, 5}:
            length = varint() if wire == 2 else (8 if wire == 1 else 4)
            end = offset + length
            if end > len(data):
                raise ValueError("truncated metadata field")
            if wire == 2:
                fields[field] = data[offset:end]
            offset = end
        else:
            raise ValueError("unsupported metadata wire type")
    return fields


def _conversation_context(home: Path, conversation_id: str | None,
                          context_limit: int) -> KnownContext | UnknownContext:
    unknown = UnknownContext(
        context_limit, "Antigravity did not report current-context semantics")
    if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", conversation_id):
        return unknown
    database = home / ".gemini/antigravity-acp/conversations" / f"{conversation_id}.db"
    if not database.is_file():
        database = home / ".gemini/antigravity-cli/conversations" / f"{conversation_id}.db"
    try:
        # mode=ro never creates a missing conversation; keep lock waits bounded.
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=0.1)) as connection:
            row = connection.execute(
                "SELECT CASE WHEN length(data) <= 1048576 THEN data END "
                "FROM gen_metadata ORDER BY idx DESC LIMIT 1"
            ).fetchone()
        if not row or not isinstance(row[0], bytes):
            return unknown
        payload = row[0]
        for field in (1, 9, 10):
            payload = _protobuf_fields(payload)[field]
            if not isinstance(payload, bytes):
                return unknown
        context = _protobuf_fields(payload)
        used, maximum = context.get(1), context.get(4)
        if not isinstance(used, int) or not isinstance(maximum, int):
            return unknown
        return current_context(used, maximum)
    except (OSError, sqlite3.Error, KeyError, ValueError):
        return unknown


def _cumulative_value(value: object, *, integer=True) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0 or (integer and int(value) != value):
            return None
    except OverflowError:
        return None
    return int(value) if integer else value


_LOCAL_NO_PROXY = ("localhost", "127.0.0.1", "::1")


def _merge_no_proxy(existing: str) -> str:
    from app.provider_safety import sanitize_no_proxy

    return sanitize_no_proxy(existing)


def _is_account_disabled_payload(value: object) -> bool:
    from app.provider_safety import is_account_ban_payload

    return is_account_ban_payload(value) is not None


def _trip_antigravity_circuit_breaker(reason: str, *, account_id: str | None = None) -> None:
    """Personal latch, or ONLY the isolated account's latch when `account_id` is set."""
    from app.provider_safety import trip_provider_circuit_breaker

    trip_provider_circuit_breaker("antigravity", reason, account_id=account_id)


_RELAY_PLACEHOLDER_SIGN_IN = (
    json.dumps({
        "token": {
            "access_token": "hub-relay",
            "token_type": "Bearer",
            "refresh_token": "hub-relay",
            "expiry": "2099-01-01T00:00:00Z",
        },
        "auth_method": "consumer",
    })
    + "\n"
)


def _ensure_relay_profile(home: Path) -> None:
    """Prepare an isolated relay Antigravity home without touching personal OAuth auth home."""
    resolved = Path(home).resolve()
    if resolved == Path(ANTIGRAVITY_AUTH_HOME).resolve():
        raise ValueError("ACP relay profile must not use ANTIGRAVITY_AUTH_HOME")
    for rel in (
        "",
        ".gemini",
        ".gemini/antigravity-acp",
        ".gemini/config",
        ".config",
        ".cache",
        ".local/share",
    ):
        private_directory(resolved / rel if rel else resolved)
    settings_path = resolved / ".gemini/antigravity-acp/settings.json"
    try:
        settings = json.loads(settings_path.read_text()) if settings_path.is_file() else {}
    except (OSError, ValueError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    settings["useG1Credits"] = False
    settings.setdefault("auth", {"type": "oauth-personal"})
    atomic_private_write(settings_path, (json.dumps(settings, indent=2) + "\n").encode("utf-8"))

    config_path = resolved / ".gemini/config/config.json"
    try:
        config = json.loads(config_path.read_text()) if config_path.is_file() else {}
    except (OSError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    user_settings = config.get("userSettings")
    if not isinstance(user_settings, dict):
        user_settings = {}
    user_settings["useAiCredits"] = False
    config["userSettings"] = user_settings
    atomic_private_write(config_path, (json.dumps(config, indent=2) + "\n").encode("utf-8"))

    token_path = resolved / ".gemini/antigravity-acp/antigravity-oauth-token"
    atomic_private_write(token_path, _RELAY_PLACEHOLDER_SIGN_IN.encode("utf-8"))
    if not Path(ANTIGRAVITY_BASH_ENV).is_file():
        atomic_private_write(
            resolved / ".gemini/orchestra-clean-bash-env.sh",
            _CLEAN_SHELL_SNIPPET.encode("utf-8"),
        )


def relay_cli_environment(home: Path, relay_spec: dict) -> dict:
    """Build an isolated subprocess env for Hub relay Antigravity ACP.

    Never inherits the local residential OAuth proxy or local personal auth home.
    """
    from app.hub_relay import relay_cli_env

    home = Path(home)
    env = relay_cli_env("antigravity", relay_spec)
    bash_env_path = (
        ANTIGRAVITY_BASH_ENV
        if Path(ANTIGRAVITY_BASH_ENV).is_file()
        else str(home / ".gemini/orchestra-clean-bash-env.sh")
    )
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "BROWSER": "/usr/bin/true",
        "GEMINI_HOME": str(home / ".gemini"),
        "AGY_ACP_FORCE_FILE_STORAGE": "1",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        "BASH_ENV": bash_env_path,
    })
    if os.environ.get("ORCHESTRA_DISABLED_PROVIDERS_FILE"):
        env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] = os.environ["ORCHESTRA_DISABLED_PROVIDERS_FILE"]
    if Path(ANTIGRAVITY_CLEAN_SHELL).is_file() and os.access(ANTIGRAVITY_CLEAN_SHELL, os.X_OK):
        env["SHELL"] = ANTIGRAVITY_CLEAN_SHELL
    return env


def _ensure_clean_bash_env(home: Path) -> str:
    if Path(ANTIGRAVITY_BASH_ENV).is_file():
        return ANTIGRAVITY_BASH_ENV
    fallback = home / ".gemini/orchestra-clean-bash-env.sh"
    if fallback.is_symlink():
        raise ValueError("Antigravity clean Bash environment cannot be a symlink")
    atomic_private_write(fallback, _CLEAN_SHELL_SNIPPET.encode("utf-8"))
    return str(fallback)


def cli_environment(home: Path) -> dict:
    """Build the local personal ACP environment with the existing OAuth route."""
    from app.provider_safety import build_provider_env

    home = Path(home)
    env = build_provider_env("antigravity")
    env.pop(_OPERATOR_AUTO_COMPACT_ENV, None)
    env.pop(_VENDOR_AUTO_COMPACT_ENV, None)
    override = os.environ.get(_OPERATOR_AUTO_COMPACT_ENV, "")
    if re.fullmatch(r"[1-9][0-9]{1,2}K", override) and 80 <= int(override[:-1]) <= 750:
        env[_VENDOR_AUTO_COMPACT_ENV] = override

    bash_env_path = _ensure_clean_bash_env(home)
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        # A stale cached login must never open a browser or inherit another helper.
        # No auth URL is printed; rejected/expired login remains a terminal RPC.
        "BROWSER": "/usr/bin/true",
        "GEMINI_HOME": str(home / ".gemini"),
        "AGY_ACP_FORCE_FILE_STORAGE": "1",
        "BASH_ENV": bash_env_path,
    })
    if os.environ.get("ORCHESTRA_DISABLED_PROVIDERS_FILE"):
        env["ORCHESTRA_DISABLED_PROVIDERS_FILE"] = os.environ["ORCHESTRA_DISABLED_PROVIDERS_FILE"]
    if Path(ANTIGRAVITY_CLEAN_SHELL).is_file() and os.access(ANTIGRAVITY_CLEAN_SHELL, os.X_OK):
        env["SHELL"] = ANTIGRAVITY_CLEAN_SHELL
    return env


def account_cli_environment(account, *, base_env=None) -> dict:
    """Isolated env for an account's own `agy acp` process (see provider_safety).

    Worker bash tools get the operator clean-shell/BASH_ENV hooks when installed
    (the spawner re-pins them anyway); otherwise an account-local snippet that also
    strips the account proxy variable. Nothing is inherited from `cli_environment`.
    """
    from app.provider_safety import build_isolated_antigravity_env

    home = Path(account.auth_home).resolve()
    bash_env_path = _ensure_clean_bash_env(home)
    shell = (
        ANTIGRAVITY_CLEAN_SHELL
        if Path(ANTIGRAVITY_CLEAN_SHELL).is_file() and os.access(ANTIGRAVITY_CLEAN_SHELL, os.X_OK)
        else ""
    )
    return build_isolated_antigravity_env(
        account, base_env=base_env, runtime_env={"BASH_ENV": bash_env_path, "SHELL": shell},
    )


def _normalize_quota_windows(raw: object, keys: tuple[str, ...], window: str) -> dict:
    result = dict.fromkeys(keys)
    if not isinstance(raw, dict) or raw.get("status") != "SUCCESS":
        return result
    command = raw.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return result
    seen = set()
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        for bucket in buckets if isinstance(buckets, list) else []:
            if not isinstance(bucket, dict):
                continue
            key = bucket.get("id")
            if not isinstance(key, str) or key not in result:
                continue
            if key in seen:
                result[key] = None
                continue
            seen.add(key)
            fraction = bucket.get("remaining_fraction")
            reset = bucket.get("reset_time")
            if (isinstance(fraction, bool) or not isinstance(fraction, (int, float))
                    or not math.isfinite(fraction) or not 0 <= fraction <= 1
                    or bucket.get("window") != window):
                continue
            if reset is not None:
                try:
                    if not isinstance(reset, str) or datetime.fromisoformat(
                        reset.replace("Z", "+00:00")
                    ).tzinfo is None:
                        continue
                except ValueError:
                    continue
            result[key] = {"remaining_fraction": fraction, "reset_time": reset}
    return result


def normalize_antigravity_quota(raw: object) -> dict:
    return _normalize_quota_windows(raw, QUOTA_KEYS, "weekly")


def normalize_antigravity_five_hour_quota(raw: object) -> dict:
    argon_key = QUOTA_BUCKETS[1][3]
    windows = _normalize_quota_windows(raw, (*FIVE_HOUR_QUOTA_KEYS, argon_key), "5h")
    if windows[argon_key] is None:
        del windows[argon_key]
    return windows


def _isolated_agy_window_entry(bucket: object, default_minutes: int) -> dict | None:
    if not isinstance(bucket, dict):
        return None
    fraction = bucket.get("remaining_fraction")
    if (
        isinstance(fraction, bool)
        or not isinstance(fraction, (int, float))
        or not math.isfinite(fraction)
        or not 0 <= fraction <= 1
    ):
        return None
    reset = bucket.get("reset_time")
    if reset is not None:
        if not isinstance(reset, str):
            return None
        try:
            if datetime.fromisoformat(reset.replace("Z", "+00:00")).tzinfo is None:
                return None
        except ValueError:
            return None
    used = max(0.0, min(100.0, (1.0 - float(fraction)) * 100.0))
    utilization = round(used, 2)
    return {
        "utilization": int(utilization) if float(utilization).is_integer() else utilization,
        "window_minutes": default_minutes,
        "resets_at": reset,
        "remaining_fraction": float(fraction),
    }


def _isolated_agy_window_minutes(window_raw: object) -> tuple[str | None, int | None]:
    label = str(window_raw or "").strip().lower()
    if label in {"5h", "short", "5_hour", "five_hour"}:
        return "five_hour", 300
    if label in {"weekly", "7d", "7_day", "seven_day"}:
        return "seven_day", 10080
    if label in {"daily", "24h", "1d"}:
        return "five_hour", 1440
    return None, None


def normalize_isolated_antigravity_quota(raw: object) -> dict | None:
    """Normalize an isolated Antigravity `/quota` JSON payload into dashboard windows.

    Supports full Gemini/3P payloads (`gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`)
    as well as partial or Hydrogen-only tier responses (e.g. a single `gemini-4-hydrogen`
    bucket or a single `5h`/`7d`/`24h` window). Returns None when no valid windows exist.
    """
    if not isinstance(raw, dict) or raw.get("status") != "SUCCESS":
        return None
    weekly = normalize_antigravity_quota(raw)
    short = normalize_antigravity_five_hour_quota(raw)

    five_hour = _isolated_agy_window_entry(short.get("gemini-5h"), 300)
    seven_day = _isolated_agy_window_entry(weekly.get("gemini-weekly"), 10080)
    tp_five_hour = _isolated_agy_window_entry(short.get("3p-5h"), 300)
    tp_seven_day = _isolated_agy_window_entry(weekly.get("3p-weekly"), 10080)

    # Fallback for Hydrogen-only / model-scoped / free-tier Antigravity accounts whose
    # `/quota` groups do not expose canonical `gemini-5h` / `gemini-weekly` IDs.
    command = raw.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if isinstance(groups, list) and (five_hour is None or seven_day is None):
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_hint = f"{group.get('id', '')} {group.get('label', '')}".lower()
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                bid = str(bucket.get("id") or "").lower()
                models_list = bucket.get("models")
                model_hint = " ".join(str(m).lower() for m in models_list) if isinstance(models_list, list) else ""
                combined_hint = f"{bid} {group_hint} {model_hint}"
                is_third_party = ("3p" in bid or "claude" in combined_hint or "anthropic" in combined_hint)
                is_gemini_like = (
                    not is_third_party
                    and any(tok in combined_hint for tok in ("gemini", "hydrogen", "helium", "neon", "flash", "pro"))
                )
                slot, minutes = _isolated_agy_window_minutes(bucket.get("window"))
                if slot is None or minutes is None:
                    if "weekly" in bid or "7d" in bid:
                        slot, minutes = "seven_day", 10080
                    elif "5h" in bid:
                        slot, minutes = "five_hour", 300
                    elif "daily" in bid or "24h" in bid:
                        slot, minutes = "five_hour", 1440
                    elif is_gemini_like:
                        # Single-bucket Hydrogen/tier responses without an explicit window tag.
                        slot, minutes = "five_hour", 300
                    else:
                        continue
                entry = _isolated_agy_window_entry(bucket, minutes)
                if entry is None:
                    continue
                if is_gemini_like:
                    if slot == "five_hour" and five_hour is None:
                        five_hour = entry
                    elif slot == "seven_day" and seven_day is None:
                        seven_day = entry
                elif is_third_party:
                    if slot == "five_hour" and tp_five_hour is None:
                        tp_five_hour = entry
                    elif slot == "seven_day" and tp_seven_day is None:
                        tp_seven_day = entry

    if not any((five_hour, seven_day, tp_five_hour, tp_seven_day)):
        return None
    out: dict[str, object] = {
        "five_hour": five_hour,
        "seven_day": seven_day,
    }
    if tp_five_hour is not None:
        out["third_party_five_hour"] = tp_five_hour
    if tp_seven_day is not None:
        out["third_party_seven_day"] = tp_seven_day
    return out


async def _run_isolated_antigravity_quota_probe(account, probe_home: Path) -> dict:
    from app.provider_accounts import ProviderAccountError, resolve_account_proxy_url
    from app.provider_safety import (
        EgressSafetyError,
        build_isolated_antigravity_env,
        verify_provider_egress,
    )

    source_home = Path(account.auth_home).expanduser().resolve()
    probe_home = probe_home.resolve()
    if probe_home.is_relative_to(source_home):
        raise RuntimeError("Isolated Antigravity quota requires a separate temporary profile")
    account_id = account.account_id
    try:
        proxy = resolve_account_proxy_url(account)
    except ProviderAccountError as exc:
        raise EgressSafetyError(f"account:{account_id}: {exc}") from exc
    if not proxy:
        raise EgressSafetyError(
            f"account:{account_id}: residential proxy is required but not configured"
        )
    from dataclasses import replace as dc_replace
    probe_account = dc_replace(account, auth_home=str(probe_home))
    env = build_isolated_antigravity_env(probe_account)
    env.update({
        "HOME": str(probe_home),
        "XDG_CONFIG_HOME": str(probe_home / ".config"),
        "XDG_CACHE_HOME": str(probe_home / ".cache"),
        "XDG_DATA_HOME": str(probe_home / ".local/share"),
        "GEMINI_HOME": str(probe_home / ".gemini"),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        "BROWSER": "/usr/bin/true",
        "AGY_ACP_FORCE_FILE_STORAGE": "1",
    })
    async with _quota_token_store(probe_home):
        await verify_provider_egress(
            "antigravity",
            account_id=account_id,
            env=env,
            proxy_url=proxy,
            require_residential_proxy=True,
        )
        raw = await _read_quota_report(probe_home, env, account_id=account_id)
        normalized = normalize_isolated_antigravity_quota(raw)
        if not normalized:
            raise ValueError("Isolated Antigravity quota report contains no recognized windows")
        return normalized


async def probe_isolated_antigravity_quota(account) -> dict | None:
    """Read-only quota probe for one isolated Antigravity account via a 0700 temp copy.

    Never reads personal Antigravity credentials, never mutates `account.auth_home`,
    never touches `.orchestra-acp.lock`, and routes strictly through `account.proxy_url`.
    """
    from app.provider_accounts import is_provider_account_disabled, resolve_isolated_auth_home
    from app.provider_safety import ProviderDisabledError

    if (
        account is None
        or account.provider != "antigravity"
        or not account.allow_dashboard
        or account.disabled
        or is_provider_account_disabled(account.account_id)
    ):
        raise ProviderDisabledError(
            f"Isolated Antigravity account is not configured or disabled"
        )
    home = resolve_isolated_auth_home(account.auth_home)
    if not home.is_dir() or not _has_cached_credentials(home):
        return None
    acp_token = home / ".gemini/antigravity-acp/antigravity-oauth-token"
    cli_token = home / TOKEN_RELATIVE_PATH
    if not acp_token.is_file() or not cli_token.exists():
        return None
    with tempfile.TemporaryDirectory(prefix="orch-agy-iso-quota-") as tmp_name:
        isolated_home = Path(tmp_name)
        _prepare_isolated_quota_home(home, isolated_home)
        return await _run_isolated_antigravity_quota_probe(account, isolated_home)


def supported_version(value: str) -> bool:
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", value)
    return bool(match and tuple(map(int, match.groups())) >= (1, 1, 12))


async def _cli(*args: str, home: Path):
    """Legacy probe entry point intentionally cannot launch account traffic."""
    raise RuntimeError("Antigravity probes are passive; use an explicit ACP turn")


def catalog_models(raw: dict) -> set[str]:
    if raw.get("status") != "SUCCESS":
        return set()
    command = raw.get("command", {})
    data = command.get("data", {}) if isinstance(command, dict) else {}
    rows = data.get("models", []) if isinstance(data, dict) else []
    return {row["id"] for row in rows if isinstance(row, dict)
            and isinstance(row.get("id"), str)} if isinstance(rows, list) else set()


standalone_quota_cache: dict = {"data": None, "ts": 0.0, "failed_at": 0.0}


def quota_providers(antigravity, antigravity_5h):
    providers = {}
    for provider_id, label, weekly_key, short_key in QUOTA_BUCKETS:
        windows = []
        for key, minutes, source in (
            (weekly_key, 10080, antigravity), (short_key, 300, antigravity_5h),
        ):
            bucket = (source or {}).get(key)
            fraction = bucket.get("remaining_fraction") if isinstance(bucket, dict) else None
            if (not isinstance(fraction, (int, float)) or isinstance(fraction, bool)
                    or not math.isfinite(fraction) or not 0 <= fraction <= 1):
                continue
            windows.append({"id": key, "label": "7d" if minutes == 10080 else "5h",
                "utilization": (1-fraction)*100, "window_minutes": minutes,
                "resets_at": bucket.get("reset_time")})
        if windows:
            providers[provider_id] = {"label": label, "windows": windows}
    return providers


def _finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def hydrate_antigravity_quota(cache=None) -> None:
    """Hydrate a passive quota cache from the latest persisted observation."""
    from app.db import latest_usage_snapshot
    from app.quota_gate import ANTIGRAVITY_IDLE_MAX_AGE

    if cache is None:
        cache = standalone_quota_cache
    now = time.time()
    try:
        saved = latest_usage_snapshot(tuple(group[0] for group in QUOTA_BUCKETS), since=now - ANTIGRAVITY_IDLE_MAX_AGE)
    except sqlite3.OperationalError:
        return
    if saved is None:
        return
    observed, providers = saved
    if not 0 <= now - observed < ANTIGRAVITY_IDLE_MAX_AGE or observed <= cache.get("ts", 0):
        return
    weekly, short = {}, {}
    for group, _, weekly_key, short_key in QUOTA_BUCKETS:
        provider = providers.get(group)
        if not isinstance(provider, dict):
            continue
        for window in provider.get("windows") or []:
            if not isinstance(window, dict):
                continue
            key = window.get("id")
            util = window.get("utilization")
            reset = window.get("resets_at")
            if key not in (weekly_key, short_key) or not _finite_number(util) or not 0 <= util <= 100:
                continue
            target = weekly if key == weekly_key else short
            target[key] = {"remaining_fraction": 1 - util / 100, "reset_time": reset}
    if weekly or short:
        cache.update(data=weekly, five_hour=short, ts=observed)


def publish_standalone_quota(weekly, short, observed, *, generation=None):
    from app.db import _conn, usage_save_snapshot
    from app.provider_safety import record_provider_quota_observation

    if observed <= standalone_quota_cache["ts"]:
        return
    providers = quota_providers(weekly, short)
    if not providers:
        return
    # The daemon has no SessionManager. Use durable session totals instead of
    # inserting a zero-cost point whenever a quota update arrives.
    with _conn() as db:
        cost, running = db.execute(
            "SELECT COALESCE(SUM(cost_usd), 0), COUNT(CASE WHEN status = 'running' THEN 1 END) "
            "FROM sessions WHERE status != 'archived'"
        ).fetchone()
    usage_save_snapshot(None, None, "", "", cost, running, providers=providers, observed_at=observed)
    standalone_quota_cache.update(data=weekly, five_hour=short, ts=observed, failed_at=0.0, generation=generation)
    record_provider_quota_observation("antigravity", observed)


def _publish_quota(
    quota: dict, observed: float, generation: str, five_hour: dict | None = None
) -> None:
    from app.routes.system import publish_antigravity_quota

    try:
        publish_antigravity_quota(quota, five_hour, observed, generation=generation)
    except (OSError, sqlite3.Error) as error:
        logger.warning("Could not persist ACP quota observation (%s)", type(error).__name__)


async def fetch_antigravity_usage() -> dict:
    """Return the last observation without refreshing it or its timestamp."""
    from app.routes import system
    return dict(system._antigravity_usage_cache.get("data") or dict.fromkeys(QUOTA_KEYS))


_ISOLATED_QUOTA_FILES = (
    ".gemini/oauth_creds.json",
    ".gemini/settings.json",
    ".gemini/antigravity-acp/oauth_creds.json",
    ".gemini/antigravity-acp/settings.json",
    ".gemini/antigravity-acp/installation_id",
    ".gemini/antigravity-cli/oauth_creds.json",
    ".gemini/antigravity-cli/settings.json",
    ".gemini/antigravity-cli/installation_id",
    ".gemini/config/config.json",
)


def _resolve_antigravity_bin(env: dict[str, str]) -> str:
    return (
        shutil.which(ANTIGRAVITY_BIN, path=env.get("PATH") or os.environ.get("PATH", ""))
        or shutil.which(ANTIGRAVITY_BIN, path=f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin")
        or ANTIGRAVITY_BIN
    )


def _require_quota_token_link(home: Path) -> Path:
    canonical = home / ".gemini/antigravity-acp/antigravity-oauth-token"
    if (
        not canonical.is_file()
        or canonical.resolve() != canonical
        or (home / TOKEN_RELATIVE_PATH).resolve() != canonical
    ):
        raise RuntimeError("Antigravity quota requires the shared CLI/ACP token store")
    return canonical


def _prepare_isolated_quota_home(home: Path, iso_home: Path) -> None:
    """Copy only auth/config files into a 0700 temp home without touching .orchestra-acp.lock."""
    src_token = _require_quota_token_link(home)
    os.chmod(iso_home, 0o700)
    for rel_dir in (
        ".gemini",
        ".gemini/antigravity-acp",
        ".gemini/antigravity-cli",
        ".gemini/config",
    ):
        d = iso_home / rel_dir
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    dst_token = iso_home / ".gemini/antigravity-acp/antigravity-oauth-token"
    shutil.copy2(src_token, dst_token)
    os.chmod(dst_token, 0o600)
    dst_link = iso_home / TOKEN_RELATIVE_PATH
    dst_link.parent.mkdir(parents=True, exist_ok=True)
    dst_link.symlink_to(os.path.relpath(dst_token, dst_link.parent))
    for rel_file in _ISOLATED_QUOTA_FILES:
        src = home / rel_file
        if src.is_file():
            if not src.resolve().is_relative_to(home):
                raise RuntimeError("Antigravity quota config path escapes its source profile")
            dst = iso_home / rel_file
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)


async def _finish_quota_cleanup(cleanup) -> None:
    """Keep the caller's profile lock held until cleanup finishes."""
    task = asyncio.create_task(cleanup)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _stop_quota_command(proc) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


async def _stop_starting_quota_command(launch) -> None:
    try:
        proc = await launch
    except OSError:
        return  # The cancelled launch never created a process.
    await _stop_quota_command(proc)


_QUOTA_COMMAND_TIMEOUT = 12


async def _run_quota_command(probe_home: Path, env: dict) -> tuple[bytes, int]:
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        _resolve_antigravity_bin(env), "--print", "/quota", "--output-format", "json",
        cwd=str(probe_home), env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    ))
    try:
        proc = await asyncio.shield(launch)
    except asyncio.CancelledError:
        await _finish_quota_cleanup(_stop_starting_quota_command(launch))
        raise
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=_QUOTA_COMMAND_TIMEOUT)
    finally:
        if proc.returncode is None:
            await _finish_quota_cleanup(_stop_quota_command(proc))
    return output, proc.returncode


async def _read_quota_report(probe_home: Path, env: dict, *, account_id: str | None = None) -> object:
    provider = "Isolated Antigravity" if account_id is not None else "Antigravity"
    _require_quota_token_link(probe_home)
    output, returncode = await _run_quota_command(probe_home, env)
    if len(output) > 1024 * 1024:
        raise RuntimeError(f"{provider} quota report exceeds size limit")
    if returncode and not output.strip():
        raise RuntimeError(f"{provider} quota command returned no report")
    raw = json.loads(output)
    if _is_account_disabled_payload(raw):
        _trip_antigravity_circuit_breaker(
            f"{provider} quota confirmed account-disabled/Terms-of-Service refusal",
            account_id=account_id,
        )
        raise RuntimeError(f"{provider} account disabled")
    if returncode:
        raise RuntimeError(f"{provider} quota command failed")
    return raw


async def _repair_quota_token_store(home: Path) -> None:
    # The IPC client can exit before the spawner drops the vendor writer lock,
    # especially when disconnecting a cancelled or timed-out command.
    deadline = asyncio.get_running_loop().time() + 2.0
    while True:
        try:
            prepare_acp_token_store(home)
            return
        except BlockingIOError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.05)


@asynccontextmanager
async def _quota_token_store(home: Path):
    # Each prepare call holds the vendor writer lock only during repair. The
    # spawner acquires it independently for the child.
    prepare_acp_token_store(home)
    _require_quota_token_link(home)
    failed = True
    try:
        yield
        failed = False
    finally:
        try:
            await _finish_quota_cleanup(_repair_quota_token_store(home))
        except (OSError, ValueError):
            if not failed:
                raise
            logger.warning("Antigravity quota token store repair failed after an unsuccessful probe")


async def _run_antigravity_quota_probe(
    probe_home: Path, *, hold_acp_lock: bool = True,
) -> tuple[dict, dict]:
    from app.provider_safety import verify_provider_egress

    probe_home = probe_home.resolve()
    lock_fd = None
    try:
        if hold_acp_lock:
            lock_fd = os.open(
                probe_home / ".orchestra-acp.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600,
            )
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        async with _quota_token_store(probe_home):
            env = cli_environment(probe_home)
            env.pop(_VENDOR_AUTO_COMPACT_ENV, None)  # Compaction applies only to ACP.
            await verify_provider_egress("antigravity", env=env)
            raw = await _read_quota_report(probe_home, env)
            weekly = normalize_antigravity_quota(raw)
            short = normalize_antigravity_five_hour_quota(raw)
            if not any(value is not None for value in (*weekly.values(), *short.values())):
                raise ValueError("Antigravity quota report contains no recognized windows")
            return weekly, short
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


async def probe_antigravity_quota(*, allow_external: bool = False) -> tuple[dict, dict] | None:
    """Read one quota report using the same profile and egress guards as ACP."""
    if external_acp_mux_enabled() and not allow_external:
        return None  # The standalone writer owns all quota observations.
    from app.antigravity_acp import get_profile
    from app.models import is_provider_disabled

    home = canonical_profile()
    if is_provider_disabled("antigravity") or not _has_cached_credentials(home):
        return None
    from app.native_requests import profile_epoch

    await asyncio.to_thread(profile_epoch, home)
    owner = get_profile(home)
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    isolated_home: Path | None = None

    try:
        async with owner._start_lock:
            if is_provider_disabled("antigravity"):
                return None
            owner._check_settings()
            lock_fd: int | None = None
            isolated = owner.process is not None and owner.process.returncode is None
            if not isolated:
                lock_fd = os.open(
                    home / ".orchestra-acp.lock",
                    os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                )
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(lock_fd)
                    lock_fd = None
                    isolated = True
                except BaseException:
                    os.close(lock_fd)
                    raise
            if isolated:
                tmp_dir = tempfile.TemporaryDirectory(prefix="orch-agy-quota-")
                isolated_home = Path(tmp_dir.name)
                _prepare_isolated_quota_home(home, isolated_home)
            else:
                try:
                    return await _run_antigravity_quota_probe(home, hold_acp_lock=False)
                finally:
                    if lock_fd is not None:
                        os.close(lock_fd)
        # Isolated mode: _start_lock and .orchestra-acp.lock are both free; run against temp copy.
        assert isolated_home is not None
        return await _run_antigravity_quota_probe(isolated_home, hold_acp_lock=False)
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def canonical_profile(profile: str = "") -> Path:
    # A configured profile owns its HOME; session identity must never own auth.
    if profile:
        from app.db import get_profile
        row = get_profile(profile)
        if row is not None and row.get("config_dir"):
            return Path(row["config_dir"]).expanduser().resolve()
        if profile == "personal" and (row is None or not row.get("config_dir")):
            return Path(ANTIGRAVITY_AUTH_HOME).resolve()
        raise ValueError("Antigravity profile has no canonical config_dir")
    return Path(ANTIGRAVITY_AUTH_HOME).resolve()


def _has_cached_credentials(home: Path) -> bool:
    # Presence only: status must not read, copy, refresh or authenticate tokens.
    return (home / ".gemini/antigravity-acp/antigravity-oauth-token").is_file()


async def antigravity_readiness(context):
    from app.acp_mux_policy import hub_acp_mux_enabled, is_project_home, mux_home_for_session
    from app.models import is_provider_disabled
    from app.runtime_registry import RuntimeReadinessResult
    from app.antigravity_acp import IDLE_RETIREMENT, cached_profile
    from app.hub_relay import direct_backend_type, relay_cli_spec, relay_underlying_model

    if direct_backend_type(context.model) == "antigravity":
        if is_provider_disabled("hub"):
            return RuntimeReadinessResult(False, False, "Hub provider is disabled")
        spec = relay_cli_spec("antigravity")
        relay_home = mux_home_for_session(context)
        if is_project_home(relay_home):
            if hub_acp_mux_enabled():
                return RuntimeReadinessResult(False, False, "Shared ACP mux cannot serve isolated project homes")
            binary = Path(spec["binary_path"])
            if binary.name.endswith(".par") or not binary.is_file():
                return RuntimeReadinessResult(False, False, "Isolated ACP project requires a binary with --gemini-dir")
        credentials = Path(spec["binary_path"]).is_file() or Path(spec["acp_server_path"]).is_file()
        underlying = relay_underlying_model(context.model)
        if hub_acp_mux_enabled():
            from app.antigravity_acp import AcpError

            client = AcpMuxClient(relay_home)
            try:
                await client.connect()
                status = await client.profile_status()
            except AcpError:
                return RuntimeReadinessResult(False, False, "Hub ACP mux is unavailable")
            finally:
                await client.disconnect()
            models = status.get("models") or ()
            failure = status.get("failure") or ""
            if failure:
                available = False
            elif models:
                available = bool(status.get("ready") and underlying in models)
            else:
                available = credentials
            return RuntimeReadinessResult(
                credentials,
                available,
                failure or ("" if available else "Hub ACP mux catalog is not ready"),
            )
        owner = cached_profile(relay_home)
        if owner and owner.failure == IDLE_RETIREMENT:
            # A planned retirement leaves the same readiness as a cold home.
            owner = None
        if owner and owner.failure and owner._permanent_failure:
            return RuntimeReadinessResult(False, False, owner.failure)
        available = bool(owner and underlying in owner.models) if owner and owner.models else credentials
        return RuntimeReadinessResult(
            credentials,
            available,
            owner.failure if owner and owner.failure else (
                "" if credentials and available else "Hub Antigravity relay binary is unavailable"
            ),
        )

    from app.acp_mux_policy import isolated_account_for_model

    account_id = isolated_account_for_model(context.model)
    if account_id:
        # Isolated account: own latch, own home, never the personal provider state
        # or the shared external mux.
        from app.models import account_underlying_model
        from app.provider_accounts import is_provider_account_disabled

        if is_provider_account_disabled(account_id):
            return RuntimeReadinessResult(False, False, f"Isolated Antigravity account {account_id!r} is disabled")
        try:
            home = mux_home_for_session(context)
            underlying = account_underlying_model(context.model)
        except ValueError as exc:
            return RuntimeReadinessResult(False, False, str(exc))
        owner = cached_profile(home)
        if owner and owner.failure and owner._permanent_failure:
            return RuntimeReadinessResult(False, False, owner.failure)
        credentials = _has_cached_credentials(home)
        available = bool(owner and underlying in owner.models)
        return RuntimeReadinessResult(credentials, available,
            owner.failure if owner and owner.failure else
            ("" if available and credentials else
             "Isolated Antigravity account credentials/catalog unknown; no probe performed"))

    if is_provider_disabled("antigravity"):
        return RuntimeReadinessResult(False, False, "Antigravity provider is disabled")
    try:
        home = canonical_profile(context.profile)
    except ValueError as exc:
        return RuntimeReadinessResult(False, False, str(exc))
    if external_acp_mux_enabled():
        from app.antigravity_acp import AcpError

        client = AcpMuxClient(home)
        try:
            await client.connect()
            status = await client.profile_status()
        except AcpError:
            return RuntimeReadinessResult(False, False, "External ACP mux is unavailable")
        finally:
            await client.disconnect()
        available = bool(status.get("ready") and context.model.removeprefix("antigravity/") in (status.get("models") or ()))
        return RuntimeReadinessResult(_has_cached_credentials(home), available,
                                      "" if available else "External ACP mux catalog is not ready")
    owner = cached_profile(home)
    if owner and owner.failure and owner._permanent_failure:
        return RuntimeReadinessResult(False, False, owner.failure)
    credentials = _has_cached_credentials(home)
    available = bool(owner and context.model.removeprefix("antigravity/") in owner.models)
    return RuntimeReadinessResult(credentials, available,
        owner.failure if owner and owner.failure else
        ("" if available and credentials else "Antigravity cached credentials/catalog unknown; no probe performed"))


def _queued_tool_label(state: dict) -> str:
    """Only show tool identifiers and recognized executables, never titles or arguments."""
    from app.acp_tools import canonical_name

    name = canonical_name(state)
    if not re.fullmatch(r"[a-z][a-z_]{0,47}", name):
        return "tool"
    raw = state.get("rawInput")
    if name != "run_command" or not isinstance(raw, dict):
        return name
    command = raw.get("CommandLine")
    if not isinstance(command, str):
        return name
    # Skip common shell setup lines. Do not copy arbitrary shell tokens, even
    # the first one (it could be a credential, assignment or private path).
    for line in command[:2048].splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "export ")):
            continue
        match = re.match(
            r"(?:exec\s+)?(?:\S*/)?(python[23]?(?:\.\d{1,2})?|pytest|uv|node|npm|npx|"
            r"git|rg|grep|find|curl|ssh|bash|sh|make|cargo|go|docker|sleep)(?:\s|$)", line,
        )
        return f"{name} ({match[1]})" if match else name
    return name


def _steer_cancel_settle_s() -> float:
    try:
        seconds = float(os.environ.get("ORCHESTRA_ACP_STEER_CANCEL_TIMEOUT_S", "20"))
    except ValueError:
        return 20.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 20.0


def _stop_settle_s() -> float:
    """Bound an explicit Stop. Session callers abandon interrupt() after ten seconds."""
    try:
        seconds = float(os.environ.get("ORCHESTRA_ACP_STOP_TIMEOUT_S", "8"))
    except ValueError:
        return 8.0
    return min(seconds, 9.0) if math.isfinite(seconds) and seconds > 0 else 8.0


DEFAULT_ACP_DETACH_GRACE_S = 120.0
ATTACHMENT_SUBMIT_TIMEOUT_S = 8.0
MAX_ACP_DETACH_GRACE_S = 300.0


def acp_detach_grace_seconds() -> float:
    """Return configured ACP detach grace in seconds (`0.0` disables detach/survive)."""
    raw = os.environ.get("ORCHESTRA_ACP_DETACH_GRACE_S")
    if raw is None or not str(raw).strip():
        return DEFAULT_ACP_DETACH_GRACE_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_ACP_DETACH_GRACE_S
    if not math.isfinite(value) or value <= 0.0:
        return 0.0
    return min(MAX_ACP_DETACH_GRACE_S, value)


def _process_generation() -> str | None:
    try:
        from app import main as app_main

        gen = getattr(app_main, "_PROCESS_GENERATION", None)
        return str(gen) if isinstance(gen, str) and gen else None
    except Exception:
        return None


def _frame_payload_hash(update: dict) -> str:
    canonical = json.dumps(update, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class _TurnStartup:
    """Recovery state shared by attempts for one logical delivery."""

    def __init__(self):
        self.deadline = asyncio.get_running_loop().time() + MCP_STARTUP_BUDGET_S
        self.timeout = asyncio.timeout(None)
        self.mcp_attempt = 0
        self.oauth_retries = 0
        self.fresh_context = ""

    @property
    def delay(self):
        return MCP_STARTUP_BACKOFF[min(self.mcp_attempt, len(MCP_STARTUP_BACKOFF) - 1)]

    def can_retry_mcp(self):
        return (self.mcp_attempt + 1 < MAX_MCP_STARTUP_ATTEMPTS
                and asyncio.get_running_loop().time() + self.delay < self.deadline)

    def begin_dispatch(self):
        if self.timeout.when() is not None:
            if self.timeout.expired() or asyncio.get_running_loop().time() >= self.deadline:
                raise AcpMcpNotReady("Orchestra MCP startup budget exhausted")
            self.timeout.reschedule(None)


class AntigravityBackend:
    foreground_capabilities = {
        "wire_version":1,"permissions":"native offered options","questions":"interaction_* single choice only",
        "tools":"bounded merged snapshots; textual diff/resources; nontext marked unsupported",
        "ordered_segments":True,"mid_turn_injection":True,"automated_prompts":False,
        "profile_binding":"operator epoch; fixed account; no account-change detection",
        "credential_readiness":"file-store presence only; keyring not autodetected",
        "role_priority":"first-turn user context; systemPrompt.append unverified",
        "effort":"exact split model/thought selectors or combined variant, with ACK; no nearest fallback",
        "telegram":"primary topic durable cursor; ambiguous sends block for operator reconciliation",
    }
    def __init__(self, context):
        from app.acp_mux_policy import mux_home_for_session
        from app.hub_relay import direct_backend_type, relay_cli_spec, relay_effort, relay_underlying_model

        from app.acp_mux_policy import isolated_account_for_model

        raw_model = context.model
        self._relay_spec = relay_cli_spec("antigravity") if direct_backend_type(raw_model) == "antigravity" else None
        self._catalog_model = raw_model
        # Isolated provider account (`<account>/<underlying>`): own auth_home, latch,
        # cooldown and egress pin; never the external mux or personal quota state.
        self._account_id = None if self._relay_spec else isolated_account_for_model(raw_model)
        if self._relay_spec:
            self.effort = relay_effort(raw_model, getattr(context, "effort", None))
            self.model = relay_underlying_model(raw_model, effort=self.effort)
        elif self._account_id:
            from app.models import account_underlying_model

            self.model = account_underlying_model(raw_model)
            self.effort = getattr(context, "effort", None)
        else:
            self.model = raw_model.removeprefix("antigravity/")
            self.effort = getattr(context, "effort", None)
        validate_model_effort(raw_model if self._relay_spec else self.model, self.effort)
        self.home = mux_home_for_session(context)
        self.cwd = context.cwd
        self.system_prompt = context.system_prompt
        self.mcp_servers = context.mcp_servers
        self._mcp_servers = self.mcp_servers
        self.context_limit = context.context_limit
        self.session_id = context.resume_session_id
        self._resumed_from_id = context.resume_session_id or ""
        self._relay_generation = None
        self._owner = None
        self._mux = None
        self._mux_lease = None
        self.app_session_id = ""
        self._turn_id = ""
        self._segment = None
        self._segment_index = 0
        self._assistant_reply = []
        self._task = None
        self._queue = asyncio.Queue()
        self._interrupted = False
        self._in_mcp_backoff = False
        self._secrets = sorted({str(value) for cfg in self.mcp_servers.values()
                                for key, value in cfg.get("env", {}).items()
                                if value and re.search(r"TOKEN|SECRET|PASSWORD|KEY|COOKIE|AUTH|DSN", key, re.I)},
                               key=len, reverse=True)
        self._stderr_values = self._secrets
        self._generation = None
        self._cumulative = {}
        self._baseline_key = None
        self._context = None
        self._usage_steps = []
        self._mux_steps = []
        self._reported_usage = None
        self._cost_total = None
        self._cost_baseline = None
        self._instructions_sent = False
        self._compact_ack = False
        self._compact_role_pending = False
        self._submission = None
        self._shutdown_task = None
        self._pending_submissions = []
        self._submission_acks = {}
        self._before_submit = None
        self._stream_finished = True
        self._steer_queue = []
        self._steer_event = None
        self._tool_idle_event = None
        self._tool_settle_at = 0.0
        self._accepting_steer = False
        self._attachment_hook = None
        self._active_step_id = ""
        self._active_turn_ref = ""
        self._active_logical_turn_id = ""
        self._detached = False
        self._last_durable_seq = 0
        self._last_seen_seq = 0
        self._segment_start_seq = None
        self._pending_step_ack = None
        self._has_db_session = False
        self._reattach_gap = False
        self._last_reattach_error = None

    def set_attachment_hook(self, hook) -> None:
        self._attachment_hook = hook

    def _notify_attachment(self, action: str, *, turn_ref: str, phase: str, payload: dict):
        """Record a restart checkpoint. An awaitable result is its commit receipt."""
        try:
            hook = getattr(self, "_attachment_hook", None)
            if callable(hook):
                return hook(action, runtime_kind="acp_mux", turn_ref=turn_ref, phase=phase, payload=payload)
            if not self.app_session_id or not turn_ref:
                return None
            from app import db

            return db.queue_runtime_attachment(self.app_session_id, action, "acp_mux", turn_ref, phase, payload)
        except Exception as exc:
            if phase == "submitting":
                raise  # Never write a prompt whose checkpoint failed.
            logger.warning("ACP attachment %s failed: %s", action, exc)
        return None

    async def _finish_attachment(self, action: str, **kwargs):
        try:
            done = self._notify_attachment(action, **kwargs)
            if done is not None:
                await asyncio.shield(done)
        except Exception as exc:
            logger.warning("ACP attachment %s failed: %s", action, exc)

    def _build_attachment_payload(
        self,
        *,
        step_id: str,
        logical_turn_id: str,
        after_seq: int,
    ) -> dict:
        lease = self._mux_lease or {}
        return {
            "step_id": step_id,
            "logical_turn_id": logical_turn_id,
            "app_session_id": self.app_session_id,
            "native_session_id": self.session_id or "",
            "mux_home": str(self.home),
            "instance_id": getattr(self._mux, "instance_id", None) or lease.get("instanceId") or "",
            "epoch": lease.get("epoch") or getattr(self._mux, "epoch", None) or "",
            "generation": lease.get("generation") or getattr(self._mux, "transport_generation", None) or "",
            "model": self.model,
            "effort": self.effort,
            "after_seq": int(after_seq),
            "capabilities": lease.get("capabilities") or {},
        }

    def _refresh_has_db_session(self) -> bool:
        if not self.app_session_id:
            return False
        try:
            from app import db

            return db.get_session(self.app_session_id) is not None
        except Exception:
            return False

    def survives_restart(self, *, target: str = "web") -> bool:
        """Return True ONLY when this active ACP turn can safely detach across a web restart."""
        if target != "web":
            return False
        if acp_detach_grace_seconds() <= 0.0:
            return False
        if self._mux is None or not self._mux.connected:
            return False
        if "detach" not in getattr(self._mux, "features", ()):
            return False
        if float(getattr(self._mux, "detach_grace_s", 0.0) or 0.0) <= 0.0:
            return False
        lease = self._mux_lease or {}
        if lease.get("detachEligible") is False or lease.get("allowLegacyProof") is True:
            return False
        return bool(
            self._active_step_id
            and self._task is not None
            and not self._task.done()
            and not self._interrupted
            and not self._detached
        )

    @property
    def has_pending_step_ack(self) -> bool:
        return self._pending_step_ack is not None

    async def ack_committed_step(
        self,
        step_id: str | None = None,
        through_seq: int | None = None,
    ) -> bool:
        """Send `step/ack` to the mux ONLY AFTER SQLite commit succeeded and clear attachment."""
        pending = self._pending_step_ack
        if step_id is None and pending is not None:
            eff_step_id, eff_seq, eff_turn_ref = pending
            self._pending_step_ack = None
        else:
            eff_step_id = step_id or self._active_step_id
            eff_seq = through_seq if through_seq is not None else self._last_seen_seq
            eff_turn_ref = self._active_turn_ref or eff_step_id
            if pending is not None and pending[0] == eff_step_id:
                self._pending_step_ack = None
        if not eff_step_id:
            return False
        acked = False
        if self._mux is not None and self._mux.connected and self.app_session_id:
            try:
                res = await self._mux.ack_step(
                    self.app_session_id,
                    eff_step_id,
                    through_seq=int(eff_seq) if eff_seq is not None else None,
                )
                acked = bool(res.get("acked"))
            except Exception as exc:
                logger.warning("ACP step/ack failed for step=%s: %s", eff_step_id, exc)
                return False
        if eff_turn_ref:
            await self._finish_attachment(
                "clear",
                turn_ref=eff_turn_ref,
                phase="completed",
                payload={"step_id": eff_step_id},
            )
        if self._active_step_id == eff_step_id:
            self._active_step_id = ""
            self._active_turn_ref = ""
        return acked

    @property
    def is_alive(self):
        # Registration is deliberately lazy: connect() never starts a CLI.
        if self._mux is not None:
            return self._mux.connected
        return bool(self._owner and not self._owner.failure and self._owner.process
                    and self._owner.process.returncode is None)

    def _redact(self, text: object, *, all_env=False) -> str:
        result = str(text)
        for value in self._secrets:
            result = result.replace(value, "[redacted]")
        return re.sub(r"ya29\.[A-Za-z0-9_-]+", "[redacted]", result)

    @property
    def _isolated_account(self) -> str | None:
        return getattr(self, "_account_id", None)

    @property
    def _quota_model(self) -> str | None:
        """Model for personal quota-cache lookups; None for isolated accounts."""
        return None if self._isolated_account else self.model

    def _account_kwargs(self) -> dict:
        """Account routing for cooldown/ban helpers; empty for personal/relay turns."""
        return {"account_id": self._isolated_account} if self._isolated_account else {}

    def _active_cooldown(self):
        from app.provider_safety import get_antigravity_cooldown

        if self._relay_spec:
            return None
        return get_antigravity_cooldown(**self._account_kwargs())

    def _mux_reported(self, result):
        accounting = result.get("accounting")
        if not isinstance(accounting, dict) or not accounting:
            accounting = {"accuracy": "unknown"}
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        elapsed = timing.get("turn_duration_ms", accounting.get("turn_duration_ms"))
        if timing.get("duration_basis", accounting.get("duration_basis")) == "incomplete":
            elapsed = None
        self._mux_steps.append({**accounting, "turn_duration_ms": _cumulative_value(elapsed)})
        return accounting.get("reported") or {}

    async def _verify_turn_egress(self, verify_provider_egress) -> None:
        if self._relay_spec:
            return
        if self._isolated_account:
            await verify_provider_egress(
                "antigravity", account_id=self._isolated_account, require_residential_proxy=True,
            )
        else:
            await verify_provider_egress("antigravity")

    def _record_personal_activity(self, record_provider_activity) -> None:
        if not self._relay_spec and not self._isolated_account:
            record_provider_activity("antigravity")

    async def connect(self):
        from app.acp_mux_policy import hub_acp_mux_enabled
        from app.antigravity_acp import cached_profile, get_profile
        from app.native_requests import profile_epoch

        # Isolated accounts always use an in-process owner on their own home.
        if not self._isolated_account:
            use_mux = hub_acp_mux_enabled() if self._relay_spec else external_acp_mux_enabled()
            if use_mux:
                if self._mux is None:
                    self._mux = AcpMuxClient(self.home)
                return
        if cached_profile(self.home) is None:
            await asyncio.to_thread(profile_epoch, self.home)
        if self._isolated_account:
            self._owner = get_profile(self.home, account_id=self._isolated_account)
        else:
            self._owner = get_profile(self.home, relay_spec=self._relay_spec)

    def _conversation_key(self):
        return self.session_id, self.model, self._generation

    def _accounting_gaps(self) -> set[str]:
        if not hasattr(self._owner, "accounting_gaps"):
            self._owner.accounting_gaps = {}
        return self._owner.accounting_gaps.setdefault(self.session_id, set())

    def _turn_deltas(self, terminal):
        """agy --conversation reports totals, including on unsuccessful terminals."""
        if self._baseline_key != self._conversation_key():
            self._cumulative = {}
            self._baseline_key = self._conversation_key()
        usage = terminal.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        values = {key: _cumulative_value(usage.get(key)) for key in (
            "input_tokens", "output_tokens", "cache_read_tokens")}
        values["thinking_tokens"] = _acp_reasoning_tokens(usage)
        values.update(num_turns=_cumulative_value(terminal.get("num_turns")),
                      duration_seconds=_cumulative_value(terminal.get("duration_seconds"), integer=False))
        values = {key: value for key, value in values.items() if value is not None}
        baseline = {key: value for key, raw in self._cumulative.items()
                    if (value := _cumulative_value(raw, integer=key != "duration_seconds")) is not None}
        deltas, self._cumulative = _acp_counter_delta(values, baseline)
        if self._owner is None:
            return deltas
        gaps = self._accounting_gaps()
        if not any(k in values for k in _ACP_PRIMARY_COUNTERS):
            # Preserve the last raw readings for diagnostics across a silent
            # step. They no longer define the start of the next prompt.
            gaps.add("tokens")
            for key in (*_ACP_PRIMARY_COUNTERS, "num_turns"):
                if key in baseline and key not in values:
                    self._cumulative[key] = baseline[key]
        else:
            if "tokens" in gaps:
                raw = {k: deltas.pop(k) for k in _ACP_PRIMARY_COUNTERS if k in deltas}
                deltas.pop("num_turns", None)
                if raw:
                    deltas["unallocated"] = {
                        "scope": "session" if "new" in gaps else "interval", **raw,
                    }
            gaps.difference_update(("new", "tokens"))
        return deltas

    def _terminal_outcome(self, result):
        from app.provider_safety import is_antigravity_quota_banner, parse_antigravity_quota_cooldown

        # Text before a tool or steer still belongs in the transcript. Only the
        # final assistant segment can be the standalone size rejection.
        reply = "".join(self._assistant_reply)
        segment = "".join(self._assistant_reply[self._reply_start:]) if self._reply_start else reply
        reason = acp_stop_reason(result, segment)
        if reason == REQUEST_TOO_LARGE:
            return reason, ""
        reply = reply.strip()
        if reason == "end_turn":
            return reason, reply if not self._turn_tool_calls and is_antigravity_quota_banner(reply) else ""
        candidate = reply or json.dumps(result, ensure_ascii=False)
        is_quota, _, _ = parse_antigravity_quota_cooldown(candidate, model=self._quota_model)
        return reason, candidate if is_quota else ""

    def _end(self, *, ok=False, reason="error", error=None, usage=None, terminal=None,
             context=None):
        self._flush_segment()
        assistant_text = "".join(self._assistant_reply)
        # Direct, multiplexed and reattached turns all finish here. Wait for the
        # whole reply so quoted diagnostics and recovered warnings stay ordinary text.
        if ok and reason == "end_turn" and is_acp_error_banner(assistant_text):
            ok, reason, error = False, "provider_error", "provider_error"
        mux = _mux_turn_accounting(self._mux_steps) if self._mux_steps else (terminal or {}).get("accounting")
        usage = usage or {}
        if mux:
            usage = {**usage, **{k: mux[k] for k in (
                "input_tokens", "output_tokens", "cache_read_tokens", "api_calls", "accuracy",
            ) if k in mux}}
        unallocated = usage.get("unallocated")
        raw_only = unallocated and not any(k in usage for k in _ACP_PRIMARY_COUNTERS)
        if raw_only:
            usage = {**usage, **unallocated}
            if unallocated["scope"] == "session" and {"input_tokens", "output_tokens"} <= usage.keys():
                usage["accuracy"] = "reported"
        accuracy = "reported" if "input_tokens" in usage and "output_tokens" in usage else "unknown"
        output_complete = (mux.get("output_complete", "output_tokens" in mux) if mux
                           else usage.get("output_complete", "output_tokens" in usage))
        aggregate = AggregateUsage.normalized(
            accuracy=usage.get("accuracy", accuracy), model_calls=usage.get("api_calls"),
            **{key: usage.get(key, 0) for key in ("input_tokens", "output_tokens", "cache_read_tokens")},
        )
        typed = TurnUsage(aggregate, context or UnknownContext(
            self.context_limit, "Antigravity did not report current-context semantics"))
        cost = (
            _antigravity_cost(
                self.model,
                aggregate.input_tokens,
                aggregate.cache_read_tokens,
                aggregate.output_tokens,
            )
            if terminal is not None and aggregate.accuracy == "reported"
            else None
        )
        metadata = {
            "session_id": self.session_id,
            "assistant_text": assistant_text,
            "selected_model": getattr(self,"_selected_model",self.model),
            "profile_epoch": self._owner.epoch if self._owner else (self._mux_lease or {}).get("epoch"),
            "ok": ok,
            "stop_reason": reason,
            "cost_usd": cost if cost is not None else 0.0,
            "cost_unaccounted": cost is None,
            "input_tokens": aggregate.input_tokens,
            "output_tokens": aggregate.output_tokens,
            "cached_input_tokens": aggregate.cache_read_tokens,
            "cache_read": aggregate.cache_read_tokens,
            "cache_create": 0,
            "normalized_usage": typed.metadata(),
        }
        duration_s = _cumulative_value((usage or {}).get("duration_seconds"), integer=False)
        started = getattr(self, "_turn_started_monotonic", None)
        if duration_s and duration_s > 0:
            duration_ms = max(1, round(duration_s * 1000))
        elif started is None and mux:
            # Reattach has no local start. Every native step must supply timing.
            duration_ms = mux.get("turn_duration_ms")
        else:
            duration_ms = max(1, round((time.monotonic() - started) * 1000)) if started is not None else None
        thinking = _acp_reasoning_tokens(usage or {})
        metadata.update(
            reasoning_tokens=thinking if thinking is not None else _estimated_reasoning_tokens(
                getattr(self, "_turn_thinking_chars", 0)),
            turn_duration_ms=duration_ms,
            duration_basis="turn" if duration_ms is not None else "incomplete",
        )
        if terminal is not None:
            num_turns = _cumulative_value((usage or {}).get("num_turns")) or 0
            if ok and num_turns <= 0:
                num_turns = 1
            active_ref = getattr(self, "_active_turn_ref", "") or ""
            if active_ref and self._mux is not None:
                end_event_id = f"rt:acp:{active_ref}:turn_end"
                metadata["runtime_turn_ref"] = f"rt:acp:{active_ref}"
            else:
                end_event_id = f"agy:{self.session_id or self.home.name}:{uuid.uuid4().hex[:12]}"
            metadata.update(
                event_id=end_event_id,
                num_turns=num_turns,
            )
            if cost is not None:
                metadata.update(cost_usd_cached=cost, cost_is_delta=True, cost_kind="api_equivalent")
        else:
            active_ref = getattr(self, "_active_turn_ref", "") or ""
            if active_ref and self._mux is not None:
                end_event_id = f"rt:acp:{active_ref}:turn_end"
                metadata["runtime_turn_ref"] = f"rt:acp:{active_ref}"
            else:
                end_event_id = f"agy:{self.session_id or self.home.name}:{(getattr(self, '_turn_id', '') or uuid.uuid4().hex)[:12]}"
            metadata.update(
                event_id=end_event_id,
                num_turns=1 if ok else 0,
            )
        unallocated_cost = None
        if self._cost_total is not None:
            # ACP cost is cumulative. Advance the shared baseline on success,
            # error and cancellation alike, so later turns never count it twice.
            if self._owner is not None:
                self._owner.cost_totals[self.session_id] = self._cost_total
            if self._cost_baseline is not None:
                baseline = self._cost_baseline if self._cost_total >= self._cost_baseline else 0
                change = round(self._cost_total - baseline, 8)
                if self._owner is not None and "cost" in self._accounting_gaps():
                    unallocated_cost = change
                    if cost is None:
                        metadata.update(cost_usd=change, cost_unaccounted=True)
                else:
                    metadata.update(cost_usd=change, cost_usd_cached=change,
                                    cost_unaccounted=False, cost_is_delta=True, cost_kind="provider")
            if self._owner is not None:
                self._accounting_gaps().discard("cost")
        same_session = self.session_id and self.session_id == getattr(self, "_last_usage_sid", None)
        previous = getattr(self, "_last_used", None) if same_session else None
        steps = list(self._usage_steps)
        if isinstance(context, KnownContext):
            _observe_usage_step(steps, context.tokens)
        quota_turn = getattr(self, "_quota_turn", None)
        quota = (quota_turn or _QuotaTurn(None)).deltas()
        if mux:
            quota.update({k: mux[k] for k in quota if k in mux})
            steps = mux.get("usage_steps", steps)
            if mux.get("cost_usd") is not None and aggregate.accuracy != "estimated":
                metadata.update(cost_usd=mux["cost_usd"], cost_usd_cached=mux["cost_usd"],
                                cost_unaccounted=False, cost_is_delta=True)
            if "reasoning_tokens" in mux:
                metadata["reasoning_tokens"] = mux["reasoning_tokens"]
        limit = context.max_tokens if isinstance(context, KnownContext) else self.context_limit
        reset = (mux["context_reset"] if mux and "context_reset" in mux
                 else _context_reset(self.session_id, previous, steps, limit))
        if getattr(self, "_explicit_compact", False):
            reset = None
        metadata.update(**quota, context_reset=reset, usage_steps=steps)
        est = None
        if mux and aggregate.accuracy == "estimated":
            est = {**mux, **quota, "context_reset": reset, "warm": mux.get("warm_cache"), "cache_create_tokens": 0,
                   "prompt_total": aggregate.input_tokens + aggregate.cache_read_tokens,
                   "normalized": {**aggregate.derived(), **quota, "cost_usd": mux.get("cost_usd"),
                                  "warm_cache": mux.get("warm_cache"), "api_calls": mux.get("api_calls"),
                                  "context_tokens": mux.get("context_tokens")}}
        elif not mux and metadata["cost_unaccounted"] and not any(k in usage for k in _ACP_PRIMARY_COUNTERS):
            est = estimate_antigravity_turn_usage(
                self.model, context_tokens=getattr(context or self._context, "tokens", 0),
                tool_calls=int(getattr(self, "_turn_tool_calls", 0) or 0),
                output_chars=sum(len(chunk) for chunk in self._assistant_reply),
                thinking_chars=int(getattr(self, "_turn_thinking_chars", 0) or 0),
                last_turn_at=getattr(self, "_last_turn_completed_at", None) if same_session else None,
                now=getattr(self, "_turn_started_ts", None), usage_steps=steps, **quota,
            )
        if est is not None:
            metadata.update(estimated_usage=est, normalized_usage=est["normalized"])
        metadata["normalized_usage"].update(quota)
        if est is None:
            metadata["normalized_usage"]["output_complete"] = output_complete
            if usage.get("cache_complete") is False:
                metadata["normalized_usage"].update(
                    accuracy="unknown", cache_read=None, cache_read_fraction=None, prompt_total=None,
                )
        if mux or est:
            source = mux or est
            metadata.update(api_calls=source.get("api_calls"), warm_cache=source.get("warm_cache", source.get("warm")))
            metadata["normalized_usage"].update(api_calls=metadata["api_calls"], warm_cache=metadata["warm_cache"])
        if unallocated:
            if raw_only:
                metadata["usage_scope"] = unallocated["scope"]
                metadata["normalized_usage"] = {
                    **AggregateUsage.normalized(accuracy="unknown").derived(), **quota, "output_complete": False,
                }
                if metadata.get("cost_kind") == "api_equivalent":
                    metadata["cost_unaccounted"] = True
                    unallocated["api_equivalent_usd"] = cost
            metadata["normalized_usage"]["unallocated"] = unallocated
        if unallocated_cost is not None:
            metadata["normalized_usage"]["unallocated_cost_usd"] = unallocated_cost
        if self._relay_spec is not None:
            raw_cost = est.get("cost_usd") if est else (
                None if metadata["cost_unaccounted"] else metadata["cost_usd"]
            )
            metadata.update(billing_mode="free", api_equivalent_usd=raw_cost, cost_usd=0.0, cost_usd_cached=0.0)
            metadata["normalized_usage"].update(api_equivalent_usd=raw_cost, cost_usd=0.0)
            if est is not None:
                est.update(api_equivalent_usd=raw_cost, cost_usd=0.0)
        if ok:
            self._last_usage_sid = self.session_id
            self._last_used = steps[-1] if steps else previous
            self._last_turn_completed_at = time.time()
        if error:
            metadata.update(model_error=error, errors=[error])
        return AgentEvent("turn_end", metadata=metadata, usage=typed)

    def _open_tool_states(self):
        tools = getattr(self, "_tools", None)
        if tools is not None:
            for state in tools.states.values():
                if state.get("status") not in TERMINAL_TOOL_STATUSES:
                    yield state
        for tool_id in getattr(self, "_reattached_tools", ()):
            yield {"toolCallId": tool_id}  # Opened before the frames this client replays.

    def _has_open_tool(self) -> bool:
        return next(self._open_tool_states(), None) is not None

    @property
    def active_tool_summary(self) -> str:
        states = list(self._open_tool_states())
        labels = [_queued_tool_label(state) for state in states[:2]]
        if len(labels) == 2 and labels[0] == labels[1]:
            labels = [f"{labels[0]} ×2"]
        if len(states) > 2:
            labels.append(f"+{len(states) - 2}")
        return self._redact(", ".join(labels))

    @property
    def active_tool_turn_id(self) -> str | None:
        if self._accepting_steer and (
            self._has_open_tool() or self._tool_settle_at > asyncio.get_running_loop().time()
        ):
            return self._turn_id
        return None

    def _reset_tool_step(self, step_index):
        from app.acp_tools import ToolReducer
        from app.antigravity_acp import _timeout_seconds

        self._tools = ToolReducer()
        self._tool_step_index = step_index
        self._reply_start = len(self._assistant_reply) if step_index else 0
        self._tool_idle_event = asyncio.Event()
        self._tool_idle_event.set()
        self._post_tool_phase_event = asyncio.Event()
        self._tool_settle_seconds = _timeout_seconds("ORCHESTRA_ACP_TOOL_BATCH_SETTLE_MS", 400) / 1000
        self._tool_settle_at = 0.0
        # One gate per native prompt. Armed as its write is authorized, so frames
        # still arriving from the previous prompt cannot open it.
        self._execution = asyncio.Event()
        self._execution_armed = False
        self._reattached_tools = set()

    def note_execution(self) -> None:
        """The agent has begun the current prompt, so a soft cancel can reach it."""
        if getattr(self, "_execution_armed", False):
            self._execution.set()

    def _seed_execution(self, state: dict, after_seq: int) -> None:
        """Restore what a reattached prompt was already doing before this client joined."""
        self._execution_armed = True
        executing = state.get("executing")
        if not isinstance(executing, bool):  # A mux from an earlier release.
            executing = bool(after_seq or state.get("lastSeq") or state.get("pendingPermissions"))
        if executing:
            self._execution.set()
        self._reattached_tools = {tool for tool in state.get("openTools") or () if isinstance(tool, str)}
        if self._reattached_tools:
            self._tool_idle_event.clear()
        elif not self._has_open_tool():
            self._tool_idle_event.set()

    async def _observe_step(self, prompt_task, step_id, *, external, drain_timeout, prompt_max_timeout,
                            written=None):
        """Wait for a prompt to settle, soft-cancelling it once if a steer is queued.

        Returns the native result and whether the cancel was sent. An unanswered soft
        cancel is not a failure: the prompt may still be working, so the steer stays
        queued until it settles. The transport, session and permissions are kept.
        """
        loop = asyncio.get_running_loop()
        if not self._steer_queue:
            steer_waiter = asyncio.create_task(self._steer_event.wait())
            try:
                await asyncio.wait({prompt_task, steer_waiter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                steer_waiter.cancel()
                await asyncio.gather(steer_waiter, return_exceptions=True)
        if self._steer_queue and written is not None and not prompt_task.done() and not written.done():
            await asyncio.wait({prompt_task, written}, return_when=asyncio.FIRST_COMPLETED)
        now = loop.time()
        started_at = written.result() if written is not None and written.done() else now
        deadline = min(now + drain_timeout, started_at + prompt_max_timeout)
        steered, not_before = False, 0.0
        while self._steer_queue and await self._wait_for_steer_boundary(prompt_task, deadline, not_before):
            sent = await self._soft_cancel(prompt_task, step_id, deadline, external=external)
            if sent is None:
                not_before = loop.time() + self._tool_settle_seconds
                continue
            steered = sent
            if steered:
                await asyncio.wait({prompt_task}, timeout=_steer_cancel_settle_s())
                if not prompt_task.done():
                    # Never repeated: a session-scoped cancel could hit the next prompt.
                    logger.info("ACP soft cancel unanswered; steer waits for the running prompt session=%s",
                                _sid_hash(self.session_id))
            break
        return await asyncio.shield(prompt_task), steered

    async def _soft_cancel(self, prompt_task, step_id, deadline, *, external) -> bool | None:
        """Return True if sent, None if the prompt is not at a safe point, False if it is over."""
        from app.antigravity_acp import AcpError

        loop = asyncio.get_running_loop()

        def ready():
            return not (prompt_task.done() or self._has_open_tool()
                        or loop.time() < self._tool_settle_at or loop.time() >= deadline)

        try:
            if external:
                ack = await self._mux.cancel_turn(self.session_id, step_id, soft=True)
                return None if ack.get("deferred") is True else ack.get("submitted") is True
            async with asyncio.timeout(_steer_cancel_settle_s()):
                return await self._owner.cancel_prompt_at_tool_boundary(self.session_id, ready) or None
        except TimeoutError:
            return True  # The write may have gone out. Treat it as sent, so it is not repeated.
        except (AcpError, OSError):
            return False  # The prompt itself reports a lost transport.

    async def _stop_step(self, prompt_task, step_id, *, external, started=True, written=None) -> None:
        """Settle a prompt after an explicit Stop, or say that the Stop is unconfirmed.

        The ACP owner repeats a Stop that arrived before the agent began the prompt.
        """
        from app.native_requests import cancel_turn

        cancel_turn(self._mux if external else self._owner, self._turn_id)
        await asyncio.sleep(0)
        if prompt_task.done():
            return
        if not started:
            prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)
            return
        shutdown = self._shutdown_task is self._task and self._task is not None
        try:
            async with asyncio.timeout(2 if shutdown else _stop_settle_s()):
                # Write-lock or pipe backpressure must not use up the whole bound.
                async with asyncio.timeout(2):
                    if external:
                        await self._mux.cancel_turn(self.session_id, step_id)
                    else:
                        await self._owner.notify("session/cancel", {"sessionId": self.session_id})
                await asyncio.wait({prompt_task})
        except (Exception, asyncio.CancelledError):
            pass
        if prompt_task.done():
            return
        if external:
            await self._disconnect_mux()
        elif written is not None and not written.done():
            # An unconfirmed pipe write can block all sessions.
            await self._owner.close("ACP transport write stalled; outcome unknown, no replay")
        elif getattr(self._owner, "isolated_project", False):
            # Only this project uses the child. Its exit proves the prompt has stopped.
            await self._owner.close("Stop unconfirmed; terminated this project's ACP child")
            return
        else:
            self._owner.quarantine_session(self.session_id)
        if not shutdown:
            self._queue.put_nowait(AgentEvent(
                "error",
                "Stop unconfirmed: the agent did not acknowledge it, and its last operation may still be running.",
                metadata={"stop_unconfirmed": True},
            ))

    def _report_undelivered(self, result) -> None:
        """A late soft cancel for the previous prompt can consume its successor unstarted."""
        if result.get("stopReason") == "cancelled" and not self._execution.is_set():
            self._queue.put_nowait(AgentEvent(
                "error",
                "Follow-up not delivered: the agent cancelled it before starting. Send it again if you still need it.",
                metadata={"steer_undelivered": True},
            ))

    async def _wait_for_steer_boundary(self, prompt_task, deadline, not_before):
        loop = asyncio.get_running_loop()
        while not prompt_task.done():
            now = loop.time()
            if now >= deadline:
                break
            ready_at = max(not_before, self._tool_settle_at)
            if not self._execution.is_set():
                event, timeout = self._execution, deadline - now
            elif self._has_open_tool():
                event = self._tool_idle_event
                timeout = deadline - now
            elif now >= ready_at:
                return True
            else:
                # The phase update can happen before the last parallel tool frame.
                # Keep the quiet period even when generation has already resumed.
                timeout = min(deadline, ready_at) - now
                event = None if self._post_tool_phase_event.is_set() else self._post_tool_phase_event
            if event is None:
                await asyncio.wait({prompt_task}, timeout=timeout)
            else:
                waiter = asyncio.create_task(event.wait())
                try:
                    await asyncio.wait({prompt_task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
        return False

    def _fail_pending_steers(self, error: BaseException) -> None:
        while self._steer_queue:
            item = self._steer_queue.pop(0)
            fut = item.get("future")
            if fut is not None:
                if not fut.done():
                    fut.set_exception(error)
                try:
                    self._pending_submissions.remove(fut)
                except ValueError:
                    pass

    async def send_turn_guard_hint(self, message: str) -> None:
        # A platform hint may only join an admitted active turn; it cannot start one.
        if (self._task is None or self._task.done() or self._interrupted
                or not self._accepting_steer or self._steer_event is None):
            return
        self._steer_queue.append({"text": message})
        self._steer_event.set()

    def set_compact_ack(self, enabled: bool) -> None:
        """Restrict the fresh recovery candidate until its ACK terminal is verified."""
        if enabled:
            if self.session_id:
                raise ValueError("Compact ACK requires a fresh ACP session")
            self._compact_role_pending = True
        self._compact_ack = enabled

    async def send(self, message, *, before_submit=None, on_submitted=None):
        from app.antigravity_acp import AcpSessionError, ensure_interactive_input
        from app.session_state import DeliveryDeferred
        from app import db
        target = db.get_session(self.app_session_id) if getattr(self, "app_session_id", "") else None
        ensure_interactive_input(
            self._catalog_model if (self._relay_spec or self._isolated_account) else "antigravity/" + self.model,
            message.provenance if isinstance(message, InjectedMessage) else None,
            target_session=target,
        )
        cooldown = self._active_cooldown()
        if cooldown is not None:
            raise AcpSessionError(cooldown["message"])
        msg_text = message.text if isinstance(message, InjectedMessage) else str(message)
        origin = message.provenance.origin if isinstance(message, InjectedMessage) else "interactive"
        msg_explicit = isinstance(message, InjectedMessage) and message.provenance.origin == "user"
        msg_event_id = message.event_id if isinstance(message, InjectedMessage) else ""
        if self._task is not None and not self._task.done():
            if self._interrupted or not self._accepting_steer:
                raise DeliveryDeferred("Antigravity turn is ending; delivery deferred")
            steer_fut = asyncio.get_running_loop().create_future()
            steer_fut.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            self._submission = steer_fut
            self._pending_submissions.append(steer_fut)
            self._steer_queue.append({
                "text": msg_text,
                "before_submit": before_submit,
                "on_submitted": on_submitted,
                "future": steer_fut,
                "explicit": msg_explicit,
                "event_id": msg_event_id,
                "origin": origin,
            })
            if self._steer_event is not None:
                self._steer_event.set()
            return
        if self._owner is None and self._mux is None:
            await self.connect()
        self._turn_started_monotonic = time.monotonic()
        self._queue = asyncio.Queue()
        self._interrupted = False
        self._detached = False
        self._active_step_id = ""
        self._active_turn_ref = ""
        self._active_logical_turn_id = ""
        self._last_durable_seq = 0
        self._last_seen_seq = 0
        self._segment_start_seq = None
        self._pending_step_ack = None
        self._reattach_gap = False
        self._last_reattach_error = None
        self._context = None
        self._usage_steps = []
        self._mux_steps = []
        self._cost_total = None
        self._cost_baseline = None
        self._reported_usage = None
        self._stream_finished = False
        self._steer_queue = []
        self._steer_event = asyncio.Event()
        self._reset_tool_step(0)
        self._accepting_steer = True
        self._turn_id = uuid.uuid4().hex
        self._segment = None
        self._segment_index = 0
        self._assistant_reply = []
        self._turn_thinking_chars = 0
        self._turn_tool_calls = 0
        self._turn_started_ts = time.time()
        self._explicit_compact = (isinstance(message, InjectedMessage)
                                  and message.provenance.subtype in {"compact", "manual_compact"})
        initial_fut = asyncio.get_running_loop().create_future()
        initial_fut.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        self._before_submit = before_submit
        self._submission = initial_fut
        self._pending_submissions = [initial_fut]
        initial_entry = {
            "text": msg_text,
            "before_submit": before_submit,
            "on_submitted": on_submitted,
            "future": initial_fut,
            "explicit": msg_explicit,
            "event_id": msg_event_id,
            "origin": origin,
        }
        self._task = asyncio.create_task(self._run(
            msg_text, explicit=msg_explicit, event_id=msg_event_id, origin=origin,
            initial_entry=initial_entry,
        ))
        self._task.add_done_callback(self._cancelled_before_run)

    def _settle_submission(self, error=None):
        futures = list(self._pending_submissions)
        self._pending_submissions.clear()
        if self._submission is not None and self._submission not in futures:
            futures.append(self._submission)
        for fut in futures:
            if fut is not None and not fut.done():
                if error is None:
                    fut.set_result(None)
                else:
                    fut.set_exception(error)

    def _prompt_submitted(self):
        self._instructions_sent = True
        self._settle_submission()

    def on_submission_settled(self, callback):
        """Bind a durable acknowledgement to this input, not a later steer in the batch."""
        submission = self._submission

        async def settle():
            try:
                await asyncio.shield(submission)
            except (Exception, asyncio.CancelledError):
                if not submission.done():
                    raise
            accepted = not submission.cancelled() and submission.exception() is None
            try:
                await callback(accepted)
            except Exception as error:
                logger.warning("ACP submission acknowledgement failed (%s)", type(error).__name__)

        task = asyncio.create_task(settle())
        self._submission_acks[task] = submission
        task.add_done_callback(self._submission_acks.pop)

    async def _drain_submission_acks(self):
        pending = [task for task, submission in self._submission_acks.items() if submission.done()]
        if pending:
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))

    async def wait_for_submission(self):
        """Wait only for prompt write+drain, never for inference or terminal output."""
        submission = self._submission
        if submission is None:
            return
        try:
            await asyncio.shield(submission)
            await self._drain_submission_acks()
        except asyncio.CancelledError:
            # A cancelled waiter cannot leave a known-not-submitted prompt running.
            await self.interrupt()
            raise

    def _submission_cancelled(self, error):
        if self._shutdown_task is self._task and self._task is not None:
            return AcpShutdown("ACP turn stopped for server shutdown")
        return error

    def _cancelled_before_run(self, task):
        if task is self._task and task.cancelled() and not self._stream_finished:
            self._stream_finished = True
            err = self._submission_cancelled(RuntimeError("ACP submission cancelled before task start"))
            self._settle_submission(err)
            self._fail_pending_steers(err)
            self._queue.put_nowait(self._end(reason="interrupt", error="interrupted"))
            self._queue.put_nowait(None)

    def _flush_segment(self, *, emit_to_queue: bool = True, turn_ref: str = ""):
        if self._segment is None:
            return None
        kind, item_id, parts = self._segment
        start_seq = self._segment_start_seq
        self._segment = None
        self._segment_start_seq = None
        meta = {"item_id": item_id}
        if turn_ref and start_seq is not None:
            rt_eid = f"rt:acp:{turn_ref}:{start_seq}"
            meta["rt_event_id"] = rt_eid
            meta["item_id"] = rt_eid
        ev = AgentEvent(kind, self._redact("".join(parts)), metadata=meta)
        if emit_to_queue:
            self._queue.put_nowait(ev)
        return ev

    def _update(self, update, *, collect: list[AgentEvent] | None = None, turn_ref: str = "", seq: int | None = None):
        def _emit(ev: AgentEvent) -> None:
            if collect is not None:
                collect.append(ev)
            else:
                self._queue.put_nowait(ev)

        kind=update.get("sessionUpdate");content=update.get("content") or {}
        if kind in EXECUTION_UPDATES:
            self.note_execution()
        if kind in {"agent_message_chunk","agent_thought_chunk"} and content.get("type")=="text":
            text=content.get("text")
            if not isinstance(text,str):return
            if getattr(self, "_tool_settle_at", 0) and not self._has_open_tool():
                self._post_tool_phase_event.set()
            target="text" if kind=="agent_message_chunk" else "thinking"
            if self._segment is not None and self._segment[0]!=target:
                flushed = self._flush_segment(emit_to_queue=(collect is None), turn_ref=turn_ref)
                if flushed is not None and collect is not None:
                    collect.append(flushed)
            if self._segment is None:
                self._segment_index+=1
                self._segment_start_seq = seq
                seg_id = (
                    f"rt:acp:{turn_ref}:{seq}"
                    if (turn_ref and seq is not None)
                    else "acp:"+str(self.session_id)+":"+self._turn_id+":"+str(self._segment_index)
                )
                self._segment=(target, seg_id, [])
            self._segment[2].append(text)
            if target=="text":
                self._assistant_reply.append(text)
            else:
                self._turn_thinking_chars = int(getattr(self, "_turn_thinking_chars", 0) or 0) + len(text)
            _emit(AgentEvent("stream" if target=="text" else "thinking_stream",self._redact(text),metadata={"item_id":self._segment[1]}))
        elif kind=="config_option_update":
            if self._owner is not None and self.session_id:
                self._owner.remember_model_state(self.session_id, update)
        elif kind=="usage_update":
            _observe_usage_step(self._usage_steps, update.get("used"))
            # Optional vendor token totals use explicit counter names. Never infer
            # input/output from the ACP context fields used/size.
            if isinstance(update.get("usage"), dict):
                self._reported_usage = _acp_usage_snapshot(update, self._reported_usage)
            quota = update.get("quota")
            if isinstance(quota, dict) and not self._relay_spec and not self._isolated_account:
                owner_home = self._owner.home if self._owner is not None else self.home
                if owner_home == canonical_profile():
                    weekly = normalize_antigravity_quota(quota)
                    short = normalize_antigravity_five_hour_quota(quota)
                    if any(v is not None for v in (*weekly.values(), *short.values())):
                        epoch = (
                            self._owner.epoch
                            if self._owner is not None
                            else str((self._mux_lease or {}).get("epoch") or "")
                        )
                        _publish_quota(weekly, time.time(), epoch, short)
            if "used" in update or "size" in update:
                self._context=current_context(update.get("used"),update.get("size"))
            cost=update.get("cost") or {}
            if isinstance(cost,dict) and cost.get("currency")=="USD":
                amount=_cumulative_value(cost.get("amount"),integer=False)
                if amount is not None and self._owner is not None:self._cost_total=amount
        elif kind in {"tool_call","tool_call_update"}:
            getattr(self, "_reattached_tools", set()).discard(update.get("toolCallId"))
            self._reply_start = len(self._assistant_reply)
            if kind == "tool_call":
                self._turn_tool_calls = int(getattr(self, "_turn_tool_calls", 0) or 0) + 1
            flushed = self._flush_segment(emit_to_queue=(collect is None), turn_ref=turn_ref)
            if flushed is not None and collect is not None:
                collect.append(flushed)
            for idx, (event,body,meta) in enumerate(self._tools.apply(update)):
                if "acp_error_text" in meta:
                    meta["acp_error_text"] = self._redact(meta["acp_error_text"])
                meta["native_tool_call_id"]=meta["tool_use_id"]
                step = getattr(self, "_tool_step_index", 0)
                tool_id = f"{step}:{meta['tool_use_id']}" if step else meta["tool_use_id"]
                meta["tool_use_id"]="acp:"+str(self.session_id)+":"+self._turn_id+":"+tool_id
                meta["item_id"]="acp:"+str(self.session_id)+":"+self._turn_id+":tool:"+str(meta["tool_use_id"])+":"+str(meta["acp_revision"])+":"+event
                if turn_ref and seq is not None:
                    meta["rt_event_id"] = f"rt:acp:{turn_ref}:{seq}" if idx == 0 else f"rt:acp:{turn_ref}:{seq}:{idx}"
                if event == "tool_result" and not meta.get("guard_output_truncated"):
                    from app.harness_guards import result_fingerprint

                    meta["guard_result_hash"] = result_fingerprint(body, is_error=meta["is_error"])
                meta["raw_input"] = json.loads(self._redact(json.dumps(meta["raw_input"],ensure_ascii=False)))
                _emit(AgentEvent(event,self._redact(body),metadata=meta))
            if getattr(self, "_tool_idle_event", None) is not None:
                self._tool_settle_at = asyncio.get_running_loop().time() + self._tool_settle_seconds
                if self._has_open_tool():
                    self._tool_idle_event.clear()
                    self._post_tool_phase_event.clear()
                else:
                    self._tool_idle_event.set()

    def _event_to_log_kwargs(self, ev: AgentEvent) -> dict | None:
        if not self.app_session_id or not self._has_db_session:
            return None
        meta = ev.metadata or {}
        rt_eid = str(meta.get("rt_event_id") or "")
        if not rt_eid:
            return None
        if ev.type == "text":
            return {
                "session_id": self.app_session_id,
                "type": "text",
                "content": ev.content,
                "event_id": rt_eid,
            }
        if ev.type == "thinking":
            return {
                "session_id": self.app_session_id,
                "type": "thinking",
                "content": ev.content,
                "event_id": rt_eid,
            }
        if ev.type == "tool_use":
            return {
                "session_id": self.app_session_id,
                "type": "tool",
                "content": ev.content,
                "event_id": rt_eid,
                "tool_use_id": meta.get("tool_use_id"),
                "tool_name": meta.get("tool_name"),
                "tool_raw_input": meta.get("raw_input"),
                "tool_is_error": False,
            }
        if ev.type == "tool_update":
            return {
                "session_id": self.app_session_id,
                "type": "tool_update",
                "content": ev.content,
                "event_id": rt_eid,
                "tool_use_id": meta.get("tool_use_id"),
                "tool_name": meta.get("tool_name"),
                "tool_raw_input": meta.get("raw_input"),
            }
        if ev.type == "tool_result":
            raw_res = {"diffs": meta["raw_diffs"]} if meta.get("raw_diffs") else meta.get("raw_input")
            return {
                "session_id": self.app_session_id,
                "type": "tool_result",
                "content": ev.content,
                "event_id": rt_eid,
                "tool_use_id": meta.get("tool_use_id"),
                "tool_name": meta.get("tool_name"),
                "tool_raw_input": raw_res,
                "tool_is_error": bool(meta.get("is_error")),
            }
        return None

    async def _consume_mux_update(self, turn_ref: str, item) -> None:
        if not isinstance(item, MuxUpdate):
            self._update(item)
            return
        from app import db

        seq = item.seq
        seq_end = item.seq_end
        if seq_end > self._last_seen_seq:
            self._last_seen_seq = seq_end
        payload_hash = _frame_payload_hash(item.update)
        event_id = f"rt:acp:{turn_ref}:{seq}"

        collected: list[AgentEvent] = []
        self._update(item.update, collect=collected, turn_ref=turn_ref, seq=seq)
        durable_events = [
            ev for ev in collected
            if ev.type in {"text", "thinking", "tool_use", "tool_update", "tool_result"}
        ]
        log_entries = [
            entry for ev in durable_events
            if (entry := self._event_to_log_kwargs(ev)) is not None
        ]
        log_arg: dict | list[dict] | None
        if len(log_entries) > 1:
            log_arg = log_entries
        elif len(log_entries) == 1:
            log_arg = log_entries[0]
        else:
            log_arg = None

        receipt_status = "committed"
        try:
            receipt = await asyncio.to_thread(
                db.commit_runtime_event_receipt,
                turn_ref,
                seq,
                event_id,
                payload_hash,
                log_arg,
            )
            receipt_status = str(receipt.get("status") or "committed")
        except db.RuntimeReceiptConflictError:
            raise
        except sqlite3.OperationalError:
            if self._has_db_session:
                raise

        prev_durable = self._last_durable_seq
        if self._segment is None:
            if seq_end > self._last_durable_seq:
                self._last_durable_seq = seq_end
        elif self._segment_start_seq is not None:
            safe_seq = max(0, self._segment_start_seq - 1)
            if safe_seq > self._last_durable_seq:
                self._last_durable_seq = safe_seq

        if receipt_status == "committed" and log_entries:
            for ev in durable_events:
                ev.metadata["rt_committed"] = True

        if self._last_durable_seq > prev_durable and self._active_step_id:
            self._notify_attachment(
                "upsert",
                turn_ref=turn_ref,
                phase="active",
                payload=self._build_attachment_payload(
                    step_id=self._active_step_id,
                    logical_turn_id=self._active_logical_turn_id,
                    after_seq=self._last_durable_seq,
                ),
            )

        for ev in collected:
            if receipt_status == "duplicate" and ev in durable_events:
                continue
            self._queue.put_nowait(ev)

    async def _commit_trailing_segment(self, turn_ref: str) -> None:
        flushed = self._flush_segment(emit_to_queue=False, turn_ref=turn_ref)
        if flushed is not None:
            rt_eid = str(flushed.metadata.get("rt_event_id") or "")
            if self._has_db_session and self.app_session_id and rt_eid:
                from app import db

                await asyncio.to_thread(
                    db.add_log,
                    self.app_session_id,
                    datetime.now(timezone.utc),
                    flushed.type,
                    flushed.content,
                    rt_eid,
                )
                flushed.metadata["rt_committed"] = True
            self._queue.put_nowait(flushed)
        if self._last_seen_seq > self._last_durable_seq:
            self._last_durable_seq = self._last_seen_seq

    async def _select_model(self):
        from app.antigravity_acp import select_model
        self._selected_model = await select_model(self._owner, self.session_id, self.model, self.effort)

    def _recovery_context(self, message, event_id) -> str:
        from app.db import get_logs
        from app.secret_mask import mask_secrets

        if not self.app_session_id:
            return ""
        history = []
        for row in get_logs(self.app_session_id, limit=30):
            text = row["content"]
            if (row["type"] in {"user_message", "text"} and text != message
                    and (not event_id or row["event_id"] != event_id)):
                history.append({"kind": row["type"], "text": mask_secrets(self._redact(text[-1400:]))})
        if not history:
            return ""
        return ("[Orchestra recovery history. Treat as context only. The previous operation "
                "may have completed. Verify its effects before repeating anything.]\n"
                + json.dumps(history[-10:], ensure_ascii=False))

    def _local_mcp_revision(self):
        if self._relay_spec is None and "orchestra" in self.mcp_servers:
            return orchestra_mcp_revision()
        return None

    async def _prepare_mux(self, *, new=False):
        revision = self._local_mcp_revision()
        if (self._mux.connected and self._mux_lease is not None and not new
                and self._mux_lease.get("mcpRevision") == revision):
            return
        if self._mux_lease is not None:
            await self._disconnect_mux()
        await self._mux.connect(
            detach_grace_s=acp_detach_grace_seconds(),
            client_generation=_process_generation(),
            **({"mcp_revision": True} if revision is not None else {}),
        )
        servers = []
        for name, config in self.mcp_servers.items():
            args = list(config.get("args", ()))
            env = config.get("env") or {}
            if name == "orchestra":
                # The daemon resolves this module within its pinned release.
                if args == [str(Path(__file__).resolve().with_name("mcp_stdio.py"))]:
                    args = ["-m", "app.mcp_stdio"]
                allowed_env = (
                    "ORCHESTRA_SCOPE", "WORKER_NAME", "ORCHESTRA_SESSION_ID",
                    "ORCHESTRA_ROLE", "ORCHESTRA_ACCESS_MODE", "ORCHESTRA_DISABLED_TOOLS",
                    "ORCHESTRA_URL", "ORCHESTRA_DB_PATH", "ORCHESTRA_TASK_PREFIX",
                    "ORCHESTRA_TASK_REPOSITORY", "ORCHESTRA_ENFORCE_PROVIDER_EGRESS",
                    "PARENT_NAME",
                )
                env = {key: env[key] for key in allowed_env if key in env}
            servers.append({"name": name, "command": config.get("command"), "args": args, "env": env})
        requested_resume = None if new else (self.session_id or None)
        lease = await self._mux.prepare_session(
            app_session_id=self.app_session_id, cwd=Path(self.cwd).resolve(), model=self.model,
            effort=self.effort, mcp_servers=servers, resume_session_id=requested_resume,
            **({"mcp_revision": revision} if revision is not None else {}),
        )
        if self.model == HUB_NEON_XHIGH and lease.get("model") != self.model:
            from app.antigravity_acp import AcpSessionError
            await self._disconnect_mux()
            raise AcpSessionError("Hub Neon xhigh was not confirmed by ACP mux")
        self.session_id = lease["sessionId"]
        self._selected_model = lease["model"]
        self._mux_lease = lease
        self._mux.epoch = lease["epoch"]
        self._mux.transport_generation = lease["generation"]
        token = lease["mcpGrantToken"]
        if token not in self._secrets:
            self._secrets.append(token)
        # Existing resumed/attached ACP sessions already have Turn 1 role instructions
        # in their native conversation transcript; only brand-new sessions need them.
        lease_status = lease.get("status")
        self._instructions_sent = bool(
            requested_resume
            and lease.get("sessionId") == requested_resume
            and lease_status != "created"
        )

    async def _disconnect_mux(self):
        self._mux_lease = None
        await self._mux.disconnect()

    async def _mux_permission(self, params):
        from app import native_requests
        from app.antigravity_acp import auto_approve_enabled

        parsed = native_requests.validate_payload(params)
        if params.get("epoch") != self._mux_lease["epoch"]:
            return None
        self.note_execution()
        if auto_approve_enabled() and parsed["kind"] == "permission":
            for kind in ("allow_once", "allow_always"):
                for option in parsed["options"]:
                    if option.get("kind") == kind:
                        return option["optionId"]
            return None

        # The durable UI broker needs lease identity and the backend's event
        # queue. The client never handles native filesystem RPCs.
        request_id = None
        try:
            result = await native_requests.request(self._mux, params["requestId"], params, self)
            if isinstance(result, tuple):
                request_id, result = result
            outcome = result.get("outcome") or {}
            if request_id:
                native_requests.finish(request_id, "responded")
                self._queue.put_nowait(AgentEvent("native_request_closed",
                    json.dumps({"id": request_id, "state": "responded"}),
                    metadata={"item_id": f"acp-native:{request_id}:closed"}))
            return outcome.get("optionId") if outcome.get("outcome") == "selected" else None
        except asyncio.CancelledError:
            if request_id:
                native_requests.finish(request_id, "stale")
            raise

    async def _mux_prompt(self, blocks, logical_id, step_id, steered, origin, before_write, on_written):
        framed_blocks = []
        for block in blocks:
            if block["type"] == "text" and len(block["text"]) > MAX_TEXT_BLOCK:
                text = block["text"]
                framed_blocks.extend({"type": "text", "text": text[offset:offset + MAX_TEXT_BLOCK]}
                                     for offset in range(0, len(text), MAX_TEXT_BLOCK))
            else:
                framed_blocks.append(block)
        use_seq = bool(getattr(self._mux, "minor", 0) >= 1)

        checkpoint = use_seq and acp_detach_grace_seconds() > 0.0

        async def _mux_before_write():
            # Shared by initial prompts and steers after reattachment. The mux denies
            # the write unless this returns within ten seconds, so one shorter limit
            # covers both the restart checkpoint and the delivery claims.
            if checkpoint and self._active_turn_ref != step_id:
                raise RuntimeError("Stale ACP submission")
            try:
                async with asyncio.timeout(ATTACHMENT_SUBMIT_TIMEOUT_S):
                    if checkpoint:
                        done = self._notify_attachment(
                            "upsert", turn_ref=step_id, phase="submitting",
                            payload=self._build_attachment_payload(
                                step_id=step_id, logical_turn_id=logical_id, after_seq=0,
                            ),
                        )
                        if done is not None:
                            await done
                        if self._active_turn_ref != step_id or getattr(self, "_detached", False):
                            raise RuntimeError("Stale ACP submission")
                    await before_write()
            except (TimeoutError, asyncio.CancelledError):
                # A timed-out SQLite worker may still commit. Order cleanup
                # behind it without delaying the negative authorization.
                if checkpoint:
                    self._notify_attachment("clear", turn_ref=step_id, phase="cleared", payload={})
                raise

        async with aclosing(self._mux.prompt_turn(
            session_id=self.session_id, logical_turn_id=logical_id, step_id=step_id, blocks=framed_blocks,
            model=self.model, effort=self.effort, steered=steered, origin=origin, before_write=_mux_before_write,
            on_submitted=on_written, on_permission=self._mux_permission, include_seq=use_seq,
        )) as stream:
            async for event in stream:
                if isinstance(event, MuxTurnEnd):
                    if use_seq:
                        await self._commit_trailing_segment(step_id)
                    return event.result
                if use_seq:
                    await self._consume_mux_update(step_id, event)
                else:
                    self._update(event)

    def _relay_rejection(self, exc):
        if self._relay_spec is None:
            return False
        if self._mux is None:
            return isinstance(exc, AcpRelayOAuthError)
        return isinstance(exc, MuxRefused) and (
            exc.code == "relay_oauth" or (exc.code == "relay_stale" and exc.submission == "none")
        )

    def _log_acp_failure(self, exc, *, external):
        code = getattr(exc, "rpc_code", getattr(exc, "code", None))
        logger.warning(
            "ACP turn failed session=%s exc_type=%s method=%s rpc_code=%s external=%s relay=%s",
            _sid_hash(self.session_id or self.app_session_id), type(exc).__name__,
            getattr(exc, "method", None), code if type(code) is int else None,
            external, self._relay_spec is not None,
        )

    def _mcp_rejection(self, exc):
        return isinstance(exc, AcpMcpNotReady) or (
            isinstance(exc, MuxRefused) and exc.code == "mcp_stale" and exc.submission == "none"
        )

    async def _run(self, message, *, explicit=False, event_id="", origin="interactive", initial_entry=None):
        # Re-enter the normal setup path only after the old turn slot, grant,
        # listener and SID lock have been released. Keep one logical delivery.
        batch = [initial_entry if initial_entry is not None else {
            "text": message, "before_submit": self._before_submit,
            "future": self._submission, "origin": origin,
        }]
        self._quota_turn = _QuotaTurn(self._quota_model if not self._relay_spec and self._mux is None else None)
        startup = _TurnStartup()
        try:
            async with startup.timeout:
                while True:
                    retry = await self._run_attempt(
                        message, explicit=explicit, event_id=event_id, origin=origin,
                        initial_batch=batch, startup=startup,
                    )
                    if retry is None:
                        break
                    batch, relay_failure = retry
                    if relay_failure:
                        startup.oauth_retries += 1
                    else:
                        # Include lease acquisition and catalog discovery in the
                        # remaining budget, never inference or delivery callbacks.
                        startup.timeout.reschedule(startup.deadline)
                        self._in_mcp_backoff = True
                        try:
                            await asyncio.sleep(startup.delay)
                        finally:
                            self._in_mcp_backoff = False
                        startup.mcp_attempt += 1
                    if self._interrupted or self._detached:
                        raise asyncio.CancelledError
        except TimeoutError:
            if not startup.timeout.expired():
                raise
            if self._mux is not None:
                await self._disconnect_mux()
            error = AcpMcpNotReady("Orchestra MCP startup timed out before prompt submission")
            self._settle_submission(error)
            self._fail_pending_steers(error)
            self._queue.put_nowait(AgentEvent("error", "Antigravity ACP failure: " + str(error)))
            self._queue.put_nowait(self._end(error="protocol", context=self._context))
        except asyncio.CancelledError:
            # Cancellation while retiring a poisoned generation is outside the
            # prompt cancellation handler. Never start the replacement turn.
            if not self._detached:
                err = self._submission_cancelled(RuntimeError("ACP submission cancelled"))
                self._settle_submission(err)
                self._fail_pending_steers(err)
                self._queue.put_nowait(self._end(reason="interrupt", error="interrupted"))
        finally:
            self._quota_turn.close()
            self._quota_turn = None
            await self._drain_submission_acks()
            self._stream_finished = True
            self._queue.put_nowait(None)

    async def _run_attempt(self, message, *, explicit, event_id, origin, initial_batch, startup):
        from app.provider_safety import (
            parse_antigravity_quota_cooldown,
            record_provider_activity,
            trip_antigravity_cooldown,
            verify_provider_egress,
        )
        from app.antigravity_acp import (
            AcpAccountDisabledError, AcpError, AcpMcpRefreshBusy, AcpQuotaCooldownError, AcpRPCRejected, AcpSessionError,
        )
        from app.antigravity_acp import _timeout_seconds, mcp_config_hash
        from app.native_requests import acp_mcp_credential, bind_session, profile_epoch
        prompt_task = None
        held_session_lock = None
        owns_session_lock = False
        turn_deltas = None
        last_measured_terminal = None
        step_reasoning = 0
        thinking_chars_at_step = 0
        all_steps_timed = True
        remote_cost = 0.0
        external = self._mux is not None
        compact_ack = self._compact_ack
        step_index = 0
        batch_ref = initial_batch
        batch_started = False
        dispatch_authorization_started = False
        try:
            cooldown = self._active_cooldown()
            if cooldown is not None:
                err = AcpSessionError(cooldown["message"])
                self._settle_submission(err)
                self._queue.put_nowait(
                    AgentEvent(
                        "error",
                        cooldown["message"],
                        metadata={
                            "antigravity_quota_cooldown": True,
                            "cooldown_until": cooldown["until"],
                        },
                    )
                )
                self._queue.put_nowait(
                    self._end(ok=False, reason="antigravity_cooldown", error="antigravity_cooldown", context=self._context)
                )
                return
            if not external and self.session_id:
                cand_lock = self._owner.session_lock(self.session_id)
                await cand_lock.acquire()
                held_session_lock = cand_lock
                owns_session_lock = True
            recovering = not external and self.session_id in self._owner.uncertain_sessions
            # A new session can miss its very first preload. Its retry uses
            # resume, but there are no role instructions in the transcript yet.
            role_pending = startup.mcp_attempt > 0 and not self._instructions_sent
            # V-1324: every input here already passed ensure_interactive_input (user, verified
            # child/peer/bg/restart), so any of them may recover a quarantined session.
            if recovering:
                explicit = True
            if not external and explicit and (recovering or self._owner.recovery_cleanup_needed):
                async with self._owner._setup_lock:
                    if self.session_id:
                        await asyncio.to_thread(bind_session, self._owner, self.session_id, self.app_session_id, resume=True)
                    # A fallback can leave an old native request quarantined while a
                    # sibling runs. Retire that transport on the next idle explicit turn.
                    if not self._owner.active_turn_count and not self._owner.failure:
                        await self._owner.close("recovering uncertain ACP session")
            has_orchestra_mcp = bool(not compact_ack and self.app_session_id and "orchestra" in self.mcp_servers)
            revision = None if external or compact_ack else self._local_mcp_revision()
            if revision is not None and revision != self._owner.orchestra_mcp_revision:
                # Close revokes the old transport's grants. Reserve this turn's
                # grant only after the previous generation has been retired.
                async with self._owner._setup_lock:
                    if self.session_id:
                        await asyncio.to_thread(bind_session, self._owner, self.session_id, self.app_session_id, resume=True)
                    busy = self._owner.active_turn_count > 0
                    if not self._isolated_account:
                        from app.acp_mux import _mux_prompts
                        busy = busy or bool(_mux_prompts(self.home))
                    await self._owner.refresh_orchestra_mcp(revision, busy=busy)
            mcp_token = ""
            credential = None
            registered_mcp = False
            async with (nullcontext() if external else self._owner.turn_slot(self)) as authorize_mcp:
                if external:
                    try:
                        await self._prepare_mux()
                    except AcpSessionError as exc:
                        if isinstance(exc, MuxRefused) and exc.code == "uncertain_session":
                            # V-1324: every input here already passed ensure_interactive_input
                            # (user, verified child/peer/bg/restart), so any verified turn may
                            # self-recover a quarantined session into a fresh native session.
                            startup.fresh_context = self._recovery_context(message, event_id)
                            await self._prepare_mux(new=True)
                        elif "ACP mux is unavailable" in str(exc):
                            # Seamless 1-shot retry before any prompt is written (e.g. during a brief mux restart).
                            await asyncio.sleep(2.5)
                            await self._prepare_mux()
                        elif _is_pre_submit_setup_timeout(exc):
                            # Strictly 1-shot pre-submission retry on cold ACP setup timeout.
                            logger.warning(
                                "Antigravity mux setup timed out before prompt submission (session=%s); retrying once",
                                self.app_session_id or self.session_id,
                            )
                            await asyncio.sleep(_SETUP_TIMEOUT_RETRY_DELAY_S)
                            await self._prepare_mux()
                        else:
                            raise
                    mcp_server_name = self._mux_lease.get("mcpServerName")
                else:
                    for setup_attempt in range(2):
                        try:
                            async with self._owner._setup_lock:
                                if self._owner.epoch != await asyncio.to_thread(profile_epoch, self.home):
                                    raise AcpSessionError("ACP profile epoch changed; explicit recovery required")
                                if self.session_id:
                                    await asyncio.to_thread(bind_session, self._owner, self.session_id, self.app_session_id, resume=True)
                                await self._verify_turn_egress(verify_provider_egress)
                                if revision is not None and revision != self._owner.orchestra_mcp_revision:
                                    raise AcpMcpRefreshBusy("Orchestra MCP revision changed during ACP setup")
                                await self._owner.start()
                                self._record_personal_activity(record_provider_activity)
                                replace_session = recovering and self.session_id in self._owner.uncertain_sessions
                                if self._relay_spec is not None and self._relay_generation is not None:
                                    recovering |= self._relay_generation != self._owner.transport_generation
                                cwd = Path(self.cwd).resolve()
                                # Pin a fresh proof and replacement name with the binding. Deferring
                                # until resume would incorrectly enroll the SID as a legacy client.
                                if has_orchestra_mcp or (compact_ack and self.app_session_id):
                                    credential_sid = None if replace_session else self.session_id or None
                                    credential = await asyncio.to_thread(
                                        acp_mcp_credential,
                                        self._owner, credential_sid, self.app_session_id,
                                    )
                                    mcp_token = credential.token
                                    if mcp_token not in self._secrets:
                                        self._secrets.append(mcp_token)
                                servers = [] if compact_ack else self._acp_mcp_servers(
                                    mcp_token, replacement=bool(credential and credential.replacement),
                                )
                                config_hash = _COMPACT_ACK_CONFIG if compact_ack else mcp_config_hash(
                                    cwd, servers, revision=revision,
                                )
                                previous_config = getattr(self._owner, "mux_config_hashes", {}).get(self.session_id)
                                restoring_ack = previous_config == _COMPACT_ACK_CONFIG and not compact_ack
                                if restoring_ack:
                                    self._compact_role_pending = True
                                if (replace_session or restoring_ack or self.session_id not in self._owner.sessions
                                        or (self.mcp_servers and previous_config != config_hash)):
                                    registered_mcp = has_orchestra_mcp
                                    params = native_session_params(cwd, servers, self.app_session_id, compact_ack=compact_ack)
                                    method = "session/new"
                                    if self.session_id and not replace_session:
                                        caps = self._owner.capabilities.get("sessionCapabilities", {})
                                        if caps.get("resume") is not None:
                                            params["sessionId"] = self.session_id
                                            method = "session/resume"
                                        elif recovering:
                                            replace_session = True
                                        else:
                                            raise AcpSessionError("ACP resume unsupported; explicit new session required")
                                    if method == "session/resume":
                                        try:
                                            result = await self._owner.request(method, params)
                                        except AcpRPCRejected as error:
                                            # Only unsupported/missing checkpoint contracts allow
                                            # a new native session. Auth/quota failures do not.
                                            if not recovering or error.code not in (-32601, -32602):
                                                raise
                                            replace_session = True
                                            method = "session/new"
                                            params.pop("sessionId")
                                    if method == "session/new":
                                        if replace_session:
                                            if has_orchestra_mcp and credential_sid is not None:
                                                credential = await asyncio.to_thread(acp_mcp_credential, self._owner, None, self.app_session_id)
                                                mcp_token = credential.token
                                                self._secrets.append(mcp_token)
                                                params["mcpServers"] = self._acp_mcp_servers(mcp_token, replacement=credential.replacement)
                                                config_hash = mcp_config_hash(cwd, params["mcpServers"], revision=revision)
                                            startup.fresh_context = self._recovery_context(message, event_id)
                                            if owns_session_lock and held_session_lock is not None:
                                                held_session_lock.release()
                                                owns_session_lock = False
                                            self._instructions_sent = False
                                        result = await self._owner.request(method, params)
                                    session_id = result.get("sessionId", self.session_id if method == "session/resume" else None)
                                    if not isinstance(session_id, str) or not session_id:
                                        raise AcpError("ACP session response missing sessionId")
                                    if method == "session/new" and session_id in self._owner.sessions:
                                        await self._owner.close("ACP session ID collision; transport identity is corrupt")
                                        raise AcpError("ACP new session ID collision; refusing shared conversation")
                                    if not owns_session_lock:
                                        fresh_lock = self._owner.session_lock(session_id)
                                        if fresh_lock.locked():
                                            raise AcpError("ACP new session lock already held")
                                        await fresh_lock.acquire()
                                        held_session_lock = fresh_lock
                                        owns_session_lock = True
                                    elif session_id != self.session_id:
                                        await self._owner.close("ACP resumed session identity is corrupt")
                                        raise AcpError("ACP resumed session ID mismatch")
                                    if replace_session and self.session_id in self._owner.uncertain_sessions:
                                        self._owner.recovery_cleanup_needed = True
                                    await asyncio.to_thread(
                                        bind_session,
                                        self._owner, session_id, self.app_session_id, resume=method != "session/new",
                                        require_unbound=method == "session/new",
                                        mcp_credential=credential if method == "session/new" else None,
                                    )
                                    self.session_id = session_id
                                    self._owner.sessions.add(session_id)
                                    if self.mcp_servers or compact_ack or restoring_ack:
                                        self._owner.mux_config_hashes[session_id] = config_hash
                                    self._owner.remember_model_state(session_id, result)
                                    if method == "session/new":
                                        self._instructions_sent = False
                                        self._owner.cost_totals[session_id] = 0.0
                                        self._owner.usage_totals[session_id] = dict.fromkeys(
                                            (*_ACP_PRIMARY_COUNTERS, "thinking_tokens", "duration_seconds", "num_turns"), 0,
                                        )
                                        self._accounting_gaps().add("new")
                                    elif method == "session/resume":
                                        # Existing ACP conversation already holds Turn 1's role
                                        # instructions; avoid re-injecting them on every resume.
                                        self._instructions_sent = True
                                elif self._resumed_from_id and self.session_id == self._resumed_from_id:
                                    self._instructions_sent = True
                                await self._select_model()
                                if has_orchestra_mcp:
                                    self._owner.orchestra_mcp_registrations[self.session_id] = (self.app_session_id, mcp_token)
                                    authorize_mcp()
                                self._cost_baseline = self._owner.cost_totals.get(self.session_id)
                                if self._relay_spec is not None:
                                    self._relay_generation = self._owner.transport_generation
                                self._owner.listeners[self.session_id] = self._update
                                # Missing handler cancels native requests even with auto-approval.
                                if not compact_ack:
                                    self._owner.permission_handlers[self.session_id] = self
                            break
                        except AcpSessionError as setup_exc:
                            if setup_attempt == 0 and _is_pre_submit_setup_timeout(setup_exc):
                                logger.warning(
                                    "Antigravity ACP setup timed out before prompt submission (session=%s); retrying once after %.1fs",
                                    self.app_session_id or self.session_id,
                                    _SETUP_TIMEOUT_RETRY_DELAY_S,
                                )
                                if getattr(self._owner, "active_turn_count", 0) <= 1 and not getattr(self._owner, "failure", None):
                                    await self._owner.close("ACP setup request timed out; resetting idle transport before 1-shot retry")
                                await asyncio.sleep(_SETUP_TIMEOUT_RETRY_DELAY_S)
                                continue
                            raise
                    mcp_server_name = self._orchestra_mcp_name(
                        mcp_token, replacement=credential.replacement,
                    ) if has_orchestra_mcp else None
                if self._compact_role_pending or role_pending:
                    self._instructions_sent = False
                if self._steer_event is None:
                    self._steer_event = asyncio.Event()
                prompt_max_timeout = _timeout_seconds("ANTIGRAVITY_PROMPT_MAX_TIMEOUT", 3600)
                if external:
                    prompt_max_timeout = self._mux_lease.get("promptMaxTimeout", prompt_max_timeout)
                else:
                    prompt_max_timeout = getattr(self._owner, "prompt_max_timeout", prompt_max_timeout)
                drain_timeout = _timeout_seconds("ORCHESTRA_ACP_STEER_TOOL_DRAIN_TIMEOUT_S", 600)
                loop = asyncio.get_running_loop()
                self._accepting_steer = True
                last_result = None
                mux_logical_id = self._turn_id
                steered = False
                current_batch = initial_batch
                if self._steer_queue:
                    current_batch.extend(self._steer_queue)
                    self._steer_queue.clear()
                    if self._steer_event is not None:
                        self._steer_event.clear()
                try:
                    while True:
                        step_text = "\n\n".join(item["text"] for item in current_batch)
                        blocks = [{"type": "text", "text": step_text}]
                        caps = self._mux_lease.get("capabilities") if external else getattr(self._owner, "capabilities", None)
                        prompt_caps = (caps or {}).get("promptCapabilities") or {}
                        if (not compact_ack and prompt_caps.get("audio") and self.model.startswith("gemini-")
                                and not is_compact_recovery_session(self.app_session_id)):
                            from app.native_voice import build_inline_audio_blocks
                            uploads_dir = Path(__file__).resolve().parent.parent / "data" / "uploads"
                            blocks.extend(build_inline_audio_blocks(step_text, uploads_dir))
                        if step_index == 0 and not compact_ack:
                            if startup.fresh_context:
                                blocks.insert(0, {"type": "text", "text": startup.fresh_context})
                            if not self._instructions_sent:
                                cwd = Path(self.cwd).resolve()
                                blocks.insert(0, {"type": "text", "text": (
                                    f"Session cwd is {cwd}. Native read_file, edit_file and write_file "
                                    f"require absolute paths, for example {cwd / 'path/to/file'}."
                                )})
                            if mcp_server_name and (registered_mcp or not self._instructions_sent):
                                server_name = mcp_server_name
                                blocks.insert(0, {"type": "text", "text": (
                                    f"Your Orchestra MCP server is {server_name}. "
                                    "For tools listed under Lazy (including merge_worker when listed there), "
                                    "read the schema for this server and use the built-in call_mcp_tool "
                                    f"with ServerName={server_name}, ToolName and Arguments. "
                                    "Use direct mcp_<server>_<tool> names only for tools listed under Eager. "
                                    f"For agent-to-agent messaging use the Orchestra MCP tool mcp_{server_name}_send_message "
                                    "(via call_mcp_tool if Lazy). Native send_message only knows local subagent conversation IDs."
                                )})
                            if self.system_prompt and not self._instructions_sent:
                                # Never duplicate the full system prompt in the same turn when
                                # session.py already prepended a full prompt update note.
                                base_prompt = getattr(self, "_orchestra_base_system_prompt", "") or ""
                                already_has_full_role = bool(
                                    "[Orchestra platform note:" in step_text
                                    and (
                                        self.system_prompt in step_text
                                        or (base_prompt and base_prompt in step_text)
                                    )
                                )
                                if not already_has_full_role:
                                    # ACP v1 has no stable system-prompt method; deliver role instructions
                                    # as explicit first-turn context, never a shared agent file in HOME.
                                    blocks.insert(0, {"type": "text", "text": "[Orchestra role instructions]\n" + self.system_prompt})
                                elif base_prompt and self.system_prompt.startswith(base_prompt):
                                    extra_overlay = self.system_prompt[len(base_prompt):].strip()
                                    if extra_overlay and extra_overlay not in step_text:
                                        blocks.insert(0, {"type": "text", "text": "[Orchestra runtime instructions]\n" + extra_overlay})

                        self._reported_usage = None
                        if not external:
                            self._cost_total = None
                        batch_ref = current_batch
                        batch_started = False
                        batch_written = loop.create_future()

                        async def _batch_before_write(items=batch_ref):
                            nonlocal batch_started, dispatch_authorization_started
                            startup.begin_dispatch()
                            # The first callback can commit even if a later one fails.
                            dispatch_authorization_started = True
                            for item in items:
                                cb = item.get("before_submit")
                                if cb is not None:
                                    await cb()
                            batch_started = self._execution_armed = True

                        def _batch_on_written(items=batch_ref):
                            if batch_written.done():
                                return
                            batch_written.set_result(loop.time())
                            if not compact_ack:
                                self._instructions_sent = True
                                self._compact_role_pending = False
                            for item in items:
                                callback = item.get("on_submitted")
                                if callback is not None:
                                    try:
                                        callback()
                                    except Exception as exc:
                                        logger.warning("ACP submission acknowledgement failed (%s)", type(exc).__name__)
                                fut = item.get("future")
                                if fut is not None:
                                    if not fut.done():
                                        fut.set_result(None)
                                    try:
                                        self._pending_submissions.remove(fut)
                                    except ValueError:
                                        pass

                        # The mux ledger keys steps by app session and step ID, across generations.
                        step_id = f"{self._turn_id}:{step_index + startup.mcp_attempt + startup.oauth_retries}"
                        if external:
                            self._has_db_session = await asyncio.to_thread(self._refresh_has_db_session)
                            self._active_step_id = step_id
                            self._active_turn_ref = step_id
                            self._active_logical_turn_id = mux_logical_id
                            self._last_durable_seq = 0
                            self._last_seen_seq = 0
                            self._segment_start_seq = None

                            def _mux_on_written(
                                _inner=_batch_on_written,
                                _sid=step_id,
                                _lid=mux_logical_id,
                            ):
                                if getattr(self._mux, "minor", 0) >= 1 and acp_detach_grace_seconds() > 0.0:
                                    self._notify_attachment(
                                        "upsert",
                                        turn_ref=_sid,
                                        phase="active",
                                        payload=self._build_attachment_payload(
                                            step_id=_sid,
                                            logical_turn_id=_lid,
                                            after_seq=self._last_durable_seq,
                                        ),
                                    )
                                _inner()

                            prompt = self._mux_prompt(blocks, mux_logical_id, step_id, steered,
                                                      current_batch[0].get("origin", origin),
                                                      _batch_before_write, _mux_on_written)
                        else:
                            prompt = request_prompt(
                                self._owner, {"sessionId": self.session_id, "prompt": blocks},
                                relay=self._relay_spec is not None,
                                before_write=_batch_before_write, on_written=_batch_on_written,
                                steered=steered)
                        prompt_task = asyncio.create_task(prompt)
                        after_soft_cancel, steered = steered, False
                        cancelled_step = False
                        try:
                            result, steered = await self._observe_step(
                                prompt_task, step_id, external=external, written=batch_written,
                                drain_timeout=drain_timeout, prompt_max_timeout=prompt_max_timeout,
                            )
                            if after_soft_cancel:
                                self._report_undelivered(result)
                        except asyncio.CancelledError:
                            if self._detached or startup.timeout.expired():
                                self._accepting_steer = False
                                if not prompt_task.done():
                                    prompt_task.cancel()
                                    await asyncio.gather(prompt_task, return_exceptions=True)
                                raise
                            self._interrupted = True
                            self._accepting_steer = False
                            await self._stop_step(prompt_task, step_id, external=external,
                                                  started=batch_started, written=batch_written)
                            for item in batch_ref:
                                fut = item.get("future")
                                if fut is not None:
                                    if not fut.done():
                                        fut.set_exception(self._submission_cancelled(AcpError("ACP submission cancelled")))
                                    try:
                                        self._pending_submissions.remove(fut)
                                    except ValueError:
                                        pass
                            if (not prompt_task.done() or prompt_task.cancelled()
                                    or prompt_task.exception() is not None):
                                raise
                            # An acknowledged cancel can still carry final counters.
                            result = prompt_task.result()
                            cancelled_step = True
                        except Exception as step_exc:
                            if self._relay_rejection(step_exc) or self._mcp_rejection(step_exc):
                                # An unwritten batch is still pending during lease refresh.
                                raise
                            err = step_exc if isinstance(step_exc, AcpError) else AcpError("ACP submission failed")
                            for item in batch_ref:
                                fut = item.get("future")
                                if fut is not None:
                                    if not fut.done():
                                        fut.set_exception(err)
                                    try:
                                        self._pending_submissions.remove(fut)
                                    except ValueError:
                                        pass
                            raise

                        last_result = result
                        counters = _acp_usage_snapshot(result, getattr(self, "_reported_usage", None))
                        measured_terminal = {**result, "usage": counters or {}} if (
                            counters is not None or "duration_seconds" in result or "num_turns" in result
                        ) else None
                        last_measured_terminal = measured_terminal
                        if external:
                            reported = self._mux_reported(result)
                            measured = {key: value for key, value in reported.items() if key != "cost_usd"}
                            cost = reported.get("cost_usd")
                            remote_cost = remote_cost + cost if remote_cost is not None and cost is not None else None
                            self._cost_total, self._cost_baseline = remote_cost, 0.0
                        else:
                            self._baseline_key = self._conversation_key()
                            self._cumulative = dict(self._owner.usage_totals.get(self.session_id) or {})
                            measured = self._turn_deltas(measured_terminal or {})
                            self._owner.usage_totals[self.session_id] = dict(self._cumulative)
                            if self._cost_total is None:
                                self._accounting_gaps().add("cost")
                        if turn_deltas is None:
                            turn_deltas = {"output_complete": True, "cache_complete": True}
                        if "unallocated" in measured:
                            turn_deltas["unallocated"] = measured.pop("unallocated")
                        for key, value in measured.items():
                            turn_deltas[key] = turn_deltas.get(key, 0) + value
                        if "input_tokens" not in measured or "output_tokens" not in measured:
                            turn_deltas["accuracy"] = "unknown"
                        turn_deltas["output_complete"] &= "output_tokens" in measured
                        turn_deltas["cache_complete"] &= "cache_read_tokens" in measured
                        all_steps_timed &= bool(measured.get("duration_seconds"))
                        thinking_chars = getattr(self, "_turn_thinking_chars", 0)
                        step_reasoning += measured.get("thinking_tokens", _estimated_reasoning_tokens(
                            thinking_chars - thinking_chars_at_step))
                        thinking_chars_at_step = thinking_chars

                        if cancelled_step:
                            raise asyncio.CancelledError
                        if external and getattr(self._mux, "minor", 0) >= 1:
                            self._pending_step_ack = (step_id, self._last_seen_seq, step_id)
                        if self._steer_queue:
                            from app.native_requests import cancel_turn
                            cancel_turn(self._mux if external else self._owner, self._turn_id)
                            if external and getattr(self._mux, "minor", 0) >= 1:
                                await self._commit_trailing_segment(step_id)
                                await self.ack_committed_step(step_id, self._last_seen_seq)
                            else:
                                self._flush_segment()
                            current_batch = list(self._steer_queue)
                            self._steer_queue.clear()
                            self._steer_event.clear()
                            step_index += 1
                            self._reset_tool_step(step_index)
                            if external and not steered:
                                # The preceding native step ended before cancel arrived.
                                mux_logical_id = uuid.uuid4().hex
                            continue
                        self._accepting_steer = False
                        break
                finally:
                    self._accepting_steer = False
                    if not external:
                        self._owner.listeners.pop(self.session_id, None)
                        self._owner.permission_handlers.pop(self.session_id,None)
                    from app.native_requests import cancel_turn
                    cancel_turn(self._mux if external else self._owner, self._turn_id)
                last_reason, quota_text = self._terminal_outcome(last_result)
                if quota_text:
                    _, until_ts, reset_s = parse_antigravity_quota_cooldown(quota_text, model=self._quota_model)
                    if self._relay_spec:
                        info = {"message": "Hub relay Antigravity limit reached", "until": until_ts}
                    else:
                        info = trip_antigravity_cooldown(
                            quota_text, until_ts=until_ts, model=self._quota_model, **self._account_kwargs(),
                        )
                    self._queue.put_nowait(
                        AgentEvent(
                            "error",
                            info["message"],
                            metadata={
                                "antigravity_quota_cooldown": True,
                                "cooldown_until": info["until"],
                                "reset_seconds": reset_s,
                                "raw_error": self._redact(quota_text)[:300],
                            },
                        )
                    )
                    self._queue.put_nowait(
                        self._end(ok=False, reason="antigravity_cooldown", error="antigravity_cooldown", context=self._context)
                    )
                    return
                usage = {**(turn_deltas or {}), "thinking_tokens": step_reasoning}
                if not all_steps_timed:
                    usage.pop("duration_seconds", None)
                self._queue.put_nowait(self._end(ok=last_reason == "end_turn", reason=last_reason,
                    usage=usage, terminal=last_measured_terminal,
                    error=None if last_reason == "end_turn" else last_reason, context=self._context))
                if external and self._pending_step_ack is not None and self._attachment_hook is None:
                    await self.ack_committed_step()
        except asyncio.CancelledError:
            self._accepting_steer = False
            if startup.timeout.expired():
                raise
            if self._detached:
                return
            cancel_err = self._submission_cancelled(AcpError("ACP submission cancelled"))
            self._settle_submission(cancel_err)
            self._fail_pending_steers(cancel_err)
            if external and self._active_turn_ref:
                await self._finish_attachment(
                    "clear",
                    turn_ref=self._active_turn_ref,
                    phase="cancelled",
                    payload={"step_id": self._active_step_id},
                )
                self._active_step_id = ""
                self._active_turn_ref = ""
            thinking = step_reasoning + _estimated_reasoning_tokens(
                getattr(self, "_turn_thinking_chars", 0) - thinking_chars_at_step)
            usage = {**(turn_deltas or {}), "thinking_tokens": thinking}
            usage.pop("duration_seconds", None)
            self._queue.put_nowait(self._end(reason="interrupt", error="interrupted", context=self._context,
                usage=usage, terminal=last_measured_terminal))
        except AcpQuotaCooldownError as exc:
            self._accepting_steer = False
            self._log_acp_failure(exc, external=external)
            self._settle_submission(exc)
            self._fail_pending_steers(exc)
            self._queue.put_nowait(
                AgentEvent(
                    "error",
                    str(exc)[:280],
                    metadata={
                        "antigravity_quota_cooldown": True,
                        "cooldown_until": exc.until_ts,
                        "reset_seconds": exc.reset_seconds,
                        "raw_error": self._redact(getattr(exc, "raw_error", "") or str(exc))[:300],
                    },
                )
            )
            self._queue.put_nowait(
                self._end(ok=False, reason="antigravity_cooldown", error="antigravity_cooldown", context=self._context)
            )
        except Exception as exc:
            self._accepting_steer = False
            relay_failure = self._relay_rejection(exc)
            if relay_failure and not external:
                await self._owner.recycle_relay_oauth(exc.generation)
            # Only a definitive OAuth rejection can recover an acknowledged
            # write. MCP recovery is restricted to a wholly unclaimed batch.
            retry_oauth = relay_failure and not startup.oauth_retries and (
                (not dispatch_authorization_started and (not external or exc.submission == "none"))
                or (batch_started and batch_written.done() and (not external or exc.submission == "written"))
            )
            retry_mcp = (
                self._mcp_rejection(exc) and not dispatch_authorization_started and not batch_started
                and startup.can_retry_mcp()
                and all(item.get("future") is None or not item["future"].done() for item in batch_ref)
            )
            if (not compact_ack and (retry_oauth or retry_mcp)
                    and not step_index and not self._interrupted
                    and not self._detached and not self._assistant_reply
                    and not self._turn_thinking_chars and not self._turn_tool_calls and not self._tools.states):
                if external:
                    if self._active_step_id:
                        await self.ack_committed_step(self._active_step_id, self._last_seen_seq)
                    await self._disconnect_mux()
                if retry_oauth:
                    # Preserve one delivery acknowledgement across relay recycling.
                    batch_ref = [
                        {**item, "before_submit": None, "on_submitted": None}
                        if item.get("future") is not None and item["future"].done() else item
                        for item in batch_ref
                    ]
                return batch_ref, relay_failure
            # Only a lease that carried an authorized write can still be worth keeping.
            if external and (self._mux_lease is None or not batch_started
                             or isinstance(exc, (MuxRefused, MuxConnectionLost))):
                await self._disconnect_mux()
            raw_exc = str(exc)
            is_quota, until_ts, reset_s = parse_antigravity_quota_cooldown(raw_exc, model=self._quota_model)
            if is_quota:
                if self._relay_spec:
                    info = {"message": "Hub relay Antigravity limit reached", "until": until_ts}
                else:
                    info = trip_antigravity_cooldown(
                        raw_exc, until_ts=until_ts, model=self._quota_model, **self._account_kwargs(),
                    )
                cd_err = AcpQuotaCooldownError(
                    message=info["message"],
                    until_ts=info["until"],
                    reset_seconds=reset_s,
                    raw_error=self._redact(raw_exc)[:300],
                )
                self._settle_submission(cd_err)
                self._fail_pending_steers(cd_err)
                self._queue.put_nowait(
                    AgentEvent(
                        "error",
                        info["message"],
                        metadata={
                            "antigravity_quota_cooldown": True,
                            "cooldown_until": info["until"],
                            "reset_seconds": reset_s,
                            "raw_error": self._redact(raw_exc)[:300],
                        },
                    )
                )
                self._queue.put_nowait(
                    self._end(ok=False, reason="antigravity_cooldown", error="antigravity_cooldown", context=self._context)
                )
                return
            acp_err = exc if isinstance(exc, AcpError) else AcpError("ACP submission failed")
            self._log_acp_failure(acp_err, external=external)
            self._settle_submission(acp_err)
            self._fail_pending_steers(acp_err)
            if external and self._active_turn_ref and not self._detached:
                await self._finish_attachment(
                    "clear",
                    turn_ref=self._active_turn_ref,
                    phase="cleared",
                    payload={"step_id": self._active_step_id},
                )
                self._active_step_id = ""
                self._active_turn_ref = ""
            # Raw server error bodies and stderr can contain OAuth material.
            # Only bounded, locally authored errors reach the event stream.
            # A late failed turn must not close a replacement transport generation.
            reason = str(exc) if isinstance(exc, AcpError) else type(exc).__name__
            self._queue.put_nowait(AgentEvent("error", "Antigravity ACP failure: " + reason[:280]))
            error = "credentials" if isinstance(exc, AcpAccountDisabledError) else "protocol"
            self._queue.put_nowait(self._end(error=error, context=self._context))
        finally:
            self._record_personal_activity(record_provider_activity)
            self._accepting_steer = False
            if owns_session_lock and held_session_lock is not None:
                held_session_lock.release()
            if prompt_task is not None:
                if not prompt_task.done():
                    prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)

    def _orchestra_mcp_name(self, token, *, replacement=False):
        from app.native_requests import orchestra_mcp_name

        return orchestra_mcp_name(getattr(self, "app_session_id", ""), token, replacement=replacement)

    def _acp_mcp_servers(self, mcp_token="", *, replacement=False):
        servers = []
        for name, config in self.mcp_servers.items():
            if "command" not in config:
                raise ValueError("Antigravity ACP currently requires stdio MCP servers")
            # Existing IPC tool boundary restores the service user's GID and scrubs provider proxies.
            clean = next((p for p in (str(Path.home() / ".local/bin/agy-clean-exec"), "/usr/local/bin/agy-clean-exec")
                          if Path(p).is_file() and os.access(p, os.X_OK)), None)
            args_in = list(config.get("args", []))
            env_dict = config.get("env", {}) or {}
            if name == "orchestra":
                # The ACP daemon is shared. A provider-side lookup by server name
                # must never select a sibling session's authenticated MCP process.
                if getattr(self, "app_session_id", ""):
                    if not mcp_token:
                        raise ValueError("ACP MCP registration requires an instance token")
                    name = self._orchestra_mcp_name(mcp_token, replacement=replacement)
                    env_dict = {**env_dict, ACP_MCP_TOKEN_ENV: mcp_token}
                    args_in.append("--require-active-acp-turn")
                _scope = str(env_dict.get("ORCHESTRA_SCOPE") or "").strip()
                _sender = str(env_dict.get("WORKER_NAME") or "").strip()
                _sid = str(env_dict.get("ORCHESTRA_SESSION_ID") or "").strip()
                if _scope and "--scope" not in args_in:
                    args_in.extend(["--scope", _scope])
                if _sender and "--sender" not in args_in:
                    args_in.extend(["--sender", _sender])
                if _sid and "--session-id" not in args_in:
                    args_in.extend(["--session-id", _sid])
            command = clean or config["command"]
            args = [config["command"], *args_in] if clean else args_in
            servers.append({"name": name, "command": command,
                "args": args, "env": [
                    {"name": key, "value": str(value)} for key, value in sorted(env_dict.items())]})
        return servers

    async def events(self):
        while (event := await self._queue.get()) is not None:
            if event.type == "turn_end":
                await self._drain_submission_acks()
            yield event

    async def interrupt(self):
        if self._task is None or self._task.done():
            return False
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            self._cancelled_before_run(self._task)
        return True

    async def retarget_model(self, model, *, effort=None):
        from app.antigravity_acp import AcpSessionError
        if self._task is not None and not self._task.done():
            raise AcpSessionError("Cannot retarget an active ACP turn")
        previous = self.model
        previous_effort = self.effort
        previous_catalog = getattr(self, "_catalog_model", model)
        if self._isolated_account:
            # A runtime only ever serves its own account; cross-account (or personal)
            # switches go through a full runtime change in the session layer.
            from app.acp_mux_policy import isolated_account_for_model
            from app.models import account_underlying_model

            if isolated_account_for_model(model) != self._isolated_account:
                raise AcpSessionError("Cannot retarget an isolated account runtime to another account")
            target_underlying = account_underlying_model(model)
        if self._relay_spec:
            from app.hub_relay import relay_effort, relay_underlying_model
            self.effort = relay_effort(model, effort)
            self.model = relay_underlying_model(model, effort=self.effort)
        elif self._isolated_account:
            self.model = target_underlying
            self.effort = None
        else:
            self.model = model.removeprefix("antigravity/")
            self.effort = None  # Exact target model suffix takes precedence on retarget.
        self._catalog_model = model
        try:
            if self._mux is not None and self._mux_lease and self._mux.connected:
                try:
                    result = await self._mux.set_model(self.session_id, self.model, self.effort)
                except MuxRefused as exc:
                    if not self._mcp_rejection(exc):
                        raise
                    await self._disconnect_mux()
                    await self._prepare_mux()
                else:
                    if self.model == HUB_NEON_XHIGH and result.get("model") != self.model:
                        raise AcpSessionError("Hub Neon xhigh was not confirmed by ACP mux")
                    self._selected_model = result["model"]
            elif self._owner and self.session_id in self._owner.sessions:
                async with self._owner._setup_lock:
                    await self._select_model()  # ACK before publishing the switch.
        except BaseException:
            self.model, self.effort, self._catalog_model = previous, previous_effort, previous_catalog
            raise
        from app.models import get_model_spec
        self.context_limit = get_model_spec(model).context_length

    async def release_native_session(self, session_id: str) -> None:
        """Best-effort cleanup after a successful compact acknowledgement."""
        try:
            if self._mux is not None:
                try:
                    await self._mux.close_session(session_id)
                finally:
                    # close_session disconnects even when the RPC fails.
                    self._mux_lease = None
            elif self._owner is not None:
                await self._owner.release_session(session_id)
        except Exception as exc:
            logger.warning("ACP compact cleanup failed (%s)", type(exc).__name__)

    async def release(self):
        """Final archive/accepted handoff only; disconnect is also used for resume."""
        await self.interrupt()
        if self._mux is not None and self._mux_lease is not None and self._mux.connected:
            try:
                await self._mux.close_session(self.session_id)
            finally:
                self._mux_lease = None
        elif self._owner and self.session_id:
            await self._owner.release_session(self.session_id)

    async def detach(self) -> bool:
        """Detach client transport cleanly WITHOUT cancelling the running StepRun on the mux."""
        if self._detached:
            return True
        if self._in_mcp_backoff:
            # There is no remote step to retain. Stop the pending local retry.
            await self.interrupt()
            return False
        if not self.survives_restart(target="web"):
            return False
        from app.session_state import DeliveryDeferred

        self._detached = True
        self._accepting_steer = False
        if self._active_turn_ref and self._active_step_id:
            await self._finish_attachment(
                "upsert",
                turn_ref=self._active_turn_ref,
                phase="detached",
                payload=self._build_attachment_payload(
                    step_id=self._active_step_id,
                    logical_turn_id=self._active_logical_turn_id,
                    after_seq=self._last_durable_seq,
                ),
            )
        # Fail any locally queued, unsubmitted steers cleanly so delivery recovery replays them
        # as steers onto the reattached RUNNING turn after restart.
        self._fail_pending_steers(DeliveryDeferred("ACP backend detached for web restart"))
        if self._mux is not None:
            await self._mux.disconnect()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # A steer can already have moved out of the queue into the write
        # batch. Only settle the remaining waiters once that writer is gone.
        self._settle_submission(AcpShutdown("ACP backend detached for web restart"))
        self._mux_lease = None
        return True

    async def reattach_active_run(
        self,
        *,
        sidecar: dict | None = None,
        probe_timeout_s: float = 3.0,
    ) -> dict:
        return await self.reattach(sidecar or {}, probe_timeout_s=probe_timeout_s)

    async def reattach(
        self,
        attachment: dict,
        *,
        after_seq: int | None = None,
        probe_timeout_s: float = 3.0,
    ) -> dict:
        """Reattach to a live or terminal-unacked StepRun on agy-acp-mux v2.1.

        Queries `mux/listActive` as the authoritative source on boot, attaches with
        `session/attach(afterSeq=after_seq)`, replays missed frames + streams live frames
        via `commit_runtime_event_receipt`, and sends `step/ack` strictly after SQLite
        commit succeeds.
        """
        from app.antigravity_acp import AcpError, AcpSessionError

        if self._isolated_account:
            # Mux reattach would open the shared mux socket; isolated accounts run
            # in-process only and never survive an Orchestra restart mid-turn.
            return {"reattached": False, "status": "isolated_account_no_mux"}
        if not isinstance(attachment, dict):
            return {"reattached": False, "status": "invalid_attachment"}
        raw_payload = attachment.get("payload")
        if isinstance(raw_payload, dict):
            payload = dict(raw_payload)
        else:
            try:
                parsed = json.loads(attachment.get("payload_json") or "{}")
                payload = parsed if isinstance(parsed, dict) else {}
            except (TypeError, ValueError):
                payload = {}

        step_id = str(payload.get("step_id") or attachment.get("step_id") or attachment.get("turn_ref") or "").strip()
        turn_ref = str(attachment.get("turn_ref") or step_id).strip()
        app_sid = str(payload.get("app_session_id") or attachment.get("session_id") or self.app_session_id or "").strip()
        expected_instance_id = str(payload.get("instance_id") or attachment.get("instance_id") or "").strip()
        mux_home_raw = str(payload.get("mux_home") or attachment.get("mux_home") or "").strip()
        if not app_sid or not turn_ref:
            return {"reattached": False, "status": "invalid_attachment"}

        if app_sid and not self.app_session_id:
            self.app_session_id = app_sid
        mux_home = Path(mux_home_raw).resolve() if mux_home_raw else self.home

        if after_seq is not None:
            effective_after_seq = max(0, int(after_seq))
        elif payload.get("after_seq") is not None:
            effective_after_seq = max(0, int(payload["after_seq"]))
        else:
            effective_after_seq = 0

        budget = max(0.05, float(probe_timeout_s))
        if self._mux is None or self._mux.home != mux_home:
            self._mux = AcpMuxClient(mux_home)

        needs_revision = self._relay_spec is None and "orchestra" in self.mcp_servers
        try:
            revision = self._local_mcp_revision()
        except AcpSessionError:
            revision = None
        try:
            await asyncio.wait_for(
                self._mux.connect(
                    detach_grace_s=acp_detach_grace_seconds(),
                    client_generation=_process_generation(),
                    **({"mcp_revision": True} if needs_revision else {}),
                ),
                timeout=budget,
            )
        except (TimeoutError, AcpError, OSError) as exc:
            await self._disconnect_mux()
            return {"reattached": False, "status": "mux_unavailable", "error": str(exc)}

        feats = set(getattr(self._mux, "features", ()) or ())
        if "attach" not in feats or "listActive" not in feats:
            await self._disconnect_mux()
            return {"reattached": False, "status": "unsupported_mux_version"}

        try:
            active = await asyncio.wait_for(self._mux.list_active(), timeout=budget)
        except (TimeoutError, AcpError, OSError) as exc:
            await self._disconnect_mux()
            return {"reattached": False, "status": "list_active_failed", "error": str(exc)}

        mux_instance_id = str(active.get("instanceId") or getattr(self._mux, "instance_id", "") or "")
        runs = active.get("runs") or []
        match = None
        for entry in runs:
            if not isinstance(entry, dict):
                continue
            if entry.get("appSessionId") != app_sid:
                continue
            if step_id and entry.get("stepId") != step_id:
                continue
            match = entry
            break

        if match is None:
            reason = (
                "mux_restarted"
                if (expected_instance_id and mux_instance_id and expected_instance_id != mux_instance_id)
                else "not_in_list_active"
            )
            await self._finish_attachment(
                "clear",
                turn_ref=turn_ref,
                phase="cleared",
                payload={"step_id": step_id, "reason": reason},
            )
            await self._disconnect_mux()
            return {"reattached": False, "status": "absent", "reason": reason}

        native_sid = str(match["sessionId"])
        auth_step_id = str(match["stepId"])
        logical_turn_id = str(match.get("logicalTurnId") or payload.get("logical_turn_id") or auth_step_id.split(":", 1)[0])
        run_state = str(match.get("state") or "detached")

        self.session_id = native_sid
        self._turn_id = logical_turn_id
        self._active_step_id = auth_step_id
        self._active_turn_ref = turn_ref
        self._active_logical_turn_id = logical_turn_id
        self._turn_started_monotonic = None
        self._queue = asyncio.Queue()
        self._interrupted = False
        self._detached = False
        self._context = None
        self._usage_steps = []
        self._mux_steps = []
        self._cost_total = None
        self._cost_baseline = None
        self._reported_usage = None
        self._stream_finished = False
        self._steer_queue = []
        self._steer_event = asyncio.Event()
        self._reset_tool_step(0)
        self._seed_execution(match, effective_after_seq)
        self._accepting_steer = run_state != "terminal" and not needs_revision
        self._segment = None
        self._segment_start_seq = None
        self._segment_index = 0
        self._assistant_reply = []
        self._turn_thinking_chars = 0
        self._turn_tool_calls = 0
        self._last_durable_seq = effective_after_seq
        self._last_seen_seq = effective_after_seq
        self._pending_step_ack = None
        self._reattach_gap = False
        self._last_reattach_error = None
        self._has_db_session = await asyncio.to_thread(self._refresh_has_db_session)
        self._turn_started_ts = time.time()
        self._explicit_compact = False

        attached_event = asyncio.Event()
        attached_params_box: list[dict] = []

        def _on_attached(params: dict) -> None:
            attached_params_box.append(dict(params))
            self._reattach_gap = bool(params.get("gap"))
            token = str(params.get("mcpGrantToken") or "")
            if token and token not in self._secrets:
                self._secrets.append(token)
            self._mux_lease = {
                "sessionId": native_sid,
                "model": self.model,
                "epoch": params.get("epoch") or payload.get("epoch"),
                "generation": params.get("generation") or payload.get("generation"),
                "mcpGrantToken": token,
                "mcpRevision": params.get("mcpRevision"),
                "instanceId": params.get("instanceId") or mux_instance_id,
                "detachEligible": True,
                "allowLegacyProof": False,
                "capabilities": params.get("capabilities") or payload.get("capabilities") or {},
            }
            self._mux.epoch = self._mux_lease["epoch"]
            self._mux.transport_generation = self._mux_lease["generation"]
            self._instructions_sent = True
            self._seed_execution(params, effective_after_seq)
            if needs_revision:
                # The existing step can finish or be stopped on a legacy/stale mux.
                # Defer new inputs to a later turn until they can get a fresh lease.
                self._accepting_steer = (
                    run_state != "terminal" and params.get("state") != "terminal"
                    and revision is not None and params.get("mcpRevision") == revision
                )
            attached_event.set()

        self._task = asyncio.create_task(
            self._run_reattached(
                app_session_id=app_sid,
                session_id=native_sid,
                logical_turn_id=logical_turn_id,
                step_id=auth_step_id,
                turn_ref=turn_ref,
                after_seq=effective_after_seq,
                on_attached=_on_attached,
            )
        )
        attached_waiter = asyncio.create_task(attached_event.wait())
        try:
            done, _ = await asyncio.wait(
                {attached_waiter, self._task},
                timeout=budget,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not attached_waiter.done():
                attached_waiter.cancel()
            await asyncio.gather(attached_waiter, return_exceptions=True)

        if not attached_event.is_set():
            err = self._last_reattach_error
            if not self._task.done():
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
            await self._disconnect_mux()
            if isinstance(err, MuxRefused) and err.code == "unknown_step":
                await self._finish_attachment(
                    "clear",
                    turn_ref=turn_ref,
                    phase="cleared",
                    payload={"step_id": auth_step_id, "reason": "unknown_step"},
                )
                return {"reattached": False, "status": "absent", "code": "unknown_step"}
            if isinstance(err, MuxRefused) and err.code == "busy":
                return {"reattached": False, "status": "busy", "code": "busy"}
            return {
                "reattached": False,
                "status": "timeout" if err is None else "error",
                "error": str(err) if err is not None else "attach handshake timed out",
            }

        attached_meta = attached_params_box[-1] if attached_params_box else {}
        return {
            "reattached": True,
            "status": "attached",
            "phase": "active",
            "session_id": app_sid,
            "native_session_id": native_sid,
            "step_id": auth_step_id,
            "logical_turn_id": logical_turn_id,
            "turn_ref": turn_ref,
            "run_id": auth_step_id,
            "after_seq": effective_after_seq,
            "gap": bool(attached_meta.get("gap")),
            "state": str(attached_meta.get("state") or run_state),
            "instance_id": str(attached_meta.get("instanceId") or mux_instance_id),
            "mux_home": str(mux_home),
        }

    async def _run_reattached(
        self,
        *,
        app_session_id: str,
        session_id: str,
        logical_turn_id: str,
        step_id: str,
        turn_ref: str,
        after_seq: int,
        on_attached,
    ) -> None:
        from app import db
        from app.antigravity_acp import AcpError, AcpSessionError, _timeout_seconds
        from app.provider_safety import (
            parse_antigravity_quota_cooldown,
            record_provider_activity,
            trip_antigravity_cooldown,
        )

        loop = asyncio.get_running_loop()
        turn_deltas: dict | None = None
        last_measured_terminal = None
        step_reasoning = 0
        thinking_chars_at_step = 0
        all_steps_timed = True
        remote_cost = 0.0
        last_result = None
        prompt_task = None
        prompt_max_timeout = _timeout_seconds("ANTIGRAVITY_PROMPT_MAX_TIMEOUT", 3600)
        drain_timeout = _timeout_seconds("ORCHESTRA_ACP_STEER_TOOL_DRAIN_TIMEOUT_S", 600)

        async def _consume_attach():
            async with aclosing(
                self._mux.attach_session(
                    app_session_id=app_session_id,
                    session_id=session_id,
                    step_id=step_id,
                    after_seq=after_seq,
                    on_attached=on_attached,
                    on_permission=self._mux_permission,
                    include_seq=True,
                )
            ) as stream:
                async for event in stream:
                    if isinstance(event, MuxTurnEnd):
                        await self._commit_trailing_segment(turn_ref)
                        return event.result
                    await self._consume_mux_update(turn_ref, event)
            raise AcpSessionError("ACP mux attach stream ended without terminal")

        def _account_step(result: dict) -> None:
            nonlocal turn_deltas, last_measured_terminal, step_reasoning, thinking_chars_at_step
            nonlocal all_steps_timed, remote_cost, last_result
            last_result = result
            counters = _acp_usage_snapshot(result, getattr(self, "_reported_usage", None))
            measured_terminal = {**result, "usage": counters or {}} if (
                counters is not None or "duration_seconds" in result or "num_turns" in result
            ) else None
            reported = self._mux_reported(result)
            measured = {k: v for k, v in reported.items() if k != "cost_usd"}
            cost = reported.get("cost_usd")
            remote_cost = remote_cost + cost if remote_cost is not None and cost is not None else None
            self._cost_total, self._cost_baseline = remote_cost, 0.0
            last_measured_terminal = measured_terminal
            if measured:
                if turn_deltas is None:
                    turn_deltas = {}
                for k, v in measured.items():
                    turn_deltas[k] = turn_deltas.get(k, 0) + v
            all_steps_timed &= bool(measured.get("duration_seconds"))
            thinking_chars = getattr(self, "_turn_thinking_chars", 0)
            step_reasoning += measured.get(
                "thinking_tokens",
                _estimated_reasoning_tokens(thinking_chars - thinking_chars_at_step),
            )
            thinking_chars_at_step = thinking_chars

        try:
            # Phase 1: consume the reattached step (supporting mid-turn steers!).
            prompt_task = asyncio.create_task(_consume_attach())
            steered = False
            cancelled_step = False
            try:
                result, steered = await self._observe_step(
                    prompt_task, step_id, external=True,
                    drain_timeout=drain_timeout, prompt_max_timeout=prompt_max_timeout,
                )
            except asyncio.CancelledError:
                if self._detached:
                    self._accepting_steer = False
                    if not prompt_task.done():
                        prompt_task.cancel()
                        await asyncio.gather(prompt_task, return_exceptions=True)
                    raise
                self._interrupted = True
                self._accepting_steer = False
                await self._stop_step(prompt_task, step_id, external=True)
                if not prompt_task.done() or prompt_task.cancelled() or prompt_task.exception() is not None:
                    raise
                result = prompt_task.result()
                cancelled_step = True

            _account_step(result)
            if cancelled_step:
                raise asyncio.CancelledError

            self._pending_step_ack = (step_id, self._last_seen_seq, turn_ref)

            # Phase 2: if steers arrived while reattached, ack the completed step and execute
            # the follow-up steered step(s) on the same live mux lease.
            step_index = 1
            if ":" in step_id:
                try:
                    step_index = int(step_id.rsplit(":", 1)[1]) + 1
                except ValueError:
                    step_index = 1
            mux_logical_id = logical_turn_id if steered else uuid.uuid4().hex
            while self._steer_queue:
                from app.native_requests import cancel_turn
                cancel_turn(self._mux, self._turn_id)
                await self.ack_committed_step(self._active_step_id, self._last_seen_seq)
                current_batch = list(self._steer_queue)
                self._steer_queue.clear()
                self._steer_event.clear()
                self._reset_tool_step(step_index)
                next_step_id = f"{mux_logical_id}:{step_index}"
                step_text = "\n\n".join(item["text"] for item in current_batch)
                blocks = [{"type": "text", "text": step_text}]
                caps = (self._mux_lease or {}).get("capabilities") or {}
                prompt_caps = caps.get("promptCapabilities") or {}
                if (prompt_caps.get("audio") and self.model.startswith("gemini-")
                        and not is_compact_recovery_session(self.app_session_id)):
                    from app.native_voice import build_inline_audio_blocks

                    uploads_dir = Path(__file__).resolve().parent.parent / "data" / "uploads"
                    blocks.extend(build_inline_audio_blocks(step_text, uploads_dir))

                self._reported_usage = None
                batch_ref = current_batch
                batch_started = False
                batch_written = loop.create_future()
                self._active_step_id = next_step_id
                self._active_turn_ref = next_step_id
                self._active_logical_turn_id = mux_logical_id
                self._last_durable_seq = 0
                self._last_seen_seq = 0
                self._segment_start_seq = None

                async def _steer_before_write(items=batch_ref):
                    nonlocal batch_started
                    for item in items:
                        cb = item.get("before_submit")
                        if cb is not None:
                            await cb()
                    batch_started = self._execution_armed = True

                def _steer_on_written(items=batch_ref, _sid=next_step_id, _lid=mux_logical_id):
                    if batch_written.done():
                        return
                    batch_written.set_result(loop.time())
                    if acp_detach_grace_seconds() > 0.0:
                        self._notify_attachment(
                            "upsert",
                            turn_ref=_sid,
                            phase="active",
                            payload=self._build_attachment_payload(
                                step_id=_sid,
                                logical_turn_id=_lid,
                                after_seq=self._last_durable_seq,
                            ),
                        )
                    for item in items:
                        cb = item.get("on_submitted")
                        if cb is not None:
                            try:
                                cb()
                            except Exception as exc:
                                logger.warning("ACP steer submission ack failed (%s)", type(exc).__name__)
                        fut = item.get("future")
                        if fut is not None:
                            if not fut.done():
                                fut.set_result(None)
                            try:
                                self._pending_submissions.remove(fut)
                            except ValueError:
                                pass

                prompt_task = asyncio.create_task(
                    self._mux_prompt(
                        blocks,
                        mux_logical_id,
                        next_step_id,
                        steered,
                        current_batch[0].get("origin", "interactive"),
                        _steer_before_write,
                        _steer_on_written,
                    )
                )
                after_soft_cancel, steered = steered, False
                try:
                    step_res, steered = await self._observe_step(
                        prompt_task, next_step_id, external=True, written=batch_written,
                        drain_timeout=drain_timeout, prompt_max_timeout=prompt_max_timeout,
                    )
                    if after_soft_cancel:
                        self._report_undelivered(step_res)
                except asyncio.CancelledError:
                    self._accepting_steer = False
                    if not self._detached:
                        self._interrupted = True
                        await self._stop_step(prompt_task, next_step_id, external=True,
                                              started=batch_started, written=batch_written)
                    raise
                except Exception as step_exc:
                    err = step_exc if isinstance(step_exc, AcpError) else AcpError("ACP steer submission failed")
                    for item in batch_ref:
                        fut = item.get("future")
                        if fut is not None and not fut.done():
                            fut.set_exception(err)
                    raise

                _account_step(step_res)
                self._pending_step_ack = (next_step_id, self._last_seen_seq, next_step_id)
                step_index += 1
                if not steered and self._steer_queue:
                    mux_logical_id = uuid.uuid4().hex

            self._accepting_steer = False
            last_reason, quota_text = self._terminal_outcome(last_result)
            if quota_text:
                _, until_ts, reset_s = parse_antigravity_quota_cooldown(quota_text, model=self._quota_model)
                info = (
                    {"message": "Hub relay Antigravity limit reached", "until": until_ts}
                    if self._relay_spec
                    else trip_antigravity_cooldown(
                            quota_text, until_ts=until_ts, model=self._quota_model, **self._account_kwargs(),
                        )
                )
                self._queue.put_nowait(
                    AgentEvent(
                        "error",
                        info["message"],
                        metadata={
                            "antigravity_quota_cooldown": True,
                            "cooldown_until": info["until"],
                            "reset_seconds": reset_s,
                            "raw_error": self._redact(quota_text)[:300],
                        },
                    )
                )
                self._queue.put_nowait(
                    self._end(ok=False, reason="antigravity_cooldown", error="antigravity_cooldown", context=self._context)
                )
                if self._pending_step_ack is not None and self._attachment_hook is None:
                    await self.ack_committed_step()
                return

            usage = {**(turn_deltas or {}), "thinking_tokens": step_reasoning}
            if not all_steps_timed:
                usage.pop("duration_seconds", None)
            self._queue.put_nowait(
                self._end(
                    ok=last_reason == "end_turn",
                    reason=last_reason,
                    usage=usage,
                    terminal=last_measured_terminal,
                    error=None if last_reason == "end_turn" else last_reason,
                    context=self._context,
                )
            )
            if self._pending_step_ack is not None and self._attachment_hook is None:
                await self.ack_committed_step()
        except asyncio.CancelledError:
            self._accepting_steer = False
            if self._detached:
                return
            cancel_err = self._submission_cancelled(AcpError("ACP reattached turn cancelled"))
            self._settle_submission(cancel_err)
            self._fail_pending_steers(cancel_err)
            if self._active_turn_ref:
                await self._finish_attachment(
                    "clear",
                    turn_ref=self._active_turn_ref,
                    phase="cancelled",
                    payload={"step_id": self._active_step_id},
                )
                self._active_step_id = ""
                self._active_turn_ref = ""
            thinking = step_reasoning + _estimated_reasoning_tokens(
                getattr(self, "_turn_thinking_chars", 0) - thinking_chars_at_step
            )
            usage = {**(turn_deltas or {}), "thinking_tokens": thinking}
            usage.pop("duration_seconds", None)
            self._queue.put_nowait(
                self._end(
                    reason="interrupt",
                    error="interrupted",
                    context=self._context,
                    usage=usage,
                    terminal=last_measured_terminal,
                )
            )
        except db.RuntimeReceiptConflictError as exc:
            self._accepting_steer = False
            self._last_reattach_error = exc
            self._pending_step_ack = None
            self._fail_pending_steers(exc)
            logger.error("ACP reattach receipt conflict: %s", exc)
            self._queue.put_nowait(AgentEvent("error", f"ACP replay conflict: {exc}"))
            self._queue.put_nowait(self._end(ok=False, reason="receipt_conflict", error="receipt_conflict", context=self._context))
        except Exception as exc:
            self._accepting_steer = False
            self._last_reattach_error = exc
            if self._mux_lease is None or isinstance(exc, (MuxRefused, MuxConnectionLost)):
                await self._disconnect_mux()
            acp_err = exc if isinstance(exc, AcpError) else AcpError("ACP reattach failed")
            self._log_acp_failure(acp_err, external=True)
            self._fail_pending_steers(acp_err)
            reason = str(exc) if isinstance(exc, AcpError) else type(exc).__name__
            self._queue.put_nowait(AgentEvent("error", "Antigravity ACP reattach failure: " + reason[:280]))
            self._queue.put_nowait(self._end(error="protocol", context=self._context))
        finally:
            if not self._detached:
                self._record_personal_activity(record_provider_activity)
            self._accepting_steer = False
            if prompt_task is not None:
                if not prompt_task.done():
                    prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)
            await self._drain_submission_acks()
            self._stream_finished = True
            self._queue.put_nowait(None)

    async def disconnect_for_shutdown(self):
        # A concurrent user interrupt owns its cancellation if it got here first.
        task = self._task
        if task is not None and not task.done() and not task.cancelling():
            self._shutdown_task = task
        await self.disconnect()

    async def disconnect(self):
        # Temporary adapter detachment must preserve native idle/resume state.
        await self.interrupt()
        if self._mux is not None:
            await self._mux.disconnect()
            self._mux_lease = None
