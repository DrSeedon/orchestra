"""OpenCode CLI backend — per-turn NDJSON subprocess transport (`opencode run --format json`).

Supports OpenCode's built-in free models (e.g. `opencode/subq-savant-1.4-free` with 4M context)
without requiring an API key, as well as Console/Go models when `OPENCODE_API_KEY` or
`~/.local/share/opencode/auth.json` is configured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import AsyncIterator, Optional
from uuid import uuid4

from app.events import AgentEvent
from app.runtime_registry import RuntimeReadinessContext, RuntimeReadinessResult
from app.usage_contract import AggregateUsage, TurnUsage, current_context

logger = logging.getLogger(__name__)

_SUBPROCESS_STREAM_LIMIT = 8 * 1024 * 1024  # 8 MiB per NDJSON line
_INTERRUPT_GRACE_SECONDS = 3.0
_POST_FINISH_GRACE_SECONDS = 2.0


def find_opencode_binary(explicit: str | None = None) -> str | None:
    """Locate the `opencode` CLI binary on PATH or standard install locations."""
    candidates = [
        explicit,
        os.environ.get("ORCHESTRA_OPENCODE_BIN"),
        shutil.which("opencode"),
        str(Path.home() / ".local" / "bin" / "opencode"),
        str(Path.home() / ".opencode" / "bin" / "opencode"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def is_free_opencode_model(model: str) -> bool:
    """Return True if the OpenCode model ID is an unauthenticated free-tier model."""
    normalized = (model or "").strip().lower()
    if normalized.startswith("opencode/"):
        normalized = normalized[len("opencode/"):]
    return normalized.endswith("-free") or normalized == "big-pickle"


def _has_opencode_credentials() -> bool:
    if os.environ.get("OPENCODE_API_KEY", "").strip():
        return True
    auth_file = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    if auth_file.is_file() and auth_file.stat().st_size > 2:
        return True
    return False


async def opencode_readiness(context: RuntimeReadinessContext) -> RuntimeReadinessResult:
    """Check whether the OpenCode CLI and (for paid models) credentials are ready."""
    binary = find_opencode_binary()
    if not binary:
        return RuntimeReadinessResult(
            credentials_ready=False,
            catalog_ready=False,
            reason="opencode CLI binary not found (install via https://opencode.ai/install or set ORCHESTRA_OPENCODE_BIN)",
        )
    if is_free_opencode_model(context.model):
        return RuntimeReadinessResult(credentials_ready=True, catalog_ready=True)
    if not _has_opencode_credentials():
        return RuntimeReadinessResult(
            credentials_ready=False,
            catalog_ready=True,
            reason="paid OpenCode model requires OPENCODE_API_KEY or ~/.local/share/opencode/auth.json",
        )
    return RuntimeReadinessResult(credentials_ready=True, catalog_ready=True)


def build_opencode_mcp_config(mcp_servers: dict | None) -> dict:
    """Translate Orchestra's MCP server map into OpenCode's `mcp` config schema."""
    if not mcp_servers:
        return {}
    servers: dict[str, dict] = {}
    for name, cfg in mcp_servers.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("url"):
            entry: dict = {"type": "remote", "url": str(cfg["url"])}
            if isinstance(cfg.get("headers"), dict) and cfg["headers"]:
                entry["headers"] = {str(k): str(v) for k, v in cfg["headers"].items()}
            servers[name] = entry
            continue
        cmd = cfg.get("command")
        if not cmd:
            continue
        args = cfg.get("args") or []
        command = [str(cmd), *[str(a) for a in args]] if isinstance(cmd, str) else [str(c) for c in cmd]
        entry = {"type": "local", "command": command}
        if isinstance(cfg.get("env"), dict) and cfg["env"]:
            entry["environment"] = {str(k): str(v) for k, v in cfg["env"].items()}
        if cfg.get("cwd"):
            entry["cwd"] = str(cfg["cwd"])
        servers[name] = entry
    return {"servers": servers} if servers else {}


def _summarize_tool_input(tool_name: str, tool_input: object) -> str:
    if isinstance(tool_input, dict):
        for key in ("command", "filePath", "path", "pattern", "query", "url"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                short = val.strip().replace("\n", " ")
                if len(short) > 160:
                    short = short[:157] + "..."
                return f"{tool_name}: {short}"
        if tool_input:
            raw = json.dumps(tool_input, ensure_ascii=False)
            if len(raw) > 160:
                raw = raw[:157] + "..."
            return f"{tool_name}: {raw}"
    elif isinstance(tool_input, str) and tool_input.strip():
        short = tool_input.strip().replace("\n", " ")
        return f"{tool_name}: {short[:157] + '...' if len(short) > 160 else short}"
    return tool_name


def _safe_int(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


class OpenCodeBackend:
    """Per-turn headless backend wrapping `opencode run --pure --format json --auto`."""

    def __init__(
        self,
        model: str,
        cwd: str,
        system_prompt: str = "",
        resume_session_id: str | None = None,
        mcp_servers: dict | None = None,
        effort: str | None = None,
        context_limit: int = 4_000_000,
        validation_profile: bool = False,
        binary: str | None = None,
    ) -> None:
        self.model = model
        self.cwd = cwd
        self.system_prompt = system_prompt or ""
        self._session_id: str | None = resume_session_id
        self._mcp_servers: dict = {} if validation_profile else dict(mcp_servers or {})
        self.effort = effort
        self._context_limit = max(1, int(context_limit or 4_000_000))
        self._validation_profile = validation_profile
        self._explicit_binary = binary

        self._binary: str | None = None
        self._connected: bool = False
        self._prompt_file: Path | None = None
        self._pending_message: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._interrupted: bool = False

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def is_alive(self) -> bool:
        return self._connected

    def retarget_model(self, model: str) -> None:
        self.model = model

    async def connect(self) -> None:
        binary = find_opencode_binary(self._explicit_binary)
        if not binary:
            raise RuntimeError(
                "opencode CLI binary not found (install via https://opencode.ai/install "
                "or set ORCHESTRA_OPENCODE_BIN)"
            )
        self._binary = binary
        self._cleanup_prompt_file()
        if self.system_prompt.strip():
            fd, path_str = tempfile.mkstemp(prefix="orchestra-opencode-prompt-", suffix=".md")
            try:
                os.chmod(path_str, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(self.system_prompt)
                self._prompt_file = Path(path_str)
            except Exception:
                try:
                    os.unlink(path_str)
                except OSError:
                    pass
                raise
        self._connected = True

    async def send(self, message: str) -> None:
        if not self._connected:
            await self.connect()
        self._interrupted = False
        self._pending_message = message

    def _build_config_content(self) -> dict:
        config: dict = {"permission": "allow", "snapshot": False}
        if self._prompt_file is not None and self._prompt_file.is_file():
            config["instructions"] = [str(self._prompt_file)]
        mcp_cfg = build_opencode_mcp_config(self._mcp_servers)
        if mcp_cfg:
            config["mcp"] = mcp_cfg
        return config

    def _build_command(self, message: str) -> list[str]:
        assert self._binary is not None
        cmd = [
            self._binary,
            "run",
            "--pure",
            "--format",
            "json",
            "--auto",
            "--dir",
            self.cwd,
            "-m",
            self.model,
        ]
        if self._session_id:
            cmd.extend(["-s", self._session_id])
        if self.effort:
            cmd.extend(["--variant", str(self.effort)])
        cmd.extend(["--", message])
        return cmd

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PWD"] = self.cwd
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            self._build_config_content(), ensure_ascii=False, separators=(",", ":")
        )
        return env

    async def events(self) -> AsyncIterator[AgentEvent]:
        message = self._pending_message
        self._pending_message = None
        if message is None:
            return
        if not self._connected or not self._binary:
            await self.connect()

        started_at = time.monotonic()
        cmd = self._build_command(message)
        env = self._build_env()

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_SUBPROCESS_STREAM_LIMIT,
            )
        except Exception as exc:
            err_msg = f"Failed to start opencode CLI: {exc}"
            yield AgentEvent("error", err_msg)
            yield self._make_turn_end(
                ok=False,
                stop_reason="spawn_error",
                started_at=started_at,
                input_tokens=0,
                output_tokens=0,
                reasoning_tokens=None,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cost_usd=0.0,
                last_prompt_tokens=None,
                unknown_reason=err_msg,
            )
            return

        self._proc = proc
        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
            except Exception:
                pass

        stderr_task = asyncio.create_task(_drain_stderr())
        input_tokens = 0
        output_tokens = 0
        reasoning_tokens = 0
        step_ids = set()
        prompt_complete = output_complete = reasoning_complete = True
        cache_read_tokens = 0
        cache_write_tokens = 0
        cost_usd = 0.0
        last_prompt_tokens: int | None = None
        stop_reason = "end_turn"
        had_error = False
        final_step_received = False

        try:
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("OpenCode non-JSON stdout line: %s", line[:200])
                    continue
                if not isinstance(payload, dict):
                    continue

                sid = payload.get("sessionID")
                if isinstance(sid, str) and sid.strip():
                    self._session_id = sid.strip()

                ev_type = payload.get("type")
                part = payload.get("part") if isinstance(payload.get("part"), dict) else {}

                if ev_type == "reasoning":
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        yield AgentEvent("thinking", text)
                elif ev_type == "text":
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        yield AgentEvent("text", text)
                elif ev_type == "tool_use":
                    tool_name = str(part.get("tool") or "tool")
                    call_id = str(part.get("callID") or "")
                    state = part.get("state") if isinstance(part.get("state"), dict) else {}
                    tool_input = state.get("input")
                    summary = _summarize_tool_input(tool_name, tool_input)
                    yield AgentEvent(
                        "tool_use",
                        summary,
                        metadata={
                            "tool_name": tool_name,
                            "tool_use_id": call_id,
                            "title": state.get("title") or "",
                        },
                    )
                    status = state.get("status")
                    output = state.get("output")
                    error = state.get("error")
                    if status in ("completed", "error") or output is not None or error is not None:
                        result_text = str(error if error is not None else (output or ""))
                        yield AgentEvent(
                            "tool_result",
                            result_text,
                            metadata={
                                "tool_name": tool_name,
                                "tool_use_id": call_id,
                                "is_error": status == "error" or error is not None,
                            },
                        )
                elif ev_type == "step_finish":
                    step_id = part.get("id")
                    if isinstance(step_id, str) and step_id:
                        if step_id in step_ids:
                            continue
                        step_ids.add(step_id)
                    reason = part.get("reason")
                    if isinstance(reason, str) and reason.strip():
                        stop_reason = "end_turn" if reason == "stop" else reason
                    tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
                    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                    prompt_complete &= all(type(v) is int and v >= 0 for v in (
                        tokens.get("input"), cache.get("read"), cache.get("write"),
                    ))
                    output_complete &= type(tokens.get("output")) is int and tokens["output"] >= 0
                    reasoning_complete &= type(tokens.get("reasoning")) is int and tokens["reasoning"] >= 0
                    step_in = _safe_int(tokens.get("input"))
                    step_out = _safe_int(tokens.get("output"))
                    step_reason = _safe_int(tokens.get("reasoning"))
                    step_cache_read = _safe_int(cache.get("read"))
                    step_cache_write = _safe_int(cache.get("write"))
                    input_tokens += step_in
                    output_tokens += step_out
                    reasoning_tokens += step_reason
                    cache_read_tokens += step_cache_read
                    cache_write_tokens += step_cache_write
                    prompt_total = step_in + step_cache_read + step_cache_write
                    if prompt_total > 0:
                        last_prompt_tokens = prompt_total
                    step_cost = part.get("cost")
                    if isinstance(step_cost, (int, float)) and not isinstance(step_cost, bool):
                        cost_usd += float(step_cost)
                    if reason not in ("tool-calls", "tool_use"):
                        final_step_received = True
                        break
                elif ev_type == "error":
                    had_error = True
                    err_obj = payload.get("error") or part.get("error") or payload
                    if isinstance(err_obj, dict):
                        err_msg = str(
                            err_obj.get("message")
                            or err_obj.get("data", {}).get("message")
                            or err_obj.get("name")
                            or err_obj
                        )
                    else:
                        err_msg = str(err_obj)
                    stop_reason = "error"
                    yield AgentEvent("error", err_msg)

            if final_step_received:
                try:
                    returncode = await asyncio.wait_for(
                        proc.wait(), timeout=_POST_FINISH_GRACE_SECONDS
                    )
                except asyncio.TimeoutError:
                    await self._terminate_proc(proc)
                    returncode = 0
                stderr_bytes = b""
            else:
                returncode = await proc.wait()
                await stderr_task
                stderr_bytes = b"".join(stderr_chunks)
        finally:
            if proc.returncode is None:
                await self._terminate_proc(proc)
            if not stderr_task.done():
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    pass
            if self._proc is proc:
                self._proc = None

        if self._interrupted:
            yield self._make_turn_end(
                ok=False,
                stop_reason="interrupted",
                started_at=started_at,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning_tokens if reasoning_complete and final_step_received else None,
                prompt_complete=prompt_complete and final_step_received,
                output_complete=output_complete and final_step_received,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                cost_usd=cost_usd,
                last_prompt_tokens=last_prompt_tokens,
                unknown_reason="turn interrupted",
            )
            return

        if returncode != 0:
            had_error = True
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            err_msg = stderr_text or f"opencode exited with code {returncode}"
            stop_reason = "error"
            yield AgentEvent("error", err_msg)

        yield self._make_turn_end(
            ok=not had_error,
            stop_reason=stop_reason,
            started_at=started_at,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens if reasoning_complete and final_step_received else None,
            prompt_complete=prompt_complete and final_step_received,
            output_complete=output_complete and final_step_received,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            cost_usd=cost_usd,
            last_prompt_tokens=last_prompt_tokens,
            unknown_reason=None if last_prompt_tokens is not None else "no usage reported by opencode",
        )

    def _make_turn_end(
        self,
        *,
        ok: bool,
        stop_reason: str,
        started_at: float,
        input_tokens: int,
        output_tokens: int,
        reasoning_tokens: int | None,
        prompt_complete: bool = False,
        output_complete: bool = False,
        cache_read_tokens: int,
        cache_write_tokens: int,
        cost_usd: float,
        last_prompt_tokens: int | None,
        unknown_reason: str | None,
    ) -> AgentEvent:
        turn_usage = TurnUsage(
            AggregateUsage.normalized(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                accuracy="reported" if prompt_complete and output_complete else "unknown",
                cache_read_tokens=cache_read_tokens,
                cache_create_tokens=cache_write_tokens,
            ),
            current_context(
                last_prompt_tokens,
                self._context_limit,
                unknown_reason=unknown_reason or "context size unavailable",
            ),
        )
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        prompt_sum = input_tokens + cache_read_tokens + cache_write_tokens
        cache_hit = round(100.0 * cache_read_tokens / prompt_sum, 2) if prompt_complete and prompt_sum else None
        return AgentEvent(
            "turn_end",
            f"stop_reason={stop_reason}",
            metadata={
                "event_id": str(uuid4()),
                "session_id": self._session_id,
                "ok": ok,
                "stop_reason": stop_reason,
                "num_turns": 1,
                "cost_usd": cost_usd,
                "cost_usd_cached": cost_usd,
                "cost_is_delta": True,
                "cache_hit": cache_hit,
                "billing_mode": "free" if is_free_opencode_model(self.model) else "payg",
                "turn_duration_ms": duration_ms,
                "reasoning_tokens": reasoning_tokens,
                "duration_basis": "turn",
                **turn_usage.metadata(output_complete=output_complete),
            },
            usage=turn_usage,
        )

    async def _terminate_proc(self, proc: asyncio.subprocess.Process) -> bool:
        if proc.returncode is not None:
            return False
        try:
            proc.terminate()
        except ProcessLookupError:
            return False
        try:
            await asyncio.wait_for(proc.wait(), timeout=_INTERRUPT_GRACE_SECONDS)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        return True

    async def interrupt(self) -> bool:
        self._interrupted = True
        proc = self._proc
        if proc is None:
            return False
        return await self._terminate_proc(proc)

    def _cleanup_prompt_file(self) -> None:
        if self._prompt_file is not None:
            try:
                self._prompt_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._prompt_file = None

    async def disconnect(self) -> None:
        await self.interrupt()
        self._cleanup_prompt_file()
        self._connected = False
