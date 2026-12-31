"""One application-owned ACP v1 stdio connection per canonical OAuth HOME.

Personal OAuth never retries authentication or replays prompts. A confirmed Hub
relay placeholder failure can recycle only that relay generation. Definite bans
remain latched. Profile flock also refuses
another app process, rather than creating competing daemons for the same account.
"""
from __future__ import annotations

import asyncio
import builtins
from collections import OrderedDict, UserDict
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import random
import re
import signal
import sqlite3
import stat
import sys
import uuid
import weakref
from pathlib import Path
from time import monotonic

from app import acp_mux_policy

logger = logging.getLogger(__name__)

# Keep pipe backpressure and ordinary update / client RPC budgets independent
# from complete tool snapshots (e.g. both sides of an edit) and RPC results.
_STDIO_LIMIT = 1024 * 1024
MAX_STDOUT_FRAME = 8 * _STDIO_LIMIT  # bytes before LF
_DIAGNOSTIC = re.compile(
    rb"(?:\[(?:DEBUG|INFO|WARN|WARNING|ERROR)\]|(?:DEBUG|INFO|WARN|WARNING|ERROR):?)[ \t]+([\x20-\x7e]+)"
)

TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_OPEN_TOOL_STATUSES = frozenset({"in_progress", "pending"})
REQUEST_TOO_LARGE = "request_too_large"
_SIZE_LIMIT = r"Maximum request body size [1-9][0-9]* exceeded\.?"
_HTTP_CODES = ("code", "status", "statusCode", "status_code", "httpStatus", "http_status", "httpStatusCode")
_ERROR_FIELDS = (
    "error", "errorMessage", "message", "detail", "details", "data", "response",
    "lastError", "failureReason", "reason",
)


def is_request_too_large(*, banner: str = "", error=None) -> bool:
    """Only trust a complete provider banner in prose, or explicit error fields on failure."""
    if banner and re.fullmatch(
        r"[\r\n]* {0,3}⚠\ufe0f?[ \t]*request failed \(code 413\): " + _SIZE_LIMIT, banner.rstrip(),
    ):
        return True
    if isinstance(error, Exception):
        response = getattr(error, "response", None)
        return (
            getattr(error, "code", None) in (413, "413")
            or getattr(error, "status_code", None) == 413
            or getattr(response, "status_code", None) == 413
            or is_request_too_large(error=str(error))
        )
    if isinstance(error, dict):
        # Never search arbitrary serialized payloads, usage counters or tool inputs.
        return any(error.get(key) in (413, "413") for key in _HTTP_CODES) or any(
            is_request_too_large(error=error[key]) for key in _ERROR_FIELDS if key in error
        )
    if isinstance(error, str):
        return bool(re.fullmatch(_SIZE_LIMIT, error.strip()) or re.search(
            r"\bHTTP(?:/\d(?:\.\d)?)?\s+413\b|\brequest failed \(code 413\)"
            r"|\b413 (?:Payload|Request Entity|Content) Too Large\b",
            error, re.I,
        ))
    return False


def acp_stop_reason(result: dict, final_segment: str = "", *, size_error: bool = False) -> str:
    """Resolve contradictions before mux projection and when consuming older terminals."""
    reason = result.get("stopReason", "error")
    if reason not in ("end_turn", "error", "failed", "provider_error", "server_error"):
        return REQUEST_TOO_LARGE if is_request_too_large(error=reason) else reason
    failed = (
        result.get("ok") is False or result.get("isError") is True
        or result.get("error") or result.get("errorMessage")
        or result.get("status") in ("error", "failed")
    )
    # A successful reply may itself discuss a 413 in message/response.
    detail = result if failed or reason != "end_turn" else {
        key: result[key] for key in _HTTP_CODES if key in result
    }
    if size_error or is_request_too_large(banner=final_segment, error=detail):
        return REQUEST_TOO_LARGE
    return "provider_error" if failed and reason == "end_turn" else reason


def is_acp_error_banner(text: str) -> bool:
    """Match a standalone provider failure, leaving quoted or recovered replies intact."""
    banner = text.strip()
    if not banner.startswith("⚠") or len(banner.splitlines()) != 1:
        return False
    return bool(re.fullmatch(
        r"⚠\ufe0f?[ \t]*(?:NOT_FOUND \(code 404\)(?::.*)?"
        r"|agent executor error: generating and executing: (?:.+ )?"
        r"Output retries exhausted after [1-9][0-9]* attempts?\.?)",
        banner,
    ))


def _sid_hash(sid: str | None) -> str:
    if not isinstance(sid, str) or not sid:
        return "none"
    return hashlib.sha256(sid.encode()).hexdigest()[:12]


class AcpError(RuntimeError):
    """Locally authored, safe-to-display protocol failure (never a raw RPC body)."""

    stream_reason: str | None = None


class AcpShutdown(AcpError):
    """Application teardown interrupted ACP. The receipt owns dispatch certainty."""


_TOKEN_STORE_ERRORS = (
    "ACP credential must be the canonical regular file",
    "CLI credential link points outside canonical ACP store",
    "Unresolved legacy credential backup; operator action required",
    "Antigravity private directory cannot be a symlink",
    "Antigravity credential generations differ",
    "Invalid Antigravity credential evidence",
)


def _warn_startup_failure(stage: str, exc: Exception) -> None:
    # Even class names can be supplied dynamically. Log only trusted types and
    # constants, never the exception, its traceback, or a formatted argument.
    kind = next(cls for cls in type(exc).__mro__
                if cls is json.JSONDecodeError or getattr(builtins, cls.__name__, None) is cls)
    reason = stage
    if stage in ("token_store", "account_prepare") and type(exc) is ValueError:
        if len(exc.args) == 1 and type(exc.args[0]) is str:
            reason = next((msg for msg in _TOKEN_STORE_ERRORS if msg == exc.args[0]), stage)
    elif isinstance(exc, OSError):
        number = OSError.errno.__get__(exc)
        if type(number) is int and number in errno.errorcode:
            reason = f"{stage} errno={number} ({errno.errorcode[number]})"
    logger.warning("ACP startup failed type=%s reason=%s", kind.__name__, reason)


async def _stdout_frames(reader: asyncio.StreamReader):
    """Split only at LF. Check each chunk even if the writer never terminates a line."""
    prefix = bytearray()
    while chunk := await reader.read(64 * 1024):
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            stop = len(chunk) if end < 0 else end
            if len(prefix) + stop - start > MAX_STDOUT_FRAME:
                raise asyncio.LimitOverrunError("ACP frame too large", MAX_STDOUT_FRAME + 1)
            prefix.extend(chunk[start:stop])
            if end < 0:
                break
            yield prefix
            prefix = bytearray()
            start = end + 1
    raise asyncio.IncompleteReadError(prefix, None)


def _stdout_noise(line: bytearray) -> bool:
    if len(line) > 4096:
        return False
    body = line.strip(b" \t\r")
    if not body:
        return True
    diagnostic = _DIAGNOSTIC.fullmatch(body)
    if not diagnostic:
        return False
    text = diagnostic[1]
    return not any(marker in text for marker in (b"{", b"}", b"[", b"]", b'"', b"jsonrpc"))


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise AcpError("Duplicate ACP field")
    return fields


def _invalid_constant(_):
    raise AcpError("Invalid ACP number")


def _validate_envelope(message, size):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise AcpError("Invalid ACP envelope")
    if "id" in message:
        rpc_id = message["id"]
        if type(rpc_id) not in (str, int) or len(str(rpc_id)) > 256:
            raise AcpError("Invalid ACP RPC identity")
    if "method" not in message:
        if ("id" not in message or ("result" in message) == ("error" in message)
                or "params" in message
                or ("result" in message and not isinstance(message["result"], dict))
                or ("error" in message and not isinstance(message["error"], (dict, str)))):
            raise AcpError("Invalid ACP response")
        return
    method = message["method"]
    if not isinstance(method, str) or not method or "result" in message or "error" in message:
        raise AcpError("Invalid ACP method")
    params = message.get("params", {})
    if method == "session/request_permission" and "id" not in message:
        raise AcpError("Missing ACP permission identity")
    if "id" not in message and not isinstance(params, dict):
        raise AcpError("Invalid ACP notification")
    if method == "session/update":
        update = params.get("update") if isinstance(params, dict) else None
        if ("id" in message or not isinstance(update, dict) or not isinstance(params.get("sessionId"), str)
                or not isinstance(update.get("sessionUpdate"), str)):
            raise AcpError("Invalid ACP update")
        if update["sessionUpdate"] in ("tool_call", "tool_call_update"):
            return
    if size > _STDIO_LIMIT:
        raise asyncio.LimitOverrunError("ACP control or update too large", size)


class AcpSessionError(AcpError):
    """Refused operation, with no corruption of the shared profile transport."""


class AcpMcpNotReady(AcpSessionError):
    """The native peer has not registered this session's tools. No prompt written."""


class _McpCatalog:
    """Evidence from the consumer of tools/list, independent of the HTTP grant.

    Antigravity can ACK resume after its preload deadline and publish the
    schemas later. The profile directory survives process restarts, so a
    pre-existing file (or another session's file) cannot establish readiness.
    """

    def __init__(self, home, server):
        self.root = home / ".gemini" / "antigravity-acp" / "mcp"
        self.server = server
        self._mount = re.compile(rf"{re.escape(server)}(?:_[0-9a-f]{{8}})?")
        self.before = {path: stamp for path, stamp, _ in self._schemas()}
        self.witness = None
        self.stale = False
        self.attempt = 1

    @staticmethod
    @contextmanager
    def _directory(name, parent=None):
        # Pin both levels so a rename between stat and open cannot redirect a read.
        fd = None
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        except (FileNotFoundError, NotADirectoryError):
            pass
        try:
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    def _mount_schemas(self, root, name, target):
        with self._directory(name, root) as directory:
            if directory is None:
                return
            filenames = (target.name,) if target else os.listdir(directory)
            for filename in filenames:
                if not re.fullmatch(r"[a-z][a-z0-9_]*\.json", filename):
                    continue
                try:
                    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    stamp = info.st_ino, info.st_mtime_ns, info.st_size
                    yield self.root / name / filename, stamp, directory

    def _schemas(self, target=None):
        """Scan all native mounts, or check a single known path on a warm turn."""
        try:
            with self._directory(self.root) as root:
                if root is None:
                    return
                names = (target.parent.name,) if target else os.listdir(root)
                for name in names:
                    if not self._mount.fullmatch(name):
                        continue
                    try:
                        yield from self._mount_schemas(root, name, target)
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            return
        except OSError:
            raise AcpMcpNotReady("Cannot inspect the native Orchestra MCP catalog") from None

    def published(self):
        if self.stale:
            return False
        if self.witness:
            for path, stamp, _ in self._schemas(self.witness[0]):
                if (path, stamp) == self.witness:
                    return True
        for path, stamp, directory in self._schemas():
            if stamp == self.before.get(path) or not 0 < stamp[-1] <= 1024 * 1024:
                continue
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as schema:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or (info.st_ino, info.st_mtime_ns, info.st_size) != stamp:
                        continue
                    data = schema.read(info.st_size + 1)
                    if len(data) != info.st_size:
                        continue
                    tool = json.loads(data)
            except (ValueError, RecursionError):
                continue  # The peer may still be writing this file.
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ELOOP):
                    continue
                raise AcpMcpNotReady("Cannot inspect the native Orchestra MCP catalog") from None
            if (isinstance(tool, dict) and tool.get("name") == path.stem
                    and isinstance(tool.get("parameters"), dict)):
                self.witness = path, stamp
                return True
        return False

    def rejected(self, update):
        from app.acp_tools import display_content

        output, _ = display_content(update)
        mounted = self.witness[0].parent.name if self.witness else self.server
        match = re.match(
            rf'^unknown tool: "mcp_({re.escape(mounted)}|{re.escape(self.server)})_([a-z][a-z0-9_]{{0,127}})"',
            output,
        )
        # A guessed or deferred tool is not evidence that the server drifted.
        if not match:
            return False
        try:
            path = self.root / match[1] / f"{match[2]}.json"
            return next(self._schemas(path), None) is not None
        except AcpMcpNotReady:
            return False


class AcpMcpRefreshBusy(AcpSessionError):
    """The transport still owns a turn that would be interrupted by MCP refresh."""


class AcpAccountDisabledError(AcpError):
    """Confirmed account ban that closes the affected profile."""


class _SoftCancelDeferred(Exception):
    pass


class AcpRPCRejected(AcpSessionError):
    """A definitive negative response, distinct from an ambiguous transport loss."""

    terminal_confirmed = True

    def __init__(self, code=None, *, method=None):
        super().__init__("ACP RPC rejected; operator recovery required")
        self.code = code
        self.method = method


@dataclass
class _SteerRetry:
    generation: str
    deadline: float | None = None
    rejection: AcpRPCRejected | None = None


