"""One bounded observation window per web generation. No provider or Git operations."""

import asyncio
import fcntl
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import deque
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)
HEALTH_URL = "http://127.0.0.1:8888/api/health"
WINDOW = 150
POLL = 5
MCP_TIMEOUT = 20
EVENT_LIMIT = 5000
# The provider can return an ordinary assistant message, even on a "successful"
# turn. Only match the standalone banner or its structured field diagnostic.
_INVALID_ARGUMENT = re.compile(
    r"(?:⚠\ufe0f?[ \t]*)?(?:INVALID_ARGUMENT[ \t]*\(code 400\)|HTTP 400 INVALID_ARGUMENT)"
    r"(?::\s*(?:\* )?(?P<detail>[^\r\n]+))?"
)
_TOOL_PARAMETER = re.compile(
    r"GenerateContentRequest\.tools\[\d+\]\.function_declarations\[\d+\]"
    r"\.parameters(?:\.[\w-]+|\[[^\]\r\n]+\])*: .+"
)
_ACTIONS = {
    "invalid_argument_400": "Inspect tool parameter schemas in fresh MCP tools/list",
    "provider_errors": "Inspect failed provider turns in this generation",
    "mcp_discovery_failed": "Verify local stdio initialization and tools/list",
    "mcp_schema_invalid": "Check the deployed MCP catalog with app.gemini_schema",
    "health_failed": "Check the direct local socket and serving generation",
    "startup_failed": "Check the first startup exception in the service journal",
    "baseline_unavailable": "Check read access to the startup database",
    "observation_failed": "Check the canary and database availability",
}


async def _discover() -> list[dict]:
    # FastMCP reads .env relative to cwd. Start in an empty directory with only
    # the module search path, using the same interpreter as the web process.
    with tempfile.TemporaryDirectory() as cwd:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-s", "-P", "-m", "app.mcp_stdio",
            cwd=cwd, env={"PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=1024 * 1024,
        )
        try:
            async def request(number, method, params):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if number is not None:
                    message["id"] = number
                proc.stdin.write((json.dumps(message) + "\n").encode())
                await proc.stdin.drain()
                if number is None:
                    return
                reply = json.loads(await proc.stdout.readline())
                if (reply.get("jsonrpc") != "2.0" or reply.get("id") != number
                        or "error" in reply or not isinstance(reply.get("result"), dict)):
                    raise ValueError("invalid MCP response")
                return reply["result"]

            version = "2025-06-18"
            hello = await request(1, "initialize", {
                "protocolVersion": version, "capabilities": {},
                "clientInfo": {"name": "restart-canary", "version": "1"},
            })
            if hello.get("protocolVersion") != version or "tools" not in hello["capabilities"]:
                raise ValueError("MCP capability mismatch")
            await request(None, "notifications/initialized", {})
            result = await request(2, "tools/list", {})
            tools = result["tools"]
            if (result.get("nextCursor") or not isinstance(tools, list)
                    or not any(tool["name"] == "spawn_worker" for tool in tools)):
                raise ValueError("incomplete MCP catalog")
            proc.stdin.close()
            if await proc.wait():
                raise ValueError("MCP server failed during shutdown")
            return tools
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await asyncio.wait_for(proc.wait(), 1)


def _validate(tools):
    # Importing the validator and its JSON Schema dependencies can be expensive.
    from app.gemini_schema import validate_tools
    validate_tools(tools)


def _connect(path: Path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25))


def _heads(db):
    return db.execute(
        "SELECT coalesce((SELECT max(id) FROM logs),0), "
        "coalesce((SELECT max(id) FROM turn_usage),0)"
    ).fetchone()


def _baseline(path):
    if not path.exists():
        return (0, 0)
    with _connect(path) as db:
        return _heads(db)


def _failures(path, cursor, since):
    """Scan only new IDs. Ignore late commits carrying pre-start timestamps."""
    with _connect(path) as db:
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("BEGIN")
        end = _heads(db)
        if cursor is None:
            # A failed baseline is already alarmed. Recover recent rows using
            # the generation timestamp without scanning historical storage.
            cursor = tuple(max(0, head - 4096) for head in end)
        sessions = set()
        schema_error = False
        rows = db.execute(
            """SELECT session_id,ts,type,substr(content,1,2049) FROM logs
               WHERE id>? AND id<=? AND type IN ('text','error','status')""",
            (cursor[0], end[0]),
        )
        for session, ts, kind, content in rows:
            if not session or not _fresh(ts, since) or len(content) > 2048:
                continue
            text = content.strip()
            if kind == "status":
                if re.match(r"turn ended \((provider_error|server_error)[,)]", text):
                    sessions.add(session)
                continue
            if kind == "text" and not text.startswith(("⚠", "HTTP 400 INVALID_ARGUMENT")):
                continue
            match = _INVALID_ARGUMENT.fullmatch(text)
            if match and _TOOL_PARAMETER.fullmatch(match["detail"] or ""):
                schema_error = True
            elif match or re.fullmatch(r"(provider_error|server_error)(?:: .+)?", text):
                sessions.add(session)
            elif text.startswith("⚠"):
                from app.antigravity_acp import is_acp_error_banner
                if is_acp_error_banner(text):
                    sessions.add(session)
            elif kind == "error" and re.fullmatch(r"HTTP 5\d\d [A-Z_]+(?:: .+)?", text):
                sessions.add(session)
        rows = db.execute(
            """SELECT session_id,ts FROM turn_usage
               WHERE id>? AND id<=? AND ok=0 AND stop_reason IN ('provider_error','server_error')""",
            (cursor[1], end[1]),
        )
        sessions.update(session for session, ts in rows if session and _fresh(ts, since))
        return end, sessions, schema_error


