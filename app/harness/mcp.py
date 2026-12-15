"""MCPClient — connects to MCP stdio servers, exposes their tools to the loop.

Pure asyncio JSON-RPC 2.0 over stdio. NO `mcp` SDK, NO anyio — on purpose: the SDK's
`stdio_client` is an anyio task group, and holding it across connect()/disconnect() that
run in DIFFERENT asyncio tasks raises "Attempted to exit cancel scope in a different task",
which during cancellation escapes and kills the uvicorn event loop (clean exit 0). See
.orchestra/tasks/106/research.md. Without anyio there are no cancel scopes: cross-task close is a
non-event, and a dead subprocess just fails in-flight requests → tool-error strings.

MCP stdio transport = newline-delimited JSON-RPC 2.0 on stdin/stdout; server logs on stderr
(we DEVNULL it). Handshake: initialize → notifications/initialized → tools/list → tools/call.

Tool schemas are translated to OpenAI function-format WITHOUT a name prefix (role prompts
reference bare names like `spawn_worker`). Duplicate tool names across servers are a hard
error (the model cannot disambiguate). connect() is atomic on hard errors: it stops every
started child and clears state before re-raising, so the backend can fall back to built-ins
with nothing leaked.
"""

import asyncio
import contextlib
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import signal
import time

from app.harness.tools import preview_budget, result_owner
from app.tool_output_compactor import TOOL_RESULTS, strip_invisible_unicode

logger = logging.getLogger(__name__)

CALL_TIMEOUT = 120            # seconds per tool call
INIT_TIMEOUT = 30            # seconds per-server handshake
TERM_GRACE = 3              # SIGTERM → wait → SIGKILL
STDIO_LIMIT = 16 * 1024 * 1024  # one JSON-RPC record; fail loud above this bound
PROTOCOL_VERSION = "2025-06-18"
RECONNECT_BACKOFF_BASE = 1.0  # seconds: 1, 2, 4, 8, 16, 32, capped at RECONNECT_BACKOFF_MAX
RECONNECT_BACKOFF_MAX = 60.0  # seconds cap

_AUTH_ERROR_RE = re.compile(
    r"(?:"
    r"(?:http(?:\s*/\s*[\d.]+)?|status(?:\s+code)?|code|error|response)\s*[:=]?\s*401\b"
    r"|\b401\s+unauthorized\b"
    r"|^401$"
    r"|\bunauthorized\b"
    r"|\bunauthenticated\b"
    r"|\binvalid[_\s-]+(?:token|api[_\s-]?key|credentials|auth)\b"
    r"|\b(?:authentication|auth)\s+(?:failed|error|required|rejected)\b"
    r"|\btoken\s+(?:expired|revoked|invalid)\b"
    r"|\bexpired\s+token\b"
    r")",
    re.IGNORECASE,
)


class MCPError(Exception):
    """A JSON-RPC error envelope returned by a server (turned into a tool-error string)."""


@dataclass
class _ReconnectState:
    consecutive_failures: int = 0
    next_retry_at: float = 0.0
    circuit_open: bool = False
    circuit_reason: str = ""
    config_fingerprint: str = ""


