"""Local ACP session broker for Kesha (v1) and Orchestra (v2)."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import json
import logging
import select
import time
import os
import re
import signal
import socket
import sqlite3
import stat
import subprocess
import struct
import sys
import uuid
from contextlib import closing, nullcontext
from pathlib import Path

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.acp_mux_client import MAX_FRAME, MAX_TEXT_BLOCK, SOCKET_NAME, external_acp_mux_enabled
from app.backend_antigravity import _cumulative_value
from app.antigravity_acp import (
    AcpCancelledAfterDeadline, AcpError, AcpRPCRejected, AcpSessionError, cached_profile, get_profile,
    _timeout_seconds, mcp_config_hash, select_model,
)
from app.native_requests import (
    acp_legacy_proof_available, acp_mcp_credential, bind_session, orchestra_mcp_name, profile_epoch,
)
from app.provider_safety import record_provider_activity, verify_provider_egress

logger = logging.getLogger(__name__)
V2_FEATURES = ("prepare", "steer", "setModel", "mcpGrant", "permissions", "quota", "status")
_INSTANCE_ID = uuid.uuid4().hex
_FRAME_ERRORS = (OSError, KeyError, RuntimeError, ValueError, TypeError, sqlite3.Error)
MAX_PROMPT_BYTES = 20 * 1024 * 1024
CLEAN_EXEC = Path("/usr/local/bin/agy-clean-exec")
CLEAN_SHELL = Path.home() / ".local/bin/agy-clean-shell"
SPAWNER = Path("/run/orchestra-agy/spawner.sock")
TOOL_EXEC = Path("/run/orchestra-agy/tool-exec.sock")
KILLSWITCH = Path("/run/orchestra-oauth-killswitch.ready")
MODEL = re.compile(
    r"(?:gemini-4-(?:neon|hydrogen|carbon|argon)-(?:low|medium|high)"
    r"|gemini-3\.8-flash-(?:low|medium|high)"
    r"|gemini-pro-orchestrator(?:-neon|-g1-pro|-argon)?"
    r"|claude-(?:sonnet|opus)-5-5-(?:low|medium|high)"
    r"|gpt-oss-120b-medium)"
)


class AcpMuxQuotaStop(AcpSessionError):
    def __init__(self, window: str):
        super().__init__("ACP quota hard stop")
        self.window = window


def _trusted_peer(writer, home):
    try:
        sock = writer.get_extra_info("socket")
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, _ = struct.unpack("3i", credentials)
        if uid != os.getuid() or pid <= 0:
            return None
        from app.backend_antigravity import canonical_profile
        if (os.environ.get("PYTEST_CURRENT_TEST") and home.is_relative_to(Path("/tmp"))
                and home.resolve() != canonical_profile()):
            return "kesha"
        fd = os.pidfd_open(pid)
        try:
            monitor = select.poll()
            monitor.register(fd, select.POLLIN)
            cgroup = Path(f"/proc/{pid}/cgroup")
            groups = cgroup.read_text().splitlines()
            if monitor.poll(0):
                return None
            if any(line.split(":", 2)[-1] == "/system.slice/kesha-bot-vps.service" for line in groups):
                return "kesha"
            orchestra_cgroups = (
                "0::/system.slice/orchestra.service",
                "0::/system.slice/orchestra.service/orchestra-api",
            )
            if not any(line in orchestra_cgroups for line in groups):
                return None
            main_pid = subprocess.check_output(
                ["/usr/bin/systemctl", "show", "--property=MainPID", "--value", "orchestra.service"],
                stderr=subprocess.DEVNULL, timeout=1,
            )
            if (main_pid.strip() == str(pid).encode()
                    and any(line in orchestra_cgroups for line in cgroup.read_text().splitlines())
                    and not monitor.poll(0)):
                return "orchestra"
        finally:
            os.close(fd)
    except (OSError, ValueError, AttributeError, struct.error, subprocess.SubprocessError):
        pass
    return None


def _directory(home):
    info = home.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise AcpError("ACP mux requires the private OAuth directory")


def _native_boundary():
    if (not KILLSWITCH.is_file() or not SPAWNER.is_socket() or not TOOL_EXEC.is_socket()
            or not all(os.access(path, os.X_OK) for path in (CLEAN_EXEC, CLEAN_SHELL))):
        raise AcpError("ACP kernel egress/tool boundary is unavailable")


async def _egress():
    _native_boundary()
    env = {**os.environ, "ALLOW_DATACENTER_OAUTH_EGRESS": "0", "AGY_ALLOW_WHEN_DISABLED": "0"}
    await verify_provider_egress("antigravity", env=env, enforce_in_tests=True)


def _mcp_servers(configs):
    if not isinstance(configs, list) or len(configs) > 32:
        raise AcpSessionError("Invalid ACP MCP server list")
    servers = []
    for config in configs:
        name, command = config["name"], config["command"]
        args, env = config["args"], config["env"]
        if not all(isinstance(v, str) and v for v in (name, command)):
            raise AcpSessionError("Invalid ACP MCP command")
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise AcpSessionError("Invalid ACP MCP arguments")
        # The bridge capability is scoped to the chat. External MCP env is
        # deliberately absent; no inherited credential/proxy overrides cross here.
        if not isinstance(env, dict) or not set(env) <= {"KESHA_BRIDGE_AUTH_FILE"}:
            raise AcpSessionError("Invalid ACP MCP environment")
        if env and (name != "kesha" or Path(command).name not in ("python", "python3")
                    or len(args) != 1 or Path(args[0]).name != "kesha_mcp_proxy.py"
                    or not all(isinstance(value, str) for value in env.values())):
            raise AcpSessionError("Invalid ACP Kesha bridge")
        home_dir = Path.home()
        base_env = {
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(home_dir / ".config"),
            "XDG_CACHE_HOME": str(home_dir / ".cache"),
            "XDG_DATA_HOME": str(home_dir / ".local" / "share"),
        }
        servers.append({"name": name, "command": str(CLEAN_EXEC), "args": [command, *args],
                        "env": [{"name": key, "value": value}
                                for key, value in {**base_env, **env}.items()]})
    return servers


def _identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", value):
        raise AcpSessionError("Invalid ACP operation identity")
    return value


def _model_request(model, effort):
    from app.models import ANTIGRAVITY_RAW_MODELS

    if effort not in (None, "low", "medium", "high"):
        raise AcpSessionError("Invalid ACP effort")
    model = _identity(model)
    base = re.sub(r"-(?:low|medium|high)$", "", model)
    wanted = effort or (model[len(base) + 1:] if base != model else None)
    if (f"{base}-{wanted}" if wanted else model) not in ANTIGRAVITY_RAW_MODELS:
        raise AcpSessionError("ACP model unavailable in Orchestra catalog")
    return model, wanted


def _orchestra_mcp_servers(configs, app_sid, token, *, replacement=False):
    from app.mcp_proof import ACP_MCP_TOKEN_ENV

    if not isinstance(configs, list) or len(configs) > 32:
        raise AcpSessionError("Invalid ACP MCP server list")
    servers = []
    mcp_name = None
    names = set()
    for config in configs:
        if not isinstance(config, dict) or set(config) - {"name", "command", "args", "env"}:
            raise AcpSessionError("Invalid ACP stdio server descriptor")
        name, command = _identity(config.get("name")), config.get("command")
        args, env = config.get("args", []), config.get("env", {})
        if (name in names or name.startswith("orchestra_") or not isinstance(command, str)
                or not command or "\x00" in command or Path(command).name == CLEAN_EXEC.name
                or not isinstance(args, list)
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in args)
                or not isinstance(env, dict)):
            raise AcpSessionError("Invalid ACP stdio server descriptor")
        names.add(name)
        extra = {}
        if name == "orchestra":
            allowed_orch_env = {
                "ORCHESTRA_SCOPE", "WORKER_NAME", "ORCHESTRA_SESSION_ID",
                "ORCHESTRA_ROLE", "ORCHESTRA_ACCESS_MODE", "ORCHESTRA_DISABLED_TOOLS",
                "ORCHESTRA_URL", "ORCHESTRA_DB_PATH", "ORCHESTRA_TASK_PREFIX",
                "ORCHESTRA_TASK_REPOSITORY", "ORCHESTRA_ENFORCE_PROVIDER_EGRESS",
                "PARENT_NAME",
            }
            if set(env) - allowed_orch_env:
                raise AcpSessionError("Invalid Orchestra MCP environment")
            if not all(isinstance(value, str) and "\x00" not in value for value in env.values()):
                raise AcpSessionError("Invalid Orchestra MCP environment value")
            if env.get("ORCHESTRA_SESSION_ID", app_sid) != app_sid:
                raise AcpSessionError("Orchestra MCP session identity mismatch")
            # Only the built-in server receives the grant credential. Launch it
            # from our own release and derive all routing arguments from the lease.
            stdio = Path(__file__).resolve().with_name("mcp_stdio.py")
            if args not in (["-m", "app.mcp_stdio"], [str(stdio)]):
                raise AcpSessionError("Invalid built-in Orchestra MCP invocation")
            command = sys.executable
            args = [str(stdio), "--require-active-acp-turn", f"--session-id={app_sid}"]
            for key, flag in (("ORCHESTRA_SCOPE", "--scope"), ("WORKER_NAME", "--sender")):
                if env.get(key):
                    args.append(f"{flag}={env[key]}")
            mcp_name = name = orchestra_mcp_name(app_sid, token, replacement=replacement)
            from app.mcp_proof import PROOF_ENV, issue_mcp_proof

            extra = {
                **env,
                "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
                "ORCHESTRA_SESSION_ID": app_sid,
                ACP_MCP_TOKEN_ENV: token,
            }
            internal_tok = os.environ.get("INTERNAL_TOKEN", "")
            if internal_tok:
                extra["INTERNAL_TOKEN"] = internal_tok
            mcp_proof = issue_mcp_proof(app_sid)
            if mcp_proof:
                extra[PROOF_ENV] = mcp_proof
        elif env:
            blocked_env = {
                "HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
                "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP",
                "PYTHONHOME", "NODE_OPTIONS", "BASH_ENV", "ENV",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy",
                "KESHA_BRIDGE_AUTH_FILE", "ORCHESTRA_SESSION_ID", ACP_MCP_TOKEN_ENV,
            }
            for k, v in env.items():
                if (not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", k)
                        or k in blocked_env or not isinstance(v, str) or "\x00" in v):
                    raise AcpSessionError(f"Disallowed custom MCP environment key: {k!r}")
            extra = dict(env)
        server = _mcp_servers([{
            "name": name, "command": command, "args": args, "env": {},
        }])[0]
        server["env"].extend({"name": k, "value": v} for k, v in extra.items())
        server["env"].sort(key=lambda entry: entry["name"])
        servers.append(server)
    return servers, mcp_name


def _profile_status(home):
    owner = cached_profile(home)
    process = owner.process if owner else None
    return {
        "ready": bool(process and process.returncode is None and not owner.failure
                      and not owner._start_lock.locked()),
        "capabilities": owner.capabilities if owner else {},
        "models": sorted(owner.models) if owner else [],
        "failure": owner.failure if owner else "",
        "generation": owner.transport_generation if owner else None,
        "epoch": owner.epoch if owner else None,
        "active_turns": owner.active_turn_count if owner else 0,
        "active_mux_turns": len(_mux_prompts(home)),
    }


def _owned_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise AcpSessionError("Invalid ACP ownership token")
    return "kesha-mux:" + hashlib.sha256(token.encode()).hexdigest()


def _validate_prompt(blocks):
    if not isinstance(blocks, list) or not blocks or len(blocks) > 64:
        raise AcpSessionError("Invalid ACP prompt blocks")
    audio_bytes = 0
    for block in blocks:
        if not isinstance(block, dict):
            raise AcpSessionError("Invalid ACP prompt block")
        if (set(block) == {"type", "text"} and block["type"] == "text"
                and isinstance(block["text"], str) and len(block["text"]) <= MAX_TEXT_BLOCK):
            continue
        if (set(block) != {"type", "data", "mimeType"} or block["type"] != "audio"
                or block["mimeType"] != "audio/ogg" or not isinstance(block["data"], str)):
            raise AcpSessionError("Invalid ACP audio block")
        data = block["data"]
        if len(data) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", data):
            raise AcpSessionError("Invalid ACP audio encoding")
        if not base64.b64decode(data[:8], validate=True).startswith(b"OggS"):
            raise AcpSessionError("ACP audio is not Ogg")
        audio_bytes += len(data) // 4 * 3 - (len(data) - len(data.rstrip("=")))
        if audio_bytes > MAX_PROMPT_BYTES:
            raise AcpSessionError("ACP audio exceeds the 20 MiB prompt budget")


def _pool_quota_keys(model: str) -> tuple[str, str]:
    if model.startswith("gemini-4-argon-") or model in (
        "gemini-pro-orchestrator-g1-pro",
        "gemini-pro-orchestrator-argon",
    ):
        return ("gemini-argon-wtu-weekly", "gemini-argon-wtu-5h")
    if model.startswith(("claude-", "gpt-oss-")):
        return ("3p-weekly", "3p-5h")
    return ("gemini-weekly", "gemini-5h")


_STANDALONE_QUOTA_FAILURE_TTL = 300.0
_standalone_quota_lock: asyncio.Lock | None = None
_standalone_quota_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_standalone_quota_lock() -> asyncio.Lock:
    global _standalone_quota_lock, _standalone_quota_lock_loop
    loop = asyncio.get_running_loop()
    if _standalone_quota_lock is None or _standalone_quota_lock_loop is not loop:
        _standalone_quota_lock = asyncio.Lock()
        _standalone_quota_lock_loop = loop
    return _standalone_quota_lock


async def _refresh_standalone_quota(*, force: bool = False) -> None:
    from app.backend_antigravity import (
        QUOTA_CACHE_TTL,
        QUOTA_FORCE_COOLDOWN,
        probe_antigravity_quota,
        publish_standalone_quota,
        standalone_quota_cache,
    )
    from app.models import is_provider_disabled

    if is_provider_disabled("antigravity"):
        return
    async with _get_standalone_quota_lock():
        if is_provider_disabled("antigravity"):
            return
        now = time.time()
        ttl = QUOTA_FORCE_COOLDOWN if force else QUOTA_CACHE_TTL
        if (now - standalone_quota_cache.get("ts", 0.0) < ttl
                or now - standalone_quota_cache.get("failed_at", 0.0) < _STANDALONE_QUOTA_FAILURE_TTL
                or now - standalone_quota_cache.get("attempted_at", 0.0) < QUOTA_FORCE_COOLDOWN):
            return
        standalone_quota_cache["attempted_at"] = now
        try:
            result = await probe_antigravity_quota(allow_external=True)
            if result is not None:
                publish_standalone_quota(*result, time.time())
        except Exception as exc:
            standalone_quota_cache["failed_at"] = time.time()
            logger.warning("Standalone Antigravity quota probe failed (%s): %s", type(exc).__name__, exc)


def _quota_snapshot(*, standalone=False):
    from app.provider_safety import get_antigravity_cooldown
    if standalone:
        from app.backend_antigravity import standalone_quota_cache as quota_cache
    else:
        from app.routes.system import _antigravity_usage_cache as quota_cache

    return {**quota_cache, "cooldown": get_antigravity_cooldown()}


async def _check_quota(model: str = "", *, standalone=False):
    snapshot = _quota_snapshot(standalone=True) if standalone else _quota_snapshot()
    cooldown = snapshot["cooldown"]
    if cooldown is not None:
        raise AcpSessionError(cooldown["message"])
    weekly_key, short_key = _pool_quota_keys(str(model or ""))
    for key, metric in (("data", weekly_key), ("five_hour", short_key)):
        values = snapshot.get(key) or {}
        usage = values.get(metric)
        if isinstance(usage, dict):
            remaining = usage.get("remaining_fraction")
            if isinstance(remaining, (float, int)):
                if remaining <= 0.05 or (standalone and (1 - remaining) * 100 >= 95):
                    raise AcpMuxQuotaStop(metric)
                continue
            usage = usage.get("used_percent", usage.get("utilization"))
        if isinstance(usage, (int, float)) and usage >= 95:
            raise AcpMuxQuotaStop(metric)


def _reserve_turn(home, event_id, origin, *, owner, sid):
    import sqlite3
    path = home / ".acp-mux-wakes.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS turn_admission (
                ticket TEXT PRIMARY KEY, binding TEXT NOT NULL, origin TEXT NOT NULL,
                started REAL NOT NULL
            )""")
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            conn.execute("DELETE FROM turn_admission WHERE started <= ?", (now - 86400,))
            if origin == "owned_reminder" and conn.execute(
                    "SELECT COUNT(*) FROM turn_admission WHERE origin='owned_reminder'").fetchone()[0] >= 8:
                raise AcpSessionError("ACP owned reminder budget exhausted")
            ticket = hashlib.sha256(event_id.encode()).hexdigest()
            binding = hashlib.sha256(json.dumps([owner, sid, origin]).encode()).hexdigest()
            if conn.execute("INSERT OR IGNORE INTO turn_admission VALUES (?,?,?,?)",
                            (ticket, binding, origin, now)).rowcount != 1:
                raise AcpSessionError("ACP provenance ticket already used")
    finally:
        conn.close()