def _steer_retry_settings() -> tuple[int, float]:
    try:
        retries = int(os.environ.get("ORCHESTRA_ACP_STEER_REJECT_RETRIES", "3"))
    except ValueError:
        retries = 3
    try:
        delay = float(os.environ.get("ORCHESTRA_ACP_STEER_REJECT_BACKOFF_S", "1.5"))
    except ValueError:
        delay = 1.5
    return min(10, max(0, retries)), delay if math.isfinite(delay) and delay >= 0 else 1.5


def _quota_rpc_summary(code, reset_seconds):
    """Keep the quota event's JSON shape without copying vendor prose or data."""
    message = "Individual quota reached."
    if reset_seconds:
        hours, remainder = divmod(reset_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        duration = " ".join(f"{n}{unit}" for n, unit in ((hours, "h"), (minutes, "m"), (seconds, "s")) if n)
        message += f" Resets in {duration}."
    return json.dumps({"code": code, "message": message})


class AcpRelayOAuthError(AcpRPCRejected):
    """Confirmed rejection. Never propagate the raw vendor body or proxy credentials."""

    message = "Hub relay OAuth token refresh failed (oauth2.googleapis.com/token blocked)"

    def __init__(self, generation: str):
        AcpSessionError.__init__(self, self.message)
        self.code = None
        self.generation = generation


_RELAY_TOKEN_ENDPOINT = re.compile(r"(?<![\w.-])oauth2\.googleapis\.com/token(?![\w./-])", re.I)
_RELAY_REFRESH = re.compile(r"token refresh after HTTP 401 failed|oauthTransport:\s*token refresh", re.I)
_RELAY_DENIED = re.compile(r"forbidden|\b403\b|proxy|refused", re.I)
_RELAY_EXCLUDED = re.compile(
    r"quota|\b429\b|resource_exhausted|rate[ _-]?limit|too many requests|account[ _-]?(?:banned|disabled)",
    re.I,
)


def is_relay_oauth_poisoned_error(text: str) -> bool:
    """Match vendor errors only. Callers must also verify the relay profile."""
    from app.provider_safety import is_account_ban_payload

    return bool(
        isinstance(text, str)
        and (_RELAY_REFRESH.search(text) or (_RELAY_TOKEN_ENDPOINT.search(text) and _RELAY_DENIED.search(text)))
        and not _RELAY_EXCLUDED.search(text)
        and not is_account_ban_payload(text)
    )


class _RelayPromptUpdates:
    """Hold only a possible vendor error banner, including split ACP text chunks."""

    _prefixes = (
        "agent executor error:", 'post "http', "oauthtransport:", "token refresh after http 401",
        "request failed:", "https://oauth2.googleapis.com/token", "oauth2.googleapis.com/token",
    )

    def __init__(self, emit):
        self.emit = emit
        self.buffer = []
        self.text = ""
        self.error = ""

    def poisoned(self, terminal=""):
        return is_relay_oauth_poisoned_error("\n".join((self.text, self.error, terminal)))

    def flush(self):
        for update in self.buffer:
            self.emit(update)
        self.buffer.clear()
        self.text = ""

    def __call__(self, update):
        kind = update.get("sessionUpdate")
        if kind == "error":
            if is_request_too_large(error=update):
                self.emit({"sessionUpdate": "error", "code": 413})
                return
            self.error = json.dumps(update, ensure_ascii=False)
            if is_relay_oauth_poisoned_error(self.error):
                return
        elif kind == "agent_message_chunk":
            content = update.get("content")
            chunk = content.get("text") if isinstance(content, dict) else None
            if isinstance(chunk, str):
                candidate = self.text + chunk
                prefix = candidate.lstrip().removeprefix("⚠").lstrip("\ufe0f ").lower()
                if len(candidate) <= 8192 and len(self.buffer) < 512 and (
                    prefix.startswith(self._prefixes) or any(p.startswith(prefix) for p in self._prefixes)
                ):
                    self.buffer.append(update)
                    self.text = candidate
                    return
            self.flush()
        elif kind in ("agent_thought_chunk", "tool_call", "tool_call_update"):
            self.flush()
        self.emit(update)


class AcpCancelledAfterDeadline(AcpSessionError):
    """Prompt hit deadline/watchdog, and session/cancel received a confirmed terminal reply."""

    terminal_confirmed = True

    def __init__(self, message: str, *, result: dict | None = None, rpc_error: AcpRPCRejected | None = None):
        super().__init__(message)
        self.terminal_confirmed = True
        self.result = result
        self.rpc_error = rpc_error


class AcpQuotaCooldownError(AcpRPCRejected):
    """Temporary Antigravity quota exhaustion; trips local cooldown without retries."""

    def __init__(
        self,
        code=None,
        *,
        message: str,
        until_ts: float | None = None,
        reset_seconds: int | None = None,
        raw_error: str = "",
    ):
        AcpSessionError.__init__(self, message)
        self.code = code
        self.until_ts = until_ts
        self.reset_seconds = reset_seconds
        self.raw_error = raw_error


def _timeout_seconds(name: str, default: float) -> float:
    try:
        seconds = float(os.environ.get(name, default))
    except ValueError:
        return default
    return seconds if math.isfinite(seconds) and seconds > 0 else default


_MCP_STDIO_PATH = Path(__file__).resolve().with_name("mcp_stdio.py")


def orchestra_mcp_revision():
    try:
        return hashlib.sha256(_MCP_STDIO_PATH.read_bytes()).hexdigest()
    except OSError:
        raise AcpSessionError("Orchestra MCP source is unavailable") from None


def mcp_config_hash(cwd, servers, *, revision=None):
    config = [str(cwd), servers]
    if revision is not None:
        config.append(revision)
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).digest()


def is_compact_recovery_session(app_session_id: str | None) -> bool:
    """This caller-chosen ID can only tighten restrictions, never confer authority."""
    return isinstance(app_session_id, str) and re.fullmatch(
        r"compact-recovery-[0-9a-f]{32}", app_session_id,
    ) is not None


def native_session_params(cwd, servers, app_session_id: str | None, *, compact_ack=False) -> dict:
    """Apply the same restrictions on creation and on a relay's internal resume."""
    params = {"cwd": str(cwd), "mcpServers": servers}
    if compact_ack or is_compact_recovery_session(app_session_id):
        # Recovery receives journal text directly and needs no file or MCP access.
        from app.compact_shadow_relay import _DISABLED_TOOLS

        params["_meta"] = {"antigravity": {"disabledTools": [
            *_DISABLED_TOOLS, "read_file", "call_mcp_tool", "list_resources", "read_resource",
            "send_message", "manage_task", "write_to_file", "replace_file_content", "multi_replace_file_content",
        ]}}
        if compact_ack:
            params["_meta"]["antigravity"]["disabledTools"].append("ask_question")
    return params


_owners: dict[Path, "AcpProfile"] = {}
IDLE_RETIREMENT = "ACP isolated child retired while idle"
_ISOLATED_SWEEP_S = 30
_isolated_reaper: asyncio.Task | None = None
_isolated_spawn_lock = asyncio.Lock()
_last_pressure = (None, None)


class _ProjectLeases(UserDict):
    """Lease transfers, detach and final release all restart the idle clock."""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.owner.last_activity_at = monotonic()

    def __delitem__(self, key):
        super().__delitem__(key)
        self.owner.last_activity_at = monotonic()


def _live_isolated():
    return [owner for owner in _owners.values() if owner.isolated_project and owner.child_alive()]


def isolated_profile_stats() -> dict:
    """In-process diagnostics. Never expose a home path or project name."""
    profiles = [
        {
            "profile_hash": _sid_hash(str(owner.home)),
            "live": owner.child_alive(),
            "idle_seconds": owner.idle_seconds(),
            "rss_mib": owner.rss_mib(),
            "evictions": owner.idle_evictions,
            "recycles": owner.memory_recycles,
        }
        for owner in _owners.values() if owner.isolated_project
    ]
    return {
        "profiles": profiles,
        "live": sum(p["live"] for p in profiles),
        "evictions": sum(p["evictions"] for p in profiles),
        "recycles": sum(p["recycles"] for p in profiles),
        "swap_used_pct": _last_pressure[0],
        "psi_some10": _last_pressure[1],
    }


async def sweep_isolated_profiles():
    ttl = acp_mux_policy.isolated_limit("IDLE_TTL_S", 1800)
    limit = acp_mux_policy.isolated_limit("RSS_RECYCLE_MIB", 1228)
    if not ttl and not limit:
        return
    for owner in _live_isolated():
        if not owner.is_safely_idle():
            continue
        rss = owner.rss_mib()
        if limit and rss is not None and rss >= limit:
            await owner.recycle_idle("rss", rss)
        elif ttl and owner.idle_seconds() >= ttl:
            await owner.recycle_idle("ttl", rss)


async def _reap_isolated():
    while _live_isolated():
        await asyncio.sleep(_ISOLATED_SWEEP_S)
        try:
            await sweep_isolated_profiles()
        except Exception as exc:
            logger.warning("ACP isolated sweep failed error=%s", type(exc).__name__)


async def _admit_isolated_spawn():
    """Called under the spawn lock, held until the new child is visible."""
    global _last_pressure
    max_swap = acp_mux_policy.isolated_limit("MAX_SWAP_PCT", 75)
    max_psi = acp_mux_policy.isolated_limit("MAX_PSI_SOME10", 25)
    if not max_swap and not max_psi:
        return
    while True:
        swap, psi = _last_pressure = acp_mux_policy.host_memory_pressure()
        if not ((max_swap and swap is not None and swap > max_swap)
                or (max_psi and psi is not None and psi > max_psi)):
            return
        live = _live_isolated()
        if not live:
            return  # The first project may start even on a pressured host.
        oldest = min((o for o in live if o.is_safely_idle()), key=lambda o: o.last_activity_at, default=None)
        logger.warning("ACP isolated pressure swap_used_pct=%s psi_some10=%s action=%s",
                       swap, psi, "recycle" if oldest else "refuse")
        if oldest is None:
            raise AcpError(f"Isolated ACP start refused under memory pressure (swap={swap}%, PSI some10={psi})")
        await oldest.recycle_idle("pressure", oldest.rss_mib())


class _ProviderPacing:
    """Turn capacity and prompt-start spacing for one provider account.

    Homes isolate projects from each other, not from the provider: every home on
    the same route and account draws from the same limits.
    """

    def __init__(self, loop, max_turns: int):
        self.loop = loop
        self.max_turns = max_turns
        self.semaphore = asyncio.Semaphore(max_turns) if max_turns else None
        self.start_lock = asyncio.Lock()
        self.next_start = 0.0
        self.quarantined = 0


# Weak: the limits live exactly as long as some profile uses them.
_pacing: "weakref.WeakValueDictionary[tuple, _ProviderPacing]" = weakref.WeakValueDictionary()


def _provider_pacing(home: Path, relay_spec, account_id, max_turns: int) -> _ProviderPacing:
    if relay_spec is not None:
        key = ("relay", str(relay_spec.get("gateway_url") or relay_spec.get("relay_home") or home))
    elif account_id is not None:
        key = ("account", account_id)
    else:
        key = ("oauth", str(home))
    loop = asyncio.get_running_loop()
    pacing = _pacing.get(key)
    if pacing is None or pacing.loop is not loop or pacing.max_turns != max_turns:
        pacing = _pacing[key] = _ProviderPacing(loop, max_turns)
    return pacing


# Updates that only a running agent emits. Echoes, titles, command lists, usage
# and trailing tool updates can precede or outlive the prompt they arrive with.
EXECUTION_UPDATES = frozenset({"agent_message_chunk", "agent_thought_chunk", "tool_call"})


@dataclass(eq=False)
class _PromptExecution:
    """Whether the agent began one written prompt, and a Stop it may have missed."""

    generation: str
    started: bool = False
    settled: bool = False
    stop_requested: bool = False


def cached_profile(home: Path):
    return _owners.get(Path(home).resolve())


def orchestra_mcp_turn_active(session_id: str, token: str) -> bool:
    return bool(session_id and token) and any(
        not owner.failure and hmac.compare_digest(
            owner.active_orchestra_mcp_sessions.get(session_id, "").encode(), token.encode(),
        )
        for owner in _owners.values()
    )


def get_profile(home: Path, *, relay_spec: dict | None = None, account_id: str | None = None):
    """Per-home ACP owner. Relay, personal and isolated-account owners never share a home."""
    home = Path(home).resolve()
    if relay_spec is not None and account_id is not None:
        raise AcpError("ACP profile cannot be both a Hub relay and an isolated account")
    owner = _owners.get(home)
    if owner is None:
        owner = _owners[home] = AcpProfile(home, relay_spec=relay_spec, account_id=account_id)
    elif (relay_spec is not None) != (owner.relay_spec is not None):
        raise AcpError("ACP profile home cannot be shared between relay and local profiles")
    elif account_id != owner.account_id:
        raise AcpError("ACP profile home cannot be shared between isolated accounts and other profiles")
    if owner.loop is not asyncio.get_running_loop():
        raise AcpError("ACP profile belongs to another event loop")
    return owner