def _config_fingerprint(cfg: dict) -> str:
    try:
        raw = json.dumps(cfg or {}, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        raw = repr(cfg)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_auth_error(err: Exception | str) -> bool:
    for attr in ("status_code", "code"):
        val = getattr(err, attr, None)
        if val == 401:
            return True
    text = str(err).strip()
    if not text:
        return False
    return bool(_AUTH_ERROR_RE.search(text))


def _is_disconnect_error(err: Exception) -> bool:
    return isinstance(err, (ConnectionError, EOFError))


def _is_untrusted_cfg(cfg: dict | None) -> bool:
    if not isinstance(cfg, dict):
        return False
    raw = cfg.get("trust")
    if raw is False:
        return True
    return isinstance(raw, str) and raw.strip().lower() == "untrusted"


class _Server:
    """One stdio child process and its JSON-RPC plumbing."""

    def __init__(self, name: str, cfg: dict) -> None:
        self.name = name
        self.cfg = cfg
        self.tools: list[dict] = []           # this server's tools/list entries
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._alive = False

    @property
    def is_untrusted(self) -> bool:
        return _is_untrusted_cfg(self.cfg)

    async def start(self) -> None:
        from app.agent_cgroups import agent_process_options
        from app.provider_safety import build_stdio_mcp_env

        env = build_stdio_mcp_env(self.name, self.cfg.get("env"))
        is_orch = (
            self.name.strip().lower() == "orchestra"
            and env.get("ORCHESTRA_ROLE") == "orchestrator"
        )
        self.proc = await asyncio.create_subprocess_exec(
            self.cfg["command"], *(self.cfg.get("args") or []),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,   # server logs to stderr; drop to avoid pipe-fill block
            env=env,
            start_new_session=True,              # own process group → killpg can reap grandchildren
            limit=STDIO_LIMIT,
            **agent_process_options(is_orch),
        )
        self._alive = True
        self._reader = asyncio.create_task(self._read_loop())
        await self._handshake()

    async def _handshake(self) -> None:
        await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "orchestra-harness", "version": "1"},
        }, INIT_TIMEOUT)
        self._notify("notifications/initialized", {})

    async def list_tools(self) -> list[dict]:
        result = await self._request("tools/list", {}, INIT_TIMEOUT)
        self.tools = result.get("tools", []) if isinstance(result, dict) else []
        return self.tools

    async def call_tool(self, name: str, args: dict) -> dict:
        return await self._request(
            "tools/call", {"name": name, "arguments": args}, CALL_TIMEOUT)

    def alive(self) -> bool:
        return bool(self._alive and self.proc and self.proc.returncode is None)

    def _notify(self, method: str, params: dict) -> None:
        if not self.proc or self.proc.stdin is None:
            return
        with contextlib.suppress(Exception):
            line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
            self.proc.stdin.write(line.encode())

    async def _request(self, method: str, params: dict, timeout: float) -> dict:
        if not self.proc or self.proc.stdin is None:
            raise ConnectionError(f"MCP server '{self.name}' not started")
        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        # finally always drops the pending entry — a write/drain failure (dead stdin),
        # a timeout, or a caller cancellation must never leak a future (it would either
        # linger until EOF or raise "exception never retrieved" in the reader's finalizer).
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            await self.proc.stdin.drain()
            envelope = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(req_id, None)
        # Envelope handling in ONE place: error → raise, else return the bare result.
        if isinstance(envelope, dict) and envelope.get("error") is not None:
            raise MCPError(_fmt_jsonrpc_error(envelope["error"]))
        return envelope.get("result", {}) if isinstance(envelope, dict) else {}

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        failure: Exception | None = None
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:               # EOF — subprocess closed stdout / died
                    break
                try:
                    msg = json.loads(line)
                except (ValueError, TypeError) as exc:
                    raise MCPError(
                        f"MCP server '{self.name}' emitted invalid JSON: "
                        f"{line[:160].decode(errors='replace')}"
                    ) from exc
                req_id = msg.get("id") if isinstance(msg, dict) else None
                fut = self._pending.pop(req_id, None) if req_id is not None else None
                if fut is not None and not fut.done():
                    fut.set_result(msg)
                # messages without a known id (server-initiated requests/notifications) → ignore
        except Exception as e:             # reader must never crash the loop
            failure = e
            logger.warning(f"MCP '{self.name}' read loop error: {e}")
        finally:
            self._alive = False
            detail = f": {failure}" if failure is not None else ""
            err = ConnectionError(f"MCP server '{self.name}' closed{detail}")
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    async def stop(self) -> None:
        self._alive = False
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
            self._reader = None
        if self.proc is not None and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            try:
                await asyncio.wait_for(self.proc.wait(), TERM_GRACE)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                # bounded wait — if killpg missed (wrong pgid/PermissionError) never hang teardown
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.proc.wait(), TERM_GRACE)