_UNSET = object()


def _sid_hash(sid: str | None) -> str:
    if not isinstance(sid, str) or not sid:
        return "none"
    return hashlib.sha256(sid.encode()).hexdigest()[:12]


def _step_ledger(home):
    path = home / ".acp-mux-steps.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    return sqlite3.connect(path, timeout=1)


def _ensure_steps_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS steps (
        epoch TEXT NOT NULL, sid TEXT NOT NULL, app_sid TEXT NOT NULL,
        logical_id TEXT NOT NULL, step_id TEXT NOT NULL, generation TEXT NOT NULL,
        terminal INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (epoch, app_sid, step_id)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS unsettled ON steps (epoch, sid) WHERE terminal=0")


def _record_step(home, epoch, sid, step=None, *, terminal=False, generation=_UNSET):
    with closing(_step_ledger(home)) as db, db:
        _ensure_steps_schema(db)
        if step is None:
            if generation is _UNSET:
                if db.execute("SELECT 1 FROM steps WHERE epoch=? AND sid=? AND terminal=0",
                              (epoch, sid)).fetchone():
                    raise AcpSessionError("uncertain_session")
            elif generation is None:
                settled = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND sid=? AND terminal=0",
                    (epoch, sid),
                ).rowcount
                if settled:
                    logger.info(
                        "ACP mux settled %d stale dead-generation step(s) sid_hash=%s",
                        settled, _sid_hash(sid),
                    )
            else:
                settled = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND sid=? AND terminal=0 AND generation != ?",
                    (epoch, sid, generation),
                ).rowcount
                if settled:
                    logger.info(
                        "ACP mux settled %d stale step(s) from prior generation sid_hash=%s live_gen=%s",
                        settled, _sid_hash(sid), str(generation)[:12],
                    )
                if db.execute(
                    "SELECT 1 FROM steps WHERE epoch=? AND sid=? AND terminal=0 AND generation=?",
                    (epoch, sid, generation),
                ).fetchone():
                    raise AcpSessionError("uncertain_session")
        elif terminal:
            db.execute("UPDATE steps SET terminal=1 WHERE epoch=? AND sid=? AND app_sid=? AND step_id=?",
                       (epoch, sid, step[0], step[2]))
        elif db.execute("INSERT OR IGNORE INTO steps VALUES (?, ?, ?, ?, ?, ?, 0)",
                        (epoch, sid, *step)).rowcount != 1:
            raise AcpSessionError("ACP step was already submitted")


