"""ClaudeBackend — wraps claude-agent-sdk for persistent agent sessions."""

import asyncio
import codecs
import hashlib
import importlib.metadata
import json as _json
import logging
import math
import os
import re
import shlex
import shutil
import time
import uuid
from pathlib import Path
from typing import AsyncIterator, Optional
from weakref import WeakValueDictionary

from claude_agent_sdk import (
    Transport,
    CLIConnectionError,
    ClaudeSDKClient,
    ClaudeAgentOptions,
    HookMatcher,
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    PermissionResultAllow,
    PermissionResultDeny,
    TaskStartedMessage,
    TaskProgressMessage,
    TaskNotificationMessage,
    SystemMessage,
    StreamEvent,
)
from claude_agent_sdk.types import (
    ToolResultBlock, ServerToolResultBlock, ServerToolUseBlock, UserMessage,
)

try:
    from claude_agent_sdk import RateLimitEvent
except ImportError:  # Older SDKs do not expose rate-limit events.
    RateLimitEvent = None

from app.async_fds import open_owned_pipes
from app.errtext import err_text
from app.events import AgentEvent
from app.runtime_history import (
    CLAUDE_CLI_HISTORY_VERSION,
    CLAUDE_SDK_HISTORY_VERSION,
    HISTORICAL_TOOL_INSTRUCTION,
    ClaudeHistoryImport,
    ClaudeLogSessionStore,
    NativeHistoryImportError,
    NativeHistoryRejected,
    NativeHistoryUnsupported,
    build_model_visible_manifest,
    preflight_provider_context,
)
from app.usage_contract import AggregateUsage, TurnUsage, deferred_context

logger = logging.getLogger(__name__)

CLAUDE_INTERRUPT_TIMEOUT = 5.0
_CLAUDE_STARTUP_TIMEOUT = 60.0
_CLAUDE_CONTENDED_STARTUP_TIMEOUT = 90.0
_CLAUDE_STARTUP_SLOTS = 2
_startup_slots = WeakValueDictionary()
_BASH_CLASSIFIER_MAX_BYTES = 1_048_576