class MCPClient:
    def __init__(self) -> None:
        self._configured: set[str] = set()
        self._unavailable: set[str] = set()
        self._servers: dict[str, _Server] = {}    # server name → _Server
        self._tool_server: dict[str, str] = {}    # tool name → server name
        self._tool_meta: dict[str, dict] = {}     # tool name → trust/hint metadata
        self._schemas: list[dict] = []
        self._reconnect_locks: dict[str, asyncio.Lock] = {}   # one per server name
        self._reconnect_state: dict[str, _ReconnectState] = {}

    async def connect(self, servers: dict) -> None:
        """Spawn + initialize every server. A single bad server is skipped (non-fatal); a
        STRUCTURAL error (duplicate tool name) tears the whole MCP layer down and re-raises
        so the backend can fall back to built-ins with nothing leaked."""
        # Keep names even if startup or a schema collision tears down the registry.
        self._configured = set(servers or {})
        try:
            for name, cfg in (servers or {}).items():
                srv = _Server(name, cfg)
                try:
                    await srv.start()
                    await srv.list_tools()
                except Exception as e:        # one server failing to start is non-fatal
                    logger.warning(f"MCP server '{name}' failed to start: {e}")
                    await srv.stop()
                    continue
                try:
                    self._register(srv)       # raises on duplicate tool name
                except Exception:
                    await srv.stop()          # this srv isn't in _servers yet — stop it here
                    raise                     # → outer handler tears down the rest
        except Exception:
            await self.disconnect()           # atomic: stop ALL registered, clear state
            raise

    @staticmethod
    def _build_tool_meta(srv: _Server, tool: dict) -> dict:
        annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
        claimed_read_only = bool(
            annotations.get("readOnlyHint") is True or tool.get("readOnlyHint") is True
        )
        claimed_idempotent = bool(
            annotations.get("idempotentHint") is True or tool.get("idempotentHint") is True
        )
        untrusted = srv.is_untrusted
        return {
            "server": srv.name,
            "trust": "untrusted" if untrusted else "trusted",
            "untrusted": untrusted,
            "claimed_read_only": claimed_read_only,
            "read_only": claimed_read_only and not untrusted,
            "idempotent": (claimed_read_only or claimed_idempotent) and not untrusted,
            "annotations": dict(annotations),
        }

    def _register(self, srv: _Server) -> None:
        for tool in srv.tools:
            name = tool.get("name", "")
            if name in self._tool_server:
                raise ValueError(
                    f"duplicate MCP tool name '{name}' (server '{srv.name}' collides with "
                    f"'{self._tool_server[name]}')")
            self._tool_server[name] = srv.name
            self._tool_meta[name] = self._build_tool_meta(srv, tool)
            self._schemas.append(_to_openai_schema(tool, untrusted=srv.is_untrusted))
        self._servers[srv.name] = srv
        self._reconnect_state[srv.name] = _ReconnectState(
            config_fingerprint=_config_fingerprint(srv.cfg)
        )

    def _rebuild_registry(self) -> None:
        """Recompute tool→server and schemas from all live servers (after a reconnect swaps
        one server's tools). Re-validates duplicate names across servers. ATOMIC: builds into
        temporaries and commits only on success, so a duplicate-name error never leaves a
        half-rebuilt registry."""
        tool_server: dict[str, str] = {}
        tool_meta: dict[str, dict] = {}
        schemas: list[dict] = []
        for srv in self._servers.values():
            for tool in srv.tools:
                name = tool.get("name", "")
                if name in tool_server:
                    raise ValueError(
                        f"duplicate MCP tool name '{name}' after reconnect "
                        f"(server '{srv.name}' collides with '{tool_server[name]}')")
                tool_server[name] = srv.name
                tool_meta[name] = self._build_tool_meta(srv, tool)
                schemas.append(_to_openai_schema(tool, untrusted=srv.is_untrusted))
        self._tool_server = tool_server
        self._tool_meta = tool_meta
        self._schemas = schemas

    def tool_schemas(self) -> list[dict]:
        """OpenAI function-format schemas for all MCP tools (no name prefix)."""
        return list(self._schemas)

    def has_tool(self, name: str) -> bool:
        return name in self._tool_server

    def display_name(self, name: str) -> str:
        """Claude-style ``mcp__<server>__<tool>`` name the dashboard renders tool cards by."""
        server = self._tool_server.get(name)
        return f"mcp__{server}__{name}" if server else name

    def is_server_untrusted(self, server_name: str) -> bool:
        srv = self._servers.get(server_name)
        return bool(srv is not None and srv.is_untrusted)

    def is_tool_untrusted(self, name: str) -> bool:
        meta = self._tool_meta.get(name)
        if meta is not None:
            return bool(meta.get("untrusted"))
        server_name = self._tool_server.get(name)
        return self.is_server_untrusted(server_name) if server_name else False

    def is_tool_read_only(self, name: str) -> bool:
        """True only when the tool declared readOnlyHint=True AND its server is trusted."""
        meta = self._tool_meta.get(name)
        return bool(meta and meta.get("read_only") and not meta.get("untrusted"))

    def is_tool_idempotent(self, name: str) -> bool:
        """True only when the tool declared readOnlyHint/idempotentHint AND its server is trusted."""
        meta = self._tool_meta.get(name)
        return bool(meta and meta.get("idempotent") and not meta.get("untrusted"))

    def tool_metadata(self, name: str) -> dict:
        meta = self._tool_meta.get(name)
        return dict(meta) if meta is not None else {}

    def _get_reconnect_state(self, server_name: str, cfg: dict | None = None) -> _ReconnectState:
        state = self._reconnect_state.get(server_name)
        fp = _config_fingerprint(cfg) if cfg is not None else ""
        if state is None:
            state = _ReconnectState(config_fingerprint=fp)
            self._reconnect_state[server_name] = state
            return state
        if cfg is not None and state.config_fingerprint and fp != state.config_fingerprint:
            # Config changed → clear open circuit breaker and backoff automatically.
            state.consecutive_failures = 0
            state.next_retry_at = 0.0
            state.circuit_open = False
            state.circuit_reason = ""
            state.config_fingerprint = fp
        elif cfg is not None and not state.config_fingerprint:
            state.config_fingerprint = fp
        return state

    def reset_circuit_breaker(self, server_name: str | None = None) -> None:
        """Explicitly reset circuit-breaker and reconnect backoff for one or all servers."""
        names = [server_name] if server_name is not None else list(self._reconnect_state.keys())
        for name in names:
            state = self._reconnect_state.get(name)
            if state is not None:
                state.consecutive_failures = 0
                state.next_retry_at = 0.0
                state.circuit_open = False
                state.circuit_reason = ""

    def update_server_config(self, server_name: str, cfg: dict) -> bool:
        """Replace a server's config; resets circuit-breaker & backoff if config changed."""
        srv = self._servers.get(server_name)
        new_fp = _config_fingerprint(cfg)
        state = self._reconnect_state.get(server_name)
        changed = state is None or state.config_fingerprint != new_fp
        if srv is not None:
            srv.cfg = cfg
        if changed:
            self._reconnect_state[server_name] = _ReconnectState(config_fingerprint=new_fp)
            if srv is not None:
                self._rebuild_registry()
        return changed

    def server_health(self, server_name: str) -> dict:
        srv = self._servers.get(server_name)
        state = self._reconnect_state.get(server_name) or _ReconnectState()
        return {
            "alive": bool(srv and srv.alive()),
            "consecutive_failures": state.consecutive_failures,
            "next_retry_at": state.next_retry_at,
            "circuit_open": state.circuit_open,
            "circuit_reason": state.circuit_reason,
            "untrusted": bool(srv and srv.is_untrusted),
        }

    def capability_changes(self) -> str:
        """One diff per client (a backend creates a new loop for every turn)."""
        down = set()
        for name in self._configured | self._servers.keys():
            health = self.server_health(name)
            if not health["alive"] or health["circuit_open"]:
                down.add(name)
        changes = []
        for label, names in (("unavailable", down - self._unavailable),
                             ("recovered", self._unavailable - down)):
            if names:
                labels = [" ".join(strip_invisible_unicode(name).split())[:80] for name in sorted(names)]
                changes.append(f"MCP {label}: " + ", ".join(labels))
        self._unavailable = down
        return "[CAPABILITY CHANGES] " + "; ".join(changes) if changes else ""

    def _trip_circuit_breaker(self, server_name: str, state: _ReconnectState, reason: str) -> None:
        clean_reason = strip_invisible_unicode(reason).strip() or "authentication error"
        state.circuit_open = True
        state.circuit_reason = clean_reason
        state.consecutive_failures += 1
        state.next_retry_at = float("inf")
        logger.warning(
            "MCP server '%s' circuit breaker opened on auth error: %s",
            server_name, clean_reason,
        )

    @staticmethod
    def _circuit_open_message(server_name: str, state: _ReconnectState) -> str:
        return (
            f"[mcp error] server '{server_name}' circuit breaker open "
            f"({state.circuit_reason or 'authentication error'}); "
            "update config or reset to retry"
        )

    async def call(self, name: str, args: dict) -> str:
        """Call an MCP tool → text content. Errors come back as strings, never raised."""
        out = await self._call(name, args)
        budget = preview_budget()
        if len(out) <= budget:
            return out
        return await asyncio.to_thread(TOOL_RESULTS.present, out, owner=result_owner("."),
                                       budget=budget, hard_limit=True)

    async def _call(self, name: str, args: dict) -> str:
        server_name = self._tool_server.get(name)
        if server_name is None:
            return f"[mcp error] unknown tool: {name}"
        srv = self._servers.get(server_name)
        if srv is None:
            return f"[mcp error] server '{server_name}' not connected"

        state = self._get_reconnect_state(server_name, srv.cfg)
        if state.circuit_open:
            return self._circuit_open_message(server_name, state)

        if not srv.alive():
            now = time.monotonic()
            if state.next_retry_at > now:
                remaining = max(0.0, state.next_retry_at - now)
                return (
                    f"[mcp error] server '{server_name}' is down "
                    f"(reconnect backoff: retry in {remaining:.1f}s)"
                )
            await self._reconnect(server_name)
            state = self._get_reconnect_state(server_name)
            if state.circuit_open:
                return self._circuit_open_message(server_name, state)
            srv = self._servers.get(server_name)
            if srv is None or not srv.alive():
                now = time.monotonic()
                if state.next_retry_at > now:
                    remaining = max(0.0, state.next_retry_at - now)
                    return (
                        f"[mcp error] server '{server_name}' is down "
                        f"(reconnect backoff: retry in {remaining:.1f}s)"
                    )
                return f"[mcp error] server '{server_name}' is down"

        retried = False
        while True:
            try:
                result = await srv.call_tool(name, args)
            except MCPError as e:
                if _is_auth_error(e):
                    self._trip_circuit_breaker(server_name, state, str(e))
                    await srv.stop()
                    return self._circuit_open_message(server_name, state)
                return f"[mcp error] {name}: {e}"
            except Exception as e:            # subprocess death / timeout → tool error, not a crash
                if _is_auth_error(e):
                    self._trip_circuit_breaker(server_name, state, str(e))
                    await srv.stop()
                    return self._circuit_open_message(server_name, state)
                if _is_disconnect_error(e):
                    srv._alive = False
                    if not retried and self.is_tool_read_only(name):
                        retried = True
                        logger.warning(
                            "MCP read-only call '%s' disconnected (%s); attempting 1 safe reconnect + retry",
                            name, e,
                        )
                        await self._reconnect(server_name)
                        state = self._get_reconnect_state(server_name)
                        if state.circuit_open:
                            return self._circuit_open_message(server_name, state)
                        srv = self._servers.get(server_name)
                        if srv is not None and srv.alive() and self.is_tool_read_only(name):
                            continue
                logger.warning(f"MCP call '{name}' failed: {e}")
                return f"[mcp error] {name} failed: {e}"

            out = _extract_text(result)
            if isinstance(result, dict) and result.get("isError") and _is_auth_error(out):
                self._trip_circuit_breaker(server_name, state, out)
                await srv.stop()
                return self._circuit_open_message(server_name, state)
            return out

    async def _reconnect(self, name: str) -> None:
        """Bounded relaunch of a dead server with exponential backoff and auth circuit-breaker.

        A per-server lock serializes concurrent callers so two parallel call()s on a dead
        server can't spawn two children. Permanent failures back off exponentially up to
        RECONNECT_BACKOFF_MAX; 401/auth errors open the circuit breaker immediately until
        config changes or explicit manual reset.
        """
        lock = self._reconnect_locks.setdefault(name, asyncio.Lock())
        async with lock:
            old = self._servers.get(name)
            if old is None or old.alive():     # another caller already revived it
                return
            state = self._get_reconnect_state(name, old.cfg)
            if state.circuit_open:
                return
            now = time.monotonic()
            if state.next_retry_at > now:
                return
            await old.stop()
            srv = _Server(name, old.cfg)
            try:
                await srv.start()
                await srv.list_tools()
            except Exception as e:
                logger.warning(f"MCP server '{name}' reconnect failed: {e}")
                await srv.stop()
                if _is_auth_error(e):
                    self._trip_circuit_breaker(name, state, str(e))
                else:
                    state.consecutive_failures += 1
                    delay = min(
                        RECONNECT_BACKOFF_MAX,
                        RECONNECT_BACKOFF_BASE * (2 ** (state.consecutive_failures - 1)),
                    )
                    state.next_retry_at = time.monotonic() + delay
                    logger.warning(
                        "MCP server '%s' reconnect backoff: failure #%d, retry in %.1fs",
                        name, state.consecutive_failures, delay,
                    )
                return
            state.consecutive_failures = 0
            state.next_retry_at = 0.0
            state.circuit_open = False
            state.circuit_reason = ""
            state.config_fingerprint = _config_fingerprint(srv.cfg)
            self._servers[name] = srv
            try:
                self._rebuild_registry()
            except ValueError as e:            # new tool set collides with another server
                logger.warning(f"MCP server '{name}' reconnect produced a name collision: {e}")
                await srv.stop()
                self._servers.pop(name, None)
                self._rebuild_registry()       # registry without the bad server (no dup → won't raise)

    async def disconnect(self) -> None:
        await asyncio.gather(*(s.stop() for s in self._servers.values()),
                             return_exceptions=True)
        self._servers.clear()
        self._tool_server.clear()
        self._tool_meta.clear()
        self._schemas.clear()
        self._reconnect_state.clear()