def _settle_sid_steps(home, epoch, sid, *, generation=None) -> int:
    try:
        with closing(_step_ledger(home)) as db, db:
            _ensure_steps_schema(db)
            if generation is None:
                cur = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND sid=? AND terminal=0",
                    (epoch, sid),
                )
            else:
                cur = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND sid=? AND generation=? AND terminal=0",
                    (epoch, sid, generation),
                )
            return cur.rowcount
    except sqlite3.Error as exc:
        logger.warning(
            "ACP mux step ledger reason=sqlite_error action=settle sid_hash=%s err=%s",
            _sid_hash(sid), exc,
        )
        return 0


def _settle_dead_generation_steps(home, epoch, *, live_generation=None) -> int:
    path = home / ".acp-mux-steps.sqlite3"
    if not path.exists():
        return 0
    try:
        with closing(_step_ledger(home)) as db, db:
            _ensure_steps_schema(db)
            if live_generation is None:
                cur = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND terminal=0",
                    (epoch,),
                )
            else:
                cur = db.execute(
                    "UPDATE steps SET terminal=1 WHERE epoch=? AND terminal=0 AND generation != ?",
                    (epoch, live_generation),
                )
            return cur.rowcount
    except sqlite3.Error as exc:
        logger.warning(
            "ACP mux step ledger reason=sqlite_error action=settle_dead_gen err=%s",
            exc,
        )
        return 0


def _attach_late_terminal_hook(owner) -> None:
    if getattr(owner, "_mux_late_terminal_hooked", False):
        return
    add_cb = getattr(owner, "add_late_terminal_callback", None)
    if not callable(add_cb):
        return

    def _on_late_terminal(prof, sid, generation):
        settled = _settle_sid_steps(prof.home, prof.epoch, sid, generation=generation)
        if settled:
            logger.info(
                "ACP mux settled %d step(s) on late terminal sid_hash=%s gen=%s",
                settled, _sid_hash(sid), str(generation)[:12],
            )

    add_cb(_on_late_terminal)
    owner._mux_late_terminal_hooked = True


_PERMISSION_CANCELLED = {"outcome": {"outcome": "cancelled"}}


def _permission_dispatch(owner):
    """Reuse the reader's RPC deduplication while retaining its legacy handler."""
    if hasattr(owner, "_mux_v2_permissions"):
        return owner._mux_v2_permissions
    handlers = owner._mux_v2_permissions = {}
    original = owner._permission

    async def dispatch(rpc_id, params):
        handler = handlers.get(params.get("sessionId"))
        if handler is None:
            return await original(rpc_id, params)
        generation = owner.transport_generation
        response = await handler.permission(params)
        if owner.failure or generation != owner.transport_generation:
            return
        reply = {"jsonrpc": "2.0", "id": rpc_id, "result": response}
        try:
            await owner._write(reply)
        except (AcpError, OSError):
            await owner.close("ACP native response failed; operator recovery required")
            return
        owner._client_responses[json.dumps(rpc_id, sort_keys=True)] = reply
        owner._prune_client_requests()

    owner._permission = dispatch
    return handlers


_active_mux_connections: set["Connection"] = set()
_mux_turn_gen: int = 0


def _mux_prompts(home):
    return [conn.prompt for conn in _active_mux_connections
            if conn.home == home and conn.prompt is not None and not conn.prompt.done()]


def active_mux_turns() -> list[str]:
    """Return labels for external ACP mux connections with an active turn in flight."""
    active = []
    for conn in list(_active_mux_connections):
        prompt = getattr(conn, "prompt", None)
        if prompt is not None and not prompt.done():
            origin = getattr(conn, "origin", None) or "external"
            sid = getattr(conn, "session_id", None) or ""
            suffix = hashlib.sha256(sid.encode()).hexdigest()[:8] if sid else "pending"
            active.append(f"acp-mux:{origin}:{suffix}")
    return sorted(active)


def mux_turn_generation() -> int:
    """Monotonic counter bumped whenever an external ACP mux prompt turn starts."""
    return _mux_turn_gen


