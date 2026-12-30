"""Local ACP session broker for Kesha (v1) and Orchestra (v2)."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import json
import logging
import math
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
from contextlib import asynccontextmanager, closing, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.acp_mux_client import MAX_FRAME, MAX_TEXT_BLOCK, MCP_REVISION_FEATURE, SOCKET_NAME, external_acp_mux_enabled
from app.acp_mux_policy import ProfilePolicy, oauth_policy, verify_relay_boundary
from app.backend_antigravity import _QuotaTurn, _acp_usage_snapshot, _context_reset, _cumulative_value, _observe_usage_step
from app.antigravity_acp import (
    EXECUTION_UPDATES, AcpCancelledAfterDeadline, AcpError, AcpQuotaCooldownError, AcpRPCRejected, AcpRelayOAuthError,
    AcpMcpNotReady, AcpMcpRefreshBusy, AcpSessionError, cached_profile, get_profile, _timeout_seconds,
    mcp_config_hash, native_session_params, orchestra_mcp_revision, request_prompt, select_model,
)
from app.native_requests import (
    acp_legacy_proof_available, acp_mcp_credential, bind_session, orchestra_mcp_name, profile_epoch,
)
from app.provider_safety import record_provider_activity, verify_provider_egress

logger = logging.getLogger(__name__)
V2_FEATURES = ("prepare", "steer", "setModel", "mcpGrant", "permissions", "quota", "status")
V21_FEATURES = V2_FEATURES + ("detach", "attach", "listActive", "stepAck")
_INSTANCE_ID = uuid.uuid4().hex
_BUILD_REV = os.environ.get("ORCHESTRA_BUILD_REV", "")
_FRAME_ERRORS = (OSError, KeyError, RuntimeError, ValueError, TypeError, sqlite3.Error)
MAX_PROMPT_BYTES = 20 * 1024 * 1024
DETACH_GRACE_DEFAULT_S = 120.0
DETACH_GRACE_MAX_S = 300.0
TERMINAL_RETAIN_S = 86400.0
LOG_RETAIN_S = 600.0
RUN_SOFT_BYTES = 4 * 1024 * 1024
RUN_HARD_BYTES = 16 * 1024 * 1024
GLOBAL_DETACHED_BYTES = 128 * 1024 * 1024
PERMISSION_TIMEOUT_S = 120.0
_EPOCH_CACHE_TTL = 5.0
CLEAN_EXEC = Path("/usr/local/bin/agy-clean-exec")
CLEAN_SHELL = Path.home() / ".local/bin/agy-clean-shell"
SPAWNER = Path("/run/orchestra-agy/spawner.sock")
TOOL_EXEC = Path("/run/orchestra-agy/tool-exec.sock")
KILLSWITCH = Path("/run/orchestra-oauth-killswitch.ready")
MODEL = re.compile(
    r"(?:gemini-4-(?:neon|hydrogen|carbon|argon)-(?:low|medium|high)"
    r"|gemini-helium-(?:low|medium|high)"
    r"|gemini-3\.8-flash-(?:low|medium|high)"
    r"|gemini-pro-orchestrator(?:-neon|-g1-pro|-argon)?"
    r"|claude-(?:sonnet|opus)-5-5-(?:low|medium|high)"
    r"|gpt-oss-120b-medium)"
)


class AcpMuxQuotaStop(AcpSessionError):
    def __init__(self, window: str):
        super().__init__("ACP quota hard stop")
        self.window = window


class _MuxRpcError(AcpSessionError):
    def __init__(self, message: str, *, code: str = "refused", submission: str = "none"):
        super().__init__(message)
        self.code = code
        self.submission = submission


def _home_key(home: Path) -> Path:
    return Path(home).resolve()


_epoch_cache: dict[Path, tuple[str, float, object, Path]] = {}


def _cached_profile_epoch(home: Path, *, force: bool = False) -> str:
    from app import db as _db
    key = _home_key(home)
    db_path = Path(_db.DB_PATH).resolve()
    now = time.monotonic()
    if not force:
        cached = _epoch_cache.get(key)
        if cached is not None:
            epoch, fetched_at, fn_ref, cached_db = cached
            if (
                fn_ref is profile_epoch
                and cached_db == db_path
                and (now - fetched_at) < _EPOCH_CACHE_TTL
            ):
                return epoch
    epoch = profile_epoch(home)
    _epoch_cache[key] = (epoch, now, profile_epoch, db_path)
    return epoch


def _get_peer_pid(writer) -> int | None:
    try:
        sock = writer.get_extra_info("socket")
        if sock is None:
            return None
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, _, _ = struct.unpack("3i", credentials)
        return pid if pid > 0 else None
    except (OSError, AttributeError, struct.error, TypeError):
        return None


def _sink_still_active_trusted(sink: "Connection", home: Path, mux: "AcpMux | None") -> bool:
    if sink._peer_gone():
        return False
    pid = sink.peer_pid
    if pid is not None and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    authenticate = mux.peer_auth if mux is not None else _trusted_peer
    try:
        return authenticate(sink.writer, home) == "orchestra"
    except Exception:
        return False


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


async def _check_egress_for_policy(policy: ProfilePolicy) -> None:
    if policy.enforce_oauth_egress:
        await _egress()
    else:
        await verify_relay_boundary(policy)


def _check_provider_enabled(policy: ProfilePolicy) -> None:
    from app.models import is_provider_disabled

    if is_provider_disabled(policy.provider_name):
        label = "Hub" if policy.provider_name == "hub" else "Antigravity"
        raise AcpSessionError(f"{label} provider is disabled")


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
        if env and (not re.fullmatch(r"kesha(?:_[0-9a-f]{8})?", name)
                    or Path(command).name not in ("python", "python3")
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


def _model_request(model, effort, *, hub_relay=False):
    from app.models import ANTIGRAVITY_RAW_MODELS, HUB_NEON_XHIGH

    if hub_relay and model == HUB_NEON_XHIGH and effort in (None, "xhigh"):
        return model, "xhigh"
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


def _ensure_acp_worker_isolation(owner) -> bool:
    """Defense-in-depth placement of an in-process ACP daemon into `agents/workers`."""
    proc = getattr(owner, "process", None)
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0 or getattr(proc, "returncode", None) is not None:
        return False
    from app.agent_cgroups import move_pid_to_worker_cgroup
    return move_pid_to_worker_cgroup(pid)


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
_standalone_last_activity_ts: float = 0.0


def _record_activity(*, standalone: bool) -> None:
    global _standalone_last_activity_ts
    if standalone:
        # Standalone mux keeps activity in memory and never writes kv_set into orchestra.db.
        _standalone_last_activity_ts = time.time()
        return
    record_provider_activity("antigravity")


def _store_standalone_quota(weekly, short, observed: float, *, generation=None) -> None:
    """Update in-memory standalone quota cache without writing to orchestra.db."""
    from app.backend_antigravity import standalone_quota_cache
    if observed <= standalone_quota_cache.get("ts", 0.0):
        return
    if not any(v is not None for v in (*(weekly or {}).values(), *(short or {}).values())):
        return
    standalone_quota_cache.update(
        data=weekly,
        five_hour=short,
        ts=observed,
        failed_at=0.0,
        generation=generation,
    )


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
                _store_standalone_quota(*result, time.time())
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


_ACP_MUX_SQLITE_BUSY_TIMEOUT_MS = 30000


def _open_acp_mux_sqlite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=_ACP_MUX_SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    try:
        conn.execute(f"PRAGMA busy_timeout={_ACP_MUX_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode=WAL")
    except BaseException:
        conn.close()
        raise
    return conn


def _reserve_turn(home, event_id, origin, *, owner, sid):
    path = home / ".acp-mux-wakes.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    conn = _open_acp_mux_sqlite(path)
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
    return _open_acp_mux_sqlite(path)


def _ensure_steps_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS steps (
        epoch TEXT NOT NULL, sid TEXT NOT NULL, app_sid TEXT NOT NULL,
        logical_id TEXT NOT NULL, step_id TEXT NOT NULL, generation TEXT NOT NULL,
        terminal INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (epoch, app_sid, step_id)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS unsettled ON steps (epoch, sid) WHERE terminal=0")
    db.execute("""CREATE TABLE IF NOT EXISTS mux_session_state (
        home TEXT NOT NULL, session_id TEXT NOT NULL, last_turn_at REAL NOT NULL,
        last_used INTEGER, model TEXT NOT NULL, PRIMARY KEY (home, session_id)
    )""")


def _session_state(home, sid, *, completed=None, clear=False):
    """Read or update optional cache history independently of step admission."""
    if home is None or not sid:
        return None
    try:
        key = (str(_home_key(home)), sid)
        with closing(_step_ledger(home)) as db, db:
            # Optional history must not spend the admission ledger's entire lock timeout.
            db.execute("PRAGMA busy_timeout=100")
            _ensure_steps_schema(db)
            if clear:
                db.execute("DELETE FROM mux_session_state WHERE home=? AND session_id=?", key)
                return None
            if completed is not None:
                db.execute("BEGIN IMMEDIATE")
            prior = db.execute("""SELECT last_turn_at,last_used FROM mux_session_state
                                  WHERE home=? AND session_id=?""", key).fetchone()
            if completed is not None:
                db.execute("""INSERT INTO mux_session_state(home,session_id,last_turn_at,last_used,model)
                    VALUES (?,?,?,?,?) ON CONFLICT(home,session_id) DO UPDATE SET
                    last_turn_at=excluded.last_turn_at, last_used=COALESCE(excluded.last_used,last_used),
                    model=excluded.model""", (*key, *completed))
            return prior
    except (OSError, sqlite3.Error, OverflowError) as exc:
        logger.warning("ACP cache history unavailable (%s)", type(exc).__name__)
    return None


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
        response = await handler.permission(params, native_rpc_id=rpc_id)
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
_runs: dict[tuple[Path, str], "StepRun"] = {}
_mux_turn_gen: int = 0


def _mergeable_text_chunk(update: dict) -> tuple[str, str] | None:
    kind = update.get("sessionUpdate")
    if kind not in ("agent_message_chunk", "agent_thought_chunk"):
        return None
    content = update.get("content")
    if not isinstance(content, dict) or content.get("type") != "text":
        return None
    text = content.get("text")
    if not isinstance(text, str):
        return None
    if set(update) != {"sessionUpdate", "content"} or set(content) != {"type", "text"}:
        return None
    return kind, text


def _entry_size(update: dict) -> int:
    return len(json.dumps(update, ensure_ascii=False).encode("utf-8"))


@dataclass
class SeqEntry:
    seq: int
    seq_end: int
    update: dict
    size_bytes: int


@dataclass
class PendingPermission:
    request_key: str
    native_rpc_id: object
    params: dict
    options: list[dict]
    deadline: float
    epoch: str
    future: asyncio.Future
    expiry_task: asyncio.Task | None = None
    active_rpc_id: str | None = None


def _schedule_idle_release(owner, sid: str, generation: str) -> None:
    if owner is None or not sid or generation is None:
        return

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


def _begin_accounting(state, params):
    state.turn_started_ts = time.time()
    state.client_last_turn_at = _cumulative_value(params.get("lastTurnAt"), integer=False)
    state.usage_steps = []
    state.turn_context_limit = None
    state.quota_turn = _QuotaTurn(
        state.turn_model if state.policy.publish_quota else None, standalone=state.standalone,
    )


def _observe_context(state, update):
    _observe_usage_step(state.usage_steps, update.get("used"))
    if state.usage_steps:
        state.turn_context_used = state.usage_steps[-1]
    state.turn_context_limit = _cumulative_value(update.get("size")) or state.turn_context_limit


def _compute_accounting(state, result, *, reported=None):
    """Report deltas for this native step. A resumed unknown baseline stays unknown."""
    sid, owner = state.session_id, state.owner
    from app.backend_antigravity import (
        ANTIGRAVITY_CACHE_TTL_SEC, _acp_counter_delta, _acp_reasoning_tokens,
        _antigravity_cost, _cache_warm, _estimated_reasoning_tokens, estimate_antigravity_turn_usage,
    )
    from app.models import ANTIGRAVITY_CONTEXT_LENGTHS

    now_ts = time.time()
    started = getattr(state, "turn_started_ts", now_ts)
    model = getattr(state, "turn_model", "") or ""
    home = getattr(state, "home", None)
    steps = list(getattr(state, "usage_steps", ()))
    _observe_usage_step(steps, getattr(state, "turn_context_used", None))
    completed = (now_ts, steps[-1] if steps else None, model)
    previous_at, previous_used = _session_state(home, sid, completed=completed) or (None, None)
    last_turn_map = getattr(owner, "session_last_turn_at", None)
    last_turn_at = last_turn_map.get(sid) if isinstance(last_turn_map, dict) else None
    if last_turn_at is None:
        last_turn_at = previous_at
    if last_turn_at is None and getattr(state, "last_session_id", sid) == sid:
        last_turn_at = getattr(state, "last_turn_at", None)
    if last_turn_at is None:
        client_at = getattr(state, "client_last_turn_at", None)
        if client_at is not None and client_at <= started:
            last_turn_at = client_at

    usage = _acp_usage_snapshot(result, state.reported_usage) or {}
    values = {key: value for key in ("input_tokens", "output_tokens", "cache_read_tokens")
              if (value := _cumulative_value(usage.get(key))) is not None}
    reasoning = _acp_reasoning_tokens(usage)
    if reasoning is not None:
        values["thinking_tokens"] = reasoning
    for key in ("duration_seconds", "num_turns"):
        if (value := _cumulative_value(result.get(key), integer=key != "duration_seconds")) is not None:
            values[key] = value
    baseline = owner.usage_totals.get(sid)
    accounting, totals = _acp_counter_delta(values, baseline)
    if values or baseline is not None:
        owner.usage_totals[sid] = totals
    cost = state.reported_cost
    if cost is not None:
        previous = owner.cost_totals.get(sid)
        if previous is not None:
            accounting["cost_usd"] = round(cost - previous if cost >= previous else cost, 6)
        owner.cost_totals[sid] = cost
    else:
        owner.cost_totals.pop(sid, None)
    if reported is None:
        reported = {}
    reported.update(accounting)
    if "thinking_tokens" in accounting:
        accounting["reasoning_tokens"] = accounting.pop("thinking_tokens")
    thinking_chars = int(getattr(state, "turn_thinking_chars", 0) or 0)
    accounting.setdefault("reasoning_tokens", _estimated_reasoning_tokens(thinking_chars))
    limit = getattr(state, "turn_context_limit", None) or ANTIGRAVITY_CONTEXT_LENGTHS.get(model, 128_000)
    tools = int(getattr(state, "turn_tool_calls", 0) or 0)
    quota = getattr(state, "quota_turn", None) or _QuotaTurn(None)
    complete = "input_tokens" in reported and "output_tokens" in reported
    accounting.update(
        accuracy="reported" if complete else "unknown", reported=reported,
        warm_cache=_cache_warm(last_turn_at, started),
        api_calls=reported.get("num_turns") or max(len(steps), tools + 1),
        context_tokens=steps[-1] if steps else None, usage_steps=steps,
        context_reset=_context_reset(sid, previous_used, steps, limit),
        **quota.deltas(),
    )
    if complete:
        if "cost_usd" not in accounting:
            cost = _antigravity_cost(model, reported["input_tokens"], reported.get("cache_read_tokens", 0),
                                     reported["output_tokens"])
            if cost is not None:
                accounting["cost_usd"] = cost
    else:
        est = estimate_antigravity_turn_usage(
            model, context_tokens=accounting["context_tokens"], usage_steps=steps,
            tool_calls=tools, output_chars=int(getattr(state, "turn_output_chars", 0) or 0),
            thinking_chars=thinking_chars, last_turn_at=last_turn_at, now=started,
        )
        if est is not None:
            for key in ("input_tokens", "cache_read_tokens", "output_tokens", "cost_usd"):
                accounting.setdefault(key, est[key])
            accounting["accuracy"] = est["accuracy"]
    state.last_session_id = sid
    state.last_turn_at = now_ts
    if sid and owner is not None:
        if last_turn_map is None:
            try:
                owner.session_last_turn_at = last_turn_map = {}
            except (AttributeError, TypeError):
                pass
        if isinstance(last_turn_map, dict):
            last_turn_map[sid] = now_ts
            if len(last_turn_map) > 256:
                for cached_sid, ts in list(last_turn_map.items()):
                    if cached_sid != sid and (ts is None or now_ts - float(ts) >= ANTIGRAVITY_CACHE_TTL_SEC):
                        del last_turn_map[cached_sid]
    return accounting


@asynccontextmanager
async def _v2_turn_slot(owner, run):
    """Reserve at least one slot for Kesha v1 whenever ANTIGRAVITY_MAX_CONCURRENT_TURNS is set."""
    max_turns = getattr(owner, "max_concurrent_turns", 0) or 0
    sem = None
    if max_turns == 1:
        raise AcpSessionError("ACP prompt capacity reserved for v1")
    if max_turns >= 2:
        sem = getattr(owner, "_mux_v2_turn_semaphore", None)
        if sem is None or getattr(owner, "_mux_v2_turn_limit", None) != max_turns - 1:
            sem = asyncio.Semaphore(max_turns - 1)
            owner._mux_v2_turn_semaphore = sem
            owner._mux_v2_turn_limit = max_turns - 1
        try:
            async with asyncio.timeout(owner.prompt_max_timeout):
                await sem.acquire()
        except TimeoutError:
            raise AcpSessionError("ACP prompt capacity busy/uncertain; no submission") from None
    try:
        async with owner.turn_slot(run) as authorize_grant:
            yield authorize_grant
    finally:
        if sem is not None:
            sem.release()


def _enforce_global_detached_cap() -> None:
    detached = [run for run in _runs.values() if run.sink is None and run.log]
    total = sum(run.log_bytes for run in detached)
    if total <= GLOBAL_DETACHED_BYTES:
        return
    detached.sort(key=lambda r: (r.detached_at if r.detached_at is not None else r.started_mono, r.started_mono))
    for run in detached:
        while total > GLOBAL_DETACHED_BYTES and run.log:
            evicted = run.log.pop(0)
            run.log_bytes -= evicted.size_bytes
            total -= evicted.size_bytes
            run.has_gap = True
        if total <= GLOBAL_DETACHED_BYTES:
            break


def _grant_active(home: Path, app_sid: str, token: str | None, *, proof_verified: bool = False) -> bool:
    if not app_sid:
        return False
    run = _runs.get((_home_key(home), app_sid))
    if run is None or run.terminal is not None or run.retiring or not run.grant_token:
        return False
    live = run.sink is not None and not run.sink._peer_gone()
    in_grace = (
        run.sink is None
        and run.grace_until is not None
        and time.monotonic() < run.grace_until
    )
    if not (live or in_grace):
        return False
    owner = run.owner
    if not (
        run.lease_current()
        and run.session_id not in owner.uncertain_sessions
        and owner.active_orchestra_mcp_sessions.get(app_sid) == run.grant_token
    ):
        return False
    if isinstance(token, str) and token:
        if not token.isascii():
            return False
        if hmac.compare_digest(run.grant_token, token):
            return True
    # Legacy proof is never valid while detached.
    return run.allow_legacy_proof and proof_verified and live


class StepRun:
    """In-flight or terminal-unacked v2 prompt step that can outlive socket disconnect."""

    def __init__(
        self,
        *,
        home: Path,
        raw_home: Path,
        app_session_id: str,
        session_id: str,
        logical_turn_id: str,
        step_id: str,
        origin: str,
        model: str,
        effort: str | None,
        steered: bool,
        owner,
        lease_epoch: str,
        prompt_generation: str,
        grant_token: str,
        allow_legacy_proof: bool,
        mux: "AcpMux | None",
        standalone: bool,
        sink: "Connection",
        sink_rpc_id,
        sink_wants_seq: bool,
        ready_to_write: bool,
        detach_grace_s: float,
        tool_settle_seconds: float,
        last_turn_at: float | None,
        audio_allowed: bool,
        unsettled_step: bool = False,
        policy: ProfilePolicy | None = None,
    ):
        self.version = 2
        self.policy = policy or oauth_policy()
        self.home = _home_key(home)
        self.raw_home = raw_home
        self.app_session_id = app_session_id
        self.owner_id = app_session_id
        self.session_id = session_id
        self.logical_turn_id = logical_turn_id
        self.step_id = step_id
        self.origin = origin
        self.model = model
        self.effort = effort
        self.steered = steered
        self.owner = owner
        self.lease_epoch = lease_epoch
        self.prompt_generation = prompt_generation
        self.grant_token = grant_token
        self.mcp_revision = sink.mcp_revision
        self.allow_legacy_proof = allow_legacy_proof
        self.mux = mux
        self.standalone = standalone
        self.sink: "Connection | None" = sink
        self.sink_rpc_id = sink_rpc_id
        self.sink_wants_seq = sink_wants_seq
        self.sink_attached_via_attach = False
        self.ready_to_write = ready_to_write
        self.detach_grace_s = detach_grace_s
        self.tool_settle_seconds = tool_settle_seconds
        self.last_turn_at = last_turn_at
        self.audio_allowed = audio_allowed
        self.unsettled_step = unsettled_step

        self.task: asyncio.Task | None = None
        self.submitted = asyncio.Event()
        self.intent = False
        self.ready_to_write_passed = False
        # A Stop. A soft cancel for a queued steer is tracked apart from it: that
        # one never revokes permissions and never stands in for a later Stop.
        self.cancel_requested = False
        self.cancel_sent = False
        self.soft_cancel = False
        self.executing = False
        self.tool_settle_at = 0.0
        self.started_mono = time.monotonic()
        self.usage_steps = []
        self.turn_context_limit = None
        self.quota_turn = None
        self.reported_usage: dict = {}
        self.reported_cost: float | None = None
        self.turn_model = model
        self.turn_context_used: int | None = None
        self.turn_output_chars = 0
        self.turn_thinking_chars = 0
        self.turn_tool_calls = 0

        self.detached_at: float | None = None
        self.grace_until: float | None = None
        self.grace_timer: asyncio.Task | None = None
        self.retiring = False
        self.retirement_task: asyncio.Task | None = None

        self.seq = 0
        self.log: list[SeqEntry] = []
        self.log_bytes = 0
        self.has_gap = False
        self.acked_seq = 0
        self.acked = False

        self.pending_permissions: dict[str, PendingPermission] = {}
        self.terminal: dict | None = None
        self.terminal_at: float | None = None
        self.terminal_delivered = False
        self.log_gc_timer: asyncio.Task | None = None
        self.terminal_gc_timer: asyncio.Task | None = None

    @property
    def step_dict(self) -> dict[str, str]:
        return {"logicalTurnId": self.logical_turn_id, "stepId": self.step_id}

    def lease_current(self) -> bool:
        owner = self.owner
        if owner is None or owner.failure:
            return False
        lease = owner.mux_leases.get(self.session_id)
        if lease is not self and (self.sink is None or lease is not self.sink):
            return False
        return (
            self.prompt_generation == owner.transport_generation
            and self.lease_epoch == owner.epoch == _cached_profile_epoch(self.raw_home)
        )

    def revoke_grant(self) -> None:
        owner = self.owner
        if (
            owner
            and self.grant_token
            and owner.mux_leases.get(self.session_id) in (self, self.sink)
            and self.prompt_generation == owner.transport_generation
            and owner.active_orchestra_mcp_sessions.get(self.app_session_id) == self.grant_token
        ):
            owner.active_orchestra_mcp_sessions[self.app_session_id] = ""

    def cancel_pending_permissions(self) -> None:
        for perm in list(self.pending_permissions.values()):
            if perm.expiry_task is not None and not perm.expiry_task.done():
                perm.expiry_task.cancel()
            if not perm.future.done():
                perm.future.set_result(_PERMISSION_CANCELLED)

    def cleanup_timers(self) -> None:
        for timer_attr in ("grace_timer", "log_gc_timer", "terminal_gc_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None and not timer.done():
                timer.cancel()
            setattr(self, timer_attr, None)

    def _buffer_enabled(self) -> bool:
        return self.detach_grace_s > 0.0 or self.sink_wants_seq or self.sink is None

    def _append_log(self, update: dict) -> SeqEntry:
        self.seq += 1
        entry = SeqEntry(
            seq=self.seq,
            seq_end=self.seq,
            update=update,
            size_bytes=_entry_size(update),
        )
        if not self._buffer_enabled():
            return entry
        self.log.append(entry)
        self.log_bytes += entry.size_bytes
        if self.log_bytes > RUN_SOFT_BYTES:
            self._soft_merge_log()
        if self.log_bytes > RUN_HARD_BYTES:
            while self.log and self.log_bytes > RUN_HARD_BYTES:
                evicted = self.log.pop(0)
                self.log_bytes -= evicted.size_bytes
                self.has_gap = True
        if self.sink is None:
            _enforce_global_detached_cap()
        return entry

    def _soft_merge_log(self) -> None:
        if len(self.log) < 2:
            return
        merged: list[SeqEntry] = []
        total = 0
        for cur in self.log:
            cur_merge = _mergeable_text_chunk(cur.update)
            if merged and cur_merge is not None:
                prev = merged[-1]
                prev_merge = _mergeable_text_chunk(prev.update)
                if prev_merge is not None and prev_merge[0] == cur_merge[0]:
                    combined_update = {
                        "sessionUpdate": prev_merge[0],
                        "content": {"type": "text", "text": prev_merge[1] + cur_merge[1]},
                    }
                    new_size = _entry_size(combined_update)
                    total -= prev.size_bytes
                    merged[-1] = SeqEntry(
                        seq=prev.seq,
                        seq_end=cur.seq_end,
                        update=combined_update,
                        size_bytes=new_size,
                    )
                    total += new_size
                    continue
            merged.append(cur)
            total += cur.size_bytes
        self.log = merged
        self.log_bytes = total

    def on_update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind in EXECUTION_UPDATES and self.ready_to_write_passed:
            self.executing = True
        if kind == "agent_thought_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str):
                self.turn_thinking_chars += len(text)
        elif kind == "agent_message_chunk":
            text = (update.get("content") or {}).get("text")
            if isinstance(text, str):
                self.turn_output_chars += len(text)
        elif kind in {"tool_call", "tool_call_update"}:
            self.tool_settle_at = asyncio.get_running_loop().time() + self.tool_settle_seconds
            if kind == "tool_call":
                self.turn_tool_calls += 1
        if kind == "usage_update":
            _observe_context(self, update)
            usage = update.get("usage")
            if isinstance(usage, dict):
                self.reported_usage = _acp_usage_snapshot(update, self.reported_usage)
            quota = update.get("quota")
            if isinstance(quota, dict) and self.policy.publish_quota:
                try:
                    from app.backend_antigravity import (
                        _publish_quota,
                        canonical_profile,
                        normalize_antigravity_five_hour_quota,
                        normalize_antigravity_quota,
                    )
                    if self.raw_home == canonical_profile():
                        weekly = normalize_antigravity_quota(quota)
                        short = normalize_antigravity_five_hour_quota(quota)
                        if any(v is not None for v in (*weekly.values(), *short.values())):
                            epoch = getattr(self.owner, "epoch", "") or ""
                            if self.standalone:
                                _store_standalone_quota(weekly, short, time.time(), generation=epoch)
                            else:
                                _publish_quota(weekly, time.time(), epoch, short)
                except Exception as exc:
                    logger.debug("ACP mux quota publish skipped (%s)", type(exc).__name__)
            cost = update.get("cost")
            if isinstance(cost, dict) and cost.get("currency") == "USD":
                amount = _cumulative_value(cost.get("amount"), integer=False)
                if amount is not None:
                    self.reported_cost = amount

        entry = self._append_log(update)
        sink = self.sink
        if sink is not None and not sink._peer_gone():
            params = {"sessionId": self.session_id, **self.step_dict, "update": update}
            if self.sink_wants_seq:
                params["seq"] = entry.seq
                if entry.seq_end != entry.seq:
                    params["seqEnd"] = entry.seq_end
            sink.send({"method": "session/update", "params": params})

    def prompt_written(self) -> None:
        self.submitted.set()
        sink = self.sink
        if sink is not None and not sink._peer_gone():
            sink.submitted.set()
            sink.send({
                "method": "session/submitted",
                "params": {"sessionId": self.session_id, **self.step_dict},
            })
        if self.cancel_requested or self.retiring or (
            self.sink is None and self.detached_at is None
        ):
            asyncio.create_task(self.cancel())

    async def cancel(self) -> None:
        if (
            self.task is None
            or self.task.done()
            or self.cancel_sent
            or not self.submitted.is_set()
            or self.owner.transport_generation != self.prompt_generation
        ):
            return
        self.cancel_sent = True
        if self.sink is not None:
            self.sink.cancel_sent = True
        try:
            await asyncio.wait_for(
                self.owner.notify("session/cancel", {"sessionId": self.session_id}), 2
            )
        except (TimeoutError, AcpError, OSError):
            self.cancel_sent = False
            if self.sink is not None:
                self.sink.cancel_sent = False
            logger.warning("ACP mux cancel could not be written")

    def _dispatch_permission_to_sink(self, perm: PendingPermission, sink: "Connection") -> None:
        if perm.future.done() or sink._peer_gone():
            return
        if perm.deadline <= time.time():
            if not perm.future.done():
                perm.future.set_result(_PERMISSION_CANCELLED)
            return
        rpc_id = uuid.uuid4().hex
        perm.active_rpc_id = rpc_id
        wire_future = asyncio.get_running_loop().create_future()
        sink.pending[rpc_id] = ("session/request_permission", wire_future)
        sink.send({
            "method": "session/request_permission",
            "id": rpc_id,
            "params": {**perm.params, "requestId": rpc_id},
        })

        def _on_sink_reply(done_fut):
            sink.pending.pop(rpc_id, None)
            if perm.active_rpc_id == rpc_id:
                perm.active_rpc_id = None
            if perm.future.done() or done_fut.cancelled():
                return
            if self.sink is not sink:
                return
            try:
                answer = done_fut.result()
            except Exception:
                answer = {}
            if not isinstance(answer, dict):
                answer = {}
            option = answer.get("optionId")
            if (
                not self.cancel_requested
                and not self.retiring
                and _grant_active(self.home, self.app_session_id, self.grant_token)
                and isinstance(option, str)
                and any(option == o["optionId"] for o in perm.options)
                and answer.get("epoch", self.lease_epoch) == self.lease_epoch
                and perm.deadline > time.time()
            ):
                perm.future.set_result({"outcome": {"outcome": "selected", "optionId": option}})
            else:
                perm.future.set_result(_PERMISSION_CANCELLED)

        wire_future.add_done_callback(_on_sink_reply)

    async def permission(self, params, *, native_rpc_id=None):
        from app.native_requests import validate_payload

        try:
            parsed = validate_payload(params)
            if self.cancel_requested or self.retiring or not _grant_active(
                self.home, self.app_session_id, self.grant_token
            ):
                return _PERMISSION_CANCELLED
            options = parsed["options"]
            timeout = PERMISSION_TIMEOUT_S
            deadline = time.time() + timeout
            rpc_tag = native_rpc_id if native_rpc_id is not None else uuid.uuid4().hex
            request_key = f"{self.step_id}:{rpc_tag}"
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            payload = {
                **params,
                **self.step_dict,
                "sessionId": self.session_id,
                "options": options,
                "epoch": self.lease_epoch,
                "deadline": deadline,
                "requestKey": request_key,
            }
            perm = PendingPermission(
                request_key=request_key,
                native_rpc_id=native_rpc_id,
                params=payload,
                options=options,
                deadline=deadline,
                epoch=self.lease_epoch,
                future=future,
            )

            async def _expire():
                delay = max(0.0, perm.deadline - time.time())
                await asyncio.sleep(delay)
                if not perm.future.done():
                    perm.future.set_result(_PERMISSION_CANCELLED)

            perm.expiry_task = asyncio.create_task(_expire())
            self.pending_permissions[request_key] = perm
            try:
                sink = self.sink
                if sink is not None and not sink._peer_gone():
                    self._dispatch_permission_to_sink(perm, sink)
                return await perm.future
            finally:
                self.pending_permissions.pop(request_key, None)
                if perm.expiry_task is not None and not perm.expiry_task.done():
                    perm.expiry_task.cancel()
        except _FRAME_ERRORS:
            return _PERMISSION_CANCELLED

    def detach_sink(self, sink: "Connection") -> None:
        """Detach socket without cancelling the underlying native turn."""
        if self.sink is not sink:
            return
        if self.owner.mux_leases.get(self.session_id) is sink:
            self.owner.mux_leases[self.session_id] = self
        self.sink = None
        self.sink_rpc_id = None
        self.sink_attached_via_attach = False
        sink.active_run = None
        sink.prompt = None
        sink._cancel_callbacks()
        now = time.monotonic()
        self.detached_at = now
        self.grace_until = now + self.detach_grace_s
        if self.grace_timer is not None and not self.grace_timer.done():
            self.grace_timer.cancel()
        self.grace_timer = asyncio.create_task(self._grace_expiry_watchdog())
        _enforce_global_detached_cap()

    async def _grace_expiry_watchdog(self) -> None:
        try:
            delay = max(0.0, (self.grace_until or 0.0) - time.monotonic())
            await asyncio.sleep(delay)
            if self.sink is not None or self.terminal is not None or self.retiring:
                return
            if self.grace_until is not None and time.monotonic() < self.grace_until:
                return
            await self.expire_and_retire()
        except asyncio.CancelledError:
            return

    async def expire_and_retire(self) -> None:
        """Grace expired while detached: cancel once, revoke grant, and retire cleanly."""
        if self.retirement_task is None:
            self.retiring = True
            self.revoke_grant()
            self.cancel_pending_permissions()
            self.retirement_task = asyncio.create_task(self._finish_retiring_detached())
        await asyncio.shield(self.retirement_task)

    async def _finish_retiring_detached(self) -> None:
        try:
            if self.task is not None and not self.task.done():
                await self.cancel()
                if not self.cancel_requested:
                    await asyncio.wait({self.task}, timeout=3)
                if not self.task.done():
                    self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        finally:
            self.cleanup_timers()
            if self.owner.mux_leases.get(self.session_id) is self:
                self.owner.mux_leases.pop(self.session_id, None)
                if not self.owner.failure and self.prompt_generation == self.owner.transport_generation:
                    _schedule_idle_release(self.owner, self.session_id, self.prompt_generation)
            if _runs.get((self.home, self.app_session_id)) is self:
                _runs.pop((self.home, self.app_session_id), None)

    def _arm_post_terminal_gc(self) -> None:
        self.cleanup_timers()

        async def _gc_log():
            try:
                await asyncio.sleep(LOG_RETAIN_S)
                if not self.acked and self.log:
                    self.log.clear()
                    self.log_bytes = 0
                    self.has_gap = True
            except asyncio.CancelledError:
                return

        async def _gc_terminal():
            try:
                await asyncio.sleep(TERMINAL_RETAIN_S)
                if not self.acked and _runs.get((self.home, self.app_session_id)) is self:
                    self.cleanup_timers()
                    _runs.pop((self.home, self.app_session_id), None)
            except asyncio.CancelledError:
                return

        self.log_gc_timer = asyncio.create_task(_gc_log())
        self.terminal_gc_timer = asyncio.create_task(_gc_terminal())

    def summary(self) -> dict:
        if self.terminal is not None:
            state = "terminal"
            grace_rem = 0.0
        elif self.sink is None:
            state = "detached"
            grace_rem = round(max(0.0, (self.grace_until or 0.0) - time.monotonic()), 3)
        else:
            state = "attached"
            grace_rem = 0.0
        now = time.time()
        perms = [
            {
                "requestKey": p.request_key,
                "deadline": p.deadline,
                "epoch": p.epoch,
            }
            for p in self.pending_permissions.values()
            if not p.future.done() and p.deadline > now
        ]
        return {
            "appSessionId": self.app_session_id,
            "sessionId": self.session_id,
            "logicalTurnId": self.logical_turn_id,
            "stepId": self.step_id,
            "state": state,
            "lastSeq": self.seq,
            "hasGap": self.has_gap,
            "pendingPermissions": perms,
            "graceRemainingS": grace_rem,
            "instanceId": _INSTANCE_ID,
            **self.prompt_state(),
        }

    def prompt_state(self) -> dict:
        if self.terminal is not None:
            return {"executing": False, "openTools": []}
        state = self.owner.prompt_state(self.session_id)
        return {**state, "executing": self.executing or state["executing"]}

    def ack(self, through_seq: int | None) -> tuple[bool, bool]:
        """Acknowledge committed seq; release terminal run once fully acked."""
        if through_seq is None:
            effective = self.seq if self.terminal is not None else self.acked_seq
        else:
            effective = int(through_seq)
        if effective > self.acked_seq:
            self.acked_seq = effective
        if self.log and self.acked_seq > 0:
            kept = [entry for entry in self.log if entry.seq_end > self.acked_seq]
            if len(kept) != len(self.log):
                self.log = kept
                self.log_bytes = sum(e.size_bytes for e in kept)
        released = False
        if self.terminal is not None and self.acked_seq >= self.seq:
            self.acked = True
            self.cleanup_timers()
            if _runs.get((self.home, self.app_session_id)) is self:
                _runs.pop((self.home, self.app_session_id), None)
            released = True
        return True, released

    async def execute(self, params, model, effort):

        owner, sid = self.owner, self.session_id
        step = (self.app_session_id, self.logical_turn_id, self.step_id, self.prompt_generation)
        started = self.started_mono
        intent = False
        terminal = False
        permissions = None

        async def before_write():
            nonlocal intent
            sink = self.sink
            if self.ready_to_write and not self.cancel_requested:
                if sink is None or sink._peer_gone():
                    raise AcpSessionError("ACP caller disconnected before submission")
                answer = await sink._call_client("prompt/readyToWrite", {
                    "sessionId": sid, "epoch": self.lease_epoch, **self.step_dict,
                }, min(10, owner.request_timeout / 2))
                if answer.get("ready") is not True:
                    raise AcpSessionError("ACP client did not authorize submission")
            if (
                self.cancel_requested
                or self.retiring
                or not self.lease_current()
                or sink is None
                or sink._peer_gone()
            ):
                raise AcpSessionError("ACP step cancelled before submission")
            _record_step(self.raw_home, self.lease_epoch, sid, step)
            intent = self.intent = self.unsettled_step = True
            if self.sink is not None:
                self.sink.unsettled_step = True
            authorize_grant()
            self.ready_to_write_passed = True

        try:
            if self.policy.enforce_oauth_quota:
                await _check_quota(model, standalone=self.standalone)
            blocks = params.get("blocks")
            _validate_prompt(blocks)
            if not any(block["type"] == "text" and block["text"].strip() for block in blocks):
                raise AcpSessionError("ACP requires a nonempty text prompt")
            if not (model.startswith("gemini-") and self.audio_allowed):
                if any(block["type"] == "audio" for block in blocks):
                    raise AcpSessionError("ACP audio unavailable")
            async with owner.session_lock(sid), _v2_turn_slot(owner, self) as authorize_grant:
                if not self.lease_current() or sid in owner.uncertain_sessions or self.cancel_requested or self.retiring:
                    raise AcpSessionError("ACP session unavailable")
                if self.unsettled_step:
                    raise AcpSessionError("uncertain_session")
                _check_provider_enabled(self.policy)
                if owner.epoch != _cached_profile_epoch(self.raw_home):
                    raise AcpSessionError("ACP profile epoch changed")
                owner._check_settings()
                await _check_egress_for_policy(self.policy)
                self.model = await select_model(owner, sid, model, effort)
                self.effort = effort
                if self.sink is not None:
                    self.sink.model = self.model
                    self.sink.effort = effort
                owner.listeners[sid] = self.on_update
                permissions = _permission_dispatch(owner)
                permissions[sid] = self
                self.reported_usage, self.reported_cost = {}, None
                self.turn_model, self.turn_context_used = self.model, None
                self.turn_output_chars = self.turn_thinking_chars = self.turn_tool_calls = 0
                _begin_accounting(self, params)
                baseline_known = sid in owner.usage_totals
                if self.policy.publish_quota:
                    _record_activity(standalone=self.standalone)
                settle_dead = False
                cancelling = False
                try:
                    result = await request_prompt(
                        owner, {"sessionId": sid, "prompt": blocks}, relay=self.policy.is_hub_relay,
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
                    self.revoke_grant()
                    self.cancel_pending_permissions()
                    if intent and (terminal or settle_dead):
                        try:
                            _record_step(self.raw_home, self.lease_epoch, sid, step, terminal=True)
                            self.unsettled_step = False
                            if self.sink is not None:
                                self.sink.unsettled_step = False
                        except sqlite3.Error as sq_exc:
                            logger.warning(
                                "ACP mux run_v2_prompt failed reason=sqlite_error sid_hash=%s step_id=%s err=%s",
                                _sid_hash(sid), step[2], sq_exc,
                            )
                            if not cancelling:
                                raise
                    if self.policy.publish_quota:
                        _record_activity(standalone=self.standalone)
                timing = {"turn_duration_ms": max(1, round((time.monotonic() - started) * 1000)),
                          "duration_basis": "turn"}
                accounting = _compute_accounting(self, result)
                if self.sink is not None:
                    self.sink.last_turn_at = self.last_turn_at
                result_obj = {
                    "stopReason": result.get("stopReason"),
                    "usage": _acp_usage_snapshot(result, self.reported_usage) or {},
                    "accounting": {**accounting, "baselineKnown": baseline_known},
                    "timing": timing,
                }
                self.terminal = {"ok": True, "result": result_obj}
                self.terminal_at = time.monotonic()
                if self.grace_timer is not None and not self.grace_timer.done():
                    self.grace_timer.cancel()
                    self.grace_timer = None
                sink = self.sink
                if sink is not None and not sink._peer_gone():
                    if self.sink_attached_via_attach:
                        wire_result = {
                            **result_obj,
                            "state": "terminal",
                            "gap": self.has_gap,
                            "lastSeq": self.seq,
                        }
                    else:
                        wire_result = result_obj
                    sink.send({"id": self.sink_rpc_id, "result": wire_result})
                    self.terminal_delivered = True
                if self.retiring or (self.detach_grace_s == 0.0 and not self.sink_wants_seq):
                    if _runs.get((self.home, self.app_session_id)) is self:
                        _runs.pop((self.home, self.app_session_id), None)
                else:
                    self._arm_post_terminal_gc()
        except _FRAME_ERRORS as exc:
            if self.policy.is_hub_relay and isinstance(exc, AcpRelayOAuthError):
                await owner.recycle_relay_oauth(exc.generation)
            deadline_cancelled = (
                isinstance(exc, AcpCancelledAfterDeadline)
                or (getattr(exc, "terminal_confirmed", False) and not isinstance(exc, AcpRPCRejected))
            )
            code = ("quota_stop" if isinstance(exc, AcpMuxQuotaStop) or (
                        self.policy.is_hub_relay and isinstance(exc, AcpQuotaCooldownError)
                    ) else
                    "cancelled" if (self.cancel_requested and not intent) or deadline_cancelled else
                    "uncertain_session" if self.unsettled_step or str(exc) == "uncertain_session" else
                    "relay_oauth" if self.policy.is_hub_relay and isinstance(exc, AcpRelayOAuthError) else
                    "mcp_stale" if isinstance(exc, AcpMcpNotReady) and not intent else
                    "refused")
            submission = "written" if self.submitted.is_set() else "possible" if intent else "none"
            if deadline_cancelled:
                diag_reason = "deadline_cancelled"
            elif isinstance(exc, sqlite3.Error):
                diag_reason = "sqlite_error"
            elif isinstance(exc, AcpSessionError) and "cancellation unconfirmed" in str(exc):
                diag_reason = "cancel_unconfirmed"
            elif isinstance(exc, AcpError) and exc.stream_reason:
                diag_reason = exc.stream_reason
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
            err_obj = {"code": code, "phase": "prompt", "submission": submission}
            self.terminal = {"ok": False, "error": err_obj}
            self.terminal_at = time.monotonic()
            if self.grace_timer is not None and not self.grace_timer.done():
                self.grace_timer.cancel()
                self.grace_timer = None
            sink = self.sink
            if sink is not None and not sink._peer_gone():
                sink.send({"id": self.sink_rpc_id, "error": err_obj})
                self.terminal_delivered = True
            if self.retiring or not self.ready_to_write_passed or (self.detach_grace_s == 0.0 and not self.sink_wants_seq):
                if _runs.get((self.home, self.app_session_id)) is self:
                    _runs.pop((self.home, self.app_session_id), None)
            else:
                self._arm_post_terminal_gc()
        finally:
            if self.quota_turn:
                self.quota_turn.close()
            self.revoke_grant()
            self.cancel_pending_permissions()
            if owner.listeners.get(sid) == self.on_update:
                owner.listeners.pop(sid, None)
            if permissions is not None and permissions.get(sid) is self:
                permissions.pop(sid)
            if self.sink is None and owner.mux_leases.get(sid) is self:
                owner.mux_leases.pop(sid, None)
                if not owner.failure and self.prompt_generation == owner.transport_generation:
                    _schedule_idle_release(owner, sid, self.prompt_generation)


def _mux_prompts(home):
    key = _home_key(home)
    tasks = []
    seen = set()
    for run in list(_runs.values()):
        if run.home == key and run.task is not None and not run.task.done():
            tasks.append(run.task)
            seen.add(run.task)
    for conn in list(_active_mux_connections):
        prompt = getattr(conn, "prompt", None)
        if prompt is not None and not prompt.done() and _home_key(conn.home) == key and prompt not in seen:
            tasks.append(prompt)
            seen.add(prompt)
    return tasks


def active_mux_turns() -> list[str]:
    """Return labels for external ACP mux connections and detached runs with an active turn in flight."""
    active = []
    seen = set()
    for run in list(_runs.values()):
        if run.task is not None and not run.task.done():
            seen.add(run.task)
            origin = run.origin or "external"
            sid = run.session_id or ""
            suffix = hashlib.sha256(sid.encode()).hexdigest()[:8] if sid else "pending"
            active.append(f"acp-mux:{origin}:{suffix}")
    for conn in list(_active_mux_connections):
        prompt = getattr(conn, "prompt", None)
        if prompt is not None and not prompt.done() and prompt not in seen:
            seen.add(prompt)
            origin = getattr(conn, "origin", None) or "external"
            sid = getattr(conn, "session_id", None) or ""
            suffix = hashlib.sha256(sid.encode()).hexdigest()[:8] if sid else "pending"
            active.append(f"acp-mux:{origin}:{suffix}")
    return sorted(active)


def mux_turn_generation() -> int:
    """Monotonic counter bumped whenever an external ACP mux prompt turn starts."""
    return _mux_turn_gen


class Connection:
    def __init__(self, home, writer, *, fallback=False, mux=None, policy: ProfilePolicy | None = None):
        self.home = home
        self.writer = writer
        self.fallback = fallback
        self.mux = mux
        self.policy = policy or (mux.policy if mux is not None else oauth_policy())
        self.standalone = mux is not None and mux.standalone
        self.peer_role = None
        self.peer_pid: int | None = None
        self.version = 1
        self.minor = 0
        self.detach_grace_s = 0.0
        self.client_info: dict = {}
        self.app_session_id = ""
        self.grant_token = None
        self.mcp_revision = None
        self.expected_mcp_revision = None
        self.allow_legacy_proof = False
        self.lease_epoch = None
        self.step = {}
        self.unsettled_step = False
        self.cancel_requested = False
        self.soft_cancel = False
        self.write_intent = False
        self.ready_to_write = False
        self.setup = None
        self.owner = None
        self.session_id = None
        self.prompt = None
        self.active_run: StepRun | None = None
        self.model = None
        self.effort = None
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
        self.last_turn_at = None
        self.usage_steps = []
        self.turn_context_limit = None
        self.quota_turn = None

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
            _observe_context(self, update)
            usage = update.get("usage")
            if isinstance(usage, dict):
                self.reported_usage = _acp_usage_snapshot(update, self.reported_usage)
            quota = update.get("quota")
            if isinstance(quota, dict) and self.policy.publish_quota:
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
                                _store_standalone_quota(weekly, short, time.time(), generation=epoch)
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
        self._admit()
        if not self.policy.allow_kesha:
            raise AcpSessionError("ACP mux rejects Kesha v1 clients in this mode")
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
            if owner is None:
                await asyncio.to_thread(profile_epoch, self.home)
            await asyncio.to_thread(bind_session, owner or get_profile(self.home), sid, owner_id, resume=True)
        self.session_id, self.origin = sid, params["origin"]
        self.audio_allowed = bool(owner and not owner.failure
                                  and owner.capabilities.get("promptCapabilities", {}).get("audio") is True)
        return {"sessionId": sid, "audio": self.audio_allowed}

    async def attach(self):
        if self.fallback and external_acp_mux_enabled():
            raise AcpSessionError("Local ACP fallback is disabled in external mux mode")
        sid, owner_id = self.session_id, self.owner_id
        cwd = self.cwd
        if cached_profile(self.home) is None:
            # Profile construction is loop-affine, but first epoch creation can write.
            await asyncio.to_thread(profile_epoch, self.home)
        owner = self.owner = get_profile(self.home, relay_spec=self.policy.relay_spec)
        lock = owner.session_lock(sid) if self.version == 2 and sid is not None else nullcontext()
        async with lock, owner._setup_lock:
            if self.version == 2:
                self._check_v2_ready(owner)
                _attach_late_terminal_hook(owner)
            if sid is not None:
                await asyncio.to_thread(bind_session, owner, sid, owner_id, resume=True)
                if sid in owner.mux_leases:
                    raise AcpSessionError("ACP session busy")
            if self.version == 2:
                credential = await asyncio.to_thread(acp_mcp_credential, owner, sid, owner_id)
                servers, self.mcp_name = _orchestra_mcp_servers(
                    self.servers, owner_id, credential.token, replacement=credential.replacement,
                )
                if self.mcp_name is not None and not self.policy.is_hub_relay:
                    self.mcp_revision = orchestra_mcp_revision()
                if self.expected_mcp_revision is not None and self.expected_mcp_revision != self.mcp_revision:
                    raise _MuxRpcError("Local app and mux MCP sources differ", code="mcp_revision")
                if self.mcp_revision is not None:
                    await owner.refresh_orchestra_mcp(
                        self.mcp_revision, busy=owner.active_turn_count or bool(_mux_prompts(self.home)),
                    )
            else:
                credential = None
                servers = self.servers
            if sid is not None:
                dead_transport = bool(owner.failure) or (
                    owner.process is not None and owner.process.returncode is not None
                )
                if self.version == 2:
                    live_generation = None if dead_transport else owner.transport_generation
                    _record_step(self.home, owner.epoch, sid, generation=live_generation)
                if not dead_transport and sid in owner.uncertain_sessions:
                    raise AcpSessionError("uncertain_session")
            if self.policy.is_hub_relay:
                from app.backend_antigravity import _ensure_relay_profile
                _ensure_relay_profile(self.home)
            owner._check_settings()
            standalone = bool(self.mux and self.mux.standalone)
            owner._isolate_worker_cgroup = not standalone
            if self.fallback:
                executable = Path.home() / ".local/bin/agy.real"
                if executable.resolve() != Path("/usr/local/libexec/orchestra-agy-ipc.py"):
                    raise AcpError("ACP IPC executable unavailable")
                await owner.start(before_spawn=self._fallback_guard, executable=str(executable))
            else:
                await _check_egress_for_policy(self.policy)
                await owner.start()
            if not standalone:
                _ensure_acp_worker_isolation(owner)
            config_hash = mcp_config_hash(cwd, servers, revision=self.mcp_revision)
            status = "attached"
            if sid is None or sid not in owner.sessions or owner.mux_config_hashes.get(sid) != config_hash:
                native_params = native_session_params(cwd, servers, self.app_session_id if self.version == 2 else None)
                if sid is None:
                    status = "created"
                    result = await owner.request("session/new", native_params)
                    sid = result.get("sessionId")
                    if not isinstance(sid, str) or not sid or len(sid) > 256 or sid in owner.sessions:
                        raise AcpSessionError("ACP new session identity invalid")
                    await asyncio.to_thread(
                        bind_session, owner, sid, owner_id, require_unbound=True, mcp_credential=credential,
                    )
                    owner.usage_totals[sid] = dict.fromkeys(
                        ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens"), 0)
                    owner.usage_totals[sid].update(duration_seconds=0, num_turns=0)
                    _session_state(self.home, sid, clear=True)
                    self.last_turn_at = None
                    owner.cost_totals[sid] = 0.0
                    last_turn_map = getattr(owner, "session_last_turn_at", None)
                    if isinstance(last_turn_map, dict):
                        last_turn_map.pop(sid, None)
                else:
                    if (owner.capabilities.get("sessionCapabilities") or {}).get("resume") is None:
                        if self.expected_mcp_revision is not None:
                            raise _MuxRpcError("ACP resume unsupported", code="mcp_resume")
                        raise AcpSessionError("uncertain_session")
                    status = "resumed"
                    try:
                        result = await owner.request("session/resume", {**native_params, "sessionId": sid})
                    except AcpRPCRejected as error:
                        if error.code in (-32601, -32602):
                            if self.expected_mcp_revision is not None:
                                raise _MuxRpcError("ACP resume rejected", code="mcp_resume") from error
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
                    await asyncio.to_thread(acp_legacy_proof_available, owner, sid, owner_id)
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
        return _compute_accounting(self, result, reported=reported)

    def _v1_error(self, rpc_id, error, *, code="refused", submission="none", **fields):
        """v1 clients read the `error` text. `code` and `submission` are additions beside it."""
        self.send({"id": rpc_id, "error": error, "code": code, "submission": submission, **fields})

    async def run_prompt(self, rpc_id, params):
        sid, owner = self.session_id, self.owner
        started = time.monotonic()
        phase = "invalid_prompt"

        def timing():
            return {
                "turn_duration_ms": max(1, round((time.monotonic() - started) * 1000)),
                "duration_basis": "turn",
            }

        def send_error(error, code):
            submission = "written" if self.submitted.is_set() else "possible" if self.write_intent else "none"
            self._v1_error(rpc_id, error, code=code, submission=submission, accounting=timing())

        async def before_write():
            await self.before_prompt_write()
            self.write_intent = True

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
            phase = "refused"
            await self.before_prompt_write()
            _reserve_turn(self.home, event, params["origin"], owner=self.owner_id, sid=sid)
            if owner is None:
                phase = "startup_failed"
                await self.attach()
                sid, owner = self.session_id, self.owner
                phase = "refused"
            if not model.startswith("gemini-") or owner.capabilities.get("promptCapabilities", {}).get("audio") is not True:
                blocks = [block for block in blocks if block["type"] != "audio"]
            logger.info("ACP mux origin=%s model=%s sid_hash=%s", params["origin"], model,
                        hashlib.sha256(sid.encode()).hexdigest()[:12])
            async with owner.session_lock(sid), owner.turn_slot(self):
                if (sid in owner.uncertain_sessions or owner.failure
                        or owner.transport_generation != self.prompt_generation
                        or owner.epoch != _cached_profile_epoch(self.home)):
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
                _begin_accounting(self, params)
                _record_activity(standalone=self.standalone)
                try:
                    result = await request_prompt(
                        owner, {"sessionId": sid, "prompt": blocks}, relay=False,
                        before_write=before_write, on_written=self.prompt_written,
                    )
                finally:
                    _record_activity(standalone=self.standalone)
                self.send({"id": rpc_id, "result": {"stopReason": result.get("stopReason"),
                                                    "accounting": {**self.account(result), **timing()}}})
        except asyncio.CancelledError:
            if owner and self.submitted.is_set() and owner.transport_generation == self.prompt_generation:
                owner.uncertain_sessions.add(sid)
            if not self.disconnected:
                send_error("ACP turn interrupted", "interrupted")
            raise
        except Exception as exc:
            from app.antigravity_acp import AcpQuotaCooldownError
            from app.provider_safety import get_antigravity_cooldown

            if isinstance(exc, AcpQuotaCooldownError):
                send_error(str(exc), "quota_stop")
                return
            if isinstance(exc, AcpSessionError) and "антибан-стоп" in str(exc):
                send_error(str(exc), "quota_stop")
                return
            if (cd := get_antigravity_cooldown()) is not None:
                send_error(cd["message"], "quota_stop")
                return
            if isinstance(exc, AcpMuxQuotaStop):
                send_error(f"Antigravity: антибан-стоп по окну {exc.window}. Сработал порог 95% квоты.", "quota_stop")
                return
            if not isinstance(exc, AcpError):
                logger.error("ACP mux prompt failure (%s)", type(exc).__name__)
            uncertain = str(exc) == "uncertain_session" or bool(owner and sid in owner.uncertain_sessions)
            send_error("uncertain_session" if uncertain else "ACP turn refused or interrupted; no prompt replay",
                       "uncertain_session" if uncertain else phase)
        finally:
            if self.quota_turn:
                self.quota_turn.close()
                self.quota_turn = None
            if owner and owner.listeners.get(sid) == self.update:
                owner.listeners.pop(sid)
                owner.client_request_handlers.pop(sid, None)

    def _check_v2_ready(self, owner):
        _check_provider_enabled(self.policy)
        if owner.epoch != _cached_profile_epoch(self.home):
            raise AcpSessionError("ACP profile epoch changed")

    def _lease_current(self):
        owner = self.owner
        return bool(owner and owner.mux_leases.get(self.session_id) is self and not owner.failure
                    and self.prompt_generation == owner.transport_generation
                    and self.lease_epoch == owner.epoch == _cached_profile_epoch(self.home))

    def _require_lease(self, params):
        if params.get("sessionId") != self.session_id or not self._lease_current():
            raise AcpSessionError("ACP session is not attached to this connection")

    def _has_active_grant(self, app_sid, token, *, proof_verified=False):
        if self.version != 2 or not app_sid or self.app_session_id != app_sid:
            return False
        return _grant_active(self.home, app_sid, token, proof_verified=proof_verified)

    def _revoke_grant(self):
        if self.active_run is not None and self.active_run.sink is self:
            self.active_run.revoke_grant()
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
        home_key = _home_key(self.home)
        existing_run = _runs.get((home_key, app_sid))
        if existing_run is not None and existing_run.terminal is None and not existing_run.retiring:
            raise AcpSessionError("ACP application session unavailable")
        prior = [conn for conn in _active_mux_connections
                 if conn is not self and conn.app_session_id == app_sid and _home_key(conn.home) == home_key]
        if app_sid.startswith("kesha-mux:") or any(not conn._peer_gone() for conn in prior):
            raise AcpSessionError("ACP application session unavailable")
        sid = params.get("resumeSessionId")
        if sid is not None and (not isinstance(sid, str) or not sid or len(sid) > 256):
            raise AcpSessionError("Invalid ACP resume identity")
        model, effort = _model_request(params.get("model"), params.get("effort"), hub_relay=self.policy.is_hub_relay)
        cwd = Path(params["cwd"]).resolve(strict=True)
        if not cwd.is_dir():
            raise AcpSessionError("Invalid ACP working directory")
        revision = params.get("mcpRevision")
        if revision is not None and (
            self.policy.is_hub_relay or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision)
        ):
            raise _MuxRpcError("Invalid local MCP revision", code="mcp_revision")
        if revision is not None and revision != orchestra_mcp_revision():
            raise _MuxRpcError("Local app and mux MCP sources differ", code="mcp_revision")
        self.expected_mcp_revision = revision
        self.mcp_revision = None
        self.session_id, self.app_session_id = sid, app_sid
        self.owner_id, self.cwd, self.servers = app_sid, cwd, params.get("mcpServers", [])
        self.origin = "orchestra"
        try:
            for conn in prior:
                await conn._retire_v2()
            if self._peer_gone():
                raise AcpSessionError("ACP client disconnected before setup")
            if self.policy.enforce_oauth_quota:
                await _check_quota(model, standalone=self.standalone)
            status = await self.attach()
            self.lease_epoch = self.owner.epoch
            selected = await self._set_model(model, effort)
            caps = self.owner.capabilities
            self.audio_allowed = caps.get("promptCapabilities", {}).get("audio") is True
            result = {
                "sessionId": self.session_id, "model": selected["model"], "effort": selected["effort"],
                "capabilities": caps, "epoch": self.lease_epoch, "generation": self.prompt_generation,
                "status": status, "mcpGrantToken": self.grant_token, "mcpServerName": self.mcp_name,
                "promptMaxTimeout": self.owner.prompt_max_timeout,
            }
            if self.minor >= 1:
                result["detachEligible"] = bool(self.detach_grace_s > 0.0 and not self.allow_legacy_proof)
                result["allowLegacyProof"] = self.allow_legacy_proof
            if self.mcp_revision is not None:
                result["mcpRevision"] = self.mcp_revision
            return result
        except BaseException as exc:
            if self.policy.is_hub_relay and isinstance(exc, AcpRelayOAuthError):
                await self.owner.recycle_relay_oauth(exc.generation)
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
            await _check_egress_for_policy(self.policy)
            if not self._lease_current():
                raise AcpSessionError("ACP session unavailable")
            selected = await select_model(owner, sid, model, effort)
        self.model, self.effort = selected, effort
        return {"model": selected, "selectedModel": selected, "effort": effort}

    async def _close_v2(self, params):
        owner, sid = self.owner, self.session_id
        old_sid = params.get("sessionId")
        if old_sid != sid:
            # A compact ACK has a new lease. Only expedite the mux's own idle
            # cleanup for an unleased predecessor bound to this same app.
            if not self._lease_current() or not self.app_session_id or not isinstance(old_sid, str):
                raise AcpSessionError("ACP session is not attached to this connection")
            async with owner._setup_lock:
                if (not self._lease_current() or old_sid not in owner.mux_idle_tasks
                        or old_sid in owner.mux_leases or old_sid in owner.uncertain_sessions):
                    raise AcpSessionError("ACP session unavailable")
                await asyncio.to_thread(bind_session, owner, old_sid, self.app_session_id, resume=True)
                if (not self._lease_current() or old_sid not in owner.mux_idle_tasks
                        or old_sid in owner.mux_leases or old_sid in owner.uncertain_sessions):
                    raise AcpSessionError("ACP session unavailable")
                await owner.release_session(old_sid)
            return {}
        self._require_lease(params)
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

    async def permission(self, params, *, native_rpc_id=None):
        if self.active_run is not None:
            return await self.active_run.permission(params, native_rpc_id=native_rpc_id)
        return _PERMISSION_CANCELLED

    def _v2_error(self, rpc_id, phase, *, code="refused", submission="none"):
        self.send({"id": rpc_id, "error": {"code": code, "phase": phase, "submission": submission}})

    def _start_prompt(self, coroutine):
        global _mux_turn_gen
        _mux_turn_gen += 1
        self.submitted.clear()
        self.write_intent = False
        self.cancel_sent = False
        self.cancel_requested = False
        self.tool_settle_at = 0.0
        self.prompt = asyncio.create_task(coroutine)

    def _start_run_prompt(self, run: StepRun, params, model, effort):
        global _mux_turn_gen
        _mux_turn_gen += 1
        self.submitted.clear()
        self.cancel_sent = False
        self.cancel_requested = False
        self.soft_cancel = False
        self.tool_settle_at = 0.0
        self.active_run = run
        run.task = asyncio.create_task(run.execute(params, model, effort))
        self.prompt = run.task

    def _can_detach_active_run(self) -> bool:
        run = self.active_run
        return bool(
            self.version == 2
            and self.detach_grace_s > 0.0
            and run is not None
            and run.sink is self
            and run.terminal is None
            and run.ready_to_write_passed
            and not run.allow_legacy_proof
            and not run.cancel_requested
            and not run.retiring
            and not (self.mux is not None and self.mux.draining)
        )

    def _admit(self):
        if self.mux is not None and self.mux.draining:
            raise _MuxRpcError("ACP mux is draining", code="draining")

    async def _v2_setup(self, rpc_id, method, operation):
        try:
            result = await operation
            self.send({"id": rpc_id, "result": result})
        except _FRAME_ERRORS as exc:
            logger.warning("ACP mux %s refused (%s): %s", method, type(exc).__name__, exc)
            code = (exc.code if isinstance(exc, _MuxRpcError) else
                    "mcp_busy" if isinstance(exc, AcpMcpRefreshBusy) else
                    "quota_stop" if isinstance(exc, AcpMuxQuotaStop) else
                    "relay_oauth" if self.policy.is_hub_relay and isinstance(exc, AcpRelayOAuthError) else
                    "uncertain_session" if str(exc) == "uncertain_session" else "refused")
            self._v2_error(rpc_id, method, code=code)

    async def _attach_v2_run(self, rpc_id, params):
        app_sid = _identity(params.get("appSessionId"))
        step_id = _identity(params.get("stepId"))
        session_id = params.get("sessionId")
        if session_id is not None and (not isinstance(session_id, str) or not session_id or len(session_id) > 256):
            raise AcpSessionError("Invalid ACP session identity")
        after_seq = params.get("afterSeq", 0)
        if type(after_seq) is not int or after_seq < 0:
            raise AcpSessionError("Invalid ACP afterSeq")
        if (self.owner is not None
                or (self.prompt is not None and not self.prompt.done())
                or (self.setup is not None and not self.setup.done())):
            raise _MuxRpcError("ACP connection already bound", code="busy")
        home_key = _home_key(self.home)
        run = _runs.get((home_key, app_sid))
        if (
            run is None
            or run.retiring
            or run.acked
            or run.step_id != step_id
            or (session_id is not None and run.session_id != session_id)
        ):
            raise _MuxRpcError("ACP step not found", code="unknown_step")

        # Preemption check: never hold owner.session_lock(sid); re-check state synchronously after thread check.
        if run.terminal is None and run.sink is not None and run.sink is not self:
            old_sink = run.sink
            if not old_sink._peer_gone():
                still_trusted = await asyncio.to_thread(_sink_still_active_trusted, old_sink, self.home, self.mux)
                if still_trusted:
                    raise _MuxRpcError("ACP step is attached to an active peer", code="busy")
            run = _runs.get((home_key, app_sid))
            if (
                run is None
                or run.retiring
                or run.acked
                or run.step_id != step_id
                or (session_id is not None and run.session_id != session_id)
            ):
                raise _MuxRpcError("ACP step not found", code="unknown_step")
            if run.terminal is None and run.sink is not None and run.sink is not self:
                if run.sink is not old_sink:
                    raise _MuxRpcError("ACP step was attached by another peer", code="busy")
                if run.owner.mux_leases.get(run.session_id) is old_sink:
                    run.owner.mux_leases[run.session_id] = run
                run.sink = None
                run.sink_rpc_id = None
                run.sink_attached_via_attach = False
                old_sink.active_run = None
                old_sink.prompt = None
                old_sink.disconnected = True
                old_sink._cancel_callbacks()
                old_sink.writer.close()

        # Synchronous critical section: no awaits below this point.
        if run.terminal is None and not run.lease_current():
            raise _MuxRpcError("ACP run lease is no longer current", code="uncertain_session")

        gap = False
        if after_seq < run.seq:
            if not run.log or run.log[0].seq > after_seq + 1:
                gap = True

        self.owner = run.owner
        self.session_id = run.session_id
        self.app_session_id = run.app_session_id
        self.owner_id = run.app_session_id
        self.lease_epoch = run.lease_epoch
        self.prompt_generation = run.prompt_generation
        self.grant_token = run.grant_token
        self.mcp_revision = run.mcp_revision
        self.allow_legacy_proof = run.allow_legacy_proof
        self.model = run.model
        self.effort = run.effort
        self.audio_allowed = run.audio_allowed
        self.step = dict(run.step_dict)
        self.origin = run.origin
        self.unsettled_step = run.unsettled_step
        self.cancel_requested = run.cancel_requested
        self.cancel_sent = run.cancel_sent
        self.soft_cancel = run.soft_cancel
        self.last_turn_at = run.last_turn_at
        if run.submitted.is_set():
            self.submitted.set()

        timer = run.owner.mux_idle_tasks.pop(run.session_id, None)
        if timer:
            timer.cancel()

        if run.terminal is None:
            if run.grace_timer is not None and not run.grace_timer.done():
                run.grace_timer.cancel()
            run.grace_timer = None
            run.detached_at = None
            run.grace_until = None
            run.sink = self
            run.sink_rpc_id = rpc_id
            run.sink_wants_seq = True
            run.sink_attached_via_attach = True
            if self.detach_grace_s > 0.0:
                run.detach_grace_s = self.detach_grace_s
            run.owner.mux_leases[run.session_id] = self
            self.active_run = run
            self.prompt = run.task
        else:
            if (
                run.session_id not in run.owner.mux_leases
                and not run.owner.failure
                and run.owner.transport_generation == run.prompt_generation
            ):
                run.owner.mux_leases[run.session_id] = self

        now = time.time()
        live_perms = [
            p for p in run.pending_permissions.values()
            if not p.future.done() and p.deadline > now
        ]
        self.send({
            "method": "session/attached",
            "params": {
                "sessionId": run.session_id,
                "appSessionId": run.app_session_id,
                "logicalTurnId": run.logical_turn_id,
                "stepId": run.step_id,
                "state": "terminal" if run.terminal is not None else "attached",
                "gap": gap,
                "lastSeq": run.seq,
                "epoch": run.lease_epoch,
                "generation": run.prompt_generation,
                "mcpGrantToken": run.grant_token,
                **({"mcpRevision": run.mcp_revision} if run.mcp_revision is not None else {}),
                "instanceId": _INSTANCE_ID,
                "capabilities": run.owner.capabilities if run.owner else {},
                **run.prompt_state(),
                "pendingPermissions": [
                    {"requestKey": p.request_key, "deadline": p.deadline, "epoch": p.epoch}
                    for p in live_perms
                ],
            },
        })

        for entry in run.log:
            if entry.seq_end <= after_seq:
                continue
            upd_params = {
                "sessionId": run.session_id,
                **run.step_dict,
                "update": entry.update,
                "seq": entry.seq,
                "replayed": True,
            }
            if entry.seq_end != entry.seq:
                upd_params["seqEnd"] = entry.seq_end
            self.send({"method": "session/update", "params": upd_params})

        if run.terminal is not None:
            if run.terminal["ok"]:
                return {
                    **run.terminal["result"],
                    "state": "terminal",
                    "gap": gap,
                    "lastSeq": run.seq,
                }
            self.send({
                "id": rpc_id,
                "error": {
                    **run.terminal["error"],
                    "state": "terminal",
                    "gap": gap,
                    "lastSeq": run.seq,
                },
            })
            return None

        for perm in live_perms:
            run._dispatch_permission_to_sink(perm, self)
        return None

    async def v2_request(self, rpc_id, method, params):
        if method == "mux/hello":
            versions = params.get("versions")
            if self.version == 2 or not isinstance(versions, list) or not any(
                type(version) is int and version == 2 for version in versions
            ):
                raise AcpSessionError("Unsupported ACP mux version")
            self.version = 2
            self.ready_to_write = params.get("readyToWrite") is True
            mcp_feature = (MCP_REVISION_FEATURE,) if (
                params.get(MCP_REVISION_FEATURE) is True and not self.policy.is_hub_relay
            ) else ()
            mcp_source = {}
            if mcp_feature:
                try:
                    mcp_source["mcpRevision"] = orchestra_mcp_revision()
                except AcpSessionError:
                    # Attach, cancel and ack must remain available during rollout.
                    pass
            has_v21_param = any(k in params for k in ("minor", "features", "detachGraceS"))
            if not has_v21_param:
                self.minor = 0
                self.detach_grace_s = 0.0
                return {"version": 2, "instanceId": _INSTANCE_ID, "features": V2_FEATURES + mcp_feature, **mcp_source}
            req_minor = params.get("minor", 1)
            if type(req_minor) is not int or req_minor < 0:
                raise AcpSessionError("Invalid ACP mux minor version")
            req_features = params.get("features")
            if req_features is not None:
                if not isinstance(req_features, list) or not all(isinstance(f, str) for f in req_features):
                    raise AcpSessionError("Invalid ACP mux features")
            req_grace = params.get("detachGraceS")
            if req_grace is not None:
                if isinstance(req_grace, bool) or not isinstance(req_grace, (int, float)) or not math.isfinite(req_grace):
                    raise AcpSessionError("Invalid ACP detachGraceS")
                clamped_grace = max(0.0, min(DETACH_GRACE_MAX_S, float(req_grace)))
            elif req_features is not None and "detach" in req_features:
                clamped_grace = DETACH_GRACE_DEFAULT_S
            else:
                clamped_grace = 0.0
            if req_features is not None and "detach" not in req_features:
                clamped_grace = 0.0
            self.minor = 1 if req_minor >= 1 or req_features is not None or req_grace is not None else 0
            self.detach_grace_s = clamped_grace
            client_meta = params.get("client")
            self.client_info = dict(client_meta) if isinstance(client_meta, dict) else {}
            return {
                "version": 2,
                "minor": 1,
                "mode": self.policy.mode,
                "instanceId": _INSTANCE_ID,
                "build": _BUILD_REV,
                "features": list(V21_FEATURES + mcp_feature),
                **mcp_source,
                "detach": {
                    "graceS": self.detach_grace_s,
                    "terminalRetainS": int(TERMINAL_RETAIN_S),
                    "logRetainS": int(LOG_RETAIN_S),
                    "runSoftBytes": RUN_SOFT_BYTES,
                    "runHardBytes": RUN_HARD_BYTES,
                    "globalBytes": GLOBAL_DETACHED_BYTES,
                },
            }
        if self.version != 2:
            raise AcpSessionError("ACP mux hello required")
        if method == "profile/status":
            return _profile_status(self.home)
        if method == "profile/quotaSnapshot":
            if not self.policy.publish_quota:
                return {
                    "data": {},
                    "five_hour": {},
                    "ts": 0.0,
                    "cooldown": None,
                    "mode": self.policy.mode,
                    "publish_quota": False,
                }
            if self.standalone and params.get("refresh") is True:
                await _refresh_standalone_quota(force=params.get("force") is True)
            return _quota_snapshot(standalone=True) if self.standalone else _quota_snapshot()
        if method == "mcp/checkGrant":
            try:
                proof_verified = params.get("proofVerified") is True
                active = _grant_active(
                    self.home,
                    params.get("appSessionId") or "",
                    params.get("token"),
                    proof_verified=proof_verified,
                )
            except _FRAME_ERRORS:
                active = False
            return {"active": active}
        if method == "mux/listActive":
            home_key = _home_key(self.home)
            runs = [
                run.summary()
                for run in list(_runs.values())
                if run.home == home_key and not run.retiring and not run.acked
            ]
            return {"instanceId": _INSTANCE_ID, "runs": runs}
        if method == "step/ack":
            app_sid = _identity(params.get("appSessionId"))
            step_id = _identity(params.get("stepId"))
            through_seq = params.get("throughSeq")
            if through_seq is not None and (type(through_seq) is not int or through_seq < 0):
                raise AcpSessionError("Invalid ACP throughSeq")
            run = _runs.get((_home_key(self.home), app_sid))
            if run is None or run.step_id != step_id:
                return {"acked": False, "released": False}
            acked, released = run.ack(through_seq)
            return {"acked": acked, "released": released}
        if method == "session/attach":
            return await self._attach_v2_run(rpc_id, params)
        if self.setup is not None and not self.setup.done():
            raise AcpSessionError("ACP setup operation active")
        if method == "session/cancel":
            # Use the step as well as SID so a delayed cancel cannot hit its successor.
            self._require_lease(params)
            run = self.active_run
            if (params.get("stepId") != self.step.get("stepId")
                    or run is None or run.task is None or run.task.done()):
                return {"submitted": False}
            if params.get("soft") is True:
                if not run.submitted.is_set():
                    return {"submitted": False, "deferred": True}

                def ready():
                    if (run.task.done() or asyncio.get_running_loop().time() < run.tool_settle_at
                            or not self._lease_current() or self._peer_gone()
                            or not run.prompt_state()["executing"]):
                        return False
                    self.soft_cancel = run.soft_cancel = True
                    return True

                sent = await self.owner.cancel_prompt_at_tool_boundary(self.session_id, ready)
                return {"submitted": sent, **({"deferred": True} if not sent else {})}
            self.cancel_requested = True
            run.cancel_requested = True
            run.cancel_pending_permissions()
            self._cancel_callbacks()
            await run.cancel()
            return {"submitted": run.submitted.is_set()}
        if self.prompt is not None and not self.prompt.done():
            raise AcpSessionError("ACP connection already has an active turn")
        if method == "session/prepare":
            self._admit()
            self.setup = asyncio.create_task(self._v2_setup(rpc_id, method, self.prepare(params)))
            return None
        # An idle sibling can still own a socket leased to the retired child.
        # Reject before ledger intent or native write so it can safely re-prepare.
        if (method == "session/prompt" and self.policy.is_hub_relay and self.owner
                and self.owner._relay_restart_after and params.get("sessionId") == self.session_id
                and (self.owner.failure or self.prompt_generation != self.owner.transport_generation)):
            raise _MuxRpcError("Relay generation retired", code="relay_stale")
        if (method in ("session/prompt", "session/setModel") and not self.policy.is_hub_relay and self.owner
                and self.owner.orchestra_mcp_revision is not None and params.get("sessionId") == self.session_id
                and (self.prompt_generation != self.owner.transport_generation
                     or self.owner.mux_leases.get(self.session_id) is not self)):
            raise _MuxRpcError("Local MCP generation retired", code="mcp_stale")
        if method == "session/close":
            return await self._close_v2(params)
        self._require_lease(params)
        if method == "session/setModel":
            self._admit()
            model, effort = _model_request(params.get("model"), params.get("effort"), hub_relay=self.policy.is_hub_relay)
            self.setup = asyncio.create_task(self._v2_setup(rpc_id, method, self._set_model(model, effort)))
            return None
        if method == "session/prompt":
            self._admit()
            logical_id = _identity(params.get("logicalTurnId"))
            step_id = _identity(params.get("stepId"))
            steered = params.get("steered", False)
            origin = _identity(params.get("origin"))
            if not isinstance(steered, bool) or (steered and (
                logical_id != self.step.get("logicalTurnId") or not (self.soft_cancel or self.cancel_requested)
            )):
                raise AcpSessionError("Invalid ACP steer step")
            if step_id == self.step.get("stepId") or (not steered and logical_id == self.step.get("logicalTurnId")):
                raise AcpSessionError("Duplicate ACP turn or step")
            if not steered and self.mcp_revision is not None and self.mcp_revision != orchestra_mcp_revision():
                raise _MuxRpcError("Local MCP source changed after prepare", code="mcp_stale")
            home_key = _home_key(self.home)
            prev = _runs.get((home_key, self.app_session_id))
            if prev is not None:
                if prev.terminal is None and not prev.retiring:
                    raise AcpSessionError("ACP connection already has an active turn")
                prev.cleanup_timers()
                _runs.pop((home_key, self.app_session_id), None)
            model = params.get("model", self.model)
            effort = params.get("effort", self.effort if model == self.model else None)
            model, effort = _model_request(model, effort, hub_relay=self.policy.is_hub_relay)
            self.step = {"logicalTurnId": logical_id, "stepId": step_id}
            self.origin = origin
            run = StepRun(
                home=home_key,
                raw_home=self.home,
                app_session_id=self.app_session_id,
                session_id=self.session_id,
                logical_turn_id=logical_id,
                step_id=step_id,
                origin=origin,
                model=model,
                effort=effort,
                steered=steered,
                owner=self.owner,
                lease_epoch=self.lease_epoch,
                prompt_generation=self.prompt_generation,
                grant_token=self.grant_token,
                allow_legacy_proof=self.allow_legacy_proof,
                mux=self.mux,
                standalone=self.standalone,
                sink=self,
                sink_rpc_id=rpc_id,
                sink_wants_seq=(self.minor >= 1),
                ready_to_write=self.ready_to_write,
                detach_grace_s=self.detach_grace_s,
                tool_settle_seconds=self.tool_settle_seconds,
                last_turn_at=self.last_turn_at,
                audio_allowed=self.audio_allowed,
                unsettled_step=self.unsettled_step,
                policy=self.policy,
            )
            _runs[(home_key, self.app_session_id)] = run
            self._start_run_prompt(run, params, model, effort)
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
            run = self.active_run
            if run is not None and run.sink is self and run.terminal is None:
                run.retiring = True
                run.revoke_grant()
                run.cancel_pending_permissions()
            self._revoke_grant()
            self._cancel_callbacks()
            self.retirement = asyncio.create_task(self._finish_retiring_v2())
        await asyncio.shield(self.retirement)

    async def _finish_retiring_v2(self):
        run = self.active_run
        try:
            if self.setup is not None and not self.setup.done():
                await asyncio.gather(self.setup, return_exceptions=True)
            if run is not None and run.sink is self and run.task is not None and not run.task.done():
                # AcpProfile keeps an unconfirmed written request quarantined until
                # its late terminal or transport exit, including its provider slot.
                await run.cancel()
                if not run.cancel_requested:
                    await asyncio.wait({run.task}, timeout=3)
                run.task.cancel()
                await asyncio.gather(run.task, return_exceptions=True)
            elif self.prompt is not None and not self.prompt.done():
                await self.cancel()
                if not self.cancel_requested:
                    await asyncio.wait({self.prompt}, timeout=3)
                self.prompt.cancel()
                await asyncio.gather(self.prompt, return_exceptions=True)
        finally:
            if run is not None and run.sink is self and run.terminal is None:
                run.cleanup_timers()
                if _runs.get((run.home, run.app_session_id)) is run:
                    _runs.pop((run.home, run.app_session_id), None)
            if run is not None and run.sink is self:
                run.sink = None
                run.sink_rpc_id = None
            self.active_run = None
            self._detach()

    def schedule_idle_release(self):
        _schedule_idle_release(self.owner, self.session_id, self.prompt_generation)

    async def serve(self, reader):
        _active_mux_connections.add(self)
        try:
            authenticate = self.mux.peer_auth if self.mux is not None else _trusted_peer
            self.peer_role = await asyncio.to_thread(authenticate, self.writer, self.home)
            if self.peer_role not in ("kesha", "orchestra"):
                logger.warning("ACP mux rejected untrusted peer connection")
                return
            if not self.policy.allows_peer_role(self.peer_role):
                logger.warning(
                    "ACP mux mode=%s rejected disallowed peer role=%s",
                    self.policy.mode, self.peer_role,
                )
                return
            self.peer_pid = _get_peer_pid(self.writer)
            self.reader = reader
            while line := await reader.readline():
                if not line.endswith(b"\n"):
                    break  # EOF cannot complete a request or permission decision.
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
                    except _MuxRpcError as exc:
                        logger.warning("ACP mux v2 %s refused (%s): %s", method, exc.code, exc)
                        self._v2_error(
                            rpc_id,
                            method if isinstance(method, str) else "request",
                            code=exc.code,
                            submission=exc.submission,
                        )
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
                                await asyncio.to_thread(bind_session, owner, self.session_id, self.owner_id, resume=True)
                                if owner.mux_leases.get(self.session_id) in (None, self):
                                    await owner.release_session(self.session_id)
                        self.closed_session = True
                        result = {}
                    else:
                        raise AcpSessionError("Unsupported ACP mux operation")
                    self.send({"id": rpc_id, "result": result})
                except _FRAME_ERRORS as exc:
                    safe_method = method[:64] if isinstance(method, str) else "request"
                    logger.warning("ACP mux %s refused (%s)", safe_method, type(exc).__name__)
                    self._v1_error(rpc_id, "ACP request refused; check provider and session state",
                                   code=exc.code if isinstance(exc, _MuxRpcError) else "refused")
                if self.closed_session or self.writer.is_closing():
                    break
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        finally:
            self.disconnected = True
            detached_run = False
            try:
                if self.version == 2:
                    if self._can_detach_active_run():
                        self.active_run.detach_sink(self)
                        detached_run = True
                    else:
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
                if not detached_run and self.version == 2 and self.prompt and not self.prompt.done():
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
    def __init__(self, home, *, peer_auth=None, standalone=False, policy: ProfilePolicy | None = None):
        self.policy = policy or oauth_policy()
        self.policy.validate_home(home)
        self.home = home
        self.standalone = standalone
        self.peer_auth = peer_auth or _trusted_peer
        self.draining = False
        self.socket_identity = None
        self.path = home / SOCKET_NAME
        self.server = None
        self.connections = {}
        self._lifecycle = asyncio.Lock()

    async def start(self):
        async with self._lifecycle:
            if self.server is not None:
                raise AcpError("ACP mux listener already active")
            await self._start()

    async def _start(self):
        self.policy.validate_home(self.home)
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
        task = asyncio.create_task(Connection(self.home, writer, mux=self, policy=self.policy).serve(reader))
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
        home_key = _home_key(self.home)
        tasks = [task for conn in _active_mux_connections if conn.mux is self
                 for task in (conn.prompt, conn.setup) if task is not None and not task.done()]
        seen = set(tasks)
        for run in list(_runs.values()):
            if run.home == home_key and run.task is not None and not run.task.done() and run.task not in seen:
                tasks.append(run.task)
                seen.add(run.task)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            return not pending
        return True

    async def close(self):
        async with self._lifecycle:
            await self._close()

    async def _close(self):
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
        home_key = _home_key(self.home)
        home_runs = [run for key, run in list(_runs.items()) if key[0] == home_key]
        run_tasks = []
        for run in home_runs:
            run.retiring = True
            run.cleanup_timers()
            run.revoke_grant()
            run.cancel_pending_permissions()
            if run.task is not None and not run.task.done():
                run.task.cancel()
                run_tasks.append(run.task)
            _runs.pop((run.home, run.app_session_id), None)
        if run_tasks:
            await asyncio.gather(*run_tasks, return_exceptions=True)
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