def _fresh(ts, since):
    try:
        return datetime.fromisoformat(ts) >= since
    except (TypeError, ValueError):
        return False


def _publish(path, signal):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        try:
            json.dump(signal, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _append_event(path: Path, signal: dict) -> None:
    # Reuse the files-backend reader, without invoking Git during startup.
    from app.task_store import TaskStore

    root = Path(__file__).resolve().parents[1]
    event = {
        "at": signal["at"], "reason": signal["reason"], "generation": signal["generation"],
        "git_rev": TaskStore(root, origin="").read_head_fast(),
        "details": {"action": signal["action"], "runbook": signal["runbook"]},
    }
    line = json.dumps(event, separators=(",", ":")).encode() + b"\n"
    # Lock a stable inode across replacement, including overlapping generations.
    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(lock, "wb") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a+b") as stream:
            os.fchmod(fd, 0o600)
            stream.seek(0)
            tail = deque(stream, maxlen=EVENT_LIMIT)
            if tail and not tail[-1].endswith(b"\n"):
                # Isolate a torn final record so it cannot consume the next event.
                stream.write(b"\n")
                tail[-1] += b"\n"
            stream.write(line)
            stream.flush()
            os.fsync(fd)
        if len(tail) == EVENT_LIMIT:
            tail.append(line)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                try:
                    tmp.writelines(tail)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)


def read_events(path: Path, *, after_at: str | None = None, generation: str | None = None) -> list[dict]:
    """Read retained alarms in append order, with an exclusive ISO timestamp cutoff."""
    cutoff = datetime.fromisoformat(after_at) if after_at else None
    result = []
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return []
    with stream:
        for line in stream:
            try:
                event = json.loads(line)
                if generation is not None and event["generation"] != generation:
                    continue
                if cutoff is not None and datetime.fromisoformat(event["at"]) <= cutoff:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(event, dict):
                result.append(event)
    return result


def service_canary(path, generation, *, under_pytest):
    # Match the readiness publisher. Service children can inherit these keys.
    if (under_pytest or not os.environ.get("NOTIFY_SOCKET")
            or os.environ.get("SYSTEMD_EXEC_PID") != str(os.getpid())):
        return None
    return RestartCanary(path, generation)


class RestartCanary:
    def __init__(self, path: Path, generation: str):
        self.path = path
        self.generation = generation
        self.since = datetime.now(timezone.utc)
        self.cursor = None
        self.alerted = set()
        self.sessions = set()
        self.task = None

    async def alarm(self, reason):
        if reason in self.alerted:
            return
        self.alerted.add(reason)
        signal = {
            "generation": self.generation, "at": datetime.now(timezone.utc).isoformat(),
            "reason": reason, "action": _ACTIONS[reason], "runbook": "docs/startup-rollback.md",
        }
        logger.critical("CRITICAL restart_canary %s", json.dumps(signal))
        try:
            path = self.path.with_name(f"restart-canary-{reason}.json")
            await asyncio.wait_for(asyncio.to_thread(_publish, path, signal), 1)
        except Exception:
            logger.error("restart_canary signal write failed reason=%s", reason)
        try:
            events = self.path.with_name("restart-canary-events.jsonl")
            await asyncio.wait_for(asyncio.to_thread(_append_event, events, signal), 1)
        except Exception:
            logger.error("restart_canary event append failed reason=%s", reason)

    async def arm(self):
        # Before auto_resume_all or any deferred wakes can produce new rows.
        try:
            self.cursor = await asyncio.wait_for(asyncio.to_thread(_baseline, self.path), 1)
        except Exception:
            await self.alarm("baseline_unavailable")

    async def _providers(self):
        try:
            async with asyncio.timeout(3):
                self.cursor, failures, schema_error = await asyncio.to_thread(
                    _failures, self.path, self.cursor, self.since,
                )
        except Exception:
            await self.alarm("observation_failed")
            return
        self.sessions.update(failures)
        if schema_error:
            await self.alarm("invalid_argument_400")
        if len(self.sessions) >= 2:
            await self.alarm("provider_errors")

    async def _mcp(self):
        try:
            async with asyncio.timeout(MCP_TIMEOUT):
                tools = await _discover()
        except Exception:
            await self.alarm("mcp_discovery_failed")
            return
        try:
            await asyncio.wait_for(asyncio.to_thread(_validate, tools), 5)
        except ValueError:
            await self.alarm("mcp_schema_invalid")
        except Exception:
            await self.alarm("observation_failed")

    async def _health(self):
        misses = 0
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            while True:
                try:
                    async with asyncio.timeout(3):
                        response = await client.get(HEALTH_URL)
                        healthy = (
                            response.status_code == 200 and response.json() == {"status": "ok"}
                            and response.headers.get("x-orchestra-generation") == self.generation
                        )
                except (httpx.HTTPError, TimeoutError, ValueError):
                    healthy = False
                misses = 0 if healthy else misses + 1
                if misses >= 3:
                    await self.alarm("health_failed")
                    return
                await asyncio.sleep(POLL)

    async def run(self):
        try:
            async with asyncio.timeout(WINDOW), asyncio.TaskGroup() as group:
                group.create_task(self._mcp())
                group.create_task(self._health())
                while True:
                    await self._providers()
                    await asyncio.sleep(POLL)
        except TimeoutError:
            # Cover rows committed between the last regular poll and expiry.
            await self._providers()
        except Exception:
            await self.alarm("observation_failed")

    def start(self):
        self.task = asyncio.create_task(self.run(), name="restart-canary")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.wait({self.task}, timeout=2)