class Connection:
    def __init__(self, home, writer, *, fallback=False, mux=None):
        self.home = home
        self.writer = writer
        self.fallback = fallback
        self.mux = mux
        self.standalone = mux is not None and mux.standalone
        self.peer_role = None
        self.version = 1
        self.app_session_id = ""
        self.grant_token = None
        self.allow_legacy_proof = False
        self.lease_epoch = None
        self.step = {}
        self.unsettled_step = False
        self.cancel_requested = False
        self.ready_to_write = False
        self.setup = None
        self.owner = None
        self.session_id = None
        self.prompt = None
        self.submitted = asyncio.Event()
        self.cancel_sent = False
        self.tool_settle_at = 0.0
        self.tool_settle_seconds = _timeout_seconds("ORCHESTRA_ACP_TOOL_BATCH_SETTLE_MS", 400) / 1000
        self.prompt_generation = None
        self.pending = {}
        self.disconnected = False
        self.retirement = None
        self.closed_session = False
        self.origin = None
        self.steps = 0
        self.audio_allowed = False
        self.reported_usage = {}
        self.reported_cost = None

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        if self.writer.is_closing():
            return
        if self.writer.transport.get_write_buffer_size() + len(data) > MAX_FRAME:
            self.writer.close()
            return
        self.writer.write(data)

    def update(self, update):
        kind = update.get("sessionUpdate")
        if kind == "agent_thought_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str):
                self.turn_thinking_chars = int(getattr(self, "turn_thinking_chars", 0) or 0) + len(text)
            if self.version == 1:
                return
        if kind == "agent_message_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str):
                self.turn_output_chars = int(getattr(self, "turn_output_chars", 0) or 0) + len(text)
        elif kind in {"tool_call", "tool_call_update"}:
            self.tool_settle_at = asyncio.get_running_loop().time() + self.tool_settle_seconds
            if kind == "tool_call":
                self.turn_tool_calls = int(getattr(self, "turn_tool_calls", 0) or 0) + 1
        if kind == "usage_update":
            if isinstance(update.get("used"), (int, float)) and not isinstance(update.get("used"), bool):
                self.turn_context_used = int(update["used"])
            usage = update.get("usage")
            if isinstance(usage, dict):
                self.reported_usage = usage
            quota = update.get("quota")
            if isinstance(quota, dict):
                try:
                    from app.backend_antigravity import (
                        _publish_quota,
                        canonical_profile,
                        normalize_antigravity_five_hour_quota,
                        normalize_antigravity_quota,
                    )
                    if self.home == canonical_profile():
                        weekly = normalize_antigravity_quota(quota)
                        short = normalize_antigravity_five_hour_quota(quota)
                        if any(v is not None for v in (*weekly.values(), *short.values())):
                            epoch = getattr(self.owner, "epoch", "") or ""
                            if self.standalone:
                                from app.backend_antigravity import publish_standalone_quota
                                publish_standalone_quota(weekly, short, time.time(), generation=epoch)
                            else:
                                _publish_quota(weekly, time.time(), epoch, short)
                except Exception as exc:
                    logger.debug("ACP mux quota publish skipped (%s)", type(exc).__name__)
            cost = update.get("cost")
            if isinstance(cost, dict) and cost.get("currency") == "USD":
                amount = _cumulative_value(cost.get("amount"), integer=False)
                if amount is not None:
                    self.reported_cost = amount
        params = {"sessionId": self.session_id, "update": update}
        if self.version == 2:
            params.update(self.step)
        self.send({"method": "session/update", "params": params})

    async def relay(self, method, params):
        default = ({"result": {"outcome": {"outcome": "cancelled"}}}
                   if method == "session/request_permission"
                   else {"error": {"code": -32601, "message": "Filesystem RPC unavailable"}})
        if self.disconnected:
            return default
        rpc_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[rpc_id] = (method, future)
        try:
            self.send({"method": method, "id": rpc_id, "params": params})
            return await asyncio.wait_for(future, 3)
        except TimeoutError:
            return default
        finally:
            self.pending.pop(rpc_id, None)

    async def open(self, params):
        if self.origin is not None or params.get("origin") not in ("telegram", "owned_reminder"):
            raise AcpSessionError("ACP mux requires an admitted Telegram turn or owned reminder")
        owner_id = _owned_token(params.get("token"))
        cwd = Path(params["cwd"]).resolve(strict=True)
        if not cwd.is_dir():
            raise AcpSessionError("Invalid ACP session working directory")
        servers = _mcp_servers(params.get("mcpServers", []))
        sid = params.get("sessionId")
        if sid is not None and (not isinstance(sid, str) or not sid or len(sid) > 256):
            raise AcpSessionError("Invalid ACP session identity")
        self.owner_id, self.cwd, self.servers = owner_id, cwd, servers
        owner = cached_profile(self.home)
        if sid is not None:
            bind_session(owner or get_profile(self.home), sid, owner_id, resume=True)
        self.session_id, self.origin = sid, params["origin"]
        self.audio_allowed = bool(owner and not owner.failure
                                  and owner.capabilities.get("promptCapabilities", {}).get("audio") is True)
        return {"sessionId": sid, "audio": self.audio_allowed}

    async def attach(self):
        if self.fallback and external_acp_mux_enabled():
            raise AcpSessionError("Local ACP fallback is disabled in external mux mode")
        sid, owner_id = self.session_id, self.owner_id
        cwd = self.cwd
        owner = self.owner = get_profile(self.home)
        lock = owner.session_lock(sid) if self.version == 2 and sid is not None else nullcontext()
        async with lock, owner._setup_lock:
            dead_transport = bool(owner.failure) or (
                owner.process is not None and owner.process.returncode is not None
            )
            if self.version == 2:
                self._check_v2_ready(owner)
                _attach_late_terminal_hook(owner)
                if sid is not None:
                    live_generation = None if dead_transport else owner.transport_generation
                    _record_step(self.home, owner.epoch, sid, generation=live_generation)
            if sid is not None:
                bind_session(owner, sid, owner_id, resume=True)
                if not dead_transport and sid in owner.uncertain_sessions:
                    raise AcpSessionError("uncertain_session")
                if sid in owner.mux_leases:
                    raise AcpSessionError("ACP session busy")
            if self.version == 2:
                credential = acp_mcp_credential(owner, sid, owner_id)
                servers, self.mcp_name = _orchestra_mcp_servers(
                    self.servers, owner_id, credential.token, replacement=credential.replacement,
                )
            else:
                credential = None
                servers = self.servers
            owner._check_settings()
            if self.fallback:
                executable = Path.home() / ".local/bin/agy.real"
                if executable.resolve() != Path("/usr/local/libexec/orchestra-agy-ipc.py"):
                    raise AcpError("ACP IPC executable unavailable")
                await owner.start(before_spawn=self._fallback_guard, executable=str(executable))
            else:
                await _egress()
                await owner.start()
            config_hash = mcp_config_hash(cwd, servers)
            status = "attached"
            if sid is None or sid not in owner.sessions or owner.mux_config_hashes.get(sid) != config_hash:
                native_params = {"cwd": str(cwd), "mcpServers": servers}
                if sid is None:
                    status = "created"
                    result = await owner.request("session/new", native_params)
                    sid = result.get("sessionId")
                    if not isinstance(sid, str) or not sid or len(sid) > 256 or sid in owner.sessions:
                        raise AcpSessionError("ACP new session identity invalid")
                    bind_session(owner, sid, owner_id, require_unbound=True,
                                 mcp_credential=credential)
                    owner.usage_totals[sid] = dict.fromkeys(
                        ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens"), 0)
                    if self.version == 2:
                        owner.usage_totals[sid].update(duration_seconds=0, num_turns=0)
                    owner.cost_totals[sid] = 0.0
                else:
                    if (owner.capabilities.get("sessionCapabilities") or {}).get("resume") is None:
                        raise AcpSessionError("uncertain_session")
                    status = "resumed"
                    try:
                        result = await owner.request("session/resume", {**native_params, "sessionId": sid})
                    except AcpRPCRejected as error:
                        if error.code in (-32601, -32602):
                            raise AcpSessionError("uncertain_session") from error
                        raise
                    if result.get("sessionId", sid) != sid:
                        raise AcpSessionError("ACP resume identity mismatch")
                owner.remember_model_state(sid, result)
                owner.sessions.add(sid)
                owner.mux_config_hashes[sid] = config_hash
            timer = owner.mux_idle_tasks.pop(sid, None)
            if timer:
                timer.cancel()
            if credential is not None:
                self.allow_legacy_proof = not credential.replacement and (
                    credential.legacy_proof or self.mcp_name is None
                ) and (
                    acp_legacy_proof_available(owner, sid, owner_id)
                )
                owner.orchestra_mcp_registrations[sid] = (owner_id, credential.token)
                self.grant_token = credential.token
            owner.mux_leases[sid] = self
            self.session_id = sid
            self.prompt_generation = owner.transport_generation
            if self.version == 1:
                self.send({"method": "session/attached", "params": {"sessionId": sid}})
            return status

    async def _fallback_guard(self):
        # AcpProfile calls this with the cross-process flock held. A listener
        # that came up during the retry or process launch wins over fallback.
        if external_acp_mux_enabled():
            raise AcpSessionError("Local ACP fallback is disabled in external mux mode")
        _native_boundary()
        if not await _inactive_socket(self.home / SOCKET_NAME):
            raise AcpSessionError("ACP mux came online; retry on the next interactive turn")
        service = await asyncio.create_subprocess_exec(
            "/usr/bin/systemctl", "show", "--property=ActiveState", "--value", "orchestra.service",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(2):
                output, _ = await service.communicate()
        finally:
            if service.returncode is None:
                service.kill()
                await service.wait()
        if service.returncode or output.strip() not in (b"inactive", b"failed"):
            raise AcpSessionError("Orchestra must be stopped for ACP fallback")
        await _egress()

    def prompt_written(self):
        self.submitted.set()
        self.send({"method": "session/submitted", "params": {"sessionId": self.session_id, **self.step}})
        if self.disconnected or self.cancel_requested:
            asyncio.create_task(self.cancel())

    async def before_prompt_write(self):
        if self.disconnected:
            raise AcpSessionError("ACP caller disconnected before submission")

    async def cancel(self):
        if (self.prompt is None or self.prompt.done() or self.cancel_sent
                or not self.submitted.is_set() or self.owner.transport_generation != self.prompt_generation):
            return
        self.cancel_sent = True
        try:
            await asyncio.wait_for(self.owner.notify("session/cancel", {"sessionId": self.session_id}), 2)
        except (TimeoutError, AcpError, OSError):
            self.cancel_sent = False
            logger.warning("ACP mux cancel could not be written")

    def account(self, result, *, reported=None):
        """Report deltas for this native step. A resumed unknown baseline stays unknown."""
        sid, owner = self.session_id, self.owner
        from app.backend_antigravity import (
            _acp_counter_delta, _acp_reasoning_tokens, _acp_usage_snapshot, _estimated_reasoning_tokens,
            estimate_antigravity_turn_usage,
        )

        usage = _acp_usage_snapshot(result, self.reported_usage) or {}
        values = {key: value for key in ("input_tokens", "output_tokens", "cache_read_tokens")
                  if (value := _cumulative_value(usage.get(key))) is not None}
        reasoning = _acp_reasoning_tokens(usage)
        if reasoning is not None:
            values["thinking_tokens"] = reasoning
        if self.version == 2:
            for key in ("duration_seconds", "num_turns"):
                if (value := _cumulative_value(result.get(key), integer=key != "duration_seconds")) is not None:
                    values[key] = value
        baseline = owner.usage_totals.get(sid)
        accounting, totals = _acp_counter_delta(values, baseline)
        if values or baseline is not None:
            owner.usage_totals[sid] = totals
        cost = self.reported_cost
        if cost is not None:
            previous = owner.cost_totals.get(sid)
            if previous is not None:
                accounting["cost_usd"] = round(cost - previous if cost >= previous else cost, 6)
            owner.cost_totals[sid] = cost
        if reported is not None:
            reported.update(accounting)
        if "thinking_tokens" in accounting:
            accounting["reasoning_tokens"] = accounting.pop("thinking_tokens")
        thinking_chars = int(getattr(self, "turn_thinking_chars", 0) or 0)
        accounting.setdefault("reasoning_tokens", _estimated_reasoning_tokens(thinking_chars))
        if "cost_usd" not in accounting or "input_tokens" not in accounting:
            est = estimate_antigravity_turn_usage(
                str(getattr(self, "turn_model", "") or ""),
                context_tokens=getattr(self, "turn_context_used", None),
                tool_calls=int(getattr(self, "turn_tool_calls", 0) or 0),
                output_chars=int(getattr(self, "turn_output_chars", 0) or 0),
                thinking_chars=thinking_chars,
                last_turn_at=getattr(self, "last_turn_at", None),
                now=time.time(),
            )
            if est is not None:
                accounting.setdefault("input_tokens", est["input_tokens"])
                accounting.setdefault("cache_read_tokens", est["cache_read_tokens"])
                accounting.setdefault("output_tokens", est["output_tokens"])
                accounting.setdefault("cost_usd", est["cost_usd"])
                accounting["accuracy"] = est["accuracy"]
                accounting["context_tokens"] = est["context_tokens"]
                accounting["warm_cache"] = est["warm"]
        self.last_turn_at = time.time()
        return accounting

    async def run_prompt(self, rpc_id, params):
        sid, owner = self.session_id, self.owner
        started = time.monotonic()

        def timing():
            return {
                "turn_duration_ms": max(1, round((time.monotonic() - started) * 1000)),
                "duration_basis": "turn",
            }

        def send_error(error):
            # Preserve the existing string error protocol for deployed clients.
            self.send({"id": rpc_id, "error": error, "accounting": timing()})

        try:
            model = params.get("model")
            if not isinstance(model, str) or not MODEL.fullmatch(model):
                raise AcpSessionError("Requested ACP model is outside the Kesha catalog")
            blocks = params.get("blocks")
            if not isinstance(blocks, list):
                raise AcpSessionError("Invalid prompt blocks")
            cached = cached_profile(self.home)
            if (
                not model.startswith("gemini-")
                or not cached
                or cached.capabilities.get("promptCapabilities", {}).get("audio") is not True
            ):
                blocks = [block for block in blocks if not isinstance(block, dict) or block.get("type") != "audio"]
            _validate_prompt(blocks)
            if not any(block["type"] == "text" and block["text"].strip() for block in blocks):
                raise AcpSessionError("ACP requires a nonempty text prompt")
            await _check_quota(model, standalone=self.standalone)
            event = params.get("turnId")
            if not isinstance(event, str) or not re.fullmatch(r"[a-f0-9]{32}", event):
                raise AcpSessionError("ACP requires a one-use turn ticket")
            await self.before_prompt_write()
            _reserve_turn(self.home, event, params["origin"], owner=self.owner_id, sid=sid)
            if owner is None:
                await self.attach()
                sid, owner = self.session_id, self.owner
            if not model.startswith("gemini-") or owner.capabilities.get("promptCapabilities", {}).get("audio") is not True:
                blocks = [block for block in blocks if block["type"] != "audio"]
            logger.info("ACP mux origin=%s model=%s sid_hash=%s", params["origin"], model,
                        hashlib.sha256(sid.encode()).hexdigest()[:12])
            async with owner.session_lock(sid), owner.turn_slot(self):
                if (sid in owner.uncertain_sessions or owner.failure
                        or owner.transport_generation != self.prompt_generation
                        or owner.epoch != profile_epoch(self.home)):
                    raise AcpSessionError("ACP session unavailable; no prompt replay")
                owner._check_settings()
                await _egress()
                await select_model(owner, sid, model)
                if self.disconnected:
                    raise AcpSessionError("ACP caller disconnected before submission")
                owner.listeners[sid] = self.update
                owner.client_request_handlers[sid] = self.relay
                self.reported_usage = {}
                self.reported_cost = None
                self.turn_model = model
                self.turn_context_used = None
                self.turn_output_chars = 0
                self.turn_thinking_chars = 0
                self.turn_tool_calls = 0
                record_provider_activity("antigravity")
                try:
                    result = await owner.request(
                        "session/prompt", {"sessionId": sid, "prompt": blocks},
                        before_write=self.before_prompt_write, on_written=self.prompt_written,
                    )
                finally:
                    record_provider_activity("antigravity")
                self.send({"id": rpc_id, "result": {"stopReason": result.get("stopReason"),
                                                    "accounting": {**self.account(result), **timing()}}})
        except asyncio.CancelledError:
            if owner and self.submitted.is_set() and owner.transport_generation == self.prompt_generation:
                owner.uncertain_sessions.add(sid)
            if not self.disconnected:
                send_error("ACP turn interrupted")
            raise
        except Exception as exc:
            from app.antigravity_acp import AcpQuotaCooldownError
            from app.provider_safety import get_antigravity_cooldown

            if isinstance(exc, AcpQuotaCooldownError):
                send_error(str(exc))
                return
            if isinstance(exc, AcpSessionError) and "антибан-стоп" in str(exc):
                send_error(str(exc))
                return
            if (cd := get_antigravity_cooldown()) is not None:
                send_error(cd["message"])
                return
            if isinstance(exc, AcpMuxQuotaStop):
                send_error(f"Antigravity: антибан-стоп по окну {exc.window}. Сработал порог 95% квоты.")
                return
            if not isinstance(exc, AcpError):
                logger.error("ACP mux prompt failure (%s)", type(exc).__name__)
            uncertain = str(exc) == "uncertain_session" or bool(owner and sid in owner.uncertain_sessions)
            send_error("uncertain_session" if uncertain else "ACP turn refused or interrupted; no prompt replay")
        finally:
            if owner and owner.listeners.get(sid) == self.update:
                owner.listeners.pop(sid)
                owner.client_request_handlers.pop(sid, None)

    def _check_v2_ready(self, owner):
        from app.models import is_provider_disabled

        if is_provider_disabled("antigravity"):
            raise AcpSessionError("Antigravity provider is disabled")
        if owner.epoch != profile_epoch(self.home):
            raise AcpSessionError("ACP profile epoch changed")

    def _lease_current(self):
        owner = self.owner
        return bool(owner and owner.mux_leases.get(self.session_id) is self and not owner.failure
                    and self.prompt_generation == owner.transport_generation
                    and self.lease_epoch == owner.epoch == profile_epoch(self.home))

    def _require_lease(self, params):
        if params.get("sessionId") != self.session_id or not self._lease_current():
            raise AcpSessionError("ACP session is not attached to this connection")

    def _has_active_grant(self, app_sid, token, *, proof_verified=False):
        if (self.version != 2 or not app_sid or self.app_session_id != app_sid
                or self.disconnected or self.writer.is_closing() or self.reader.at_eof()
                or not self.grant_token):
            return False
        if not (self._lease_current() and self.session_id not in self.owner.uncertain_sessions
                and self.owner.active_orchestra_mcp_sessions.get(app_sid) == self.grant_token):
            return False
        if isinstance(token, str) and token:
            if not token.isascii():
                return False
            if hmac.compare_digest(self.grant_token, token):
                return True
        # A first, pre-migration native session may retain a legacy MCP process.
        # Replacement sessions always require their own credential.
        return self.allow_legacy_proof and proof_verified

    def _revoke_grant(self):
        owner = self.owner
        if (owner and self.grant_token and owner.mux_leases.get(self.session_id) is self
                and self.prompt_generation == owner.transport_generation
                and owner.active_orchestra_mcp_sessions.get(self.app_session_id) == self.grant_token):
            # Keep turn_slot's reservation until native terminal or quarantine.
            owner.active_orchestra_mcp_sessions[self.app_session_id] = ""

    async def prepare(self, params):
        if self.owner is not None:
            raise AcpSessionError("ACP lease already prepared")
        app_sid = _identity(params.get("appSessionId"))
        prior = [conn for conn in _active_mux_connections
                 if conn is not self and conn.app_session_id == app_sid]
        if app_sid.startswith("kesha-mux:") or any(not conn._peer_gone() for conn in prior):
            raise AcpSessionError("ACP application session unavailable")
        sid = params.get("resumeSessionId")
        if sid is not None and (not isinstance(sid, str) or not sid or len(sid) > 256):
            raise AcpSessionError("Invalid ACP resume identity")
        model, effort = _model_request(params.get("model"), params.get("effort"))
        cwd = Path(params["cwd"]).resolve(strict=True)
        if not cwd.is_dir():
            raise AcpSessionError("Invalid ACP working directory")
        self.session_id, self.app_session_id = sid, app_sid
        self.owner_id, self.cwd, self.servers = app_sid, cwd, params.get("mcpServers", [])
        self.origin = "orchestra"
        try:
            for conn in prior:
                await conn._retire_v2()
            if self._peer_gone():
                raise AcpSessionError("ACP client disconnected before setup")
            await _check_quota(model, standalone=self.standalone)
            status = await self.attach()
            self.lease_epoch = self.owner.epoch
            selected = await self._set_model(model, effort)
            caps = self.owner.capabilities
            self.audio_allowed = caps.get("promptCapabilities", {}).get("audio") is True
            return {
                "sessionId": self.session_id, "model": selected["model"], "effort": selected["effort"],
                "capabilities": caps, "epoch": self.lease_epoch, "generation": self.prompt_generation,
                "status": status, "mcpGrantToken": self.grant_token, "mcpServerName": self.mcp_name,
                "promptMaxTimeout": self.owner.prompt_max_timeout,
            }
        except BaseException:
            self._detach()
            self.owner = self.session_id = self.prompt_generation = self.lease_epoch = None
            self.grant_token = None
            self.app_session_id = ""
            raise

    async def _set_model(self, model, effort):
        owner, sid = self.owner, self.session_id
        async with owner.session_lock(sid):
            if not self._lease_current() or sid in owner.uncertain_sessions:
                raise AcpSessionError("ACP session unavailable")
            self._check_v2_ready(owner)
            owner._check_settings()
            await _egress()
            selected = await select_model(owner, sid, model, effort)
        self.model, self.effort = selected, effort
        return {"model": selected, "selectedModel": selected, "effort": effort}

    async def _close_v2(self, params):
        self._require_lease(params)
        owner, sid = self.owner, self.session_id
        async with owner.session_lock(sid), owner._setup_lock:
            self._require_lease(params)
            await owner.release_session(sid)
        self.closed_session = True
        return {}

    async def _call_client(self, method, params, timeout):
        if self.disconnected or self.writer.is_closing() or self.reader.at_eof():
            return {}
        rpc_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[rpc_id] = (method, future)
        try:
            self.send({"method": method, "id": rpc_id, "params": {**params, "requestId": rpc_id}})
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return {}
        finally:
            self.pending.pop(rpc_id, None)

    def _cancel_callbacks(self):
        for _, future in self.pending.values():
            if not future.done():
                future.set_result({})

    async def permission(self, params):
        from app.native_requests import validate_payload

        try:
            parsed = validate_payload(params)
            if self.cancel_requested or not self._has_active_grant(self.app_session_id, self.grant_token):
                return _PERMISSION_CANCELLED
            options = parsed["options"]
            timeout = 120
            answer = await self._call_client("session/request_permission", {
                **params, **self.step, "sessionId": self.session_id, "options": options,
                "epoch": self.lease_epoch, "deadline": time.time() + timeout,
            }, timeout)
            option = answer.get("optionId")
            if (not self.cancel_requested and self._has_active_grant(self.app_session_id, self.grant_token)
                    and isinstance(option, str) and any(option == o["optionId"] for o in options)
                    and answer.get("epoch", self.lease_epoch) == self.lease_epoch):
                return {"outcome": {"outcome": "selected", "optionId": option}}
        except _FRAME_ERRORS:
            pass
        return _PERMISSION_CANCELLED

    def _v2_error(self, rpc_id, phase, *, code="refused", submission="none"):
        self.send({"id": rpc_id, "error": {"code": code, "phase": phase, "submission": submission}})

    async def run_v2_prompt(self, rpc_id, params, model, effort):
        from app.backend_antigravity import _acp_usage_snapshot

        owner, sid = self.owner, self.session_id
        step = (self.app_session_id, self.step["logicalTurnId"], self.step["stepId"], self.prompt_generation)
        started = time.monotonic()
        intent = False
        terminal = False
        permissions = None

        async def before_write():
            nonlocal intent
            if self.ready_to_write and not self.cancel_requested:
                answer = await self._call_client("prompt/readyToWrite", {
                    "sessionId": sid, "epoch": self.lease_epoch, **self.step,
                }, min(10, owner.request_timeout / 2))
                if answer.get("ready") is not True:
                    raise AcpSessionError("ACP client did not authorize submission")
            if self.cancel_requested or not self._lease_current() or self.reader.at_eof():
                raise AcpSessionError("ACP step cancelled before submission")
            await self.before_prompt_write()
            _record_step(self.home, self.lease_epoch, sid, step)
            intent = self.unsettled_step = True
            authorize_grant()

        try:
            await _check_quota(model, standalone=self.standalone)
            blocks = params.get("blocks")
            _validate_prompt(blocks)
            if not any(block["type"] == "text" and block["text"].strip() for block in blocks):
                raise AcpSessionError("ACP requires a nonempty text prompt")
            if not (model.startswith("gemini-") and self.audio_allowed):
                if any(block["type"] == "audio" for block in blocks):
                    raise AcpSessionError("ACP audio unavailable")
            async with owner.session_lock(sid), owner.turn_slot(self) as authorize_grant:
                if not self._lease_current() or sid in owner.uncertain_sessions or self.cancel_requested:
                    raise AcpSessionError("ACP session unavailable")
                if self.unsettled_step:
                    raise AcpSessionError("uncertain_session")
                self._check_v2_ready(owner)
                owner._check_settings()
                await _egress()
                self.model = await select_model(owner, sid, model, effort)
                self.effort = effort
                owner.listeners[sid] = self.update
                permissions = _permission_dispatch(owner)
                permissions[sid] = self
                self.reported_usage, self.reported_cost = {}, None
                self.turn_model, self.turn_context_used = self.model, None
                self.turn_output_chars = self.turn_thinking_chars = self.turn_tool_calls = 0
                baseline_known = sid in owner.usage_totals
                record_provider_activity("antigravity")
                settle_dead = False
                cancelling = False
                try:
                    result = await owner.request(
                        "session/prompt", {"sessionId": sid, "prompt": blocks},
                        before_write=before_write, on_written=self.prompt_written,
                        steered=params.get("steered", False),
                    )
                    terminal = True
                except (AcpRPCRejected, AcpCancelledAfterDeadline):
                    terminal = True
                    raise
                except AcpSessionError as exc:
                    if getattr(exc, "terminal_confirmed", False):
                        terminal = True
                    raise
                except asyncio.CancelledError:
                    cancelling = True
                    draining = self.mux is not None and self.mux.draining
                    dead_gen = (
                        bool(owner.failure)
                        or owner.process is None
                        or owner.process.returncode is not None
                        or owner.transport_generation != self.prompt_generation
                    )
                    if draining or dead_gen:
                        settle_dead = True
                    logger.warning(
                        "ACP mux run_v2_prompt cancelled reason=%s sid_hash=%s step_id=%s intent=%s submitted=%s settle_dead=%s",
                        "drain_cancelled" if draining else ("transport_eof" if dead_gen else "cancelled"),
                        _sid_hash(sid), step[2], intent, self.submitted.is_set(), settle_dead,
                    )
                    raise
                finally:
                    self._revoke_grant()
                    self._cancel_callbacks()
                    if intent and (terminal or settle_dead):
                        try:
                            _record_step(self.home, self.lease_epoch, sid, step, terminal=True)
                            self.unsettled_step = False
                        except sqlite3.Error as sq_exc:
                            logger.warning(
                                "ACP mux run_v2_prompt failed reason=sqlite_error sid_hash=%s step_id=%s err=%s",
                                _sid_hash(sid), step[2], sq_exc,
                            )
                            if not cancelling:
                                raise
                    record_provider_activity("antigravity")
                timing = {"turn_duration_ms": max(1, round((time.monotonic() - started) * 1000)),
                          "duration_basis": "turn"}
                reported = {}
                accounting = self.account(result, reported=reported)
                self.send({"id": rpc_id, "result": {
                    "stopReason": result.get("stopReason"),
                    "usage": _acp_usage_snapshot(result, self.reported_usage) or {},
                    "accounting": {**accounting, "baselineKnown": baseline_known, "reported": reported},
                    "timing": timing,
                }})
        except _FRAME_ERRORS as exc:
            deadline_cancelled = (
                isinstance(exc, AcpCancelledAfterDeadline)
                or (getattr(exc, "terminal_confirmed", False) and not isinstance(exc, AcpRPCRejected))
            )
            code = ("quota_stop" if isinstance(exc, AcpMuxQuotaStop) else
                    "cancelled" if (self.cancel_requested and not intent) or deadline_cancelled else
                    "uncertain_session" if self.unsettled_step or str(exc) == "uncertain_session" else
                    "refused")
            submission = "written" if self.submitted.is_set() else "possible" if intent else "none"
            if deadline_cancelled:
                diag_reason = "deadline_cancelled"
            elif isinstance(exc, sqlite3.Error):
                diag_reason = "sqlite_error"
            elif isinstance(exc, AcpSessionError) and "cancellation unconfirmed" in str(exc):
                diag_reason = "cancel_unconfirmed"
            elif isinstance(exc, AcpError) and (
                "EOF" in str(exc) or "stream ended" in str(exc) or "transport" in str(exc).lower()
            ):
                diag_reason = "transport_eof"
            elif isinstance(exc, AcpMuxQuotaStop):
                diag_reason = "quota_stop"
            elif isinstance(exc, AcpRPCRejected):
                diag_reason = f"rpc_rejected:{getattr(exc, 'code', None)}"
            else:
                diag_reason = type(exc).__name__
            logger.warning(
                "ACP mux run_v2_prompt failed reason=%s code=%s submission=%s sid_hash=%s step_id=%s err=%s",
                diag_reason, code, submission, _sid_hash(sid), step[2], exc,
            )
            self._v2_error(rpc_id, "prompt", code=code, submission=submission)
        finally:
            self._revoke_grant()
            if owner.listeners.get(sid) == self.update:
                owner.listeners.pop(sid, None)
            if permissions is not None and permissions.get(sid) is self:
                permissions.pop(sid)

    def _start_prompt(self, coroutine):
        global _mux_turn_gen
        _mux_turn_gen += 1
        self.submitted.clear()
        self.cancel_sent = False
        self.cancel_requested = False
        self.tool_settle_at = 0.0
        self.prompt = asyncio.create_task(coroutine)

    def _admit(self):
        if self.mux is not None and self.mux.draining:
            raise AcpSessionError("ACP mux is draining")

    async def _v2_setup(self, rpc_id, method, operation):
        try:
            result = await operation
            self.send({"id": rpc_id, "result": result})
        except _FRAME_ERRORS as exc:
            logger.warning("ACP mux %s refused (%s): %s", method, type(exc).__name__, exc)
            code = ("quota_stop" if isinstance(exc, AcpMuxQuotaStop) else
                    "uncertain_session" if str(exc) == "uncertain_session" else "refused")
            self._v2_error(rpc_id, method, code=code)

    async def v2_request(self, rpc_id, method, params):
        if method == "mux/hello":
            versions = params.get("versions")
            if self.version == 2 or not isinstance(versions, list) or not any(
                type(version) is int and version == 2 for version in versions
            ):
                raise AcpSessionError("Unsupported ACP mux version")
            self.version = 2
            self.ready_to_write = params.get("readyToWrite") is True
            return {"version": 2, "instanceId": _INSTANCE_ID, "features": V2_FEATURES}
        if self.version != 2:
            raise AcpSessionError("ACP mux hello required")
        if method == "profile/status":
            return _profile_status(self.home)
        if method == "profile/quotaSnapshot":
            if self.standalone and params.get("refresh") is True:
                await _refresh_standalone_quota(force=params.get("force") is True)
            return _quota_snapshot(standalone=True) if self.standalone else _quota_snapshot()
        if method == "mcp/checkGrant":
            try:
                proof_verified = params.get("proofVerified") is True
                active = any(conn.home == self.home and conn._has_active_grant(
                    params.get("appSessionId"), params.get("token"), proof_verified=proof_verified,
                ) for conn in _active_mux_connections)
            except _FRAME_ERRORS:
                active = False
            return {"active": active}
        if self.setup is not None and not self.setup.done():
            raise AcpSessionError("ACP setup operation active")
        if method == "session/cancel":
            # Use the step as well as SID so a delayed cancel cannot hit its successor.
            self._require_lease(params)
            if (params.get("stepId") != self.step.get("stepId")
                    or self.prompt is None or self.prompt.done()):
                return {"submitted": False}
            if params.get("soft") is True:
                if not self.submitted.is_set():
                    return {"submitted": False, "deferred": True}

                def ready():
                    if (self.prompt.done() or asyncio.get_running_loop().time() < self.tool_settle_at
                            or not self._lease_current() or self._peer_gone()):
                        return False
                    self.cancel_requested = self.cancel_sent = True
                    self._cancel_callbacks()
                    return True

                sent = await self.owner.cancel_prompt_at_tool_boundary(self.session_id, ready)
                return {"submitted": sent, **({"deferred": True} if not sent else {})}
            self.cancel_requested = True
            self._cancel_callbacks()
            await self.cancel()
            return {"submitted": self.submitted.is_set()}
        if self.prompt is not None and not self.prompt.done():
            raise AcpSessionError("ACP connection already has an active turn")
        if method == "session/prepare":
            self._admit()
            self.setup = asyncio.create_task(self._v2_setup(rpc_id, method, self.prepare(params)))
            return None
        self._require_lease(params)
        if method == "session/close":
            return await self._close_v2(params)
        if method == "session/setModel":
            self._admit()
            model, effort = _model_request(params.get("model"), params.get("effort"))
            self.setup = asyncio.create_task(self._v2_setup(rpc_id, method, self._set_model(model, effort)))
            return None
        if method == "session/prompt":
            self._admit()
            logical_id = _identity(params.get("logicalTurnId"))
            step_id = _identity(params.get("stepId"))
            steered = params.get("steered", False)
            origin = _identity(params.get("origin"))
            if not isinstance(steered, bool) or (steered and (
                logical_id != self.step.get("logicalTurnId") or not self.cancel_requested
            )):
                raise AcpSessionError("Invalid ACP steer step")
            if step_id == self.step.get("stepId") or (not steered and logical_id == self.step.get("logicalTurnId")):
                raise AcpSessionError("Duplicate ACP turn or step")
            model = params.get("model", self.model)
            effort = params.get("effort", self.effort if model == self.model else None)
            model, effort = _model_request(model, effort)
            self.step = {"logicalTurnId": logical_id, "stepId": step_id}
            self.origin = origin
            self._start_prompt(self.run_v2_prompt(rpc_id, params, model, effort))
            return None
        raise AcpSessionError("Unsupported ACP mux operation")

    def _detach(self):
        if self.owner is None or self.prompt_generation is None:
            return
        owner, sid = self.owner, self.session_id
        if owner.mux_leases.get(sid) is not self:
            return
        owner.mux_leases.pop(sid)
        if not self.fallback and not self.closed_session and self.prompt_generation == owner.transport_generation:
            self.schedule_idle_release()

    def _peer_gone(self):
        return self.disconnected or self.writer.is_closing() or self.reader.at_eof()

    async def _retire_v2(self):
        if self.retirement is None:
            self.disconnected = True
            self._revoke_grant()
            self._cancel_callbacks()
            self.retirement = asyncio.create_task(self._finish_retiring_v2())
        await asyncio.shield(self.retirement)

    async def _finish_retiring_v2(self):
        try:
            if self.setup is not None and not self.setup.done():
                await asyncio.gather(self.setup, return_exceptions=True)
            if self.prompt is not None and not self.prompt.done():
                # AcpProfile keeps an unconfirmed written request quarantined until
                # its late terminal or transport exit, including its provider slot.
                await self.cancel()
                if not self.cancel_requested:
                    await asyncio.wait({self.prompt}, timeout=3)
                self.prompt.cancel()
                await asyncio.gather(self.prompt, return_exceptions=True)
        finally:
            self._detach()

    def schedule_idle_release(self):
        owner, sid = self.owner, self.session_id
        generation = self.prompt_generation

        async def release():
            await asyncio.sleep(300)
            while owner.mux_idle_tasks.get(sid) is asyncio.current_task():
                async with owner._setup_lock:
                    if generation != owner.transport_generation or sid in owner.mux_leases or sid not in owner.sessions:
                        return
                    if sid not in owner.uncertain_sessions:
                        await owner.release_session(sid)
                        return
                await asyncio.sleep(60)
        task = asyncio.create_task(release())
        old = owner.mux_idle_tasks.get(sid)
        if old:
            old.cancel()
        owner.mux_idle_tasks[sid] = task

        def done(finished):
            if owner.mux_idle_tasks.get(sid) is finished:
                owner.mux_idle_tasks.pop(sid)
            if not finished.cancelled() and finished.exception() is not None:
                logger.error("ACP mux idle release failed (%s)", type(finished.exception()).__name__)

        task.add_done_callback(done)

    async def serve(self, reader):
        _active_mux_connections.add(self)
        try:
            authenticate = self.mux.peer_auth if self.mux is not None else _trusted_peer
            self.peer_role = await asyncio.to_thread(authenticate, self.writer, self.home)
            if self.peer_role not in ("kesha", "orchestra"):
                logger.warning("ACP mux rejected untrusted peer connection")
                return
            self.reader = reader
            while line := await reader.readline():
                if not self.audio_allowed and len(line) > 1024 * 1024:
                    raise ValueError("ACP mux frame exceeds negotiated capacity")
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    continue
                rpc_id = msg.get("id")
                method, params = msg.get("method"), msg.get("params", {})
                if method is None:
                    pending = self.pending.get(rpc_id)
                    if pending is not None:
                        request_method, future = pending
                        if future.done():
                            continue
                        if self.version == 2:
                            answer = msg.get("result", msg)
                            future.set_result(answer if isinstance(answer, dict) else {})
                        elif request_method == "session/request_permission":
                            option = msg.get("optionId")
                            outcome = ({"outcome": "selected", "optionId": option}
                                       if isinstance(option, str) else {"outcome": "cancelled"})
                            future.set_result({"result": {"outcome": outcome}})
                        else:
                            future.set_result({"error": {"code": -32601, "message": "Filesystem RPC unavailable"}})
                    continue
                if self.peer_role == "orchestra":
                    try:
                        if (not isinstance(params, dict) or not isinstance(method, str)
                                or type(rpc_id) not in (str, int) or len(str(rpc_id)) > 256):
                            raise AcpSessionError("Invalid ACP request")
                        result = await self.v2_request(rpc_id, method, params)
                        if result is not None:
                            self.send({"id": rpc_id, "result": result})
                    except _FRAME_ERRORS as exc:
                        logger.warning("ACP mux v2 %s refused (%s): %s", method, type(exc).__name__, exc)
                        self._v2_error(rpc_id, method if isinstance(method, str) else "request")
                    if self.closed_session or self.writer.is_closing():
                        break
                    continue
                try:
                    if not isinstance(params, dict):
                        self.send({"id": rpc_id, "error": {"code": -32602, "message": "Invalid params"}})
                        continue
                    if method == "session/open":
                        result = await self.open(params)
                    elif self.origin is None or params.get("sessionId") != self.session_id:
                        raise AcpSessionError("ACP session is not attached to this connection")
                    elif method == "session/cancel":
                        # A steer can arrive before the first prompt is written.
                        if self.prompt and not self.prompt.done() and not self.submitted.is_set():
                            # Do not cancel setup. The client retries on the prompt-start notification.
                            result = {"submitted": False}
                        else:
                            await self.cancel()
                            result = {"submitted": self.submitted.is_set()}
                    elif self.prompt and not self.prompt.done():
                        raise AcpSessionError("ACP connection already has an active turn")
                    elif method == "session/prompt":
                        self._admit()
                        expected = "telegram" if self.steps else self.origin
                        if params.get("origin") != expected:
                            raise AcpSessionError("ACP prompt origin refused")
                        self.steps += 1
                        self._start_prompt(self.run_prompt(rpc_id, params))
                        continue
                    elif method == "session/close":
                        owner = cached_profile(self.home)
                        if owner is not None and self.session_id is not None:
                            async with owner._setup_lock:
                                bind_session(owner, self.session_id, self.owner_id, resume=True)
                                if owner.mux_leases.get(self.session_id) in (None, self):
                                    await owner.release_session(self.session_id)
                        self.closed_session = True
                        result = {}
                    else:
                        raise AcpSessionError("Unsupported ACP mux operation")
                    self.send({"id": rpc_id, "result": result})
                except (AcpError, OSError, KeyError, RuntimeError, ValueError):
                    self.send({"id": rpc_id, "error": "ACP request refused; check provider and session state"})
                if self.closed_session or self.writer.is_closing():
                    break
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        finally:
            self.disconnected = True
            try:
                if self.version == 2:
                    await self._retire_v2()
                elif self.prompt and not self.prompt.done():
                    await self.cancel()
                    try:
                        await asyncio.wait_for(asyncio.shield(self.prompt), 3)
                    except TimeoutError:
                        await self.cancel()
                        # Retain the profile task and its permit until the native
                        # terminal or watchdog. Local EOF is not proof of cancellation.
                        if self.fallback:
                            self.prompt.cancel()
                            await asyncio.gather(self.prompt, return_exceptions=True)
                        else:
                            await asyncio.shield(self.prompt)
            finally:
                _active_mux_connections.discard(self)
                if self.version == 2 and self.prompt and not self.prompt.done():
                    self.prompt.cancel()
                    await asyncio.gather(self.prompt, return_exceptions=True)
                if self.setup is not None and not self.setup.done():
                    self.setup.cancel()
                    await asyncio.gather(self.setup, return_exceptions=True)
                self._detach()
                self.writer.close()
                try:
                    await asyncio.wait_for(self.writer.wait_closed(), 2)
                except (TimeoutError, OSError):
                    self.writer.transport.abort()


async def _inactive_socket(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise AcpError("Unexpected ACP mux socket path")
    try:
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), 0.5)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ECONNREFUSED):
            return True
        raise
    writer.close()
    await writer.wait_closed()
    return False


