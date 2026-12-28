"""CodexBackend — wraps Codex CLI subprocess for agent sessions."""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import tomllib
import uuid
import weakref
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Callable, Optional

from app.antigravity_acp import REQUEST_TOO_LARGE, is_request_too_large
from app.codex_speed import CODEX_FAST_ALLOWANCE, CODEX_FAST_API_MULTIPLIER, CodexSpeed
from app.runtime_process_group import RuntimeProcessGroup
from app.backend_jsonrpc import (
    JsonRpcStdioTransport,
    RUNNER_DURABLE_EVENT_TYPES,
    RUNNER_REPLAY_SKIP_EVENT_TYPES,
    bounded_tool_arguments,
    runner_event_to_log_kwargs,
    runner_frame_payload_hash,
)
from app.events import AgentEvent
from app.session_state import DeliveryDeferred
from app.backend_protocol import CodexWriterConflictError
from app.runtime_history import (
    CODEX_CLI_HISTORY_VERSION,
    HISTORICAL_TOOL_INSTRUCTION,
    CodexHistoryImport,
    NativeHistoryUnsupported,
    sanitize_sensitive_text,
    build_model_visible_manifest,
)
from app.usage_contract import AggregateUsage, TurnUsage, current_context

logger = logging.getLogger(__name__)

CODEX_BIN = shutil.which("codex") or os.environ.get("CODEX_BIN", "codex")
UPLOADS_DIR = Path(__file__).resolve().parent.parent / "data" / "uploads"

# Effective context budgets reported by the ChatGPT-auth Codex runtime. The public API
# advertises a larger GPT-5.6 window, but that is a different surface; local rollout
# token_count events are the runtime source of truth and may override these fallbacks.
CODEX_CONTEXT_LIMITS = {
    "gpt-6.2-sol": 500000,
    "gpt-6.2-astra": 272000,
    "gpt-6.3-astra": 272000,
    "gpt-5.3-codex-spark": 128000,
    "gpt-5.6-sol":   258400,
    "gpt-6-astra":   258400,
    "gpt-5.6-terra": 258400,
    # Conservative fallback pending local metadata; never infer CLI budget from API.
    "gpt-6.1-terra": 258400,
    "gpt-5.6-luna":  258400,
    "gpt-5.5": 258400,
}


def context_window_after_retarget(
    current_model: str,
    target_model: str,
    current_window: int,
) -> int:
    """Mirror CodexBackend.retarget_model's effective-window transition."""
    old_fallback = CODEX_CONTEXT_LIMITS.get(current_model, 258400)
    new_fallback = CODEX_CONTEXT_LIMITS.get(target_model, 258400)
    if (
        old_fallback != new_fallback
        or current_window <= 0
        or current_window == old_fallback
    ):
        return new_fallback
    return current_window

# Standard-tier API list prices per 1M tokens, verified 11.08.2026 against
# https://platform.openai.com/docs/pricing (fetched through https://r.jina.ai/ — the page
# itself answers 403 to curl/WebFetch). Cached input is model-specific;
# `tests/test_backend_codex.py` pins each ratio so a typo cannot pass silently.
# Terra and Luna list prices dropped below what we had (Luna 5×: was 1.0/6.0) — rows already
# in `turn_usage` keep the price of their own day and are deliberately not rewritten.
# The long-context tier is per request, while Codex's measured 258,400-token request window
# is below its 272K threshold. Spark is listed explicitly but has no published final price.
CODEX_TOKEN_PRICES = {
    "gpt-6.2-sol": {"input": 2.0, "cached": 0.10, "write": 2.5, "output": 10.0},
    "gpt-6.2-astra": {"input": 8.0, "cached": 0.40, "write": 10.0, "output": 40.0},
    "gpt-6.3-astra": {"input": 8.0, "cached": 0.40, "write": 10.0, "output": 40.0},
    # Promotional pricing from 22.08.2026, published "at least through November 21, 2026":
    # input −20%, output −33%. Verified in the source table, not from the announcement.
    # Rows already in `turn_usage` keep their own day's price, as with Terra/Luna below.
    "gpt-5.6-sol":   {"input": 4.0, "cached": 0.4, "write": 5.0, "output": 20.0},
    "gpt-6-astra":   {"input": 10.0, "cached": 1.0, "write": 12.5, "output": 50.0},
    "gpt-5.6-terra": {"input": 2.0, "cached": 0.2, "write": 2.5, "output": 12.0},
    "gpt-5.6-luna":  {"input": 0.2, "cached": 0.02, "write": 0.25, "output": 1.2},
    # GPT-6, объявлены 22.09.2026 вдвое дешевле промо-цен GPT-5.6; кешированный вход −90%,
    # запись кеша по тому же отношению 1.25×input, что и у остальных строк таблицы.
    "gpt-6-sol":     {"input": 2.0, "cached": 0.2, "write": 2.5, "output": 10.0},
    # GPT-6.1 Sol: official OpenAI model pricing; cached input is 5% of input.
    "gpt-6.1-sol":   {"input": 2.0, "cached": 0.1, "write": 2.5, "output": 10.0},
    # Standard API-equivalent accounting, verified 31.10.2026 against
    # developers.openai.com/api/docs/models/gpt-6.1-terra (30-minute cache writes).
    # Codex subscription credits are a separate contract, without cache-write billing.
    "gpt-6.1-terra": {"input": 1.0, "cached": 0.05, "write": 1.25, "output": 5.0},
    "gpt-6-luna":    {"input": 0.1, "cached": 0.01, "write": 0.125, "output": 0.5},
    "gpt-5.5":      {"input": 5.0, "cached": 0.5, "output": 30.0},
    "gpt-5.3-codex-spark": None,
}


# Worker/UI vocabulary. Persistent is checked before stripping the Hub identity,
# including on the evaluation path that accepts arbitrary advertised levels.
CODEX_REASONING_EFFORTS = {"low", "medium", "high", "xhigh", "max", "persistent"}
CODEX_SILENCE_HEARTBEAT_SECONDS = 30
# One bounded budget, including ACK. Observed explicit compact terminals took
# 103–227s (V-1148); ten minutes leaves headroom without an unbounded retry or
# heartbeat extension. Native in-turn compaction has no such caller deadline.
CODEX_COMPACT_TIMEOUT_SECONDS = 600
CODEX_PROCESS_TIMEOUT_SECONDS = 5
DEFERRED_INTERRUPT_TERMINAL_TIMEOUT_SECONDS = 5.0
CODEX_STREAM_LIMIT = 16 * 1024 * 1024
CODEX_OVERSIZE_READLINE_ERROR = (
    "Separator is not found, and chunk exceed the limit"
)
CODEX_OVERSIZE_READLINE_ERRORS = frozenset({
    CODEX_OVERSIZE_READLINE_ERROR,
    "Separator is found, but chunk is longer than limit",
})
_CODEX_TOOL_ITEM_TYPES = frozenset({
    "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall",
    "webSearch", "imageView", "imageGeneration", "sleep", "collabAgentToolCall",
})


class CodexOversizedRecordError(RuntimeError):
    """The app-server JSONL framing was lost and this transport is unusable."""


@dataclass
class _CompactOperation:
    """One native request owns its notifications, even after its caller leaves."""

    sequence: int
    thread_id: str
    future: asyncio.Future
    transport_generation: int
    started_at: float = field(default_factory=time.monotonic)
    acknowledged: bool = False
    turn_id: str | None = None
    started: bool = False
    compacted: bool = False
    terminal: str | None = None
    error: dict = field(default_factory=dict)
    waiting: bool = True
    outcome: str = "pending"
    remote_outcome: str = "unknown"
    late: bool = False
    times: dict = field(default_factory=dict)
    caller_stage: str | None = None
    ignored: dict[str, int] = field(default_factory=dict)
    context_tokens: int | None = None
    max_tokens: int | None = None
    context_generation: int = 0
    on_reconciled: Callable[[dict], None] | None = None

    @property
    def stage(self) -> str:
        if not self.acknowledged:
            return "request acknowledgement"
        return "turn lifecycle" if self.compacted else "completion notification"

    def diagnostics(self) -> dict:
        # No native IDs, error bodies, prompts or paths in diagnostic metadata.
        info = self.error.get("codexErrorInfo")
        names = info.keys() if isinstance(info, dict) else (info,)
        known = {
            "httpConnectionFailed", "responseStreamConnectionFailed",
            "responseStreamDisconnected", "responseTooManyFailedAttempts",
            "serverOverloaded", "internalServerError", "usageLimitExceeded",
            "sessionBudgetExceeded", "contextWindowExceeded",
        }
        return {
            "operation": self.sequence,
            "transport_generation": self.transport_generation,
            "stage": self.caller_stage or self.stage,
            "outcome": self.outcome,
            "remote_outcome": self.remote_outcome,
            "late": self.late,
            "turn_known": self.turn_id is not None,
            "compacted": self.compacted,
            "terminal_status": self.terminal,
            "elapsed_seconds": round(time.monotonic() - self.started_at, 3),
            "stages_seconds": dict(self.times),
            "error_received": bool(self.error),
            "error_info": sorted(name for name in names if isinstance(name, str) and name in known),
            "will_retry": self.error.get("willRetry") if isinstance(self.error.get("willRetry"), bool) else None,
            "ignored": dict(self.ignored),
        }


async def _run_process(
    *cmd: str,
    env: dict[str, str] | None = None,
    timeout: float = CODEX_PROCESS_TIMEOUT_SECONDS,
    orchestrator: bool = False,
) -> tuple[int, str, str]:
    from app.agent_cgroups import agent_process_options

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **agent_process_options(orchestrator),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    return (
        int(proc.returncode or 0),
        stdout.decode(errors="replace").strip(),
        stderr.decode(errors="replace").strip(),
    )


def _codex_cost(model: str, input_tokens: int, cached_input_tokens: int,
                cache_write_input_tokens: int, output_tokens: int, *,
                speed: CodexSpeed | None = None) -> float:
    """API-equivalent cost with cached input charged at its actual lower rate."""
    if model not in CODEX_TOKEN_PRICES:
        raise ValueError(f"No token price configured for {model}")
    prices = CODEX_TOKEN_PRICES[model]
    if prices is None:
        raise ValueError(f"No published token price for {model}")
    cached = min(max(0, cached_input_tokens), max(0, input_tokens))
    cache_write = min(max(0, cache_write_input_tokens), max(0, input_tokens - cached))
    fresh = max(0, input_tokens - cached - cache_write)
    multiplier = CODEX_FAST_API_MULTIPLIER if speed == "fast" else 1
    return multiplier * (fresh * prices["input"] + cached * prices["cached"]
            + cache_write * prices.get("write", prices["input"])
            + max(0, output_tokens) * prices["output"]) / 1_000_000


_ROLLOUT_TAIL_CHUNK = 256 * 1024


def _iter_token_count_rows_reversed(path: Path):
    """Yield token_count candidate rows from the end of a rollout, newest first.

    Only the latest valid token_count row matters, while a long-lived thread's rollout grows
    to tens of MB of tool output. A forward scan parsed every line synchronously on the event
    loop (V-1179); reading back from the end stops at the first matching row. Lines without
    the literal `token_count` are not parsed: Codex writes rollouts with serde_json, which
    never escapes ASCII letters. Undecodable and non-object lines are skipped.
    """
    with path.open("rb") as fh:
        position = fh.seek(0, os.SEEK_END)
        head = b""
        while position > 0:
            step = min(_ROLLOUT_TAIL_CHUNK, position)
            position -= step
            fh.seek(position)
            lines = (fh.read(step) + head).split(b"\n")
            # The first piece may be the end of a line that starts further back.
            head = lines.pop(0)
            for line in reversed(lines):
                row = _rollout_row(line)
                if row is not None:
                    yield row
        row = _rollout_row(head)
        if row is not None:
            yield row


def _rollout_row(line: bytes) -> dict | None:
    if b"token_count" not in line:
        return None
    try:
        row = json.loads(line.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, TypeError):
        return None
    return row if isinstance(row, dict) else None


def _token_count_info(row: dict) -> dict | None:
    payload = row.get("payload")
    if row.get("type") != "event_msg" or not isinstance(payload, dict):
        return None
    if payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    return info if isinstance(info, dict) else None


def _reasoning_tokens(usage: dict) -> int | None:
    details = usage.get("output_tokens_details")
    values = (
        usage.get("reasoning_output_tokens"),
        usage.get("reasoningOutputTokens"),
        usage.get("reasoning_tokens"),
        usage.get("reasoningTokens"),
        details.get("reasoning_tokens") if isinstance(details, dict) else None,
    )
    return next((value for value in values if type(value) is int and value >= 0), None)


def _rollout_context_from(info: dict) -> dict[str, int] | None:
    usage = info.get("last_token_usage")
    usage = usage if isinstance(usage, dict) else {}
    window = info.get("model_context_window")
    input_tokens = usage.get("input_tokens")
    if not isinstance(window, int) or window <= 0:
        return None
    if not isinstance(input_tokens, int) or input_tokens < 0:
        return None
    cached = usage.get("cached_input_tokens", 0)
    cache_write = usage.get("cache_write_input_tokens", 0)
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached if isinstance(cached, int) else 0,
        "cache_write_input_tokens": cache_write if isinstance(cache_write, int) else 0,
        "model_context_window": window,
    }


def _rollout_totals_from(info: dict) -> dict[str, int] | None:
    total = info.get("total_token_usage")
    total = total if isinstance(total, dict) else {}
    input_tokens = total.get("input_tokens")
    if any(type(total.get(k)) is not int or total[k] < 0 for k in ("input_tokens", "output_tokens")):
        return None
    try:
        latest = {
            "input_tokens": input_tokens,
            "cached_input_tokens": max(0, int(total.get("cached_input_tokens") or 0)),
            "cache_write_input_tokens": max(
                0, int(total.get("cache_write_input_tokens") or 0)
            ),
            "output_tokens": max(0, int(total.get("output_tokens") or 0)),
        }
    except (ValueError, TypeError):
        return None
    reasoning_tokens = _reasoning_tokens(total)
    last = info.get("last_token_usage")
    # The last model call is a cumulative fallback only if it accounts for
    # every output token in the current accounting epoch.
    if (reasoning_tokens is None and isinstance(last, dict)
            and last.get("output_tokens") == total.get("output_tokens")
            and "output_tokens" in total):
        reasoning_tokens = _reasoning_tokens(last)
    if reasoning_tokens is not None:
        latest["reasoning_tokens"] = reasoning_tokens
    return latest


def _latest_rollout_token_count(path: Path, extract) -> dict[str, int] | None:
    try:
        for row in _iter_token_count_rows_reversed(path):
            info = _token_count_info(row)
            found = extract(info) if info is not None else None
            if found is not None:
                return found
    except OSError:
        return None
    return None


def _read_rollout_context(path: Path) -> dict[str, int] | None:
    """Return the last model-call context from a Codex rollout, or None fail-soft.

    `turn.completed.usage` is cumulative work for the thread and cannot represent the
    currently occupied window. Internal rollout token_count events expose both the last
    call and the runtime-provided effective model_context_window.
    """
    return _latest_rollout_token_count(path, _rollout_context_from)


def _read_rollout_totals(path: Path) -> dict[str, int] | None:
    return _latest_rollout_token_count(path, _rollout_totals_from)


def _read_rollout_rate_limits(path: Path) -> dict | None:
    """Extract the newest `rate_limits` payload emitted inside Codex rollout token_count rows."""
    try:
        for row in _iter_token_count_rows_reversed(path):
            payload = row.get("payload")
            if row.get("type") != "event_msg" or not isinstance(payload, dict):
                continue
            if payload.get("type") != "token_count":
                continue
            rate_limits = payload.get("rate_limits")
            if isinstance(rate_limits, dict) and rate_limits:
                return rate_limits
    except OSError:
        return None
    return None


def _usage_delta(current: dict[str, int], baseline: dict[str, int] | None) -> dict[str, int] | None:
    if not current or baseline is None:
        return None
    primary = ("input_tokens", "output_tokens")
    changes = [current[key] - baseline[key] for key in primary if key in current and key in baseline]
    if any(change < 0 for change in changes):
        # A reset must explain the entire vector. Mixed directions cannot
        # distinguish a reset followed by work from inconsistent snapshots.
        if any(change > 0 for change in changes):
            return None
        baseline = {}
    result = {
        key: current.get(key, 0) - baseline.get(key, 0)
        for key in (*primary, "cached_input_tokens", "cache_write_input_tokens")
    }
    if min(result.values()) < 0:
        return None
    value = _reasoning_tokens(current)
    before = _reasoning_tokens(baseline)
    if before is None and baseline.get("output_tokens", 0) == 0:
        before = 0
    if (value is not None and before is not None and value <= current.get("output_tokens", 0)
            and before <= baseline.get("output_tokens", 0)
            and 0 <= value - before <= result["output_tokens"]):
        result["reasoning_tokens"] = value - before
    return result


def _tool_arguments_json(arguments) -> str:
    return json.dumps(
        bounded_tool_arguments(arguments if isinstance(arguments, dict) else {}),
        ensure_ascii=False,
    )


def _mcp_failure(item: dict) -> str | None:
    """Return a diagnostic only for a signalled MCP failure."""
    error = item.get("error")
    if error:
        return str(error.get("message") or error) if isinstance(error, dict) else str(error)

    result = item.get("result")
    if not isinstance(result, dict):
        result = {}
    flag = result.get("isError")
    failed = item.get("status") == "failed" or flag is True
    # App-server may omit isError. Only Orchestra defines this envelope.
    # An explicit false can accompany a partial result with a diagnostic.
    structured = result.get("structuredContent")
    if (
        item.get("server") == "orchestra"
        and isinstance(structured, dict)
        and (failed or flag is not False)
    ):
        detail = structured.get("error")
        if isinstance(detail, dict) and (detail.get("code") or detail.get("message")):
            return ": ".join(str(detail[key]) for key in ("code", "message") if detail.get(key))
        if isinstance(detail, str) and detail.strip():
            return detail
    return "MCP tool call failed" if failed else None


_SAFE_HOME_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
_CODEX_HOME_ROOT = Path.home() / ".orchestra" / "codex-home"
_MANAGED_HOME_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_CARRIED_BASE_KEYS = (
    "project_doc_max_bytes",
    "model_context_window",
    "model_auto_compact_token_limit",
)