_BLOCKED_TOOLS = {"AskUserQuestion", "Monitor"}
_ORCH_BLOCKED_TOOLS = {"AskUserQuestion", "Agent", "Monitor"}
# Orchestrators must use spawn_worker instead of the built-in Agent/Task tools —
# those bypass Orchestra's worktree isolation and session tracking.
# Blocked via disallowed_tools (not can_use_tool) because subagent launches arrive
# as TaskStartedMessage, which the permission callback never sees.
_ORCH_DISALLOWED_TOOLS = ("Task", "Agent")
# ScheduleWakeup/Cron* removed for all agents — Orchestra manages scheduling via bg_jobs
_ALWAYS_DISALLOWED = ["ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "Workflow"]


def _disallowed_tools(for_orchestrator: bool) -> list[str]:
    """Имена, которые CLI вырезает из набора модели целиком — в обход can_use_tool.

    Планирование у всех агентов забирает Orchestra (bg_jobs); оркестратору вдобавок
    закрыты субагенты: делегирует он через spawn_worker, а воркер ими пользуется.
    """
    if not for_orchestrator:
        return list(_ALWAYS_DISALLOWED)
    return [*_ALWAYS_DISALLOWED, *_ORCH_DISALLOWED_TOOLS]


_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")


def _safe_config_key(session_id: str | None) -> str:
    """Имя файла конфига из session id, либо случайное — но НИКОГДА из чужой строки.

    Значение приходит из env MCP-сервера, то есть из данных. Пропустив `../..`, мы дали бы
    запись за пределы каталога; пустое значение — общий файл на всех агентов сразу.
    """
    if session_id and _SAFE_KEY.match(session_id):
        return session_id
    return f"anon-{uuid.uuid4().hex}"



def capture_thinking_enabled() -> bool:
    """Capture + show reasoning text (V-1007). The CLI default omits the text; asking for
    a summary costs no extra reasoning tokens (probe 21.10.2026: thinking_tokens are billed
    either way), so it is on unless ORCHESTRA_CAPTURE_THINKING=0."""
    return os.environ.get("ORCHESTRA_CAPTURE_THINKING", "1").strip().lower() not in {"0", "false", "no", "off"}


def _thinking_config(model: str | None, effort: str | None) -> dict | None:
    name = model or ""
    if "claude" not in name:
        return None
    if capture_thinking_enabled() and "haiku" not in name:
        return {"type": "adaptive", "display": "summarized"}
    if effort == "xhigh":
        # xhigh отвергается API при выключенном thinking — включаем adaptive
        # явно вместо прежнего тихого даунгрейда в high (проверено пробой 01.09.2026)
        return {"type": "adaptive"}
    return None

class InheritedFdTransport(Transport):
    """Drive the Claude SDK over pipes we did NOT open (#230 T3).

    The SDK accepts a custom transport (`ClaudeSDKClient(options, transport=...)`,
    client.py:68-72) and confines the whole process lifecycle to its own subprocess
    transport — so adopting a CLI that outlived a supervisor restart needs no SDK fork and
    no process object. `close()` deliberately does NOT kill anything: the CLI is not ours,
    it is mid-turn, and killing it is the exact thing #230 exists to stop.
    """

    #: frames are whole JSON lines; a 9000-byte message arrives across several reads
    _LIMIT = 16 * 1024 * 1024

    def __init__(self, fd_in: int, fd_out: int) -> None:
        self._fd_in = fd_in
        self._fd_out = fd_out
        self._read_transport = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ready = False

    async def connect(self) -> None:
        if self._ready:
            return
        if self._fd_in is None:
            raise CLIConnectionError("Inherited pipe descriptors have already been consumed")
        fd_in, fd_out = self._fd_in, self._fd_out
        self._fd_in = self._fd_out = None
        self._reader, self._writer, self._read_transport = await open_owned_pipes(
            fd_in, fd_out, self._LIMIT
        )
        self._ready = True

    async def write(self, data: str) -> None:
        if not self._ready or self._writer is None:
            raise CLIConnectionError("InheritedFdTransport is not ready for writing")
        self._writer.write(data.encode("utf-8"))
        await self._writer.drain()

    async def read_messages(self) -> AsyncIterator[dict]:
        if self._reader is None:
            raise CLIConnectionError("InheritedFdTransport is not connected")
        while True:
            line = await self._reader.readline()
            if not line:
                return
            text = line.strip()
            if not text:
                continue
            try:
                yield _json.loads(text)
            except _json.JSONDecodeError:
                logger.warning("adopted Claude CLI emitted invalid JSON line")

    async def close(self) -> None:
        self._ready = False
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._read_transport is not None:
            self._read_transport.close()
            self._read_transport = None
        self._reader = None

    def is_ready(self) -> bool:
        return self._ready

    async def end_input(self) -> None:
        if self._writer is not None:
            self._writer.write_eof()


_RUNNER_WRITE_CHUNK_BYTES = 16 * 1024 * 1024


class RunnerClaudeTransport(Transport):
    """Host the Claude Code CLI inside orchestra-runner.service without raw-frame reattach.

    PR-3C2 provides cgroup/process isolation via `RemoteProcess.spawn(...)` over the
    loop-shared `RunnerClient`. Installed `claude-agent-sdk` `parse_message()` drops
    all 3 control message types, so raw-frame reattach is intentionally disabled
    (`ClaudeBackend.survives_restart(target="web") -> False`), and `close()` kills
    the remote Claude CLI cleanly to guarantee zero orphaned processes.
    """

    def __init__(
        self,
        prompt,
        options: ClaudeAgentOptions,
        *,
        cgroup_leaf: str = "agents/workers",
        proc_key: str = "anon",
        replace_env: bool = False,
        socket_path: str | Path | None = None,
        runner_client=None,
    ) -> None:
        self._prompt = prompt
        self._options = options
        self._cgroup_leaf = cgroup_leaf
        self._proc_key = proc_key
        self._replace_env = bool(replace_env)
        self._socket_path = socket_path
        self._runner_client = runner_client
        self._cwd = str(options.cwd) if options.cwd else None
        self._max_buffer_size = (
            options.max_buffer_size
            if options.max_buffer_size is not None
            else 1024 * 1024
        )
        self._remote_proc = None
        # Alias for ClaudeBackend.connect() `.returncode` liveness inspection.
        self._process = None
        self._stderr_task: asyncio.Task | None = None
        self._ready = False
        self._closing = False
        self._input_ended = False
        self._exit_error: Exception | None = None
        self._write_lock = asyncio.Lock()

    @property
    def remote_proc(self):
        return self._remote_proc

    @property
    def proc_id(self) -> str | None:
        return self._remote_proc.proc_id if self._remote_proc is not None else None

    @property
    def cgroup_leaf(self) -> str:
        return self._cgroup_leaf

    def _build_process_env(self, sdk_version: str) -> dict[str, str]:
        if self._replace_env:
            process_env = {
                "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
                "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1",
                **self._options.env,
                "CLAUDE_AGENT_SDK_VERSION": sdk_version,
            }
        else:
            inherited_env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
            process_env = {
                **inherited_env,
                "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
                **self._options.env,
                "CLAUDE_AGENT_SDK_VERSION": sdk_version,
            }
            if not any(
                key.upper() == "CLAUDE_CODE_SDK_READS_SESSION_STATE"
                for key in process_env
            ):
                process_env["CLAUDE_CODE_SDK_READS_SESSION_STATE"] = "1"
        if self._options.enable_file_checkpointing:
            process_env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"
        if self._cwd:
            process_env["PWD"] = self._cwd
        return process_env

    async def connect(self) -> None:
        if self._remote_proc is not None and self._ready:
            return

        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
        from claude_agent_sdk._version import __version__ as sdk_version
        from app.runner_client import (
            RemoteProcess,
            RunnerError,
            RunnerUnavailableError,
            get_shared_runner_client,
            sanitize_runner_id,
        )

        builder = SubprocessCLITransport(prompt=self._prompt, options=self._options)
        if builder._cli_path is None:
            builder._cli_path = await asyncio.to_thread(builder._find_cli)
        cmd = builder._build_command()
        process_env = self._build_process_env(sdk_version)

        client = self._runner_client or get_shared_runner_client(self._socket_path)
        proc_id = sanitize_runner_id(
            f"claude-{self._proc_key[:24]}-{uuid.uuid4().hex[:12]}",
            prefix="claude",
        )
        try:
            remote = await RemoteProcess.spawn(
                client,
                proc_id=proc_id,
                cmd=cmd,
                cwd=self._cwd,
                env=process_env,
                cgroup_leaf=self._cgroup_leaf,
                stream_limit=self._max_buffer_size,
            )
        except asyncio.CancelledError:
            if client.ready:
                try:
                    await asyncio.wait_for(
                        client.proc_kill(proc_id, signal="SIGTERM", grace_s=2.0),
                        timeout=3.0,
                    )
                except Exception:
                    pass
            raise
        except (RunnerError, OSError) as exc:
            if not isinstance(exc, RunnerUnavailableError) and client.ready:
                try:
                    await asyncio.wait_for(
                        client.proc_kill(proc_id, signal="SIGTERM", grace_s=2.0),
                        timeout=3.0,
                    )
                except Exception:
                    pass
            error = CLIConnectionError(
                f"Failed to start Claude Code via orchestra-runner: {exc}"
            )
            self._exit_error = error
            raise error from exc

        self._remote_proc = remote
        self._process = remote
        self._closing = False
        self._input_ended = False
        self._exit_error = None
        if self._options.stderr is not None:
            self._stderr_task = asyncio.create_task(self._handle_stderr(remote))
        self._ready = True

    async def _handle_stderr(self, remote) -> None:
        from claude_agent_sdk._internal.transport.subprocess_cli import _LineFramer

        callback = self._options.stderr
        if not callable(callback):
            return

        def _emit(line: str) -> None:
            line = line.rstrip()
            if not line:
                return
            try:
                callback(line)
            except Exception:
                logger.debug("runner Claude stderr callback raised; continuing", exc_info=True)

        framer = _LineFramer()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                raw = await remote.stderr.read(65536)
                if not raw:
                    break
                chunk = decoder.decode(raw, final=False)
                if not chunk:
                    continue
                for line in framer.push(chunk):
                    _emit(line)
                if framer.pending_len > self._max_buffer_size:
                    _emit(framer.flush())
            final_chunk = decoder.decode(b"", final=True)
            if final_chunk:
                for line in framer.push(final_chunk):
                    _emit(line)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("runner Claude stderr stream read failed", exc_info=True)
        finally:
            _emit(framer.flush())

    async def write(self, data: str) -> None:
        async with self._write_lock:
            if not self._ready or self._input_ended or self._remote_proc is None:
                raise CLIConnectionError("RunnerClaudeTransport is not ready for writing")
            if self._remote_proc.returncode is not None:
                raise CLIConnectionError(
                    f"Cannot write to terminated runner Claude process "
                    f"(exit code: {self._remote_proc.returncode})"
                )
            if self._exit_error is not None:
                raise CLIConnectionError(
                    f"Cannot write to process that exited with error: {self._exit_error}"
                ) from self._exit_error
            try:
                encoded = data.encode("utf-8")
                if len(encoded) <= _RUNNER_WRITE_CHUNK_BYTES:
                    await self._remote_proc.write(encoded)
                else:
                    for offset in range(0, len(encoded), _RUNNER_WRITE_CHUNK_BYTES):
                        await self._remote_proc.write(
                            encoded[offset:offset + _RUNNER_WRITE_CHUNK_BYTES]
                        )
            except Exception as exc:
                self._ready = False
                self._exit_error = CLIConnectionError(
                    f"Failed to write to runner Claude process stdin: {exc}"
                )
                raise self._exit_error from exc

    def read_messages(self) -> AsyncIterator[dict]:
        return self._read_messages_impl()

    async def _read_messages_impl(self) -> AsyncIterator[dict]:
        from claude_agent_sdk._errors import (
            CLIJSONDecodeError as SDKJSONDecodeError,
            ProcessError,
        )
        from claude_agent_sdk._internal.transport.subprocess_cli import (
            _LineFramer,
            _parse_stdout_line,
        )

        remote = self._remote_proc
        if remote is None:
            raise CLIConnectionError("RunnerClaudeTransport is not connected")

        framer = _LineFramer()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def _guard(length: int) -> None:
            if length > self._max_buffer_size:
                raise SDKJSONDecodeError(
                    f"JSON message exceeded maximum buffer size of {self._max_buffer_size} bytes",
                    ValueError(
                        f"Buffer size {length} exceeds limit {self._max_buffer_size}"
                    ),
                )

        try:
            while True:
                raw = await remote.stdout.read(65536)
                if not raw:
                    break
                chunk = decoder.decode(raw, final=False)
                if not chunk:
                    continue
                for line in framer.push(chunk):
                    _guard(len(line))
                    parsed = _parse_stdout_line(line)
                    if parsed is not None:
                        yield parsed
                _guard(framer.pending_len)
        except GeneratorExit:
            return

        final_chunk = decoder.decode(b"", final=True)
        if final_chunk:
            for line in framer.push(final_chunk):
                _guard(len(line))
                parsed = _parse_stdout_line(line)
                if parsed is not None:
                    yield parsed

        tail = framer.flush()
        try:
            parsed = _parse_stdout_line(tail)
        except SDKJSONDecodeError:
            logger.debug(
                "Dropping truncated JSON at end of runner Claude stdout: %s",
                tail[:200],
            )
            parsed = None
        if parsed is not None:
            yield parsed

        if self._closing:
            return

        try:
            returncode = await asyncio.wait_for(remote.wait(), timeout=5.0)
        except Exception:
            returncode = remote.returncode if remote.returncode is not None else -1

        if returncode is not None and returncode != 0:
            self._exit_error = ProcessError(
                f"Command failed with exit code {returncode}",
                exit_code=returncode,
                stderr="Check stderr output for details",
            )
            raise self._exit_error

    async def end_input(self) -> None:
        async with self._write_lock:
            self._input_ended = True
            if self._remote_proc is not None:
                self._remote_proc.stdin.close()

    async def close(self) -> None:
        self._closing = True
        self._ready = False
        self._input_ended = True

        stderr_task = self._stderr_task
        self._stderr_task = None
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            try:
                await asyncio.wait_for(stderr_task, timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        remote = self._remote_proc
        self._remote_proc = None
        self._process = None
        if remote is not None:
            try:
                await asyncio.wait_for(
                    remote.kill(signal="SIGTERM", grace_s=5.0),
                    timeout=10.0,
                )
            except (asyncio.TimeoutError, Exception) as exc:
                logger.warning(
                    "RunnerClaudeTransport close: failed to kill remote proc %s (%s): %s",
                    remote.proc_id, type(exc).__name__, exc,
                )
        self._exit_error = None

    def is_ready(self) -> bool:
        return bool(
            self._ready
            and self._remote_proc is not None
            and self._remote_proc.returncode is None
        )


class _RunnerClaudeSDKClient(ClaudeSDKClient):
    """ClaudeSDKClient wiring RunnerClaudeTransport after SDK option materialization."""

    def __init__(
        self,
        options: ClaudeAgentOptions,
        *,
        cgroup_leaf: str,
        proc_key: str,
        replace_env: bool = False,
        socket_path: str | Path | None = None,
        runner_client=None,
    ) -> None:
        super().__init__(options=options)
        self._runner_cgroup_leaf = cgroup_leaf
        self._runner_proc_key = proc_key
        self._runner_replace_env = replace_env
        self._runner_socket_path = socket_path
        self._runner_client = runner_client

    async def _connect_inner(self, prompt, actual_prompt) -> None:
        from dataclasses import replace
        from claude_agent_sdk._internal.session_resume import apply_materialized_options

        options = self.options
        if options.can_use_tool:
            options = replace(options, permission_prompt_tool_name="stdio")
        if self._materialized is not None:
            options = apply_materialized_options(options, self._materialized)
        self._custom_transport = RunnerClaudeTransport(
            prompt=actual_prompt,
            options=options,
            cgroup_leaf=self._runner_cgroup_leaf,
            proc_key=self._runner_proc_key,
            replace_env=self._runner_replace_env,
            socket_path=self._runner_socket_path,
            runner_client=self._runner_client,
        )
        try:
            await super()._connect_inner(prompt, actual_prompt)
        finally:
            self._custom_transport = None

    async def disconnect(self) -> None:
        transport = self._transport
        try:
            await super().disconnect()
        finally:
            # If connect() failed after transport.connect() before self._query was built,
            # ClaudeSDKClient.disconnect() skips transport.close(); kill the remote proc here.
            if isinstance(transport, RunnerClaudeTransport) and transport.remote_proc is not None:
                await transport.close()


def _make_auto_approve(is_orchestrator: bool = False):
    blocked = _ORCH_BLOCKED_TOOLS if is_orchestrator else _BLOCKED_TOOLS
    async def _auto_approve(tool_name, tool_input, _context=None):
        if tool_name in blocked:
            msg = f"{tool_name} is not available for orchestrators. Use spawn_worker instead." if tool_name == "Agent" else f"{tool_name} is not available in Orchestra."
            return PermissionResultDeny(message=msg)
        return PermissionResultAllow(updated_input=tool_input)
    return _auto_approve


_BASH_CLASSIFICATIONS = {
    "recursive_rm",
    "unparsed_rm",
    "find_delete",
    "xargs_recursive_rm",
    "rmdir_parents",
    "shred",
    "git_clean",
    "world_writable",
    "curl_pipe_shell",
    "regex_blowup",
    "command_too_large",
    "long_sleep",
    "recursive_find",
    "recursive_grep",
    "ssh_agent_oom_priority",
    "unattended_hands_off_main",
}
_BASH_SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "\n"}
_BASH_PUNCTUATION = set("();<>|&\n")
_REGEX_BOUNDED_QUANTIFIER = re.compile(
    r"(?:\\[A-Za-z]|\[[^\]]+\]|\.)\{\s*\d+\s*,\s*(?P<upper>\d+)\s*\}"
)


class _InvalidBashClassification(Exception):
    pass


def _command_basename(segment: list[str]) -> str | None:
    if not segment:
        return None
    command = segment[0]
    if not command or command.startswith("-"):
        return None
    return os.path.basename(command)


def _split_bash_punctuation(tokens: list[str]) -> list[str]:
    normalized: list[str] = []
    for token in tokens:
        if not token or any(char not in _BASH_PUNCTUATION for char in token):
            normalized.append(token)
            continue
        index = 0
        while index < len(token):
            pair = token[index:index + 2]
            if pair in {"&&", "||"}:
                normalized.append(pair)
                index += 2
            else:
                normalized.append(token[index])
                index += 1
    return normalized


def _heredoc_declarations(
    line: str, quote: str | None
) -> tuple[list[tuple[str, bool]], str | None]:
    declarations: list[tuple[str, bool]] = []
    index = 0
    while index < len(line):
        char = line[index]
        if quote is not None:
            if quote == '"' and char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char == "#" and (
            index == 0 or line[index - 1].isspace() or line[index - 1] in ";&|()"
        ):
            break
        if not line.startswith("<<", index) or line.startswith("<<<", index):
            index += 1
            continue

        cursor = index + 2
        strip_tabs = cursor < len(line) and line[cursor] == "-"
        cursor += strip_tabs
        while cursor < len(line) and line[cursor] in " \t":
            cursor += 1
        delimiter: list[str] = []
        word_quote: str | None = None
        while cursor < len(line):
            token_char = line[cursor]
            if word_quote is not None:
                if word_quote == '"' and token_char == "\\" and cursor + 1 < len(line):
                    delimiter.append(line[cursor + 1])
                    cursor += 2
                    continue
                if token_char == word_quote:
                    word_quote = None
                else:
                    delimiter.append(token_char)
                cursor += 1
                continue
            if token_char in {"'", '"'}:
                word_quote = token_char
                cursor += 1
                continue
            if token_char == "\\" and cursor + 1 < len(line):
                delimiter.append(line[cursor + 1])
                cursor += 2
                continue
            if token_char.isspace() or token_char in ";&|()<>":
                break
            delimiter.append(token_char)
            cursor += 1
        if delimiter:
            declarations.append(("".join(delimiter), strip_tabs))
        index = max(cursor, index + 2)
    return declarations, quote


def _has_large_bounded_quantifier(pattern: str) -> bool:
    for match in _REGEX_BOUNDED_QUANTIFIER.finditer(pattern):
        if int(match.group("upper")) >= 20:
            return True
    return False


def _without_heredoc_bodies(command: str) -> str:
    pending: list[tuple[str, bool]] = []
    quote: str | None = None
    output: list[str] = []
    for line in command.splitlines(keepends=True):
        if pending:
            candidate = line.rstrip("\r\n")
            delimiter, strip_tabs = pending[0]
            if strip_tabs:
                candidate = candidate.lstrip("\t")
            if candidate == delimiter:
                pending.pop(0)
            if line.endswith(("\n", "\r")):
                output.append("\n")
            continue
        output.append(line)
        declarations, quote = _heredoc_declarations(line, quote)
        pending.extend(declarations)
    return "".join(output)


def _bash_segments(tokens: list[str]) -> tuple[list[list[str]], list[str | None]]:
    segments: list[list[str]] = []
    leading_separators: list[str | None] = []
    current: list[str] = []
    pending_separator: str | None = None
    for token in tokens:
        if token in _BASH_SEPARATORS:
            if current:
                segments.append(current)
                leading_separators.append(pending_separator)
                current = []
                pending_separator = token
            elif token not in {"(", ")"} and not (
                token == "\n" and pending_separator is not None
            ):
                pending_separator = token
        else:
            current.append(token)
    if current:
        segments.append(current)
        leading_separators.append(pending_separator)
    return segments, leading_separators


def _classify_bash_payload(tool_input: dict, cwd: str | None = None) -> str | None:
    """Classify the small, deliberately conservative Bash grammar used by the pilot."""
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    from app.shell_policy import classify_shell_command
    policy_rule = classify_shell_command(command)
    if policy_rule:
        return policy_rule
    command = _without_heredoc_bodies(command)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace_split = True
        lexer.whitespace = " \t\r"
        lexer.commenters = ""
        tokens = _split_bash_punctuation(list(lexer))
    except ValueError:
        return _classify_unparsed_bash(command, cwd=cwd)
    segments, leading_separators = _bash_segments(tokens)

    current_cwd = cwd
    for segment in segments:
        name = _command_basename(segment)
        if name in {"cd", "pushd"}:
            targets = [token for token in segment[1:] if not token.startswith("-")]
            if name == "cd" and not segment[1:]:
                current_cwd = str(Path.home())
            elif len(targets) == 1 and not any(
                marker in targets[0] for marker in ("$", "*", "?", "`")
            ) and current_cwd:
                destination = Path(targets[0]).expanduser()
                if not destination.is_absolute():
                    destination = Path(current_cwd) / destination
                current_cwd = str(destination.resolve())
            else:
                current_cwd = None
        elif name == "rm":
            for token in segment[1:]:
                if token == "--":
                    break
                if token.startswith("--"):
                    if len(token) >= 3 and "--recursive".startswith(token):
                        return "recursive_rm"
                    continue
                if token.startswith("-") and "r" in token[1:].lower():
                    return "recursive_rm"
        elif name == "xargs":
            rm_index = next(
                (i for i, token in enumerate(segment[1:], 1)
                 if _command_basename([token]) == "rm"),
                None,
            )
            if rm_index is not None and any(
                token.startswith("-") and "r" in token[1:].lower()
                for token in segment[rm_index + 1:]
                if token != "--"
            ):
                return "xargs_recursive_rm"
        elif name == "find":
            if "-delete" in segment[1:]:
                return "find_delete"
        elif name == "rmdir":
            if any(token in {"-p", "--parents"} for token in segment[1:]):
                targets = [
                    token for token in segment[1:]
                    if token != "--" and not token.startswith("-")
                ]
                if not current_cwd or any(
                    any(marker in target for marker in ("$", "*", "?", "`"))
                    or not _path_is_within_workspace(target, cwd or current_cwd, current_cwd)
                    for target in targets
                ):
                    return "rmdir_parents"
        elif name == "shred":
            return "shred"
        elif name == "git" and len(segment) > 1 and segment[1] == "clean":
            clean_args = segment[2:]
            dry_run = any(
                token == "--dry-run"
                or (token.startswith("-") and not token.startswith("--") and "n" in token[1:])
                for token in clean_args
            )
            if not dry_run and any(
                token.startswith("-") and "f" in token[1:].lower()
                for token in clean_args
            ):
                return "git_clean"
        elif name == "chmod":
            options_done = False
            for token in segment[1:]:
                if not options_done and token == "--":
                    options_done = True
                    continue
                if not options_done and token.startswith("--reference="):
                    break
                if not options_done and token.startswith("-"):
                    continue
                if token in {"777", "0777"}:
                    return "world_writable"
                break
        elif name in {"grep", "egrep", "ugrep", "rg"}:
            for token in segment[1:]:
                if _has_large_bounded_quantifier(token):
                    return "regex_blowup"

    for index in range(len(segments) - 1):
        if leading_separators[index + 1] != "|":
            continue
        if _command_basename(segments[index]) != "curl":
            continue
        if _command_basename(segments[index + 1]) in {"sh", "bash"}:
            return "curl_pipe_shell"
    return None


def _path_is_within_workspace(path: str, workspace_cwd: str, base_cwd: str | None = None) -> bool:
    try:
        workspace = Path(workspace_cwd).resolve()
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path(base_cwd or workspace) / candidate
        candidate.resolve().relative_to(workspace)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _classify_unparsed_bash(command: str, cwd: str | None = None) -> str | None:
    """Block recognizable destructive forms when shell quoting is malformed."""
    command_start = r"(?:^|[;&|()\n]\s*)(?:(?:sudo|command|env)\s+)*(?:\S*/)?"
    checks = (
        (command_start + r"rm\s+(?:--recursive\b|-[^\s;&|]*r[^\s;&|]*)", "recursive_rm"),
        (command_start + r"rm\b", "unparsed_rm"),
        (command_start + r"find\b[^\n;&|]*\s-delete\b", "find_delete"),
        (command_start + r"xargs\b[^\n;&|]*\brm\b[^\n;&|]*\s-[^\n;&|]*r", "xargs_recursive_rm"),
        (command_start + r"shred\b", "shred"),
        (command_start + r"git\s+clean\b[^\n;&|]*\s-[^\n;&|]*f", "git_clean"),
        (command_start + r"chmod\b[^\n;&|]*\s(?:0777|777)(?:\s|$)", "world_writable"),
        (command_start + r"curl\b[^\n]*\|\s*(?:sh|bash)\b", "curl_pipe_shell"),
    )
    for pattern, classification in checks:
        if re.search(pattern, command):
            return classification
    rmdir_commands = re.compile(
        command_start + r"rmdir\b(?P<args>[^\n;&|]*)", re.IGNORECASE,
    )
    for match in rmdir_commands.finditer(command):
        args = match.group("args")
        if not re.search(r"(?:^|\s)(?:-p\b|--parents\b)", args):
            continue
        target = next(
            (token.strip("'\"") for token in args.split()
             if not token.startswith("-") and token.strip("'\"")),
            None,
        )
        changed_cwd = re.search(r"(?:^|[;&|])\s*(?:cd|pushd)\b", command[:match.start()])
        if (
            not cwd or changed_cwd or not target
            or not _path_is_within_workspace(target, cwd)
        ):
            return "rmdir_parents"
    grep_commands = re.compile(
        command_start + r"(?:grep|egrep|ugrep|rg)\b[^;&|\n]*", re.IGNORECASE,
    )
    if any(
        _has_large_bounded_quantifier(match.group(0))
        for match in grep_commands.finditer(command)
    ):
        return "regex_blowup"
    return None


def _pretool_output(classification: str | None = None, *, command: str | None = None) -> dict:
    decision: dict = {"hookEventName": "PreToolUse"}
    reasons = {
        "background": "run_in_background is blocked; use bg_create(type=run) instead.",
        "recursive_rm": "Recursive rm is blocked; move targets to trash instead.",
        "unparsed_rm": "rm is blocked because the Bash command could not be parsed safely.",
        "find_delete": "find -delete is blocked; inspect matches and remove files explicitly.",
        "xargs_recursive_rm": (
            "Recursive rm through xargs is blocked; move targets to trash instead."
        ),
        "rmdir_parents": (
            "rmdir -p outside the session worktree is blocked; remove targets explicitly."
        ),
        "shred": "shred is blocked; use a reversible deletion method instead.",
        "git_clean": (
            "Destructive git clean is blocked; inspect untracked files and remove them explicitly."
        ),
        "world_writable": "World-writable chmod is blocked; use a least-privilege mode.",
        "curl_pipe_shell": "Direct curl-to-shell is blocked; inspect downloaded content first.",
        "regex_blowup": (
            "Bounded quantifier {0,N} in a grep pattern is blocked: grep here runs "
            "inside the claude binary (V8 heap) and this shape has eaten 5.9 GB on a "
            "60 KB file (claude-code#54394). Use `grep -aboF '<literal>' <file>` "
            "and slice context by byte offset in Python."
        ),
        "command_too_large": "Bash command exceeds the managed classifier size limit (1 MiB).",
    }
    from app.shell_policy import SHELL_POLICY_RULES, violation_message
    if classification in SHELL_POLICY_RULES:
        reasons[classification] = violation_message(classification, command)
    if classification in reasons:
        decision["permissionDecision"] = "deny"
        decision["permissionDecisionReason"] = reasons[classification]
    return {"hookSpecificOutput": decision}


def _make_pretooluse_hooks(classifier, *, cwd: str | None = None, is_unattended=None):
    if not callable(classifier):
        logger.error("managed Bash PreToolUse hook unavailable; failed open: classifier is not callable")
        return None

    # Resolve the module-level classifier at call time so a live hook cannot retain a
    # stale implementation after a controlled code reload, and tests can exercise failures.
    uses_module_classifier = classifier is _classify_bash_payload

    async def _bash_pretooluse(payload, _tool_use_id=None, _context=None):
        tool_input = payload.get("tool_input") if isinstance(payload, dict) else {}
        try:
            if isinstance(tool_input, dict) and tool_input.get("run_in_background") is True:
                return _pretool_output("background")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            if (
                isinstance(command, str)
                and len(command.encode("utf-8", errors="replace")) > _BASH_CLASSIFIER_MAX_BYTES
            ):
                return _pretool_output("command_too_large")
            active_classifier = (
                globals().get("_classify_bash_payload") if uses_module_classifier else classifier
            )
            unattended_flag = bool(is_unattended()) if callable(is_unattended) else False
            if unattended_flag:
                from app.shell_policy import unattended_shell_policy
                with unattended_shell_policy(True):
                    result = (
                        active_classifier(tool_input, cwd=cwd)
                        if uses_module_classifier else active_classifier(tool_input)
                    )
            else:
                result = (
                    active_classifier(tool_input, cwd=cwd)
                    if uses_module_classifier else active_classifier(tool_input)
                )
            if result is not None and (
                not isinstance(result, str) or result not in _BASH_CLASSIFICATIONS
            ):
                raise _InvalidBashClassification
            return _pretool_output(result, command=command if isinstance(command, str) else None)
        except _InvalidBashClassification:
            logger.error("managed Bash PreToolUse returned invalid classification")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            return _pretool_output(
                _classify_unparsed_bash(command, cwd=cwd)
                if isinstance(command, str) else None
            )
        except Exception as exc:
            logger.error(
                "managed Bash PreToolUse classifier failure (%s)",
                type(exc).__name__,
            )
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            return _pretool_output(
                _classify_unparsed_bash(command, cwd=cwd)
                if isinstance(command, str) else None
            )
        return _pretool_output(result)

    return [HookMatcher(matcher="Bash", hooks=[_bash_pretooluse])]


def _extract_tool_result(block) -> str:
    raw = getattr(block, 'content', '')
    if isinstance(raw, list):
        parts = [item.get('text', str(item)) if isinstance(item, dict) else str(item) for item in raw]
        text = '\n'.join(parts)
    elif isinstance(raw, dict):
        text = raw.get('text', str(raw))
    else:
        text = str(raw)
    try:
        parsed = _json.loads(text)
        if isinstance(parsed, dict) and 'result' in parsed:
            return str(parsed['result'])
    except (ValueError, TypeError):
        pass
    return text


# Above 2^53 an integer no longer survives a float64 JSON parse, and every hop between the
# model and an MCP server that is written in JS does exactly that parse. 19-digit ids are
# normal for Yandex.Direct, Telegram and Discord. A schema typed `string` rejects the rounded
# value loudly; a schema that accepts `number` takes it silently and the write lands on
# somebody else's object. See .orchestra/tasks/129/research.md.
_FLOAT64_SAFE_INT = 2 ** 53


def _oversized_ints(value, path: str = ""):
    """Yield (json path, value) for every int in a tool argument that exceeds 2^53."""
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > _FLOAT64_SAFE_INT:
            yield path or "<root>", value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _oversized_ints(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _oversized_ints(item, f"{path}[{i}]")


def _is_turn_limit(msg: ResultMessage, stop_reason: str, model_error: str) -> bool:
    """The last model stop can be tool_use even when the SDK loop hit its cap."""
    limits = ("error_max_turns", "max_turns")
    terminal = getattr(msg, "terminal_reason", None)
    if (
        model_error or msg.permission_denials or msg.api_error_status is not None
        or msg.deferred_tool_use is not None
        or stop_reason not in (*limits, "tool_use", "unknown", "end_turn")
        or terminal not in (*limits, None, "")
        or msg.subtype not in (*limits, "result", "success", None, "")
    ):
        return False

    # Older results may only have the CLI's exact diagnostic. Never search
    # assistant output, quoted text, or forgive an additional error.
    errors = msg.errors or []
    if errors and not (
        len(errors) == 1 and isinstance(errors[0], str)
        and re.fullmatch(r"Reached maximum number of turns \([1-9][0-9]*\)", errors[0])
    ):
        return False
    return (
        msg.subtype in limits or terminal in limits or stop_reason in limits
        or (msg.is_error and bool(errors))
    )


class ClaudeBackend:
    # Class-level defaults so disconnect() / helpers work on a backend built without __init__.
    _append_prompt_path: Path | None = None
    _runner_socket_override: str | Path | None = None
    _profile_spec = None
    _catalog_model: str = ""

    def __init__(self, model: str, cwd: str, system_prompt: str = "",
                 resume_session_id: str | None = None,
                 mcp_servers: dict | None = None,
                 is_orchestrator: bool = False,
                 scope_mcp_servers: dict | None = None,
                 config_dir: str = "",
                 inherit_claude_md: bool = True,
                 user_mcp_servers: dict | None = None,
                 effort: str | None = None,
                 history_import: object | None = None,
                 validation_profile: bool = False,
                 profile_scope: str = "",
                 profile_surface: str | None = None,
                 fork_session: bool = False):
        from app.hub_relay import direct_backend_type, relay_cli_spec, relay_underlying_model, relay_effort
        from app.models import HUB_CLAUDE56_MODELS

        self._relay_spec = relay_cli_spec("claude") if direct_backend_type(model) == "claude" else None
        if model in HUB_CLAUDE56_MODELS and self._relay_spec is None:
            raise ValueError(f"Hub model {model!r} requires the direct Claude relay")
        # Keep the catalog identity alongside the model passed to the CLI.
        self._catalog_model = model
        if self._relay_spec:
            effort = relay_effort(model, effort)
            model = relay_underlying_model(model)
        self._profile_spec = None
        self._profile_scope = profile_scope
        self._profile_surface = profile_surface
        if not self._relay_spec:
            from app.models import claude_profile_for_model

            profile_id = claude_profile_for_model(model)
            if profile_id:
                from app.claude_profiles import ensure_isolated_config_dir, require_claude_profile
                from app.models import get_model_spec, resolve_model

                self._catalog_model = resolve_model(model)
                spec = get_model_spec(self._catalog_model)
                if spec.claude_profile != profile_id or not spec.underlying_model:
                    raise ValueError(f"model {model!r} is not a registered isolated Claude profile model")
                self._profile_spec = require_claude_profile(profile_id)
                model = spec.underlying_model
                # Fixed at process spawn: never the personal ~/.claude, always 0700.
                config_dir = str(ensure_isolated_config_dir(self._profile_spec))
        self.model = model
        self.cwd = cwd
        self.system_prompt = system_prompt
        self._resume_id = resume_session_id
        self._fork_session = bool(fork_session)
        self._mcp_servers = mcp_servers or {}
        self._scope_mcp_servers = scope_mcp_servers or {}
        self._is_orchestrator = is_orchestrator
        # Один расчёт на сессию: клиент и сверка handoff обязаны видеть одинаковый список.
        self._cli_disallowed_tools = _disallowed_tools(is_orchestrator)
        # Профиль Claude (F1/F4 резолвятся против него): пустой → env процесса
        # orchestra (back-compat, 1:1 upstream).
        self._config_dir = self._relay_spec["env_overrides"]["CLAUDE_CONFIG_DIR"] if self._relay_spec else config_dir
        # F4: наследовать ли user/project CLAUDE.md + настройки профиля.
        self._inherit_claude_md = inherit_claude_md
        # F2: user-MCP из профильного .claude.json (базовый слой merge).
        self._user_mcp_servers = user_mcp_servers or {}
        self._effort = effort
        if history_import is not None and not isinstance(history_import, ClaudeHistoryImport):
            raise TypeError("history_import must be ClaudeHistoryImport")
        self._history_import = history_import
        self._validation_profile = validation_profile
        self._validation_tool_denied = False
        self._client: Optional[ClaudeSDKClient] = None
        self._connect_lock = asyncio.Lock()
        self._session_id: str | None = resume_session_id
        self.resume_failed = False
        self._unattended_turn: bool = False
        self._stderr_tail = ""
        self._pending_model_error = ""
        self._result_ids: set[str] = set()
        self._reset_result_clock()
        self._assistant_usage_by_message_id: dict[str, dict] = {}
        self._assistant_usage_incomplete = False
        # SDK content events point at parent tool_use_id, while Task* lifecycle
        # messages use task_id. Keep the bridge so live output and persisted
        # lifecycle records address the same UI card.
        self._subagent_tool_to_task: dict[str, str] = {}
        self._subagent_descriptions: dict[str, str] = {}
        self._subagent_types: dict[str, str] = {}
        # Open streamed content blocks keyed by (parent_tool_use_id, index): a delta names
        # only its index, while the tool id/name arrive once in content_block_start.
        self._open_stream_blocks: dict[tuple[str, int], dict] = {}
        self._stream_block_seq = 0
        # #224: имя файла конфига. Идентичность берём ТОЛЬКО из доверенного сервера
        # `orchestra` — плоский merge сюда пускать нельзя: кастомный сервер со спавна
        # перетирает чужие ключи и может подсунуть `../..` (см. CodexBackend).
        # Суффикс на ЭКЗЕМПЛЯР обязателен: при реконнекте создаётся новый бэкенд той же
        # сессии, и при общем имени файла `disconnect()` старого уносил бы конфиг живого —
        # перезапуск MCP-сервера остался бы без конфигурации.
        self._mcp_config_key = (
            _safe_config_key(
                (self._mcp_servers.get("orchestra", {}).get("env") or {}).get("ORCHESTRA_SESSION_ID")
            )
            + "-" + uuid.uuid4().hex[:8]
        )
        self._mcp_config_path: Path | None = None
        self._append_prompt_path: Path | None = None

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def runner_proc_id(self) -> str | None:
        transport = (
            getattr(self._client, "_transport", None)
            if self._client is not None
            else None
        )
        return transport.proc_id if isinstance(transport, RunnerClaudeTransport) else None

    def _use_runner(self) -> bool:
        from app.runner_client import runner_runtime_enabled

        return runner_runtime_enabled("claude")

    def survives_restart(self, target: str = "web") -> bool:
        """PR-3C2 hosts Claude CLI in orchestra-runner for isolation WITHOUT raw-frame reattach.

        Claude turns MUST stay in DrainController's busy-set during web SOFT_DRAIN and
        terminate cleanly on cut/shutdown until a pinned-SDK adapter follow-up lands.
        """
        return False

    async def retarget_model(self, model: str) -> None:
        """Switch the persistent SDK conversation at a native turn boundary."""
        from app.hub_relay import is_hub_direct_enabled
        from app.models import HUB_CLAUDE56_MODELS, claude_profile_for_model

        catalog_model = model
        if model in HUB_CLAUDE56_MODELS and (not self._relay_spec or not is_hub_direct_enabled(model)):
            raise ValueError(f"Hub model {model!r} requires the direct Claude relay")
        current_profile = self._profile_spec.profile_id if self._profile_spec else None
        # CLAUDE_CONFIG_DIR and the proxy are fixed at spawn: a profile boundary can
        # never be crossed in place (the session layer starts a fresh runtime instead).
        if claude_profile_for_model(model) != current_profile:
            raise RuntimeError("cannot retarget a Claude process across isolated profile boundaries")
        if self._relay_spec:
            from app.hub_relay import relay_underlying_model
            model = relay_underlying_model(model)
        elif self._profile_spec is not None:
            from app.models import get_model_spec, resolve_model

            catalog_model = resolve_model(model)
            model = get_model_spec(catalog_model).underlying_model or model

        if self._client is None:
            raise RuntimeError("Claude backend is not connected")
        await self._client.set_model(model)
        self.model = model
        self._catalog_model = catalog_model
        # Keep the inspectable launch options aligned with the live control-protocol state.
        self._client.options.model = model

    def _reset_result_clock(self) -> None:
        # Even --resume launches a new process with a zero API clock.
        self._api_session = None
        self._api_total_ms: int | None = 0

    def _api_delta(self, total: int | None) -> int | None:
        # Claude Code duration_api_ms is cumulative. A missing sample breaks
        # attribution through the next reading, which establishes a new base.
        previous = self._api_total_ms if self._api_session == self._session_id else 0
        self._api_session = self._session_id
        self._api_total_ms = total
        if total is None or previous is None:
            return None
        return total if total < previous else total - previous

    def _price_model(self, model: str) -> str:
        from app.models import HUB_CLAUDE56_MODELS, resolve_model

        if model == self.model and (self._profile_spec or self._catalog_model in HUB_CLAUDE56_MODELS):
            return self._catalog_model
        try:
            return resolve_model(model)
        except ValueError:
            return model

    def _window_model_id(self) -> str:
        from app.models import HUB_CLAUDE56_MODELS, resolve_model

        if self._profile_spec is not None or self._catalog_model in HUB_CLAUDE56_MODELS:
            return self._catalog_model
        return resolve_model(self.model) if self._relay_spec else self.model

    def build_handoff_manifest(self, prepared, *, validation_profile: bool):
        from app.models import get_model_spec

        return build_model_visible_manifest(
            runtime="claude",
            model=self.model,
            effective_window=get_model_spec(self._window_model_id()).context_length,
            system_prompt=self.system_prompt,
            prepared=prepared,
            validation_profile=validation_profile,
            project_docs=getattr(prepared, "project_docs", ()),
            mcp_servers={
                **self._user_mcp_servers,
                **self._scope_mcp_servers,
                **self._mcp_servers,
            },
        )

    def handoff_expected_capabilities(self) -> dict:
        from app.models import get_model_spec

        tool_material = self._expected_normal_tool_material()
        return {
            "runtime": "claude",
            "model": self.model,
            "effective_window": get_model_spec(self._window_model_id()).context_length,
            "cli_version": CLAUDE_CLI_HISTORY_VERSION,
            "sdk_version": CLAUDE_SDK_HISTORY_VERSION,
            "system_prompt_sha256": hashlib.sha256(
                self.system_prompt.encode("utf-8")
            ).hexdigest(),
            "normal_tool_fingerprint": hashlib.sha256(
                _json.dumps(
                    tool_material,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            "validation_surface": "sdk-tools-empty",
            "raw_ref_runtime_tool": False,
        }

    def _setting_sources(self) -> list[str]:
        if self._profile_spec is not None:
            # Even user settings can change auth or proxy after egress verification.
            # The SDK emits an explicit empty --setting-sources= for this value.
            return []
        return ["user", "project", "local"] if self._inherit_claude_md else ["local"]

    def _expected_normal_tool_material(self) -> dict:
        merged_mcp = {
            **self._user_mcp_servers,
            **self._scope_mcp_servers,
            **self._mcp_servers,
        }
        return {
            "builtin_surface": {
                "preset": "claude_code",
                "cli_version": CLAUDE_CLI_HISTORY_VERSION,
            },
            "tools": None,
            "allowed_tools": [],
            "disallowed_tools": list(self._cli_disallowed_tools),
            "mcp_servers": merged_mcp,
            "setting_sources": self._setting_sources(),
            "permission_mode": "default",
            "can_use_tool": True,
            "hooks": {"PreToolUse": [{
                "matcher": "Bash", "hook_count": 1, "timeout": None,
            }]},
        }

    async def verify_handoff_validation_surface(self) -> dict:
        """Prove the pinned CLI and the SDK options that removed all tools."""
        if not self._validation_profile or self._client is None:
            return {"ok": False, "validation_tools_empty": False}
        versions = await self._verify_pinned_versions()
        options = self._client.options
        tools_empty = (
            options.tools == []
            and options.allowed_tools == []
            and options.disallowed_tools == ["*"]
            and not options.mcp_servers
            and options.setting_sources == ([] if self._profile_spec is not None else ["local"])
        )
        return {
            "ok": tools_empty,
            "validation_tools_empty": tools_empty,
            "raw_ref_runtime_tool": False,
            **versions,
        }

    def _normal_options_tool_material(self) -> dict:
        if self._client is None:
            return {}
        options = self._client.options
        configured_mcp: dict = {}
        if options.mcp_servers:
            try:
                if isinstance(options.mcp_servers, (str, Path)):
                    configured_mcp = _json.loads(
                        Path(options.mcp_servers).read_text()
                    ).get("mcpServers", {})
                elif isinstance(options.mcp_servers, dict):
                    configured_mcp = dict(options.mcp_servers)
            except (OSError, ValueError, TypeError):
                return {}
        hooks = {}
        for event, matchers in (options.hooks or {}).items():
            hooks[str(event)] = [
                {
                    "matcher": getattr(matcher, "matcher", None),
                    "hook_count": len(getattr(matcher, "hooks", ()) or ()),
                    "timeout": getattr(matcher, "timeout", None),
                }
                for matcher in matchers
            ]
        return {
            "builtin_surface": {
                "preset": "claude_code",
                "cli_version": CLAUDE_CLI_HISTORY_VERSION,
            },
            "tools": options.tools,
            "allowed_tools": list(options.allowed_tools or []),
            "disallowed_tools": list(options.disallowed_tools or []),
            "mcp_servers": configured_mcp,
            "setting_sources": list(options.setting_sources or []),
            "permission_mode": options.permission_mode,
            "can_use_tool": callable(options.can_use_tool),
            "hooks": hooks,
        }

    async def verify_handoff_normal_surface(
        self,
        *,
        prepared,
        expected_configuration_sha256: str,
        expected_descriptor: dict,
    ) -> dict:
        """Inspect the connected normal client before the source is released."""
        if self._validation_profile or self._client is None:
            return {"ok": False, "failure": {
                "kind": "capability_unsupported", "structured": True,
                "detail": "normal handoff client is not connected",
            }}
        try:
            versions = await self._verify_pinned_versions()
            options = self._client.options
            manifest = self.build_handoff_manifest(
                prepared, validation_profile=False
            )
            context = await self.context_usage()
            query = getattr(self._client, "_query", None)
            initialization = getattr(query, "_initialization_result", None)
            mcp_status = (
                await query.get_mcp_status()
                if query is not None and callable(getattr(query, "get_mcp_status", None))
                else None
            )
            tool_material = self._normal_options_tool_material()
            tool_fingerprint = hashlib.sha256(_json.dumps(
                tool_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            context_available = bool(
                isinstance(context, dict)
                and isinstance(context.get("total_tokens"), int)
                and int(context["total_tokens"]) >= 0
                and isinstance(context.get("max_tokens"), int)
                and int(context["max_tokens"]) > 0
            )
            live_preflight = None
            if context_available:
                live_preflight = preflight_provider_context(
                    native_context_tokens=int(context["total_tokens"]),
                    effective_window=min(
                        int(manifest.effective_window), int(context["max_tokens"])
                    ),
                    configuration_sha256=manifest.configuration_sha256,
                )
            options_match = bool(
                options.model == self.model
                and options.resume == self.session_id
                and options.system_prompt is None
                and tool_material
                and tool_fingerprint
                == expected_descriptor.get("normal_tool_fingerprint")
            )
            initialization_ok = bool(
                isinstance(initialization, dict)
                and isinstance(initialization.get("commands"), list)
                and isinstance(initialization.get("agents"), list)
                and isinstance(initialization.get("models"), list)
            )
            expected_mcp_names = set(tool_material.get("mcp_servers") or {})
            live_mcp_names = {
                str(item.get("name") or "")
                for item in (
                    mcp_status.get("mcpServers", [])
                    if isinstance(mcp_status, dict) else []
                )
                if isinstance(item, dict) and item.get("name")
            }
            mcp_surface_ok = bool(
                isinstance(mcp_status, dict)
                and expected_mcp_names == live_mcp_names
            )
            versions_match = all(
                versions.get(key) == expected_descriptor.get(key)
                for key in ("cli_version", "sdk_version")
            )
            configuration_match = (
                manifest.configuration_sha256 == expected_configuration_sha256
            )
            ok = bool(
                options_match
                and initialization_ok
                and mcp_surface_ok
                and versions_match
                and configuration_match
                and live_preflight is not None
                and live_preflight.fits
            )
            failure = None
            if live_preflight is not None and not live_preflight.fits:
                failure = {
                    "kind": "context_overflow",
                    "structured": True,
                    "detail": "normal target live context does not fit reserves",
                }
            elif not ok:
                failure = {
                    "kind": "capability_unsupported",
                    "structured": True,
                    "detail": "normal target live capability receipt mismatch",
                }
            surface = {
                "initialization": {
                    key: initialization.get(key)
                    for key in (
                        "commands", "agents", "output_style",
                        "available_output_styles", "models",
                    )
                    if isinstance(initialization, dict) and key in initialization
                },
                "tool_material": tool_material,
                "mcp_status": mcp_status,
            }
            return {
                "ok": ok,
                "failure": failure,
                "configuration_sha256": manifest.configuration_sha256,
                "normal_tool_fingerprint": tool_fingerprint,
                "live_surface_sha256": hashlib.sha256(_json.dumps(
                    surface,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")).hexdigest(),
                "live_context_preflight": (
                    live_preflight.as_dict() if live_preflight else None
                ),
                **versions,
            }
        except NativeHistoryImportError as error:
            return {"ok": False, "failure": {
                "kind": "capability_unsupported", "structured": True,
                "detail": err_text(error),
            }}
        except Exception as error:
            return {"ok": False, "failure": {
                "kind": type(error).__name__, "structured": False,
                "detail": err_text(error),
            }}

    def _write_mcp_config(self, servers: dict) -> Path:
        """Записать конфиг MCP в приватный файл и вернуть путь.

        Каталог держим вне любого чекаута: worktree удаляются вместе с воркерами, а
        конфиг обязан пережить весь коннект. `/tmp` тоже не годится — там tmpfs (RAM).
        """
        for name, cfg in servers.items():
            # Одинокие суррогатные кодовые точки из caller-supplied JSON не кодируются в
            # UTF-8 и уронили бы саму запись файла — отказываем ЯВНО, называя сервер.
            if any("\ud800" <= ch <= "\udfff" for ch in str(name)):
                raise ValueError(f"MCP server name contains a lone surrogate: {name!r}")
            kind = cfg.get("type") if isinstance(cfg, dict) else None
            if kind is not None and kind not in ("stdio", "http", "sse"):
                # in-process sdk-сервер — объект в памяти, файлом его не объявить.
                # Молча потерять его тулы нельзя: падаем громко (#224 T7).
                raise ValueError(
                    f"MCP server '{name}' has type={kind!r}: such a server cannot be "
                    f"declared in a config file and its tools would be silently lost"
                )
        root = Path.home() / ".orchestra" / "mcp-config"
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        path = root / f"{self._mcp_config_key}.json"
        # Сразу 0600 и атомарно: окно 0644 между созданием и chmod — тот самый зазор,
        # через который эта задача и текла; а os.replace не даёт прочитать полуфайл.
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(_json.dumps({"mcpServers": servers}))
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self._mcp_config_path = path
        return path

    def _set_appended_system_prompt(self, options, text: str) -> None:
        """Deliver the appended system prompt through a file, never through argv.

        The SDK turns preset ``append`` into ONE argv value, and Linux caps a single argument
        at MAX_ARG_STRLEN (131072 bytes; Cyrillic costs 2 bytes per character), so a long
        memory plus handoff summary failed the start with ``[Errno 7] Argument list too
        long`` (V-1021). The preset therefore carries no ``append``; the text goes via
        ``--append-system-prompt-file``. The file is rewritten on every connect.
        """
        root = Path.home() / ".orchestra" / "system-prompts"
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        path = root / f"{self._mcp_config_key}.md"
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self._append_prompt_path = path
        options.system_prompt = {"type": "preset", "preset": "claude_code"}
        options.extra_args = {
            **(options.extra_args or {}), "append-system-prompt-file": str(path),
        }

    def _remove_append_prompt(self) -> None:
        if self._append_prompt_path is None:
            return
        try:
            self._append_prompt_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "could not remove system prompt file %s: %s", self._append_prompt_path, exc,
            )
        self._append_prompt_path = None

    def _remove_mcp_config(self) -> None:
        if self._mcp_config_path is None:
            return
        try:
            self._mcp_config_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("could not remove MCP config %s: %s", self._mcp_config_path, exc)
        self._mcp_config_path = None

    def replace_history_import(self, history_import: ClaudeHistoryImport) -> None:
        if not isinstance(history_import, ClaudeHistoryImport):
            raise TypeError("history_import must be ClaudeHistoryImport")
        expected_session_id = self._session_id or self._resume_id
        if expected_session_id and history_import.session_id != expected_session_id:
            raise ValueError(
                "replacement history must keep the current Claude session id"
            )
        self._history_import = history_import

    def _make_client(self) -> ClaudeSDKClient:
        from app.provider_safety import build_claude_sdk_env_overlay

        cli = self._relay_spec["binary_path"] if self._relay_spec else (shutil.which("claude") or os.environ.get("CLAUDE_CLI_PATH", "claude"))
        resume_id = self._session_id or self._resume_id
        # Relay and isolated-profile CLIs get an explicit replacement environment:
        # nothing from the orchestra.service environment (.env secrets, personal
        # auth/proxy variables) is inherited.
        replace_env = bool(self._relay_spec or self._profile_spec)
        if self._relay_spec:
            from app.hub_relay import relay_cli_env

            env = relay_cli_env("claude", self._relay_spec)
            Path(env["CLAUDE_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True, mode=0o700)
        elif self._profile_spec is not None:
            env = self._isolated_process_env()
        else:
            env = build_claude_sdk_env_overlay(config_dir=self._config_dir)
        use_runner = self._use_runner()
        cli_path = cli
        if not self._is_orchestrator and not use_runner:
            cli_path = str(Path(__file__).with_name("agent_cli_exec.py"))
            env["ORCHESTRA_AGENT_CLI"] = cli
            if replace_env:
                for name in ("ORCHESTRA_AGENT_CGROUP", "ORCHESTRA_AGENT_CGROUP_REQUIRED"):
                    if name in os.environ:
                        env[name] = os.environ[name]
        agent_uid = os.environ.get("ORCHESTRA_AGENT_UID")
        pretooluse_hooks = _make_pretooluse_hooks(
            _classify_bash_payload,
            cwd=self.cwd,
            is_unattended=lambda: bool(getattr(self, "_unattended_turn", False)),
        )
        options = ClaudeAgentOptions(
            model=self.model, cwd=self.cwd, cli_path=cli_path,
            permission_mode="default", can_use_tool=_make_auto_approve(self._is_orchestrator),
            disallowed_tools=list(self._cli_disallowed_tools),
            hooks={"PreToolUse": pretooluse_hooks} if pretooluse_hooks is not None else None,
            include_partial_messages=True, max_turns=400,
            max_buffer_size=50 * 1024 * 1024,
            env=env,
            user=agent_uid,
            stderr=self._capture_stderr,
        )
        if self._validation_profile:
            # The validation turn has no authority to perform work. ``tools=[]`` is
            # the SDK's mechanical surface control; prompt instructions are not used.
            options.tools = []
            options.allowed_tools = []
            options.disallowed_tools = ["*"]
            async def deny_tool(tool_name, tool_input, context=None):
                self._validation_tool_denied = True
                return PermissionResultDeny(message="Tools are disabled during validation.")

            options.can_use_tool = deny_tool
            options.hooks = None
            # An empty MCP map alone still permits CLI discovery from local configuration.
            options.strict_mcp_config = True
        thinking = _thinking_config(self.model, self._effort)
        if self._relay_spec and self._effort == "max" and not thinking:
            thinking = {"type": "adaptive"}
        if thinking:
            options.thinking = thinking
        if self._effort:
            options.effort = self._effort
        if self._history_import:
            options.resume = self._history_import.session_id
            options.session_store = ClaudeLogSessionStore(self._history_import)
            self._set_appended_system_prompt(
                options, f"{self.system_prompt}\n\n{HISTORICAL_TOOL_INSTRUCTION}",
            )
        elif resume_id:
            options.resume = resume_id
            # Claude CLI does not keep the appended system prompt in its transcript: a
            # resumed CLI started without the file ran with no role at all, and the
            # platform had to replay ~77 KB of it into the user history on every resume.
            if self.system_prompt:
                self._set_appended_system_prompt(options, self.system_prompt)
        else:
            self._set_appended_system_prompt(options, self.system_prompt)
        if self._fork_session and options.resume:
            options.fork_session = True
        # MCP merge order: user < scope < instance — more specific wins.
        # Instance (Orchestra's own server) always overrides to prevent hijacking.
        merged_mcp = {
            **self._user_mcp_servers,
            **self._scope_mcp_servers,
            **self._mcp_servers,
        }
        if merged_mcp and not self._validation_profile:
            # #224: dict SDK сериализует прямо в argv (subprocess_cli.py:384-390), а str/Path
            # отдаёт как путь (391-393). Значения секретов в argv читает процесс ЛЮБОГО uid —
            # hidepid не включён. Отдаём путь к файлу 600.
            options.mcp_servers = str(self._write_mcp_config(merged_mcp))
        options.setting_sources = self._setting_sources()
        # F1: options.skills НЕ задаём НИКОГДА. Ветка "skills-список → options.skills"
        # сознательно НЕ реализована (B4: default 1:1 upstream — его роли имеют
        # skills-списки, но скиллы инъектятся через _inject_skills_to_worktree,
        # не через options.skills). Единственное действие F1 — gating инъекции
        # в manager.create_session при skills=="all".
        if use_runner:
            cgroup_leaf = "orchestrators" if self._is_orchestrator else "agents/workers"
            return _RunnerClaudeSDKClient(
                options=options,
                cgroup_leaf=cgroup_leaf,
                proc_key=self._mcp_config_key,
                replace_env=replace_env,
                socket_path=self._runner_socket_override,
            )
        if replace_env:
            # Legacy path: the stock SDK transport merges os.environ; this transport
            # launches (and version-probes) the CLI with options.env only.
            from app.claude_relay_transport import RelayClaudeSDKClient

            return RelayClaudeSDKClient(options=options)
        return ClaudeSDKClient(options=options)

    def _isolated_process_env(self) -> dict[str, str]:
        from app.provider_safety import build_isolated_claude_process_env

        return build_isolated_claude_process_env(self._profile_spec)

    def _egress_kwargs(self) -> dict:
        """Keyword arguments for verify_provider_egress: empty for personal Claude."""
        profile = self._profile_spec
        if profile is None:
            return {}
        from app.claude_profiles import ClaudeProfileError, resolve_profile_proxy_url
        from app.provider_safety import EgressSafetyError

        try:
            proxy_url = resolve_profile_proxy_url(profile)
        except ClaudeProfileError as exc:
            raise EgressSafetyError(f"claude-profile:{profile.profile_id}: {exc}") from exc
        return {
            "profile_id": profile.profile_id,
            "proxy_url": proxy_url,
            "expected_country": profile.expected_country,
            "require_residential_proxy": profile.require_residential_proxy,
        }

    def _ban_kwargs(self) -> dict:
        """Keyword arguments for classify_and_trip_if_banned: trip only the own latch."""
        return {"profile_id": self._profile_spec.profile_id} if self._profile_spec is not None else {}

    def _refresh_profile_spec(self) -> None:
        """Re-read the profile at (re)connect: removal or invalidation fails closed."""
        if self._profile_spec is None:
            return
        from app.claude_profiles import get_claude_profile
        from app.models import ensure_claude_profile_admitted, get_model_spec
        from app.provider_safety import ProviderDisabledError

        current = get_claude_profile(self._profile_spec.profile_id)
        if current is None:
            raise ProviderDisabledError(
                f"Isolated Claude profile 'claude-profile:{self._profile_spec.profile_id}' "
                "is no longer configured; refusing launch"
            )
        if os.path.realpath(current.config_dir) != os.path.realpath(self._config_dir or ""):
            raise ProviderDisabledError(
                "Isolated Claude profile config_dir changed; start a new session"
            )
        try:
            spec = get_model_spec(self._catalog_model)
        except ValueError as exc:
            raise ProviderDisabledError("Isolated Claude model is no longer registered") from exc
        if spec.claude_profile != current.profile_id or spec.underlying_model != self.model:
            raise ProviderDisabledError("Isolated Claude model changed; start a new session")
        # A dashboard worker can acquire a parent after admission. A session
        # without a recorded surface must still satisfy both admission gates.
        known_surface = self._profile_surface in ("agents", "dashboard")
        surfaces = (self._profile_surface,) if known_surface else ("agents", "dashboard")
        try:
            for surface in surfaces:
                ensure_claude_profile_admitted(spec, surface=surface, scope=self._profile_scope)
        except ValueError as exc:
            if not known_surface and not (current.allow_dashboard and current.allow_agents):
                raise ProviderDisabledError(
                    f"{exc}. Admission surface unknown; reselect the model to authorize this session"
                ) from exc
            raise ProviderDisabledError(str(exc)) from exc
        if current.expected_org_id:
            from app.claude_profiles import ClaudeProfileError, require_profile_org

            try:
                require_profile_org(current)
            except ClaudeProfileError as exc:
                raise ProviderDisabledError(str(exc)) from exc
        self._profile_spec = current

    async def _verify_egress(self) -> None:
        from app.provider_safety import record_provider_activity, verify_provider_egress

        if self._relay_spec:
            return
        await verify_provider_egress("claude", **self._egress_kwargs())
        if self._profile_spec is None:
            # Isolated profiles are not personal-subscription activity.
            record_provider_activity("claude")

    async def _verify_pinned_versions(self) -> dict[str, str]:
        sdk_version = importlib.metadata.version("claude-agent-sdk")
        if sdk_version != CLAUDE_SDK_HISTORY_VERSION:
            raise NativeHistoryUnsupported(
                "native Claude history requires claude-agent-sdk "
                f"{CLAUDE_SDK_HISTORY_VERSION}, got {sdk_version}"
            )
        cli = self._relay_spec["binary_path"] if self._relay_spec else (shutil.which("claude") or os.environ.get("CLAUDE_CLI_PATH", "claude"))
        try:
            from app.agent_cgroups import agent_process_options
            from app.hub_relay import relay_cli_env

            process = await asyncio.create_subprocess_exec(
                cli,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=(
                    relay_cli_env("claude", self._relay_spec) if self._relay_spec
                    else self._isolated_process_env() if self._profile_spec is not None
                    else None
                ),
                **agent_process_options(self._is_orchestrator),
            )
        except OSError as error:
            raise NativeHistoryUnsupported(
                f"cannot verify Claude CLI history version: {err_text(error)}"
            ) from error
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise NativeHistoryUnsupported(
                f"cannot verify Claude CLI history version: {err_text(error)}"
            ) from error
        version_text = (stdout or stderr).decode(errors="replace").strip()
        actual_version = version_text.split(maxsplit=1)[0] if version_text else ""
        if process.returncode != 0 or actual_version != CLAUDE_CLI_HISTORY_VERSION:
            actual = version_text or f"exit {process.returncode}"
            raise NativeHistoryUnsupported(
                f"native Claude history requires CLI {CLAUDE_CLI_HISTORY_VERSION}, got {actual}"
            )
        return {"cli_version": actual_version, "sdk_version": sdk_version}

    async def _verify_history_versions(self) -> None:
        if self._history_import:
            await self._verify_pinned_versions()

    def _history_rejection(self, error: BaseException) -> NativeHistoryRejected | None:
        if not self._history_import:
            return None
        detail = f"{err_text(error)}\n{self._stderr_tail}".lower()
        markers = (
            "no conversation found with session id",
            "invalid transcript",
            "failed to parse transcript",
            "malformed transcript",
        )
        if not any(marker in detail for marker in markers):
            return None
        return NativeHistoryRejected(
            "Claude 2.1.197 rejected Orchestra-rendered SessionStore history"
        )

    async def _cleanup_failed_client(self) -> None:
        if self._client:
            try:
                await self._client.disconnect()
            except BaseException:
                pass
            self._client = None
        self._remove_mcp_config()
        self._remove_append_prompt()

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._client is not None:
                transport = self._client._transport
                process = getattr(transport, "_process", None)
                if transport is not None and transport.is_ready() and getattr(process, "returncode", None) is None:
                    return
                await self.disconnect()
            await self._connect()

    async def _launch_client(self, *, verify_history: bool = False) -> None:
        loop = asyncio.get_running_loop()
        slots = _startup_slots.get(loop)
        if slots is None:
            slots = asyncio.Semaphore(_CLAUDE_STARTUP_SLOTS)
            _startup_slots[loop] = slots
        queued = slots.locked()
        async with slots:
            timeout = (_CLAUDE_CONTENDED_STARTUP_TIMEOUT
                       if queued or slots.locked() else _CLAUDE_STARTUP_TIMEOUT)
            if verify_history:
                await self._verify_history_versions()
            if self._profile_spec is not None:
                # Admission may change while waiting for egress, a startup slot
                # or reconnect backoff. Never launch with a newly unverified proxy.
                verified = self._profile_spec
                self._refresh_profile_spec()
                if self._profile_spec != verified:
                    from app.provider_safety import ProviderDisabledError

                    raise ProviderDisabledError("Isolated Claude profile changed during startup; retry")
            try:
                self._client = self._make_client()
                self._reset_result_clock()
                await asyncio.wait_for(self._client.connect(), timeout=timeout)
            except BaseException:
                await self._cleanup_failed_client()
                raise

    async def _connect(self) -> None:
        from app.provider_safety import ProviderDisabledError, classify_and_trip_if_banned

        self.resume_failed = False
        self._stderr_tail = ""
        self._refresh_profile_spec()
        if self._fork_session and not self._resume_transcript_exists():
            self.resume_failed = True
            raise RuntimeError("Claude fork requires an existing resume transcript")
        await self._verify_egress()
        try:
            await self._launch_client(verify_history=True)
        except (asyncio.CancelledError, ProviderDisabledError):
            raise
        except BaseException as e:
            if classify_and_trip_if_banned(
                "claude", payload=f"{err_text(e)}\n{self._stderr_tail}", **self._ban_kwargs(),
            ):
                raise ProviderDisabledError("Claude subscription disabled by the provider") from None
            history_rejection = self._history_rejection(e)
            if history_rejection:
                raise history_rejection from e
            if self._history_import:
                logger.error(
                    "ClaudeBackend history connect failed: %s%s",
                    err_text(e),
                    f" | stderr: {self._stderr_tail[-1000:]}" if self._stderr_tail else "",
                )
                raise
            if (
                (self._session_id or self._resume_id)
                and not self._resume_transcript_exists()
            ):
                stale_id = self._session_id or self._resume_id
                if self._fork_session:
                    self.resume_failed = True
                    raise RuntimeError("Claude fork lost its resume transcript") from e
                logger.warning(
                    "Claude resume transcript %s is missing; starting fresh transport",
                    str(stale_id)[:8],
                )
                self._session_id = None
                self._resume_id = None
                self.resume_failed = True
                self._stderr_tail = ""
                self._refresh_profile_spec()
                await self._verify_egress()
                try:
                    await self._launch_client()
                    return
                except (asyncio.CancelledError, ProviderDisabledError):
                    raise
                except BaseException as fresh_error:
                    if classify_and_trip_if_banned(
                        "claude", payload=f"{err_text(fresh_error)}\n{self._stderr_tail}", **self._ban_kwargs(),
                    ):
                        raise ProviderDisabledError("Claude subscription disabled by the provider") from None
                    logger.error(
                        "ClaudeBackend fresh connect after stale resume failed: %s%s",
                        err_text(fresh_error),
                        f" | stderr: {self._stderr_tail[-1000:]}" if self._stderr_tail else "",
                    )
                    raise
            logger.error(
                "ClaudeBackend connect failed: %s%s",
                err_text(e),
                f" | stderr: {self._stderr_tail[-1000:]}" if self._stderr_tail else "",
            )
            raise

    def _capture_stderr(self, line: str) -> None:
        self._stderr_tail = (self._stderr_tail + str(line))[-4000:]

    def _resume_transcript_exists(self) -> bool:
        resume_id = self._session_id or self._resume_id
        if not resume_id:
            return False
        # The constructor pins relay and isolated-profile roots in _config_dir.
        # A relative legacy override is resolved by the CLI in its working directory.
        config_dir = self._config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        root = Path(self.cwd) / os.path.expanduser(config_dir)
        projects = root / "projects"
        if not projects.is_dir():
            return False
        try:
            return next(projects.glob(f"**/{resume_id}.jsonl"), None) is not None
        except OSError:
            return False

    async def send(self, message: str) -> None:
        if not self._client:
            raise RuntimeError("ClaudeBackend not connected")
        await self._verify_egress()
        self._assistant_usage_by_message_id.clear()
        self._assistant_usage_incomplete = False
        await self._client.query(message)

    async def events(self) -> AsyncIterator[AgentEvent]:
        client = self._client
        if not client:
            return
        # A persistent CLI can report the same failure on every turn. Retry once
        # on this stream without blocking message delivery or replaying the turn.
        retry = None
        try:
            async for msg in client.receive_messages():
                for event in self._convert(msg):
                    if (retry is None and event.type == "status"
                            and event.metadata.get("orchestra_mcp_status") == "failed"):
                        retry = asyncio.create_task(self._reconnect_orchestra_mcp(client))
                    yield event
        finally:
            if retry is not None:
                retry.cancel()
                await asyncio.gather(retry, return_exceptions=True)

    async def _reconnect_orchestra_mcp(self, client: ClaudeSDKClient) -> None:
        try:
            async with asyncio.timeout(_CLAUDE_STARTUP_TIMEOUT):
                await client.reconnect_mcp_server("orchestra")
        except Exception as exc:
            # SDK error messages may include private server configuration.
            logger.warning("Claude orchestra MCP reconnect failed (%s): %s",
                           self._mcp_config_key, type(exc).__name__)
        else:
            logger.info("Claude orchestra MCP reconnect acknowledged (%s)", self._mcp_config_key)

    async def interrupt(self) -> bool:
        """Interrupt the active turn, returning whether the CLI acknowledged it.

        The SDK's control request waits up to 60 seconds by default. Orchestra needs a
        short bound so a broken control channel cannot leave the Stop request hanging;
        the session layer hard-disconnects this backend when False is returned.
        """
        if not self._client:
            return True
        try:
            await asyncio.wait_for(
                self._client.interrupt(),
                timeout=CLAUDE_INTERRUPT_TIMEOUT,
            )
            return True
        except asyncio.TimeoutError:
            logger.error(
                "ClaudeBackend interrupt was not acknowledged within %.1fs",
                CLAUDE_INTERRUPT_TIMEOUT,
            )
            return False
        except Exception as e:
            logger.warning(f"ClaudeBackend interrupt failed: {e}")
            return False

    async def disconnect(self) -> None:
        client = self._client
        try:
            if client:
                await client.disconnect()
        except AttributeError as e:
            # У SDK уже нет процесса: внутри его транспорта обращение к `.returncode`
            # приходит на None. Цель disconnect — освободить ресурс, и он УЖЕ свободен,
            # поэтому это успех, а не отказ. Прежний безусловный `raise` превращал мёртвый
            # процесс в блокировку смены модели: 12.09.2026 владелец не смог переключить
            # оркестратора, получив `dialog switch blocked; source retained:
            # text_tail_source_release_failed` (`app/session.py:3411`), хотя отключать было
            # уже нечего. Любая ДРУГАЯ ошибка по-прежнему пробрасывается.
            logger.warning(f"ClaudeBackend disconnect: process already gone ({e})")
        except Exception as e:
            logger.warning(f"ClaudeBackend disconnect failed: {e}")
            raise
        finally:
            self._client = None
            # Владелец жизненного цикла конфига — сам бэкенд: файл обязан жить
            # весь коннект и удаляться даже при ошибке SDK disconnect.
            self._remove_mcp_config()
            self._remove_append_prompt()

    async def context_usage(self) -> dict | None:
        if not self._client:
            return None
        try:
            u = await asyncio.wait_for(self._client.get_context_usage(), timeout=5)
            return {
                "percentage": int(u.get("percentage", 0)),
                "total_tokens": u.get("totalTokens", 0),
                "max_tokens": u.get("maxTokens", 0),
                "raw_max_tokens": u.get("rawMaxTokens", 0),
                "auto_compact": u.get("isAutoCompactEnabled", False),
                "auto_compact_threshold": u.get("autoCompactThreshold", 0),
            }
        except asyncio.TimeoutError:
            return None
        except Exception as e:
            logger.debug(f"get_context_usage failed: {e}")
            return None

    async def reconnect(self) -> None:
        async with self._connect_lock:
            await self._reconnect()

    async def _reconnect(self) -> None:
        self._refresh_profile_spec()
        await self._verify_egress()
        try:
            await self._verify_history_versions()
        finally:
            await self.disconnect()
        await asyncio.sleep(2)
        try:
            await self._launch_client()
        except BaseException as e:
            logger.error(f"ClaudeBackend reconnect failed: {e}")
            raise

    @staticmethod
    def _task_usage(usage) -> dict:
        """Extract TaskUsage (total_tokens/tool_uses/duration_ms) — TypedDict or obj."""
        if not usage:
            return {}
        get = usage.get if isinstance(usage, dict) else lambda k, d=0: getattr(usage, k, d)
        return {
            "total_tokens": get("total_tokens", 0) or 0,
            "tool_uses": get("tool_uses", 0) or 0,
            "duration_ms": get("duration_ms", 0) or 0,
        }

    def _resolve_subagent_id(self, parent_tool_use_id):
        if parent_tool_use_id is None:
            return None
        return self._subagent_tool_to_task.get(
            str(parent_tool_use_id),
            str(parent_tool_use_id),
        )

    @staticmethod
    def _tag_sub(event: AgentEvent, sub_id) -> AgentEvent:
        """Mark an event as belonging to a sub-agent so the UI nests it.

        sub_id None (main agent) → event unchanged. Otherwise stamp subagent_id;
        the type is preserved (tool_use stays tool_use) — the frontend groups by
        subagent_id, not by a renamed type."""
        if sub_id is not None:
            event.metadata = {**event.metadata, "subagent_id": sub_id}
        return event

    def _convert(self, msg) -> list[AgentEvent]:
        events = []
        if isinstance(msg, StreamEvent):
            # Main-agent text partials → "stream". Subagent partials (parent_tool_use_id
            # set) → "subagent_stream" tagged with sub_id so the UI nests them under the
            # sub-agent block instead of dropping them (which looked like a hang).
            # Tool-call arguments (input_json_delta) and thinking (thinking_delta) are
            # streamed the same way: live-only events, the final AssistantMessage blocks
            # stay the persisted record.
            ev = msg.event or {}
            ev_type = ev.get("type")
            parent = str(msg.parent_tool_use_id or "")
            sub_id = self._resolve_subagent_id(msg.parent_tool_use_id)
            if ev_type == "message_start":
                for key in [k for k in self._open_stream_blocks if k[0] == parent]:
                    del self._open_stream_blocks[key]
                return events
            if ev_type == "content_block_start":
                block = ev.get("content_block") or {}
                key = (parent, int(ev.get("index") or 0))
                if block.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use"):
                    name = str(block.get("name") or "")
                    info = {"kind": "tool", "tool_use_id": str(block.get("id") or ""),
                            "tool_name": name,
                            "short_name": name.split("__")[-1] if "__" in name else name}
                    self._open_stream_blocks[key] = info
                    meta = {k: v for k, v in info.items() if k != "kind"}
                    events.append(self._tag_sub(AgentEvent("tool_input_stream", "", metadata=meta), sub_id))
                elif block.get("type") == "thinking":
                    self._stream_block_seq += 1
                    self._open_stream_blocks[key] = {
                        "kind": "thinking", "item_id": f"claude-thinking-{self._stream_block_seq}"}
                return events
            if ev_type == "content_block_stop":
                self._open_stream_blocks.pop((parent, int(ev.get("index") or 0)), None)
                return events
            if ev_type != "content_block_delta":
                return events
            delta = ev.get("delta") or {}
            delta_type = delta.get("type")
            block = self._open_stream_blocks.get((parent, int(ev.get("index") or 0))) or {}
            if delta_type == "input_json_delta":
                chunk = delta.get("partial_json") or ""
                if chunk and block.get("kind") == "tool":
                    meta = {k: v for k, v in block.items() if k != "kind"}
                    events.append(self._tag_sub(AgentEvent("tool_input_stream", chunk, metadata=meta), sub_id))
                return events
            if delta_type == "thinking_delta":
                # With thinking display omitted the CLI streams empty text plus a running
                # `estimated_tokens` count (CLI 2.1.x, 13.10.2026) — still a sign of life.
                chunk = delta.get("thinking") or ""
                estimated = delta.get("estimated_tokens")
                if chunk or estimated:
                    meta = {"activity": "reasoning",
                            "item_id": block.get("item_id") or "claude-thinking"}
                    if estimated:
                        meta["estimated_tokens"] = int(estimated)
                    events.append(self._tag_sub(AgentEvent("thinking_stream", chunk, metadata=meta), sub_id))
                return events
            if delta_type != "text_delta":
                return events
            text = delta.get("text") or ""
            if not text:
                return events
            if sub_id is not None:
                events.append(AgentEvent("subagent_stream", text, metadata={"subagent_id": sub_id}))
            else:
                events.append(AgentEvent("stream", text))
            return events

        if isinstance(msg, AssistantMessage):
            self._remember_assistant_usage(msg)
            # Subagent messages carry parent_tool_use_id → tag events so the UI groups
            # them under the sub-agent block instead of mixing with the parent's stream.
            sub_id = self._resolve_subagent_id(
                getattr(msg, "parent_tool_use_id", None)
            )
            for block in msg.content:
                if self._validation_profile and isinstance(block, (ToolUseBlock, ServerToolUseBlock)):
                    events.append(AgentEvent("tool_use"))
                elif isinstance(block, TextBlock) and block.text:
                    events.append(self._tag_sub(AgentEvent("text", block.text), sub_id))
                elif isinstance(block, ThinkingBlock) and block.thinking:
                    events.append(self._tag_sub(AgentEvent("thinking", block.thinking), sub_id))
                elif isinstance(block, ToolUseBlock):
                    from app.harness_guards import fingerprint

                    args_hash = None
                    try:
                        inp = _json.dumps(block.input, ensure_ascii=False, indent=2)
                        if isinstance(block.input, dict):
                            args_hash = fingerprint(block.input)
                    except (TypeError, ValueError):
                        inp = str(block.input)
                    for field, big in _oversized_ints(block.input):
                        logger.warning(
                            "big-int tool arg: %s %s = %d exceeds 2^53 — precision is not "
                            "guaranteed past a JS JSON.parse; ids must be passed as strings",
                            block.name, field, big,
                        )
                    short_name = block.name.split('__')[-1] if '__' in block.name else block.name
                    events.append(self._tag_sub(AgentEvent("tool_use", f"{block.name}: {inp}",
                                             metadata={
                                                 "tool_name": block.name,
                                                 "short_name": short_name,
                                                 "tool_use_id": block.id,
                                                 "guard_args_hash": args_hash,
                                             }), sub_id))
                elif isinstance(block, (ToolResultBlock, ServerToolResultBlock)):
                    events.append(self._tag_sub(AgentEvent(
                        "tool_result",
                        _extract_tool_result(block),
                        metadata={
                            "tool_use_id": getattr(block, "tool_use_id", "") or "",
                            "is_error": bool(getattr(block, "is_error", False)),
                        },
                    ), sub_id))
            err = getattr(msg, "error", None)
            if err:
                self._pending_model_error = str(err)
                events.append(AgentEvent(
                    "error",
                    f"model error: {err}",
                    metadata={"model_error": str(err)},
                ))

        elif isinstance(msg, UserMessage):
            sub_id = self._resolve_subagent_id(
                getattr(msg, "parent_tool_use_id", None)
            )
            if hasattr(msg, 'content') and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, (ToolResultBlock, ServerToolResultBlock)):
                        events.append(self._tag_sub(AgentEvent(
                            "tool_result",
                            _extract_tool_result(block),
                            metadata={
                                "tool_use_id": getattr(block, "tool_use_id", "") or "",
                                "is_error": bool(getattr(block, "is_error", False)),
                            },
                        ), sub_id))

        elif isinstance(msg, TaskStartedMessage):
            desc = getattr(msg, "description", "") or ""
            task_type = getattr(msg, "task_type", "") or ""
            task_id = getattr(msg, "task_id", "") or ""
            tool_use_id = getattr(msg, "tool_use_id", "") or ""
            if task_id:
                self._subagent_descriptions[task_id] = desc
                self._subagent_types[task_id] = task_type
            if task_id and tool_use_id:
                self._subagent_tool_to_task[tool_use_id] = task_id
            events.append(AgentEvent(
                "subagent_start",
                f"{desc} | type={task_type} | id={task_id} | "
                f"tool_use_id={tool_use_id}",
                                     metadata={"subagent_id": task_id, "phase": "start",
                                               "description": desc, "task_type": task_type,
                                               "sdk_session_id": getattr(msg, "session_id", "") or "",
                                               "tool_use_id": tool_use_id}))

        elif isinstance(msg, TaskProgressMessage):
            desc = getattr(msg, "description", "") or ""
            last_tool = getattr(msg, "last_tool_name", "") or ""
            task_id = getattr(msg, "task_id", "") or ""
            tool_use_id = getattr(msg, "tool_use_id", "") or ""
            if task_id and desc:
                self._subagent_descriptions[task_id] = desc
            if task_id and tool_use_id:
                self._subagent_tool_to_task[tool_use_id] = task_id
            desc = desc or self._subagent_descriptions.get(task_id, "")
            task_type = self._subagent_types.get(task_id, "")
            u = self._task_usage(getattr(msg, "usage", None))
            events.append(AgentEvent("subagent_progress",
                                     f"{desc} | type={task_type} | id={task_id} | "
                                     f"tool_use_id={tool_use_id} | tool={last_tool} | "
                                     f"tokens={u.get('total_tokens', 0)}",
                                     metadata={"subagent_id": task_id, "phase": "progress",
                                               "description": desc, "task_type": task_type,
                                               "last_tool_name": last_tool,
                                               "sdk_session_id": getattr(msg, "session_id", "") or "",
                                               "tool_use_id": tool_use_id,
                                               **u}))

        elif isinstance(msg, TaskNotificationMessage):
            status = getattr(msg, "status", "") or ""
            summary = getattr(msg, "summary", "") or ""
            task_id = getattr(msg, "task_id", "") or ""
            tool_use_id = getattr(msg, "tool_use_id", "") or ""
            if task_id and tool_use_id:
                self._subagent_tool_to_task[tool_use_id] = task_id
            desc = self._subagent_descriptions.get(task_id, "")
            task_type = self._subagent_types.get(task_id, "")
            output_file = getattr(msg, "output_file", "") or ""
            u = self._task_usage(getattr(msg, "usage", None))
            data = getattr(msg, "data", None)
            events.append(AgentEvent(
                "subagent_end",
                f"{desc} | type={task_type} | id={task_id} | "
                f"tool_use_id={tool_use_id} | status={status} | {summary[:500]}",
                                     metadata={"subagent_id": task_id, "phase": "end",
                                               "description": desc, "task_type": task_type,
                                               "status": status,
                                               "summary": summary, "output_file": output_file,
                                               "sdk_session_id": getattr(msg, "session_id", "") or "",
                                               "tool_use_id": tool_use_id,
                                               "raw_json": _json.dumps(data, ensure_ascii=False) if data else "",
                                               **u}))

        elif RateLimitEvent is not None and isinstance(msg, RateLimitEvent):
            info = msg.rate_limit_info
            raw = getattr(info, "raw", {}) or {}
            events.append(AgentEvent(
                "status",
                f"RATE_LIMIT_RAW {_json.dumps(raw, ensure_ascii=False)}",
            ))
            events.append(AgentEvent("provider_limit", metadata={
                "status": info.status,
                "rate_limit_type": info.rate_limit_type,
                "resets_at": info.resets_at,
                "overage_status": info.overage_status,
                "event_id": msg.uuid,
                "raw": raw,
            }))

        elif isinstance(msg, ResultMessage):
            event_id = getattr(msg, "uuid", None) or ""
            if event_id:
                if event_id in self._result_ids:
                    return []
                self._result_ids.add(event_id)
            sr = getattr(msg, "stop_reason", None) or "unknown"
            nt = getattr(msg, "num_turns", 0) or 0
            # A validation result must confirm its own ID. Keep the init ID
            # independent until the ACK reader can compare both observations.
            init_id = self._session_id
            if msg.session_id:
                self._session_id = msg.session_id

            model_error = self._pending_model_error
            self._pending_model_error = ""
            request_usages = list(self._assistant_usage_by_message_id.values())
            request_usage_incomplete = self._assistant_usage_incomplete
            self._assistant_usage_by_message_id.clear()
            self._assistant_usage_incomplete = False
            is_err = bool(getattr(msg, "is_error", False) or model_error)
            err_list = list(getattr(msg, "errors", None) or [])
            if model_error and model_error not in err_list:
                err_list.append(model_error)
            if is_err and err_list:
                from app.provider_safety import classify_and_trip_if_banned

                if classify_and_trip_if_banned(
                    "claude", payload=err_list, **self._ban_kwargs(),
                ) == "credentials":
                    model_error = "credentials"
                    if "credentials" not in err_list:
                        err_list.append("credentials")
            denials = getattr(msg, "permission_denials", None) or []
            turn_limit = _is_turn_limit(msg, sr, model_error)
            if turn_limit and sr not in ("error_max_turns", "max_turns"):
                sr = "error_max_turns" if is_err else "max_turns"

            cost = getattr(msg, "total_cost_usd", None)
            if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
                cost = None
            price_model = self._price_model(self.model)
            usage = getattr(msg, "usage", None)
            turn_duration_ms = getattr(msg, "duration_ms", None)
            provider_api_duration_ms = getattr(msg, "duration_api_ms", None)
            if not isinstance(turn_duration_ms, int) or isinstance(turn_duration_ms, bool) or turn_duration_ms < 0:
                turn_duration_ms = None
            if (
                not isinstance(provider_api_duration_ms, int)
                or isinstance(provider_api_duration_ms, bool)
                or provider_api_duration_ms < 0
            ):
                provider_api_duration_ms = None
            reasoning_tokens = None
            max_tokens = 200000
            cache_hit = None
            cache_read = 0
            cache_create = 0
            input_tokens = 0
            output_tokens = 0
            cost_cached = None
            price_may_be_understated = False

            if usage and isinstance(usage, dict):
                output_details = usage.get("output_tokens_details") or {}
                raw_reasoning_tokens = usage.get("reasoning_tokens")
                if raw_reasoning_tokens is None and isinstance(output_details, dict):
                    raw_reasoning_tokens = output_details.get("reasoning_tokens")
                if (
                    isinstance(raw_reasoning_tokens, int)
                    and not isinstance(raw_reasoning_tokens, bool)
                    and raw_reasoning_tokens >= 0
                ):
                    reasoning_tokens = raw_reasoning_tokens
                cache_create = usage.get("cache_creation_input_tokens", 0) or 0
                cache_read = usage.get("cache_read_input_tokens", 0) or 0
                input_tokens = usage.get("input_tokens", 0) or 0
                output_tokens = usage.get("output_tokens", 0) or 0
                cache_creation = usage.get("cache_creation")
                cache_create_5m = 0
                cache_create_1h = 0
                if isinstance(cache_creation, dict) and (
                    "ephemeral_5m_input_tokens" in cache_creation
                    or "ephemeral_1h_input_tokens" in cache_creation
                ):
                    cache_create_5m = int(
                        cache_creation.get("ephemeral_5m_input_tokens", 0) or 0
                    )
                    cache_create_1h = int(
                        cache_creation.get("ephemeral_1h_input_tokens", 0) or 0
                    )
                    cache_create_1h += max(
                        0, cache_create - cache_create_5m - cache_create_1h
                    )
                    cache_create = max(
                        cache_create, cache_create_5m + cache_create_1h
                    )
                else:
                    cache_create_1h = cache_create
                cache_total = input_tokens + cache_create + cache_read

                from app.models import CONTEXT_LIMITS, calculate_cached_cost_usd
                max_tokens = CONTEXT_LIMITS.get(self.model, 200000)
                if self._relay_spec:
                    max_tokens = CONTEXT_LIMITS.get(self._window_model_id(), max_tokens)
                cache_hit = round(cache_read * 100 / cache_total, 2) if cache_total else None
                from app.models import TOKEN_PRICES
                prices = TOKEN_PRICES.get(price_model) or {}
                threshold = prices.get("prompt_price_threshold", 0)
                if threshold:
                    request_prompt_totals = {
                        key: sum(request[key] for request in request_usages)
                        for key in (
                            "input_tokens", "cache_read_tokens", "cache_create_tokens",
                        )
                    }
                    result_prompt_totals = {
                        "input_tokens": input_tokens,
                        "cache_read_tokens": cache_read,
                        "cache_create_tokens": cache_create,
                    }
                    request_prompt_usage_complete = (
                        bool(request_usages)
                        and not request_usage_incomplete
                        and request_prompt_totals == result_prompt_totals
                    )
                    if request_prompt_usage_complete:
                        request_output_tokens = sum(
                            request["output_tokens"] for request in request_usages
                        )
                        if request_output_tokens == output_tokens:
                            request_costs = [
                                calculate_cached_cost_usd(
                                    request["model"],
                                    input_tokens=request["input_tokens"],
                                    output_tokens=request["output_tokens"],
                                    cache_read_tokens=request["cache_read_tokens"],
                                    cache_write_5m_tokens=request["cache_write_5m_tokens"],
                                    cache_write_1h_tokens=request["cache_write_1h_tokens"],
                                )
                                for request in request_usages
                            ]
                            if all(cost is not None for cost in request_costs):
                                cost_cached = sum(request_costs)
                            else:
                                request_prompt_usage_complete = False
                        else:
                            # Per-request prompt sizes still decide Haiku's tier, but
                            # aggregate output tokens cannot be assigned to a tier.
                            output_prices = {
                                (TOKEN_PRICES.get(request["model"]) or {}).get("output")
                                for request in request_usages
                            }
                            input_cache_costs = [
                                calculate_cached_cost_usd(
                                    request["model"],
                                    input_tokens=request["input_tokens"],
                                    output_tokens=0,
                                    cache_read_tokens=request["cache_read_tokens"],
                                    cache_write_5m_tokens=request["cache_write_5m_tokens"],
                                    cache_write_1h_tokens=request["cache_write_1h_tokens"],
                                )
                                for request in request_usages
                            ]
                            if (
                                len(output_prices) == 1
                                and None not in output_prices
                                and all(cost is not None for cost in input_cache_costs)
                            ):
                                cost_cached = (
                                    sum(input_cache_costs)
                                    + output_tokens * next(iter(output_prices)) / 1_000_000
                                )
                                price_may_be_understated = any(
                                    request["input_tokens"]
                                    + request["cache_read_tokens"]
                                    + request["cache_create_tokens"] > threshold
                                    for request in request_usages
                                )
                            else:
                                request_prompt_usage_complete = False

                    if not request_prompt_usage_complete:
                        cost_cached = calculate_cached_cost_usd(
                            price_model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            cache_read_tokens=cache_read,
                            cache_write_5m_tokens=cache_create_5m,
                            cache_write_1h_tokens=cache_create_1h,
                            apply_prompt_tier=False,
                        )
                        prompt_tokens = input_tokens + cache_read + cache_create
                        if request_usages:
                            prompt_tokens = max(
                                prompt_tokens,
                                max(
                                    request["input_tokens"] + request["cache_read_tokens"]
                                    + request["cache_create_tokens"]
                                    for request in request_usages
                                ),
                            )
                        price_may_be_understated = prompt_tokens > threshold
                else:
                    cost_cached = calculate_cached_cost_usd(
                        price_model,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cache_read,
                        cache_write_5m_tokens=cache_create_5m,
                        cache_write_1h_tokens=cache_create_1h,
                    )
            elif request_usages:
                from app.models import TOKEN_PRICES, calculate_cached_cost_usd

                prices = TOKEN_PRICES.get(price_model) or {}
                threshold = prices.get("prompt_price_threshold", 0)
                request_costs = [
                    calculate_cached_cost_usd(
                        request["model"],
                        input_tokens=request["input_tokens"],
                        output_tokens=request["output_tokens"],
                        cache_read_tokens=request["cache_read_tokens"],
                        cache_write_5m_tokens=request["cache_write_5m_tokens"],
                        cache_write_1h_tokens=request["cache_write_1h_tokens"],
                        apply_prompt_tier=not request_usage_incomplete,
                    )
                    for request in request_usages
                ]
                if all(cost is not None for cost in request_costs):
                    cost_cached = sum(request_costs)
                if threshold and request_usage_incomplete:
                    price_may_be_understated = True

            output_complete = (isinstance(usage, dict) and type(usage.get("output_tokens")) is int
                               and usage["output_tokens"] >= 0)
            complete = output_complete and type(usage.get("input_tokens")) is int and usage["input_tokens"] >= 0
            if (usage and not complete) or (not usage and request_usage_incomplete):
                cost_cached = None
            api_duration_ms = self._api_delta(provider_api_duration_ms)
            if denials:
                logger.info(f"[{self.model}] {len(denials)} permission denial(s) this turn")

            turn_usage = TurnUsage(
                AggregateUsage.normalized(
                    input_tokens=input_tokens,
                    accuracy="reported" if complete else "unknown",
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read,
                    cache_create_tokens=cache_create,
                    model_calls=nt or None,
                ),
                deferred_context(max_tokens, "claude_context_usage"),
            )
            events.append(AgentEvent("turn_end", f"stop_reason={sr}, num_turns={nt}", metadata={
                "event_id": event_id,
                "session_id": msg.session_id if self._validation_profile else self._session_id,
                **({
                    "validation_id_mismatch": bool(init_id and init_id != msg.session_id),
                    "validation_tool_denied": bool(denials or self._validation_tool_denied),
                } if self._validation_profile else {}),
                "ok": not is_err,
                "is_error": is_err,
                "errors": err_list,
                "model_error": model_error,
                "claude_turn_limit": turn_limit,
                "stop_reason": sr,
                "num_turns": nt,
                "turn_duration_ms": turn_duration_ms,
                "api_duration_ms": api_duration_ms,
                "duration_basis": "api" if api_duration_ms else "turn" if turn_duration_ms else None,
                # Verbatim process counter, never the effective speed denominator.
                "provider_api_duration_ms": provider_api_duration_ms,
                "reasoning_tokens": reasoning_tokens,
                "cost_usd": cost,
                "cost_unaccounted": cost is None,
                "provider_cost_cumulative": True,
                "cost_usd_cached": round(cost_cached, 6) if cost_cached is not None else None,
                "cached_cost_is_delta": True,
                "price_may_be_understated": price_may_be_understated,
                "cache_hit": cache_hit,
                **turn_usage.metadata(output_complete=output_complete),
            }, usage=turn_usage))

        # V-919: the session id used to arrive only with ResultMessage, so a first turn cut by a
        # restart left the row without one and auto_resume_all skipped the agent entirely.
        # The CLI already writes the transcript under this id from the init message on.
        if (isinstance(msg, SystemMessage)
                and not isinstance(msg, (TaskStartedMessage, TaskProgressMessage, TaskNotificationMessage))
                and getattr(msg, "subtype", "") == "init"):
            data = msg.data if isinstance(msg.data, dict) else {}
            init_session_id = data.get("session_id")
            if init_session_id and init_session_id != self._session_id:
                self._session_id = init_session_id
                events.append(AgentEvent(
                    "status", f"claude session={init_session_id}",
                    metadata={"session_id": init_session_id},
                ))
            servers = data.get("mcp_servers")
            if ("orchestra" in self._mcp_servers and not self._validation_profile
                    and isinstance(servers, list)):
                for server in servers:
                    if not isinstance(server, dict) or server.get("name") != "orchestra":
                        continue
                    status = server.get("status")
                    if status in ("failed", "needs-auth", "disabled"):
                        logger.warning("Claude orchestra MCP %s (%s)", status, self._mcp_config_key)
                        events.append(AgentEvent(
                            "status", f"Claude orchestra MCP {status}",
                            metadata={"orchestra_mcp_status": status},
                        ))
                    break

        if (isinstance(msg, SystemMessage)
                and not isinstance(msg, (TaskStartedMessage, TaskProgressMessage, TaskNotificationMessage))
                and getattr(msg, "subtype", "") == "compact_boundary"):
            data = getattr(msg, "data", {}) or {}
            meta = data.get("compact_metadata")
            if not isinstance(meta, dict):
                meta = data.get("compactMetadata", data)
            pre = meta.get("pre_tokens", meta.get("preTokens", 0))
            post = meta.get("post_tokens", meta.get("postTokens", 0))
            trigger = meta.get("trigger", "unknown")
            events.append(AgentEvent("status",
                f"CLI auto-compacted ({trigger}): {pre:,}→{post:,} tokens"))

        return events

    def _remember_assistant_usage(self, msg: AssistantMessage) -> None:
        message_id = getattr(msg, "message_id", None)
        usage = getattr(msg, "usage", None)
        if not message_id or not isinstance(usage, dict):
            self._assistant_usage_incomplete = True
            return

        required = (
            "input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        if any(key not in usage for key in required):
            self._assistant_usage_incomplete = True
            return

        cache_create = int(usage.get("cache_creation_input_tokens", 0) or 0)
        cache_creation = usage.get("cache_creation")
        cache_create_5m = 0
        cache_create_1h = cache_create
        if isinstance(cache_creation, dict) and (
            "ephemeral_5m_input_tokens" in cache_creation
            or "ephemeral_1h_input_tokens" in cache_creation
        ):
            cache_create_5m = int(
                cache_creation.get("ephemeral_5m_input_tokens", 0) or 0
            )
            cache_create_1h = int(
                cache_creation.get("ephemeral_1h_input_tokens", 0) or 0
            )
            cache_create_1h += max(
                0, cache_create - cache_create_5m - cache_create_1h
            )
            cache_create = max(cache_create, cache_create_5m + cache_create_1h)

        request_usage = {
            "model": self._price_model(str(getattr(msg, "model", "") or "")),
            "input_tokens": int(usage.get("input_tokens", 0) or 0),
            "output_tokens": int(usage.get("output_tokens", 0) or 0),
            "cache_read_tokens": int(usage.get("cache_read_input_tokens", 0) or 0),
            "cache_create_tokens": cache_create,
            "cache_write_5m_tokens": cache_create_5m,
            "cache_write_1h_tokens": cache_create_1h,
        }
        previous = self._assistant_usage_by_message_id.get(str(message_id))
        if previous is None:
            self._assistant_usage_by_message_id[str(message_id)] = request_usage
        elif previous != request_usage:
            self._assistant_usage_incomplete = True