async def shutdown_profiles():
    global _isolated_reaper, _isolated_spawn_lock, _last_pressure
    # Include any child whose create_subprocess_exec is still in flight. Once
    # latched, a queued start cannot restart the reaper during teardown.
    async with _isolated_spawn_lock:
        owners = list(_owners.values())
        for owner in owners:
            if owner.isolated_project:
                owner._shutdown = True
        if _isolated_reaper is not None:
            _isolated_reaper.cancel()
            await asyncio.gather(_isolated_reaper, return_exceptions=True)
            _isolated_reaper = None
        _last_pressure = (None, None)
    # App shutdown is the only automatic registry reset. Sessions never evict owners.
    for owner in owners:
        # Set the cause before close wakes waiters. An earlier failure keeps
        # its own cause even if cleanup overlaps application shutdown.
        if not owner.failure:
            owner._shutdown = True
        await owner.close("ACP application shutdown")
    _owners.clear()
    _isolated_spawn_lock = asyncio.Lock()


def auto_approve_enabled() -> bool:
    return os.environ.get("ANTIGRAVITY_AUTO_APPROVE", "1").strip() != "0"


class AcpProfile:
    request_timeout = 20.0
    mcp_ready_timeout = 3.0
    prompt_cancel_timeout = 2.5

    def __init__(self, home: Path, *, relay_spec: dict | None = None, account_id: str | None = None):
        self.home = home
        self.relay_spec = dict(relay_spec) if relay_spec is not None else None
        # Isolated provider account (data/provider_accounts.json): own auth_home,
        # own latch/cooldown/egress pin; never the personal profile or a mux.
        self.account_id = account_id
        # A home serving one project may be terminated to prove that a Stop took effect.
        self.isolated_project = relay_spec is not None and acp_mux_policy.is_project_home(home)
        self.last_activity_at = monotonic()
        self.idle_evictions = self.memory_recycles = 0
        self._waiting_turns = 0
        from app.native_requests import profile_epoch
        self.epoch = profile_epoch(home)
        self.transport_generation = uuid.uuid4().hex
        self.permission_handlers = {}
        self.client_request_handlers = {}
        self.mux_leases = _ProjectLeases(self) if self.isolated_project else {}
        self.mux_config_hashes = {}
        self._native_mcp_catalog = True  # Require discovery until the peer identifies itself.
        self.mcp_ready_timeout = _timeout_seconds("ANTIGRAVITY_MCP_READY_TIMEOUT", self.mcp_ready_timeout)
        self._mcp_catalogs: dict[str, _McpCatalog] = {}
        self.mux_idle_tasks = {}
        self.orchestra_mcp_revision = None
        self._client_tasks = set()
        self._client_request_ids = OrderedDict()
        self._client_responses = {}
        self._permanent_failure = False
        self.uncertain_sessions = set()
        self._quarantined_slots = set()
        self.recovery_cleanup_needed = False
        self.loop = asyncio.get_running_loop()
        self.prompt_idle_timeout = _timeout_seconds("ANTIGRAVITY_PROMPT_IDLE_TIMEOUT", 600)
        self.prompt_max_timeout = _timeout_seconds("ANTIGRAVITY_PROMPT_MAX_TIMEOUT", 3600)
        self.steer_first_response_timeout = _timeout_seconds("ORCHESTRA_ACP_STEER_FIRST_RESPONSE_TIMEOUT_S", 180)
        self._prompt_deadlines: dict[str, tuple[asyncio.Timeout, float, bool]] = {}
        self._open_tools: dict[str, set[str]] = {}
        self._executions: dict[str, _PromptExecution] = {}
        self._stop_tasks = set()
        self._late_terminal_callbacks: list = []
        try:
            max_turns = max(0, int(os.environ.get("ANTIGRAVITY_MAX_CONCURRENT_TURNS", "0")))
        except ValueError:
            max_turns = 0
        self.max_concurrent_turns = max_turns
        self._pacing = _provider_pacing(home, relay_spec, account_id, max_turns)
        self.turn_semaphore = self._pacing.semaphore
        self.active_turn_count = 0
        self.active_orchestra_mcp_sessions: dict[str, str] = {}
        self.orchestra_mcp_registrations: dict[str, tuple[str, str]] = {}
        self._prompt_start_lock = self._pacing.start_lock
        interval = os.environ.get("ANTIGRAVITY_PROMPT_START_INTERVAL")
        default_interval = 0.0 if os.environ.get("PYTEST_CURRENT_TEST") else 0.30
        try:
            seconds = float(interval) if interval is not None else default_interval
        except ValueError:
            seconds = default_interval
        self._prompt_start_interval = seconds if math.isfinite(seconds) and seconds >= 0 else default_interval
        self._setup_lock = asyncio.Lock()
        self.session_locks: dict[str, asyncio.Lock] = {}
        self._start_lock = asyncio.Lock()
        self._relay_restart_after = 0.0
        self._relay_blocked_until = 0.0
        self._relay_prompts = set()
        self._write_lock = asyncio.Lock()
        self.process = None
        self._reader = None
        self._stderr = None
        self._lock_fd = None
        self._cleanup_task = None
        self._next_id = 0
        self._pending = {}
        self._pending_sessions = {}
        self._pending_methods = {}
        self._pending_steered = {}
        self._steer_retries: dict[str, _SteerRetry] = {}
        self._started_prompts: dict[asyncio.Future, str] = {}
        self._late_prompts = {}
        self.listeners = {}
        self.sessions = set()
        self.models = set()
        self.model_states = {}
        self.cost_totals = {}
        self.usage_totals = {}
        # Last readings are useful evidence even if they span missing steps.
        self.accounting_gaps: dict[str, set[str]] = {}
        # Remote cache estimates survive local session and transport cleanup.
        self.session_last_turn_at = {}
        self.capabilities = {}
        self.failure = ""
        self._shutdown = False

    def child_alive(self) -> bool:
        return self.process is not None and self.process.returncode is None

    def rss_mib(self) -> float | None:
        if self.child_alive():
            return acp_mux_policy.process_rss_mib(self.process.pid)
        return None

    def idle_seconds(self) -> float:
        return max(0.0, monotonic() - self.last_activity_at)

    def is_safely_idle(self) -> bool:
        # Detached runs retain a lease. An idle native session alone can resume.
        return not (
            self.failure or self._shutdown or self._start_lock.locked() or self._setup_lock.locked()
            or self._write_lock.locked() or any(lock.locked() for lock in self.session_locks.values())
            or self.active_turn_count or self._waiting_turns or self.active_orchestra_mcp_sessions
            or self.listeners or self._pending or self._started_prompts or self._relay_prompts
            or self._prompt_deadlines or self._open_tools or self.permission_handlers
            or self.client_request_handlers or self._client_tasks or self._stop_tasks
            or self.mux_leases or self.mux_idle_tasks or self._late_prompts
            or self.uncertain_sessions or self._quarantined_slots
            or any(not execution.settled for execution in self._executions.values())
        )

    async def recycle_idle(self, reason: str, rss: float | None):
        # No suspension between the safety check and close latching failure.
        # Concurrent starts wait for the shielded cleanup before replacing pipes.
        if not self.isolated_project or not self.child_alive() or not self.is_safely_idle():
            return
        logger.info("ACP isolated recycle reason=%s profile_hash=%s rss_mib=%s idle_seconds=%.1f",
                    reason, _sid_hash(str(self.home)), rss, self.idle_seconds())
        await self.close(IDLE_RETIREMENT)
        if reason == "ttl":
            self.idle_evictions += 1
        else:
            self.memory_recycles += 1

    def _transport_error(self):
        if self._shutdown:
            return AcpShutdown(self.failure)
        return AcpError(self.failure or "ACP daemon unavailable")

    @asynccontextmanager
    async def turn_slot(self, backend):
        app_session_id = getattr(backend, "app_session_id", "")
        if self.turn_semaphore is not None:
            scoped = bool(app_session_id or getattr(backend, "owner_id", ""))
            self._waiting_turns += 1
            try:
                async with asyncio.timeout(self.prompt_max_timeout if scoped else self.request_timeout):
                    await self.turn_semaphore.acquire()
            except TimeoutError:
                raise AcpSessionError("ACP prompt capacity busy/uncertain; no submission") from None
            finally:
                self._waiting_turns -= 1

        grants = self.active_orchestra_mcp_sessions
        if app_session_id in grants:
            self._release_turn_slot()
            raise AcpSessionError("ACP application session already has an active turn")
        if app_session_id:
            grants[app_session_id] = ""

        def authorize_mcp():
            registration = self.orchestra_mcp_registrations.get(backend.session_id)
            if (registration is None or registration[0] != app_session_id
                    or self.failure or grants is not self.active_orchestra_mcp_sessions):
                raise AcpSessionError("ACP MCP registration unavailable")
            grants[app_session_id] = registration[1]

        self.active_turn_count += 1
        self.last_activity_at = monotonic()
        try:
            yield authorize_mcp
        finally:
            self.last_activity_at = monotonic()
            self.active_turn_count -= 1
            grants.pop(app_session_id, None)
            sid = backend.session_id
            # Keep the capacity reservation until a terminal reply or transport exit.
            if sid in self.uncertain_sessions and sid not in self._quarantined_slots and not self.failure:
                self._quarantined_slots.add(sid)
                self._pacing.quarantined += 1
            else:
                self._release_turn_slot()
            if (not self.active_turn_count and not self.failure and self.max_concurrent_turns
                    and self._quarantined_slots and self._pacing.quarantined == self.max_concurrent_turns):
                await self.close("ACP profile idle with all slots quarantined")

    def quarantine_session(self, sid):
        self.uncertain_sessions.add(sid)
        registration = self.orchestra_mcp_registrations.pop(sid, None)
        if registration is not None:
            app_id, token = registration
            if self.active_orchestra_mcp_sessions.get(app_id) == token:
                # Reserve the slot until the turn exits, while denying HTTP.
                self.active_orchestra_mcp_sessions[app_id] = ""

    def add_late_terminal_callback(self, callback):
        if callback not in self._late_terminal_callbacks:
            self._late_terminal_callbacks.append(callback)

    def _notify_late_terminal(self, sid: str, *, generation: str):
        for callback in list(self._late_terminal_callbacks):
            try:
                callback(self, sid, generation)
            except Exception as exc:
                logger.warning(
                    "ACP late terminal callback failed sid_hash=%s err=%s: %s",
                    _sid_hash(sid), type(exc).__name__, exc,
                )

    def _release_turn_slot(self):
        if self.turn_semaphore is not None:
            self.turn_semaphore.release()

    def _release_quarantined_slot(self, sid):
        self._quarantined_slots.remove(sid)
        self._pacing.quarantined -= 1
        self._release_turn_slot()

    def session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self.session_locks.get(session_id)
        if lock is None:
            lock = self.session_locks[session_id] = asyncio.Lock()
        return lock

    @staticmethod
    def model_state(result):
        """Keep both selector values and the peer's optional variant catalog."""
        options = result.get("configOptions") or []
        def select(category):
            return next((o for o in options if isinstance(o, dict) and
                         (o.get("category") == category or o.get("id") == category)), None)
        def values(option):
            result = set()
            for entry in (option or {}).get("options", []) or []:
                if not isinstance(entry, dict):continue
                for row in ([entry] if "value" in entry else entry.get("options", []) or []):
                    if isinstance(row, dict) and isinstance(row.get("value"), str):result.add(row["value"])
            return result
        option, thought = select("model"), select("thought_level")
        models = result.get("models") or {}
        legacy = {r["modelId"] for r in models.get("availableModels", []) or []
                  if isinstance(r, dict) and isinstance(r.get("modelId"), str)}
        return {"config_id": option.get("id") if option else None,
                "current": option.get("currentValue") if option else models.get("currentModelId"),
                "available": values(option) if option else legacy,
                "thought_config_id": thought.get("id") if thought else None,
                "current_thought": thought.get("currentValue") if thought else None,
                "thought_available": values(thought), "legacy_available": legacy,
                "model_present": option is not None or bool(models), "thought_present": thought is not None}

    @staticmethod
    def published_models(state):
        direct = set(state["available"])
        legacy = set(state.get("legacy_available", ()))
        current = state.get("current")
        # Thought choices describe ONLY the active family. Never extrapolate its
        # levels onto inactive families; their explicit legacy variants remain valid.
        if current in direct and state.get("thought_config_id") and not re.search(r"-(xhigh|high|medium|low)$", current):
            variants = {current + "-" + level for level in state["thought_available"]}
            catalog_variants = {v for v in legacy if any(v.startswith(family + "-")
                for family in direct if not re.search(r"-(xhigh|high|medium|low)$", family))}
            direct.update(variants & legacy if catalog_variants else variants)
            # A legacy variant for the active family cannot override its current
            # thought selector's narrower offered levels in readiness projections.
            legacy = {v for v in legacy if not v.startswith(current + "-")}
        return direct | legacy

    def remember_model_state(self, sid, result):
        state = self.model_state(result)
        if "models" not in result and sid in self.model_states:
            state["legacy_available"] = self.model_states[sid].get("legacy_available", set())
        if not state["model_present"] and state["thought_present"] and sid in self.model_states:
            previous = self.model_states[sid]
            state = {**previous, **{k:state[k] for k in
                ("thought_config_id", "current_thought", "thought_available", "thought_present")}}
        if state["current"] is not None:
            self.model_states[sid] = state
            self.models = set().union(*(self.published_models(s) for s in self.model_states.values()))
        return state

    def _check_settings(self):
        # Never rewrite existing settings or infer that absence means no spending.
        try:
            cli = json.loads((self.home / ".gemini/antigravity-acp/settings.json").read_text())
            config = json.loads((self.home / ".gemini/config/config.json").read_text())
        except (OSError, ValueError):
            raise AcpError("ACP profile requires explicit no-credit settings") from None
        if cli.get("useG1Credits") is not False or config.get("userSettings", {}).get("useAiCredits") is not False:
            raise AcpError("ACP profile credit settings must both be false")

    async def _prepare_account_spawn(self, backend, before_spawn) -> dict:
        """Fail-closed launch preparation for an isolated Antigravity account.

        Order: account config + latch → private auth_home (must be this owner's home,
        never personal) → no-credit settings → cached login → lifetime lock →
        token-store link → isolated env → per-account spawner latch file → egress
        verification pinned to the account's own proxy and country.
        """
        from app.provider_accounts import (
            ProviderAccountError,
            ensure_account_auth_home,
            is_provider_account_disabled,
            personal_antigravity_auth_homes,
            require_provider_account,
            sync_account_spawner_latch,
        )
        from app.provider_safety import EgressSafetyError, verify_provider_egress

        account_id = self.account_id
        try:
            account = require_provider_account(account_id, provider="antigravity")
            home = ensure_account_auth_home(account)
        except (ProviderAccountError, OSError, ValueError) as exc:
            raise AcpError(f"Isolated Antigravity account {account_id!r} unavailable: {exc}") from None
        if home != Path(self.home).resolve() or home in personal_antigravity_auth_homes():
            raise AcpError("Isolated Antigravity account home does not match its ACP owner")
        if is_provider_account_disabled(account_id):
            raise AcpError(f"Isolated Antigravity account {account_id!r} is disabled")
        self._check_settings()
        if not backend._has_cached_credentials(self.home):
            raise AcpError(
                f"Isolated Antigravity account {account_id!r} has no cached login; "
                "run scripts/gemini_profile_login.py login --account <id>"
            )
        self._lock_fd = os.open(self.home / ".orchestra-acp.lock",
                                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if before_spawn is not None:
            await before_spawn()
        from app.antigravity_auth import prepare_acp_token_store
        prepare_acp_token_store(self.home)
        try:
            env = backend.account_cli_environment(account)
        except EgressSafetyError as exc:
            raise AcpError(str(exc)) from None
        try:
            # The spawner treats a missing latch file as "enabled": always write it.
            sync_account_spawner_latch(account)
        except (OSError, ValueError) as exc:
            raise AcpError(f"Isolated Antigravity account latch unavailable ({type(exc).__name__})") from None
        # Verified against the trusted service environment (where the account's proxy
        # was resolved); proxy_url asserts that the CLI really uses the account's proxy.
        await verify_provider_egress(
            "antigravity",
            account_id=account_id,
            proxy_url=env["ANTIGRAVITY_PROXY_URL"],
            require_residential_proxy=True,
        )
        return env

    async def refresh_orchestra_mcp(self, revision, *, busy):
        """Under the setup lock, retire the transport that owns stale MCP children."""
        if (self.orchestra_mcp_revision not in (None, revision) and not self.failure
                and self.process is not None and self.process.returncode is None):
            if busy or self._pending or self._late_prompts:
                raise AcpMcpRefreshBusy("Orchestra MCP refresh is waiting for active ACP turns")
            # Idle sockets can rebind their native SID on the next explicit turn.
            self.mux_leases.clear()
            await self.close("Orchestra MCP source changed")
        self.orchestra_mcp_revision = revision

    async def start(self, *, before_spawn=None, executable=None):
        global _isolated_reaper
        from app import backend_antigravity as backend
        async with self._start_lock:
            if self._shutdown:
                raise self._transport_error()
            if self._permanent_failure:
                raise AcpError(self.failure)
            if self.relay_spec is not None and self.loop.time() < self._relay_blocked_until:
                raise AcpSessionError("Hub relay OAuth token refresh failed again; restart cooldown active")
            if self.process is not None and self.process.returncode is not None and not self.failure:
                await self.close("ACP daemon exited; next explicit turn may recreate transport")
            if self.failure:
                # Drain the old reader before replacing its pipes.
                if self.relay_spec is not None and self._cleanup_task is not None:
                    await asyncio.shield(self._cleanup_task)
                else:
                    await self.close(self.failure)
                self.process = self._reader = self._stderr = self._cleanup_task = None
                self.failure = ""
                self.transport_generation = uuid.uuid4().hex
                self.sessions.clear()
                self.models.clear()
                self.model_states.clear()
                self.mux_config_hashes.clear()
                self._mcp_catalogs.clear()
                self.cost_totals.clear()
                self.usage_totals.clear()
                self.accounting_gaps.clear()
                self.uncertain_sessions.clear()
                self._late_prompts.clear()
                self._open_tools.clear()
                self._executions.clear()
                self.recovery_cleanup_needed = False
                self._client_request_ids.clear()
                self._client_responses.clear()
            if self.process is not None:
                return
            stage = "profile_setup"
            try:
                if self.relay_spec is not None:
                    stage = "relay_setup"
                    if self.home.resolve() == Path(backend.ANTIGRAVITY_AUTH_HOME).resolve():
                        raise AcpError("ACP relay profile must not use personal auth home")
                    backend._ensure_relay_profile(self.home)
                    self._check_settings()
                    stage = "profile_lock"
                    self._lock_fd = os.open(self.home / ".orchestra-acp.lock",
                                            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if before_spawn is not None:
                        stage = "before_spawn"
                        await before_spawn()
                    stage = "relay_environment"
                    env = backend.relay_cli_environment(self.home, self.relay_spec)
                    target_bin = executable or self.relay_spec["binary_path"]
                    use_par_server = Path(target_bin).name.endswith(".par")
                    if use_par_server:
                        if self.isolated_project:
                            # This server has no --gemini-dir and could share state between projects.
                            raise AcpError("Isolated ACP project home requires a binary with --gemini-dir")
                        cmd = [target_bin]
                        if sys.platform == "linux":
                            cmd.append("--uid=")
                    else:
                        env.pop("AGY_LLM_GATEWAY_URL", None)
                        env.pop("AGY_ACP_ENABLE_GATEWAY_AUTH", None)
                        cmd = [target_bin, "acp", "--disable-telemetry"]
                        if auto_approve_enabled():
                            cmd.append("--dangerously-skip-permissions")
                        cmd.extend([
                            "--gemini-dir", str(self.home / ".gemini"),
                            "--app-data-dir", "antigravity-acp",
                            f"--cloud_code_endpoint={self.relay_spec['gateway_url']}",
                        ])
                    client_info = (
                        {"name": "zed", "version": "0.0.0"}
                        if use_par_server
                        else {"name": "orchestra", "version": "1"}
                    )
                elif self.account_id is not None:
                    stage = "account_prepare"
                    env = await self._prepare_account_spawn(backend, before_spawn)
                    if not os.environ.get("PYTEST_CURRENT_TEST"):
                        launcher = Path.home() / ".local/bin/agy.real"
                        if launcher.resolve() != Path("/usr/local/libexec/orchestra-agy-ipc.py"):
                            raise AcpError("ACP IPC launcher unavailable")
                        env["ORCHESTRA_AGY_SPAWNER_SOCK"] = "/run/orchestra-agy/spawner.sock"
                        executable = str(launcher)
                    cmd = [executable or backend.ANTIGRAVITY_BIN, "acp", "--disable-telemetry"]
                    if auto_approve_enabled():
                        cmd.append("--dangerously-skip-permissions")
                    cmd.extend([
                        "--gemini-dir", str(self.home / ".gemini"),
                        "--app-data-dir", "antigravity-acp",
                    ])
                    use_par_server = False
                    client_info = {"name": "orchestra", "version": "1"}
                else:
                    self._check_settings()
                    if not backend._has_cached_credentials(self.home):
                        raise AcpError("ACP requires an existing cached login; interactive login is not supported")
                    # Lifetime lock; no polling, busy wait, token locks or token copies.
                    stage = "profile_lock"
                    self._lock_fd = os.open(self.home / ".orchestra-acp.lock",
                                            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if before_spawn is not None:
                        stage = "before_spawn"
                        await before_spawn()
                    stage = "token_store"
                    from app.antigravity_auth import prepare_acp_token_store
                    prepare_acp_token_store(self.home)
                    # One Go tokenSource/mutex, not independently refreshing subprocesses.
                    stage = "environment"
                    from app.provider_safety import verify_provider_egress
                    env = backend.cli_environment(self.home)
                    if not os.environ.get("PYTEST_CURRENT_TEST"):
                        launcher = Path.home() / ".local/bin/agy.real"
                        if launcher.resolve() != Path("/usr/local/libexec/orchestra-agy-ipc.py"):
                            raise AcpError("ACP IPC launcher unavailable")
                        env.update(ALLOW_DATACENTER_OAUTH_EGRESS="0", AGY_ALLOW_WHEN_DISABLED="0",
                                   ORCHESTRA_AGY_SPAWNER_SOCK="/run/orchestra-agy/spawner.sock")
                        stage = "egress"
                        await verify_provider_egress("antigravity", env=env, enforce_in_tests=True)
                        executable = str(launcher)
                    stage = "command"
                    cmd = [executable or backend.ANTIGRAVITY_BIN, "acp", "--disable-telemetry"]
                    if auto_approve_enabled():
                        cmd.append("--dangerously-skip-permissions")
                    cmd.extend([
                        "--gemini-dir", str(self.home / ".gemini"),
                        "--app-data-dir", "antigravity-acp",
                    ])
                    use_par_server = False
                    client_info = {"name": "orchestra", "version": "1"}
                stage = "spawn"
                spawn_options: dict = {}
                if getattr(self, "_isolate_worker_cgroup", True):
                    from app.agent_cgroups import acp_worker_process_options
                    spawn_options = acp_worker_process_options()
                async with _isolated_spawn_lock if self.isolated_project else nullcontext():
                    if self.isolated_project:
                        if self._shutdown:
                            raise self._transport_error()
                        await _admit_isolated_spawn()
                    self.process = await asyncio.create_subprocess_exec(
                        *cmd,
                        cwd=str(self.home), env=env,
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE, start_new_session=True,
                        limit=_STDIO_LIMIT,
                        **spawn_options,
                    )
                    self.last_activity_at = monotonic()
                    if self.isolated_project and (_isolated_reaper is None or _isolated_reaper.done()):
                        _isolated_reaper = asyncio.create_task(_reap_isolated())
                stage = "initialize"
                self._reader = asyncio.create_task(self._read())
                self._stderr = asyncio.create_task(self._drain_stderr())
                initialized = await self.request("initialize", {
                    "protocolVersion": 1,
                    "clientInfo": client_info,
                    "clientCapabilities": {},
                })
                if initialized.get("protocolVersion") not in ((1, 2) if self.relay_spec is not None else (1,)):
                    raise AcpError("Unsupported ACP protocol version")
                self.capabilities = initialized.get("agentCapabilities") or {}
                # Schema files are an Antigravity convention. ACP mcpCapabilities
                # describes transports and is absent on some native relay versions.
                info = initialized.get("agentInfo")
                meta = self.capabilities.get("_meta")
                self._native_mcp_catalog = (
                    use_par_server
                    or (isinstance(info, dict) and info.get("name") == "Antigravity ACP Server")
                    or (isinstance(meta, dict) and "antigravity" in meta)
                )
                methods = initialized.get("authMethods") or []
                if methods:
                    stage = "authenticate"
                    if self.relay_spec is not None and use_par_server:
                        chosen = (
                            next((m for m in methods if m.get("id") == "gateway"), None)
                            or next((m for m in methods if m.get("id") == "oauth-personal"), None)
                        )
                        if chosen is None:
                            raise AcpError("ACP relay gateway auth method unavailable; no auth fallback")
                    else:
                        chosen = next((m for m in methods if m.get("id") == "oauth-personal"), None)
                        if chosen is None:
                            raise AcpError("ACP cached personal OAuth method unavailable; no auth fallback")
                    await self.request("authenticate", {"methodId": chosen["id"]})
            except BaseException as exc:
                if isinstance(exc, Exception) and not isinstance(exc, AcpError):
                    _warn_startup_failure(stage, exc)
                reason = str(exc) if isinstance(exc, AcpError) else "ACP startup failed; operator recovery required"
                if self.relay_spec is not None and isinstance(exc, AcpRelayOAuthError):
                    self._note_relay_failure()
                await self.close(reason)
                if isinstance(exc, (AcpRelayOAuthError, AcpShutdown)):
                    raise
                if self._shutdown:
                    raise self._transport_error() from None
                raise AcpError(reason) from None

    async def _write(self, message, *, before_write=None, on_written=None, on_started=None):
        process = self.process
        if self.failure or process is None or process.returncode is not None:
            raise self._transport_error()
        ceiling = 1024 * 1024
        if (self.capabilities.get("promptCapabilities", {}).get("audio") is True
                and message.get("method") == "session/prompt" and any(
            block.get("type") == "audio" for block in message.get("params", {}).get("prompt", ())
            if isinstance(block, dict)
        )):
            ceiling = 32 * 1024 * 1024
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        if len(payload) > ceiling:
            raise AcpSessionError("ACP message exceeds frame limit")
        async with self._write_lock:
            if self.failure or process is not self.process or process.returncode is not None:
                raise self._transport_error()
            if before_write is not None:
                await before_write()
            if self.failure or process is not self.process or process.returncode is not None:
                raise self._transport_error()
            if on_started is not None:
                on_started()
            if message.get("method") == "session/cancel":
                # A newer steer or interrupt can land during retry backoff.
                self._steer_retries.pop(message.get("params", {}).get("sessionId"), None)
            process.stdin.write(payload)
            await process.stdin.drain()
            if on_written is not None:
                on_written()

    async def notify(self, method, params):
        if method == "session/cancel" and (execution := self._executions.get(params.get("sessionId"))):
            # The agent ignores a cancel for a prompt it has not begun. Remember an
            # explicit Stop and repeat it on the first sign of execution.
            execution.stop_requested = not execution.started
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def prompt_state(self, sid) -> dict:
        """Execution evidence for a client that joins a running prompt."""
        execution = self._executions.get(sid)
        return {"executing": bool(execution and execution.started and not execution.settled),
                "openTools": sorted(self._open_tools.get(sid, ()))}

    def _note_execution(self, sid):
        execution = self._executions.get(sid) if isinstance(sid, str) else None
        if execution is None or execution.started or execution.settled or execution.generation != self.transport_generation:
            return
        execution.started = True
        note = getattr(self.permission_handlers.get(sid), "note_execution", None)
        if note is not None:
            note()
        if execution.stop_requested:
            execution.stop_requested = False
            task = asyncio.create_task(self._repeat_stop(sid))
            self._stop_tasks.add(task)
            task.add_done_callback(self._stop_tasks.discard)

    async def _repeat_stop(self, sid):
        logger.info("ACP repeating Stop after prompt start sid_hash=%s", _sid_hash(sid))
        try:
            async with asyncio.timeout(2):
                await self.notify("session/cancel", {"sessionId": sid})
        except (TimeoutError, AcpError, OSError) as exc:
            logger.warning("ACP repeated Stop could not be written (%s)", type(exc).__name__)

    async def cancel_prompt_at_tool_boundary(self, sid, ready):
        """Soft-cancel a prompt the agent is executing. False means nothing was sent."""
        async def before_write():
            # The cancel is session-scoped and unacknowledged: before execution it
            # is lost, and it must never reach a successor of this prompt.
            execution = self._executions.get(sid)
            if (execution is not None and (execution.settled or not execution.started)
                    or self._open_tools.get(sid) or not ready()):
                raise _SoftCancelDeferred

        try:
            await self._write({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}},
                              before_write=before_write)
        except _SoftCancelDeferred:
            return False
        return True

    def _note_relay_failure(self):
        # First replacement is immediate. If that child is poisoned too,
        # retire it but rate-limit subsequent spawns across all sessions.
        self._relay_blocked_until = self._relay_restart_after
        self._relay_restart_after = self.loop.time() + 10

    async def recycle_relay_oauth(self, generation: str) -> None:
        """Fence stale reports and coalesce concurrent failures under the setup lock."""
        if self.relay_spec is None:
            return
        async with self._setup_lock:
            if generation != self.transport_generation or self.failure or self._permanent_failure:
                return
            # Give peers a chance to receive their own definitive terminal. Never
            # infer a safe replay from another session's error or a broken pipe.
            if self._relay_prompts:
                await asyncio.wait(tuple(self._relay_prompts), timeout=2)
            if generation != self.transport_generation or self.failure:
                return
            self._note_relay_failure()
            await self.close("Hub relay OAuth token refresh failed")

    async def relay_prompt(self, params, **kwargs):
        """Classify before direct streaming or mux sequence/receipt assignment."""
        if self.relay_spec is None:
            raise AcpSessionError("Relay prompt requires a Hub relay profile")
        sid = params["sessionId"]
        generation = self.transport_generation
        updates = _RelayPromptUpdates(self.listeners[sid])
        self.listeners[sid] = updates
        done = self.loop.create_future()
        self._relay_prompts.add(done)
        try:
            try:
                result = await self.request("session/prompt", params, **kwargs)
            except Exception as exc:
                if is_request_too_large(error=exc):
                    updates.flush()
                    raise
                poisoned = isinstance(exc, AcpRelayOAuthError) or (
                    not isinstance(exc, (AcpQuotaCooldownError, AcpCancelledAfterDeadline))
                    and is_relay_oauth_poisoned_error(str(exc))
                )
                if not poisoned or (updates.text.strip() and not is_relay_oauth_poisoned_error(updates.text)):
                    updates.flush()
                if not poisoned or isinstance(exc, AcpRelayOAuthError):
                    raise
                raise AcpRelayOAuthError(generation) from None
            if acp_stop_reason(result) == REQUEST_TOO_LARGE:
                updates.flush()
                return result
            # Keep unrelated counters (e.g. 429 input tokens) out of classification.
            detail = {k: result[k] for k in (
                "error", "errorMessage", "message", "detail", "stopReason", "status", "code",
            ) if k in result}
            if result.get("stopReason") not in ("end_turn", "cancelled"):
                detail["response"] = result.get("response")
            if result.get("stopReason") != "cancelled" and updates.poisoned(json.dumps(detail, ensure_ascii=False)):
                if updates.text.strip() and not is_relay_oauth_poisoned_error(updates.text):
                    updates.flush()
                raise AcpRelayOAuthError(generation)
            updates.flush()
            return result
        finally:
            if self.listeners.get(sid) is updates:
                self.listeners[sid] = updates.emit
            self._relay_prompts.discard(done)
            done.set_result(None)

    async def request(self, method, params, *, timeout=None, before_write=None, on_written=None,
                      prompt_deadline=None, steered=False):
        sid = params.get("sessionId")
        if not (steered and method == "session/prompt" and isinstance(sid, str) and sid):
            return await self._request_once(
                method, params, timeout=timeout, before_write=before_write, on_written=on_written,
                prompt_deadline=prompt_deadline,
            )

        # A session owns one live prompt. Only a definitive refusal of the
        # written RPC can be retried, within its original deadline and grant.
        retries, base_delay = _steer_retry_settings()
        retry = _SteerRetry(self.transport_generation, prompt_deadline)
        self._steer_retries[sid] = retry
        try:
            for attempt in range(retries + 1):
                try:
                    return await self._request_once(
                        method, params, timeout=timeout, before_write=before_write if not attempt else None,
                        on_written=on_written if not attempt else None, prompt_deadline=retry.deadline, retry=retry,
                    )
                except AcpRPCRejected as exc:
                    delay = base_delay * 2**attempt
                    if (type(exc) is not AcpRPCRejected or exc is not retry.rejection
                            or exc.code in (413, -32600, -32601, -32602) or attempt >= retries
                            or not self._can_retry_steer(sid, retry, delay)):
                        raise
                    logger.warning(
                        "ACP steer retry attempt=%d max_retries=%d delay_s=%s method=%s rpc_code=%s sid_hash=%s relay=%s",
                        attempt + 1, retries, delay, method, exc.code, _sid_hash(sid), self.relay_spec is not None,
                    )
                    await asyncio.sleep(delay)
                    if not self._can_retry_steer(sid, retry):
                        raise
        finally:
            if self._steer_retries.get(sid) is retry:
                self._steer_retries.pop(sid)

    def _can_retry_steer(self, sid, retry, delay=0):
        return (self._steer_retries.get(sid) is retry and not self.failure
                and not self._shutdown and not self._permanent_failure
                and retry.generation == self.transport_generation and sid not in self.uncertain_sessions
                and self.loop.time() + delay < retry.deadline)

    async def _request_once(self, method, params, *, timeout, before_write, on_written, prompt_deadline, retry=None):
        steered = retry is not None
        setup = method in {"session/new", "session/load", "session/resume"}
        catalog = None
        if setup:
            for index, server in enumerate(params.get("mcpServers") or ()):
                name = server.get("name", "")
                if (self._native_mcp_catalog and re.fullmatch(r"orchestra_[0-9a-f]{12}", name)
                        and "--require-active-acp-turn" in server.get("args", ())):
                    catalog = await asyncio.to_thread(_McpCatalog, self.home, name)
                    previous = self._mcp_catalogs.get(params.get("sessionId"))
                    if previous is not None and previous.stale and previous.witness is None:
                        # A missed preload has no live mount to invalidate.
                        catalog.attempt = previous.attempt + 1
                    elif previous is not None and previous.stale and previous.witness is not None:
                        # Force replacement only for a previously published mount.
                        servers = list(params["mcpServers"])
                        refresh = {"name": "ORCHESTRA_ACP_REFRESH", "value": uuid.uuid4().hex}
                        servers[index] = {**server, "env": [*server.get("env", ()), refresh]}
                        params = {**params, "mcpServers": servers}
                    break
            # ACP filters built-ins before tool dispatch, even with auto-approval.
            # Reapply on resume to override pre-policy sidecar metadata.
            meta = params.get("_meta") or {}
            agy = meta.get("antigravity") or meta.get("agy") or {}
            disabled = list(agy.get("disabledTools") or [])
            if "schedule" not in disabled:
                disabled.append("schedule")
            params = {**params, "_meta": {**meta, "antigravity": {**agy, "disabledTools": disabled}}}
        self._next_id += 1
        request_id = self._next_id
        future = self.loop.create_future()
        self._pending[request_id] = future
        sid = params.get("sessionId")
        if isinstance(sid, str) and sid:
            self._pending_sessions[request_id] = sid
        prompt = method == "session/prompt" and isinstance(sid, str)
        self._pending_methods[request_id] = method
        self._pending_steered[request_id] = bool(prompt and steered)
        generation = self.transport_generation
        execution = _PromptExecution(generation)
        start_interval = self._prompt_start_interval if prompt else 0.0
        started = False

        def mark_started():
            nonlocal started
            started = True
            if prompt:
                self.last_activity_at = monotonic()
                self._started_prompts[future] = sid
                self._open_tools.pop(sid, None)
                # The reader can run during stdin.drain(), so install this first.
                self._executions[sid] = execution
            if start_interval:
                self._pacing.next_start = self.loop.time() + start_interval + random.uniform(0, start_interval / 3)

        async def prepare_prompt():
            from app.models import is_provider_disabled
            from app.provider_safety import get_antigravity_cooldown

            if self.account_id is not None:
                from app.provider_accounts import is_provider_account_disabled

                disabled = is_provider_account_disabled(self.account_id)
            else:
                disabled = is_provider_disabled("hub" if self.relay_spec is not None else "antigravity")
            if (self.failure or generation != self.transport_generation
                    or sid in self.uncertain_sessions or disabled):
                raise AcpSessionError("ACP session unavailable; no prompt submission")
            if self.relay_spec is None and (
                cooldown := (get_antigravity_cooldown() if self.account_id is None
                             else get_antigravity_cooldown(account_id=self.account_id))
            ) is not None:
                raise AcpQuotaCooldownError(message=cooldown["message"], until_ts=cooldown["until"])
            if catalog is not None and (catalog.stale or self._mcp_catalogs.get(sid) is not catalog):
                raise AcpMcpNotReady("Orchestra MCP registration changed before prompt submission")
            if retry and retry.rejection and not self._can_retry_steer(sid, retry):
                raise retry.rejection
            if before_write is not None:
                await before_write()

        try:
            # Wait outside the shared setup and write locks. Sibling sessions
            # and cancellation must remain usable while discovery is pending.
            if prompt and (catalog := self._mcp_catalogs.get(sid)) is not None:
                wait_started = self.loop.time()
                deadline = wait_started + self.mcp_ready_timeout
                while not await asyncio.to_thread(catalog.published):
                    if self.failure or generation != self.transport_generation:
                        raise self._transport_error()
                    if self._mcp_catalogs.get(sid) is not catalog:
                        raise AcpMcpNotReady("Orchestra MCP registration changed before prompt submission")
                    if catalog.stale or catalog.witness or self.loop.time() >= deadline:
                        logger.warning(
                            "ACP MCP catalog unavailable sid_hash=%s attempt=%d wait_s=%.3f had_witness=%s",
                            _sid_hash(sid), catalog.attempt, self.loop.time() - wait_started,
                            catalog.witness is not None,
                        )
                        catalog.stale = True
                        self.mux_config_hashes.pop(sid, None)
                        raise AcpMcpNotReady("Orchestra MCP catalog unavailable before prompt submission")
                    await asyncio.sleep(min(0.1, deadline - self.loop.time()))
            # Pace only prompt writes. Cancellation, client responses and setup RPCs
            # can still write while a prompt waits for its start time.
            async with (self._prompt_start_lock if start_interval else nullcontext()):
                delay = self._pacing.next_start - self.loop.time() if start_interval else 0
                if delay > 0:
                    if retry and retry.rejection and not self._can_retry_steer(sid, retry, delay):
                        raise retry.rejection
                    await asyncio.sleep(delay)
                duration = self.request_timeout if timeout is None else timeout
                async with asyncio.timeout(duration):
                    await self._write(
                        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                        before_write=prepare_prompt if prompt else before_write,
                        on_written=on_written, on_started=mark_started,
                    )
                    if not prompt:
                        result = await asyncio.shield(future)
                        if setup and generation == self.transport_generation:
                            attached = result.get("sessionId", sid)
                            if (isinstance(attached, str) and attached and (not sid or sid == attached)
                                    and (method != "session/new" or attached not in self.sessions)):
                                if catalog is None:
                                    self._mcp_catalogs.pop(attached, None)
                                else:
                                    self._mcp_catalogs[attached] = catalog
                        return result
            hard_deadline = (prompt_deadline if prompt_deadline is not None
                             else self.loop.time() + self.prompt_max_timeout)
            idle_timeout = self.prompt_idle_timeout
            if steered:
                idle_timeout = min(idle_timeout, self.steer_first_response_timeout)
            has_open_tool = bool(self._open_tools.get(sid))
            initial_deadline = hard_deadline if has_open_tool else min(hard_deadline, self.loop.time() + idle_timeout)
            async with asyncio.timeout_at(initial_deadline) as watchdog:
                self._prompt_deadlines[sid] = (watchdog, hard_deadline, steered and not has_open_tool)
                try:
                    return await asyncio.shield(future)
                except AcpRPCRejected as exc:
                    if retry:
                        retry.deadline = hard_deadline
                        retry.rejection = exc
                    raise
        except AcpSessionError:
            raise
        except AcpError:
            if prompt and started and not self._permanent_failure:
                self.quarantine_session(sid)
            raise
        except asyncio.CancelledError:
            # A cancelled request future does not terminate an already written prompt.
            if prompt and started and not future.done() and generation == self.transport_generation:
                self.quarantine_session(sid)
                if not self.failure:
                    self._late_prompts[request_id] = sid
            raise
        except TimeoutError:
            if not prompt or not started:
                raise AcpSessionError("ACP request timed out before prompt submission" if prompt
                                      else "ACP setup request timed out") from None
            deadline = self._prompt_deadlines.pop(sid, None)
            timeout_error = (
                "ACP steered prompt timed out waiting for provider activity"
                if deadline and deadline[2] else "ACP prompt timed out"
            )
            # Keep the original response future registered while cancelling.
            # A late success/negative RPC is terminal and releases the slot.
            cancel_result = None
            cancel_rpc_error = None
            try:
                async with asyncio.timeout(self.prompt_cancel_timeout):
                    if not future.done():
                        await self.notify("session/cancel", {"sessionId": sid})
                    cancel_result = await asyncio.shield(future)
            except AcpRPCRejected as rpc_exc:
                cancel_rpc_error = rpc_exc
            except (TimeoutError, AcpError, OSError) as cancel_exc:
                self.quarantine_session(sid)
                if not future.done() and not self.failure:
                    self._late_prompts[request_id] = sid
                logger.warning(
                    "ACP prompt reason=cancel_unconfirmed sid_hash=%s req_id=%s err=%s: %s",
                    _sid_hash(sid), request_id, type(cancel_exc).__name__, timeout_error,
                )
                raise AcpSessionError(f"{timeout_error}; cancellation unconfirmed") from None
            logger.warning(
                "ACP prompt reason=deadline_cancelled sid_hash=%s req_id=%s rpc_code=%s: %s",
                _sid_hash(sid), request_id,
                getattr(cancel_rpc_error, "code", None) if cancel_rpc_error is not None else None,
                timeout_error,
            )
            raise AcpCancelledAfterDeadline(
                f"{timeout_error}; terminal response received after deadline",
                result=cancel_result if isinstance(cancel_result, dict) else None,
                rpc_error=cancel_rpc_error,
            ) from None
        except (BrokenPipeError, ConnectionResetError, OSError):
            if prompt and started:
                self.quarantine_session(sid)
            await self.close("ACP transport write failed; outcome unknown, no replay")
            raise AcpError(self.failure) from None
        finally:
            if prompt:
                self.last_activity_at = monotonic()
                self._prompt_deadlines.pop(sid, None)
                self._open_tools.pop(sid, None)
                # An unsettled prompt can still start. Its Stop must survive this waiter.
                execution.settled = request_id not in self._late_prompts
            self._pending.pop(request_id, None)
            self._pending_sessions.pop(request_id, None)
            self._pending_methods.pop(request_id, None)
            self._pending_steered.pop(request_id, None)
            self._started_prompts.pop(future, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # retrieve exceptions when timeout raced EOF

    def _track_open_tool(self, sid: str, method: str, params: dict) -> None:
        if method != "session/update":
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind not in {"tool_call", "tool_call_update"}:
            return
        tid = update.get("toolCallId")
        if not isinstance(tid, str) or not tid:
            return
        status = update.get("status")
        if status in TERMINAL_TOOL_STATUSES:
            catalog = self._mcp_catalogs.get(sid)
            if status == "failed" and catalog is not None and catalog.rejected(update):
                # The current turn may already have side effects. Preserve its
                # result and re-register on the next unwritten prompt only.
                catalog.stale = True
                self.mux_config_hashes.pop(sid, None)
                logger.warning("ACP rejected a registered Orchestra MCP tool sid_hash=%s", _sid_hash(sid))
            open_set = self._open_tools.get(sid)
            if open_set is not None:
                open_set.discard(tid)
                if not open_set:
                    self._open_tools.pop(sid, None)
        elif kind == "tool_call" or status in _OPEN_TOOL_STATUSES:
            self._open_tools.setdefault(sid, set()).add(tid)

    def _note_prompt_activity(self, sid, method, params):
        if not isinstance(sid, str):
            return
        self.last_activity_at = monotonic()
        # Revoke before listener filtering, permission deduplication or even
        # watchdog installation (the reader can run during stdin.drain()).
        if method in ("session/update", "session/request_permission", "session/error", "error"):
            self._steer_retries.pop(sid, None)
        self._track_open_tool(sid, method, params)
        update = params.get("update")
        if method == "session/update" and isinstance(update, dict) and update.get("sessionUpdate") in EXECUTION_UPDATES:
            self._note_execution(sid)
        active = self._prompt_deadlines.get(sid)
        if active is not None:
            watchdog, hard_deadline, waiting_for_first_response = active
            if watchdog.expired():
                return
            if waiting_for_first_response:
                # Echoes, usage and configuration updates can arrive while inference is stalled.
                if method != "session/request_permission" and not (
                    method == "session/update" and isinstance(update, dict)
                    and update.get("sessionUpdate") in {
                        "agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update",
                    }
                ):
                    return
                self._prompt_deadlines[sid] = (watchdog, hard_deadline, False)
            if self._open_tools.get(sid):
                # Suspend idle watchdog while native tool call(s) are open; keep hard cap.
                watchdog.reschedule(hard_deadline)
            else:
                watchdog.reschedule(min(hard_deadline, self.loop.time() + self.prompt_idle_timeout))

    async def _read(self):
        noise = 0
        phase, size = "read", 0
        try:
            frames = _stdout_frames(self.process.stdout)
            while True:
                phase, size = "read", 0
                line = await anext(frames)
                size = len(line)
                phase = "noise"
                if _stdout_noise(line):
                    noise += 1
                    if noise > 8:
                        raise AcpError("Excessive ACP stdout diagnostics")
                    if noise == 1:
                        logger.warning("ACP profile reader reason=stdout_noise phase=noise bytes=%d", size)
                    continue
                noise = 0
                phase = "decode"
                message = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields,
                                     parse_constant=_invalid_constant)
                del line
                phase = "envelope"
                _validate_envelope(message, size)
                phase = "dispatch"
                if "method" in message:
                    method, params = message["method"], message.get("params", {})
                    if isinstance(params, dict) and (method.startswith("session/") or method == "error"):
                        self._note_prompt_activity(params.get("sessionId"), method, params)
                    if "id" in message:
                        # No filesystem/terminal capability advertised. Permission
                        # requests fail closed; unknown client methods are bounded errors.
                        reply = {"jsonrpc": "2.0", "id": message["id"]}
                        if not isinstance(params, dict):
                            reply["error"] = {"code": -32602, "message": "Invalid params"}
                            await self._write(reply)
                            continue
                        if method == "session/request_permission":
                            identity = json.dumps(message["id"],sort_keys=True)
                            digest=hashlib.sha256(json.dumps(params,sort_keys=True).encode()).hexdigest()
                            if identity in self._client_request_ids:
                                if self._client_request_ids[identity]!=digest:
                                    raise AcpError("ACP native RPC identity reused with changed payload")
                                response = self._client_responses.get(identity)
                                if response is not None:
                                    await self._write(response)
                                continue  # In-flight duplicate shares the original decision.
                            self._prune_client_requests()
                            if len(self._client_tasks)>=16:
                                await self._write({"jsonrpc":"2.0","id":message["id"],"result":{"outcome":{"outcome":"cancelled"}}})
                                continue
                            self._client_request_ids[identity]=digest
                            self._note_execution(params.get("sessionId"))
                            task=asyncio.create_task(self._permission(message["id"],params))
                            self._client_tasks.add(task)
                            task.add_done_callback(self._client_tasks.discard)
                            continue
                        relay = self.client_request_handlers.get(params.get("sessionId"))
                        if method in ("fs/read_text_file", "fs/write_text_file") and relay and len(self._client_tasks) < 16:
                            task = asyncio.create_task(self._relay_fs(relay, message))
                            self._client_tasks.add(task)
                            task.add_done_callback(self._client_tasks.discard)
                            continue
                        reply["error"] = {"code": -32601, "message": "Client method unsupported"}
                        await self._write(reply)
                    elif method == "session/update" or (
                        method in ("session/error", "error")
                        and (self.relay_spec is not None or is_request_too_large(error=params))
                    ):
                        sid = params.get("sessionId")
                        update = (params.get("update") or {}) if method == "session/update" else {
                            "sessionUpdate": "error", "error": params,
                        }
                        if sid in self.sessions and update.get("sessionUpdate") == "config_option_update":
                            self.remember_model_state(sid, update)
                        callback = self.listeners.get(sid)
                        if callback:
                            callback(update)
                else:
                    late = self._late_prompts.get(message.get("id"))
                    if late is not None:
                        self.last_activity_at = monotonic()
                        self._late_prompts.pop(message.get("id"))
                        self._executions.pop(late, None)
                        if "error" in message:
                            from app import backend_antigravity as backend
                            from app.provider_safety import parse_antigravity_quota_cooldown, trip_antigravity_cooldown
                            if self.relay_spec is None and backend._is_account_disabled_payload(message["error"]):
                                self._permanent_failure = True
                                reason = "ACP confirmed account-disabled/Terms-of-Service refusal"
                                backend._trip_antigravity_circuit_breaker(reason, account_id=self.account_id)
                                await self.close(reason)
                                return
                            raw_err = (
                                message["error"] if isinstance(message["error"], str)
                                else json.dumps(message["error"], ensure_ascii=False)
                            )
                            # Isolated accounts never consult the personal quota cache.
                            late_model = (
                                None if self.account_id is not None
                                else (self.model_states.get(late) or {}).get("current")
                            )
                            is_quota, until_ts, _ = parse_antigravity_quota_cooldown(raw_err, model=late_model)
                            if (is_quota and self.relay_spec is None
                                    and not is_request_too_large(error=message["error"])):
                                trip_antigravity_cooldown(
                                    raw_err, until_ts=until_ts, model=late_model, account_id=self.account_id,
                                )
                        self.uncertain_sessions.discard(late)
                        if late in self._quarantined_slots:
                            self._release_quarantined_slot(late)
                        self._notify_late_terminal(late, generation=self.transport_generation)
                        continue
                    future = self._pending.get(message.get("id"))
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        # Classify definite account/ToS bans and quota cooldown BEFORE discarding details.
                        from app import backend_antigravity as backend
                        from app.provider_safety import parse_antigravity_quota_cooldown, trip_antigravity_cooldown
                        error = message["error"]
                        request_id = message["id"]
                        req_sid = self._pending_sessions.get(request_id)
                        method = self._pending_methods.get(request_id)
                        code = error.get("code") if isinstance(error, dict) else None
                        # The mux and cancellation diagnostics may print this value.
                        if type(code) is not int or not -(2**31) <= code < 2**31:
                            code = None
                        banned = self.relay_spec is None and backend._is_account_disabled_payload(error)
                        if banned:
                            self._permanent_failure = True
                            backend._trip_antigravity_circuit_breaker(
                                "ACP confirmed account-disabled/Terms-of-Service refusal",
                                account_id=self.account_id,
                            )
                            refusal = AcpAccountDisabledError("ACP account disabled; operator recovery required")
                        elif is_request_too_large(error=error):
                            # Preserve only the HTTP classification across RPC sanitization.
                            code = 413
                            refusal = AcpRPCRejected(code, method=method)
                        else:
                            raw_err = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
                            req_model = (
                                (self.model_states.get(req_sid) or {}).get("current")
                                if req_sid and self.account_id is None else None
                            )
                            is_quota, until_ts, reset_s = parse_antigravity_quota_cooldown(raw_err, model=req_model)
                            if is_quota:
                                if self.relay_spec is not None:
                                    info = {"message": "Hub relay Antigravity limit reached", "until": until_ts}
                                else:
                                    info = trip_antigravity_cooldown(
                                        raw_err, until_ts=until_ts, model=req_model, account_id=self.account_id,
                                    )
                                refusal = AcpQuotaCooldownError(
                                    code,
                                    message=info["message"],
                                    until_ts=info["until"],
                                    reset_seconds=reset_s,
                                    raw_error=_quota_rpc_summary(code, reset_s),
                                )
                            else:
                                refusal = AcpRPCRejected(code, method=method)
                                if self.relay_spec is not None:
                                    # A vendor error update can precede a generic RPC refusal.
                                    listener = self.listeners.get(req_sid)
                                    matches = (listener.poisoned(raw_err) if isinstance(listener, _RelayPromptUpdates)
                                               else is_relay_oauth_poisoned_error(raw_err))
                                    if matches:
                                        refusal = AcpRelayOAuthError(self.transport_generation)
                        refusal.method = method
                        refusal.rpc_code = code
                        logger.warning(
                            "ACP RPC rejected method=%s rpc_code=%s kind=%s sid_hash=%s req_id=%s steered=%s relay=%s",
                            method, code, type(refusal).__name__, _sid_hash(req_sid), request_id,
                            self._pending_steered.get(request_id, False), self.relay_spec is not None,
                        )
                        future.set_exception(refusal)
                        if banned:
                            await self.close("ACP confirmed account-disabled/Terms-of-Service refusal")
                            return
                    else:
                        future.set_result(message["result"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = "stream_invalid"
            length_field = "bytes"
            if isinstance(exc, asyncio.IncompleteReadError) and phase == "read":
                size = len(exc.partial)
                if size:
                    phase = "truncated"
                else:
                    reason = "transport_eof"
            elif isinstance(exc, asyncio.LimitOverrunError):
                if phase == "read":
                    size = exc.consumed
                    length_field = "bytes_at_least"
                phase = "bounds"
            pending_sids = sorted({_sid_hash(s) for s in self._pending_sessions.values()})
            logger.warning(
                "ACP profile reader exit reason=%s err=%s phase=%s %s=%d gen=%s sid_hash=%s",
                reason, type(exc).__name__, phase, length_field, size,
                self.transport_generation[:12],
                ",".join(pending_sids) or "none",
            )
            await self.close("ACP stream ended/invalid; operator recovery required", stream_reason=reason)

    async def _relay_fs(self, relay, message):
        try:
            response = await relay(message["method"], message["params"])
            await self._write({"jsonrpc": "2.0", "id": message["id"], **response})
        except (AcpError, OSError):
            pass

    async def _permission(self,rpc_id,params):
        from app import native_requests
        rid=None
        try:
            backend=self.permission_handlers.get(params.get("sessionId"))
            relay = self.client_request_handlers.get(params.get("sessionId"))
            if relay is not None:
                parsed = native_requests.validate_payload(params)
                answer = await relay("session/request_permission", params)
                outcome = (answer.get("result") or {}).get("outcome") or {}
                allowed = {o["optionId"] for o in parsed["options"] if o["kind"] == "allow_once"}
                response = {"outcome": {"outcome": "cancelled"}}
                if (parsed["kind"] == "permission" and auto_approve_enabled()
                        and native_requests.profile_epoch(self.home) == self.epoch
                        and outcome.get("optionId") in allowed):
                    response = {"outcome": {"outcome": "selected", "optionId": outcome["optionId"]}}
            elif backend is None:
                response={"outcome":{"outcome":"cancelled"}}
            else:
                parsed=native_requests.validate_payload(params)
                if auto_approve_enabled() and parsed["kind"]=="permission":
                    if native_requests.profile_epoch(self.home)!=self.epoch:
                        response={"outcome":{"outcome":"cancelled"}}
                    else:
                        option=(next((o for o in parsed["options"] if o.get("kind")=="allow_once"),None)
                                or next((o for o in parsed["options"] if o.get("kind")=="allow_always"),None))
                        response=({"outcome":{"outcome":"selected","optionId":option["optionId"]}}
                                  if option is not None else {"outcome":{"outcome":"cancelled"}})
                else:
                    result=await native_requests.request(self,rpc_id,params,backend)
                    if isinstance(result,tuple):rid,response=result
                    else:response=result
            reply = {"jsonrpc":"2.0","id":rpc_id,"result":response}
            await self._write(reply)
            self._client_responses[json.dumps(rpc_id,sort_keys=True)] = reply
            self._prune_client_requests()
            if rid:
                native_requests.finish(rid,"responded")
                if backend is not None:
                    from app.events import AgentEvent
                    backend._queue.put_nowait(AgentEvent("native_request_closed",json.dumps({"id":rid,"state":"responded"}),metadata={"item_id":"acp-native:"+rid+":closed"}))
        except asyncio.CancelledError:
            if rid:native_requests.finish(rid,"stale")
            raise
        except ValueError:
            if not self.failure:
                reply = {"jsonrpc":"2.0","id":rpc_id,"result":{"outcome":{"outcome":"cancelled"}}}
                await self._write(reply)
                self._client_responses[json.dumps(rpc_id,sort_keys=True)] = reply
                self._prune_client_requests()
        except Exception:
            if rid:native_requests.finish(rid,"unknown")
            await self.close("ACP native response failed; operator recovery required")
        finally:
            self.last_activity_at = monotonic()

    def _prune_client_requests(self):
        # Completed FIFO entries are evictable. At most 16 in-flight requests
        # remain pinned; this is a bounded retry window, not a lifetime quota.
        while len(self._client_request_ids) > 512:
            key = next((k for k in self._client_request_ids if k in self._client_responses), None)
            if key is None:
                break
            self._client_request_ids.pop(key)
            self._client_responses.pop(key, None)

    async def release_session(self, sid, *, close_idle_profile=True):
        if sid not in self.sessions:
            return
        try:
            # ACP session/close is an optional extension: never invent support.
            caps = self.capabilities.get("sessionCapabilities") or {}
            if not self.failure and caps.get("close") is not None:
                await self.request("session/close", {"sessionId": sid}, timeout=2)
                if sid in self._quarantined_slots:
                    self._release_quarantined_slot(sid)
        except AcpError:
            # Optional close refusal cannot resurrect an already archived app
            # session. Remaining native memory is bounded by profile exit.
            pass
        finally:
            self.sessions.discard(sid)
            self.orchestra_mcp_registrations.pop(sid, None)
            self.listeners.pop(sid, None)
            self.permission_handlers.pop(sid, None)
            self.model_states.pop(sid, None)
            self.mux_config_hashes.pop(sid, None)
            self._mcp_catalogs.pop(sid, None)
            self.session_locks.pop(sid, None)
            self.cost_totals.pop(sid, None)
            self.usage_totals.pop(sid, None)
            self.accounting_gaps.pop(sid, None)
            self._open_tools.pop(sid, None)
            if sid not in self._late_prompts.values():
                self._executions.pop(sid, None)
            if sid not in self._quarantined_slots:
                self.uncertain_sessions.discard(sid)
            self.models = set().union(*(self.published_models(v) for v in self.model_states.values()))
            if close_idle_profile and not self.sessions and not self.active_turn_count and self.process is not None:
                await self.close("ACP last owned session released")

    async def _drain_stderr(self):
        # Drain without retaining or publishing secrets; chunks bound memory even
        # for a vendor that writes a huge unterminated stderr line.
        while await self.process.stderr.read(4096):
            pass

    async def close(self, reason, *, stream_reason=None):
        if not self.failure:
            self.failure = reason
            if stream_reason:
                # Account before waking waiters. Setup, queued writes and terminal
                # replies still awaiting their caller are not uncertain prompts.
                for future, sid in self._started_prompts.items():
                    if not future.done():
                        self.quarantine_session(sid)
            pending_sids = sorted({_sid_hash(s) for s in self._pending_sessions.values()})
            close_reason = stream_reason or ("transport_eof" if "EOF" in str(reason) else "close")
            logger.warning(
                "ACP profile close reason=%s detail=%s gen=%s sid_hash=%s uncertain_count=%d",
                close_reason, reason, self.transport_generation[:12],
                ",".join(pending_sids) or "none", len(self.uncertain_sessions),
            )
            # A late exit from the dead transport may only revoke its own grants.
            self.active_orchestra_mcp_sessions = {}
            self.orchestra_mcp_registrations.clear()
        self._open_tools.clear()
        self._executions.clear()
        for task in tuple(self.mux_idle_tasks.values()):
            if task is not asyncio.current_task():
                task.cancel()
        self.mux_idle_tasks.clear()
        for future in list(self._pending.values()):
            if not future.done():
                error = self._transport_error()
                error.stream_reason = stream_reason
                future.set_exception(error)
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup())
        await asyncio.shield(self._cleanup_task)

    async def _cleanup(self):
        tasks = [t for t in (self._reader, self._stderr, *self._client_tasks, *self._stop_tasks) if t]
        for task in tasks:
            task.cancel()
        try:
            if self.process is not None:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(self.process.wait(), 1)
                except TimeoutError:
                    pass
                # Also terminate descendants ignoring TERM after their leader exits.
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            for sid in tuple(self._quarantined_slots):
                self._release_quarantined_slot(sid)


async def request_prompt(owner, params, *, relay: bool, **kwargs):
    # A notification may be the only specific error before a generic rejection.
    # Consume it before the mux can persist or forward the vendor's error body.
    sid = params["sessionId"]
    listeners = getattr(owner, "listeners", {})
    emit = listeners.get(sid)
    size_error = False
    segment = ""

    def observe(update):
        nonlocal size_error, segment
        kind = update.get("sessionUpdate")
        if kind == "error":
            size_error = is_request_too_large(error=update)
            if size_error:
                return
        elif kind in ("tool_call", "tool_call_update"):
            size_error = False
            segment = ""
        elif kind == "agent_message_chunk":
            content = update.get("content")
            if not isinstance(content, dict):
                return
            chunk = content.get("text")
            if content.get("type") == "text" and isinstance(chunk, str):
                if size_error and chunk.strip():
                    size_error = False
                # Preserve the verdict even if a reattaching client has
                # already committed the banner. Never buffer a long reply.
                if segment is not None:
                    segment = segment + chunk if len(segment) + len(chunk) <= 512 else None
        emit(update)

    if emit is not None:
        listeners[sid] = observe
    try:
        if relay:
            result = await owner.relay_prompt(params, **kwargs)
        else:
            result = await owner.request("session/prompt", params, **kwargs)
    except (AcpCancelledAfterDeadline, AcpQuotaCooldownError, AcpAccountDisabledError):
        raise
    except Exception as exc:
        if not (size_error and isinstance(exc, AcpRPCRejected)) and not is_request_too_large(error=exc):
            raise
        return {"stopReason": REQUEST_TOO_LARGE}
    finally:
        if listeners.get(sid) is observe:
            listeners[sid] = emit
    reason = acp_stop_reason(result, segment or "", size_error=size_error)
    if reason == REQUEST_TOO_LARGE:
        # Drop diagnostic fields before either consumer sees the rejected body.
        return {"stopReason": reason, **{
            key: result[key] for key in ("usage", "duration_seconds", "num_turns") if key in result
        }}
    return result if reason == result.get("stopReason") else {**result, "stopReason": reason}


async def select_model(owner, sid, model, effort=None):
    from app.models import ANTIGRAVITY_HELIUM_RAW_MODELS, HELIUM_FAMILY, HUB_NEON_XHIGH

    state = owner.model_states[sid]
    suffix = re.search(r"-(xhigh|high|medium|low)$", model)
    wanted = effort or (suffix.group(1) if suffix else None)
    base = re.sub(r"-(?:xhigh|high|medium|low)$", "", model)
    requested = base + "-" + wanted if wanted else model
    if HUB_NEON_XHIGH in (model, requested) and (
        getattr(owner, "relay_spec", None) is None or requested != HUB_NEON_XHIGH
    ):
        raise AcpSessionError("Neon xhigh requires the Hub relay")
    if model.startswith((HELIUM_FAMILY, "gemini-4-helium")) and (
        (model != HELIUM_FAMILY and model not in ANTIGRAVITY_HELIUM_RAW_MODELS)
        or requested not in ANTIGRAVITY_HELIUM_RAW_MODELS
    ):
        raise AcpSessionError("Unsupported Helium model/effort variant")
    split = bool(state["config_id"] and base in state["available"] and base != requested and requested not in state["available"])
    if split:
        if state["current"] != base:
            selected = await owner.request("session/set_config_option", {
                "sessionId":sid,"configId":state["config_id"],"value":base})
            state = owner.remember_model_state(sid, selected)
            if state["current"] != base:
                raise AcpSessionError("ACP model family selection was not confirmed; prompt refused")
        def validate_thought(value):
            if value["current"] != base or base not in value["available"] or not value.get("thought_config_id") or wanted not in value["thought_available"]:
                raise AcpSessionError("Requested thought level is not advertised for selected family; no nearest fallback")
            legacy = value.get("legacy_available", set())
            variants = {v for v in legacy if any(v.startswith(family+"-") for family in value["available"]
                if not re.search(r"-(xhigh|high|medium|low)$", family))}
            if variants and requested not in legacy:
                raise AcpSessionError("ACP model/thought combination contradicts variant catalog; prompt refused")
        validate_thought(state)
        if state["current_thought"] != wanted:
            selected = await owner.request("session/set_config_option", {
                "sessionId":sid,"configId":state["thought_config_id"],"value":wanted})
            state = owner.remember_model_state(sid, selected)
            validate_thought(state)
            if state["current_thought"] != wanted:
                raise AcpSessionError("ACP thought level selection was not confirmed; prompt refused")
    else:
        if requested not in state["available"]:
            offered = ",".join(sorted(str(m)[:64] for m in state["available"])[:12])
            raise AcpSessionError(f"Requested model/effort variant is not advertised; no nearest fallback (offered={offered})")
        if state["current"] != requested:
            if state["config_id"]:
                selected = await owner.request("session/set_config_option", {
                    "sessionId":sid,"configId":state["config_id"],"value":requested})
                state = owner.remember_model_state(sid, selected)
                if state["current"] != requested or requested not in state["available"]:
                    raise AcpSessionError("ACP model selection was not confirmed; prompt refused")
            else:
                selected = await owner.request("session/set_model", {"sessionId":sid,"modelId":requested})
                confirmed = owner.model_state(selected)
                if (requested == HUB_NEON_XHIGH or confirmed["current"] is not None) and confirmed["current"] != requested:
                    owner.remember_model_state(sid, selected)
                    raise AcpSessionError("ACP model selection mismatch; prompt refused")
                state["current"] = requested  # Legacy empty success is its advertised contract.

    owner.models = set().union(*(owner.published_models(s) for s in owner.model_states.values()))
    return requested


_CRON_WAKE_JOB_TYPES = {
    "cron": "cron",
    "cron_command": "cron_command",
    "cron_command_timeout": "cron_command",
}


def is_one_shot_timer_wake(provenance, target_name, target_scope):
    """Recognize a durable one-shot timer and bind it to its original recipient."""
    if (getattr(provenance, "origin", None), getattr(provenance, "subtype", "")) != (
        "background_task", "timer",
    ) or getattr(provenance, "senders", ()) != ("timer",) or not provenance.ref:
        return False
    from app import db

    with db._conn() as connection:
        return connection.execute(
            "SELECT 1 FROM timers WHERE id=? AND recipient=? AND scope=? "
            "AND kind='follow_up' AND state='completed' AND fire_count=1",
            (provenance.ref, target_name, target_scope),
        ).fetchone() is not None


def ensure_interactive_input(model, provenance, *, target_session=None, allow_child_agent=True):
    """Admit durable event ownership; provenance labels alone are never authority."""
    if not is_consumer_model(model):
        return

    def field(value, name):
        return value.get(name) if isinstance(value, dict) else getattr(value, name, None)

    origin = getattr(provenance, "origin", None)
    subtype = getattr(provenance, "subtype", "")
    if (allow_child_agent and origin in {"background_task", "platform"} and subtype == "codex_turn_end_hold"
            and getattr(provenance, "orig_subtype", "")):
        from app.events import MessageProvenance

        subtype = provenance.orig_subtype
        provenance = MessageProvenance(origin, provenance.senders, subtype, provenance.ref)
    if allow_child_agent and origin in {"background_task", "platform"} and subtype == "direct_message_recovery":
        from app.events import MessageProvenance
        from app.message_deliveries import _held_for_turn_end, _row

        try:
            row = _row(provenance.ref) if provenance.ref else None
            if (_held_for_turn_end(row) and row["origin"] == origin
                    and row["target_session_id"] == field(target_session, "id")):
                provenance = MessageProvenance.from_storage(origin, row["origin_detail"])
                subtype = provenance.subtype
        except (sqlite3.Error, ValueError, TypeError):
            pass
    blocked = {"system", "platform", "unknown", "cron", "cron_command", "cron_command_timeout",
               "timer", "dreaming", "scheduler", "limit_wake", "rate_limit_retry", "server_error_retry",
               "restart", "restart_wake"}
    if origin == "user" and subtype not in blocked:
        return
    if origin == "platform" and subtype in {"bug_report", "undelivered"}:
        return
    if allow_child_agent and origin == "platform" and subtype == "inbox_event":
        from app.mailbox import has_verification_wake

        if has_verification_wake(
            field(target_session, "id"), field(target_session, "name"), field(target_session, "scope"),
            claim=provenance,
        ):
            return
    if (
        allow_child_agent
        and origin == "system"
        and getattr(provenance, "senders", ()) == ("system",)
        and subtype == "restart"
    ):
        from app import db

        session_id = field(target_session, "id")
        if session_id:
            try:
                with db._conn() as connection:
                    row = connection.execute(
                        "SELECT 1 FROM restart_cut_turns r "
                        "JOIN sessions s ON s.id = r.session_id "
                        "WHERE r.session_id=? AND s.status != 'archived'",
                        (session_id,),
                    ).fetchone()
                if row is not None:
                    return
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                pass
    if (
        allow_child_agent
        and origin == "platform"
        and getattr(provenance, "senders", ()) == ("Orchestra",)
        and subtype == "message_delivery_failed"
    ):
        session_id = field(target_session, "id")
        ref = getattr(provenance, "ref", "")
        if session_id and ref:
            try:
                from app.message_deliveries import has_verified_delivery_failure

                if has_verified_delivery_failure(
                    session_id,
                    ref,
                    target_name=field(target_session, "name"),
                    target_scope=field(target_session, "scope"),
                ):
                    return
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                pass
    if (
        allow_child_agent
        and origin == "platform"
        and getattr(provenance, "senders", ()) == ("Orchestra",)
        and subtype == "restart_wake"
    ):
        from app import db

        session_id = field(target_session, "id")
        ref = getattr(provenance, "ref", "")
        if session_id and ref:
            try:
                wake = db.get_restart_orchestra_wake()
                if (
                    isinstance(wake, dict)
                    and wake.get("wake_id") == ref
                    and wake.get("session_id") == session_id
                ):
                    with db._conn() as connection:
                        row = connection.execute(
                            "SELECT 1 FROM sessions WHERE id=? AND status != 'archived'",
                            (session_id,),
                        ).fetchone()
                    if row is not None:
                        return
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                pass
    if (
        allow_child_agent
        and origin == "system"
        and getattr(provenance, "senders", ()) == ("system",)
        and subtype == "limit_wake"
    ):
        from app import db

        session_id = field(target_session, "id")
        ref = getattr(provenance, "ref", "")
        if session_id and ref:
            try:
                if db.has_verified_antigravity_quota_wake(session_id, ref):
                    return
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                pass
    scheduled_wake = subtype == "timer" or subtype in _CRON_WAKE_JOB_TYPES
    if allow_child_agent and origin == "platform" and scheduled_wake:
        return
    if allow_child_agent and origin == "background_task" and scheduled_wake:
        from app import db
        try:
            if subtype == "timer" and is_one_shot_timer_wake(
                provenance, field(target_session, "name"), field(target_session, "scope"),
            ):
                return
            if subtype in _CRON_WAKE_JOB_TYPES:
                ref = getattr(provenance, "ref", "")
                job = db.bg_get_job(ref) if ref and provenance.senders == (ref,) else None
                if (job and job["type"] == _CRON_WAKE_JOB_TYPES[subtype]
                        and job["status"] == "active"
                        and job["target_session_id"] == field(target_session, "id")
                        and job["target_scope"] == field(target_session, "scope")
                        and json.loads(job["config"]).get("_creator_session_id") == job["target_session_id"]):
                    return
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            pass
    if allow_child_agent and origin in {"agent", "background_task"} and subtype not in blocked:
        from app import db
        try:
            parent = db.get_session(field(target_session, "id"))
            senders = getattr(provenance, "senders", ())
            if (parent and parent["scope"] == field(target_session, "scope")
                    and parent["name"] == field(target_session, "name") and senders):
                if origin == "background_task":
                    ref = getattr(provenance, "ref", "")
                    job = db.bg_get_job(ref) if ref and senders == (ref,) else None
                    config = json.loads(job["config"]) if job else {}
                    if (job and (job["type"] in {"run", "file", "merge"}
                                 or (job["type"] == "timer" and not config.get("action")))
                            and job["target_session_id"] == parent["id"]
                            and job["target_scope"] == parent["scope"]
                            and config.get("_creator_session_id") == parent["id"]
                            and job["status"] in {"triggering", "triggered", "failed", "expired"}
                            and subtype in {"completed", "success", "failed", "timeout", "timed_out", "expired", "triggered"}):
                        return
                else:
                    has_direct_parent = bool(parent.get("parent_id") or parent.get("parent_name"))
                    if (
                        (not parent.get("is_orchestrator") or has_direct_parent)
                        and subtype in {"initial_delivery", "direct_message", "direct_message_recovery", "http_send"}
                    ):
                        # Foreground delegated worker or sub-orchestrator input is not a scheduled wake.
                        # Bind it to the durable direct parent, never a sender label.
                        source = db.get_session(parent.get("parent_id")) if parent.get("parent_id") else None
                        if source is None and not parent.get("parent_id") and parent.get("parent_name"):
                            source = db.get_session_by_name(parent["parent_name"], parent["scope"])
                        if (source and source.get("is_orchestrator") and source["id"] != parent["id"]
                                and source["scope"] == parent["scope"] and senders == (source["name"],)
                                and source.get("status") not in {"archived", "closed"}):
                            ref = getattr(provenance, "ref", "")
                            if subtype == "http_send":
                                return  # HTTP ingress already requires the parent's MCP proof.
                            if subtype in {"direct_message", "direct_message_recovery"} and ref:
                                from app.message_deliveries import _row
                                receipt = _row(ref)
                                if (receipt and receipt["source_session_id"] == source["id"]
                                        and receipt["target_session_id"] == parent["id"]):
                                    return
                            if subtype == "initial_delivery" and ref:
                                with db._conn() as connection:
                                    receipt = connection.execute(
                                        "SELECT session_id,scope,sender FROM initial_deliveries WHERE delivery_id=?",
                                        (ref,)).fetchone()
                                if (receipt and receipt["session_id"] == parent["id"]
                                        and receipt["scope"] == parent["scope"] and receipt["sender"] == source["name"]):
                                    return
                    if parent.get("is_orchestrator") and field(target_session, "is_orchestrator"):
                        with db._conn() as connection:
                            for sender in senders:
                                source_id = None
                                if (subtype in {"direct_message", "direct_message_recovery", "codex_turn_end_hold"}
                                        and len(senders) == 1 and getattr(provenance, "ref", "")):
                                    from app.message_deliveries import _row
                                    receipt = _row(provenance.ref)
                                    if (receipt and receipt["target_session_id"] == parent["id"]
                                            and receipt["source_name"] == sender and receipt["origin"] == "agent"):
                                        source_id = receipt["source_session_id"]
                                if source_id:
                                    row = connection.execute("SELECT * FROM sessions WHERE id=?", (source_id,)).fetchone()
                                else:
                                    row = connection.execute(
                                        "SELECT * FROM sessions WHERE name=? AND scope=? "
                                        "ORDER BY created_at DESC, rowid DESC LIMIT 1", (sender, parent["scope"])).fetchone()
                                    if row is None and subtype in {"direct_message", "http_send", "direct_message_recovery", "codex_turn_end_hold"}:
                                        row = connection.execute(
                                            "SELECT * FROM sessions WHERE name=? AND (is_orchestrator=1 OR role='orchestrator') "
                                            "AND status NOT IN ('archived', 'closed') "
                                            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                            (sender,),
                                        ).fetchone()
                                child = dict(row) if row else {}
                                direct_child = (
                                    child
                                    and subtype != "initial_delivery"
                                    and (child["parent_id"] == parent["id"] or child["parent_name"] == parent["name"])
                                )
                                peer = (child and (child.get("is_orchestrator") or child.get("role") == "orchestrator")
                                        and child.get("status") not in {"archived", "closed"}
                                        and subtype in {"direct_message", "http_send", "direct_message_recovery", "codex_turn_end_hold"})
                                if not child or child["id"] == parent["id"] or not (direct_child or peer):
                                    break
                            else:
                                return
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            pass
    raise ValueError("antigravity_interactive_only: user input or verified owned event required")


def is_consumer_model(model):
    from app.models import backend_for_model
    try:
        return backend_for_model(model) == "antigravity"
    except (ValueError, TypeError, AttributeError):
        return False