def _write_private(path: Path, text: str) -> None:
    """Атомарная запись файла 0600: сначала временный сосед, потом os.replace.

    Права ставятся ДО первой записи (окно 0644 между созданием и chmod — ровно тот зазор,
    через который эта задача и текла), а os.replace не даёт прочитать полуфайл.
    """
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _base_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def _managed_home_async_lock(home: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _MANAGED_HOME_LOCKS.setdefault(loop, {})
    return locks.setdefault(home.resolve(), asyncio.Lock())


def _acquire_managed_home_file_lock(home: Path) -> int:
    lock_dir = home.parent / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(lock_dir, 0o700)
    digest = hashlib.sha256(os.fsencode(str(home.resolve()))).hexdigest()[:24]
    lock_path = lock_dir / f"{digest}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release_managed_home_file_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


async def _acquire_managed_home_file_lock_async(home: Path) -> int:
    task = asyncio.create_task(asyncio.to_thread(_acquire_managed_home_file_lock, home))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # flock cannot be cancelled in the worker thread. If it acquires after this
        # waiter is cancelled, release it before propagating cancellation.
        await asyncio.gather(task, return_exceptions=True)
        if not task.cancelled() and task.exception() is None:
            await asyncio.to_thread(_release_managed_home_file_lock, task.result())
        raise


@asynccontextmanager
async def _managed_home_lock(home: Path):
    async with _managed_home_async_lock(home):
        fd = await _acquire_managed_home_file_lock_async(home)
        try:
            yield
        finally:
            await _run_home_io(_release_managed_home_file_lock, fd)


async def _run_home_io(func, *args):
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Releasing the home lock while the thread still writes config files would let the
        # next owner overlap the very operation the lock exists to serialize.
        await asyncio.gather(task, return_exceptions=True)
        raise


def _configured_compaction_window(path: Path) -> tuple[int | None, int | None]:
    """(model_auto_compact_token_limit, model_context_window) of one config.toml.

    Each is None when absent, not a positive integer, or the file is unreadable.
    """
    try:
        config = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None, None

    def positive(key: str) -> int | None:
        value = config.get(key)
        return value if type(value) is int and value > 0 else None

    return positive("model_auto_compact_token_limit"), positive("model_context_window")


def _carried_base_scalars(base_home: Path | None = None) -> str:
    """Разрешённые скаляры из базового config.toml (потолок обрезки AGENTS.md и т.п.)."""
    base = (base_home or _base_codex_home()) / "config.toml"
    if not base.is_file():
        return ""
    try:
        data = tomllib.loads(base.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("could not read base codex config %s: %s", base, exc)
        return ""
    lines = [
        f"{key} = {json.dumps(data[key])}"
        for key in _CARRIED_BASE_KEYS
        if isinstance(data.get(key), (int, float, bool, str))
    ]
    return "\n".join(lines)


_ORCHESTRA_MCP_TOOL_EXCLUSIONS: frozenset[str] = frozenset()


def _orchestra_full_mcp_tools() -> tuple[str, ...]:
    """Build Codex's full allowlist from the authoritative FastMCP registry."""
    from app.mcp_stdio import mcp

    registered = {tool.name for tool in mcp._tool_manager.list_tools()}
    stale_exclusions = _ORCHESTRA_MCP_TOOL_EXCLUSIONS - registered
    if stale_exclusions:
        raise RuntimeError(
            f"Orchestra MCP exclusions are not registered: {sorted(stale_exclusions)}"
        )
    # resolve_merge_operation and send_chart were absent only because their registrations
    # postdated the deleted static allowlist; neither omission expressed an access policy.
    return tuple(sorted(registered - _ORCHESTRA_MCP_TOOL_EXCLUSIONS))


def _is_codex_request_too_large(error: object) -> bool:
    """Codex may put the HTTP status only inside a tagged transport error."""
    if is_request_too_large(error=error):
        return True
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    return isinstance(info, dict) and any(is_request_too_large(error=v) for v in info.values())


class CodexProtocolError(RuntimeError):
    """JSON-RPC error returned by Codex app-server."""

    def __init__(self, method: str, error: dict):
        self.method = method
        self.error = error
        super().__init__(f"{method}: {error.get('message', 'Codex app-server error')}")


class CodexSubmissionRejectedError(CodexProtocolError):
    """A correlated submission RPC explicitly refused to accept this input."""

    def envelope(self) -> dict:
        return {
            "code": "PROVIDER_REJECTED",
            "message": str(self),
            "retryable": True,
            "outcome_unknown": False,
            "details": {"provider": "codex", "method": self.method},
        }


class CodexSteerTurnEndedError(CodexSubmissionRejectedError):
    """The addressed turn ended before the server could accept this steer."""


def _unique_rpc_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate Codex RPC field")
    return fields


def _submission_rejection(method: str, error: CodexProtocolError) -> CodexSubmissionRejectedError | None:
    # The stdio reader correlates the response by request ID and labels it
    # "request". Only the submitting call knows which method it belongs to.
    code = error.error.get("code")
    if (error.method not in ("request", method) or type(code) is not int
            or not isinstance(error.error.get("message"), str)):
        return None
    if (method == "turn/steer" and code == -32600
            and error.error.get("message") == "no active turn to steer"):
        return CodexSteerTurnEndedError(method, error.error)
    if code in {-32602, 400, 401, 403}:
        return CodexSubmissionRejectedError(method, error.error)
    return None


def codex_writer_conflict(session_id: str, thread_id: str, *, model: str = ""):
    """Observe Linux's native writer lock without acquiring or unlinking it."""
    if not _SAFE_HOME_KEY.fullmatch(session_id) or not _SAFE_HOME_KEY.fullmatch(thread_id):
        return None
    from app.models import provider_account_for_model
    from app.provider_accounts import get_provider_account

    home = _CODEX_HOME_ROOT / session_id
    account_id = provider_account_for_model(model)
    if account_id:
        account = get_provider_account(account_id)
        if not account or account.provider != "codex":
            return None
        home = Path(account.auth_home)
    path = home / "thread-writer-locks" / f"{thread_id}.lock"
    try:
        stat = path.stat()
        identity = (os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino)
        for line in Path("/proc/locks").read_text().splitlines():
            fields = line.split()
            if len(fields) < 6 or fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
                continue
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == identity:
                return CodexWriterConflictError(thread_id)
    except (OSError, ValueError):
        # An unavailable observation is not permission to take another writer's lock.
        # The native resume remains the authoritative check.
        pass
    return None


class CodexBackend(JsonRpcStdioTransport):
    """Persistent Codex app-server client with native turn steering.

    One app-server process owns one resumable thread. `send()` starts a turn while idle
    and uses `turn/steer` while that turn is in flight, matching the native Codex TUI.
    """

    RUNTIME_LABEL = "Codex app-server"

    def __init__(self, model: str, cwd: str, system_prompt: str = "",
                 resume_thread_id: str | None = None,
                 mcp_env: dict[str, str] | None = None,
                 mcp_servers: dict | None = None,
                 reasoning_effort: str | None = None,
                 is_orchestrator: bool = False,
                 history_import: object | None = None,
                 validation_profile: bool = False,
                 evaluation_actor_id: str = "",
                 speed_source: Callable[[], CodexSpeed] | None = None,
                 account_id: str | None = None,
                 relay_spec: dict | None = None,
                 *, scope: str = ""):
        from app.hub_relay import direct_backend_type, relay_cli_spec, relay_underlying_model, relay_effort
        from app.models import account_underlying_model, provider_account_for_model

        if reasoning_effort == "persistent":
            from app.models import PersistentModeError, require_persistent_worker, resolve_model
            model = resolve_model(model)
            require_persistent_worker(model, is_orchestrator=is_orchestrator)
            if direct_backend_type(model) != "codex" or evaluation_actor_id:
                raise PersistentModeError("persistent requires a Hub relay Codex worker", 403)

        owner = provider_account_for_model(model)
        if owner is not None:
            if account_id is not None and owner != account_id:
                raise ValueError("Codex account does not own this model")
            account_id, model = owner, account_underlying_model(model)
        direct = direct_backend_type(model) == "codex"
        self.account_id = account_id
        self._account = None
        self._account_proxy = None
        if account_id is not None:
            if relay_spec is not None or direct or model.startswith("hub-"):
                raise ValueError("isolated Codex account and relay are mutually exclusive")
            from app.provider_accounts import require_provider_account

            self._account = require_provider_account(account_id, provider="codex")
            if not self._account.model_for_underlying(model):
                raise ValueError("model is not enabled for this Codex account")
        self._relay_spec = relay_cli_spec("codex") if direct else None
        if relay_spec is not None and relay_spec != self._relay_spec:
            raise ValueError("Codex relay requires a configured direct route")
        if self._relay_spec:
            reasoning_effort = relay_effort(model, reasoning_effort)
            model = relay_underlying_model(model)
        self.model = model
        if reasoning_effort is None:
            from app.pipeline import default_codex_effort
            reasoning_effort = default_codex_effort(model, is_orchestrator=is_orchestrator)
        self.cwd = cwd
        self._scope = scope
        self.system_prompt = system_prompt
        self._thread_id: str | None = resume_thread_id
        self.resume_failed = False
        self._mcp_env: dict[str, str] = mcp_env or {}
        self._mcp_servers: dict = mcp_servers or {}
        if evaluation_actor_id:
            if not _SAFE_HOME_KEY.fullmatch(evaluation_actor_id) or not evaluation_actor_id.startswith("eval-"):
                raise ValueError("invalid managed evaluation actor identity")
            if is_orchestrator or resume_thread_id or history_import or mcp_servers or mcp_env:
                raise ValueError("evaluation requires a fresh worker without MCP/history")
        self._evaluation_actor_id = evaluation_actor_id
        self._speed_source = speed_source
        self._active_turn_speed: CodexSpeed | None = None
        self._evaluation_stopped = False
        # #224: приватный CODEX_HOME этого агента; готовится лениво в _prepare_codex_home,
        # чтобы конструктор оставался безопасным для вызова без session id.
        self._codex_home: Path | None = None
        self._unattended_turn: bool = False
        self.unattended_state_file: Path | None = None
        # Digest of the managed config actually loaded by the current app-server.
        # Adopted pre-restart processes deliberately start unknown and reconnect before
        # their next idle turn, so config/context upgrades cannot leave them behind.
        self._loaded_config_sha256: str | None = None
        self._is_orchestrator = is_orchestrator
        if history_import is not None and not isinstance(history_import, CodexHistoryImport):
            raise TypeError("history_import must be CodexHistoryImport")
        self._history_import = history_import
        self._validation_profile = validation_profile
        if evaluation_actor_id:
            if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
                raise ValueError("evaluation effort must be a non-empty advertised string")
            self.reasoning_effort = reasoning_effort
        else:
            self.reasoning_effort = (
                reasoning_effort if reasoning_effort in CODEX_REASONING_EFFORTS else "high"
            )
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._notifications: asyncio.Queue[dict] = asyncio.Queue()
        self._pending_requests: dict[int, asyncio.Future] = {}
        self._request_seq = 0
        self._write_lock = asyncio.Lock()
        self._active_turn_id: str | None = None
        self._active_turn_started_monotonic: float | None = None
        self._timing_reattached = False
        self._tool_item_started_monotonic: dict[str, float] = {}
        self._tool_item_intervals: list[tuple[float, float]] = []
        self._tool_item_completed_ids: set[str] = set()
        self._tool_item_intervals_missing = 0
        self._events_active = False
        self._deferred_control: dict | None = None
        self._deferred_control_turn_id: str | None = None
        self._deferred_terminal_deadline: float | None = None
        self._disconnecting = False
        self._last_stderr = ""
        self._last_turn_error: dict = {}
        self._started_items: set[str] = set()
        self._subagent_descriptions: dict[str, str] = {}
        self._rollout_path: Path | None = None
        self._usage_baseline: dict[str, int] | None = {} if not self._thread_id else None
        self._last_accounted_totals: dict[str, int] | None = None
        self._rollout_before_turn: dict[str, int] | None = None
        self._usage_gap = False
        self._new_usage_thread = not self._thread_id
        self._thread_usage_total: dict[str, int] | None = None
        self._last_call_usage: dict[str, int] | None = None
        self._last_call_cache: tuple[str, int] | None = None
        self._model_context_window = CODEX_CONTEXT_LIMITS.get(model, 258400)
        self._compact_future: asyncio.Future | None = None
        self._compact_operation: _CompactOperation | None = None
        self._last_compact: _CompactOperation | None = None
        self._compact_sequence = 0
        self._compact_reconciler: Callable[[dict], None] | None = None
        # (turn id, wall-clock start, open item ids) of Codex's own compaction inside a
        # user turn.
        self._turn_compaction: tuple[str, float, set[str]] | None = None
        # model_auto_compact_token_limit / model_context_window of the config the running
        # app-server loaded.
        self._loaded_auto_compact_limit: int | None = None
        self._loaded_context_window: int | None = None
        self._context_generation = 0
        self._transport_generation = 0
        self._retired_compact_turns: set[str] = set()
        self._seen_compact_items: set[str] = set()
        self._starting_user_turn: list[dict] | None = None
        self._process_group: RuntimeProcessGroup | None = None
        self._hibernate_safe = False
        self._scope_reason = "process containment has not been checked"
        self._teardown_error: str | None = None
        self._reader_failure: BaseException | None = None
        self._stdout_closed = False
        self._terminal_reader_failure = False
        self._connect_stage_started: float | None = None
        # PR-3C1 runner-hosted execution & TurnAdopter state
        self.app_session_id: str = str(
            (self._mcp_servers.get("orchestra", {}).get("env") or {}).get("ORCHESTRA_SESSION_ID")
            or ""
        )
        self._attachment_hook: Callable | None = None
        self._detached: bool = False
        self._recycle_after_turn: bool = False
        self._active_runner_turn_id: str | None = None
        self._active_runner_command_id: str | None = None
        self._active_runner_rpc_id: int | None = None
        self._adopted_start_rpc_id: int | None = None
        self._active_runner_deadline_at: float | None = None
        self._last_seen_seq: int = 0
        self._last_durable_seq: int = 0
        self._pending_runner_ack: tuple[str, int, str | None] | None = None
        self._pending_runner_completion: tuple[str, int, str] | None = None
        self._has_db_session: bool = False
        self._runner_socket_override: str | None = None

    def _log_connect_stage(self, stage: str, started: float | None = None) -> None:
        if started is None:
            started = self._connect_stage_started
        if started is not None:
            logger.info(
                "codex_connect_stage worker=%s stage=%s duration=%.3fs",
                self._mcp_env.get("WORKER_NAME", "unknown"),
                stage, time.monotonic() - started,
            )

    @property
    def session_id(self) -> Optional[str]:
        return self._thread_id

    def build_handoff_manifest(self, prepared, *, validation_profile: bool):
        return build_model_visible_manifest(
            runtime="codex",
            model=self.model,
            effective_window=self._handoff_context_window(),
            system_prompt=self.system_prompt,
            prepared=prepared,
            validation_profile=validation_profile,
            project_docs=getattr(prepared, "project_docs", ()),
            mcp_servers=self._mcp_servers,
        )

    def _handoff_context_window(self) -> int:
        """Use the target's configured window before its first telemetry event.

        The same scalar is carried into its managed home. A requested larger window
        is admitted only within this model's CLI catalog maximum, with the catalog's
        effective percentage. Missing metadata keeps the existing conservative fallback.
        Runtime telemetry, once available, takes precedence.
        """
        fallback = self._model_context_window
        if self.is_alive or fallback != CODEX_CONTEXT_LIMITS.get(self.model, 258400):
            return fallback
        try:
            carried = (_carried_base_scalars(self._base_home())
                       if self._relay_spec or self._account else _carried_base_scalars())
            configured = tomllib.loads(carried).get("model_context_window")
            if type(configured) is not int or configured <= 0:
                return fallback
            catalog = json.loads((self._base_home() / "models_cache.json").read_text())
            entry = next((m for m in catalog["models"] if m.get("slug") == self.model), None)
            if entry is None:
                return fallback
            maximum = entry.get("max_context_window", entry.get("context_window"))
            percent = entry.get("effective_context_window_percent")
            if (type(maximum) is not int or maximum <= 0
                    or type(percent) is not int or not 0 < percent <= 100):
                return fallback
            return min(configured, maximum) * percent // 100
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            logger.warning("Codex handoff context metadata unavailable: %s", type(error).__name__)
            return fallback

    @property
    def active_turn_id(self) -> Optional[str]:
        """Current native turn identifier."""
        return self._active_turn_id

    @property
    def turn_settling(self) -> bool:
        return self._events_active and not self._active_turn_id

    @property
    def compact_pending(self) -> bool:
        """Includes an unknown remote outcome after a local timeout/cancellation."""
        return self._compact_operation is not None

    def _transport_closed(self) -> bool:
        # A writer can start closing before the reader sees EOF or the child exits.
        writer = self._owned_writer or getattr(self._proc, "stdin", None)
        closing = getattr(writer, "is_closing", None)
        return self._stdout_closed or (callable(closing) and closing() is True)

    @property
    def auto_compact_ready(self) -> bool:
        """Only an idle thread on an open app-server can accept a background compact."""
        if (self._active_turn_id or self._events_active or self._starting_user_turn is not None
                or self._active_runner_turn_id or self.has_pending_step_ack
                or self.compact_pending or not self._thread_id or not self.is_alive
                or self._disconnecting or self._detached or self._teardown_error
                or self._reader_failure is not None or self._transport_closed()
                or self._recycle_after_turn or self._write_lock.locked()):
            return False
        reader = self._owned_reader or getattr(self._proc, "stdout", None)
        return ((self._owned_writer is not None or getattr(self._proc, "stdin", None) is not None)
                and (self._reader_task is None or not self._reader_task.done())
                and reader is not None and not getattr(reader, "at_eof", lambda: False)())

    @property
    def turn_compaction_started_at(self) -> float | None:
        """Start of Codex's in-turn compaction; bound to the active turn so it cannot stick."""
        current = self._turn_compaction
        if current is None or not self._active_turn_id or current[0] != self._active_turn_id:
            return None
        return current[1]

    @property
    def auto_compact_token_limit(self) -> int | None:
        """Tokens at which this app-server compacts the thread inside a turn.

        The loaded model_auto_compact_token_limit, never above Codex's default of 90%
        of the configured model_context_window; that default when the config sets no
        limit. Without a configured window the runtime-reported one is used; Codex
        reports it already reduced to its effective share, so that default errs early.
        """
        window = self._loaded_context_window or self._model_context_window
        default = window * 9 // 10 if type(window) is int and window > 0 else None
        configured = self._loaded_auto_compact_limit
        if configured is None:
            return default
        return min(configured, default) if default else configured

    @property
    def compact_diagnostics(self) -> dict:
        operation = self._compact_operation or self._last_compact
        return operation.diagnostics() if operation else {}

    @property
    def deferred_interrupt_pending(self) -> bool:
        return bool(
            self._deferred_control
            and self._deferred_control_turn_id
            and self._deferred_control_turn_id == self._active_turn_id
        )

    def _clear_deferred_control(self) -> None:
        self._deferred_control = None
        self._deferred_control_turn_id = None
        self._deferred_terminal_deadline = None

    @property
    def oversized_reader_failure(self) -> bool:
        """Whether a JSONL record was lost and the native thread must be retired."""
        return self._terminal_reader_failure

    @property
    def hibernate_safe(self) -> bool:
        return self._hibernate_safe

    @property
    def hibernate_unavailable_reason(self) -> str:
        return self._scope_reason

    @property
    def has_owned_processes(self) -> bool:
        return self._proc is not None or self._process_group is not None or self._remote_proc is not None

    @property
    def runner_proc_id(self) -> str | None:
        return self._remote_proc.proc_id if self._remote_proc is not None else None

    @property
    def has_pending_step_ack(self) -> bool:
        return self._pending_runner_ack is not None

    def set_attachment_hook(self, hook: Callable | None) -> None:
        self._attachment_hook = hook

    def _use_runner(self) -> bool:
        if self._evaluation_actor_id:
            return False
        from app.runner_client import runner_runtime_enabled

        return runner_runtime_enabled("codex")

    def _refresh_has_db_session(self) -> bool:
        if not self.app_session_id:
            return False
        try:
            from app import db

            return db.get_session(self.app_session_id) is not None
        except Exception:
            return False

    def _account_binding(self) -> str | None:
        """A reconfigured account must never adopt the previous process's transport."""
        if not self._account:
            return None
        from app.provider_safety import resolve_isolated_account_proxy

        account = self._account
        proxy = self._account_proxy or resolve_isolated_account_proxy(account)
        route = [account.account_id, account.auth_home, proxy, account.expected_country,
                 account.expected_workspace_id, account.expected_plan_type]
        return hashlib.sha256(json.dumps(route).encode()).hexdigest()

    def _build_attachment_payload(self, *, after_seq: int | None = None) -> dict:
        remote = self._remote_proc
        eff_seq = self._last_durable_seq if after_seq is None else max(0, int(after_seq))
        return {
            "backend_type": "codex",
            "proc_id": remote.proc_id if remote is not None else "",
            "turn_id": self._active_runner_turn_id or "",
            "command_id": self._active_runner_command_id or "",
            "provider_rpc_id": self._active_runner_rpc_id,
            "provider_turn_id": self._active_turn_id or "",
            "thread_id": self._thread_id or "",
            "after_seq": eff_seq,
            "model": self.model,
            "account_id": self.account_id,
            "account_binding": self._account_binding(),
            "relay": bool(self._relay_spec),
            "reasoning_effort": self.reasoning_effort,
            "active_turn_speed": self._active_turn_speed,
            "usage_baseline": dict(self._usage_baseline) if isinstance(self._usage_baseline, dict) else None,
            "usage_snapshot": self._thread_usage_total,
            "started_items": sorted(self._started_items),
            "instance_id": getattr(remote.client, "instance_id", None) if remote is not None else "",
            "socket_path": str(remote.client.socket_path) if remote is not None else "",
            "deadline_at": self._active_runner_deadline_at,
        }

    def _notify_attachment(
        self,
        action: str,
        *,
        turn_ref: str,
        phase: str = "",
        payload: dict | None = None,
    ) -> None:
        if not turn_ref:
            return
        if self._attachment_hook is not None:
            try:
                self._attachment_hook(
                    action,
                    runtime_kind="runner_jsonrpc",
                    turn_ref=turn_ref,
                    phase=phase,
                    payload=payload or {},
                )
            except Exception as exc:
                logger.warning("Codex runner attachment hook %s failed: %s", action, exc)
            return
        if not self.app_session_id:
            return
        try:
            from app.db import runtime_attachment_delete, runtime_attachment_upsert

            if action == "upsert":
                runtime_attachment_upsert(
                    self.app_session_id, "runner_jsonrpc", turn_ref, phase, payload or {}
                )
            elif action == "clear":
                runtime_attachment_delete(self.app_session_id, turn_ref=turn_ref)
        except sqlite3.OperationalError:
            pass
        except Exception as exc:
            logger.warning("Codex runner attachment %s failed: %s", action, exc)

    def survives_restart(self, *, target: str = "web") -> bool:
        """Return True ONLY when this Codex turn is runner-hosted and safely detachable."""
        if target != "web":
            return False
        if not self._use_runner():
            return False
        if self._remote_proc is None or self._detached:
            return False
        if self._compact_operation is not None:
            return False
        if not self._active_runner_turn_id:
            return False
        return bool((self._active_turn_id or self._starting_user_turn is not None) and self.is_alive)

    async def ack_committed_step(self) -> None:
        """Send `turn/ack` to orchestra-runner strictly AFTER SQLite logs & usage commit."""
        await self._ack_runner_step(committed=False)

    async def ack_committed_runner_turn(self) -> None:
        await self._ack_runner_step(committed=True)

    async def _ack_runner_step(self, *, committed: bool) -> None:
        pending = self._pending_runner_ack
        self._pending_runner_ack = None
        completion = self._pending_runner_completion
        self._pending_runner_completion = None
        if pending is None:
            return
        turn_ref, seq, terminal_digest = pending
        remote = self._remote_proc
        if remote is not None and not self._detached:
            try:
                if committed and completion is not None and completion[0] == turn_ref and not terminal_digest:
                    await remote.ack(completion[1], turn_id=turn_ref, committed_sha256=completion[2])
                else:
                    await remote.ack(seq, turn_id=turn_ref, terminal_digest=terminal_digest)
            except Exception as exc:
                logger.warning("Codex runner turn/ack failed for %s: %s", turn_ref, exc)
        self._notify_attachment("clear", turn_ref=turn_ref)
        if self._active_runner_turn_id == turn_ref:
            self._active_runner_turn_id = None
            self._active_runner_command_id = None
            self._active_runner_rpc_id = None
            self._adopted_start_rpc_id = None
            self._active_runner_deadline_at = None

    async def detach(self) -> bool:
        """Detach runner subscription cleanly WITHOUT killing the remote Codex CLI process."""
        if self._detached:
            return True
        if not self.survives_restart(target="web"):
            return False
        self._detached = True
        self._disconnecting = True
        turn_ref = self._active_runner_turn_id or ""
        if turn_ref:
            self._notify_attachment(
                "upsert",
                turn_ref=turn_ref,
                phase="detached",
                payload=self._build_attachment_payload(after_seq=self._last_durable_seq),
            )
        self._pending_runner_ack = None
        await self.detach_runner_process()
        tasks = [t for t in (self._reader_task, self._stderr_task) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(RuntimeError("Codex backend detached for web restart"))
        self._pending_requests.clear()
        self._reader_task = None
        self._stderr_task = None
        self._notifications.put_nowait({"method": "_detached"})
        return True

    async def reattach_turn_from_runner(
        self,
        attachment: dict,
        *,
        after_seq: int | None = None,
        probe_timeout_s: float = 3.0,
    ) -> dict:
        """Adopt a live or terminal-unacked Codex turn hosted on `orchestra-runner.service`.

        Replays missed stdout frames + streams live frames through the normal Codex JSON-RPC
        parser, commits durable logs/usage idempotently, keeps `turn/steer`/`turn/interrupt`
        live over `proc/write`, and marks this backend to recycle to a fresh process on the next turn.
        """
        from app.runner_client import (
            RemoteProcess,
            RunnerError,
            get_shared_runner_client,
        )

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

        if (payload.get("account_id") != self.account_id
                or payload.get("account_binding") != self._account_binding()
                or ("relay" in payload and payload["relay"] != bool(self._relay_spec))):
            return {"reattached": False, "status": "account_mismatch"}
        turn_id = str(payload.get("turn_id") or attachment.get("turn_ref") or "").strip()
        proc_id = str(payload.get("proc_id") or "").strip()
        if not turn_id or not proc_id:
            return {"reattached": False, "status": "invalid_attachment"}

        app_sid = str(attachment.get("session_id") or self.app_session_id or "").strip()
        if app_sid and not self.app_session_id:
            self.app_session_id = app_sid
        expected_instance_id = str(payload.get("instance_id") or "").strip()
        socket_override = str(payload.get("socket_path") or "").strip() or self._runner_socket_override

        if after_seq is not None:
            effective_after_seq = max(0, int(after_seq))
        elif payload.get("after_seq") is not None:
            effective_after_seq = max(0, int(payload["after_seq"]))
        else:
            effective_after_seq = 0

        budget = max(0.05, float(probe_timeout_s))
        client = get_shared_runner_client(socket_override)
        try:
            await asyncio.wait_for(client.connect(timeout_s=budget), timeout=budget)
            active_turns_resp = await asyncio.wait_for(
                client.turn_list_active(timeout_s=budget), timeout=budget
            )
            procs_resp = await asyncio.wait_for(client.proc_list(timeout_s=budget), timeout=budget)
        except (TimeoutError, RunnerError, OSError) as exc:
            return {"reattached": False, "status": "runner_unavailable", "error": str(exc)}

        runner_instance_id = str(
            active_turns_resp.get("instance_id") or getattr(client, "instance_id", "") or ""
        )
        turn_entry = next(
            (
                t for t in (active_turns_resp.get("turns") or [])
                if isinstance(t, dict) and str(t.get("turn_id") or "") == turn_id
            ),
            None,
        )
        if turn_entry is None:
            reason = (
                "runner_restarted"
                if (expected_instance_id and runner_instance_id and expected_instance_id != runner_instance_id)
                else "not_in_list_active"
            )
            return {"reattached": False, "status": "absent", "reason": reason}
        if turn_entry.get("spool_gap"):
            return {
                "reattached": False,
                "status": "absent",
                "reason": f"spool_gap:{turn_entry.get('gap_reason') or 'unknown'}",
            }

        proc_entry = next(
            (
                p for p in (procs_resp.get("procs") or [])
                if isinstance(p, dict) and str(p.get("proc_id") or "") == proc_id
            ),
            None,
        )
        proc_pid = int((proc_entry or {}).get("pid") or 0)

        self._notifications = asyncio.Queue()
        self._pending_requests = {}
        self._disconnecting = False
        self._detached = False
        self._last_stderr = ""
        self._reader_failure = None
        self._stdout_closed = False
        self._terminal_reader_failure = False
        self._transport_generation += 1
        self._retired_compact_turns.clear()
        self._seen_compact_items.clear()
        self._starting_user_turn = None
        self._clear_deferred_control()

        thread_id = str(payload.get("thread_id") or self._thread_id or "").strip()
        if thread_id:
            self._thread_id = thread_id
        provider_turn_id = str(payload.get("provider_turn_id") or "").strip()
        self._active_turn_id = provider_turn_id or None
        raw_rpc_id = payload.get("provider_rpc_id")
        rpc_id = int(raw_rpc_id) if isinstance(raw_rpc_id, int) and not isinstance(raw_rpc_id, bool) else None
        self._active_runner_rpc_id = rpc_id
        self._adopted_start_rpc_id = rpc_id
        self._request_seq = max(self._request_seq, (rpc_id or 0) + 1000)
        self._active_runner_turn_id = turn_id
        self._active_runner_command_id = str(payload.get("command_id") or "") or None
        self._active_runner_deadline_at = payload.get("deadline_at")
        self._active_turn_speed = payload.get("active_turn_speed")
        self._restore_turn_accounting(payload)
        self._started_items = {
            str(x) for x in (payload.get("started_items") or ()) if isinstance(x, str) and x
        }
        self._new_usage_thread = False
        self._last_seen_seq = effective_after_seq
        self._last_durable_seq = effective_after_seq
        self._pending_runner_ack = None
        self._recycle_after_turn = True
        self._runner_socket_override = socket_override
        self._has_db_session = self._refresh_has_db_session()

        try:
            remote_proc = await asyncio.wait_for(
                RemoteProcess.attach(
                    client,
                    proc_id=proc_id,
                    turn_id=turn_id,
                    after_seq=effective_after_seq,
                    pid=proc_pid,
                    stream_limit=CODEX_STREAM_LIMIT,
                    timeout_s=budget,
                ),
                timeout=budget,
            )
        except (TimeoutError, RunnerError, OSError) as exc:
            self._active_runner_turn_id = None
            return {"reattached": False, "status": "attach_failed", "error": str(exc)}

        if remote_proc.spool_gap:
            await remote_proc.detach()
            self._active_runner_turn_id = None
            return {
                "reattached": False,
                "status": "absent",
                "reason": f"spool_gap:{remote_proc.gap_reason or 'unknown'}",
            }

        self.attach_runner_process(remote_proc)
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        return {
            "reattached": True,
            "proc_id": proc_id,
            "turn_id": turn_id,
            "backend_type": "codex",
            "thread_id": self._thread_id or "",
            "provider_turn_id": self._active_turn_id or "",
            "after_seq": effective_after_seq,
            "phase": "active",
            "instance_id": runner_instance_id,
            "socket_path": str(client.socket_path),
        }

    def retarget_model(self, model: str) -> None:
        """Use app-server's per-turn model override without replacing the thread."""
        from app.models import account_underlying_model, provider_account_for_model

        if self.reasoning_effort == "persistent":
            from app.models import require_persistent_worker
            require_persistent_worker(model, is_orchestrator=self._is_orchestrator)
        if provider_account_for_model(model) != self.account_id:
            raise ValueError("cannot retarget across Codex accounts")
        if self._account:
            model = account_underlying_model(model)
        if self._relay_spec:
            from app.hub_relay import relay_underlying_model
            model = relay_underlying_model(model)

        if self._active_turn_id or self._events_active:
            raise RuntimeError("cannot retarget Codex model while a turn is active")
        # Preserve a runtime-reported window (for example 828400 for GPT-5.6) across
        # siblings that share the same catalog limit; switch fallbacks across families.
        self._model_context_window = context_window_after_retarget(
            self.model, model, self._model_context_window,
        )
        self.model = model
        self._context_generation += 1

    async def _verify_history_version(self) -> None:
        if not self._history_import:
            return
        try:
            from app.hub_relay import relay_cli_env

            env = relay_cli_env("codex", self._relay_spec) if self._relay_spec else None
            if self._account:
                env = self._build_env()
            returncode, stdout, stderr = await _run_process(
                self._relay_spec["binary_path"] if self._relay_spec else CODEX_BIN,
                "--version",
                timeout=10,
                orchestrator=self._is_orchestrator,
                env=env,
            )
        except (OSError, asyncio.TimeoutError) as error:
            raise NativeHistoryUnsupported(
                f"cannot verify Codex CLI history version: {type(error).__name__}: {error}"
            ) from error
        version_text = stdout or stderr
        parts = version_text.split()
        actual_version = parts[1] if len(parts) >= 2 and parts[0] == "codex-cli" else ""
        if returncode != 0 or actual_version != CODEX_CLI_HISTORY_VERSION:
            actual = version_text or f"exit {returncode}"
            raise NativeHistoryUnsupported(
                f"native Codex history requires CLI {CODEX_CLI_HISTORY_VERSION}, got {actual}"
            )


    async def _verify_access(self) -> None:
        from app.provider_safety import (
            record_provider_activity, resolve_isolated_account_proxy, verify_provider_egress,
        )

        if self._relay_spec:
            return
        if self._account is None:
            await verify_provider_egress("codex")
            record_provider_activity("codex")
            return
        from app.provider_accounts import require_provider_account, verify_codex_account_auth

        proxy = self._account_proxy or resolve_isolated_account_proxy(self._account)
        await verify_provider_egress("codex", account_id=self.account_id, proxy_url=proxy)
        if require_provider_account(self.account_id, provider="codex") != self._account:
            raise ValueError("Codex account configuration changed, reconnect required")
        verify_codex_account_auth(self._account)
        self._account_proxy = proxy

    async def connect(self) -> None:
        home = self._managed_codex_home_path()
        if home is None:
            await self._connect_unlocked()
            self._loaded_auto_compact_limit, self._loaded_context_window = (
                _configured_compaction_window(self._base_home() / "config.toml")
            )
            return
        async with _managed_home_lock(home):
            config_sha256 = await _run_home_io(
                self._refresh_managed_config_sha256
            )
            await self._connect_unlocked()
            self._loaded_config_sha256 = config_sha256
            self._loaded_auto_compact_limit, self._loaded_context_window = (
                await _run_home_io(_configured_compaction_window, home / "config.toml")
            )

    async def _connect_unlocked(self) -> None:
        # send() requests a reconnect on EOF, which can precede process exit.
        if self.is_alive and not self._teardown_error and not self._transport_closed():
            return

        self._connect_stage_started = time.monotonic()

        if self.has_owned_processes:
            await self.disconnect()
        await self._verify_access()
        await self._verify_history_version()
        self._notifications = asyncio.Queue()
        self._disconnecting = False
        self._detached = False
        self._recycle_after_turn = False
        self._active_runner_turn_id = None
        self._active_runner_command_id = None
        self._active_runner_rpc_id = None
        self._adopted_start_rpc_id = None
        self._active_runner_deadline_at = None
        self._last_seen_seq = 0
        self._last_durable_seq = 0
        self._pending_runner_ack = None
        self._last_stderr = ""
        self._reader_failure = None
        self._stdout_closed = False
        self._transport_generation += 1
        self._retired_compact_turns.clear()
        self._seen_compact_items.clear()
        self._terminal_reader_failure = False
        codex_cmd = self._codex_command()

        env = self._build_env()
        use_runner = self._use_runner()
        if use_runner:
            self._process_group = None
            self._hibernate_safe = False
            self._scope_reason = "managed by orchestra-runner"
            cmd = codex_cmd
        else:
            self._process_group, self._scope_reason = RuntimeProcessGroup.create(orchestrator=self._is_orchestrator)
            self._hibernate_safe = self._process_group is not None
            if self._process_group is None:
                logger.warning("Codex hibernation unavailable: %s", self._scope_reason)
            cmd = self._process_group.command(codex_cmd) if self._process_group else codex_cmd
        child_stdin = child_stdout = our_stdin = our_stdout = None
        try:
            spawn_started = time.monotonic()
            if use_runner:
                from app.runner_client import RemoteProcess, get_shared_runner_client, sanitize_runner_id

                client = get_shared_runner_client(self._runner_socket_override)
                proc_id = sanitize_runner_id(
                    f"codex-{(self.app_session_id or 'anon')[:12]}-{uuid.uuid4().hex[:12]}",
                    prefix="codex",
                )
                cgroup_leaf = "orchestrators" if self._is_orchestrator else "agents/workers"
                remote_proc = await RemoteProcess.spawn(
                    client,
                    proc_id=proc_id,
                    cmd=cmd,
                    cwd=self.cwd,
                    env=env,
                    cgroup_leaf=cgroup_leaf,
                    stream_limit=CODEX_STREAM_LIMIT,
                )
                self.attach_runner_process(remote_proc)
                self._log_connect_stage("cli_spawn", spawn_started)
            else:
                from app.agent_cgroups import agent_process_options

                child_stdin, child_stdout, our_stdin, our_stdout = self.new_child_pipes()
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd, stdin=child_stdin, stdout=child_stdout,
                    stderr=asyncio.subprocess.PIPE, env=env, cwd=self.cwd,
                    limit=CODEX_STREAM_LIMIT,
                    **agent_process_options(self._is_orchestrator),
                )
                self._log_connect_stage("cli_spawn", spawn_started)
                if our_stdin is not None:
                    # Ownership passes at the CALL, not on success: half-attached, one of these
                    # already belongs to a live transport and the cleanup below cannot tell which.
                    attach_in, attach_out = our_stdin, our_stdout
                    our_stdin = our_stdout = None
                    await self.attach_owned_pipes(attach_in, attach_out,
                                                  limit=CODEX_STREAM_LIMIT)
                    # Only now drop our copies of the CLI's own ends: the child has had them
                    # since the spawn, and keeping ours open would stop it from ever seeing EOF.
                    # Closing them AFTER wiring also means a failed wiring leaves them in hand,
                    # so the CLI dies on EOF instead of hanging on a pipe nobody reads.
                    fd, child_stdin = child_stdin, None
                    os.close(fd)
                    fd, child_stdout = child_stdout, None
                    os.close(fd)
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            metadata_only_resume = self._history_import is None and bool(self._thread_id)
            initialize_params = {
                "clientInfo": {
                    "name": "orchestra",
                    "title": "Orchestra",
                    "version": "1",
                },
            }
            if self._history_import or metadata_only_resume:
                initialize_params["capabilities"] = {"experimentalApi": True}
            initialize_started = time.monotonic()
            await self._request("initialize", initialize_params)
            self._log_connect_stage("cli_initialize", initialize_started)
            await self._notify("initialized", {})
            params = {
                "cwd": self.cwd,
                "model": self.model,
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
            }
            if self._account:
                # The account home is shared by its sessions. Send each thread's MCP
                # credentials over private stdio, never via argv or a shared config.
                params["config"] = tomllib.loads(self._trusted_project_toml() + "\n" + self._mcp_servers_toml())
            history_import = self._history_import
            developer_instructions = self.system_prompt
            if history_import:
                developer_instructions = "\n\n".join(filter(None, (
                    developer_instructions,
                    HISTORICAL_TOOL_INSTRUCTION,
                )))
            if developer_instructions:
                params["developerInstructions"] = developer_instructions
            requested_thread_id = self._thread_id
            if history_import:
                params["threadId"] = history_import.thread_id
                params["history"] = list(history_import.history)
                resume_started = time.monotonic()
                result = await self._request("thread/resume", params)
                self._log_connect_stage("cli_thread_resume_import", resume_started)
            elif requested_thread_id:
                params["threadId"] = requested_thread_id
                # The app-server otherwise reconstructs and serializes the complete native
                # history into one JSONL response. Image-heavy threads have exceeded 16 MiB
                # in production; Orchestra only needs the live subscription and thread id.
                params["excludeTurns"] = True
                resume_started = time.monotonic()
                try:
                    result = await self._request("thread/resume", params)
                except Exception as error:
                    if "no rollout found for thread id" not in str(error).lower():
                        raise
                    logger.warning("Codex rollout missing; starting fresh thread with Orchestra handoff")
                    self._thread_id = None
                    requested_thread_id = None
                    self.resume_failed = True
                    fresh = {key: value for key, value in params.items() if key not in {"threadId", "excludeTurns"}}
                    result = await self._request("thread/start", fresh)
                self._log_connect_stage("cli_thread_resume", resume_started)
            else:
                start_started = time.monotonic()
                result = await self._request("thread/start", params)
                self._log_connect_stage("cli_thread_start", start_started)
            thread_id = ((result.get("thread") or {}).get("id"))
            if not thread_id:
                raise RuntimeError("Codex app-server returned no thread id")
            if requested_thread_id and not history_import and thread_id != requested_thread_id:
                raise RuntimeError(
                    "Codex app-server resumed a different thread: "
                    f"requested={requested_thread_id}, returned={thread_id}"
                )
            self._thread_id = thread_id
            if not history_import and not requested_thread_id:
                self._new_usage_thread = True
                self._last_accounted_totals = self._thread_usage_total = None
                self._usage_gap = False
                self._rollout_path = None
            elif history_import:
                self._new_usage_thread = False
            if history_import or requested_thread_id:
                # App-server pins the MCP tool snapshot to a native thread.  Restarting
                # the CLI and resuming that thread applies removals, but newly added
                # tools stay absent until the supported reload RPC queues a refresh for
                # the next active turn.  This preserves thread/context continuity while
                # making restart-cli a real tool-registry refresh.
                reload_started = time.monotonic()
                await self._request("config/mcpServer/reload", None)
                self._log_connect_stage("mcp_reload", reload_started)
            self._history_import = None
            self._rollout_path = None
            self._teardown_error = None
        except BaseException:
            # Raw descriptors that never reached a transport are ours alone to close; the
            # ones already handed to `attach_owned_pipes` are cleared above and closed by
            # `disconnect()`, so nothing is closed twice.
            for fd in (child_stdin, child_stdout, our_stdin, our_stdout):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            await self.disconnect()
            raise

    def _build_user_input_items(self, message: str) -> list[dict]:
        from app.models import NATIVE_CODEX_AUDIO_MODELS

        items: list[dict] = [{"type": "text", "text": message}]
        if self.model in NATIVE_CODEX_AUDIO_MODELS:
            from app.native_voice import build_codex_local_audio_inputs

            items.extend(build_codex_local_audio_inputs(message, UPLOADS_DIR))
        return items

    async def send_turn_guard_hint(self, message: str) -> None:
        turn_id = self._active_turn_id
        if turn_id and self.is_alive and self._thread_id:
            if self._account:
                await self._verify_access()
            await self._request("turn/steer", {
                "threadId": self._thread_id,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": message}],
            })

    async def send(self, message: str) -> None:
        if self._evaluation_actor_id and self._evaluation_stopped:
            raise RuntimeError("evaluation backend stopped; generation is forbidden")
        await self._verify_access()
        if self._recycle_after_turn and not self._active_turn_id:
            self._recycle_after_turn = False
            await self.disconnect()
            await self.connect()
        elif self._teardown_error or not self.is_alive or self._transport_closed():
            await self.connect()
        if not self._thread_id:
            raise RuntimeError("Codex thread is not initialized")
        if self._compact_operation and self._compact_operation.waiting:
            raise RuntimeError("Codex context compact already in progress; queue this message")
        if self._starting_user_turn is not None:
            raise RuntimeError("Codex turn is starting; queue this message")

        user_input = self._build_user_input_items(message)
        turn_id = self._active_turn_id
        if turn_id:
            try:
                await self._request("turn/steer", {
                    "threadId": self._thread_id,
                    "expectedTurnId": turn_id,
                    "input": user_input,
                })
            except CodexProtocolError as error:
                rejection = _submission_rejection("turn/steer", error)
                if rejection is None:
                    raise
                if isinstance(rejection, CodexSteerTurnEndedError) and self._active_turn_id == turn_id:
                    self._active_turn_id = None
                raise rejection from error
            return
        if self.turn_settling:
            # The server completed the old turn but session.py has not left its event
            # iterator yet. Queue at the session layer so the new turn gets a listener.
            raise DeliveryDeferred("Codex turn is settling; queue this message")

        self._clear_deferred_control()
        await self._reload_stale_managed_config_before_turn()

        self._context_generation += 1
        self._last_turn_error = {}
        self._begin_turn_accounting()
        self._started_items.clear()
        self._tool_item_started_monotonic.clear()
        self._tool_item_intervals.clear()
        self._tool_item_completed_ids.clear()
        self._tool_item_intervals_missing = 0
        self._active_turn_started_monotonic = time.monotonic()
        early_notifications: list[dict] = []
        self._starting_user_turn = early_notifications
        try:
            params = {
                "threadId": self._thread_id,
                "input": user_input,
                "model": self.model,
                "effort": self.reasoning_effort,
            }
            speed = None
            self._active_turn_speed = None
            if self._speed_source is not None and self.model in CODEX_FAST_ALLOWANCE:
                speed = self._speed_source()
                # A turn override keeps any external thread settings separate and
                # does not change the tier of a turn receiving a steer.
                params["serviceTierForTurn"] = "priority" if speed == "fast" else "default"
            if self._evaluation_actor_id and self._evaluation_stopped:
                raise RuntimeError("evaluation backend stopped before turn/start")
            if self._remote_proc is not None:
                from app.runner_client import runner_turn_deadline_s, sanitize_runner_id

                self._request_seq += 1
                request_id = self._request_seq
                runner_turn_id = sanitize_runner_id(
                    f"codex-{(self.app_session_id or 'anon')[:12]}-{uuid.uuid4().hex[:12]}",
                    prefix="codex",
                )
                cmd_id = sanitize_runner_id(f"start-{runner_turn_id}", prefix="start")
                deadline_at = time.time() + runner_turn_deadline_s()
                self._active_runner_turn_id = runner_turn_id
                self._active_runner_command_id = cmd_id
                self._active_runner_rpc_id = request_id
                self._adopted_start_rpc_id = None
                self._active_runner_deadline_at = deadline_at
                self._last_seen_seq = 0
                self._last_durable_seq = 0
                self._pending_runner_ack = None
                self._has_db_session = self._refresh_has_db_session()
                self._notify_attachment(
                    "upsert",
                    turn_ref=runner_turn_id,
                    phase="starting",
                    payload=self._build_attachment_payload(after_seq=0),
                )
                future = asyncio.get_running_loop().create_future()
                self._pending_requests[request_id] = future
                stdin_frame = (
                    json.dumps(
                        self._envelope({"method": "turn/start", "id": request_id, "params": params}),
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode()
                from app.runner_client import RunnerRpcError, RunnerUnavailableError

                try:
                    async with self._write_lock:
                        await self._remote_proc.begin_turn(
                            turn_id=runner_turn_id,
                            command_id=cmd_id,
                            stdin_frame=stdin_frame,
                            deadline_at=deadline_at,
                        )
                    result = await future
                    result = result if isinstance(result, dict) else {}
                except BaseException as exc:
                    if not self._detached and isinstance(
                        exc, (CodexProtocolError, RunnerUnavailableError, RunnerRpcError)
                    ):
                        self._notify_attachment("clear", turn_ref=runner_turn_id)
                        if self._active_runner_turn_id == runner_turn_id:
                            self._active_runner_turn_id = None
                            self._active_runner_command_id = None
                            self._active_runner_rpc_id = None
                            self._active_runner_deadline_at = None
                    raise
                finally:
                    self._pending_requests.pop(request_id, None)
            else:
                result = await self._request("turn/start", params)
            turn_id = ((result.get("turn") or {}).get("id"))
            if not turn_id:
                raise RuntimeError("Codex app-server returned no turn id")
            self._active_turn_id = turn_id
            self._active_turn_speed = speed
            if self._remote_proc is not None and self._active_runner_turn_id:
                self._notify_attachment(
                    "upsert",
                    turn_ref=self._active_runner_turn_id,
                    phase="active",
                    payload=self._build_attachment_payload(after_seq=self._last_durable_seq),
                )
        except CodexProtocolError as error:
            rejection = _submission_rejection("turn/start", error)
            if rejection is None:
                raise
            raise rejection from error
        finally:
            self._starting_user_turn = None
            for notification in early_notifications:
                self._route_notification(notification)

    async def events(self) -> AsyncIterator[AgentEvent]:
        if not self.is_alive:
            return
        expected_turn_id = self._active_turn_id
        self._events_active = True
        try:
            while True:
                timeout = CODEX_SILENCE_HEARTBEAT_SECONDS
                if self.deferred_interrupt_pending:
                    deadline = self._deferred_terminal_deadline
                    if deadline is not None:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            for event in await self._fail_deferred_interrupt(
                                "deferred_interrupt_timeout",
                                "Deferred interrupt did not produce a native terminal in time",
                            ):
                                yield event
                            return
                        timeout = min(timeout, remaining)
                try:
                    message = await asyncio.wait_for(
                        self._notifications.get(),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    if self.deferred_interrupt_pending:
                        for event in await self._fail_deferred_interrupt(
                            "deferred_interrupt_timeout",
                            "Deferred interrupt did not produce a native terminal in time",
                        ):
                            yield event
                        return
                    if not self._active_turn_id:
                        return
                    yield AgentEvent(
                        "thinking_stream",
                        "Still working · no new events for 30s. Steered messages wait for the next model checkpoint.",
                        {"activity": "waiting", "item_id": self._active_turn_id},
                    )
                    continue
                method = message.get("method", "")
                if method == "_detached":
                    return
                if expected_turn_id is None and self._active_turn_id:
                    expected_turn_id = self._active_turn_id
                params = message.get("params") or {}
                thread_id = params.get("threadId")
                if thread_id and self._thread_id and thread_id != self._thread_id:
                    continue
                if not self._lifecycle_belongs_to_turn(
                    message,
                    expected_turn_id,
                    adopt_unknown=bool(self._adopted_start_rpc_id is not None),
                ):
                    continue
                if expected_turn_id is None and method in ("turn/started", "turn/completed"):
                    adopted_tid = str(((params.get("turn") or {}).get("id")) or "")
                    if adopted_tid:
                        expected_turn_id = adopted_tid
                event_turn_id = self._notification_turn_id(message)
                if (self._is_compaction_notification(message)
                        and (event_turn_id and expected_turn_id and event_turn_id != expected_turn_id
                             or message.get("_codex_idle_compaction"))):
                    continue
                if self._quarantine_deferred_assistant(message):
                    continue
                control = None
                if not self._deferred_control:
                    control = self._deferred_control_from_notification(
                        message, expected_turn_id,
                    )
                    if control:
                        self._deferred_control = control
                        self._deferred_control_turn_id = str(params.get("turnId") or "")
                converted = self._convert_notification(message)
                runner_meta = message.get("_runner_meta")
                if isinstance(runner_meta, dict) and self._active_runner_turn_id:
                    converted = await self._commit_runner_events(runner_meta, converted, message)
                elif method == "_process/exited" and self._active_runner_turn_id:
                    converted = self._tag_runner_terminal_events(converted)
                for event in converted:
                    yield event
                if control:
                    if not await self.interrupt():
                        for event in await self._fail_deferred_interrupt(
                            "deferred_interrupt_failed",
                            "Deferred interrupt request was not acknowledged",
                        ):
                            yield event
                        return
                    self._deferred_terminal_deadline = (
                        asyncio.get_running_loop().time()
                        + DEFERRED_INTERRUPT_TERMINAL_TIMEOUT_SECONDS
                    )
                if method in ("turn/completed", "_process/exited"):
                    return
        finally:
            self._events_active = False
            if not self._detached and not self._has_db_session and self.has_pending_step_ack:
                await self._ack_runner_step(committed=False)

    def _deferred_control_from_notification(
        self, message: dict, expected_turn_id: str | None,
    ) -> dict | None:
        if message.get("method") != "item/completed":
            return None
        params = message.get("params") or {}
        thread_id = str(params.get("threadId") or "")
        turn_id = str(params.get("turnId") or "")
        if (
            not thread_id
            or thread_id != self._thread_id
            or not turn_id
            or turn_id != expected_turn_id
            or turn_id != self._active_turn_id
        ):
            return None
        item = params.get("item") or {}
        if (
            item.get("type") != "mcpToolCall"
            or item.get("server") != "orchestra"
            or item.get("tool") != "codex_review"
            or item.get("error")
        ):
            return None
        result = item.get("result")
        if not isinstance(result, dict) or result.get("isError") is True:
            return None
        structured = result.get("structuredContent")
        if not isinstance(structured, dict) or structured.get("error") is not None:
            return None
        control = structured.get("result")
        expected_keys = {"kind", "origin", "job_id", "event_id", "turn_control"}
        if not isinstance(control, dict) or set(control) != expected_keys:
            return None
        job_id = control.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            return None
        if control != {
            "kind": "deferred_job",
            "origin": "orchestra.bg_jobs",
            "job_id": job_id,
            "event_id": f"bgjob:v1:{job_id}:completed",
            "turn_control": "interrupt",
        }:
            return None
        return dict(control)

    def _quarantine_deferred_assistant(self, message: dict) -> bool:
        turn_id = self._deferred_control_turn_id
        if not turn_id:
            return False
        params = message.get("params") or {}
        if str(params.get("turnId") or "") != turn_id:
            return False
        method = message.get("method")
        if method == "item/agentMessage/delta":
            return True
        return bool(
            method == "item/completed"
            and (params.get("item") or {}).get("type") == "agentMessage"
        )

    async def _fail_deferred_interrupt(
        self, stop_reason: str, message: str,
    ) -> list[AgentEvent]:
        turn_id = self._deferred_control_turn_id or self._active_turn_id or ""
        timing = self._finish_turn_timing()
        control = dict(self._deferred_control or {})
        self._active_turn_id = None
        self._clear_deferred_control()
        disconnect_error = ""
        try:
            await self.disconnect()
        except Exception as exc:
            disconnect_error = f"; disconnect failed: {type(exc).__name__}: {exc}"
        detail = f"{message}{disconnect_error}"
        usage = TurnUsage(
            AggregateUsage.normalized(accuracy="unknown"),
            current_context(
                None,
                self._model_context_window,
                unknown_reason="Codex deferred interrupt ended without native usage",
            ),
        )
        metadata = {
            "event_id": turn_id,
            "session_id": self._thread_id,
            "ok": False,
            "stop_reason": stop_reason,
            "cost_usd": 0,
            "cost_unaccounted": True,
            **timing,
            **usage.metadata(),
            "model_error": "error",
            "errors": [detail],
            "deferred_control": control,
        }
        return [
            AgentEvent("error", detail, {"model_error": "error"}),
            AgentEvent(
                "turn_end",
                f"stop_reason={stop_reason}",
                metadata=metadata,
                usage=usage,
            ),
        ]

    def _tag_runner_terminal_events(self, events: list[AgentEvent]) -> list[AgentEvent]:
        turn_ref = self._active_runner_turn_id or ""
        if not turn_ref:
            return events
        for ev in events:
            if ev.type == "turn_end":
                self._pending_runner_completion = None
                native_turn_id = str(ev.metadata.get("event_id") or "")
                if native_turn_id and not native_turn_id.startswith("rt:"):
                    ev.metadata["provider_turn_id"] = native_turn_id
                ev.metadata["event_id"] = f"rt:runner:{turn_ref}:turn_end"
                ev.metadata["runtime_turn_ref"] = f"rt:runner:{turn_ref}"
                self._pending_runner_ack = (
                    turn_ref,
                    max(
                        self._last_seen_seq,
                        getattr(self._remote_proc, "last_seen_seq", 0) or 0,
                    ),
                    getattr(self._remote_proc, "terminal_digest", None),
                )
        return events

    def _complete_runner_codex_steers_sync(self, native_turn_id: str) -> None:
        if not native_turn_id or not self.app_session_id:
            return
        try:
            from app import db, mailbox

            row = db.get_session(self.app_session_id)
            if row and row.get("name") and row.get("scope"):
                mailbox.complete_codex_steers(str(row["name"]), str(row["scope"]), native_turn_id)
        except Exception as exc:
            logger.warning("Codex runner steer completion failed for %s: %s", native_turn_id, exc)

    async def _commit_runner_events(
        self,
        runner_meta: dict,
        events: list[AgentEvent],
        raw_message: dict,
    ) -> list[AgentEvent]:
        from app import db

        turn_ref = str(runner_meta.get("turn_id") or self._active_runner_turn_id or "")
        seq = int(runner_meta.get("seq") or 0)
        if not turn_ref or seq <= 0:
            return events
        if seq > self._last_seen_seq:
            self._last_seen_seq = seq

        self._tag_runner_terminal_events(events)
        payload_hash = runner_frame_payload_hash(raw_message, runner_meta.get("sha256"))
        event_id = f"rt:runner:{turn_ref}:{seq}"

        durable_events = [
            ev for ev in events
            if ev.type in RUNNER_DURABLE_EVENT_TYPES and not (ev.metadata or {}).get("subagent_id")
        ]
        log_entries: list[dict] = []
        committed_events: list[AgentEvent] = []
        for idx, ev in enumerate(durable_events):
            rt_eid = event_id if idx == 0 else f"{event_id}:{idx}"
            ev.metadata["rt_event_id"] = rt_eid
            entry = runner_event_to_log_kwargs(self.app_session_id, ev, rt_eid)
            if entry is not None:
                log_entries.append(entry)
                committed_events.append(ev)

        if len(log_entries) > 1:
            log_arg: dict | list[dict] | None = log_entries
        elif len(log_entries) == 1:
            log_arg = log_entries[0]
        else:
            log_arg = None

        has_turn_end = any(ev.type == "turn_end" for ev in events)
        checkpoint = None
        if (self._has_db_session and self.app_session_id and not self._detached
                and turn_ref == self._active_runner_turn_id and not has_turn_end
                and seq > self._last_durable_seq):
            checkpoint = (self.app_session_id, self._build_attachment_payload(after_seq=seq))

        receipt_status = "committed"
        receipt_written = False
        try:
            receipt = await db.commit_runner_frame(
                turn_ref, seq, event_id, payload_hash, log_arg, checkpoint,
            )
            receipt_status = str(receipt.get("status") or "committed")
            receipt_written = receipt_status in ("committed", "duplicate")
        except db.RuntimeReceiptConflictError:
            raise
        except sqlite3.OperationalError:
            if self._has_db_session:
                raise

        prev_durable = self._last_durable_seq
        if seq > self._last_durable_seq:
            self._last_durable_seq = seq

        if receipt_status == "committed" and committed_events:
            for ev in committed_events:
                ev.metadata["rt_committed"] = True

        frame_sha = runner_meta.get("sha256")
        if (has_turn_end and receipt_written and turn_ref == self._active_runner_turn_id
                and raw_message.get("method") == "turn/completed" and isinstance(frame_sha, str)):
            self._pending_runner_completion = (turn_ref, seq, frame_sha)
        if has_turn_end:
            for ev in events:
                if ev.type == "turn_end" and ev.metadata.get("ok", True):
                    native_tid = str(ev.metadata.get("provider_turn_id") or "")
                    if native_tid:
                        await asyncio.to_thread(self._complete_runner_codex_steers_sync, native_tid)
        if self._last_durable_seq > prev_durable and not self._detached:
            if not has_turn_end:
                if checkpoint is None:
                    self._notify_attachment(
                        "upsert",
                        turn_ref=turn_ref,
                        phase="active",
                        payload=self._build_attachment_payload(after_seq=self._last_durable_seq),
                    )
                if self._remote_proc is not None:
                    with suppress(Exception):
                        await self._remote_proc.ack(self._last_durable_seq, turn_id=turn_ref)

        if receipt_status == "duplicate":
            return [ev for ev in events if ev.type not in RUNNER_REPLAY_SKIP_EVENT_TYPES]
        return events

    @staticmethod
    def _lifecycle_belongs_to_turn(
        message: dict,
        expected_turn_id: str | None,
        *,
        adopt_unknown: bool = False,
    ) -> bool:
        method = message.get("method", "")
        if method not in ("turn/started", "turn/completed"):
            return True
        received_turn_id = str(
            (((message.get("params") or {}).get("turn") or {}).get("id")) or ""
        )
        if adopt_unknown and not expected_turn_id and received_turn_id:
            return True
        if received_turn_id == expected_turn_id:
            return True
        logger.debug(
            "Codex ignored lifecycle event for another turn: "
            "method=%s received_turn_id=%s expected_turn_id=%s",
            method,
            received_turn_id,
            expected_turn_id,
        )
        return False

    async def interrupt(self) -> bool:
        compact = self._compact_operation
        turn_id = self._active_turn_id or (compact.turn_id if compact else None)
        if not turn_id or not self._thread_id or not self.is_alive:
            return False
        try:
            await asyncio.wait_for(self._request("turn/interrupt", {
                "threadId": self._thread_id,
                "turnId": turn_id,
            }), timeout=5)
            return True
        except Exception as exc:
            logger.warning("Codex turn interrupt failed: %s", exc)
            return False

    async def compact_context(self, *, auto_guard: Callable[[], bool] | None = None) -> dict:
        """Await ACK, compaction evidence and a successful terminal as one operation."""
        # A session installs its publication hook before starting the coroutine.
        # Capture it per operation, including across cancellation. A later failed
        # attempt cannot replace the unresolved operation's observer.
        observer, self._compact_reconciler = self._compact_reconciler, None

        def deferred():
            return auto_guard is not None and (not auto_guard() or not self.auto_compact_ready)

        if deferred():
            return {"ok": False, "deferred": True}
        await self._verify_access()
        if deferred():
            return {"ok": False, "deferred": True}
        if not self.is_alive or self._reader_failure is not None or self._stdout_closed:
            raise RuntimeError("Codex app-server is not running or its transport is closed")
        if not self._thread_id:
            raise RuntimeError("Codex thread is not initialized")
        if self._active_turn_id or self._events_active or self._starting_user_turn is not None:
            raise RuntimeError("cannot compact Codex context during an active turn")
        if self.compact_pending:
            raise RuntimeError("Codex context compact already in progress (possibly unresolved)")

        self._compact_sequence += 1
        future = asyncio.get_running_loop().create_future()
        op = _CompactOperation(
            self._compact_sequence, self._thread_id, future, self._transport_generation,
            max_tokens=self._model_context_window,
            context_generation=self._context_generation,
            on_reconciled=observer,
        )

        def reserve():
            self._compact_operation = op
            self._compact_future = future

        async def submit():
            if auto_guard is not None:
                # create_task yields once more. Claim the idle thread in the
                # same iteration as the write, never leaving a phantom owner.
                if deferred():
                    return False
                reserve()
            await self._request("thread/compact/start", {"threadId": op.thread_id})
            return True

        if auto_guard is None:
            reserve()
        # ACK and notifications are independent. A definitive error/EOF must also
        # wake a caller whose ACK is missing; notifications may precede the ACK.
        request = asyncio.create_task(submit())
        try:
            async with asyncio.timeout(CODEX_COMPACT_TIMEOUT_SECONDS):
                await asyncio.wait((request, future), return_when=asyncio.FIRST_COMPLETED)
                if future.done() and future.exception() is not None:
                    return await future
                if not await request:
                    return {"ok": False, "deferred": True}
                op.acknowledged = True
                op.times["ack"] = round(time.monotonic() - op.started_at, 3)
                self._finish_compact_if_ready(op)
                result = await asyncio.shield(future)
                # Include usage delivered immediately after C/T in the same batch.
                await asyncio.sleep(0)
            result["context_tokens"] = op.context_tokens
            result["max_tokens"] = op.max_tokens
            op.outcome = "success"
            return result
        except TimeoutError as exc:
            op.outcome = "timeout"
            op.caller_stage = op.stage
            error = TimeoutError(
                f"Codex compact timed out after {CODEX_COMPACT_TIMEOUT_SECONDS:g}s "
                f"while waiting for {op.stage}; remote outcome={op.remote_outcome}"
            )
            error.compact_diagnostics = op.diagnostics()
            raise error from exc
        except asyncio.CancelledError:
            op.outcome = "cancelled"
            op.caller_stage = op.stage
            raise
        except CodexProtocolError:
            # An RPC rejection is positive evidence that this request did not start.
            op.outcome = "rejected"
            op.remote_outcome = "rejected"
            self._release_compact(op)
            raise
        except Exception as exc:
            op.outcome = "failed"
            exc.compact_diagnostics = op.diagnostics()
            raise
        finally:
            op.waiting = False
            if not request.done():
                request.cancel()
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
            if self._compact_future is future:
                self._compact_future = None
                if op.terminal is not None:
                    self._release_compact(op)
                self._last_compact = op
                self._log_compact_state(op)
            await asyncio.gather(request, return_exceptions=True)

    @staticmethod
    def _log_compact_state(op: _CompactOperation) -> None:
        logger.info("Codex compact state %s", json.dumps(op.diagnostics(), sort_keys=True))

    def _release_compact(self, op: _CompactOperation) -> None:
        if self._compact_operation is op:
            self._compact_operation = None
        if op.turn_id and op.turn_id not in self._retired_compact_turns:
            self._retired_compact_turns.add(op.turn_id)
        self._last_compact = op
        observer, op.on_reconciled = op.on_reconciled, None
        if observer is not None and op.late:
            # The original caller result is immutable. Publish a separate terminal
            # observation, with usage owned by this operation rather than a user turn.
            result = {
                "ok": (op.acknowledged and op.started and op.compacted
                       and op.terminal == "completed"
                       and (not op.error or op.error.get("willRetry") is True)
                       and op.outcome in ("timeout", "cancelled")),
                "context_tokens": op.context_tokens,
                "max_tokens": op.max_tokens,
                "fresh": (op.transport_generation == self._transport_generation
                          and op.thread_id == self._thread_id
                          and op.context_generation == self._context_generation),
                "compact_diagnostics": op.diagnostics(),
            }
            try:
                observer(result)
            except Exception:
                logger.exception("Codex compact reconciliation observer failed")

    def _fail_compact_transport(self, error: BaseException) -> None:
        op = self._compact_operation
        if op is None:
            return
        if op.terminal is None:
            op.remote_outcome = "transport_closed"
        op.late = not op.waiting
        if not op.future.done():
            op.future.set_exception(error)
        self._release_compact(op)
        self._log_compact_state(op)

    async def _disconnect_direct(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(
                    asyncio.shield(proc.wait()),
                    timeout=CODEX_PROCESS_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def _finalize_disconnect(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(RuntimeError("Codex app-server disconnected"))
        self._pending_requests.clear()
        self._fail_compact_transport(
            RuntimeError("Codex app-server disconnected during context compact")
        )
        await self.teardown_owned_pipes()
        self._remote_proc = None
        self._proc = None
        self._process_group = None
        self._reader_task = None
        self._stderr_task = None
        self._active_turn_id = None
        self._active_runner_turn_id = None
        self._active_runner_command_id = None
        self._active_runner_rpc_id = None
        self._adopted_start_rpc_id = None
        self._active_runner_deadline_at = None
        self._pending_runner_ack = None
        self._turn_compaction = None
        self._clear_deferred_control()
        self._teardown_error = None

    async def disconnect(self) -> None:
        if self._evaluation_actor_id:
            self._evaluation_stopped = True
        remote = self._remote_proc
        proc = self._proc
        if remote is None and proc is None and self._process_group is None:
            return
        self._disconnecting = True
        try:
            if self._active_turn_id and proc and proc.returncode is None:
                await self.interrupt()
            if remote is not None:
                await remote.kill(signal="SIGTERM", grace_s=CODEX_PROCESS_TIMEOUT_SECONDS)
            elif self._process_group:
                await self._process_group.stop(proc, CODEX_PROCESS_TIMEOUT_SECONDS)
            elif proc:
                await self._disconnect_direct(proc)
            if self._active_runner_turn_id:
                self._notify_attachment("clear", turn_ref=self._active_runner_turn_id)
            await self._finalize_disconnect()
        except BaseException as exc:
            self._teardown_error = f"{type(exc).__name__}: {exc}"
            raise

    async def _read_stdout(self) -> None:
        stream = self._out
        if stream is None:
            return
        generation = self._transport_generation
        proc = self._proc
        notifications = self._notifications
        cancelled = False
        try:
            while True:
                try:
                    raw = await stream.readline()
                except ValueError as exc:
                    if generation != self._transport_generation:
                        return
                    error_text = str(exc)
                    if error_text not in CODEX_OVERSIZE_READLINE_ERRORS:
                        self._reader_failure = exc
                        raise
                    failure = CodexOversizedRecordError(
                        "Codex app-server emitted an oversized JSONL record; "
                        f"aborting the poisoned transport at the "
                        f"{CODEX_STREAM_LIMIT} byte limit"
                    )
                    self._reader_failure = failure
                    self._terminal_reader_failure = True
                    self._active_turn_id = None
                    logger.error("%s", failure)
                    for future in self._pending_requests.values():
                        if not future.done():
                            future.set_exception(failure)
                    self._fail_compact_transport(failure)
                    await self._abort_oversized_transport()
                    await notifications.put({
                        "method": "_process/exited",
                        "params": {
                            "returncode": getattr(self._proc, "returncode", None),
                            "stderr": sanitize_sensitive_text(self._last_stderr).strip(),
                            "reader_failure": str(failure),
                        },
                    })
                    return
                if generation != self._transport_generation:
                    return
                if not raw:
                    break
                runner_meta = None
                remote = self._remote_proc
                if remote is not None:
                    r_tid, r_seq, r_sha = remote.consume_stdout_line(len(raw))
                    if r_tid and r_seq is not None and r_tid == self._active_runner_turn_id:
                        runner_meta = {"turn_id": r_tid, "seq": r_seq, "sha256": r_sha}
                        if r_seq > self._last_seen_seq:
                            self._last_seen_seq = r_seq
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    op = self._compact_operation
                    if op:
                        op.ignored["invalid_json"] = op.ignored.get("invalid_json", 0) + 1
                    logger.warning("Codex app-server emitted invalid JSONL")
                    continue
                request_id = message.get("id")
                if request_id is not None and message.get("method"):
                    # Autonomous workers have no interactive approval/elicitation UI.
                    # `approvalPolicy=never` prevents command prompts; reject any unexpected
                    # request explicitly instead of deadlocking.
                    resp_cmd_id = (
                        f"srvresp-{runner_meta['turn_id']}-{runner_meta['seq']}-{request_id}"
                        if runner_meta is not None
                        else None
                    )
                    await self._write({
                        "id": request_id,
                        "error": {
                            "code": -32601,
                            "message": (
                                f"Orchestra does not implement client request "
                                f"{message.get('method')}"
                            ),
                        },
                    }, command_id=resp_cmd_id)
                    continue
                if request_id is not None:
                    # We issue only integer IDs. JSON booleans and floats can
                    # alias integer dict keys but cannot answer our requests.
                    if type(request_id) is not int:
                        continue
                    future = self._pending_requests.get(request_id)
                    if future and not future.done():
                        err_obj = message.get("error")
                        if isinstance(err_obj, dict):
                            self._classify_route_error(err_obj)
                        if (("error" in message) == ("result" in message)
                                or "method" in message or message.get("jsonrpc", "2.0") != "2.0"):
                            future.set_exception(RuntimeError("Ambiguous Codex RPC response"))
                        elif "error" in message:
                            # Recheck only error frames. Last-key-wins decoding
                            # could otherwise turn an ambiguous reply into a retry.
                            try:
                                json.loads(raw, object_pairs_hook=_unique_rpc_fields)
                            except ValueError as exc:
                                future.set_exception(RuntimeError(str(exc)))
                                continue
                            if not isinstance(err_obj, dict):
                                future.set_exception(RuntimeError("Malformed Codex RPC error"))
                                continue
                            future.set_exception(
                                CodexProtocolError("request", err_obj)
                            )
                        else:
                            future.set_result(message.get("result") or {})
                    elif (
                        self._adopted_start_rpc_id is not None
                        and request_id == self._adopted_start_rpc_id
                    ):
                        if "error" in message:
                            err_obj = message.get("error") or {}
                            self._route_notification({
                                "method": "turn/completed",
                                "params": {
                                    "threadId": self._thread_id,
                                    "turn": {
                                        "id": self._active_turn_id or str(request_id),
                                        "status": "failed",
                                        "error": err_obj,
                                    },
                                },
                                **({"_runner_meta": runner_meta} if runner_meta else {}),
                            })
                        else:
                            adopted_turn = ((message.get("result") or {}).get("turn") or {}).get("id")
                            if adopted_turn and not self._active_turn_id:
                                self._active_turn_id = str(adopted_turn)
                                if self._active_runner_turn_id:
                                    self._notify_attachment(
                                        "upsert",
                                        turn_ref=self._active_runner_turn_id,
                                        phase="active",
                                        payload=self._build_attachment_payload(
                                            after_seq=self._last_durable_seq
                                        ),
                                    )
                    continue
                if message.get("method"):
                    if message["method"] == "mcpServer/startupStatus/updated":
                        params = message.get("params") or {}
                        name = params.get("name") or "unknown"
                        status = params.get("status") or "unknown"
                        self._log_connect_stage(f"mcp_{name}_{status}")
                    if runner_meta is not None:
                        message = {**message, "_runner_meta": runner_meta}
                    self._route_notification(message)
        except asyncio.CancelledError:
            cancelled = True
            return
        except Exception as exc:
            if generation != self._transport_generation:
                return
            if self._reader_failure is None:
                self._reader_failure = exc
            logger.exception("Codex app-server reader failed: %s", exc)
            if isinstance(exc, ValueError):
                raise
        finally:
            if cancelled or generation != self._transport_generation or self._detached:
                return
            self._stdout_closed = True
            if not self._terminal_reader_failure:
                # stdout EOF is a transport failure now, independently of when
                # proc.wait()/stderr drain finish. Wake ACK and lifecycle stages.
                transport_error = RuntimeError("Codex app-server transport closed during context compact")
                self._fail_compact_transport(transport_error)
                returncode = await proc.wait() if proc is not None else None
                if generation != self._transport_generation:
                    return
                stderr_task = self._stderr_task
                if stderr_task is not None and stderr_task is not asyncio.current_task():
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(stderr_task),
                            timeout=CODEX_PROCESS_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        stderr_task.cancel()
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        logger.warning("Codex stderr drain failed during exit: %s", exc)
                if generation != self._transport_generation:
                    return
                stderr = sanitize_sensitive_text(self._last_stderr).strip()
                message = (
                    f"Codex app-server exited with code {returncode}" if proc is not None
                    else "Codex app-server transport closed"
                )
                if stderr:
                    message = f"{message}: {stderr}"
                queued = getattr(notifications, "_queue", ())
                terminal_queued = False
                if self._reader_failure is not None and self._active_turn_id:
                    terminal_queued = any(
                        item.get("method") == "turn/completed"
                        and str(
                            (((item.get("params") or {}).get("turn") or {}).get("id"))
                            or ""
                        ) == self._active_turn_id
                        for item in queued
                    )
                    if terminal_queued and not self._terminal_reader_failure:
                        self._reader_failure = None
                reader_failure = self._reader_failure
                if reader_failure is not None and not terminal_queued:
                    self._active_turn_id = None
                if reader_failure is not None:
                    message = f"{message}; reader failure: {reader_failure}"
                error = RuntimeError(message)
                pending_error = (
                    reader_failure
                    if isinstance(reader_failure, CodexOversizedRecordError)
                    else error
                )
                for future in self._pending_requests.values():
                    if not future.done():
                        future.set_exception(pending_error)
                if not self._disconnecting and (
                    self._events_active
                    or self._active_turn_id
                    or reader_failure is not None
                    or returncode not in (None, 0)
                ) and not terminal_queued:
                    await notifications.put({
                        "method": "_process/exited",
                        "params": {
                            "returncode": returncode,
                            "stderr": stderr,
                            "reader_failure": str(reader_failure) if reader_failure else "",
                        },
                    })

    async def _abort_oversized_transport(self) -> None:
        """Stop only this app-server after JSONL framing becomes ambiguous."""
        with suppress(Exception):
            await self.teardown_owned_pipes()
        proc = self._proc
        if self._process_group:
            with suppress(Exception):
                self._process_group.kill()
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()

    def _record_token_usage(self, params: dict) -> None:
        turn_id = params.get("turnId")
        if turn_id and self._active_turn_id and turn_id != self._active_turn_id:
            return
        usage = params.get("tokenUsage") or {}
        total = usage.get("total")
        last = usage.get("last") or {}
        self._record_total(total)
        # A partial update invalidates the diagnostic, even if the context
        # display can retain its previous snapshot. Missing cache is not zero.
        self._last_call_cache = None
        if isinstance(last, dict) and self._optional_nonnegative_int(last.get("inputTokens")) is not None:
            cached = self._optional_nonnegative_int(last.get("cachedInputTokens"))
            self._last_call_usage = self._usage_breakdown({**last, "cachedInputTokens": cached})
            if turn_id and cached is not None and cached <= last["inputTokens"]:
                self._last_call_cache = (turn_id, cached)
        window = usage.get("modelContextWindow")
        if isinstance(window, int) and window > 0:
            self._model_context_window = window

    @staticmethod
    def _notification_turn_id(message: dict) -> str | None:
        params = message.get("params") or {}
        value = params.get("turnId") or (params.get("turn") or {}).get("id")
        return str(value) if value else None

    @staticmethod
    def _is_compaction_notification(message: dict) -> bool:
        return bool(
            message.get("method") in ("context/compacted", "thread/compacted")
            or (message.get("method") == "item/completed"
                and ((message.get("params") or {}).get("item") or {}).get("type")
                == "contextCompaction")
        )

    def _complete_compaction_from_notification(self, message: dict) -> bool:
        """Reduce owned protocol events at receive time, never behind a C waiter.

        Missing-ID success needs an exclusive S..T compact lifecycle; failures
        remain actionable before S inside the exclusive request window.
        Explicit foreign IDs never borrow that compatibility rule. Once the caller
        leaves, ordinary turns use their own turn/start ACK to disambiguate early
        events; they do not release or reuse the unresolved compact owner.
        """
        params = message.get("params") or {}
        thread_id = params.get("threadId")
        if thread_id and thread_id != self._thread_id:
            op = self._compact_operation
            if op:
                op.ignored["foreign_thread"] = op.ignored.get("foreign_thread", 0) + 1
            return True
        method = message.get("method", "")
        turn_id = self._notification_turn_id(message)
        if turn_id and turn_id in self._retired_compact_turns:
            return True
        is_compact = self._is_compaction_notification(message)
        item_id = str((params.get("item") or {}).get("id") or "") if is_compact else ""
        if item_id and item_id in self._seen_compact_items:
            return True
        op = self._compact_operation
        if op is None:
            if item_id:
                self._seen_compact_items.add(item_id)
            # Remember queued lifecycle evidence too: it cannot claim a later Q.
            if method == "turn/completed" and turn_id:
                self._retired_compact_turns.add(turn_id)
            return False
        if self._active_turn_id and turn_id == self._active_turn_id:
            if method == "turn/completed":
                self._retired_compact_turns.add(turn_id)
            if item_id:
                self._seen_compact_items.add(item_id)
            return False
        if self._active_turn_id and not turn_id:
            # ID-free legacy events are ambiguous once a user turn is active.
            # They cannot complete the detached compact or change its usage.
            op.ignored["ambiguous_user_overlap"] = op.ignored.get("ambiguous_user_overlap", 0) + 1
            return is_compact or method in ("error", "thread/tokenUsage/updated")
        if not thread_id or not turn_id:
            op.ignored["legacy_unscoped"] = op.ignored.get("legacy_unscoped", 0) + 1
        if op.turn_id is not None and turn_id and turn_id != op.turn_id:
            op.ignored["foreign_turn"] = op.ignored.get("foreign_turn", 0) + 1
            return True
        if method == "turn/started":
            if not op.started:
                op.started = True
                op.turn_id = op.turn_id or turn_id
                op.times["started"] = round(time.monotonic() - op.started_at, 3)
            return True
        if op.started and op.turn_id is None and turn_id:
            op.turn_id = turn_id
        # In legacy streams, S is the boundary for successful compact evidence.
        if not op.started:
            # A failure inside this exclusive request window is actionable even
            # if S/legacy IDs were lost. It cannot prove successful compaction.
            if method in ("error", "turn/completed"):
                op.turn_id = op.turn_id or turn_id
            else:
                return True
        if is_compact:
            op.compacted = True
            op.times.setdefault("compacted", round(time.monotonic() - op.started_at, 3))
            if item_id:
                self._seen_compact_items.add(item_id)
        elif method == "error":
            err_payload = params.get("error") or {}
            model_error = self._classify_route_error(err_payload)
            op.error = {**err_payload, "willRetry": params.get("willRetry")}
            op.times.setdefault("error", round(time.monotonic() - op.started_at, 3))
            if model_error in ("credentials", REQUEST_TOO_LARGE) or params.get("willRetry") is not True:
                self._fail_compact_operation(op, "error")
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            status = turn.get("status")
            op.terminal = status if status in ("completed", "failed", "interrupted") else "unsupported"
            op.remote_outcome = op.terminal
            # A retryable transport warning can precede a definitive size rejection.
            if turn.get("error") and (not op.error or (
                not op.future.done() and _is_codex_request_too_large(turn["error"])
            )):
                op.error = dict(turn["error"])
                self._classify_route_error(op.error)
            op.times.setdefault("terminal", round(time.monotonic() - op.started_at, 3))
            if op.terminal != "completed":
                self._fail_compact_operation(op, op.terminal)
            elif not op.started:
                self._fail_compact_operation(op, "completed without a preceding turn/started")
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            tokens = (usage.get("last") or {}).get("totalTokens")
            window = usage.get("modelContextWindow")
            op.context_tokens = self._optional_nonnegative_int(tokens)
            if isinstance(window, int) and not isinstance(window, bool) and window > 0:
                op.max_tokens = window
            # An old compact cannot overwrite last-call usage, cumulative totals
            # or the window of a newer user/model snapshot.
            if (op.context_generation == self._context_generation
                    and op.transport_generation == self._transport_generation
                    and op.thread_id == self._thread_id):
                self._record_total(usage.get("total"))
                if op.max_tokens:
                    self._model_context_window = op.max_tokens
            return True
        self._finish_compact_if_ready(op)
        if not op.waiting and op.terminal is not None:
            op.late = True
            self._release_compact(op)
            self._log_compact_state(op)
        # Compact may emit progress/tool records; none belong to a user consumer.
        return True

    @staticmethod
    def _finish_compact_if_ready(op: _CompactOperation) -> None:
        # Keep the waiter pending through ACK even when all notifications arrived
        # first. EOF must still be able to fail it while proc.wait is pending.
        if (op.acknowledged and op.started and op.compacted
                and op.terminal == "completed" and not op.future.done()):
            op.future.set_result({"ok": True, "thread_id": op.thread_id})

    @staticmethod
    def _fail_compact_operation(op: _CompactOperation, status: str) -> None:
        if op.future.done():
            return
        # Preserve a structured-only 413 across the exception boundary without its body.
        if _is_codex_request_too_large(op.error):
            detail = "HTTP 413"
        else:
            detail = sanitize_sensitive_text(str(op.error.get("message") or ""))
        error = RuntimeError(f"Codex compact {status}" + (f": {detail}" if detail else ""))
        op.future.set_exception(error)

    def _route_notification(self, message: dict) -> None:
        if self._starting_user_turn is not None:
            # ACK supplies the user turn ID, even if S/C/error precede it. Preserve
            # arrival order until it can be compared with the compact owner.
            self._starting_user_turn.append(message)
            return
        if self._complete_compaction_from_notification(message):
            return
        if message.get("method") == "thread/tokenUsage/updated":
            params = message.get("params") or {}
            turn_id = self._notification_turn_id(message)
            if not turn_id or not self._active_turn_id or turn_id == self._active_turn_id:
                self._record_token_usage(params)
        if (self._is_compaction_notification(message)
                and not self._notification_turn_id(message) and not self._active_turn_id):
            message = {**message, "_codex_idle_compaction": True}
        self._notifications.put_nowait(message)

    def _convert_notification(self, message: dict) -> list[AgentEvent]:
        method = message.get("method", "")
        params = message.get("params") or {}

        if method == "thread/started":
            thread_id = ((params.get("thread") or {}).get("id") or params.get("threadId"))
            if not thread_id:
                return []
            self._thread_id = thread_id
            self._rollout_path = None
            return [AgentEvent(
                "status",
                f"codex thread={thread_id}",
                metadata={"session_id": thread_id},
            )]

        if method == "turn/started":
            turn_id = ((params.get("turn") or {}).get("id"))
            if turn_id:
                self._active_turn_id = turn_id
                if self._active_turn_started_monotonic is None:
                    self._active_turn_started_monotonic = time.monotonic()
            return [AgentEvent("status", f"codex turn={turn_id} started")]

        if method == "thread/tokenUsage/updated":
            self._record_token_usage(params)
            return []

        if method == "error":
            error = params.get("error") or {}
            self._last_turn_error = error
            content = error.get("message") or "Codex error"
            from app.provider_safety import is_account_ban_payload
            is_permanent_ban = is_account_ban_payload(error) is not None
            model_error = self._classify_route_error(error)
            if is_permanent_ban and self.is_alive:
                asyncio.create_task(self.disconnect())
            if model_error == REQUEST_TOO_LARGE:
                # The terminal owns the single session diagnosis, even on willRetry.
                self._turn_compaction = None
                return []
            quota_exhausted = error.get("codexErrorInfo") in (
                "usageLimitExceeded", "sessionBudgetExceeded",
            )
            if params.get("willRetry") and not quota_exhausted and not is_permanent_ban:
                return [AgentEvent("status", f"codex reconnecting: {content}")]
            self._turn_compaction = None
            metadata = {"model_error": model_error}
            if model_error == "rate_limit":
                content = f"rate_limit: {content}"
            if quota_exhausted:
                metadata["codex_quota_exhausted"] = True
                metadata["provider_turn_id"] = params.get("turnId") or self._active_turn_id or ""
            return [AgentEvent("error", content, metadata=metadata)]

        if method == "model/rerouted":
            return [AgentEvent("status", f"model rerouted: {json.dumps(params, ensure_ascii=False)}")]

        if method in ("context/compacted", "thread/compacted"):
            self._turn_compaction = None
            return [AgentEvent("status", "codex context compacted")]

        if method in (
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/plan/delta",
        ):
            activity = "plan" if method == "item/plan/delta" else "reasoning"
            part = "plan" if method == "item/plan/delta" else ("summary" if method == "item/reasoning/summaryTextDelta" else "raw")
            base_item = str(params.get("itemId", "") or "")
            scoped_id = f"{base_item}:{part}" if base_item else part
            return [AgentEvent(
                "thinking_stream",
                params.get("delta", ""),
                metadata={
                    "activity": activity,
                    "thinking_part": part,
                    "item_id": scoped_id,
                },
            )]

        if method == "turn/plan/updated":
            return [AgentEvent("plan", json.dumps({
                "explanation": params.get("explanation"),
                "plan": params.get("plan") or [],
            }, ensure_ascii=False))]

        if method == "turn/diff/updated":
            return [AgentEvent(
                "turn_diff",
                params.get("diff", ""),
                metadata={"turn_id": params.get("turnId", "")},
            )]

        if method in (
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
        ):
            return [AgentEvent(
                "tool_stream",
                params.get("delta", ""),
                metadata={"tool_use_id": params.get("itemId", "")},
            )]

        if method == "item/commandExecution/terminalInteraction":
            return [AgentEvent(
                "tool_stream",
                params.get("stdin", ""),
                metadata={
                    "tool_use_id": params.get("itemId", ""),
                    "stream": "stdin",
                },
            )]

        if method == "item/fileChange/patchUpdated":
            return [AgentEvent(
                "tool_patch",
                json.dumps({"changes": params.get("changes") or []}, ensure_ascii=False),
                metadata={"tool_use_id": params.get("itemId", "")},
            )]

        if method == "item/started":
            item = params.get("item") or {}
            item_id = str(item.get("id") or "")
            if item_id:
                self._started_items.add(item_id)
            if self._item_belongs_to_active_turn(params):
                self._record_tool_item_started(item)
            return self._item_started(item)

        if method == "item/completed":
            item = params.get("item") or {}
            if self._item_belongs_to_active_turn(params):
                self._record_tool_item_completed(item, time.monotonic())
            return self._item_completed(item)

        if method == "item/mcpToolCall/progress":
            return [AgentEvent(
                "tool_stream",
                params.get("message", ""),
                metadata={"tool_use_id": params.get("itemId", "")},
            )]

        if method == "item/agentMessage/delta":
            return [AgentEvent("stream", params.get("delta", ""))]

        if method in ("warning", "guardianWarning", "deprecationNotice", "configWarning"):
            content = (
                params.get("message")
                or params.get("summary")
                or "Codex warning"
            )
            details = params.get("details")
            if details:
                content = f"{content}\n{details}"
            return [AgentEvent("warning", content)]

        if method == "mcpServer/startupStatus/updated":
            name = params.get("name") or "unknown"
            status = params.get("status") or "unknown"
            if status in ("starting", "ready"):
                return []
            detail = params.get("error") or params.get("failureReason") or ""
            content = f"codex mcp {name}: {status}"
            if detail:
                content = f"{content} — {detail}"
            event_type = "warning" if status in ("failed", "cancelled") else "status"
            return [AgentEvent(event_type, content)]

        if method in ("hook/started", "hook/completed"):
            run = params.get("run") or {}
            phase = "started" if method.endswith("/started") else "completed"
            label = run.get("eventName") or run.get("id") or "hook"
            status = run.get("status") or phase
            duration = run.get("durationMs")
            suffix = f" · {duration}ms" if duration is not None else ""
            if method == "hook/completed" and str(label).lower() == "pretooluse":
                entries = run.get("entries") or []
                reason = "\n".join(
                    str(entry.get("text") or "")
                    for entry in entries if isinstance(entry, dict)
                )
                if reason.startswith("POLICY VIOLATION ["):
                    return [AgentEvent("policy_violation", reason, metadata={
                        "tool_name": "Bash",
                    })]
            return [AgentEvent("status", f"codex hook {label}: {status}{suffix}")]

        if method in ("item/autoApprovalReview/started", "item/autoApprovalReview/completed"):
            phase = "started" if method.endswith("/started") else "completed"
            return [AgentEvent("status", f"codex approval review {phase}")]

        if method == "model/safetyBuffering/updated" and params.get("showBufferingUi"):
            reasons = ", ".join(params.get("reasons") or [])
            return [AgentEvent("warning", f"Codex safety buffering: {reasons or params.get('model', '')}")]

        if method == "turn/completed":
            turn = params.get("turn") or {}
            self._active_turn_id = None
            self._turn_compaction = None
            # A terminal lifecycle event proves that the poisoned record was not the
            # turn terminator; later clean EOF must not replay a stale failure.
            self._reader_failure = None
            return self._turn_completed(turn, usage=params.get("usage"))

        if method == "_process/exited":
            event_id = self._active_turn_id or ""
            self._active_turn_id = None
            speed = self._active_turn_speed
            self._active_turn_speed = None
            self._turn_compaction = None
            timing = self._finish_turn_timing()
            reader_failure = params.get("reader_failure") or ""
            model_error = "reader_failure" if reader_failure else "server_error"
            normalized_usage = TurnUsage(
                AggregateUsage.normalized(accuracy="unknown"),
                current_context(
                    None,
                    self._model_context_window,
                    unknown_reason="Codex exited before reporting current context",
                ),
            )
            return [AgentEvent("turn_end", "stop_reason=process_exit", metadata={
                "event_id": event_id,
                "session_id": self._thread_id,
                "ok": False,
                "stop_reason": f"process_exit_{params.get('returncode')}",
                "returncode": params.get("returncode"),
                "stderr_tail": params.get("stderr", ""),
                "model_error": model_error,
                "errors": [model_error],
                "reader_failure": reader_failure,
                "codex_speed": speed,
                "cost_usd": None if speed else 0,
                **timing,
                **normalized_usage.metadata(),
            }, usage=normalized_usage)]

        return []

    def _item_started(self, item: dict) -> list[AgentEvent]:
        item_type = item.get("type", "")
        item_id = str(item.get("id") or "")
        if item_type == "commandExecution":
            payload = {
                "command": item.get("command", ""),
                "cwd": item.get("cwd", self.cwd),
                "command_actions": item.get("commandActions") or [],
            }
            return [self._tool_use(
                "Bash",
                json.dumps(payload, ensure_ascii=False),
                item_id,
            )]
        if item_type == "fileChange":
            payload = {
                "changes": item.get("changes") or [],
                "status": item.get("status", ""),
            }
            return [self._tool_use(
                "FileChange",
                json.dumps(payload, ensure_ascii=False),
                item_id,
            )]
        if item_type == "mcpToolCall":
            server, tool = item.get("server", ""), item.get("tool", "")
            name = f"mcp__{server}__{tool}" if server else tool
            return [self._tool_use(
                name,
                _tool_arguments_json(item.get("arguments")),
                item_id,
                short_name=tool, guard_args=item.get("arguments"),
            )]
        if item_type == "dynamicToolCall":
            return [self._tool_use(
                item.get("tool", "tool"),
                _tool_arguments_json(item.get("arguments")),
                item_id,
                guard_args=item.get("arguments"),
            )]
        if item_type == "webSearch":
            return [self._tool_use(
                "WebSearch",
                json.dumps({
                    "query": item.get("query", ""),
                    "action": item.get("action"),
                }, ensure_ascii=False),
                item_id,
            )]
        if item_type == "imageView":
            return [self._tool_use(
                "ViewImage",
                json.dumps({"file_path": item.get("path", "")}, ensure_ascii=False),
                item_id,
            )]
        if item_type == "imageGeneration":
            return [self._tool_use(
                "ImageGeneration",
                json.dumps({"status": item.get("status", "")}, ensure_ascii=False),
                item_id,
            )]
        if item_type == "sleep":
            return [self._tool_use(
                "Sleep",
                json.dumps({"duration_ms": item.get("durationMs", 0)}),
                item_id,
            )]
        if item_type == "collabAgentToolCall":
            return self._collab_events(item, completed=False)
        if item_type == "contextCompaction":
            turn_id = self._active_turn_id
            if turn_id:
                current = self._turn_compaction
                if current is None or current[0] != turn_id:
                    current = (turn_id, time.time(), set())
                    self._turn_compaction = current
                # A second compaction item keeps the first start; the flag clears when
                # the last open item completes.
                current[2].add(str(item.get("id") or ""))
            return [AgentEvent("status", "codex compacting context")]
        return []

    def _item_completed(self, item: dict) -> list[AgentEvent]:
        item_type = item.get("type", "")
        item_id = str(item.get("id") or "")
        unseen = bool(item_id and item_id not in self._started_items)
        events: list[AgentEvent] = []

        if item_type == "agentMessage":
            text = item.get("text", "")
            if text:
                events.append(AgentEvent("text", text))
        elif item_type == "reasoning":
            parts = item.get("summary") or item.get("content") or []
            text = "\n".join(str(part) for part in parts if part)
            if text:
                events.append(AgentEvent("thinking", text, metadata={"activity": "reasoning", "item_id": item_id}))
        elif item_type == "plan":
            if item.get("text"):
                events.append(AgentEvent("thinking", item["text"], metadata={"activity": "plan", "item_id": item_id}))
        elif item_type == "commandExecution":
            if unseen:
                events.extend(self._item_started(item))
            output = item.get("aggregatedOutput")
            exit_code = item.get("exitCode")
            output_text = str(output) if output is not None else ""
            violation = re.search(
                r"POLICY VIOLATION \[([a-z0-9_]+)\]:[^\r\n]*", output_text,
            )
            if violation:
                refusal = violation.group(0)
                events.append(AgentEvent("policy_violation", refusal, metadata={
                    "rule": violation.group(1),
                    "tool_name": "Bash",
                    "tool_use_id": item_id,
                }))
            failed = violation is not None or (exit_code is not None and exit_code != 0)
            if output is not None or failed:
                result = output_text if output is not None else f"command exited with code {exit_code}"
                events.append(AgentEvent(
                    "tool_result",
                    result,
                    metadata={
                        "exit_code": exit_code,
                        "tool_use_id": item_id,
                        "tool_name": "Bash",
                        "is_error": failed,
                    },
                ))
        elif item_type == "fileChange":
            if unseen:
                events.extend(self._item_started(item))
            from app.harness_guards import fingerprint

            changes = item.get("changes")
            events.append(AgentEvent(
                "tool_result",
                json.dumps({
                    "status": item.get("status", ""),
                    "files": len(item.get("changes") or []),
                }, ensure_ascii=False),
                metadata={
                    "tool_use_id": item_id,
                    "guard_args_hash": fingerprint(changes) if changes else None,
                },
            ))
        elif item_type == "mcpToolCall":
            server, tool = item.get("server", ""), item.get("tool", "")
            name = f"mcp__{server}__{tool}" if server else tool
            if unseen:
                events.extend(self._item_started(item))
            result = item.get("result")
            failure = _mcp_failure(item)
            if result is not None or failure is not None:
                text = self._result_text(result) if result is not None else ""
                if failure is not None:
                    if not text.strip():
                        text = failure
                    elif item.get("error") and text != failure:
                        text = f"{failure}\n{text}"
                events.append(AgentEvent(
                    "tool_result",
                    text,
                    metadata={
                        "tool_use_id": item_id,
                        "tool_name": name,
                        "is_error": failure is not None,
                    },
                ))
            if item.get("error") and failure is not None:
                events.append(AgentEvent("error", failure))
        elif item_type == "dynamicToolCall":
            if unseen:
                events.extend(self._item_started(item))
            content = item.get("contentItems")
            failed = item.get("success") is False or item.get("status") == "failed"
            if content is not None or failed:
                events.append(AgentEvent(
                    "tool_result",
                    self._result_text(content) if content is not None else json.dumps({
                        "status": item.get("status"),
                        "success": item.get("success"),
                    }),
                    metadata={
                        "tool_use_id": item_id,
                        "tool_name": item.get("tool", "tool"),
                        "is_error": failed,
                    },
                ))
        elif item_type == "webSearch":
            if unseen:
                events.extend(self._item_started(item))
            events.append(AgentEvent(
                "tool_result",
                json.dumps({
                    "query": item.get("query", ""),
                    "action": item.get("action"),
                    "status": "completed",
                }, ensure_ascii=False),
                metadata={"tool_use_id": item_id},
            ))
        elif item_type == "imageView":
            if unseen:
                events.extend(self._item_started(item))
            events.append(AgentEvent(
                "tool_result",
                json.dumps({
                    "status": "viewed",
                    "file_path": item.get("path", ""),
                }, ensure_ascii=False),
                metadata={"tool_use_id": item_id},
            ))
        elif item_type == "imageGeneration":
            if unseen:
                events.extend(self._item_started(item))
            events.append(AgentEvent(
                "tool_result",
                json.dumps({
                    "result": item.get("result"),
                    "saved_path": item.get("savedPath"),
                    "status": item.get("status", ""),
                    "revised_prompt": item.get("revisedPrompt"),
                }, ensure_ascii=False),
                metadata={"tool_use_id": item_id},
            ))
        elif item_type == "sleep":
            if unseen:
                events.extend(self._item_started(item))
            events.append(AgentEvent(
                "tool_result",
                json.dumps({"status": "completed", "duration_ms": item.get("durationMs", 0)}),
                metadata={"tool_use_id": item_id},
            ))
        elif item_type == "collabAgentToolCall":
            events.extend(self._collab_events(item, completed=True))
        elif item_type == "subAgentActivity":
            sub_id = item.get("agentThreadId", "")
            kind = item.get("kind", "activity")
            agent_path = item.get("agentPath", "")
            events.append(AgentEvent(
                "subagent_progress",
                f"{agent_path} | type=codex | id={sub_id} | tool={kind}",
                metadata={"subagent_id": sub_id, "status": kind, "phase": "progress"},
            ))
        elif item_type == "contextCompaction":
            current = self._turn_compaction
            if current is not None:
                current[2].discard(str(item.get("id") or ""))
                if not current[2]:
                    self._turn_compaction = None
            events.append(AgentEvent("status", "codex context compacted"))
        elif item_type in ("enteredReviewMode", "exitedReviewMode"):
            phase = "entered" if item_type == "enteredReviewMode" else "exited"
            events.append(AgentEvent("review", json.dumps({
                "phase": phase,
                "review": item.get("review", ""),
            }, ensure_ascii=False)))

        if item_id:
            self._started_items.discard(item_id)
        return events

    def _collab_events(self, item: dict, *, completed: bool) -> list[AgentEvent]:
        tool = item.get("tool", "")
        receiver_ids = item.get("receiverThreadIds") or [item.get("id", "")]
        agent_states = item.get("agentsStates") or {}
        events = []
        for sub_id in receiver_ids:
            prompt = item.get("prompt") or ""
            if tool == "spawnAgent" and prompt:
                self._subagent_descriptions[sub_id] = prompt
            description = prompt or self._subagent_descriptions.get(sub_id) or tool
            agent_state = agent_states.get(sub_id) or {}
            agent_status = agent_state.get("status", "")
            summary = agent_state.get("message") or ""
            metadata = {
                "subagent_id": sub_id,
                "tool_use_id": item.get("id", ""),
                "description": description,
                "task_type": "codex",
                "status": agent_status or item.get("status", ""),
                "summary": summary,
            }
            if tool == "spawnAgent" and not completed:
                metadata["phase"] = "start"
                content = (
                    f"{description} | type=codex | id={sub_id} | "
                    f"tool_use_id={item.get('id', '')}"
                )
                events.append(AgentEvent("subagent_start", content, metadata))
            elif completed and (
                tool == "closeAgent"
                or agent_status in {"interrupted", "completed", "errored", "shutdown", "notFound"}
            ):
                metadata["phase"] = "end"
                content = (
                    f"{description} | type=codex | id={sub_id} | "
                    f"tool_use_id={item.get('id', '')} | status={metadata['status']}"
                    f"{' | ' + summary[:500] if summary else ''}"
                )
                events.append(AgentEvent("subagent_end", content, metadata))
            else:
                metadata["phase"] = "progress"
                content = (
                    f"{description} | type=codex | id={sub_id} | "
                    f"tool_use_id={item.get('id', '')} | tool={tool}"
                )
                events.append(AgentEvent("subagent_progress", content, metadata))
        return events

    def _turn_completed(self, turn: dict, *, usage=None) -> list[AgentEvent]:
        provider_api_duration_ms = self._optional_nonnegative_int(turn.get("duration_api_ms"))
        timing = self._finish_turn_timing(provider_api_duration_ms)
        status = turn.get("status", "failed")
        error = turn.get("error") or self._last_turn_error or {}
        turn_id = str(turn.get("id") or "")
        deferred_control = (
            dict(self._deferred_control)
            if self._deferred_control
            and self._deferred_control_turn_id == turn_id
            else None
        )
        if deferred_control and status == "interrupted":
            ok = False
            model_error = ""
            stop_reason = "interrupted"
        elif deferred_control:
            ok = False
            model_error = "error"
            stop_reason = "deferred_interrupt_not_honored"
        else:
            ok = status == "completed"
            model_error = "" if ok else self._classify_route_error(error)
            stop_reason = {
                "completed": "end_turn",
                "interrupted": "interrupted",
                "failed": "error",
            }.get(status, status)
            if model_error == REQUEST_TOO_LARGE:
                stop_reason = REQUEST_TOO_LARGE

        totals = self._accounting_totals(usage if isinstance(usage, dict) else turn.get("usage")) or {}
        if totals:
            self._last_accounted_totals = totals
        self._usage_gap = not bool(totals)
        self._thread_usage_total = None
        self._publish_rollout_rate_limits()
        try:
            from app.provider_safety import record_provider_activity

            if not self._relay_spec and not self._account:
                record_provider_activity("codex")
        except Exception:
            pass
        measured = _usage_delta(totals, self._usage_baseline)
        delta = measured or {}
        turn_input = delta.get("input_tokens", 0)
        turn_cached = delta.get("cached_input_tokens", 0)
        turn_cache_write = delta.get("cache_write_input_tokens", 0)
        turn_output = delta.get("output_tokens", 0)
        context = self._last_call_usage or self._runtime_context()
        if context:
            ctx_tokens = int(context.get("input_tokens") or 0)
            ctx_window = int(
                context.get("model_context_window") or self._model_context_window
            )
        else:
            ctx_tokens = None
            ctx_window = self._model_context_window
        normalized_usage = TurnUsage(
            AggregateUsage.normalized(
                input_tokens=turn_input,
                input_includes_cache=True,
                accuracy="reported" if measured is not None else "unknown",
                output_tokens=turn_output,
                cache_read_tokens=turn_cached,
                cache_create_tokens=turn_cache_write,
            ),
            current_context(
                ctx_tokens,
                ctx_window,
                semantics_known=context is not None,
                unknown_reason="Codex did not report last-call context",
            ),
        )
        speed = self._active_turn_speed
        self._active_turn_speed = None
        cost_error = ""
        try:
            cost = _codex_cost(
                self.model, turn_input, turn_cached, turn_cache_write, turn_output, speed=speed,
            )
        except Exception as cost_exception:
            cost = 0.0
            cost_error = f"{type(cost_exception).__name__}: {cost_exception}"
            logger.error("Codex usage unaccounted: %s", cost_error)
        metadata = {
            "event_id": turn_id,
            "session_id": self._thread_id,
            "ok": ok,
            "stop_reason": stop_reason,
            "cost_usd": cost,
            "cost_usd_cached": cost,
            "cost_is_delta": True,
            "codex_speed": speed,
            **timing,
            "reasoning_tokens": delta.get("reasoning_tokens"),
            "cache_hit": int(turn_cached * 100 / turn_input) if turn_input else 0,
            **normalized_usage.metadata(),
            "model_error": model_error,
            "errors": [model_error] if model_error else [],
        }
        # A direct Hub turn may contain many calls and steers. Only the
        # native terminal closes it, independently of token availability.
        if self._relay_spec and turn_id:
            metadata["num_turns"] = 1
        events = []
        if self._last_call_cache and self._last_call_cache[0] == turn_id:
            metadata["last_call_cache_read"] = self._last_call_cache[1]
        self._last_call_cache = None
        if deferred_control:
            metadata["deferred_control"] = deferred_control
            if status != "interrupted":
                events.append(AgentEvent(
                    "error",
                    f"Deferred interrupt ended with native status {status!r}",
                    {"model_error": "error"},
                ))
        quota_exhausted = not ok and error.get("codexErrorInfo") in (
            "usageLimitExceeded", "sessionBudgetExceeded",
        )
        if not ok and model_error != REQUEST_TOO_LARGE and (error.get("message") or quota_exhausted):
            events.append(AgentEvent("error", error.get("message") or "Codex quota exhausted", {
                "model_error": model_error,
                "codex_quota_exhausted": quota_exhausted,
                "provider_turn_id": turn_id,
            }))
        if measured is None:
            metadata["cost_unaccounted"] = True
        if cost_error:
            metadata["cost_unaccounted"] = True
            metadata["cost_error"] = cost_error
            events.append(AgentEvent(
                "warning",
                f"Codex usage unaccounted: {cost_error}",
                {"cost_unaccounted": True, "cost_error": cost_error},
            ))
        events.append(AgentEvent(
            "turn_end",
            f"stop_reason={stop_reason}",
            metadata=metadata,
            usage=normalized_usage,
        ))
        self._last_turn_error = {}
        if deferred_control:
            self._clear_deferred_control()
        return events

    def _record_total(self, total) -> None:
        # Last-call context and partial compact notifications are not totals.
        if isinstance(total, dict) and all(
            self._optional_nonnegative_int(total.get(key)) is not None
            for key in ("inputTokens", "outputTokens")
        ):
            self._thread_usage_total = self._usage_breakdown(total)

    @staticmethod
    def _usage_breakdown(data: dict) -> dict[str, int]:
        result = {
            "input_tokens": max(0, int(data.get("inputTokens") or 0)),
            "cached_input_tokens": max(0, int(data.get("cachedInputTokens") or 0)),
            "cache_write_input_tokens": max(0, int(data.get("cacheWriteInputTokens") or 0)),
            "output_tokens": max(0, int(data.get("outputTokens") or 0)),
        }
        reasoning_tokens = _reasoning_tokens(data)
        if reasoning_tokens is not None:
            result["reasoning_tokens"] = reasoning_tokens
        return result

    def _item_belongs_to_active_turn(self, params: dict) -> bool:
        active_turn_id = self._active_turn_id
        event_turn_id = params.get("turnId")
        return bool(active_turn_id) and (
            not event_turn_id or str(event_turn_id) == active_turn_id
        )

    def _record_tool_item_started(self, item: dict) -> None:
        item_type = item.get("type")
        if not isinstance(item_type, str) or item_type not in _CODEX_TOOL_ITEM_TYPES:
            return
        item_id = str(item.get("id") or "")
        if not item_id:
            self._tool_item_intervals_missing += 1
            return
        if (
            item_id not in self._tool_item_started_monotonic
            and item_id not in self._tool_item_completed_ids
        ):
            self._tool_item_started_monotonic[item_id] = time.monotonic()

    def _record_tool_item_completed(self, item: dict, completed_at: float) -> None:
        item_type = item.get("type")
        if not isinstance(item_type, str) or item_type not in _CODEX_TOOL_ITEM_TYPES:
            return
        item_id = str(item.get("id") or "")
        if not item_id:
            self._tool_item_intervals_missing += 1
            return
        if item_id in self._tool_item_completed_ids:
            return
        started_at = self._tool_item_started_monotonic.pop(item_id, None)
        self._tool_item_completed_ids.add(item_id)
        if started_at is None:
            self._tool_item_intervals_missing += 1
            return
        self._tool_item_intervals.append((started_at, completed_at))

    def _finish_turn_timing(self, provider_api_duration_ms: int | None = None) -> dict:
        started = self._active_turn_started_monotonic
        self._active_turn_started_monotonic = None
        ended = time.monotonic()
        turn_duration_ms = (
            max(0, int((ended - started) * 1000)) if started is not None else None
        )
        intervals = list(self._tool_item_intervals)
        self._tool_item_intervals_missing += len(self._tool_item_started_monotonic)
        reattached = self._timing_reattached
        self._timing_reattached = False
        if reattached:
            # The post-attach interval only covers a suffix of the provider turn.
            turn_duration_ms = None
        self._tool_item_started_monotonic.clear()
        self._tool_item_intervals.clear()
        self._tool_item_completed_ids.clear()

        clipped = []
        if started is not None:
            for item_started, item_ended in intervals:
                item_started = max(started, item_started)
                item_ended = min(ended, item_ended)
                if item_ended > item_started:
                    clipped.append((item_started, item_ended))
        tool_duration_sum_ms = int(sum(end - start for start, end in clipped) * 1000)
        merged = []
        for start, end in sorted(clipped):
            if not merged or start > merged[-1][1]:
                merged.append([start, end])
            else:
                merged[-1][1] = max(merged[-1][1], end)
        tool_union_duration_ms = int(sum(end - start for start, end in merged) * 1000)
        model_estimate_duration_ms = (
            max(0, turn_duration_ms - tool_union_duration_ms)
            if turn_duration_ms is not None and not self._tool_item_intervals_missing
            else None
        )
        provider_api_duration_ms = self._optional_nonnegative_int(provider_api_duration_ms)
        if provider_api_duration_ms and provider_api_duration_ms > 0:
            api_duration_ms = provider_api_duration_ms
            duration_basis = "api"
        elif reattached or self._tool_item_intervals_missing:
            api_duration_ms = None
            duration_basis = "incomplete"
        else:
            api_duration_ms = model_estimate_duration_ms
            duration_basis = "model_estimate" if model_estimate_duration_ms is not None else None
        result = {
            "turn_duration_ms": turn_duration_ms,
            "api_duration_ms": api_duration_ms,
            "duration_basis": duration_basis,
            "provider_api_duration_ms": provider_api_duration_ms,
            "model_estimate_duration_ms": model_estimate_duration_ms,
            "tool_duration_sum_ms": tool_duration_sum_ms,
            "tool_union_duration_ms": tool_union_duration_ms,
            "tool_intervals_count": len(clipped),
            "tool_intervals_missing": self._tool_item_intervals_missing,
        }
        self._tool_item_intervals_missing = 0
        return result

    @staticmethod
    def _optional_nonnegative_int(value) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    def _classify_route_error(self, error: dict) -> str:
        return self._classify_error(error, account_id=self.account_id, relay=bool(self._relay_spec))

    @staticmethod
    def _classify_error(error: dict, *, account_id: str | None = None, relay: bool = False) -> str:
        from app.provider_safety import classify_and_trip_if_banned, is_account_ban_payload

        if relay:
            if is_account_ban_payload(error):
                return "credentials"
        elif classify_and_trip_if_banned("codex", payload=error, account_id=account_id) == "credentials":
            return "credentials"
        if _is_codex_request_too_large(error):
            return REQUEST_TOO_LARGE
        info = error.get("codexErrorInfo")
        if isinstance(info, dict) and any(key in info for key in (
            "httpConnectionFailed",
            "responseStreamConnectionFailed",
            "responseStreamDisconnected",
            "responseTooManyFailedAttempts",
        )):
            return "server_error"
        if info in ("serverOverloaded", "internalServerError"):
            return "server_error"
        if info in ("usageLimitExceeded", "sessionBudgetExceeded"):
            return "rate_limit"
        if info == "contextWindowExceeded":
            return "context_window"
        message = str(error.get("message") or "").lower()
        if any(part in message for part in (
            "connection refused", "stream disconnected", "network error",
            "tls", "unexpected eof", "error sending request",
        )):
            return "server_error"
        return "error"

    @staticmethod
    def _tool_use(name: str, summary: str, item_id: str,
                  short_name: str | None = None, *, guard_args=None) -> AgentEvent:
        from app.harness_guards import fingerprint

        try:
            payload = json.loads(summary)
        except (json.JSONDecodeError, TypeError):
            payload = None
        args = guard_args if isinstance(guard_args, dict) else payload
        args_hash = fingerprint(args) if isinstance(args, dict) else None
        if item_id and isinstance(payload, dict):
            payload["_codex_item_id"] = item_id
            summary = json.dumps(payload, ensure_ascii=False)
        return AgentEvent(
            "tool_use",
            f"{name}: {summary}",
            metadata={
                "tool_name": name,
                "short_name": short_name or name,
                "tool_use_id": item_id,
                "guard_args_hash": args_hash,
            },
        )

    @staticmethod
    def _result_text(result) -> str:
        if isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, dict):
                        parts.append(str(block.get("text", block)))
                    else:
                        parts.append(str(block))
                return "\n".join(parts)[:20_000]
            return json.dumps(result, ensure_ascii=False)[:20_000]
        if isinstance(result, list):
            return "\n".join(
                block.get("text", str(block)) if isinstance(block, dict) else str(block)
                for block in result
            )[:20_000]
        return str(result)[:20_000]

    def _locate_rollout(self) -> Path | None:
        if not self._thread_id:
            return None
        try:
            known = self._rollout_path is not None and self._rollout_path.exists()
        except OSError:
            known = False
        if not known:
            # #224: os.environ здесь — окружение РОДИТЕЛЬСКОГО процесса Orchestra, а
            # дочерний env отдаётся только в create_subprocess_exec. Спрашивать надо
            # собственный каталог бэкенда, иначе rollout не находится и учёт токенов с
            # context% ломаются МОЛЧА (None неотличим от «данных ещё нет»).
            root = Path(self._codex_home or self._base_home()).expanduser()
            sessions = root / "sessions"
            try:
                matches = list(sessions.glob(f"**/*{self._thread_id}.jsonl"))
            except OSError:
                matches = []
            if not matches:
                return None
            try:
                self._rollout_path = max(matches, key=lambda p: p.stat().st_mtime)
            except OSError:
                # A rollout disappearing between glob and stat is not a usable baseline.
                return None
        return self._rollout_path

    def _runtime_context(self) -> dict[str, int] | None:
        path = self._locate_rollout()
        return _read_rollout_context(path) if path is not None else None

    def _restore_turn_accounting(self, payload: dict) -> None:
        self._active_turn_started_monotonic = time.monotonic()
        self._timing_reattached = True
        baseline = payload.get("usage_baseline")
        # Only an explicitly empty baseline proves this was a fresh thread.
        self._usage_baseline = {} if baseline == {} else _rollout_totals_from({"total_token_usage": baseline})
        self._thread_usage_total = _rollout_totals_from({"total_token_usage": payload.get("usage_snapshot")})

    def _begin_turn_accounting(self) -> None:
        self._timing_reattached = False
        self._rollout_before_turn = self._runtime_totals()
        # The rollout may lag a terminal or stream snapshot already observed.
        baseline = self._thread_usage_total
        if baseline is None and not self._usage_gap:
            baseline = self._last_accounted_totals or self._rollout_before_turn
        self._usage_baseline = {} if baseline is None and self._new_usage_thread else baseline
        self._new_usage_thread = False
        self._thread_usage_total = None
        self._last_call_usage = None
        self._last_call_cache = None

    def _fresh_rollout_totals(self) -> dict[str, int] | None:
        before = self._rollout_before_turn or {}
        after = self._runtime_totals()
        if not after or after == before:
            return None
        baseline = self._usage_baseline or {}
        primary = ("input_tokens", "output_tokens")
        lagged_before = any(before.get(key, 0) < baseline.get(key, 0) for key in primary)
        if lagged_before:
            changes = [after[key] - baseline.get(key, 0) for key in primary]
            # A delayed write can still belong to previous work. The rollout
            # must advance beyond the snapshot already seen on another channel.
            if min(changes) < 0 or max(changes) == 0:
                return None
        return after

    def _accounting_totals(self, terminal_usage=None) -> dict[str, int] | None:
        terminal = None
        if isinstance(terminal_usage, dict) and type(terminal_usage.get("output_tokens")) is int:
            terminal = _rollout_totals_from({"total_token_usage": terminal_usage})
        totals = self._thread_usage_total or terminal
        if totals is None or "reasoning_tokens" not in totals:
            rollout = self._fresh_rollout_totals()
            totals = totals or rollout
            if totals is not None and "reasoning_tokens" not in totals:
                for source in (terminal, rollout):
                    if (source is not None and "reasoning_tokens" in source
                            and all(source[key] == totals[key] for key in ("input_tokens", "output_tokens"))):
                        return {**totals, "reasoning_tokens": source["reasoning_tokens"]}
        return totals

    def _runtime_totals(self) -> dict[str, int] | None:
        # Locating the rollout must not parse the whole file for context first (V-1179).
        path = self._locate_rollout()
        return _read_rollout_totals(path) if path is not None else None

    def _publish_rollout_rate_limits(self) -> None:
        """Piggyback Codex subscription quota windows directly from local rollout JSONL."""
        if self._relay_spec or self._account:
            return
        path = self._locate_rollout()
        if path is None:
            return
        rate_limits = _read_rollout_rate_limits(path)
        if not rate_limits:
            return
        try:
            from app.routes.system import record_codex_rate_limits

            record_codex_rate_limits(rate_limits)
        except Exception:
            pass

    @staticmethod
    def _toml_str(s: str) -> str:
        """TOML basic string. Управляющие символы экранируем ЯВНО: значения и имена
        приходят из данных (`mcp_servers_custom` со спавна), а сырой перевод строки
        внутри строки делает config.toml неразбираемым — то есть роняет старт Codex."""
        out = s.replace("\\", "\\\\").replace('"', '\\"')
        out = out.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        # `>= " "` мало: U+007F (DEL) эту проверку проходит, но TOML его запрещает, и
        # tomllib отвергает файл целиком — Codex не стартует. Проверено прогоном:
        # NUL/BEL/US разбираются после \u-экранирования, DEL — нет.
        out = "".join(
            ch if " " <= ch < "\x7f" else f"\\u{ord(ch):04x}" if ch < "\xa0" else ch
            for ch in out
        )
        return '"' + out + '"'

    @classmethod
    def _toml_key(cls, s: str) -> str:
        if any("\ud800" <= ch <= "\udfff" for ch in s):
            # UTF-8 такие точки не кодирует: без явного отказа падала бы запись файла
            # где-то ниже, без имени виновника.
            raise ValueError(f"TOML key contains a lone surrogate: {s!r}")
        """Ключ таблицы TOML — ВСЕГДА в кавычках: bare key допускает только [A-Za-z0-9_-],
        а имена серверов и переменных мы не контролируем."""
        return cls._toml_str(s)

    def _base_home(self) -> Path:
        if self._account:
            from app.provider_accounts import resolve_isolated_auth_home

            return resolve_isolated_auth_home(self._account.auth_home)
        if self._relay_spec:
            return Path(self._relay_spec["env_overrides"]["CODEX_HOME"])
        return _base_codex_home()

    def _relay_provider_config(self) -> tuple[str, str]:
        """Carry only provisioned model routing, never foreign MCP/skills/hooks."""
        data = tomllib.loads((self._base_home() / "config.toml").read_text())
        name = data.get("model_provider")
        config = data.get("model_providers", {}).get(name)
        if not isinstance(name, str) or not isinstance(config, dict):
            raise RuntimeError("Codex relay home lacks explicit model provider routing")
        from urllib.parse import urlsplit
        url = urlsplit(config.get("base_url", ""))
        if url.scheme not in {"http", "https"} or url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Codex relay provider must use a loopback endpoint")
        # Provisioned scalar routing fields only; fail closed on unsupported nested settings.
        if any(not isinstance(v, (str, int, float, bool)) for v in config.values()):
            raise RuntimeError("Codex relay provider has unsupported nested configuration")
        table = "\n".join(f"{self._toml_key(k)} = {json.dumps(v)}" for k, v in config.items())
        return f"model_provider = {self._toml_str(name)}", f"[model_providers.{self._toml_key(name)}]\n{table}"

    def _codex_command(self) -> list[str]:
        """Полная командная строка Codex — отдельным методом, чтобы её можно было
        проверить тестом целиком (#224). argv публичен: `/proc/<pid>/cmdline` читает
        процесс любого uid, поэтому «в нём нет значений» должно быть утверждением о
        ВСЕЙ строке, а не о той её части, которую мы помним."""
        from app.provider_safety import SHELL_TOOL_EXCLUDED_PROXY_VARS

        excluded = SHELL_TOOL_EXCLUDED_PROXY_VARS + (("CODEX_PROXY_URL",) if self._account else ())
        exclude_toml = "[" + ",".join(self._toml_str(v) for v in excluded) + "]"
        cmd = [self._relay_spec["binary_path"] if self._relay_spec else CODEX_BIN]
        if self._account:
            from app.provider_accounts import CODEX_OAUTH_ARGS

            cmd.extend(CODEX_OAUTH_ARGS)

        cmd += ["-c", f"model_reasoning_effort={self._toml_str(self.reasoning_effort)}"]
        # Every CodexBackend here is Orchestra-managed. Delegation must use the tracked
        # Orchestra spawn_worker path, never invisible native agents in this checkout.
        cmd += ["-c", "features.multi_agent=false"]
        # Managed workers are research/implementation agents, so expose current web
        # results explicitly instead of inheriting a user's cached/disabled setting.
        cmd += ["-c", 'web_search="live"']
        # Prevent non-essential telemetry/update traffic and prevent worker Bash tools
        # (`git`, `uv`, `npm`, `pip`, `curl`) from burning residential proxy bandwidth.
        cmd += ["-c", "analytics.enabled=false"]
        cmd += ["-c", "feedback.enabled=false"]
        cmd += ["-c", "check_for_update_on_startup=false"]
        cmd += ["-c", f"shell_environment_policy.exclude={exclude_toml}"]
        # Codex resolves project trust during startup. Pass the whole table in one
        # override so punctuation in path keys survives the CLI's config parser.
        cmd += ["-c", self._trusted_project_toml()]
        for arg in self._mcp_config_args():
            cmd += ["-c", arg]
        # Native clock.sleep runs inside Codex before Orchestra can inspect an item.
        # Keep this override last so user/project config cannot restore the tool.
        cmd += ["-c", "features.sleep_tool=false"]
        if not self._evaluation_actor_id and (self._base_home() / "hooks.json").is_file():
            cmd += ["--dangerously-bypass-hook-trust"]
        cmd += ["app-server", "--stdio"]
        return cmd

    def _mcp_config_args(self) -> list[str]:
        """Больше НИЧЕГО не кладём в argv (#224).

        Раньше отсюда уходили `-c mcp_servers.<name>.env={...}` со ЗНАЧЕНИЯМИ секретов —
        а argv читает процесс любого uid. Весь конфиг, включая env, теперь собирается в
        `$CODEX_HOME/config.toml` с правами 600 (`_prepare_codex_home`). Держать вторую
        копию в argv нельзя: два владельца одной настройки молча разъезжаются.
        """
        return []

    def _mcp_servers_toml(self) -> str:
        """Секции `[mcp_servers.*]` для config.toml — единственный носитель конфига MCP."""
        blocks: list[str] = []
        for name, cfg in self._mcp_servers.items():
            command = cfg.get("command")
            url = cfg.get("url")
            if not command and not url:
                continue
            # Имя сервера и ключи env приходят ИЗ ДАННЫХ (`mcp_servers_custom` со спавна),
            # поэтому идут в TOML как КЛЮЧИ В КАВЫЧКАХ. Сырая подстановка позволяла закрыть
            # секцию и открыть свою — либо, как минимум, сделать конфиг неразбираемым,
            # то есть уронить старт Codex.
            key = self._toml_key(str(name))
            lines = [f"[mcp_servers.{key}]", "enabled = true"]
            if name == "orchestra":
                # The 300s spawn POST must fit with time for delivery and its receipt.
                lines.append("tool_timeout_sec = 360")
            if command:
                lines.append(f"command = {self._toml_str(str(command))}")
                srv_args = cfg.get("args") or []
                lines.append(
                    "args = [" + ", ".join(self._toml_str(str(a)) for a in srv_args) + "]"
                )
            else:
                lines.append(f"url = {self._toml_str(str(url))}")
            enabled_tools = cfg.get("enabled_tools")
            if name == "orchestra" and enabled_tools is None:
                enabled_tools = _orchestra_full_mcp_tools()
            if enabled_tools is not None:
                lines.append(
                    "enabled_tools = ["
                    + ", ".join(self._toml_str(str(t)) for t in enabled_tools)
                    + "]"
                )
            env = cfg.get("env") or {}
            if command and env:
                lines.append("")
                lines.append(f"[mcp_servers.{key}.env]")
                lines.extend(
                    f"{self._toml_key(str(k))} = {self._toml_str(str(v))}"
                    for k, v in env.items()
                )
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _trusted_project_toml(self) -> str:
        """Build the trust table from this session's cwd and project scope."""
        cwd = Path(self.cwd).expanduser().resolve()
        projects = [cwd]
        # A session can carry a scope label, and its worktree can live outside the project.
        scope = Path(self._scope)
        if scope.is_absolute():
            with suppress(OSError, RuntimeError, ValueError):
                scope = scope.resolve(strict=True)
                if scope != cwd and scope != scope.parent and scope.is_dir():
                    projects.append(scope)
        entries = ", ".join(
            f'{self._toml_key(str(project))}={{trust_level="trusted"}}' for project in projects
        )
        return f"projects={{{entries}}}"

    def _managed_codex_home_path(self) -> Path | None:
        if self._account:
            return None
        if self._evaluation_actor_id:
            return _CODEX_HOME_ROOT / self._evaluation_actor_id
        if not self._mcp_servers and not self._relay_spec:
            return None
        session_id = (self._mcp_servers.get("orchestra", {}).get("env") or {}).get(
            "ORCHESTRA_SESSION_ID"
        )
        # Fail loud: анонимный запасной путь давал бы на каждом коннекте НОВЫЙ каталог,
        # то есть тихо терял thread-id и ломал resume.
        if not session_id or not _SAFE_HOME_KEY.match(session_id):
            raise ValueError(
                "CodexBackend requires a well-formed ORCHESTRA_SESSION_ID in the trusted "
                f"'orchestra' MCP server env; got {session_id!r}"
            )
        home = _CODEX_HOME_ROOT / session_id
        return home / "relay" if self._relay_spec else home

    def _prepare_codex_home(self) -> Path:
        """Собрать приватный `CODEX_HOME` этого агента и вернуть путь.

        СОБРАТЬ, а не скопировать базовый: копия затащила бы глобальные MCP-серверы
        (со своими токенами) и `[projects.*]` в конфиг каждого воркера, в обход отбора
        в `runtime_registry`. Переносим из базового только разрешённые скаляры.
        """
        home = self._managed_codex_home_path()
        if home is None:
            # Нечего изолировать: без MCP-серверов нет ни конфига, ни секретов в argv,
            # и подменить идентичность нечем — env-блока не существует.
            # ОСТАТОЧНЫЙ РИСК, названный явно: такой бэкенд работает на ОБЩЕМ home и видит
            # глобальные серверы из ~/.codex/config.toml. Managed-путь сюда не приходит —
            # `_make_mcp_config` всегда кладёт сервер `orchestra`, — поэтому ветка
            # достижима только при конструировании бэкенда в обход менеджера.
            self._codex_home = self._base_home()
            return self._codex_home
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(_CODEX_HOME_ROOT, 0o700)
        os.chmod(home, 0o700)

        # Existing symlinks keep their history owner, including a temporarily missing
        # target. Fresh homes must not expose shared rollouts: Codex would backfill
        # the entire shared index even without our former SQLite seed.
        sessions = home / "sessions"
        if not sessions.exists() and not sessions.is_symlink():
            sessions.mkdir(mode=0o700)

        policy_bin = home / "policy-bin"
        from app.shell_policy import install_codex_policy_wrappers, sync_unattended_state_file
        install_codex_policy_wrappers(policy_bin)
        self.unattended_state_file = home / "unattended.flag"
        sync_unattended_state_file(self.unattended_state_file, bool(self._unattended_turn))

        # Подписочная авторизация: СИМЛИНК на боевой auth.json. Копия протухнет при
        # перелогине, а без него app-server не авторизуется вовсе (проверено прогоном).
        auth = home / "auth.json"
        base_auth = self._base_home() / "auth.json"
        if not auth.is_symlink() and base_auth.exists():
            auth.unlink(missing_ok=True)
            auth.symlink_to(base_auth)

        # User-managed hooks and global skills symlinked into non-eval managed homes.
        for entry_name, is_dir in (("hooks.json", False), ("skills", True)):
            dst = home / entry_name
            src_entry = self._base_home() / entry_name
            valid = (src_entry.is_dir() if is_dir else src_entry.is_file()) and not self._evaluation_actor_id
            if valid:
                if dst.is_symlink():
                    try:
                        if dst.resolve() != src_entry.resolve():
                            dst.unlink()
                            dst.symlink_to(src_entry)
                    except OSError:
                        dst.unlink(missing_ok=True)
                        dst.symlink_to(src_entry)
                elif not dst.exists():
                    dst.symlink_to(src_entry)
            elif dst.is_symlink():
                dst.unlink(missing_ok=True)

        from app.provider_safety import SHELL_TOOL_EXCLUDED_PROXY_VARS

        exclude_toml = "[" + ", ".join(self._toml_str(v) for v in SHELL_TOOL_EXCLUDED_PROXY_VARS) + "]"
        parts = []
        carried = _carried_base_scalars(self._base_home()) if self._relay_spec else _carried_base_scalars()
        if carried:
            parts.append(carried)
        if self._relay_spec:
            routing, provider = self._relay_provider_config()
            parts.append(routing)
        parts.append("check_for_update_on_startup = false")
        parts.append(self._trusted_project_toml())
        if self._relay_spec:
            parts.append(provider)
        if self._evaluation_actor_id:
            # Built-in apps register MCP servers even without caller-supplied MCP.
            parts.append("[features]\napps = false")
        parts.append("[features.sleep_tool]\nenabled = false")
        parts.append("[analytics]\nenabled = false")
        parts.append("[feedback]\nenabled = false")
        parts.append(f"[shell_environment_policy]\nexclude = {exclude_toml}")
        servers = self._mcp_servers_toml()
        if servers:
            parts.append(servers)
        # Через временный файл + os.replace: коннект, попавший на середину записи,
        # прочитал бы ОБРЕЗАННЫЙ config.toml и стартовал без части серверов — тихий отказ.
        _write_private(home / "config.toml", "\n\n".join(parts) + "\n")

        self._codex_home = home
        return home

    def _refresh_managed_config_sha256(self) -> str:
        """Rewrite the desired managed config and return its content identity."""
        home = self._prepare_codex_home()
        return hashlib.sha256((home / "config.toml").read_bytes()).hexdigest()

    async def _reload_stale_managed_config_before_turn(self) -> None:
        """Reconnect an idle managed app-server when its launch config is stale.

        Codex reads `config.toml` when the app-server starts.  Merely rewriting the file
        does not update an already-running worker. Reconnect preserves the thread id through
        `thread/resume` while making the next turn use current context/config settings.
        """
        if self._managed_codex_home_path() is None:
            return
        desired = await _run_home_io(self._refresh_managed_config_sha256)
        if desired == self._loaded_config_sha256:
            return
        thread_id = self._thread_id
        logger.info(
            "reconnecting Codex before idle turn to load current managed config: "
            "thread=%s old=%s new=%s",
            thread_id,
            (self._loaded_config_sha256 or "unknown")[:12],
            desired[:12],
        )
        await self.disconnect()
        await self.connect()
        if self._thread_id != thread_id:
            raise RuntimeError(
                "Codex config refresh resumed a different thread: "
                f"requested={thread_id}, returned={self._thread_id}"
            )

    def _build_env(self) -> dict:
        from app.provider_safety import build_provider_env

        if self._account:
            from app.provider_accounts import _assert_private_tree, verify_codex_account_auth
            from app.provider_safety import build_isolated_codex_env
            from app.shell_policy import install_codex_policy_wrappers, sync_unattended_state_file

            env = build_isolated_codex_env(self._account)
            if self._account_proxy and env["CODEX_PROXY_URL"] != self._account_proxy:
                raise ValueError("Codex proxy changed after verification")
            verify_codex_account_auth(self._account)
            self._codex_home = self._base_home()
            if self._mcp_servers or self._evaluation_actor_id:
                key = self._evaluation_actor_id or self.app_session_id
                if not _SAFE_HOME_KEY.fullmatch(key):
                    raise ValueError("invalid isolated Codex session identity")
                rel = f".orchestra/{key}"
                _assert_private_tree(self._codex_home, (".orchestra", rel, f"{rel}/policy-bin"))
                state = self._codex_home / rel
                install_codex_policy_wrappers(state / "policy-bin")
                self.unattended_state_file = state / "unattended.flag"
                sync_unattended_state_file(self.unattended_state_file, bool(self._unattended_turn))
        elif self._relay_spec:
            from app.hub_relay import relay_cli_env
            env = relay_cli_env("codex", self._relay_spec)
        else:
            env = build_provider_env("codex", extra_env=self._mcp_env)
        # #224: процесс обязан стартовать в ТОМ ЖЕ home, для которого собран config.toml.
        # Иначе argv чист, конфиг верен, а воркер работает на общем каталоге — тихий отказ.
        env["CODEX_HOME"] = str(self._codex_home or self._prepare_codex_home())
        policy_home = self.unattended_state_file.parent if self.unattended_state_file else Path(env["CODEX_HOME"])
        policy_bin = policy_home / "policy-bin"
        env["PATH"] = f"{policy_bin}{os.pathsep}{env.get('PATH', '')}"
        from app.shell_policy import UNATTENDED_STATE_FILE_ENV
        if self.unattended_state_file is not None:
            env[UNATTENDED_STATE_FILE_ENV] = str(self.unattended_state_file)
        return env