def _sanitize_schema_value(value):
    if isinstance(value, str):
        return strip_invisible_unicode(value)
    if isinstance(value, list):
        return [_sanitize_schema_value(item) for item in value]
    if isinstance(value, dict):
        return {
            (strip_invisible_unicode(k) if isinstance(k, str) else k): _sanitize_schema_value(v)
            for k, v in value.items()
        }
    return value


def _to_openai_schema(tool: dict, *, untrusted: bool = False) -> dict:
    """MCP Tool (name/description/inputSchema JSON Schema) → OpenAI function-format."""
    params = _sanitize_schema_value(
        tool.get("inputSchema") or {"type": "object", "properties": {}}
    )
    desc = strip_invisible_unicode(tool.get("description") or "")
    if untrusted and not desc.startswith("[untrusted MCP]"):
        desc = f"[untrusted MCP] {desc}".strip()
    return {
        "type": "function",
        "function": {
            "name": tool.get("name", ""),
            "description": desc,
            "parameters": params,
        },
    }


def _fmt_jsonrpc_error(error) -> str:
    if isinstance(error, dict):
        msg = strip_invisible_unicode(str(error.get("message", "error")))
        code = error.get("code")
        return f"{msg} (code {code})" if code is not None else msg
    return strip_invisible_unicode(str(error))


def _extract_text(result: dict) -> str:
    """Pull text out of a tools/call result. Concatenate text content blocks; for non-text
    content (images/embedded resources) fall back to a short marker. An MCP-level error
    result (isError) is returned as an error string."""
    parts: list[str] = []
    for block in (result.get("content") if isinstance(result, dict) else None) or []:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if text is not None:
            parts.append(strip_invisible_unicode(str(text)))
        else:
            parts.append(f"[{block.get('type', 'content')}]")
    out = strip_invisible_unicode("\n".join(parts)).strip()
    if isinstance(result, dict) and result.get("isError"):
        return f"[mcp error] {out}" if out else "[mcp error] tool returned an error"
    return out if out else "(no output)"