class AcpMux:
    def __init__(self, home, *, peer_auth=None, standalone=False):
        self.home = home
        self.standalone = standalone
        self.peer_auth = peer_auth or _trusted_peer
        self.draining = False
        self.socket_identity = None
        self.path = home / SOCKET_NAME
        self.server = None
        self.connections = {}

    async def start(self):
        _directory(self.home)
        # Python 3.12 does not unlink Unix server sockets on close. Binding a
        # stale path is serialized across Orchestra processes with a socket lock.
        import fcntl
        self.fd = os.open(self.home / ".acp-mux-listener.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not await _inactive_socket(self.path):
                raise AcpError("ACP mux listener already active")
            self.path.unlink(missing_ok=True)
            self.server = await asyncio.start_unix_server(self.accept, self.path, limit=MAX_FRAME,
                                                          start_serving=False)
            node = self.path.lstat()
            self.socket_identity = (node.st_dev, node.st_ino)
            self.path.chmod(0o600)
            await self.server.start_serving()
        except BaseException:
            try:
                if self.server:
                    self.server.close()
                    await self.server.wait_closed()
                    self._unlink_owned_socket()
            finally:
                os.close(self.fd)
                self.server = None
            raise

    def _unlink_owned_socket(self):
        try:
            node = self.path.lstat()
            if (node.st_dev, node.st_ino) == self.socket_identity:
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    def accept(self, reader, writer):
        if len(self.connections) >= 32:
            writer.close()
            return
        task = asyncio.create_task(Connection(self.home, writer, mux=self).serve(reader))
        self.connections[task] = writer
        def done(finished):
            self.connections.pop(finished, None)
            if not finished.cancelled():
                error = finished.exception()
                if error is not None:
                    logger.error("ACP mux connection failed (%s)", type(error).__name__)
        task.add_done_callback(done)

    def begin_drain(self):
        self.draining = True

    async def drain(self, timeout):
        self.begin_drain()
        tasks = [task for conn in _active_mux_connections if conn.mux is self
                 for task in (conn.prompt, conn.setup) if task is not None and not task.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            return not pending
        return True

    async def close(self):
        if self.server is None:
            return
        self.begin_drain()
        self.server.close()
        connections = list(self.connections.items())
        for _, writer in connections:
            writer.close()
        try:
            await asyncio.wait_for(self.server.wait_closed(), 3)
        except TimeoutError:
            for _, writer in connections:
                writer.transport.abort()
        if connections:
            _, remaining = await asyncio.wait([task for task, _ in connections], timeout=5)
            # A shutdown can retire the daemon, so bounded mux shutdown may
            # cancel its remaining tasks. AcpProfile closes immediately after.
            for task in remaining:
                task.cancel()
            await asyncio.gather(*(task for task, _ in connections), return_exceptions=True)
        owner = cached_profile(self.home)
        if owner is not None:
            live_gen = (
                owner.transport_generation
                if (not owner.failure and owner.process is not None and owner.process.returncode is None)
                else None
            )
            _settle_dead_generation_steps(self.home, owner.epoch, live_generation=live_gen)
        try:
            self._unlink_owned_socket()
        finally:
            os.close(self.fd)
            self.server = None


async def _fallback(fd):
    if external_acp_mux_enabled():
        os.close(fd)
        return
    from app.antigravity_acp import shutdown_profiles
    from app.backend_antigravity import canonical_profile
    from app.routes.system import hydrate_antigravity_quota
    hydrate_antigravity_quota()
    home = canonical_profile()
    _directory(home)
    reader, writer = await asyncio.open_unix_connection(sock=socket.socket(fileno=fd), limit=MAX_FRAME)
    connection = Connection(home, writer, fallback=True)
    loop = asyncio.get_running_loop()
    # Closing the control socket first lets the common cancellation path run.
    loop.add_signal_handler(signal.SIGTERM, writer.close)
    try:
        await connection.serve(reader)
    finally:
        await shutdown_profiles()


if __name__ == "__main__":
    os.environ["ALLOW_DATACENTER_OAUTH_EGRESS"] = "0"
    os.environ["AGY_ALLOW_WHEN_DISABLED"] = "0"
    os.environ["ORCHESTRA_AGY_SPAWNER_SOCK"] = str(SPAWNER)
    os.environ["ANTIGRAVITY_CLEAN_SHELL"] = str(CLEAN_SHELL)
    asyncio.run(_fallback(int(sys.argv[1])))
