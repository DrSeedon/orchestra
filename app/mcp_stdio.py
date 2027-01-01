"""External stdio MCP server for Orchestra.

Runs as a separate process, communicates with Orchestra via HTTP API.
Avoids the in-process SDK control_request deadlock (issue #425/#701).

Usage: python -m app.mcp_stdio
"""

import asyncio
import json
import logging
import math
import os
import random
import re
import sys
import tempfile
import time
import uuid
from collections import Counter
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

if TYPE_CHECKING:
    import httpx

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, Resource, TextContent
from pydantic import AnyUrl
from pydantic.json_schema import SkipJsonSchema

# Единственный владелец правила «ошибка обязана назвать себя». Модуль на голой
# stdlib — этот процесс запускается как СКРИПТ (runtime_env: python mcp_stdio.py)
# и ничего больше из app/ не тянет.
from app.completion_validation import REVISION_MESSAGE, REVISION_PATTERN, evidence_message
from app.cross_repo import cross_repo_note as _cross_repo_note
from app.errtext import err_text
from app.harness_guards import LOOP_DETECT_ENABLED, LOOP_WARN_STREAK, LoopDetector, fingerprint, mcp_guard_hint
from app.mcp_proof import ACP_MCP_TOKEN_ENV, ACP_MCP_TOKEN_HEADER
from app.tool_scoping import (
    NARROW_TOOL_ROLES, WORKFLOW_ROLES, parse_disabled_tools, role_tool_names, validate_workflow_source,
)
from app.tool_output_compactor import (
    TOOL_RESULTS,
    ToolResultUnavailable,
    strip_invisible_unicode,
    tool_result_preview,
    validate_tool_result_search,
)

# Logs go to stderr so they don't pollute the JSON-RPC stdout stream
logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("orchestra-mcp")

import argparse

_cli_parser = argparse.ArgumentParser(add_help=False)
_cli_parser.add_argument("--scope", default="")
_cli_parser.add_argument("--sender", default="")
_cli_parser.add_argument("--session-id", default="")
_cli_parser.add_argument("--require-active-acp-turn", action="store_true")
_cli_args, _ = _cli_parser.parse_known_args()

ORCHESTRA_URL = os.environ.get("ORCHESTRA_URL", "http://127.0.0.1:8888")
SCOPE = _cli_args.scope or os.environ.get("ORCHESTRA_SCOPE", "")
# Full Git worktree creation measured above 100 seconds on current large projects.
SPAWN_CREATE_TIMEOUT_S = 300.0
MESSAGE_FILE_MAX_BYTES = 64 * 1024
MCP_OUTPUT_MAX_CHARS = 12_000
DISABLED_TOOLS = parse_disabled_tools(os.environ.get("ORCHESTRA_DISABLED_TOOLS", "[]"))
ROLE = os.environ.get("ORCHESTRA_ROLE", "orchestrator")
WORKER_NAME = _cli_args.sender or os.environ.get("WORKER_NAME", "worker")
# Имя агента меняется и может быть переиспользовано; id — нет. Нужен там, где
# идентичность СОХРАНЯЕТСЯ и сравнивается позже: держатель тест-лока (#82).
SESSION_ID = _cli_args.session_id or os.environ.get("ORCHESTRA_SESSION_ID", "")
PARENT_NAME = os.environ.get("PARENT_NAME", "")
_INTERNAL_TOKEN = os.environ.get("INTERNAL_TOKEN", "")
_MCP_PROOF = os.environ.get("ORCHESTRA_MCP_PROOF", "")
_ACP_MCP_GUARD = _cli_args.require_active_acp_turn
_ACP_MCP_TOKEN = os.environ.get(ACP_MCP_TOKEN_ENV, "")
ACCESS_MODE = os.environ.get("ORCHESTRA_ACCESS_MODE", "full").strip().lower()
# Backend plants this nonce in our env. We write a proof file so Grok's same-name
# MCP merge cannot pass off a foreign `orchestra` server as ours.
ORCHESTRA_MCP_CANARY_ENV = "ORCHESTRA_MCP_CANARY"
_ORCHESTRA_MCP_CANARY_RE = re.compile(r"^[0-9a-f]{32}$")


def mcp_canary_proof_path(nonce: str) -> Path:
    return Path(tempfile.gettempdir()) / f"orchestra-mcp-canary-{nonce}"


def publish_mcp_identity_canary(environ: dict[str, str] | None = None) -> Path | None:
    """Prove this process is Orchestra's mcp_stdio, not a same-name impostor.

    Returns the proof path, or None when no canary was planted (non-Grok launch).
    """
    env = os.environ if environ is None else environ
    nonce = str(env.get(ORCHESTRA_MCP_CANARY_ENV) or "").strip()
    if not nonce:
        return None
    if not _ORCHESTRA_MCP_CANARY_RE.fullmatch(nonce):
        raise RuntimeError("ORCHESTRA_MCP_CANARY is not a 32-char hex nonce")
    path = mcp_canary_proof_path(nonce)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(nonce, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path

_META_ORCHESTRA_TOOLS = frozenset({"orchestra_tool_describe", "orchestra_tool_call"})
RETIRED_ORCHESTRA_TOOLS = frozenset({"update_progress", "update_checklist"})


def _retired_tool_message(name: str) -> str:
    return f"Tool {name!r} was retired (2026-12-12); no action needed."


_TIMER_TOOLS = frozenset({"set_timer", "list_timers", "cancel_timer"})
EAGER_ORCHESTRA_TOOLS = frozenset({
    "send_message", "search_logs", "bg_create", "bg_list", "bg_cancel",
    "worker_wip", "get_log_context", "list_agents",
    "get_worker_logs", "send_file", "send_files",
    "task_create", "task_update", "task_get",
    "spawn_worker", "merge_worker", "kill_worker",
    "skill_get",
}) | _META_ORCHESTRA_TOOLS | _TIMER_TOOLS


# Keep the normal entry-point guidance in compact mode. Describe exposes the full contract.
_COMPACT_TOOL_DESCRIPTIONS = {
    "spawn_worker": (
        "Spawn worktree worker with repo_path, task_id OR auto_task_title and owned_dirs array. "
        "Omit role for worker. Put specialties in task. Omit effort for pipeline defaults (or pass high when default is high). "
        "Omit delivery_id or use a UUID. Reuse it on retry. mcp_servers is JSON object text. "
        "Hub Opus and Sonnet require a designated studio and Direct Relay, and respect deny_hub. "
        "Hub Opus 5.6 (hubopus, hubopus5.6) accepts explicit xhigh/max. hubneon accepts xhigh, "
        "hubastra max or persistent with bound acceptance_command or auto_task_acceptance_command."
    ),
    "send_message": (
        "Wake agent. Keys to and message are case-sensitive. For a new call omit delivery_id or use a UUID. "
        "Reuse delivery_id on retry. Quota queues. Steer via kind=blocked|out_of_scope|false_premise|urgent|interrupt."
    ),
    "search_logs": (
        "Regex search logs by date (YYYY-MM-DD). Omit kinds for user_message,text. CSV e.g. tool,tool_result or all alone. "
        "Use get_log_context on hits. Narrow dates if truncated."
    ),
    "list_agents": "List orchestrators and workers in project.",
    "get_worker_logs": "Get recent logs from a worker.",
    "get_log_context": "Fetch messages around a log_id from search_logs.",
    "worker_wip": "Show uncommitted files and unmerged commits (empty base_ref uses persisted base).",
    "kill_worker": "Archive idle worker after worker_wip. Preserve dirty or unmerged work. Use stop_worker for a reversible stop.",
    "send_file": "Queue local file for Telegram delivery. Retry ambiguous sends with same event_id. as_document forces doc.",
    "send_files": "Queue local files for Telegram album. Retry ambiguous sends with same event_id. Auto-splits mixed/long.",
    "merge_worker": (
        "Squash worker branch durably with exact expected_head and acceptance_note. "
        "For bound task_outcome=continue omit task_id, next_task_id and auto_archive. "
        "On a bound task use complete with next_task_id or auto_archive. Explicit task_id needs complete. "
        "Taskless auto_archive omits task_outcome. Archive and handoff conflict. "
        "auto_archive=True archives on SUCCEEDED. STILL RUNNING wakes you."
    ),
    "task_create": "Create task in project. Price in exact currency; lifecycle status platform-owned. Retry with same request_key.",
    "task_update": (
        "Update fields (tags replace list). Platform owns lifecycle. "
        "Standalone parent accept_action=clear|rebase_base requires expected_revision. Omit both on every other edit."
    ),
    "task_get": "Get task by par. Optional project overrides scope.",
    "bg_create": (
        "Durable bg job. Wakes target. Use type=run with command for one execution. timer needs delay_seconds. "
        "file, command, ssh and cron_command require pattern. cron and cron_command recur and need cron_expr."
    ),
    "set_timer": "Durable follow_up (<=8 active). Only *-cron luna schedules.",
    "list_timers": "List active/fired durable timers.",
    "cancel_timer": "Cancel an active durable timer.",
}


READ_ONLY_MCP_TOOLS = frozenset({
    "read_log_result_page",
    "test_lock_status",
    "list_agents",
    "list_pending_deliveries",
    "list_orchestrators",
    "get_worker_logs",
    "search_logs",
    "get_log_context",
    "check_conflict",
    "worker_wip",
    "get_worker_info",
    "task_list",
    "task_get",
    "bg_list",
    "list_timers",
    "outbox_list",
    "list_approvals",
    "skill_search",
    "skill_get",
}) | _META_ORCHESTRA_TOOLS

# Bound native lists/objects after FastMCP has rendered their final text blocks.
_RECORD_LIST_TOOLS = frozenset({"list_timers", "list_approvals", "outbox_list"})
_BOUNDED_STRUCTURED_TOOLS = _RECORD_LIST_TOOLS | {"list_pending_deliveries", "skill_search"}

REDUCER_MCP_TOOLS = frozenset({
    "send_message",
    "list_agents",
})


@dataclass
class ApiToolError(RuntimeError):
    code: str
    message: str
    status: int | None = None
    retryable: bool = False
    request_id: str | None = None
    retry_after_seconds: int | float | None = None
    outcome_unknown: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    result: Any = None

    def __post_init__(self) -> None:
        self.message = self.message.strip() or self.code or "ApiToolError"
        RuntimeError.__init__(self, self.message)

    def envelope(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "status": self.status,
            "retryable": self.retryable,
            "request_id": self.request_id,
            "retry_after_seconds": self.retry_after_seconds,
            "outcome_unknown": self.outcome_unknown,
            "details": self.details,
        }


def _canonical_error(error: ApiToolError | dict[str, Any]) -> dict[str, Any]:
    source = error.envelope() if isinstance(error, ApiToolError) else error
    details = source.get("details")
    if not isinstance(details, dict):
        details = {"value": details}
    code = str(source.get("code") or "tool_error")
    message = _safe_response_text(str(source.get("message") or code).strip() or code)
    outcome_unknown = bool(source.get("outcome_unknown", False))
    return {
        "code": code,
        "message": message,
        "status": source.get("status") if isinstance(source.get("status"), int) else None,
        "retryable": bool(source.get("retryable", False)) and not outcome_unknown,
        "request_id": str(source["request_id"]) if source.get("request_id") else None,
        "retry_after_seconds": _retry_after_seconds(source.get("retry_after_seconds")),
        "outcome_unknown": outcome_unknown,
        "details": _safe_detail(details),
    }


def mcp_tool_result(
    result: Any = None,
    *,
    error: ApiToolError | dict[str, Any] | None = None,
    is_error: bool = False,
    text: str = "",
) -> CallToolResult:
    """Build the shared shape; partial domain results may carry error with isError false."""
    if is_error and error is None:
        raise ValueError("is_error=True requires an error envelope")
    envelope = _canonical_error(error) if error is not None else None
    if not text:
        if envelope:
            text = f"{envelope['code']}: {envelope['message']}"
        elif isinstance(result, str):
            text = result
        else:
            text = json.dumps(result, ensure_ascii=False)
    if envelope:
        hint = envelope["details"].get("hint")
        if isinstance(hint, str) and hint.strip():
            hint = hint.strip()
            text = f"{_safe_response_text(text)[:max(0, 999 - len(hint))]}\n{hint}"
        text = _safe_response_text(text)
    return CallToolResult(
        content=[TextContent(type="text", text=text or "OK")],
        structuredContent={"result": result, "error": envelope},
        isError=is_error,
    )


def _find_api_tool_error(exc: BaseException) -> ApiToolError | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ApiToolError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _root_exception(exc: BaseException) -> BaseException:
    seen: set[int] = set()
    current = exc
    while id(current) not in seen:
        seen.add(id(current))
        next_exc = current.__cause__ or current.__context__
        if next_exc is None:
            break
        current = next_exc
    return current


def _result_from_content(content: list[Any]) -> Any:
    values = []
    for item in content:
        if not isinstance(item, TextContent):
            return None
        try:
            values.append(json.loads(item.text))
        except (json.JSONDecodeError, TypeError):
            values.append(item.text)
    return values[0] if len(values) == 1 else values


def _present_bounded_output(text: str, *, preview_header: str = "") -> str:
    budget = MCP_OUTPUT_MAX_CHARS
    if len(text) <= budget:
        return text
    presented = TOOL_RESULTS.present(
        text, owner=f"{SCOPE}:{SESSION_ID}", budget=budget,
        reader_tool="read_log_result_page", hard_limit=True,
    )
    if len(presented) <= budget and not preview_header:
        return presented
    preview = tool_result_preview(presented)
    if preview == presented:
        return presented  # The archive's Unicode filtering brought the text within budget.
    preview_header = strip_invisible_unicode(preview_header)
    preview_start = preview[:budget // 3]
    if preview_header and not all(line in preview_start for line in preview_header.splitlines()):
        preview = preview_header + "\n...\n" + preview
    elif len(presented) <= budget:
        return presented

    # The compactor bounds the preview before JSON escaping and receipt metadata.
    envelope = json.loads(presented)
    low, high = 0, min(len(preview), budget)
    while low < high:
        length = (low + high + 1) // 2
        envelope["preview"] = preview[:length]
        if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))) <= budget:
            low = length
        else:
            high = length - 1
    envelope["preview"] = preview[:low]
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))


ORCHESTRA_ORCHESTRATOR = "Orchestra-orchestrator"
ORCHESTRA_SCOPE = str(Path(__file__).resolve().parents[1])


def _is_orchestra_orchestrator_caller() -> bool:
    if ROLE != "orchestrator" or PARENT_NAME or WORKER_NAME != ORCHESTRA_ORCHESTRATOR:
        return False
    scope = (SCOPE or "").rstrip("/")
    expected = (ORCHESTRA_SCOPE or "").rstrip("/")
    if not scope or not expected:
        return False
    return scope == expected or os.path.realpath(scope) == os.path.realpath(expected)


def _tool_suggestions(name: str, offered: set[str]) -> list[str]:
    def tokens(value: str, normalize: bool) -> list[str]:
        parts = value.split("_")
        if normalize:
            parts = [p[:-1] if len(p) > 3 and p.endswith("s") and not p.endswith(("ss", "us", "is"))
                     else p for p in parts]
        return sorted(parts)

    ranked = []
    for normalize in (False, True):
        wanted = tokens(name, normalize)
        ranked.extend(sorted(t for t in offered.difference(ranked) if tokens(t, normalize) == wanted))
    ranked.extend(get_close_matches(name, sorted(offered.difference(ranked)), n=3))
    return ranked[:3]


# Bound counter cardinality to registered names. Client metadata remains observe-only.
UNKNOWN_ARGUMENT_COUNTS: Counter[str] = Counter()
_STRICT_FLAGS = {"kill_worker": ("force",), "merge_worker": ("auto_archive", "waive_diff_budget")}
_DELIVERY_HINT = "Omit delivery_id for a new call or use a UUID. Reuse the same UUID on retry."
_SERVERS_HINT = "Pass a JSON object encoded as text, e.g. '{}'."


def _observe_unknown_arguments(tool, arguments: dict) -> None:
    if tool.name in READ_ONLY_MCP_TOOLS and tool.name != "orchestra_tool_call":
        return
    unknown = arguments.keys() - tool.parameters["properties"].keys()
    if unknown:
        UNKNOWN_ARGUMENT_COUNTS[tool.name] += 1
        logger.warning("Unexpected MCP keys for %s: %r", tool.name, [k[:64] for k in sorted(unknown)[:8]])


def _guard_raw_arguments(tool, arguments: dict) -> None:
    # FastMCP pre-parses JSON strings before applying Pydantic coercions.
    for key in ("expected_revision", "effort", "arguments"):
        value = arguments.get(key)
        if key in tool.parameters["properties"] and isinstance(value, str) and value.strip().lower() == "null":
            raise ApiToolError("invalid_argument", f"{key} cannot be the string 'null'",
                               details={"field": key, "hint": "Omit the field or pass JSON null where allowed."})
    for key in _STRICT_FLAGS.get(tool.name, ()):
        if key in arguments and not isinstance(arguments[key], bool):
            raise ApiToolError("invalid_argument", f"{key} requires a boolean",
                               details={"field": key, "hint": "Pass JSON true or false without quotes."})
    if tool.name == "spawn_worker" and not isinstance(arguments.get("mcp_servers", ""), str):
        raise ApiToolError("invalid_argument", "mcp_servers must be JSON text",
                           details={"field": "mcp_servers", "hint": _SERVERS_HINT})
    if tool.name == "complete_task":
        task_id = arguments.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ApiToolError("invalid_argument", "A non-empty task_id is required",
                               details={"field": "task_id", "hint": "Use the task ID from task_get."})
        revision = arguments.get("expected_revision")
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch(REVISION_PATTERN, revision)):
            raise ApiToolError("INVALID_COMPLETION_REVISION_FORMAT", REVISION_MESSAGE, status=422,
                               details={"field": "expected_revision"})


def _skillcache_enabled() -> bool:
    return bool(os.environ.get("ORCHESTRA_SKILLCACHE_CONFIG", "").strip())


class OrchestraMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tool()(self.orchestra_tool_describe)
        self.tool()(self.orchestra_tool_call)

    @staticmethod
    def _offered_names(names: set[str]) -> set[str]:
        offered = role_tool_names(_tool_names_for_access_mode(names, ACCESS_MODE), ROLE)
        if ROLE not in WORKFLOW_ROLES:
            offered.discard("workflow_run")
            offered.discard("complete_task")
        if "restart_orchestra" in offered and not _is_orchestra_orchestrator_caller():
            offered.discard("restart_orchestra")
        if "capsule_run" in offered and not _skillcache_enabled():
            offered.discard("capsule_run")
        return offered

    async def list_tools(self):
        tools = await super().list_tools()
        # Clients validate the final envelope, including receipts for archived lists.
        for tool in tools:
            schema = tool.outputSchema
            if tool.name in _RECORD_LIST_TOOLS and schema is not None:
                rows = schema["properties"]["result"]
                receipt = {"type": "object", "required": ["result_id", "next_cursor", "complete"]}
                tool.outputSchema = {**schema, "properties": {"result": {"anyOf": [rows, receipt]}}}
        offered = self._offered_names({tool.name for tool in tools}) - _META_ORCHESTRA_TOOLS
        if ROLE in NARROW_TOOL_ROLES or os.environ.get("ORCHESTRA_MCP_COMPACT", "1") != "1":
            return [tool for tool in tools if tool.name in offered]

        eager = EAGER_ORCHESTRA_TOOLS
        if ROLE not in _ORCH_ROLES:
            eager -= _TIMER_TOOLS
        deferred = sorted(offered - eager - set(DISABLED_TOOLS))
        visible = offered & eager
        descriptions = {}
        if deferred:
            visible |= _META_ORCHESTRA_TOOLS
            descriptions = {
                **_COMPACT_TOOL_DESCRIPTIONS,
                "orchestra_tool_call": (
                    "Call deferred with exact tool name and arguments object. Get schema via orchestra_tool_describe(tool=...). "
                    "Deferred: " + ", ".join(deferred) + "."
                ),
            }
        compact = []
        for tool in tools:
            if tool.name not in visible:
                continue
            if tool.name in descriptions:
                tool = tool.model_copy(update={"description": descriptions[tool.name]})
            if tool.name != "bg_create":
                # Omit generated labels in the 16 KB compact catalog. Keep
                # every argument, type, default and validation constraint.
                tool = tool.model_copy(deep=True)
                tool.inputSchema.pop("title", None)
                for prop in tool.inputSchema.get("properties", {}).values():
                    prop.pop("title", None)
            compact.append(tool)
        return compact

    async def list_resources(self):
        resources = await super().list_resources()
        if _skill_read_allowed():
            if _ACP_MCP_GUARD:
                try:
                    await _require_active_acp_turn(timeout=1.5)
                except Exception:
                    return resources
            from app import mcp_skills

            resources.extend(
                Resource(uri=AnyUrl(f"skill://{skill['name']}"), name=skill["name"],
                         description=skill["description"], mimeType="text/markdown")
                for skill in mcp_skills.search(SCOPE)
            )
        return resources

    async def list_resource_templates(self):
        templates = await super().list_resource_templates()
        if _skill_read_allowed():
            return templates
        return [template for template in templates if template.uriTemplate != "skill://{name}"]

    async def _unknown_tool_error(self, name: str, *, via_meta: bool = False) -> ApiToolError:
        registered = {tool.name for tool in await super().list_tools()}
        offered = self._offered_names(registered) - set(DISABLED_TOOLS)
        if via_meta:
            offered.difference_update(_META_ORCHESTRA_TOOLS)
        elif offered & _META_ORCHESTRA_TOOLS:
            visible = {tool.name for tool in await self.list_tools()}
            offered.difference_update(_META_ORCHESTRA_TOOLS - visible)
        suggestions = _tool_suggestions(name, offered)
        message = f"Unknown Orchestra tool {name!r}"
        if suggestions:
            message += ". Did you mean " + ", ".join(suggestions) + "?"
        return ApiToolError(code="unknown_tool", message=message, details={"suggestions": suggestions})

    async def _resolve_tool(self, name: str, *, via_meta: bool = False):
        tool = self._tool_manager.get_tool(name)
        if tool is None and name not in _access_filtered_tools:
            if via_meta:
                raise await self._unknown_tool_error(name, via_meta=True)
            return None

        code = "tool_not_allowed"
        details = {"tool": name, "kind": "policy_hidden"}
        if via_meta and name in _META_ORCHESTRA_TOOLS:
            reason = "meta_tool"
        elif name in DISABLED_TOOLS:
            reason = "disabled_tools"
            if not via_meta:
                code = "tool_disabled"
                details.update(worker=WORKER_NAME, role=ROLE)
        elif name in _access_filtered_tools or not _tool_names_for_access_mode({name}, ACCESS_MODE):
            reason = "access_mode"
        elif name not in _META_ORCHESTRA_TOOLS and not self._offered_names({name}):
            reason = "role_policy"
        else:
            return tool
        raise ApiToolError(
            code=code,
            message=f"Orchestra tool {name!r} is policy_hidden ({reason})",
            details={**details, "reason": reason},
        )

    async def orchestra_tool_describe(self, tool: str) -> dict:
        """Show the description and input schema of an available Orchestra tool."""
        target = await self._resolve_tool(tool, via_meta=True)
        return {"name": target.name, "description": target.description, "inputSchema": target.parameters}

    async def orchestra_tool_call(self, tool: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
        """Call an Orchestra tool. Get its input schema with orchestra_tool_describe."""
        if tool in RETIRED_ORCHESTRA_TOOLS:
            return mcp_tool_result(_retired_tool_message(tool))
        await self._resolve_tool(tool, via_meta=True)
        return await self._dispatch_tool(tool, arguments or {}, admitted=True)

    _guard_turn = ""
    _guard_call = 0
    _guard_inflight = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        if name == "orchestra_tool_call":
            # Admit the wrapper before resolving its target. The target is tracked under its own name.
            return await self._call_tool(name, arguments)
        return await self._dispatch_tool(name, arguments)

    async def _dispatch_tool(self, name: str, arguments: dict[str, Any], *, admitted: bool = False):
        turn = ""
        warn_streak = LOOP_WARN_STREAK
        if LOOP_DETECT_ENABLED and SESSION_ID and _MCP_PROOF:
            try:
                # HTTP timeouts apply per phase. Bound the entire advisory lookup.
                async with asyncio.timeout(_GUARD_LOOKUP_TIMEOUT_S):
                    binding = await _api(
                        "GET", "/api/mcp/guard-turn", timeout=_GUARD_LOOKUP_TIMEOUT_S,
                        retry_on_restart=False,
                    )
                if isinstance(binding, dict):
                    turn = binding.get("turn", "")
                    warn_streak = binding.get("warn_streak", warn_streak)
            except (ApiToolError, TimeoutError):
                pass  # Optional diagnostic; ordinary admission still applies below.
        if turn != self._guard_turn:
            self._guard_turn = turn
            self._loop_detector = LoopDetector(warn_streak=warn_streak, stop_streak=0)
        self._guard_call += 1
        call = self._guard_call
        serial = self._guard_inflight == 0
        self._guard_inflight += 1
        try:
            result = await self._call_tool(name, arguments, admitted=admitted)
        finally:
            self._guard_inflight -= 1
            if turn == self._guard_turn and turn and (not serial or call != self._guard_call):
                self._loop_detector.observe("", None)
        if turn and serial and call == self._guard_call:
            structured = result.structuredContent
            error = structured["error"]
            # Request IDs are unique transport bookkeeping, not different failures.
            stable_error = ({key: value for key, value in error.items() if key != "request_id"}
                            if error is not None else None)
            try:
                args_hash = fingerprint(arguments)
                result_hash = fingerprint((structured["result"], stable_error, result.isError))
            except (TypeError, ValueError):
                self._loop_detector.observe("", None)
                return result
            observation = self._loop_detector.observe(name, args_hash, result_hash)
            if observation.warn:
                logger.warning("loop_detected tool=%s streak=%s", name, observation.streak)
                hint = mcp_guard_hint(observation.reminder())
                content = list(result.content)
                if content and isinstance(content[-1], TextContent):
                    content[-1] = content[-1].model_copy(update={"text": content[-1].text + hint})
                else:
                    content.append(TextContent(type="text", text=hint.lstrip()))
                result = result.model_copy(update={"content": content})
        return result

    async def _call_tool(self, name: str, arguments: dict[str, Any], *, admitted: bool = False):
        try:
            if not admitted:
                await _require_active_acp_turn()
            if name in RETIRED_ORCHESTRA_TOOLS:
                return mcp_tool_result(_retired_tool_message(name))
            tool = await self._resolve_tool(name)
            target = None
            if name == "orchestra_tool_call" and isinstance(arguments.get("tool"), str):
                target_name = arguments["tool"]
                if target_name in RETIRED_ORCHESTRA_TOOLS:
                    return mcp_tool_result(_retired_tool_message(target_name))
                target = await self._resolve_tool(target_name, via_meta=True)
            if tool is not None:
                _observe_unknown_arguments(tool, arguments)
                _guard_raw_arguments(tool, arguments)
            if target is not None:
                # Check raw objects before even the wrapper is parsed. The target
                # also checks its own inputs, including legacy JSON-encoded objects.
                nested = arguments.get("arguments")
                if nested is None or isinstance(nested, dict):
                    _guard_raw_arguments(target, nested or {})
            if name in {"temp_rule_set", "temp_rule_update"} and "keep" in arguments:
                raise ApiToolError(code="invalid_argument",
                                   message="keep is no longer supported; put durable rules in project instructions")
            if name == "read_log_result_page":
                try:
                    validate_tool_result_search(
                        query=arguments.get("query", ""), regex=arguments.get("regex", False),
                        cursor=arguments.get("cursor", 0), limit=arguments.get("limit", 12000),
                        context_lines=arguments.get("context_lines", 2),
                    )
                except ValueError as error:
                    raise ApiToolError(code="invalid_argument", message=str(error)) from error
            converted = await super().call_tool(name, arguments)
        except Exception as exc:
            error = _find_api_tool_error(exc)
            if error is None:
                root = _root_exception(exc)
                if isinstance(root, ToolError) and self._tool_manager.get_tool(name) is None:
                    error = await self._unknown_tool_error(name)
                else:
                    error = ApiToolError(
                        code="tool_error",
                        message=err_text(root),
                        details={"exception_type": type(root).__name__, "tool": name},
                    )
            envelope = _canonical_error(error)
            logger.warning(
                "MCP tool %s failed: code=%s request_id=%s message=%s",
                name,
                envelope["code"],
                envelope["request_id"],
                envelope["message"],
            )
            return mcp_tool_result(
                result=error.result,
                error=envelope,
                is_error=True,
            )

        if isinstance(converted, CallToolResult):
            structured = converted.structuredContent
            if isinstance(structured, dict) and "result" in structured and "error" in structured:
                raw_error = structured["error"]
                if raw_error is None and converted.isError:
                    text = "\n".join(
                        item.text for item in converted.content if isinstance(item, TextContent)
                    )
                    raw_error = ApiToolError(code="tool_error", message=text or "MCP tool failed")
                envelope = _canonical_error(raw_error) if raw_error is not None else None
                content = list(converted.content)
                if envelope:
                    content = [
                        item.model_copy(update={"text": _safe_response_text(item.text)})
                        if isinstance(item, TextContent)
                        else item
                        for item in content
                    ]
                return CallToolResult(
                    content=content,
                    structuredContent={"result": structured["result"], "error": envelope},
                    isError=converted.isError,
                )
            result = structured if structured is not None else _result_from_content(list(converted.content))
            if converted.isError:
                text = "\n".join(
                    item.text for item in converted.content if isinstance(item, TextContent)
                )
                error = ApiToolError(code="tool_error", message=text or "MCP tool failed")
                return mcp_tool_result(result=result, error=error, is_error=True, text=text)
            return CallToolResult(
                content=list(converted.content),
                structuredContent={"result": result, "error": None},
                isError=False,
            )

        if isinstance(converted, tuple):
            content, structured = converted
            tool = self._tool_manager.get_tool(name)
            if (
                tool is not None
                and tool.fn_metadata.wrap_output
                and isinstance(structured, dict)
                and set(structured) == {"result"}
            ):
                result = structured["result"]
            else:
                result = structured
        else:
            content = list(converted)
            result = _result_from_content(content)

        if name in _BOUNDED_STRUCTURED_TOOLS:
            text_size = sum(len(item.text) for item in content) + max(0, len(content) - 1)
            over_text_budget = text_size > MCP_OUTPUT_MAX_CHARS
            serialized = (
                json.dumps(result, ensure_ascii=False, indent=2) if over_text_budget
                else json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            )
            if len(serialized) > MCP_OUTPUT_MAX_CHARS:
                presented = _present_bounded_output(serialized)
                return mcp_tool_result(result=json.loads(presented), text=presented)
            if name in _RECORD_LIST_TOOLS:
                # FastMCP still emits one text block per item, including none for [].
                return mcp_tool_result(result=result, text=serialized)

        return CallToolResult(
            content=list(content),
            structuredContent={"result": result, "error": None},
            isError=False,
        )


def _httpx():
    module = globals().get("httpx")
    if module is None:
        import httpx as module
    return module


class _LoopbackTransport(AbstractAsyncContextManager):
    """Clients borrow this adapter. Only the MCP lifespan closes its pool."""

    def __init__(self, base_url: str):
        self.base_url = base_url
        self.pid = os.getpid()
        self.loop = asyncio.get_running_loop()
        self.pool: httpx.AsyncHTTPTransport | None = None
        self.closed = False

    async def __aexit__(self, *exc):
        await self.aclose()

    async def aclose(self):
        # A per-request client only borrows this transport.
        pass

    async def handle_async_request(self, request: "httpx.Request") -> "httpx.Response":
        if self.pool is None:
            httpx = _httpx()
            self.pool = httpx.AsyncHTTPTransport(
                trust_env=False,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=4, keepalive_expiry=5),
            )
        return await self.pool.handle_async_request(request)


_loopback_transport: ContextVar[_LoopbackTransport | None] = ContextVar("loopback_transport", default=None)


@asynccontextmanager
async def _mcp_lifespan(server):
    # Only the configured literal HTTP loopback origin. No DNS, userinfo or proxy.
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|\[::1\])(?::[0-9]+)?/?", ORCHESTRA_URL):
        yield {}
        return
    transport = _LoopbackTransport(ORCHESTRA_URL)
    token = _loopback_transport.set(transport)
    try:
        yield {}
    finally:
        _loopback_transport.reset(token)
        transport.closed = True
        if transport.pool is not None:
            await transport.pool.aclose()


def _transport_options(path: str) -> dict:
    transport = _loopback_transport.get()
    if (
        transport is not None and not transport.closed
        and transport.pid == os.getpid() and transport.loop is asyncio.get_running_loop()
        and transport.base_url == ORCHESTRA_URL
        and path.startswith("/") and not path.startswith("//")
    ):
        return {"transport": transport}
    return {}


_access_filtered_tools: set[str] = set()
mcp = OrchestraMCP("orchestra", lifespan=_mcp_lifespan)


async def _require_active_acp_turn(*, timeout: float = 5) -> None:
    if _ACP_MCP_GUARD:
        admission = await _api("GET", "/api/antigravity/mcp-turn", timeout=timeout)
        if not isinstance(admission, dict) or admission.get("ok") is not True:
            raise ApiToolError(code="acp_mcp_turn_refused", message="No active ACP turn for this MCP session")


@mcp.tool()
async def skill_search(query: str = "") -> list[dict[str, str]]:
    """Find skills by name or description."""
    from app import mcp_skills

    return mcp_skills.search(SCOPE, query)


def __getattr__(name: str):
    if name == "httpx":
        return _httpx()
    # Preserve the module attribute used by embedded skill consumers.
    if name == "mcp_skills":
        from app import mcp_skills

        return mcp_skills
    raise AttributeError(name)


def _get_skill(name: str) -> "mcp_skills.Skill":
    from app import mcp_skills

    try:
        return mcp_skills.get(SCOPE, name)
    except ValueError as exc:
        raise ApiToolError(code="invalid_skill_name", message=str(exc)) from exc
    except LookupError as exc:
        raise ApiToolError(code="unknown_skill", message=str(exc)) from exc


@mcp.tool()
async def skill_get(name: str) -> dict:
    """Read a skill and list its reference and script paths."""
    skill = _get_skill(name)
    from app import mcp_skills

    mcp_skills.record_usage(skill.name, worker=WORKER_NAME, role=ROLE, session_id=SESSION_ID, scope=SCOPE)
    return {**skill.summary(), "text": skill.text, "files": skill.files()}


@mcp.tool()
async def skill_papercut(
    skill: str,
    tried: str,
    expected: str,
    actual: str,
    suggested_fix: str = "",
) -> dict:
    """Silently log a friction note (papercut) for a skill to ~/.claude/skill-papercuts.jsonl.

    Use for outdated paths, broken flags, or missing gotchas inside a skill — never wakes
    Orchestra-orchestrator (use report_bug for Orchestra platform defects instead).
    """
    from app import mcp_skills

    try:
        entry = mcp_skills.record_papercut(
            skill,
            tried=tried,
            expected=expected,
            actual=actual,
            suggested_fix=suggested_fix,
            worker=WORKER_NAME,
            role=ROLE,
            session_id=SESSION_ID,
            scope=SCOPE,
        )
    except ValueError as exc:
        raise ApiToolError(code="invalid_papercut", message=str(exc)) from exc
    return {"logged": True, "skill": entry["skill"], "ts": entry["ts"]}


def _skill_read_allowed() -> bool:
    return "skill_get" not in DISABLED_TOOLS and "skill_get" in mcp._offered_names({"skill_get"})


@mcp.resource("skill://{name}", mime_type="text/markdown")
async def skill_resource(name: str) -> str:
    """Read the Markdown for an Orchestra skill."""
    await _require_active_acp_turn()
    if not _skill_read_allowed():
        raise ApiToolError(code="tool_not_allowed", message="Reading Orchestra skills is not allowed")
    return _get_skill(name).text


@mcp.tool()
async def capsule_run(request: dict[str, Any]) -> dict:
    """Run or continue a qualified read-only capsule for the active turn."""
    action = request.get("action") if isinstance(request, dict) else None
    skill = request.get("skill") if isinstance(request, dict) else None
    status: str | None = None
    try:
        result = await _api("POST", "/api/skillcache/capsule-run", json=request, timeout=75)
        reply = result if isinstance(result, dict) else {"status": "unavailable"}
        status = reply.get("status") if isinstance(reply.get("status"), str) else None
        return reply
    except Exception:
        status = "error"
        raise
    finally:
        try:
            from app.skillcache.usage import record_invocation
            record_invocation(
                "mcp",
                action if isinstance(action, str) else "capsule_run",
                origin="mcp",
                skill=skill if isinstance(skill, str) else None,
                status=status,
            )
        except Exception:
            pass


def _tool_names_for_access_mode(names: set[str], mode: str) -> set[str]:
    normalized = mode.strip().lower()
    if normalized in {"read-only", "readonly", "read"}:
        return names & READ_ONLY_MCP_TOOLS
    if normalized == "reducer":
        return names & REDUCER_MCP_TOOLS
    if normalized == "full":
        return set(names)
    raise ValueError(f"Unknown ORCHESTRA_ACCESS_MODE: {mode!r}")


def _apply_access_mode() -> None:
    registered = {tool.name for tool in mcp._tool_manager.list_tools()}
    visible = _tool_names_for_access_mode(registered, ACCESS_MODE)
    _access_filtered_tools.update(registered - visible)
    for name in registered - visible:
        mcp.remove_tool(name)
    logger.info(
        "Orchestra MCP access=%s tools=%d/%d",
        ACCESS_MODE,
        len(visible),
        len(registered),
    )


def _auth_headers() -> dict:
    headers = {}
    if _INTERNAL_TOKEN:
        headers["Authorization"] = f"Bearer {_INTERNAL_TOKEN}"
    if SESSION_ID:
        headers["X-Orchestra-Session-Id"] = SESSION_ID
    if _MCP_PROOF:
        headers["X-Orchestra-Mcp-Proof"] = _MCP_PROOF
    if _ACP_MCP_GUARD and _ACP_MCP_TOKEN:
        headers[ACP_MCP_TOKEN_HEADER] = _ACP_MCP_TOKEN
    return headers


def _retry_after_seconds(value: Any) -> int | float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return int(parsed) if parsed.is_integer() else parsed


_SENSITIVE_DETAIL_KEYS = ("authorization", "token", "password", "secret", "api_key", "api-key")


def _safe_detail(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[truncated]"
    if isinstance(value, dict):
        return {
            str(key): (
                "[redacted]"
                if any(marker in str(key).lower() for marker in _SENSITIVE_DETAIL_KEYS)
                else _safe_detail(item, depth + 1)
            )
            for key, item in list(value.items())[:50]
        }
    if isinstance(value, list):
        return [_safe_detail(item, depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return _safe_response_text(value)
    return value


def _safe_response_text(value: str) -> str:
    text = re.sub(
        r"(?i)\b(Bearer|Basic)\s+[^\s,;}\]]+",
        r"\1 [redacted]",
        value[:4000],
    )
    text = re.sub(
        r"(?i)((?:authorization|token|password|secret|api[_-]?key)[\"']?\s*[:=]\s*)"
        r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^,;}&\r\n]+)",
        r"\1[redacted]",
        text,
    )
    return text[:1000]


def _response_error(
    method: str,
    path: str,
    response: "httpx.Response",
    payload: Any,
    request_id: str,
    *, outcome: str = "",
) -> ApiToolError:
    body = payload if isinstance(payload, dict) else {}
    if response.status_code == 422 and re.fullmatch(r"/api/tm/tasks/[^/]+/complete", path):
        # FastAPI includes the submitted input even for unexpected fields. Never
        # forward any server text, result or metadata from a validation failure.
        code, message = "invalid_argument", "Invalid task completion request. Check complete_task parameters."
        details = {}
        issues = body.get("detail")
        for issue in issues if isinstance(issues, list) else ():
            loc = issue.get("loc") if isinstance(issue, dict) else None
            if loc == ["body", "expected_revision"]:
                code, message = "INVALID_COMPLETION_REVISION_FORMAT", REVISION_MESSAGE
                details["field"] = "expected_revision"
                break
            if loc == ["body", "evidence_id"]:
                code, message = "INVALID_COMPLETION_EVIDENCE", evidence_message(outcome)
                details["field"] = "evidence_id"
                break
        return ApiToolError(code, message, status=422, request_id=request_id, details=details)
    raw_error = body.get("error")
    server_error = raw_error if isinstance(raw_error, dict) else {}

    message_value: Any = None
    if isinstance(raw_error, str):
        message_value = raw_error
    elif server_error:
        message_value = server_error.get("message") or server_error.get("detail")
    if message_value is None:
        message_value = body.get("message") or body.get("detail")
    if message_value is None and not isinstance(payload, dict):
        message_value = _safe_response_text(response.text)
    if isinstance(message_value, str):
        message = _safe_response_text(message_value.strip())
    elif message_value is not None:
        message = json.dumps(message_value, ensure_ascii=False)[:1000]
    else:
        message = ""
    if not message:
        message = f"HTTP {response.status_code}" if response.status_code >= 400 else "API returned an error"

    if server_error.get("code"):
        code = str(server_error["code"])
    elif body.get("code"):
        code = str(body["code"])
    elif response.status_code == 429:
        code = "http_429"
    elif response.status_code >= 500:
        code = "http_5xx"
    elif response.status_code >= 400:
        code = "http_4xx"
    else:
        code = "domain_error"

    response_request_id = (
        server_error.get("request_id")
        or body.get("request_id")
        or response.headers.get("X-Request-ID")
        or response.headers.get("X-Correlation-ID")
        or request_id
    )
    retry_after = _retry_after_seconds(
        server_error.get("retry_after_seconds")
        or body.get("retry_after_seconds")
        or response.headers.get("Retry-After")
    )
    transient_status = response.status_code in {408, 425, 429} or response.status_code >= 500
    outcome_unknown = method != "GET" and response.status_code >= 500
    if isinstance(server_error.get("outcome_unknown"), bool):
        outcome_unknown = server_error["outcome_unknown"]
    elif not server_error and isinstance(body.get("outcome_unknown"), bool):
        outcome_unknown = body["outcome_unknown"]
    retryable = method == "GET" and transient_status
    if isinstance(server_error.get("retryable"), bool):
        retryable = server_error["retryable"]
    elif not server_error and isinstance(body.get("retryable"), bool):
        retryable = body["retryable"]
    if response.status_code == 410:
        # Gone is terminal even when a stale upstream supplies retry hints.
        retry_after = None
        retryable = outcome_unknown = False
    elif outcome_unknown:
        retryable = False

    details: dict[str, Any] = {"method": method, "path": path}
    server_details = server_error.get("details")
    if isinstance(server_details, dict):
        details["server"] = _safe_detail(server_details)
    elif response.text:
        details["response_body"] = _safe_response_text(response.text)
    delivery_id = body.get("delivery_id") or server_error.get("delivery_id")
    if delivery_id:
        details["delivery_id"] = delivery_id
        message += f"; delivery_id={delivery_id}"
    return ApiToolError(
        code=code,
        message=message,
        status=response.status_code,
        retryable=retryable,
        request_id=str(response_request_id),
        retry_after_seconds=retry_after,
        outcome_unknown=outcome_unknown,
        details=details,
        result=body.get("result") or (body if delivery_id or "readiness" in body else None),
    )


def _transport_error(
    method: str,
    path: str,
    exc: "httpx.RequestError",
    request_id: str,
) -> ApiToolError:
    httpx = _httpx()
    connect_failure = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
    no_request_sent = connect_failure or isinstance(exc, httpx.PoolTimeout)
    timeout = isinstance(exc, httpx.TimeoutException)
    return ApiToolError(
        code="connect_error" if connect_failure else ("transport_timeout" if timeout else "transport_error"),
        message=err_text(exc),
        retryable=method == "GET" or no_request_sent,
        request_id=request_id,
        outcome_unknown=method != "GET" and not no_request_sent,
        details={
            "method": method,
            "path": path,
            "exception_type": type(exc).__name__,
            "request_not_sent": no_request_sent,
        },
    )


RESTART_RETRY_BUDGET_ENV = "ORCHESTRA_MCP_RESTART_RETRY_BUDGET_S"
DEFAULT_RESTART_RETRY_BUDGET_S = 60.0
MAX_RESTART_RETRY_BUDGET_S = 120.0
_PYTEST_DEFAULT_RESTART_RETRY_BUDGET_S = 1.5
_RETRY_BASE_DELAY_S = 0.5
_RETRY_MAX_DELAY_S = 4.0
_ATTEMPT_CONNECT_TIMEOUT_S = 5.0
_GUARD_LOOKUP_TIMEOUT_S = 0.5
CLIENT_DEADLINE_HEADER = "X-Orchestra-Client-Deadline"

_VERIFICATION_PATH = "/api/task-verifications"
_TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})
_CLASS2_SEND_RE = re.compile(r"^/api/sessions/[^/]+/send$")
_CLASS2_INITIAL_DELIVERY_RE = re.compile(
    r"^/api/sessions/[^/]+/(?:initial-deliveries|spawn-resume)$"
)


def _parse_restart_retry_budget(raw: str | None) -> float:
    if raw is None or not str(raw).strip():
        return DEFAULT_RESTART_RETRY_BUDGET_S
    try:
        parsed = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_RESTART_RETRY_BUDGET_S
    if not math.isfinite(parsed):
        return DEFAULT_RESTART_RETRY_BUDGET_S
    return max(0.0, min(MAX_RESTART_RETRY_BUDGET_S, parsed))


def _restart_retry_budget_seconds() -> float:
    if RESTART_RETRY_BUDGET_ENV in os.environ:
        return _parse_restart_retry_budget(os.environ.get(RESTART_RETRY_BUDGET_ENV))
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return _PYTEST_DEFAULT_RESTART_RETRY_BUDGET_S
    return DEFAULT_RESTART_RETRY_BUDGET_S


def _nonempty_key(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_keyed_mutation(
    method: str,
    path: str,
    payload: Any,
    idempotency_key: str,
) -> bool:
    """Class 2 allowlist: strictly keyed mutations safe to replay with identical key & payload."""
    if method != "POST":
        return False
    clean_path = path.split("?", 1)[0]
    body = payload if isinstance(payload, dict) else {}
    if _CLASS2_SEND_RE.match(clean_path):
        return _nonempty_key(body.get("delivery_id"))
    if _CLASS2_INITIAL_DELIVERY_RE.match(clean_path):
        return _nonempty_key(body.get("delivery_id"))
    if clean_path == "/api/sessions":
        return _nonempty_key(body.get("initial_delivery_id"))
    if clean_path == "/api/tm/tasks":
        return _nonempty_key(idempotency_key) or _nonempty_key(body.get("request_key"))
    if re.fullmatch(r"/api/tm/tasks/(?:V-)?[0-9]+/complete", clean_path):
        return _nonempty_key(body.get("request_key")) and body["request_key"] == idempotency_key
    if clean_path == "/api/merge-operations":
        return _nonempty_key(body.get("operation_id")) and _nonempty_key(body.get("expected_head"))
    if clean_path == "/api/bg/jobs":
        return _nonempty_key(idempotency_key) or _nonempty_key(body.get("request_key"))
    if clean_path == "/api/report_bug":
        return _nonempty_key(idempotency_key) or _nonempty_key(body.get("request_key"))
    return False


def _error_code_and_flags(payload: Any) -> tuple[str, Any, Any]:
    if not isinstance(payload, dict):
        return "", None, None
    raw_error = payload.get("error")
    if isinstance(raw_error, dict):
        code = str(raw_error.get("code") or payload.get("code") or "")
        outcome_unknown = (
            raw_error.get("outcome_unknown")
            if "outcome_unknown" in raw_error
            else payload.get("outcome_unknown")
        )
        retryable = (
            raw_error.get("retryable")
            if "retryable" in raw_error
            else payload.get("retryable")
        )
        return code, outcome_unknown, retryable
    return (
        str(payload.get("code") or ""),
        payload.get("outcome_unknown"),
        payload.get("retryable"),
    )


def _is_restart_pending_503(status_code: int, payload: Any) -> bool:
    if status_code != 503:
        return False
    code, outcome_unknown, _retryable = _error_code_and_flags(payload)
    return code == "restart_pending" and outcome_unknown is False


def _is_client_deadline_expired_504(status_code: int, payload: Any) -> bool:
    if status_code != 504:
        return False
    code, _outcome_unknown, retryable = _error_code_and_flags(payload)
    return code == "client_deadline_expired" and retryable is False


def _keyed_post_send_retry_errors():
    httpx = _httpx()
    return httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError, httpx.CloseError


def _should_retry_transport_error(
    method: str,
    exc: "httpx.RequestError",
    *,
    is_keyed: bool,
) -> bool:
    # Class 1: proven pre-send transport error (safe for every method).
    httpx = _httpx()
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    # Class 1: pure GET reads may retry transient transport failures.
    if method == "GET":
        return True
    # Class 2: keyed mutations may retry post-send disconnect/protocol resets
    # with the identical key and payload (never blind ReadTimeout).
    if is_keyed and isinstance(exc, _keyed_post_send_retry_errors()):
        return True
    # Class 3: unkeyed / multi-effect mutations never auto-retry after bytes leave.
    return False


def _should_retry_http_response(
    method: str,
    status_code: int,
    payload: Any,
    *,
    is_keyed: bool,
) -> bool:
    # Never retry 4xx policy, auth, validation, conflict, or rate-limit errors.
    if status_code < 500:
        return False
    # Class 1: authenticated middleware pre-handler 503 restart_pending (outcome_unknown=False).
    if _is_restart_pending_503(status_code, payload):
        return True
    # Never auto-retry an explicit non-retryable 504 client_deadline_expired.
    if _is_client_deadline_expired_504(status_code, payload):
        return False
    if status_code not in _TRANSIENT_HTTP_STATUSES:
        return False
    # Class 1 (pure GET) and Class 2 (keyed mutation) may retry transient 502/503/504.
    if method == "GET" or is_keyed:
        return True
    # Class 3: unkeyed / multi-effect mutations never auto-retry generic 5xx.
    return False


def _build_attempt_timeout(
    base_timeout: "int | float | httpx.Timeout",
    *,
    attempt: int,
    remaining_budget_s: float | None,
) -> "httpx.Timeout":
    httpx = _httpx()
    if isinstance(base_timeout, httpx.Timeout):
        connect = base_timeout.connect
        read = base_timeout.read
        write = base_timeout.write
        pool = base_timeout.pool
    else:
        raw = float(base_timeout)
        connect = min(raw, _ATTEMPT_CONNECT_TIMEOUT_S)
        read = raw
        write = raw
        pool = min(raw, _ATTEMPT_CONNECT_TIMEOUT_S)
    if attempt > 0 and remaining_budget_s is not None and remaining_budget_s > 0:
        cap = max(0.1, remaining_budget_s)
        if connect is not None:
            connect = min(connect, cap)
        if pool is not None:
            pool = min(pool, cap)
    return httpx.Timeout(connect=connect, read=read, write=write, pool=pool)


def _retry_backoff_delay_s(attempt_index: int, remaining_s: float) -> float:
    base = min(_RETRY_BASE_DELAY_S * (2 ** attempt_index), _RETRY_MAX_DELAY_S)
    jittered = random.uniform(base * 0.5, base)
    return max(0.0, min(jittered, _RETRY_MAX_DELAY_S, remaining_s))


async def _api(method: str, path: str, *, retry_on_restart: bool = True, **kwargs) -> dict | list | None:
    httpx = _httpx()
    # New client per call: avoids shared state across tool invocations in the same MCP session
    method = method.upper()
    request_id = str(kwargs.pop("request_id", "") or uuid.uuid4().hex)
    idempotency_key = str(kwargs.pop("idempotency_key", "") or "")
    client_deadline = kwargs.pop("client_deadline", None)
    if method not in {"GET", "POST", "PUT", "DELETE"}:
        raise ApiToolError(
            code="unsupported_method",
            message=f"Unsupported HTTP method: {method}",
            request_id=request_id,
            details={"method": method, "path": path},
        )
    t = kwargs.pop("timeout", 60 if method == "POST" and path == _VERIFICATION_PATH else 30)
    json_payload = kwargs.get("json")
    params_payload = kwargs.get("params")
    is_keyed = _is_keyed_mutation(method, path, json_payload, idempotency_key)
    effective_idem_key = idempotency_key
    if (
        not effective_idem_key
        and method == "POST"
        and path.split("?", 1)[0] in {"/api/tm/tasks", "/api/bg/jobs", "/api/report_bug"}
        and isinstance(json_payload, dict)
        and _nonempty_key(json_payload.get("request_key"))
    ):
        effective_idem_key = str(json_payload["request_key"]).strip()

    retry_budget_s = _restart_retry_budget_seconds() if retry_on_restart else 0.0
    started = time.monotonic()
    retry_deadline = started + retry_budget_s
    attempt = 0

    while True:
        remaining_before = retry_deadline - time.monotonic()
        attempt_timeout = _build_attempt_timeout(
            t,
            attempt=attempt,
            remaining_budget_s=remaining_before if attempt > 0 else None,
        )
        if client_deadline is not None:
            deadline_epoch = float(client_deadline)
        else:
            read_s = attempt_timeout.read
            if read_s is None or not math.isfinite(read_s) or read_s <= 0:
                connect_s = attempt_timeout.connect
                read_s = (
                    connect_s
                    if connect_s is not None and math.isfinite(connect_s) and connect_s > 0
                    else 30.0
                )
            deadline_epoch = time.time() + read_s
        attempt_headers = _auth_headers()
        attempt_headers["X-Request-ID"] = request_id
        if effective_idem_key:
            attempt_headers["Idempotency-Key"] = effective_idem_key
        attempt_headers[CLIENT_DEADLINE_HEADER] = f"{deadline_epoch:.3f}"

        try:
            # Local loopback callback to Orchestra (`127.0.0.1:8888`) carrying INTERNAL_TOKEN
            # must NEVER traverse an inherited HTTP/HTTPS proxy (`trust_env=False`).
            async with httpx.AsyncClient(
                base_url=ORCHESTRA_URL,
                timeout=attempt_timeout,
                headers=attempt_headers,
                trust_env=False,
                **_transport_options(path),
            ) as client:
                if method == "GET":
                    response = await client.get(path, params=params_payload)
                elif method == "POST":
                    response = await client.post(path, json=json_payload)
                elif method == "PUT":
                    response = await client.put(path, json=json_payload, params=params_payload)
                else:
                    response = await client.delete(path, params=params_payload)
        except httpx.RequestError as exc:
            if _should_retry_transport_error(method, exc, is_keyed=is_keyed):
                remaining = retry_deadline - time.monotonic()
                if remaining > 0:
                    delay = _retry_backoff_delay_s(attempt, remaining)
                    logger.warning(
                        "MCP API %s %s transient %s; retrying in %.2fs (attempt=%d, remaining=%.1fs)",
                        method, path, type(exc).__name__, delay, attempt + 1, remaining,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
            error = _transport_error(method, path, exc, request_id)
            error.details.update({
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "timeout_seconds": attempt_timeout.as_dict(),
            })
            if attempt > 0:
                error.details["attempts"] = attempt + 1
            raise error from exc

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            if response.status_code >= 400:
                if _should_retry_http_response(method, response.status_code, None, is_keyed=is_keyed):
                    remaining = retry_deadline - time.monotonic()
                    if remaining > 0:
                        delay = _retry_backoff_delay_s(attempt, remaining)
                        logger.warning(
                            "MCP API %s %s HTTP %d (non-JSON); retrying in %.2fs (attempt=%d, remaining=%.1fs)",
                            method, path, response.status_code, delay, attempt + 1, remaining,
                        )
                        await asyncio.sleep(delay)
                        attempt += 1
                        continue
                error = _response_error(method, path, response, None, request_id)
                if attempt > 0:
                    error.details["attempts"] = attempt + 1
                raise error from exc
            raise ApiToolError(
                code="invalid_response",
                message=f"Invalid JSON response (status={response.status_code})",
                status=response.status_code,
                retryable=False,
                request_id=(response.headers.get("X-Request-ID") or request_id),
                outcome_unknown=method != "GET",
                details={
                    "method": method,
                    "path": path,
                    "response_body": _safe_response_text(response.text),
                    "exception_type": type(exc).__name__,
                },
            ) from exc

        if response.status_code >= 400:
            if _should_retry_http_response(method, response.status_code, payload, is_keyed=is_keyed):
                remaining = retry_deadline - time.monotonic()
                if remaining > 0:
                    delay = _retry_backoff_delay_s(attempt, remaining)
                    logger.warning(
                        "MCP API %s %s HTTP %d; retrying in %.2fs (attempt=%d, remaining=%.1fs)",
                        method, path, response.status_code, delay, attempt + 1, remaining,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
            error = _response_error(
                method, path, response, payload, request_id,
                outcome=json_payload.get("outcome", "") if isinstance(json_payload, dict) else "",
            )
            if attempt > 0:
                error.details["attempts"] = attempt + 1
            raise error
        # Delivery receipts carry their durable state/error even after acceptance.
        # Treating that error as an HTTP failure discards the id and quota ETA.
        accepted_delivery = (
            isinstance(payload, dict)
            and payload.get("ok") is True
            and bool(payload.get("delivery_id"))
            and bool(payload.get("delivery_state"))
        )
        if isinstance(payload, dict) and payload.get("error") is not None and not accepted_delivery:
            raise _response_error(method, path, response, payload, request_id)
        return payload


def _spawn_delivery_error(
    name: str,
    mapping: dict[str, str],
    cause: ApiToolError,
    *,
    task: str,
    delivery_id: str,
) -> ApiToolError:
    if cause.code == "IDEMPOTENCY_CONFLICT" or cause.status == 409:
        next_action = {
            "code": "RESOLVE_IDEMPOTENCY_CONFLICT",
            "delivery_id": delivery_id,
            "message": (
                "This delivery_id belongs to another payload. Repeat only the original "
                "spawn_worker call with the same task and delivery_id; do not reuse this "
                "id for changed input."
            ),
        }
        delivery = "failed"
    elif cause.outcome_unknown:
        delivery = "unknown"
        next_action = {
            "code": "REPEAT_SPAWN_SAME_ID",
            "delivery_id": delivery_id,
            "message": (
                "Repeat the same spawn_worker call with the same name, task and "
                f"delivery_id={delivery_id}; it returns the existing worker and "
                "initial-task receipt without creating a duplicate."
            ),
        }
    elif (
        cause.code == "DELIVERY_ACCEPT_REJECTED" and cause.status == 503
    ) or cause.details.get("request_not_sent") is True or cause.code == "connect_error":
        delivery = "failed"
        next_action = {
            "code": "RETRY_SAME_DELIVERY",
            "tool": "retry_initial_delivery",
            "arguments": {"name": name, "task": task, "delivery_id": delivery_id},
            "message": "Retry only this delivery id; do not create a new logical task.",
        }
    else:
        delivery = "failed"
        next_action = {
            "code": "RESOLVE_DELIVERY_REJECTION",
            "message": "Resolve this typed delivery rejection; do not resend automatically.",
        }
    result = {
        "worker_name": name,
        "created": True,
        "delivery": delivery,
        "delivery_id": delivery_id,
        **mapping,
        "next_action": next_action,
    }
    details = dict(cause.details)
    details.update({
        "phase": "initial_task_delivery",
        "delivery_id": delivery_id,
        "next_action": next_action,
    })
    return ApiToolError(
        code=cause.code,
        message=(
            f"Worker '{name}' was created, but initial task delivery {delivery}: "
            f"{cause.message}; delivery_id={delivery_id}"
        ),
        status=cause.status,
        retryable=False,
        request_id=cause.request_id,
        retry_after_seconds=cause.retry_after_seconds,
        outcome_unknown=cause.outcome_unknown,
        details=details,
        result=result,
    )


def _delivery_payload(
    name: str,
    task: str,
    delivery_id: str,
    scope: str,
) -> dict[str, str]:
    return {
        "delivery_id": delivery_id,
        "message": task,
        "scope": scope,
        "sender": WORKER_NAME,
    }


def _delivery_status_path(delivery_id: str) -> str:
    return f"/api/initial-deliveries/{delivery_id}"


def _message_delivery_status_path(delivery_id: str) -> str:
    return f"/api/message-deliveries/{delivery_id}"


def _file_delivery_status_path(event_id: str) -> str:
    return f"/api/tg/file-deliveries/{event_id}"


def _hub_hint(model: str | None) -> str:
    from app.models import hub_alternative_hint

    try:
        return hub_alternative_hint(model)
    except Exception:
        return ""


def _delivery_receipt_text(
    name: str,
    model: str,
    mapping: dict[str, str],
    delivery: dict[str, Any],
) -> str:
    delivery_id = str(delivery.get("delivery_id") or "?")
    state = str(delivery.get("delivery_state") or delivery.get("state") or "UNKNOWN")
    # Сверка после сбоя транспорта возвращает запись в ЛЮБОМ состоянии, включая
    # терминальный отказ до отправки. «Task accepted» на нём — молчаливая потеря:
    # воркер создан и стоит без задания, а спавнящий читает приёмку и уходит.
    action = delivery.get("next_action") if isinstance(delivery.get("next_action"), dict) else {}
    if state == "FAILED_BEFORE_SUBMIT" and action.get("retryable") is False:
        headline = f"Task was NOT delivered. {action.get('code')}: {action.get('message')}"
    elif state == "FAILED_BEFORE_SUBMIT":
        error = delivery.get("error") or {}
        headline = (
            "Task was NOT delivered — the worker has no task yet. Resend the SAME task "
            f"text with retry_initial_delivery(name='{name}', delivery_id='{delivery_id}')."
            f" {error.get('code', 'DELIVERY_NOT_SUBMITTED')}: {error.get('message', '')}"
        )
    elif state == "WAITING_QUOTA":
        error = delivery.get("error") if isinstance(delivery.get("error"), dict) else {}
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        reason = str(details.get("reason") or "quota gate is closed")
        headline = (
            "Task delivery is deferred by the quota gate (WAITING_QUOTA); it will go out "
            f"automatically when the gate opens. Reason: {reason}. "
            f"{_safe_response_text(str(action.get('message') or ''))} "
            f"{_hub_hint(model)}".rstrip()
        )
    elif state in {"QUEUED", "PREPARING"}:
        headline = "Task accepted; delivery is proceeding now and the quota gate is not holding it."
    elif state == "SUBMITTED":
        headline = "Task was submitted; the quota gate did not hold it."
    elif state == "CANCELLED":
        headline = (
            "The initial task was cancelled before provider submission; this worker has no task. "
            "Use send_message to assign it work or kill_worker to archive the worker."
        )
    elif state in {"DELIVERY_UNKNOWN", "UNKNOWN"}:
        # Та же сверка может вернуть запись, чей исход у провайдера неизвестен, — или
        # ответ вовсе без состояния (`_normalize_delivery_receipt` подставляет UNKNOWN).
        # «Task accepted» здесь читается как доставка, которую никто не подтверждал.
        headline = (
            "Task delivery outcome is UNKNOWN — repeat the same spawn_worker call "
            f"with delivery_id={delivery_id}; the call resumes this worker and "
            "returns the same initial-task receipt without a duplicate."
        )
    else:
        headline = "Task accepted."
    out = (
        f"Worker '{name}' spawned. Model: {model}. {headline} "
        f"delivery_id={delivery_id}; state={state}."
    )
    out += (
        f"\nWorktree: {mapping['worktree_path']}"
        f"\nRepository: {mapping['repo_path']}"
        f"\nGit common dir: {mapping['git_common_dir']}"
        f"\nBranch: {mapping['branch']}"
    )
    return out


def _is_delivery_receipt(value: Any, delivery_id: str) -> bool:
    return (
        isinstance(value, dict)
        and value.get("delivery_id") == delivery_id
        and bool(value.get("delivery_state") or value.get("state"))
    )


def _normalize_delivery_receipt(
    value: Any,
    delivery_id: str,
    *,
    require_state: bool = True,
) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("ok") is not True:
        return None
    response_delivery_id = value.get("delivery_id")
    if response_delivery_id is not None and response_delivery_id != delivery_id:
        return None
    delivery_state = value.get("delivery_state") or value.get("state")
    if require_state and not delivery_state:
        return None
    return {
        **value,
        "delivery_id": response_delivery_id or delivery_id,
        "delivery_state": delivery_state or "UNKNOWN",
    }


async def _reconcile_initial_delivery(
    cause: ApiToolError,
    delivery_id: str,
    scope: str,
    *,
    allow_legacy_status: bool = False,
) -> tuple[dict[str, Any] | None, ApiToolError]:
    is_conflict = cause.code == "IDEMPOTENCY_CONFLICT" or cause.status == 409
    should_reconcile = (
        not is_conflict and cause.outcome_unknown
        or (cause.status is not None and cause.status >= 500
            and not is_conflict
            and not (cause.code == "DELIVERY_ACCEPT_REJECTED"
                     and cause.status == 503
                     and not cause.outcome_unknown))
    )
    if not should_reconcile:
        return None, cause
    try:
        status = await _api(
            "GET", _delivery_status_path(delivery_id), params={"scope": scope},
        )
    except ApiToolError as status_error:
        reconciliation: Any = status_error.envelope()
    else:
        if _is_delivery_receipt(status, delivery_id):
            return status, cause
        if allow_legacy_status:
            status_receipt = _normalize_delivery_receipt(
                status, delivery_id, require_state=False,
            )
            if status_receipt is not None:
                return status_receipt, cause
        reconciliation = {"status": "missing", "response": status}
    details = dict(cause.details)
    details["delivery_id"] = delivery_id
    details["reconciliation"] = reconciliation
    return None, ApiToolError(
        code=cause.code,
        message=cause.message,
        status=cause.status,
        retryable=False,
        request_id=cause.request_id,
        retry_after_seconds=cause.retry_after_seconds,
        outcome_unknown=True,
        details=details,
    )


async def _post_initial_delivery(
    name: str,
    task: str,
    delivery_id: str,
    scope: str = SCOPE,
) -> dict[str, Any]:
    payload = _delivery_payload(name, task, delivery_id, scope)
    try:
        result = await _api(
            "POST", f"/api/sessions/{name}/initial-deliveries", json=payload,
        )
    except ApiToolError as cause:
        status, cause = await _reconcile_initial_delivery(cause, delivery_id, scope)
        if status is not None:
            return status
        raise cause
    if isinstance(result, dict) and result.get("error") is not None:
        raw_error = result["error"]
        if isinstance(raw_error, dict):
            cause = ApiToolError(
                code=str(raw_error.get("code") or "domain_error"),
                message=str(raw_error.get("message") or raw_error.get("detail") or "delivery rejected"),
                status=raw_error.get("status") if isinstance(raw_error.get("status"), int) else 200,
                retryable=bool(raw_error.get("retryable", False)),
                request_id=raw_error.get("request_id"),
                outcome_unknown=bool(raw_error.get("outcome_unknown", False)),
                details=raw_error.get("details") if isinstance(raw_error.get("details"), dict) else {},
            )
        else:
            cause = ApiToolError(
                code="domain_error",
                message=str(raw_error),
                status=200,
                retryable=False,
                outcome_unknown=False,
                details={"response": result},
            )
        status, cause = await _reconcile_initial_delivery(cause, delivery_id, scope)
        if status is not None:
            return status
        raise cause
    normalized = _normalize_delivery_receipt(result, delivery_id)
    if normalized is None:
        cause = ApiToolError(
            code="invalid_response",
            message="Initial delivery API returned an invalid acceptance receipt",
            status=200,
            outcome_unknown=True,
            details={"phase": "initial_task_delivery", "response": result},
        )
        status, cause = await _reconcile_initial_delivery(
            cause, delivery_id, scope, allow_legacy_status=True,
        )
        if status is not None:
            return status
        raise cause
    return normalized


def _quota_refusal_from_readiness(model: str, readiness: object) -> ApiToolError | None:
    """Отказать только состоявшемуся блоку.

    Неизвестная и неразбираемая квота ПРОПУСКАЕТ — тем же сквозным решением, что и
    `app/quota_gate.require_worker_admission`: иначе разные точки одного правила
    расходятся, и ревью упирается в 429 там, где спавн прошёл (#227).
    """
    if not isinstance(readiness, dict) or readiness.get("state") != "blocked":
        return None
    label = str(readiness.get("provider_label") or readiness.get("provider") or "provider")
    utilization = readiness.get("utilization")
    if isinstance(utilization, bool) or not isinstance(utilization, (int, float)):
        return None
    from app.quota_gate import WORKER_ADMISSION_RULE

    return ApiToolError(
        code="weekly_quota_blocked",
        message=(
            f"Rule '{WORKER_ADMISSION_RULE}': New Codex worker turn blocked: "
            f"{label} quota is {utilization:g}% — "
            f"{readiness.get('reason') or 'above the admission line'}. "
            "Stop/model change remain available."
        ),
        retryable=False,
        details={"model": model, **readiness, "rule": WORKER_ADMISSION_RULE},
    )


async def _quota_refusal(model: str) -> ApiToolError | None:
    """Consume the central worker admission decision; unknown fails open."""
    try:
        readiness = await _api("GET", "/api/usage/readiness", params={"model": model})
    except Exception as error:
        logger.warning(
            "quota readiness unavailable for %s; allowing: %s: %s",
            model, type(error).__name__, err_text(error),
        )
        return None
    return _quota_refusal_from_readiness(model, readiness)


async def _resume_cut_off_spawn(
    name: str, task: str, scope: str, delivery_id: str, cause: ApiToolError,
    *, template: str = "",
) -> dict[str, Any]:
    """Create call was cut off (V-695): the server may still have made the worker.

    Timeout/transport loss or "already exists" → ask the server whether this very spawn
    (same delivery_id and task) owns the worker; if so, continue to the idempotent delivery.
    """
    cut_off = cause.outcome_unknown and cause.status is None
    taken = cause.status == 409 and "already exists" in cause.message
    if not (cut_off or taken):
        raise cause
    payload: dict[str, Any] = {"scope": scope, "delivery_id": delivery_id, "task": task}
    if template:
        payload["template"] = template
    try:
        return await _api(
            "POST", f"/api/sessions/{name}/spawn-resume",
            json=payload,
        )
    except ApiToolError as verdict:
        if verdict.status == 410:
            raise verdict from cause
        if verdict.code == "SPAWN_DELIVERY_ID_MISMATCH" and cause.code == "WORKER_NAME_IN_USE":
            raise cause from verdict
        if verdict.status == 404 and cut_off:
            cause.details["next_action"] = {
                "code": "RETRY_SPAWN_SAME_DELIVERY_ID",
                "message": (
                    "Creation outcome unknown. Repeat spawn_worker with the same name, task "
                    f"and delivery_id={delivery_id}: it resumes the worker if it was created "
                    "and never delivers the task twice."
                ),
                "delivery_id": delivery_id,
            }
            cause.details["delivery_id"] = delivery_id
            cause.message = (
                f"{cause.message}; delivery_id={delivery_id}. "
                f"{cause.details['next_action']['message']}"
            )
            cause.result = {
                "worker_name": name,
                "created": "unknown",
                "delivery_id": delivery_id,
                "next_action": cause.details["next_action"],
            }
            raise cause from verdict
        next_action = {
            "code": "REPEAT_SPAWN_SAME_ID",
            "delivery_id": delivery_id,
            "message": (
                "The worker creation outcome could not be reconciled. Repeat the "
                "same spawn_worker call with the same name, task and "
                f"delivery_id={delivery_id}; "
                "it resumes an existing worker rather than creating a duplicate."
            ),
        }
        verdict.details = {
            **verdict.details,
            "delivery_id": delivery_id,
            "next_action": next_action,
        }
        verdict.result = {
            "worker_name": name,
            "created": "unknown",
            "delivery_id": delivery_id,
            "next_action": next_action,
        }
        verdict.message = f"{verdict.message}; {next_action['message']}"
        raise verdict from cause


def _owned_dirs_array(value: list[str] | str | None) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ApiToolError(
            code="invalid_argument",
            message='owned_dirs must be an array of strings, e.g. ["app", "tests"]',
            details={"field": "owned_dirs"},
        )
    return value


def _preflight_high_effort(model: str, role: str) -> None:
    from app.models import resolve_model
    from app.pipeline import DEFAULT_PIPELINE, get_role, require_high_default

    try:
        canonical = resolve_model(model)
    except ValueError:
        # Sanitized stdio may lack a server-only model registration.
        return
    try:
        spec = get_role(DEFAULT_PIPELINE, role or "worker")
    except FileNotFoundError:
        # Only the server can resolve an unavailable manifest or inherited role.
        return
    if spec is not None:
        require_high_default(spec, canonical)


@mcp.tool()
async def spawn_worker(name: str, task: str, repo_path: str,
                       model: str,
                       description: str = "",
                       system_prompt: str = "",
                       task_id: str = "",
                       base_branch: str = "",
                       role: str = "worker",
                       mcp_servers: str = "",
                       owned_dirs: list[str] | str | None = None,
                       tg_topic: bool = False,
                       delivery_id: str = "",
                       disabled_tools: list[str] | None = None,
                       model_reason: str = "",
                       auto_task_title: str = "",
                       auto_task_priority: int = 2,
                       auto_task_acceptance_command: str = "",
                       effort: Literal["high", "max", "xhigh", "persistent"] | None = None,
                       persistent_deadline_seconds: int | None = None,
                       accept_criterion: str = "", accept_command: str = "",
                       accept_env: str = "",
                       template: SkipJsonSchema[str] = "") -> str:
    """Spawn an isolated git worktree worker. Follow model-routing, with no paid fallback.
    Bind an existing task_id OR create auto_task_title (priority 0-3, orchestrator-only
    auto_task_acceptance_command). Pass owned_dirs as an advisory array, disabled_tools
    as exact names and mcp_servers as JSON-encoded text containing a JSON object.
    Empty base_branch uses pipeline policy.
    Retry ambiguous calls with the same delivery_id and inputs. Quota gates precede allocation.
    Omit effort to follow the pipeline default (or pass "high" only when the model's pipeline default is high).
    Hub Opus (hubopus, hubopus5.6) and Hub Sonnet (hubsonnet) require a designated studio
    project and Direct Relay, and respect deny_hub. Hub Opus 5.6 accepts explicit xhigh or max.
    Choose xhigh for hubneon, max for hubastra, or persistent for hubastra workers only with acceptance_command,
    active Pro weekly usage <70%, one globally, persistent_deadline_seconds 600..21600 (default 7200).
    """
    if not model:
        raise ApiToolError(
            code="invalid_argument",
            message="model is required; choose it by the <model-routing> block in your prompt",
            details={"field": "model"},
        )
    if (task_id or "").strip() and (auto_task_title or "").strip():
        raise ApiToolError(
            code="invalid_argument",
            message="task_id and auto_task_title are mutually exclusive",
            status=400,
            details={"fields": ["task_id", "auto_task_title"]},
        )
    from app.models import preflight_mcp_worker_model, HUB_SOL_ONLY_RULE

    scope = SCOPE or repo_path
    try:
        model_reason = preflight_mcp_worker_model(model, model_reason, scope=scope, repo_path=repo_path)
    except ValueError as exc:
        raise ApiToolError(code=HUB_SOL_ONLY_RULE, message=str(exc),
                           details={"field": "model"}) from exc
    body = {
        "name": name, "scope": scope, "cwd": repo_path,
        "model": model, "system_prompt": system_prompt,
        "use_worktree": True, "repo_path": repo_path, "base_branch": base_branch,
        "role": role,
        "parent_name": WORKER_NAME,
        "planned_initial_turn": True,
        "initial_task_title": task,
        "disabled_tools": parse_disabled_tools(disabled_tools),
    }
    if effort is not None:
        from app.models import validate_effort_override
        try:
            if effort == "high":
                if persistent_deadline_seconds is not None:
                    raise ValueError("persistent_deadline_seconds requires persistent effort")
                _preflight_high_effort(model, role)
            elif effort != "persistent":
                validate_effort_override(model, effort)
        except ValueError as exc:
            raise ApiToolError(code="invalid_argument", message=str(exc), details={"field": "effort"}) from exc
        body["effort"] = effort
    if persistent_deadline_seconds is not None:
        body["persistent_deadline_seconds"] = persistent_deadline_seconds
    if model_reason:
        body["model_reason"] = model_reason
    if mcp_servers:
        import json
        try:
            parsed = json.loads(mcp_servers)
            if isinstance(parsed, dict):
                body["mcp_servers"] = parsed
            else:
                raise ApiToolError(
                    code="invalid_argument",
                    message="mcp_servers must be a JSON object",
                    details={"field": "mcp_servers", "hint": _SERVERS_HINT},
                )
        except json.JSONDecodeError as e:
            raise ApiToolError(
                code="invalid_argument",
                message=f"mcp_servers is not valid JSON: {e}",
                details={"field": "mcp_servers", "hint": _SERVERS_HINT},
            ) from e
    if owned_dirs is not None:
        body["owned_dirs"] = _owned_dirs_array(owned_dirs)
    if task_id:
        body["task_id"] = task_id
    auto_title = (auto_task_title or "").strip()
    if auto_title:
        body["auto_task_title"] = auto_title
        body["auto_task_priority"] = auto_task_priority
    elif auto_task_priority != 2 and not task_id:
        body["auto_task_priority"] = auto_task_priority
    goal = _goal_fields(accept_criterion, accept_command, accept_env, auto_task_acceptance_command)
    if goal and task_id:
        raise ApiToolError(code="invalid_argument", message="use task_update for an existing goal")
    body.update(goal)
    if not task_id:
        auto_cmd = _acceptance_command_from_caller(auto_task_acceptance_command)
        if auto_cmd:
            body["auto_task_acceptance_command"] = auto_cmd
    if description:
        body["description"] = description
    if tg_topic:
        body["tg_topic"] = True
    template_ref = template.strip() if isinstance(template, str) else ""
    if template_ref:
        body["template"] = template_ref
    delivery_id = delivery_id.strip() if isinstance(delivery_id, str) else ""
    if not delivery_id:
        delivery_id = str(uuid.uuid4())
    else:
        try:
            delivery_id = str(uuid.UUID(delivery_id))
        except ValueError as error:
            raise ApiToolError(
                code="invalid_argument",
                message="delivery_id must be a UUID",
                details={"field": "delivery_id", "hint": _DELIVERY_HINT},
            ) from error
    body["initial_delivery_id"] = delivery_id
    try:
        result = await _api(
            "POST", "/api/sessions", json=body, timeout=SPAWN_CREATE_TIMEOUT_S,
        )
    except ApiToolError as exc:
        result = await _resume_cut_off_spawn(
            name, task, scope, delivery_id, exc, template=template_ref,
        )
    if isinstance(result, dict) and result.get("error"):
        raise ApiToolError(code="domain_error", message=f"Spawn failed: {result['error']}")
    required = ("worktree_path", "branch", "repo_path", "git_common_dir")
    missing = [
        field for field in required
        if (
            not isinstance(result, dict)
            or not isinstance(result.get(field), str)
            or not result[field].strip()
        )
    ]
    if missing:
        next_action = {
            "code": "INSPECT_BEFORE_RETRY",
            "message": "Inspect list_agents before retrying; creation outcome is unknown.",
        }
        raise ApiToolError(
            code="invalid_response",
            message=(
                "Malformed API response after session creation "
                f"(missing: {', '.join(missing)}); worker may have been created"
            ),
            status=200,
            outcome_unknown=True,
            details={"phase": "create", "missing": missing, "next_action": next_action},
            result={"worker_name": name, "created": "unknown", "next_action": next_action},
        )
    mapping_data = {field: result[field] for field in required}
    mapping = (
        f"Worktree: {mapping_data['worktree_path']}"
        f"\nRepository: {mapping_data['repo_path']}"
        f"\nGit common dir: {mapping_data['git_common_dir']}"
        f"\nBranch: {mapping_data['branch']}"
    )
    # Предупреждение уходит и САМОМУ воркеру, а не только вызывающему: сегодня в
    # чужой репозиторий закоммитил именно ребёнок, который своего расхождения не знал.
    worker_task = task
    note_for_worker = _cross_repo_note(scope, mapping_data)
    if note_for_worker:
        worker_task = f"{worker_task}\n\n{note_for_worker}"
    try:
        delivery = await _post_initial_delivery(name, worker_task, delivery_id, scope)
    except ApiToolError as exc:
        # Повтор обязан нести ТОТ ЖЕ текст: без предупреждения воркер чужого репозитория
        # его не увидит, а у уже принятой доставки payload_hash даст 409 на честный повтор.
        raise _spawn_delivery_error(
            name, mapping_data, exc, task=worker_task, delivery_id=delivery_id,
        ) from exc
    out = _delivery_receipt_text(name, model, mapping_data, delivery)
    recommendation = result.get("route_recommendation", {})
    if recommendation.get("recommended_model") not in {None, model, recommendation.get("current_model")}:
        out += (f"\nAdvisory route for future simple subtasks: {recommendation['recommended_model']}. "
                "Selected model is unchanged; admission and quota checks still apply.")
    # Воркер заведён в ДРУГОМ репозитории, чем проект родителя. Это законно для портфеля
    # из нескольких проектов у одного оркестратора, но молчать нельзя: 28.08.2026 три
    # ребёнка отработали research по pitch-ball и закоммитили его в репозиторий
    # comfy-image-pipeline — расхождения не видел никто, ни родитель, ни дети.
    cross_repo = _cross_repo_note(scope, mapping_data)
    if cross_repo:
        out += f"\n{cross_repo}"
    if isinstance(result, dict) and result.get("spawn_warning"):
        out += f"\n⚠️ {result['spawn_warning']}"
    if isinstance(result, dict) and isinstance(result.get("task"), dict):
        out += f"\nTask: #{result['task'].get('ref') or result['task'].get('par_number')} [{result['task'].get('status')}]"
    elif isinstance(result, dict) and result.get("task_id"):
        out += f"\nTask: {result['task_id']}"
    return out


@mcp.tool()
async def retry_initial_delivery(name: str, task: str, delivery_id: str) -> dict[str, Any]:
    """Retry a known-not-sent initial task. Repeat this exact call with the same delivery_id after an ambiguous response."""
    delivery_id = delivery_id.strip() if isinstance(delivery_id, str) else ""
    if not delivery_id:
        raise ApiToolError(
            code="invalid_argument",
            message="delivery_id is required; retry cannot mint a replacement key",
            details={"field": "delivery_id"},
        )
    try:
        return await _post_initial_delivery(name, task, delivery_id, SCOPE)
    except ApiToolError as error:
        if error.outcome_unknown:
            next_action = {
                "code": "RETRY_INITIAL_DELIVERY_SAME_ID",
                "delivery_id": delivery_id,
                "message": (
                    "Repeat the same retry_initial_delivery call with this delivery_id "
                    "and identical inputs; it returns the same receipt without a duplicate."
                ),
            }
            error.details = {**error.details, "delivery_id": delivery_id}
            error.result = {
                "delivery_id": delivery_id,
                "next_action": next_action,
            }
            error.message = f"{error.message}; delivery_id={delivery_id}"
        raise


def _read_message_file(file_path: str) -> tuple[str, int]:
    path = Path(file_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        file_size = path.stat().st_size
    except FileNotFoundError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"attachment file not found: {file_path}",
            details={"field": "file_path"},
        ) from error
    except IsADirectoryError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"attachment path is not a file: {file_path}",
            details={"field": "file_path"},
        ) from error
    except OSError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"could not read attachment file {file_path}: {type(error).__name__}",
            details={"field": "file_path"},
        ) from error
    if not path.is_file():
        raise ApiToolError(
            code="invalid_argument",
            message=f"attachment path is not a file: {file_path}",
            details={"field": "file_path"},
        )
    if file_size > MESSAGE_FILE_MAX_BYTES:
        raise ApiToolError(
            code="invalid_argument",
            message=(
                f"attachment file is too large ({file_size} bytes; maximum is "
                f"{MESSAGE_FILE_MAX_BYTES} bytes); split the file or send a summary"
            ),
            details={"field": "file_path", "max_bytes": MESSAGE_FILE_MAX_BYTES},
        )
    try:
        with path.open("rb") as attachment_file:
            content = attachment_file.read(MESSAGE_FILE_MAX_BYTES + 1)
    except IsADirectoryError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"attachment path is not a file: {file_path}",
            details={"field": "file_path"},
        ) from error
    except OSError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"could not read attachment file {file_path}: {type(error).__name__}",
            details={"field": "file_path"},
        ) from error
    if len(content) > MESSAGE_FILE_MAX_BYTES:
        try:
            file_size = path.stat().st_size
        except OSError:
            file_size = len(content)
        raise ApiToolError(
            code="invalid_argument",
            message=(
                f"attachment file is too large ({file_size} bytes; maximum is "
                f"{MESSAGE_FILE_MAX_BYTES} bytes); split the file or send a summary"
            ),
            details={"field": "file_path", "max_bytes": MESSAGE_FILE_MAX_BYTES},
        )
    try:
        return content.decode("utf-8"), len(content)
    except UnicodeDecodeError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=f"attachment file must be UTF-8 text: {file_path}",
            details={"field": "file_path"},
        ) from error


@mcp.tool()
async def send_message(
    to: str, message: str, delivery_id: str = "", file_path: str = "", kind: str = "",
    interrupt: bool = False,
) -> str:
    """Send a message to an agent and trigger a turn. Terminal delivery failures wake the sender automatically. Omit the optional UUID string delivery_id (e.g. 550e8400-e29b-41d4-a716-446655440000) on ordinary sends. If this call's outcome is ambiguous, repeat the same send_message call with the same delivery_id. A quota-blocked message is held durably and sent in order when the gate opens; cancel_message_delivery withdraws it. Use kind=blocked|out_of_scope|false_premise for blockers. Use kind=urgent|interrupt to steer a running turn. interrupt=True sets kind=urgent when kind is empty."""
    # A message to oneself wakes a new turn that repeats the same call: the reestr
    # stand's GigaChat orchestrator looped 32 times in 4 minutes (V-636).
    if to.strip() == (WORKER_NAME or ROLE):
        raise ApiToolError(
            code="invalid_argument",
            message=(
                "send_message cannot target yourself; do the work in this turn "
                "or answer the user with plain text"
            ),
            details={"field": "to"},
        )
    if file_path:
        attachment, attachment_size = _read_message_file(file_path)
        attachment_header = (
            f"--- attachment: {file_path} ({attachment_size} bytes) ---"
        )
        attachment_message = f"{attachment_header}\n{attachment}"
        message = f"{message}\n\n{attachment_message}" if message else attachment_message
    delivery_id = delivery_id.strip() if isinstance(delivery_id, str) else ""
    if not delivery_id:
        delivery_id = str(uuid.uuid4())
    else:
        try:
            delivery_id = str(uuid.UUID(delivery_id))
        except ValueError as error:
            raise ApiToolError(
                code="invalid_argument",
                message="delivery_id must be a UUID",
                details={"field": "delivery_id", "hint": _DELIVERY_HINT},
            ) from error
    from app import fan_barrier

    kind = kind.strip().casefold() if isinstance(kind, str) else ""
    if interrupt and not kind:
        kind = "urgent"
    if kind and not fan_barrier.is_turn_end_bypass_kind(kind):
        raise ApiToolError(
            code="invalid_argument",
            message="kind must be empty or blocked|out_of_scope|false_premise|urgent|interrupt",
            details={"field": "kind"},
        )
    payload = {
        "message": message,
        "sender": WORKER_NAME or ROLE,
        "scope": SCOPE,
        "delivery_id": delivery_id,
    }
    if kind:
        payload["message_kind"] = kind
    try:
        result = await _api("POST", f"/api/sessions/{to}/send", json=payload)
    except ApiToolError as cause:
        cause.details["delivery_id"] = delivery_id
        if not cause.outcome_unknown:
            raise
        try:
            status = await _api("GET", _message_delivery_status_path(delivery_id))
        except ApiToolError as status_error:
            raise _ambiguous_message_delivery_error(
                cause, delivery_id, status_error=status_error,
            ) from cause
        if not _is_message_delivery_receipt(status, delivery_id):
            raise _ambiguous_message_delivery_error(
                cause, delivery_id, status=status,
            ) from cause
        return _message_delivery_receipt_text(status)
    if isinstance(result, dict) and result.get("error"):
        return f"Send failed: {result['error']}"
    if _is_message_delivery_receipt(result, delivery_id):
        return _message_delivery_receipt_text(
            result, to=to, parent_name=result.get("parent_name", ""),
        )
    parent = result.get("parent_name", "") if isinstance(result, dict) else ""
    if parent and parent != WORKER_NAME:
        return f"Message sent to '{to}'; delivery_id={delivery_id}\n⚠️ This worker belongs to '{parent}'. Consider messaging '{parent}' instead."
    return f"Message sent to '{to}'; delivery_id={delivery_id}"


def _is_message_delivery_receipt(value: Any, delivery_id: str) -> bool:
    return (
        isinstance(value, dict)
        and value.get("ok") is True
        and value.get("delivery_id") == delivery_id
        and bool(value.get("acceptance"))
    )


def _message_delivery_receipt_text(
    receipt: dict[str, Any], *, to: str = "", parent_name: str = "",
) -> str:
    delivery_id = str(receipt["delivery_id"])
    state = str(receipt.get("delivery_state") or receipt.get("state") or "UNKNOWN")
    target = f" to '{to}'" if to else ""
    error = receipt.get("error") if isinstance(receipt.get("error"), dict) else {}
    code = str(error.get("code") or "")
    message = _safe_response_text(str(error.get("message") or ""))
    action = receipt.get("next_action") if isinstance(receipt.get("next_action"), dict) else {}
    if action.get("code") == "TARGET_QUEUE_BLOCKED":
        # Условие блокировки принадлежит message_deliveries._queue_block; здесь только
        # рендер его вывода. Свой пересчёт «голова очереди неразобрана» разошёлся бы с
        # владельцем, а отправитель за барьером читал бы бодрый QUEUED — как те 25 часов.
        output = (
            f"Message NOT delivered{target}; delivery_id={delivery_id}; state={state}.\n"
            f"{_safe_response_text(str(action.get('message') or ''))}"
        )
    elif state == "WAITING_QUOTA" or action.get("code") == "BEHIND_QUOTA_WAIT":
        # Не отказ и не «доставлено»: платформа сама держит сообщение за гейтом квот.
        output = (
            f"Message delivery is deferred by a quota gate{target}; "
            f"delivery_id={delivery_id}; state={state}.\n"
            f"{_safe_response_text(str(action.get('message') or ''))}\n"
            f"Withdraw it with cancel_message_delivery(delivery_id=\"{delivery_id}\")."
            f"{(chr(10) + _hub_hint(None)) if _hub_hint(None) else ''}"
        )
    elif state == "CANCELLED":
        output = f"Message cancelled{target}; delivery_id={delivery_id}; it was not sent."
    elif state == "WAITING_NEXT_TURN":
        output = (
            f"Message is waiting for the target's next turn{target}; "
            f"delivery_id={delivery_id}; state={state}.\n"
            f"{_safe_response_text(str(action.get('message') or ''))}"
        )
    elif state == "DELIVERY_UNKNOWN":
        output = (
            f"Message delivery outcome is unknown{target}; delivery_id={delivery_id}; "
            f"code={code or 'DELIVERY_OUTCOME_UNKNOWN'}: "
            f"{message or 'Provider outcome is unknown'}.\n"
            "Repeat this send_message call with the same target, text and "
            f"delivery_id={delivery_id} to receive the same receipt without a duplicate."
        )
    elif state == "FAILED_BEFORE_SUBMIT":
        # Терминальный отказ ДО отправки: провайдер сообщения не видел. Печатать его как
        # приёмку — молчаливая потеря задания (штатный исход QuotaGateError), отправитель
        # читает acceptance и уходит дальше, а повтора не будет никогда.
        if error.get("retryable") is False:
            # Повтор тем же id перепроверяется против ЗАМОРОЖЕННОГО target_generation
            # (routes/sessions.py отдаёт его из существующей строки), поэтому у
            # TARGET_TASK_CHANGED причина по построению не исчезает: «повтори тем же
            # id» — вечный цикл, доставить может только новое сообщение.
            next_step = (
                "this delivery id is dead — retrying it repeats the same refusal. "
                "Send a new message with a new delivery_id to the target's current task."
            )
        else:
            next_step = (
                "once the cause is gone, resend the SAME text with the same "
                f"delivery_id=\"{delivery_id}\" — a new id would create a second "
                "logical message."
            )
        output = (
            f"Message was NOT delivered{target}; delivery_id={delivery_id}; "
            f"state={state}; code={code or 'DELIVERY_NOT_SUBMITTED'}: "
            f"{message or 'Provider submission did not begin'}.\n"
            f"Nothing reached the target: {next_step}"
        )
    elif state == "DELIVERY_UNKNOWN_ORPHANED":
        # Рестарт снял БЛОКИРОВКУ очереди, а не выяснил судьбу сообщения: процесс, который
        # мог его дослать, мёртв, но дошло оно или нет — так и неизвестно. «Accepted» здесь
        # читается как доставка, которой никто не подтверждал.
        output = (
            f"Message delivery outcome is STILL unknown{target}; delivery_id={delivery_id}; "
            f"state={state}: a restart settled this delivery and released the queue, "
            "which did not deliver this message.\n"
            "Do not read this as delivered; confirm with the target before acting."
        )
    elif state == "QUEUED":
        output = (
            f"Message accepted; delivery is proceeding now{target}, and the quota gate is not holding it. "
            f"delivery_id={delivery_id}; state={state}."
        )
    elif state == "SUBMITTED":
        output = (
            f"Message was submitted{target}; the quota gate did not hold it. "
            f"delivery_id={delivery_id}; state={state}."
        )
    else:
        output = f"Message accepted{target}; delivery_id={delivery_id}; state={state}."
    output += (
        "\nTerminal delivery failures wake the sender automatically; do not poll. "
        "After an ambiguous call outcome, repeat this send_message call with the same delivery_id."
    )
    if parent_name and parent_name != WORKER_NAME:
        output += (
            f"\n⚠️ This worker belongs to '{parent_name}'. "
            f"Consider messaging '{parent_name}' instead."
        )
    return output


def _ambiguous_message_delivery_error(
    cause: ApiToolError,
    delivery_id: str,
    *,
    status: Any = None,
    status_error: ApiToolError | None = None,
) -> ApiToolError:
    reconciliation: Any
    if status_error is not None:
        reconciliation = status_error.envelope()
    else:
        reconciliation = {"status": "missing", "response": status}
    next_action = {
        "code": "REPEAT_SAME_SEND_MESSAGE",
        "delivery_id": delivery_id,
        "message": (
            "Delivery outcome is ambiguous. Repeat the same send_message call with "
            f"delivery_id={delivery_id} and the same target and text; it returns "
            "the same receipt without creating a duplicate."
        ),
    }
    details = dict(cause.details)
    details["delivery_id"] = delivery_id
    details["reconciliation"] = reconciliation
    return ApiToolError(
        code=cause.code,
        message=(
            f"Message delivery outcome is ambiguous: {cause.message}; "
            f"delivery_id={delivery_id}"
        ),
        status=cause.status,
        retryable=False,
        request_id=cause.request_id,
        retry_after_seconds=cause.retry_after_seconds,
        outcome_unknown=True,
        details=details,
        result={
            "acceptance": "AMBIGUOUS",
            "delivery_id": delivery_id,
            "next_action": next_action,
        },
    )


@mcp.tool()
async def list_pending_deliveries(target: str = "") -> dict[str, Any]:
    """List your WAITING_QUOTA and QUEUED messages and initial tasks, optionally to one target. Includes delivery_id, target, created_at, first 80 characters and ETA. Use to clean up stale held deliveries with cancel_message_delivery; do not routinely poll."""
    return await _api("GET", "/api/pending-deliveries", params={"target": target})


@mcp.tool()
async def cancel_message_delivery(delivery_id: str) -> dict[str, Any]:
    """Withdraw your direct message or initial task in WAITING_QUOTA or QUEUED. A message already dispatched cannot be cancelled."""
    delivery_id = delivery_id.strip() if isinstance(delivery_id, str) else ""
    try:
        delivery_id = str(uuid.UUID(delivery_id))
    except ValueError as error:
        raise ApiToolError(
            code="invalid_argument",
            message="delivery_id must be a UUID",
            details={"field": "delivery_id", "hint": "Use the UUID from the original message receipt."},
        ) from error
    result = await _api("POST", f"{_message_delivery_status_path(delivery_id)}/cancel")
    if not isinstance(result, dict):
        raise ApiToolError(
            code="invalid_response",
            message="Cancel API returned a non-object response",
            status=200,
            details={"response_type": type(result).__name__},
        )
    return result


_ORCH_ROLES = frozenset({"orchestrator", "sub-orchestrator"})


def _goal_fields(criterion: str, command: str, env: str, legacy: str) -> dict:
    fields = {"accept_criterion": criterion, "accept_command": command, "accept_env": env}
    if any(fields.values()) and ROLE not in _ORCH_ROLES:
        raise ApiToolError(code="forbidden", status=403, message="acceptance is orchestrator-only")
    if command and legacy and command.strip() != legacy.strip():
        raise ApiToolError(code="invalid_argument", message="conflicting acceptance commands")
    return {key: value for key, value in fields.items() if value}


def _acceptance_command_from_caller(requested: str) -> str:
    """Кто пишет команду приёмки. Закрывает ЛЁГКИЙ путь: заполнить параметр
    `task_create`/`task_update` и закрыть свой пункт самообъявленным `true`.

    HTTP больше не верит одному INTERNAL_TOKEN + поддельному session-id:
    privileged-поля требуют MCP-proof (см. app/mcp_proof.py). НЕ закрывает
    агента с bash: ~/.orchestra/mcp-config, CODEX_HOME/*/config.toml,
    /proc/<mcp>/environ, прямой UPDATE по data/orchestra.db, правка
    app/acceptance.py. Против исполнителя, который целенаправленно обходит
    проверку, защиты нет — у него шелл под kesha с полным sudo, он и код
    проверки перепишет. bash/curl/SQL вне модели.
    """
    if ROLE not in _ORCH_ROLES:
        return ""
    return (requested or "").strip()


def _cache_pill(s: dict) -> str:
    """Prompt-cache warmth as a short exact/approximate text pill."""
    from datetime import datetime, timezone
    from app.models import cache_policy_for_runtime, runtime_for_record

    policy = cache_policy_for_runtime(runtime_for_record(s))
    if s.get("cache_persistent", policy["cache_persistent"]):
        if s.get("status") in ("running", "starting"):
            return "🔥 hot"
        return "♾ cached" if s.get("last_turn_ts") else ""
    raw_ttl = s.get("cache_ttl_seconds")
    raw_ttl = policy["cache_ttl_seconds"] if raw_ttl is None else raw_ttl
    try:
        ttl = int(raw_ttl)
    except (TypeError, ValueError):
        return ""
    if ttl <= 0:
        return ""
    approximate = bool(s.get("cache_ttl_approximate", policy["cache_ttl_approximate"]))

    if s.get("status") in ("running", "starting"):
        return f"🔥 hot ≈{ttl // 60}m" if approximate else "🔥 hot"
    ts = s.get("last_turn_ts")
    if not ts:
        return ""
    try:
        last = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return ""
    now = datetime.now(timezone.utc)
    elapsed_min = max(0, int((now.timestamp() - last.timestamp()) // 60))
    rem_min = (ttl // 60) - elapsed_min
    if rem_min <= 0:
        if approximate:
            past_reference = max(0, elapsed_min - ttl // 60)
            if past_reference < 60:
                past_label = f"{past_reference}m"
            elif past_reference < 1440:
                hours, minutes = divmod(past_reference, 60)
                past_label = f"{hours}h{f'{minutes}m' if minutes else ''}"
            else:
                days, hours = divmod(past_reference // 60, 24)
                past_label = f"{days}d{f'{hours}h' if hours else ''}"
            return f"🧊? unknown (+{past_label} past ≈{ttl // 60}m)"
        return "🧊 cold"
    marker = "≈" if approximate else ""
    ttl_min = ttl / 60
    if rem_min > ttl_min * 0.5:
        return f"🔥 hot {marker}{rem_min}m"
    if rem_min >= ttl_min * 0.2:
        return f"🟡 warm {marker}{rem_min}m"
    return f"🔴 cooling {marker}{rem_min}m"


@mcp.tool()
async def list_agents(scope: str = "") -> str:
    """List all agents in your project (orchestrators and workers). Optional scope (Orchestra-orchestrator only)."""
    target_scope = (scope or "").strip() or SCOPE
    requests: dict[str, asyncio.Task] = {
        "sessions": asyncio.create_task(
            _api("GET", "/api/sessions", params={"scope": target_scope} if target_scope else None)
        ),
        "icons": asyncio.create_task(_api("GET", "/api/role-icons")),
    }
    if ROLE in _ORCH_ROLES:
        requests["tasks"] = asyncio.create_task(
            _api(
                "GET", "/api/tm/tasks", params={"project": target_scope} if target_scope else None,
            )
        )
    results = await asyncio.gather(*requests.values(), return_exceptions=True)
    responses = dict(zip(requests, results))
    sessions = responses["sessions"]
    if isinstance(sessions, BaseException):
        raise sessions
    if not isinstance(sessions, list):
        raise ApiToolError(
            code="invalid_response",
            message="Session list API returned a non-list response",
            status=200,
            details={"response_type": type(sessions).__name__},
        )
    task_lines: list[str] = []
    if ROLE in _ORCH_ROLES:
        task_payload = responses["tasks"]
        if isinstance(task_payload, BaseException):
            logger.warning(
                "list_agents optional task view failed: %s: %s",
                type(task_payload).__name__, task_payload,
            )
        else:
            tasks = (
                task_payload.get("tasks", [])
                if isinstance(task_payload, dict) else task_payload
            )
            if isinstance(tasks, list):
                active = [task for task in tasks if task.get("status") == "in_progress"]
                queued = [task for task in tasks if task.get("status") == "new"]
                shown = [*active, *queued[:5]]
                if shown:
                    task_lines.append("## Project tasks")
                    for task in shown:
                        number = task.get("ref") or task.get("par") or task.get("par_number") or "?"
                        status = str(task.get("status") or "?")
                        title = " ".join(str(task.get("title") or "(untitled)").split())
                        if len(title) > 120:
                            title = title[:117] + "…"
                        owner = str(task.get("worker_session_id") or "")
                        owner_suffix = f" | worker: {owner}" if owner else ""
                        task_lines.append(
                            f"• #{number} [{status}] {title}{owner_suffix}"
                        )
                    omitted = max(0, len(queued) - 5)
                    if omitted:
                        task_lines.append(
                            f"… {omitted} more new tasks; use task_list for the full queue."
                        )
    if not sessions and not task_lines:
        return "No agents"
    icon_warning = ""
    icons_data = responses["icons"]
    if isinstance(icons_data, BaseException):
        if isinstance(icons_data, ApiToolError):
            icon_warning = f"⚠️ Role icons unavailable: {icons_data.code}: {icons_data.message}; using defaults."
        else:
            icon_warning = f"⚠️ Role icons unavailable: {type(icons_data).__name__}: {icons_data}; using defaults."
        _icons = {}
        logger.warning("list_agents optional role icons failed: %s", icon_warning)
    elif isinstance(icons_data, dict):
        _icons = icons_data
    else:
        _icons = {}
        icon_warning = (
            "⚠️ Role icons unavailable: invalid response "
            f"({type(icons_data).__name__}); using defaults."
        )

    def _fmt(s, show_owner=False):
        r = s.get("role", "worker")
        role = _icons.get(r, "⚙️")
        st = "🟢" if s.get("status") in ("running", "idle") else "⚪"
        runtime_error = s.get("runtime_error")
        if isinstance(runtime_error, dict):
            runtime_error = runtime_error.get("message") or runtime_error.get("code")
        if runtime_error:
            st = "🔴"
        ctx = s.get('context_pct', 0)
        if s.get('context_known') is False:
            ctx_str = " | ctx:—"
        else:
            ctx_str = f" | ctx:{ctx}%" if ctx else ""
        cache = _cache_pill(s)
        cache_str = f" | {cache}" if cache else ""
        task = s.get('task_id', '')
        task_str = f" | {task}" if task else ""
        desc = s.get('description', '')
        desc_str = f' | "{desc}"' if desc else ""
        owner = s.get('parent_name', '')
        owner_str = f" | owner: {owner}" if show_owner and owner else ""
        lifecycle = s.get("lifecycle_status")
        lifecycle_str = ""
        if isinstance(lifecycle, dict):
            repair = lifecycle.get("repair") or {}
            lifecycle_str = (
                f" | {lifecycle.get('code', 'LIFECYCLE_BLOCKED')}: "
                f"{repair.get('call', lifecycle.get('message', 'repair required'))}"
            )
        limit_mark = s.get("limit_wake")
        limit_str = f" | {limit_mark['label']}" if isinstance(limit_mark, dict) and limit_mark.get("label") else ""
        return f"{st} {role} **{s['name']}** | {s.get('status','?')} | {s.get('model','?')}{ctx_str}{cache_str}{task_str}{limit_str}{desc_str}{owner_str}{lifecycle_str}" + (f" | runtime error: {runtime_error}" if runtime_error else "")

    is_worker = ROLE not in _ORCH_ROLES
    orchestrators, my_workers, other_workers = [], [], []
    for s in sessions:
        if s.get("role", "worker") in _ORCH_ROLES:
            if is_worker and PARENT_NAME and s["name"] != PARENT_NAME:
                continue
            orchestrators.append(s)
        else:
            pn = s.get("parent_name", "")
            if pn == WORKER_NAME or not pn:
                my_workers.append(s)
            else:
                other_workers.append(s)

    lines = [icon_warning] if icon_warning else []
    if orchestrators:
        lines.append("## Orchestrators")
        lines.extend(_fmt(s) for s in orchestrators)
    if my_workers:
        lines.append("## Your workers")
        lines.extend(_fmt(s) for s in my_workers)
    if other_workers:
        lines.append("## Other orchestrators' workers")
        lines.append("⚠️ These workers belong to other orchestrators. Avoid sending them tasks directly.")
        lines.extend(_fmt(s, show_owner=True) for s in other_workers)
    if task_lines:
        lines.extend(task_lines)
    return _present_bounded_output("\n".join(lines))


@mcp.tool()
async def list_orchestrators() -> str:
    """List ALL orchestrators across all projects. Use to find agents you can talk to from other projects."""
    orchs = await _api("GET", "/api/orchestrators")
    if not isinstance(orchs, list):
        raise ApiToolError(
            code="invalid_response",
            message="Orchestrator list API returned a non-list response",
            status=200,
            details={"response_type": type(orchs).__name__},
        )
    if not orchs:
        return "No orchestrators"
    lines = []
    for o in orchs:
        scope_short = o.get("scope", "").rstrip("/").split("/")[-1]
        ctx = o.get('context_pct', 0)
        if o.get('context_known') is False:
            ctx_str = " | ctx:—"
        else:
            ctx_str = f" | ctx:{ctx}%" if ctx else ""
        desc = o.get('description', '')
        desc_str = f' | "{desc}"' if desc else ""
        limit_mark = o.get("limit_wake")
        limit_str = f" | {limit_mark['label']}" if isinstance(limit_mark, dict) and limit_mark.get("label") else ""
        lines.append(f"🎯 **{o['name']}** | {o.get('status','?')} | {scope_short} | ${o.get('cost_usd',0):.4f}{ctx_str}{limit_str}{desc_str}")
    return _present_bounded_output("\n".join(lines))


def _format_worker_log(log: dict, *, full: bool = False) -> str:
    content = str(log.get("content") or "")
    if not full:
        content = content[:200]
    log_type = log.get("type")
    if log_type == "text":
        return f"💬 {content}"
    if log_type == "user_message":
        origin = str(log.get("origin") or "unknown")
        detail = log.get("origin_detail")
        senders = detail.get("senders") if isinstance(detail, dict) else None
        if not isinstance(senders, list) or not senders:
            origin, senders = "unknown", ["unknown"]
        if origin == "user":
            return f"👤 {content}"
        return f"📨 {origin} ({', '.join(str(sender) for sender in senders)}): {content}"
    if log_type == "tool":
        return f"🔧 {content}"
    if log_type == "error":
        return f"❌ {'error: ' if full else ''}{content}"
    return ""


@mcp.tool(name="read_log_result_page")
async def read_tool_result_page(
    result_id: str,
    cursor: int = 0,
    limit: int = 12000,
    query: str = "",
    regex: bool = False,
    context_lines: int = 2,
) -> str:
    """Read archived output by character offset or search by query with a hunk cursor.

    Set context_lines to 0–10. Any-term fallback ranks hunks by the most distinct
    terms on one line, then line number. Regex checks up to 2048 characters per line
    and supports patterns with bounded backtracking. Archives expire after 30 minutes or restart.
    """
    try:
        page = await asyncio.to_thread(
            TOOL_RESULTS.read, result_id, owner=f"{SCOPE}:{SESSION_ID}", cursor=cursor, limit=limit,
            query=query, regex=regex, context_lines=context_lines,
        )
        return json.dumps(page, ensure_ascii=False)
    except ToolResultUnavailable as error:
        raise ApiToolError(code="tool_result_unavailable", message=str(error)) from error
    except ValueError as error:
        legacy = isinstance(query, str) and regex is False and not query.strip()
        code = "tool_result_unavailable" if legacy else "invalid_argument"
        raise ApiToolError(code=code, message=str(error)) from error


def _compact_log_payload(value: Any, *, budget: int | None = None) -> Any:
    """Keep JSON types/keys intact; archive only long model-facing text leaves."""
    if budget is None:
        def text_leaves(item: Any) -> int:
            if isinstance(item, list):
                return sum(text_leaves(child) for child in item)
            if isinstance(item, dict):
                return sum(1 if key in {"content", "text", "output"} and isinstance(child, str)
                           else text_leaves(child) for key, child in item.items())
            return 0
        budget = max(256, MCP_OUTPUT_MAX_CHARS // max(1, text_leaves(value)))
    if isinstance(value, list):
        return [_compact_log_payload(item, budget=budget) for item in value]
    if isinstance(value, dict):
        return {key: TOOL_RESULTS.present(item, owner=f"{SCOPE}:{SESSION_ID}", budget=budget,
                                         reader_tool="read_log_result_page")
                if key in {"content", "text", "output"} and isinstance(item, str)
                else _compact_log_payload(item, budget=budget) for key, item in value.items()}
    return value


@mcp.tool()
async def get_worker_logs(name: str, limit: int = 20, scope: str = "") -> str:
    """Get recent logs from a worker. Optional scope (Orchestra-orchestrator only)."""
    target_scope = (scope or "").strip() or SCOPE
    logs = await _api(
        "GET", f"/api/sessions/{name}/logs",
        params={"scope": target_scope, "after_id": 0, "limit": limit},
    )
    if isinstance(logs, dict) and logs.get("error"):
        return _present_bounded_output(f"Error: {logs['error']}")
    if not logs:
        return f"No logs for '{name}'"
    lines = []
    for l in logs:
        formatted = _format_worker_log(l, full=True)
        if formatted:
            lines.append(formatted)
    if not lines:
        return f"No meaningful logs for '{name}'"
    return _present_bounded_output(strip_invisible_unicode("\n".join(lines)))


@mcp.tool()
async def search_logs(query: str, date_from: str = "", date_to: str = "",
                      agent: str = "", all_projects: bool = False,
                      limit: int = 20, kinds: str = "") -> str:
    """Search past conversation: user messages, voice transcripts, agent messages, assistant text.

    Dates use YYYY-MM-DD. Searches this caller's project by default; set all_projects=true
    explicitly to search every project. Results include log ids for get_log_context.
    By default only conversation (user_message, text) is scanned. kinds is a comma list of
    log types to scan instead (tool, tool_result, thinking, status, ...; "all" = every type).
    The query is a case-insensitive regex, e.g. "violet|lilac"; invalid or nested-quantifier
    patterns are matched as plain text. Each call scans at most 10000 newest rows
    (scan_truncated=true means older rows were not looked at: narrow date_from/date_to).

    Method: guess 2-4 distinctive words the ORIGINAL text probably used, not the words of
    your question. Too many hits: add a word or narrow the dates. No hits: another word
    form or a synonym via "a|b". Read the hit with get_log_context, then answer.
    """
    params: dict[str, Any] = {
        "query": query,
        "all_projects": all_projects,
        "limit": max(1, min(limit, 50)),
    }
    if not all_projects:
        params["scope"] = SCOPE
    if date_from:
        params["date_from"] = date_from
    if date_to:
        params["date_to"] = date_to
    if agent:
        params["agent"] = agent
    if kinds:
        params["kinds"] = kinds
    result = await _api("GET", "/api/logs/search", params=params)
    if isinstance(result, dict) and result.get("error"):
        return _present_bounded_output(f"Error: {result['error']}")
    return _present_bounded_output(json.dumps(_compact_log_payload(result), ensure_ascii=False))


@mcp.tool()
async def get_log_context(log_id: int, project: str = "", all_projects: bool = False,
                          before: int = 5, after: int = 5) -> str:
    """Fetch bounded surrounding messages for a log id returned by search_logs."""
    params: dict[str, Any] = {
        "before": max(0, min(before, 10)),
        "after": max(0, min(after, 10)),
        "all_projects": all_projects,
    }
    if not all_projects:
        params["scope"] = project or SCOPE
    result = await _api("GET", f"/api/logs/{log_id}/context", params=params)
    if isinstance(result, dict) and result.get("error"):
        return _present_bounded_output(f"Error: {result['error']}")
    return _present_bounded_output(json.dumps(_compact_log_payload(result), ensure_ascii=False))


@mcp.tool()
async def compact_worker(name: str, scope: str = "") -> str:
    """Manually compact an idle worker's context. Codex compacts natively in the same thread;
    Claude creates a summary, reconnects fresh, and retains that handoff. This is a manual escape
    hatch, not the auto-compact policy. Optional scope (Orchestra-orchestrator only). Returns the runtime result; may take several minutes."""
    target_scope = (scope or "").strip() or SCOPE
    # Native compact has one 600s backend budget; leave time to drain its response.
    result = await _api("POST", f"/api/sessions/{name}/compact", json={"scope": target_scope}, timeout=660)
    if isinstance(result, dict) and result.get("error"):
        return f"Compact failed: {result['error']}"
    if isinstance(result, dict) and result.get("ok"):
        return f"Compact done: {result.get('before_pct', '?')}% → {result.get('after_pct', '?')}%. Summary ({result.get('summary_chars', 0)} chars): {result.get('summary', '')}"
    return f"Compact result: {result}"


@mcp.tool()
async def temp_rule_set(
    text: str, reason: str, targets: list[str], mode: str = "expires",
    expires_at: str = "", project: str = "", failure_bucket: str = "skill_or_rules", ttl: str = "",
) -> str:
    """Orchestrators only. Set a rule (max 350 characters) for the next turn of matching agents, including Hub. Targets: all, orchestrators, workers, a role, or agent:<name>. Expires automatically after 72h by default; pass ttl (e.g. 7d) OR a timezone-aware ISO expires_at, at most 14 days from now. The only mode is expires. Reason is required and kept for audit, not injected into prompts. Only model or skill_or_rules failures may create prompt rules; fix code/fixtures or report_bug for other buckets. Set project="*" for every project (Orchestra project orchestrator only); empty means your own project."""
    from app.temp_rules import check_failure_bucket
    check_failure_bucket(failure_bucket)
    result = await _api("POST", "/api/temp-rules", json={
        "text": text, "reason": reason, "targets": targets, "mode": mode,
        "ttl": ttl, "expires_at": expires_at, "project": project, "failure_bucket": failure_bucket})
    return (f"Rule {result['id']} set (expires {result['expires_at']}) "
            f"for {result['targets']} in {result['project']}")


@mcp.tool()
async def temp_rule_list(include_inactive: bool = False, all_projects: bool = False) -> str:
    """Orchestrators only. List local and global rules. The Orchestra project orchestrator may set all_projects=True to include every configured or known project. include_inactive=True also shows expired rules before cleanup. Legacy permanent rules are flagged as overdue."""
    result = await _api("GET", "/api/temp-rules", params={
        "include_inactive": include_inactive, "all_projects": all_projects})
    if not result:
        return "No temporary rules"
    return _present_bounded_output("\n".join(
        f"{r['id']} [{r['status']}{' / overdue' if r['overdue'] else ''}] project={r['project']} targets={r['targets']} "
        f"mode={r['mode']} date={r['expires_at'] or 'none'} by={r['author_name']}: {r['text']} (reason: {r['reason'] or '-'})"
        for r in result))


def _rule_identifier(rule_id: str | None, alias: str | None) -> str:
    if rule_id is not None and alias is not None and rule_id != alias:
        raise ApiToolError(code="invalid_argument", message="Conflicting rule_id and id")
    identifier = rule_id or alias
    if not identifier:
        raise ApiToolError(code="invalid_argument", message="Supply rule_id or id")
    if identifier in {".", ".."} or any(char in identifier for char in "/?#%\\"):
        raise ApiToolError(code="invalid_argument", message="Invalid rule identifier")
    return identifier


@mcp.tool()
async def temp_rule_update(
    rule_id: str | None = None, expires_at: str = "",
    text: str | None = None, reason: str | None = None,
    targets: list[str] | None = None, mode: str | None = None,
    id: str | None = None, ttl: str = "",
) -> str:
    """Orchestrators only. Edit text, reason or targets without changing the existing deadline, or renew with ttl or expires_at (at most 14 days from now). Renewing a legacy rule converts it to a regular expiring rule. Only your project may be edited; global edits require the Orchestra project orchestrator."""
    rule_id = _rule_identifier(rule_id, id)
    fields = {key: value for key, value in {"ttl": ttl, "expires_at": expires_at}.items() if value}
    fields.update({key: value for key, value in {
        "text": text, "reason": reason, "targets": targets, "mode": mode,
    }.items() if value is not None})
    result = await _api("PUT", f"/api/temp-rules/{rule_id}", json=fields)
    return f"Rule {result['id']} now until {result['expires_at'] or 'no deadline'}"


@mcp.tool()
async def temp_rule_remove(rule_id: str | None = None, id: str | None = None) -> str:
    """Orchestrators only. Remove a temporary rule at once; it leaves the targeted agents' prompts from their next turn."""
    rule_id = _rule_identifier(rule_id, id)
    await _api("DELETE", f"/api/temp-rules/{rule_id}")
    return f"Rule {rule_id} removed"


@mcp.tool()
async def restart_orchestra(
    reason: str = "",
    mode: str = "force",
    drain_timeout_s: int = 90,
    cancel: bool = False,
    force: bool = False,
    target: str = "web",
    force_while_owner_active: bool = False,
) -> dict:
    """Orchestra-orchestrator only. Restart Orchestra (default mode='force', zero waiting for busy workers; cut sessions auto-resume and Orchestra-orchestrator wakes after startup). Gated while owner is active (<600s quiet, owner decision 2026-12-10): automatically defers (`status='deferred_owner_active'`) until 10 minutes of continuous owner quiet. Set `force_while_owner_active=True` ONLY on an explicit owner 'restart now' command or live P0 emergency recovery (note: `mode='force'`/`force=True` does NOT bypass the owner-active gate). `cancel=True` cancels a deferred restart or opt-in soft-drain."""
    body: dict[str, Any] = {"reason": reason, "force": force, "cancel": cancel}
    if mode != "force":
        body["mode"] = mode
    if drain_timeout_s != 90:
        body["drain_timeout_s"] = drain_timeout_s
    if target != "web":
        body["target"] = target
    if force_while_owner_active:
        body["force_while_owner_active"] = True
    return await _api(
        "POST",
        "/api/system/restart-orchestra",
        json=body,
        timeout=90,
    )


@mcp.tool()
async def kill_worker(name: str, force: bool = False, scope: str = "") -> str:
    """Stop and archive a worker. Blocked if worker has uncommitted changes or unmerged commits — pass force=True to override. Optional scope (Orchestra-orchestrator only)."""
    target_scope = (scope or "").strip() or SCOPE
    try:
        result = await _api("DELETE", f"/api/sessions/{name}", timeout=90,
                            params={"scope": target_scope, "force": str(force).lower()})
    except ApiToolError as error:
        if error.outcome_unknown or error.details.get("request_not_sent"):
            scope_arg = f", scope={json.dumps(scope.strip())}" if (scope or "").strip() else ""
            check = (
                f"Call get_worker_info(name={json.dumps(name)}{scope_arg}) in this scope. "
                "A 404 means no active worker by that name. If present, recheck status "
                "and identity before retrying archive."
            )
            error.details["next_action"] = {"code": "CHECK_ARCHIVE_STATUS", "message": check}
            outcome = "Archive outcome unknown" if error.outcome_unknown else "Archive request not sent"
            error.message = f"{outcome}. {check} ({error.message})"
        raise
    if isinstance(result, dict) and result.get("error"):
        return f"Kill failed: {result['error']}"
    return f"Worker '{name}' stopped and archived."


@mcp.tool()
async def stop_worker(name: str, scope: str = "") -> str:
    """Interrupt a worker and set it to idle. Worktree and session are preserved — can be resumed later with send_message. Optional scope (Orchestra-orchestrator only)."""
    target_scope = (scope or "").strip() or SCOPE
    result = await _api("POST", f"/api/sessions/{name}/stop", json={"scope": target_scope})
    if isinstance(result, dict) and result.get("error"):
        return f"Stop failed: {result['error']}"
    return f"Worker '{name}' interrupted and set to idle."


def _is_file_delivery_receipt(value: Any, event_id: str) -> bool:
    return (
        isinstance(value, dict)
        and value.get("ok") is True
        and value.get("event_id") == event_id
        and bool(value.get("acceptance"))
        and bool(value.get("delivery_state"))
    )


def _is_legacy_file_delivery_success(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("ok") is True
        and type(value.get("message_id")) is int
        and value["message_id"] != 0
        and type(value.get("chat_id")) is int
        and value["chat_id"] != 0
    )


def _legacy_file_delivery_text(result: dict[str, Any]) -> str:
    return (
        "File sent via legacy synchronous route; "
        f"message_id={result['message_id']}; chat_id={result['chat_id']}. "
        "No durable event receipt exists."
    )


def _file_delivery_receipt_text(receipt: dict[str, Any]) -> str:
    event_id = str(receipt["event_id"])
    state = str(receipt.get("delivery_state") or "UNKNOWN")
    return (
        f"File accepted; event_id={event_id}; state={state}. "
        "Terminal delivery failures wake the sender automatically; do not poll. "
        f"If the call outcome was ambiguous, repeat send_file with event_id={event_id}."
    )


def _file_batch_receipt_text(receipt: dict[str, Any]) -> str:
    event_id = str(receipt["event_id"])
    state = str(receipt.get("delivery_state") or "UNKNOWN")
    count = len(receipt.get("files") or [])
    return (
        f"Files accepted; event_id={event_id}; state={state}; {count} files. "
        "Terminal delivery failures wake the sender automatically; do not poll. "
        f"If the call outcome was ambiguous, repeat send_files with event_id={event_id}."
    )


def _ambiguous_file_delivery_error(
    cause: ApiToolError,
    event_id: str,
    *,
    status: Any = None,
    status_error: ApiToolError | None = None,
) -> ApiToolError:
    reconciliation = (
        status_error.envelope()
        if status_error is not None
        else {"status": "missing", "response": status}
    )
    details = dict(cause.details)
    details["event_id"] = event_id
    details["reconciliation"] = reconciliation
    return ApiToolError(
        code="FILE_DELIVERY_OUTCOME_UNKNOWN",
        message=(
            f"File delivery outcome is ambiguous for event_id={event_id}: "
            f"{cause.message}"
        ),
        status=cause.status,
        retryable=False,
        request_id=cause.request_id,
        retry_after_seconds=cause.retry_after_seconds,
        outcome_unknown=True,
        details=details,
        result={
            "event_id": event_id,
            "next_action": {
                "code": "REPEAT_SAME_FILE_CALL",
                "event_id": event_id,
                "message": (
                    "Repeat the same send_file or send_files call with this event_id "
                    "and the same inputs; it returns the same receipt without a duplicate."
                ),
            },
        },
    )


@mcp.tool()
async def send_file(
    path: str,
    caption: str = "",
    as_document: bool = False,
    event_id: str = "",
) -> str:
    """Queue a local file for durable Telegram delivery. Terminal delivery failures wake the sender automatically. Omit event_id on ordinary sends. Reuse the same event_id only to retry an ambiguous send with identical inputs. Local Bot API documents allow up to 2000 MB (200 MB verified); images above 10 485 760 bytes become documents; MP4 is sent as video with document fallback; as_document forces a document."""
    event_id = event_id.strip() if isinstance(event_id, str) else ""
    if not event_id:
        event_id = str(uuid.uuid4())
    from app.file_delivery_ids import normalize_file_delivery_event_id
    event_id = normalize_file_delivery_event_id(
        event_id, SCOPE, WORKER_NAME or ROLE,
    )
    payload = {
        "path": path,
        "caption": caption,
        "scope": SCOPE,
        "sender": WORKER_NAME or ROLE,
        "as_document": as_document,
        "event_id": event_id,
    }
    try:
        result = await _api("POST", "/api/tg/send_file", json=payload, timeout=180)
    except ApiToolError as cause:
        if not cause.outcome_unknown and not (
            cause.status is not None and cause.status >= 500
        ):
            raise
        try:
            status = await _api("GET", _file_delivery_status_path(event_id))
        except ApiToolError as status_error:
            raise _ambiguous_file_delivery_error(
                cause, event_id, status_error=status_error,
            ) from cause
        if _is_file_delivery_receipt(status, event_id):
            return _file_delivery_receipt_text(status)
        raise _ambiguous_file_delivery_error(
            cause, event_id, status=status,
        ) from cause
    if _is_legacy_file_delivery_success(result):
        return _legacy_file_delivery_text(result)
    if not _is_file_delivery_receipt(result, event_id):
        raise ApiToolError(
            code="invalid_response",
            message=(
                "Send file API returned no matching durable receipt for "
                f"event_id={event_id}. Repeat the same send_file call with this "
                "event_id and the same inputs to receive its existing receipt."
            ),
            status=200,
            outcome_unknown=True,
            details={"event_id": event_id, "response": result},
            result={
                "event_id": event_id,
                "next_action": {
                    "code": "REPEAT_SAME_FILE_CALL",
                    "event_id": event_id,
                },
            },
        )
    return _file_delivery_receipt_text(result)


@mcp.tool()
async def send_files(
    paths: list[str],
    caption: str = "",
    as_document: bool = False,
    event_id: str = "",
) -> str:
    """Queue an ordered batch for durable Telegram album delivery. Terminal delivery failures wake the sender automatically. Omit event_id on ordinary sends. Reuse the same event_id only to retry an ambiguous send with identical inputs. Local Bot API documents allow up to 2000 MB (200 MB verified); albums hold up to 10 files of one kind and longer/mixed batches split automatically; as_document forces documents."""

    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(path, str) and path for path in paths)
    ):
        raise ApiToolError(
            code="invalid_argument",
            message="paths must be a non-empty string list",
            details={"field": "paths"},
        )
    event_id = event_id.strip() if isinstance(event_id, str) else ""
    if not event_id:
        event_id = str(uuid.uuid4())
    from app.file_delivery_ids import normalize_file_delivery_event_id
    event_id = normalize_file_delivery_event_id(
        event_id, SCOPE, WORKER_NAME or ROLE,
    )
    payload = {
        "paths": paths,
        "caption": caption,
        "scope": SCOPE,
        "sender": WORKER_NAME or ROLE,
        "as_document": as_document,
        "event_id": event_id,
    }
    try:
        result = await _api("POST", "/api/tg/send_file", json=payload, timeout=180)
    except ApiToolError as cause:
        if not cause.outcome_unknown and not (
            cause.status is not None and cause.status >= 500
        ):
            raise
        try:
            status = await _api("GET", _file_delivery_status_path(event_id))
        except ApiToolError as status_error:
            raise _ambiguous_file_delivery_error(
                cause, event_id, status_error=status_error,
            ) from cause
        if _is_file_delivery_receipt(status, event_id):
            return _file_batch_receipt_text(status)
        raise _ambiguous_file_delivery_error(
            cause, event_id, status=status,
        ) from cause
    if not _is_file_delivery_receipt(result, event_id):
        raise ApiToolError(
            code="invalid_response",
            message=(
                "Send files API returned no matching durable receipt for "
                f"event_id={event_id}. Repeat the same send_files call with this "
                "event_id and the same inputs to receive its existing receipt."
            ),
            status=200,
            outcome_unknown=True,
            details={"event_id": event_id, "response": result},
            result={
                "event_id": event_id,
                "next_action": {
                    "code": "REPEAT_SAME_FILE_CALL",
                    "event_id": event_id,
                },
            },
        )
    return _file_batch_receipt_text(result)


@mcp.tool()
async def publish_artifact(path: str, caption: str = "", ttl_seconds: int | None = None) -> str:
    """Publish a private immutable HTML artifact; document fallback stays explicit."""
    payload = {"path": path, "caption": caption}
    if ttl_seconds is not None:
        payload["ttl_seconds"] = ttl_seconds
    result = await _api("POST", "/api/artifacts/publish", json=payload)
    if isinstance(result, dict) and result.get("error"):
        raise ApiToolError(
            code="domain_error",
            message="Artifact link failed; use send_file(path, as_document=True)",
        )
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ApiToolError(
            code="invalid_response",
            message="Artifact publication returned an invalid response; use send_file(path, as_document=True)",
            outcome_unknown=True,
        )
    return f"Artifact published (id={result.get('artifact_id', '?')}, expires_at={result.get('expires_at', '?')})."


@mcp.tool()
async def notify_user(reason: str, kind: str = "legacy") -> str:
    """Orchestrators only: tag the user at this turn's end, once and only after a durable result marker. Silence is normal. Do not call if the user started/interrupted this turn or wrote within 10 minutes. After long/background work, call only for a needed decision, reversal, live incident or quantified result changing the plan; never for review blockers, merges, progress or worker start/finish. reason is one short phrase sent with the tag. kind: legacy|incident|reversal|plan_change|waiting — use waiting when you are blocked until he answers, and say in reason exactly what you need decided."""
    reason = reason.strip()
    if not reason:
        return "notify_user needs a non-empty reason — one short phrase saying WHY."
    kind = kind.strip().casefold()
    if kind not in {"legacy", "incident", "reversal", "plan_change", "waiting"}:
        raise ValueError("kind must be legacy|incident|reversal|plan_change|waiting")
    result = await _api("POST", "/api/attention", json={"reason": reason, "kind": kind})
    event_id = str(result.get("event_id") or "") if isinstance(result, dict) else ""
    if not event_id:
        raise ApiToolError(
            code="invalid_response",
            message="attention API returned no durable event id",
            status=200,
        )
    return f"ATTENTION_DURABLE:{event_id}\n{json.dumps(result, ensure_ascii=False)}"


@mcp.tool()
async def change_worker_model(name: str, model: str, model_reason: str = "", clean_handoff: bool = False,
                              scope: str = "", effort: Literal["xhigh", "max"] | None = None) -> str:
    """Change an idle worker's model. By default (clean_handoff=False), even after a
    failed turn, the native session continues when possible and a fresh runtime receives
    bounded recent dialogue (chat_history_v1). Explicitly pass clean_handoff=True for
    a fresh task-only handoff with git state and failure evidence (clean_handoff_v1).
    A refused transfer returns an error. Refused while the worker is
    running or compacting. The default pipeline uses high for all Hub aliases.
    Hub Opus (hubopus, hubopus5.6) and Hub Sonnet (hubsonnet) require a designated studio
    project and Direct Relay, and respect deny_hub. Only Hub Opus 5.6 accepts explicit xhigh
    or max on change. Hub Codex admits only hubsol and hubastra. Hub Gemini workers
    use hubneon or hubhelium. Protected local luna retains its reason requirement.
    Optional scope (Orchestra-orchestrator only). No native, model or API fallback."""
    from app.models import HUB_SOL_ONLY_RULE, preflight_mcp_worker_model, resolve_model

    target_scope = (scope or "").strip() or SCOPE
    try:
        canonical = resolve_model(model)
        model_reason = preflight_mcp_worker_model(model, model_reason, scope=target_scope)
    except ValueError as exc:
        raise ApiToolError(code=HUB_SOL_ONLY_RULE, message=str(exc),
                           details={"field": "model"}) from exc
    body = {"scope": target_scope, "model": model, "via": "mcp"}
    if effort is not None:
        from app.models import validate_model_change_effort
        try:
            validate_model_change_effort(canonical, effort)
        except ValueError as exc:
            raise ApiToolError(code="invalid_argument", message=str(exc), details={"field": "effort"}) from exc
        body["effort"] = effort
    if clean_handoff is True:
        body["clean_handoff"] = True
    if model_reason:
        body["model_reason"] = model_reason
    result = await _api("POST", f"/api/sessions/{name}/change-model", json=body)
    if isinstance(result, dict) and result.get("error"):
        return f"Model change failed: {result['error']}"
    applied = result.get("effort") if effort is not None else None
    effort_detail = f"; effort={applied}" if applied else ""
    if isinstance(result, dict) and result.get("changed"):
        transfer = result.get("history_transfer") or {}
        mode = transfer.get("mode", None if applied else "unknown")
        detail = f"; history transfer={mode}" if mode else ""
        if "chars" in transfer:
            detail += f" ({transfer['chars']} chars)"
        if applied and result.get("old_model") == result.get("model"):
            return f"Effort changed for {canonical}{effort_detail}{detail}"
        return (
            f"Model changed: {result.get('old_model')} → {result.get('model')}"
            f"{effort_detail}{detail}"
        )
    return f"Model already {result.get('model', model)}{effort_detail}"


def _merge_local_result(
    operation_id: str,
    state: str,
    *,
    code: str,
    message: str,
    retryable: bool,
    outcome_unknown: bool,
    target: str,
    details: dict[str, Any],
) -> dict[str, Any]:
    envelope = _canonical_error({
        "code": code,
        "message": message or code,
        "status": None,
        "retryable": retryable,
        "request_id": operation_id,
        "retry_after_seconds": None,
        "outcome_unknown": outcome_unknown,
        "details": details,
    })
    return {
        "schema_version": 1,
        "operation_id": operation_id,
        "operation_state": state,
        "retryable": envelope["retryable"],
        "commit_point": "UNKNOWN" if outcome_unknown else "NOT_REACHED",
        "git": {
            "status": "UNKNOWN" if outcome_unknown else "NOT_STARTED",
            "target_branch": target,
            "target_before": None,
            "target_after": None,
            "worker_branch": "",
            "worker_head": None,
            "conflicts": [],
        },
        "task_links": {"status": "NOT_RUN", "items": {}},
        "rag": {"status": "NOT_RUN"},
        "lifecycle": {"status": "NOT_RUN"},
        "next_task": {"status": "NOT_REQUESTED"},
        "error": envelope,
        "next_action": {
            "code": "RECONCILE_SAME_OPERATION" if outcome_unknown else "RETRY_SAME_OPERATION",
            "message": (
                f"Check operation {operation_id} before any retry; do not merge manually."
                if outcome_unknown
                else f"Retry merge_worker with operation_id={operation_id}; do not merge manually."
            ),
        },
    }


def _merge_payload_result(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        raise ValueError("merge operation response has no domain result")
    return payload["result"]


def _compact_merge_result(result: dict[str, Any]) -> dict[str, Any]:
    """Project durable detail into the receipt needed for the caller's next action."""
    git = result.get("git") or {}
    test = result.get("test_gate") or {}
    mutation = result.get("mutation_gate") or test.get("mutation_gate") or {}

    def gate(value: dict) -> dict:
        return {
            "status": value.get("status", "NOT_RUN"),
            "reason": value.get("reason", ""),
            "failed_tests": value.get("failed_tests", []) if value.get("status") == "FAILED" else [],
        }

    compact = {key: result[key] for key in (
        "schema_version", "operation_id", "operation_state", "retryable", "commit_point",
        "next_action", "completion", "progress", "is_terminal", "is_failure", "archive",
    ) if key in result}
    compact["git"] = {key: git[key] for key in (
        "status", "target_branch", "target_after", "worker_branch", "commits_merged",
        "head_drift", "worker_head", "worker_head_pinned", "diff_insertions", "diff_excluded_insertions",
    ) if key in git}
    acceptance = result.get("acceptance") or {}
    if "check_status" in acceptance:
        compact["acceptance"] = {
            "check_status": acceptance["check_status"],
            "reason": acceptance.get("reason", ""),
            **{key: acceptance[key] for key in ("provenance", "independent", "receipt_id")
               if key in acceptance},
        }
    compact["test_gate"] = gate(test)
    compact["mutation_gate"] = gate(mutation)
    error = result.get("error")
    compact["error"] = None
    if isinstance(error, dict):
        compact["error"] = {key: error[key] for key in (
            "code", "status", "retryable", "request_id", "retry_after_seconds", "outcome_unknown",
        ) if key in error}
        compact["error"]["message"] = str(error.get("message") or "")[:600]
        exception_type = (error.get("details") or {}).get("exception_type")
        if exception_type:
            compact["error"]["details"] = {"exception_type": str(exception_type)[:100]}
        if error.get("code") in {"TEST_GATE_FAILED", "TEST_GATE_INCONCLUSIVE", "TEST_MUTATION_GATE_FAILED"}:
            compact["error"]["message"] = f"Merge gate {test.get('status', 'NOT_RUN')} ({test.get('reason', '')})"
    elif error:
        compact["error"] = str(error)[:600]
    if result.get("warnings"):
        compact["warnings"] = [
            {"code": warning.get("code"), "message": str(warning.get("message") or "")[:300]}
            for warning in result["warnings"][:5] if isinstance(warning, dict)
        ]
    return compact


def _merge_tool_result(result: dict[str, Any], *, verbose: bool = False) -> CallToolResult:
    return _merge_tool_result_full(result if verbose else _compact_merge_result(result))


def _merge_tool_result_full(result: dict[str, Any]) -> CallToolResult:
    operation_id = str(result.get("operation_id") or "unknown")
    state = str(result.get("operation_state") or "UNKNOWN").upper()
    error = result.get("error")
    action = result.get("next_action") if isinstance(result.get("next_action"), dict) else {}
    action_message = _safe_response_text(str(action.get("message") or ""))
    if state in {"PENDING", "RUNNING"}:
        structured = {**result, "is_terminal": False, "is_failure": False}
        completion = result.get("completion") or {}
        if completion.get("mode") == "background" and completion.get("job_id"):
            return mcp_tool_result(structured, text=(
                f"STILL {state} — NOT a failure. Merge operation {operation_id} continues "
                f"on the server. Background job {completion['job_id']} will deliver its outcome. "
                "Do not poll or call merge_worker again. Continue independent work or end "
                "the turn; Orchestra will resume you when the outcome arrives. "
                "Do not start a duplicate merge or merge manually."
            ))
        # a blocking reason (dirty tree, conflict) already sits in `error` — surfacing it
        # here saves the caller two blind retries before the cause finally shows up
        reason = ""
        if isinstance(error, dict):
            reason = str(error.get("message") or error.get("code") or "")
        elif error:
            reason = str(error)
        # Формулировка — это и есть фикс. Раньше здесь было сухое «RUNNING, retry with
        # the same operation_id», и агенты рапортовали «merge worker failed» на живом
        # мерже, который через секунды успешно завершался. Нетерминальное состояние
        # обязано читаться как «ещё идёт», а не как отказ, — причём с первой строки,
        # потому что дальше неё модель может и не дочитать.
        text = (
            f"STILL {state} — NOT a failure, nothing was lost, do NOT report an error. "
            f"Merge operation {operation_id} is still running on the server after "
            f"{int(_MERGE_WAIT_SECONDS)}s of waiting. "
            f"Current stage and elapsed time are reported in the progress fields. "
            f"Call merge_worker again with operation_id='{operation_id}' and the original "
            f"payload (including task_outcome, next_task_id, target, and waive_diff_budget) "
            f"to pick up this same operation; if the payload differs, the server rejects "
            f"it as a different merge request. "
            f"Do NOT start a new merge and do NOT merge manually. "
            f"If that call is refused because the worker moved to another branch, the "
            f"refusal names the actual branch — check worker_wip there and start a new "
            f"operation without operation_id."
            + (f" Server note: {_safe_response_text(reason)}" if reason else "")
        )
        progress = result.get("progress") if isinstance(result.get("progress"), dict) else {}
        if progress.get("stage"):
            elapsed = float(progress.get("elapsed_seconds") or 0)
            text += f" Current stage: {progress['stage']}; elapsed {elapsed:.0f}s."
        return mcp_tool_result(structured, text=text)
    if state == "SUCCEEDED":
        git = result.get("git") if isinstance(result.get("git"), dict) else {}
        count = int(git.get("commits_merged") or 0)
        branch = git.get("worker_branch") or "?"
        # Про добавку оркестратор обязан узнать из ПЕРВЫХ строк, а не найти в полях потом.
        # Поля может не быть вовсе (старый сервер до рестарта) — тогда текст прежний.
        drift = ""
        if git.get("head_drift") == "BENIGN_ADVANCE":
            pinned = str(git.get("worker_head_pinned") or "?")[:12]
            merged_head = str(git.get("worker_head") or "?")[:12]
            drift = (
                f" NOTE: the worker committed after this operation was accepted — "
                f"merged its branch as of {merged_head}, not the pinned {pinned}."
            )
        # Предупреждение, не попавшее в первые строки, исчезает молча: структурный
        # результат читают не всегда, текст — всегда.
        warnings = result.get("warnings") if isinstance(result.get("warnings"), list) else []
        notes = "; ".join(
            str(warning.get("message") or warning.get("code") or "")
            for warning in warnings if isinstance(warning, dict)
        )
        archive = result.get("archive") if isinstance(result.get("archive"), dict) else None
        archive_note = ""
        if archive:
            arch_status = str(archive.get("status") or "").upper()
            if arch_status == "ARCHIVED":
                archive_note = " Worker archived."
            elif arch_status:
                arch_err = _safe_response_text(str(archive.get("error") or "archive failed"))
                archive_note = f" Archive {arch_status}: {arch_err}"
        text = (
            f"Merged {count} commit{'s' if count != 1 else ''} from branch {branch}. "
            f"Operation {operation_id}: SUCCEEDED.{drift}{archive_note}"
            + (f" Next: {action_message}" if action.get("code") == "ARCHIVE_COMPLETED_HUB_WORKER" else "")
            + (
                f" WARNINGS (the merge itself needs no retry): {_safe_response_text(notes)}"
                if notes else ""
            )
        )
        return mcp_tool_result(result, text=text)
    if state == "PARTIAL":
        message = ""
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("code") or "")
        text = (
            f"Merge operation {operation_id}: PARTIAL — "
            f"{_safe_response_text(message) or 'a post-merge stage failed'}. "
            f"{action_message or 'Finalize this same operation; do not merge manually.'}"
        )
        return mcp_tool_result(result, text=text)
    if state not in {"FAILED", "UNKNOWN"}:
        raise ValueError(f"unknown merge operation state: {state}")
    if not isinstance(error, dict):
        error = {
            "code": "UNKNOWN_OUTCOME" if state == "UNKNOWN" else "UPSTREAM_EMPTY_ERROR",
            "message": f"Merge operation {operation_id} returned {state} without error detail",
            "status": None,
            "retryable": False,
            "request_id": operation_id,
            "retry_after_seconds": None,
            "outcome_unknown": state == "UNKNOWN",
            "details": {"exception_type": "MissingMergeError"},
        }
        result = {**result, "error": error}
    message = _safe_response_text(str(error.get("message") or error.get("code") or "merge failed"))
    if error.get("code") == "INVALID_AUTO_ARCHIVE":
        action_message = ("For auto_archive omit next_task_id. Use task_outcome='complete' on a bound task. "
                          "For a taskless worker omit task_outcome.")
    text = (
        f"Merge operation {operation_id}: {state} — {message}. "
        f"{action_message or 'Do not merge manually; follow next_action.'}"
    )
    return mcp_tool_result(result, error=error, is_error=True, text=text)


# Сколько ждать терминального состояния внутри ОДНОГО вызова merge_worker.
# Это ручка ЧАСТОТЫ, а не корректности: у времени операции длинный хвост, поэтому
# любой потолок рано или поздно будет превышен. Корректность держится на том, что
# нетерминальный ответ невозможно прочитать как отказ (см. _merge_tool_result), а
# не на угаданном числе. Замер 03.08 по 31 живой операции: все дошли до терминала,
# максимум 58.3 с. 90 с покрывает их все и вдвое ниже уже работающих в этом файле
# длинных вызовов (compact_worker=120 с, spawn=180 с).
_MERGE_WAIT_SECONDS = 90.0

# Сколько ждём, когда сервер УЖЕ завёл фоновое задание на доставку исхода. Тут потолок
# низкий сознательно: за ним стоит страховка, и вызывающий ничего не теряет, уйдя в фон.
# Решение владельца 20.09.2026: мерж — синхронный тул, и только долгий уходит в фон.
# Замер по 398 операциям с 06.09: 326 (82%) укладываются в 10 с, 374 (94%) — в 90 с,
# хвост уходит за 40 минут, поэтому ждать «до конца» нельзя ни при каком потолке.
# 21.09 потолок поднят с 10 до 60 с: гейт мутации (#V-607) прогоняет изменённые
# тесты ещё раз на откаченных исходниках, и на трёх реальных диффах это 14–17 с
# чистого pytest плюс архив и запуск процесса. На прежних 10 с те самые 82%
# мержей ушли бы в фон, а каждое пробуждение стоит целого хода агента (≈$1.6);
# лишние секунды ожидания внутри вызова не стоят ничего.
_MERGE_SYNC_WAIT_SECONDS = 60.0


async def _cancel_completion_job(job_id: str) -> bool:
    """Снять фоновое задание, чей исход уже отдан синхронно. Провал не ломает вызов.

    Не снять его — значит разбудить агента сообщением, которое он уже прочитал в ответе
    тула: лишний ход, а не потеря данных, поэтому ошибка здесь не поднимается.
    """
    try:
        await _api("DELETE", f"/api/bg/jobs/{job_id}")
        return True
    except Exception as exc:  # noqa: BLE001 — исход мержа важнее судьбы страховочного задания
        logger.info(f"merge_worker: completion job {job_id} not cancelled: {err_text(exc)}")
        return False


async def _await_merge_terminal(
    operation_id: str, result: dict[str, Any], budget: float | None = None,
) -> dict[str, Any]:
    """Дождаться терминального состояния, чтобы один вызов давал один ответ.

    Прежний бюджет был 2 с (0.0+0.5+1.5), а 9 операций из 31 (29%) шли дольше —
    вызывающий получал RUNNING на РАБОТАЮЩЕМ мерже и рапортовал провал.
    """
    # Значение по умолчанию берём в момент ВЫЗОВА: константа в сигнатуре связывается при
    # импорте, и тест, подменяющий потолок, молча получил бы старое число.
    budget = _MERGE_WAIT_SECONDS if budget is None else budget
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    delay = 0.2
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return result
        try:
            async with asyncio.timeout(remaining):
                recovered = await _recover_merge_status(operation_id)
        except asyncio.TimeoutError:
            return result
        if recovered is not None:
            result = recovered
            if result.get("operation_state") not in {"PENDING", "RUNNING"}:
                return result
        remaining = deadline - loop.time()
        if remaining <= 0:
            return result
        await asyncio.sleep(min(delay, remaining))
        delay = min(delay * 1.5, 2.0)


async def _recover_merge_status(operation_id: str) -> dict[str, Any] | None:
    try:
        payload = await _api("GET", f"/api/merge-operations/{operation_id}")
    except ApiToolError as lookup_error:
        if isinstance(lookup_error.result, dict):
            return lookup_error.result
        return None
    return _merge_payload_result(payload)


@mcp.tool()
async def merge_worker(
    name: str,
    target: str = "",
    next_task_id: str = "",
    operation_id: str = "",
    waive_diff_budget: bool = False,
    task_outcome: str = "",
    expected_head: str = "",
    acceptance_note: str = "",
    task_id: str = "",
    verbose: bool = False,
    auto_archive: bool = False,
) -> CallToolResult:
    """Durably squash a worker branch; waits for outcome. A slow STILL RUNNING result supplies a background wake: end the turn or do independent work, do not poll. Follow receipt recovery instructions; FAILED/PARTIAL/UNKNOWN require investigation. operation_id resumes only an accepted operation with its original payload (never reuse after commit_point=NOT_REACHED); branch drift is refused and needs a new operation. Before new work inspect worker_wip and pass its exact expected_head plus acceptance_note (acceptance decision and reason for absent model review); no separate attestation required. Verify the landed target afterward. The default receipt is compact; verbose=true returns full gate output and durable detail. Acceptance needs a full 40-character SHA and a meaningful note of at least 15 characters. waive_diff_budget is orchestrator-only and recorded in the result. task_outcome selects complete/continue; next_task_id preserves lifecycle handoff. auto_archive=True archives the worker post-commit strictly on SUCCEEDED (rejected with next_task_id or task_outcome='continue'; non-fatal if archive fails). Explicit task_id requires task_outcome='complete' (omit task_id to continue a bound task with task_outcome='continue'). For taskless auto_archive omit task_outcome. On a taskless adhoc branch, task_id promotes committed work before merging."""
    def render(result: dict[str, Any]) -> CallToolResult:
        return _merge_tool_result(result, verbose=True) if verbose else _merge_tool_result(result)

    task_id = task_id.strip()
    task_outcome = task_outcome.strip().lower()
    if task_id and not task_outcome:
        task_outcome = "complete"
    if waive_diff_budget and ROLE not in _ORCH_ROLES:
        return mcp_tool_result(
            result={
                "operation_state": "FAILED",
                "error": {
                    "code": "DIFF_BUDGET_WAIVE_FORBIDDEN",
                    "message": "waive_diff_budget is orchestrator-only",
                },
            },
            error=ApiToolError(
                code="DIFF_BUDGET_WAIVE_FORBIDDEN",
                message="waive_diff_budget is orchestrator-only",
            ),
            is_error=True,
            text="waive_diff_budget is orchestrator-only",
        )
    operation_id = operation_id or str(uuid.uuid4())
    merge_schema_version: int | None = None
    if task_outcome or expected_head or acceptance_note or task_id:
        try:
            capability = await _api("GET", "/api/merge-operations/capabilities")
        except ApiToolError as capability_error:
            result = _merge_local_result(
                operation_id,
                "FAILED",
                code="MERGE_API_UPGRADE_REQUIRED",
                message=(
                    "Cannot verify task-lifecycle-v2 merge support; no merge was attempted."
                ),
                retryable=False,
                outcome_unknown=False,
                target=target,
                details={
                    "exception_type": type(capability_error).__name__,
                    **capability_error.details,
                },
            )
            return render(result)
        capabilities = (
            capability.get("capabilities", [])
            if isinstance(capability, dict) else []
        )
        if (
            not isinstance(capability, dict)
            or capability.get("merge_schema_version") != 2
            or "task-lifecycle-v2" not in capabilities
        ):
            result = _merge_local_result(
                operation_id,
                "FAILED",
                code="MERGE_API_UPGRADE_REQUIRED",
                message=(
                    "The live server does not support task-lifecycle-v2; "
                    "no merge was attempted."
                ),
                retryable=False,
                outcome_unknown=False,
                target=target,
                details={"server_capability": capability},
            )
            return render(result)
        if (expected_head or acceptance_note) and "work-review-v2" not in capabilities:
            return render(_merge_local_result(operation_id, "FAILED", code="MERGE_API_UPGRADE_REQUIRED", message="The server cannot bind work acceptance to expected_head; reconnect after the server upgrade. No merge attempted.", retryable=False, outcome_unknown=False, target=target, details={"required_capability": "work-review-v2"}))
        merge_schema_version = 2 if task_outcome else None
    body = {
        "operation_id": operation_id,
        "name": name,
        "scope": SCOPE,
        "target": target,
        "next_task_id": next_task_id,
        "task_id": task_id,
        "waive_diff_budget": bool(waive_diff_budget),
        "waived_by": WORKER_NAME if waive_diff_budget else "",
        "completion_session_id": SESSION_ID,
    }
    if expected_head:
        body["expected_head"] = expected_head
    if acceptance_note:
        body["acceptance_note"] = acceptance_note
    if auto_archive:
        body["auto_archive"] = True
    if merge_schema_version is not None:
        body["merge_schema_version"] = merge_schema_version
        body["task_outcome"] = task_outcome
    try:
        try:
            # 60s bounded turn wait plus V-840's 42.84s observed pre-operation maximum.
            payload = await _api("POST", "/api/merge-operations", json=body, timeout=120)
            result = _merge_payload_result(payload)
        except ApiToolError as api_error:
            if isinstance(api_error.result, dict):
                result = api_error.result
            elif api_error.status in {404, 426}:
                result = _merge_local_result(
                    operation_id,
                    "FAILED",
                    code="MERGE_API_UPGRADE_REQUIRED",
                    message=(
                        "Merge operation-v1 is unavailable in the live server; "
                        "restart Orchestra before merging. No legacy merge was attempted."
                    ),
                    retryable=False,
                    outcome_unknown=False,
                    target=target,
                    details={"exception_type": type(api_error).__name__, **api_error.details},
                )
            else:
                recovered = await _recover_merge_status(operation_id)
                # 404 приходит как псевдо-FAILED с кодом OPERATION_NOT_FOUND — это «записи
                # нет», а не исход мержа. Отличать надо по КОДУ, а не по состоянию:
                # настоящий FAILED уже несёт причину (грязное дерево, конфликт), и терять
                # её ради текста транспорта нельзя — статус тут как раз подтверждён.
                recovered_error = recovered.get("error") if isinstance(recovered, dict) else None
                operation_missing = (
                    isinstance(recovered_error, dict)
                    and recovered_error.get("code") == "OPERATION_NOT_FOUND"
                )
                if recovered is not None and not operation_missing:
                    result = recovered
                else:
                    unknown = api_error.outcome_unknown
                    result = _merge_local_result(
                        operation_id,
                        "UNKNOWN" if unknown else "FAILED",
                        code="UNKNOWN_OUTCOME" if unknown else "TRANSPORT_ERROR",
                        message=(
                            f"Merge request failed and status could not be confirmed: "
                            f"{api_error.message or type(api_error).__name__}"
                        ),
                        retryable=not unknown and api_error.retryable,
                        outcome_unknown=unknown,
                        target=target,
                        details={"exception_type": type(api_error).__name__, **api_error.details},
                    )
        completion = result.get("completion") or {}
        job_id = (
            str(completion.get("job_id") or "")
            if completion.get("mode") == "background" else ""
        )
        if result.get("operation_state") in {"PENDING", "RUNNING"}:
            result = await _await_merge_terminal(
                str(result.get("operation_id") or operation_id), result,
                budget=_MERGE_SYNC_WAIT_SECONDS if job_id else _MERGE_WAIT_SECONDS,
            )
            if job_id and result.get("operation_state") not in {"PENDING", "RUNNING"}:
                if await _cancel_completion_job(job_id):
                    result.pop("completion", None)
        return render(result)
    except Exception as exc:
        result = _merge_local_result(
            operation_id,
            "UNKNOWN",
            code="UNKNOWN_OUTCOME",
            message=f"Merge result handling failed: {err_text(exc)}",
            retryable=False,
            outcome_unknown=True,
            target=target,
            details={"exception_type": type(exc).__name__},
        )
        return render(result)


@mcp.tool()
async def resolve_merge_operation(operation_id: str, reason: str) -> CallToolResult:
    """Close a PARTIAL/UNKNOWN merge operation you have already reconciled.

    This is the ONLY way to unblock merges for a worker held by such an operation.
    Reconcile FIRST (check what actually landed in the target branch), then call this
    with what you found in `reason`. The operation keeps its state as the record; only
    the block is lifted. SUCCEEDED/FAILED operations are refused — they block nothing.
    """
    body = {"reason": reason, "actor": "mcp"}
    try:
        payload = await _api(
            "POST", f"/api/merge-operations/{operation_id}/resolve", json=body,
        )
        result = _merge_payload_result(payload)
    except ApiToolError as api_error:
        if isinstance(api_error.result, dict):
            result = api_error.result
            error = result.get("error") if isinstance(result.get("error"), dict) else None
            resolution = result.get("resolution") if isinstance(result.get("resolution"), dict) else None
            if resolution is not None and result.get("operation_state") in {"PARTIAL", "UNKNOWN"}:
                if error is not None:
                    resolution = {**resolution, "previous_error": error}
                    result = {**result, "resolution": resolution}
                result.pop("error", None)
                return mcp_tool_result(
                    result,
                    text=(
                        f"Merge operation {operation_id} resolved (state stays "
                        f"{result.get('operation_state')}); merges for this worker are "
                        f"unblocked. Reason: {_safe_response_text(str(resolution.get('reason') or reason))}"
                    ),
                )
            message = str((error or {}).get("message") or api_error.message)
            return mcp_tool_result(
                result, error=error, is_error=True,
                text=f"Merge operation {operation_id} was not resolved: {message}",
            )
        if api_error.status == 404:
            # Роут живёт в памяти systemd до рестарта: старый сервер молча проигнорировал
            # бы запрос, и вызывающий решил бы, что снял блокировку.
            return mcp_tool_result(
                {"operation_id": operation_id, "resolved": False},
                error={
                    "code": "RESOLVE_API_UPGRADE_REQUIRED",
                    "message": (
                        "resolve route is unavailable in the live server; "
                        "the operation is still blocking"
                    ),
                    "status": api_error.status,
                    "retryable": False,
                    "request_id": operation_id,
                    "retry_after_seconds": None,
                    "outcome_unknown": False,
                    "details": {"method": "POST", "path": api_error.details.get("path", "")},
                },
                is_error=True,
                text=(
                    f"This Orchestra server cannot resolve merge operations yet "
                    f"(no /api/merge-operations/{{id}}/resolve route). Operation "
                    f"{operation_id} is still blocking; a server restart is required."
                ),
            )
        raise
    resolution = result.get("resolution") if isinstance(result.get("resolution"), dict) else {}
    state = str(result.get("operation_state") or "?")
    return mcp_tool_result(
        result,
        text=(
            f"Merge operation {operation_id} resolved (state stays {state}); merges for "
            f"this worker are unblocked. Reason: {_safe_response_text(str(resolution.get('reason') or reason))}"
        ),
    )


@mcp.tool()
async def bind_worker_task(name: str, task_id: str) -> str:
    """Bind an existing scoped task to your taskless worker, including a running worker with commits and dirty WIP. Preserves branch, HEAD, files and status; creates no task and sends no message. Repeat the same assignment safely. Refuses foreign scope/parent, another task or owner, reservations and pending branch switches. Links the current unmerged commits whose headers reference this task; later commits are linked at merge."""
    result = await _api(
        "POST", f"/api/sessions/{name}/bind-task",
        json={"scope": SCOPE, "task_id": task_id},
    )
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def switch_worker_branch(
    name: str,
    task_id: str,
    from_ref: str = "",
    force: bool = False,
    promote_current: bool = False,
    owned_dirs: str = "",
    complete_previous: bool = False,
    acceptance_note: str = "",
) -> str:
    """After merge, switch worker to a new branch for a new task.
    from_ref — optional local base override; empty uses the worker's persisted base.
    force=True explicitly discards committed content not verified in the base.
    promote_current=True preserves and assigns committed taskless adhoc work.
    owned_dirs — optional JSON array replacing the worker's ownership on a new task;
    omitted or [] clears it.
    A clean worker with nothing unmerged is released from its previous task, which
    returns to the queue; complete_previous=True closes it as done instead and requires
    acceptance_note (why it is done).
    Worker must be idle with clean working tree. Repeat the same task_id after its binding
    was released (for example after PARTIAL) to reopen the task run on the existing branch."""
    payload = {
        "scope": SCOPE,
        "task_id": task_id,
        "from_ref": from_ref,
        "force": force,
        "promote_current": promote_current,
    }
    if complete_previous or acceptance_note:
        payload["complete_previous"] = complete_previous
        payload["acceptance_note"] = acceptance_note
    if owned_dirs:
        try:
            parsed_owned_dirs = json.loads(owned_dirs)
        except (TypeError, ValueError) as error:
            return f"Switch failed: owned_dirs is not valid JSON: {error}"
        if not isinstance(parsed_owned_dirs, list):
            return "Switch failed: owned_dirs must be a JSON array"
        payload["owned_dirs"] = parsed_owned_dirs
    result = await _api("POST", f"/api/sessions/{name}/switch-branch",
                        json=payload)
    if isinstance(result, dict) and result.get("error"):
        return f"Switch failed: {result['error']}"
    if (
        isinstance(result, dict)
        and result.get("ok")
        and result.get("state") == "promoted_current_work"
    ):
        return f"Promoted current work to branch {result.get('branch', '?')}"
    if (
        isinstance(result, dict)
        and result.get("ok")
        and result.get("state") == "lifecycle_repaired"
    ):
        return f"Repaired lifecycle binding on branch {result.get('branch', '?')}"
    if (
        isinstance(result, dict)
        and result.get("ok")
        and result.get("state") == "task_run_reopened"
    ):
        return (
            f"Reopened the task run for existing branch {result.get('branch', '?')}"
        )
    if (
        isinstance(result, dict)
        and result.get("ok")
        and result.get("state") == "already_current"
    ):
        return (
            f"No-op: worker is already on healthy branch {result.get('branch', '?')}"
        )
    if isinstance(result, dict) and result.get("ok"):
        task_status = result.get("task_status") if isinstance(result.get("task_status"), dict) else {}
        previous = "; ".join(
            f"previous task {item.get('task')} {item.get('outcome')}"
            for item in task_status.get("previous_tasks") or []
            if isinstance(item, dict)
        )
        return f"Switched to branch {result.get('branch', '?')}" + (f"; {previous}" if previous else "")
    if isinstance(result, dict) and result.get("conflicts"):
        return f"Merge conflict with base branch on: {', '.join(result['conflicts'])}"
    return f"Switch result: {result}"


@mcp.tool()
async def check_conflict(worker_a: str, worker_b: str) -> str:
    """Dry-run: would merging these two workers' branches conflict? Both must have committed work.
    Use to decide merge order or whether two parallel workers collided. No changes made."""
    result = await _api("POST", "/api/sessions/check-conflict",
                        json={"scope": SCOPE, "worker_a": worker_a, "worker_b": worker_b})
    if isinstance(result, dict) and result.get("error"):
        return f"Check failed: {result['error']}"
    if isinstance(result, dict) and result.get("ok"):
        conflicts = result.get("conflicts", [])
        if conflicts:
            return f"⚠️ {worker_a} and {worker_b} would CONFLICT in: {', '.join(conflicts)}"
        return f"✅ No conflict between {worker_a} and {worker_b} — safe to merge both"
    return f"Cannot simulate: {result.get('error', 'unknown') if isinstance(result, dict) else result}"


@mcp.tool()
async def worker_wip(name: str, base_ref: str = "") -> str:
    """Show a worker's WIP: uncommitted files + unmerged commits. Call before resuming to see what's left.
    Empty base_ref uses the worker's persisted base branch."""
    result = await _api("GET", f"/api/sessions/{name}/wip",
                        params={"scope": SCOPE, "base_ref": base_ref})
    if isinstance(result, dict) and result.get("error"):
        return _present_bounded_output(
            f"WIP check failed: {result['error']}" + (
                "\nMerge readiness: " + json.dumps(result["readiness"]) if result.get("readiness") else ""
            )
        )
    if not isinstance(result, dict):
        return _present_bounded_output(f"WIP result: {result}")
    uncommitted = result.get("uncommitted", [])
    unmerged = result.get("unmerged_commits", [])
    changed_files = result.get("changed_files", [])
    ctx = result.get("context_pct", 0)
    status = result.get("status", "?")
    lifecycle = result.get("lifecycle_status")
    lifecycle_line = ""
    if isinstance(lifecycle, dict):
        repair = lifecycle.get("repair") or {}
        lifecycle_line = (
            f"QUARANTINED {lifecycle.get('code', 'LIFECYCLE_BLOCKED')}: "
            f"{lifecycle.get('message', '')}\n"
            f"Repair: {repair.get('call', '')}\n"
        )
    effective_base = result.get("base_ref") or base_ref or "persisted base"
    ctx_str = f" | ctx:{ctx}% | {status}" if ctx else f" | {status}"
    review_summary = result.get("review")
    if result.get("readiness"):
        lifecycle_line += "Merge readiness: " + json.dumps(result["readiness"]) + "\n"
    preview_header = lifecycle_line
    if isinstance(review_summary, dict):
        acceptance_line = (
            f"Accept exact expected_head={result.get('worker_head') or ''} with an acceptance_note.\n"
        )
        lifecycle_line += "Work review (advisory; not a merge permit): " + json.dumps(review_summary, ensure_ascii=False) + "\n"
        lifecycle_line += acceptance_line
        preview_header += acceptance_line
    if not uncommitted and not unmerged:
        header = f"'{name}'{ctx_str}: clean — no uncommitted changes, no unmerged commits (vs {effective_base})"
        return _present_bounded_output(lifecycle_line + header, preview_header=preview_header + header)
    header = f"WIP for '{name}'{ctx_str} (vs {effective_base}):"
    parts = [lifecycle_line + header]
    if uncommitted:
        parts.append(f"  Uncommitted ({len(uncommitted)}): " + ", ".join(uncommitted[:20]))
    if unmerged:
        parts.append(f"  Unmerged commits ({len(unmerged)}):")
        parts.extend(f"    - {s}" for s in unmerged[:20])
    if changed_files:
        insertions = result.get("insertions", 0)
        deletions = result.get("deletions", 0)
        parts.append(f"  Changed files ({len(changed_files)}): +{insertions} -{deletions}")
        for file in changed_files[:10]:
            path = file.get("path", "?")
            if file.get("binary"):
                suffix = " (binary)"
            elif file.get("insertions") is None or file.get("deletions") is None:
                suffix = ""
            else:
                suffix = f" (+{file['insertions']} -{file['deletions']})"
            parts.append(f"    {path}{suffix}")
        remaining = len(changed_files) - 10
        if remaining > 0:
            noun = (
                "файл" if remaining % 10 == 1 and remaining % 100 != 11
                else "файла" if 2 <= remaining % 10 <= 4 and not 12 <= remaining % 100 <= 14
                else "файлов"
            )
            parts.append(f"    ...и ещё {remaining} {noun}")
    return _present_bounded_output("\n".join(parts), preview_header=preview_header + header)


async def _post_verification(payload: dict):
    # Receipt replay is specific to the current assignment and clean commit.
    # Keep this recovery separate from the generic keyed mutation retry loop.
    httpx = _httpx()
    disconnects = (*_keyed_post_send_retry_errors(), httpx.ReadTimeout, httpx.WriteTimeout)
    for attempt in range(2):
        try:
            return await _api("POST", _VERIFICATION_PATH, json=payload)
        except disconnects as exc:
            error = _transport_error("POST", _VERIFICATION_PATH, exc, uuid.uuid4().hex)
        except ApiToolError as exc:
            if exc.status is not None or exc.code not in {"transport_timeout", "transport_error", "connect_error"}:
                raise
            if not attempt and (exc.details.get("request_not_sent") or exc.code == "connect_error"
                                or (exc.code == "transport_error" and not exc.outcome_unknown)):
                raise
            error = exc
        if attempt:
            raise replace(
                error, outcome_unknown=True, retryable=False,
                message=f"{error.message} Verification outcome unknown. Repeat the same verify_task call "
                        "on the same clean commit. It is idempotent and retrieves any pending operation_id "
                        "without creating a duplicate.",
            ) from error
        await asyncio.sleep(_retry_backoff_delay_s(0, _RETRY_BASE_DELAY_S))


@mcp.tool()
async def verify_task(worker: str = "", operation_id: str = "", submit: bool = False) -> str:
    """Check your current clean commit, or a direct child's commit as its orchestrator.

    Default checks are advisory. Only the parent can submit a candidate for gate
    evidence. The server selects the assignment and command. A pending operation
    wakes you on completion. Read it with operation_id alone. Do not poll.

    For inconclusive timeout or snapshot_failed only, retry once with
    operation_id="retry:<original id>" and the same worker and submit arguments.
    For a gate retry the parent supplies worker="<child>" and submit=True.
    """
    payload = {"worker": worker, "submit": submit}
    if operation_id.startswith("retry:"):
        retry_of = operation_id.removeprefix("retry:")
        if not re.fullmatch("[a-f0-9]{32}", retry_of):
            raise ToolError("Retry verification with retry:<original operation_id>.")
        payload["retry_of"] = retry_of
    elif operation_id:
        if worker or submit or not re.fullmatch("[a-f0-9]{32}", operation_id):
            raise ToolError("Read verification with a valid operation_id alone.")
        result = await _api("GET", f"{_VERIFICATION_PATH}/{operation_id}")
        return json.dumps(result, sort_keys=True)
    return json.dumps(await _post_verification(payload), sort_keys=True)


@mcp.tool()
async def acquire_test_lock(reason: str = "") -> str:
    """Занять эксклюзивный лок проекта на полный прогон тестов (весь сьют).
    Нужен только для полного прогона и только после согласия PM; узкие тесты этапа идут без лока.
    Если лок у другого агента, ответ назовёт его — тогда полный сьют не запускай, подожди и повтори.
    После прогона обязательно освободи лок через release_test_lock()."""
    lock = await _api("POST", "/api/test-lock/acquire", json={
        "scope": SCOPE, "holder": WORKER_NAME, "holder_session_id": SESSION_ID,
        "reason": reason,
    })
    if not lock.get("acquired"):
        return (f"Test lock BUSY: '{lock.get('holder')}' holds it. Skip the full suite; "
                "retry later or agree on the order through PM.")
    return (f"Test lock ACQUIRED by '{WORKER_NAME}' ({reason or 'no reason given'}). "
            "Release it right after the run.")


@mcp.tool()
async def release_test_lock() -> str:
    """Снять твой лок полного прогона тестов. Вызывай сразу, как полный прогон закончился."""
    outcome = await _api("POST", "/api/test-lock/release", json={
        "scope": SCOPE, "holder": WORKER_NAME, "holder_session_id": SESSION_ID,
    })
    if outcome.get("released"):
        return "Test lock released; the full suite is open to others now."
    return "Nothing released: the test lock is not yours or is already free."


@mcp.tool()
async def test_lock_status() -> str:
    """Показать, свободен ли лок полного прогона тестов проекта и кто его держит."""
    lock = await _api("GET", "/api/test-lock", params={"scope": SCOPE})
    if not lock.get("held"):
        return "Test lock is FREE: nobody runs the full suite now."
    return (f"Test lock HELD by '{lock.get('holder')}' since {lock.get('acquired_at')}; "
            f"reason: {lock.get('reason') or 'none given'}.")


@mcp.tool()
async def report_bug(title: str, description: str, request_key: str = "") -> str:
    """Report an Orchestra platform bug immediately without approval. description must include: exact file:line/function/commit; verbatim error, stop_reason or HTTP/tool status; exception class (N/A only without an exception); reproduction command/steps; checks and excluded causes; turns/tokens/cost/counts or N/A; model/runtime/version/project. Empty exception strings still require the class. Missing trace means incomplete report. Project-code bugs go to their task evidence and orchestrator instead. Optional request_key deduplicates retries on ambiguous outcomes."""
    key = request_key.strip() or uuid.uuid4().hex
    try:
        r = await _api(
            "POST",
            "/api/report_bug",
            json={
                "title": title,
                "description": description,
                "reporter": WORKER_NAME,
                "scope": SCOPE,
                "request_key": key,
            },
            request_id=key,
            idempotency_key=key,
        )
    except ApiToolError as error:
        if error.outcome_unknown:
            error.details = {**error.details, "request_key": key}
            error.result = {
                "request_key": key,
                "next_action": {
                    "code": "REPEAT_REPORT_BUG_SAME_KEY",
                    "request_key": key,
                    "message": (
                        "Repeat the same report_bug call with this request_key and "
                        "identical inputs; it returns the existing bug record without a duplicate."
                    ),
                },
            }
            error.message = (
                f"{error.message}; repeat report_bug with request_key={key} "
                "and the same inputs"
            )
        raise
    return r.get("result", f"Bug reported: {title}")


@mcp.tool()
async def update_worker_description(name: str, description: str) -> str:
    """Update a worker's description. Use to set/change the role description shown in list_agents."""
    result = await _api("POST", f"/api/sessions/{name}/description", json={"description": description, "scope": SCOPE})
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return f"Description updated for '{name}'"


@mcp.tool()
async def set_worker_owned_dirs(name: str, owned_dirs: list[str] | str | None = None) -> str:
    """Update an idle worker's advisory work areas without changing task or branch. Supply owned_dirs as a native array of strings (legacy JSON strings accepted); [] clears it. Overlaps are allowed; coordinate edits. Running/waiting workers are refused. Stored dirs and the prompt block update together for the next turn. For a new task use switch_worker_branch."""
    if owned_dirs is None:
        return "Ownership unchanged. Supply owned_dirs to replace it; [] clears ownership."
    parsed = _owned_dirs_array(owned_dirs)
    result = await _api("POST", f"/api/sessions/{name}/owned-dirs",
                        json={"scope": SCOPE, "owned_dirs": parsed})
    if isinstance(result, dict) and result.get("error"):
        return f"Ownership change failed: {result['error']}"
    if isinstance(result, dict) and result.get("ok"):
        applied = result.get("owned_dirs") or []
        if not applied:
            return f"Ownership removed from '{name}' — it now owns no directories"
        return f"'{name}' now owns: {', '.join(applied)}"
    return f"Ownership result: {result}"


@mcp.tool()
async def get_worker_info(name: str, scope: str = "") -> str:
    """Get full worker info including system_prompt, description, model, status, context, task_id. Optional scope (Orchestra-orchestrator only)."""
    target_scope = (scope or "").strip() or SCOPE
    result = await _api("GET", f"/api/sessions/{name}", params={"scope": target_scope})
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    if isinstance(result, dict):
        result["cache_status"] = _cache_pill(result)  # 🔥 hot Nm / 🟡 warm / 🧊 cold
    return json.dumps(result, ensure_ascii=False)


# Статусы, которыми владеет платформа: их ставит spawn/send/merge/archive, а не агент.
# Ручной `done` закрывал живые задачи и задачи чужих воркеров — это и есть забывчивость,
# которую #248 убирает. Человек и YouGile правят статус своим контуром, мимо этих тулов.
_PLATFORM_OWNED_STATUSES = frozenset({"in_progress", "done"})


def _reject_lifecycle_status(status: str, tool: str) -> None:
    if status.strip().lower() in _PLATFORM_OWNED_STATUSES:
        raise ApiToolError(
            code="lifecycle_platform_owned",
            message=(
                f"{tool}: status '{status}' is owned by the platform — it is set by "
                "spawn/send, merge_worker(task_outcome=...) and archive. Merge with "
                "task_outcome='complete' to close a task."
            ),
            status=409,
        )


@mcp.tool()
async def complete_task(task_id: str, outcome: Literal["reported", "verified", "abandoned", "superseded"],
                        evidence_id: str, request_key: str, expected_revision: str | None = None) -> dict:
    """Accept your child's non-merge result without stopping or archiving the worker.
    Use task_get's active task_run_id for reported, abandoned or superseded.
    To report after an edit, review task_get and pass its task_revision as expected_revision.
    Use merge_worker for unintegrated commits.
    Preserved workflow candidate IDs support reported only, including after archive.
    For verified use the accepted verification operation ID as evidence_id. Retry with the identical key and arguments.
    """
    from app.task_refs import parse_task_ref

    if ROLE not in WORKFLOW_ROLES:
        raise ApiToolError(code="tool_not_allowed", message="parent role required", status=403)
    try:
        ref = parse_task_ref(task_id).key
    except ValueError as exc:
        raise ApiToolError(code="invalid_argument", message="invalid task ID") from exc
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_key):
        raise ApiToolError(code="invalid_argument", message="invalid completion request key")
    body = {"outcome": outcome, "evidence_id": evidence_id, "request_key": request_key}
    if expected_revision is not None:
        body["expected_revision"] = expected_revision
    result = await _api("POST", f"/api/tm/tasks/{ref}/complete", idempotency_key=request_key, json=body)
    if not isinstance(result, dict):
        raise ApiToolError(code="invalid_response", message="retry with the same key and arguments")
    return result


@mcp.tool()
async def task_create(title: str, project: str = "", price: int = 0,
                      description: str = "", assignee: str = "",
                      status: str = "new", priority: int = 2,
                      acceptance_command: str = "",
                      acceptance_manifest: list[str] | None = None,
                      acceptance_required: bool = False,
                      request_key: str = "", accept_criterion: str = "",
                      accept_command: str = "", accept_env: str = "") -> str:
    """Create a new task. Returns task number and details.
    project: registered project scope or id; omitted uses the caller's mapped scope.
    price in exact currency units (e.g. 20000 = 20 000). 0 is valid (no price).
    priority: 0=critical, 1=high, 2=medium (default), 3=low.
    status: lifecycle statuses (in_progress/done) are platform-owned and rejected.
    request_key: optional idempotency key, 1-128 chars of A-Z a-z 0-9 . _ : -; any short readable key is fine.
    The key is scoped to the project: the same key with the same inputs returns the existing task,
    the same key with different inputs is refused, so use a new key for each distinct task.
    On an ambiguous outcome, repeat the same call with the same request_key and inputs."""
    _reject_lifecycle_status(status, "task_create")
    request_key = request_key.strip() or uuid.uuid4().hex
    command = _acceptance_command_from_caller(acceptance_command)
    payload = {
        "title": title, "price": price,
        "description": description, "assignee": assignee, "status": status,
        "scope": SCOPE, "priority": priority,
        "acceptance_command": command,
    }
    payload.update(_goal_fields(accept_criterion, accept_command, accept_env, acceptance_command))
    if ROLE in _ORCH_ROLES and (acceptance_manifest or acceptance_required):
        payload["acceptance_manifest"] = list(acceptance_manifest or [])
        payload["acceptance_required"] = bool(acceptance_required)
    if project:
        payload["project"] = project
    try:
        result = await _api(
            "POST",
            "/api/tm/tasks",
            json=payload,
            request_id=request_key,
            idempotency_key=request_key,
        )
    except ApiToolError as error:
        if error.outcome_unknown:
            error.details = {**error.details, "request_key": request_key}
            error.result = {
                "request_key": request_key,
                "next_action": {
                    "code": "REPEAT_TASK_CREATE_SAME_KEY",
                    "request_key": request_key,
                    "message": (
                        "Repeat the same task_create call with this request_key and "
                        "identical inputs; it returns the existing task without a duplicate."
                    ),
                },
            }
            error.message = (
                f"{error.message}; repeat task_create with request_key={request_key} "
                "and the same inputs"
            )
        raise
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    if isinstance(result, dict):
        result = dict(result)
        result.setdefault("description", description)
        result.setdefault("assignee", assignee)
        result.setdefault("priority", priority)
        result.setdefault("task_id", result.get("id"))
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def task_update(par: str, title: str = "", description: str = "",
                      price: int = -1, status: str = "",
                      assignee: str = "", priority: int = -1,
                      project: str = "", acceptance_command: str = "",
                      acceptance_manifest: list[str] | None = None,
                      acceptance_required: bool | None = None,
                      clear_acceptance_command: bool = False,
                      clear_acceptance_oracle: bool = False,
                      tags: list[str] | None = None, accept_criterion: str = "",
                      accept_command: str = "", accept_env: str = "",
                      accept_action: str = "", expected_revision: str = "", rebase_base: str = "") -> str:
    """Update an existing task. Only provided fields are changed.
    par: '42' or 'PAR-42' (legacy). price in exact currency units (-1 = don't change, 0 = set to zero).
    Empty string = don't change for text fields. priority: 0-3 or -1=don't change.
    acceptance_command is orchestrator-only; empty means don't change.
    clear_acceptance_command=true explicitly clears it.
    For v2 use a standalone parent accept_action="clear" or "rebase_base" with
    expected_revision from task_get.task_revision. For rebase_base also supply
    rebase_base as a full commit ID on the assigned target branch.
    project: explicit project returned by task_list; omitted uses the caller's mapped scope.
    tags: project tags from your own project's catalog (`<scope>/.orchestra/projects.yaml`);
    replaces the task's tags, so pass the full list. A task may carry several tags or
    none. An unknown tag, or a tag from another project's own catalog, is rejected.
    status: lifecycle statuses (in_progress/done) are platform-owned and rejected."""
    _reject_lifecycle_status(status, "task_update")
    body = _goal_fields(accept_criterion, accept_command, accept_env, acceptance_command)
    if accept_action or expected_revision or rebase_base:
        if ROLE not in _ORCH_ROLES:
            raise ApiToolError(code="forbidden", status=403, message="acceptance is orchestrator-only")
        body.update(accept_action=accept_action, expected_revision=expected_revision, rebase_base=rebase_base)
    if body and (clear_acceptance_command or clear_acceptance_oracle):
        raise ApiToolError(code="invalid_argument", message="cannot set and clear a goal together")
    if title:
        body["title"] = title
    if description:
        body["description"] = description
    if price >= 0:
        body["price"] = price
    if status:
        body["status"] = status
    if assignee:
        body["assignee"] = assignee
    if 0 <= priority <= 3:
        body["priority"] = priority
    command = _acceptance_command_from_caller(acceptance_command)
    if (clear_acceptance_command or clear_acceptance_oracle) and command:
        return "Error: acceptance_command and clear_acceptance_command are mutually exclusive"
    if ROLE in _ORCH_ROLES:
        if command:
            body["acceptance_command"] = command
        elif clear_acceptance_command:
            body["clear_acceptance_command"] = True
        if clear_acceptance_oracle:
            body["clear_acceptance_oracle"] = True
        else:
            if acceptance_manifest is not None:
                body["acceptance_manifest"] = list(acceptance_manifest)
            if acceptance_required is not None:
                body["acceptance_required"] = bool(acceptance_required)
    if tags is not None:
        body["tags"] = [str(tag) for tag in tags]
    if not body:
        return "Nothing to update"
    params = {"project": project} if project else ({"scope": SCOPE} if SCOPE else None)
    result = await _api("PUT", f"/api/tm/tasks/{par}", json=body, params=params)
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def task_list(project: str = "", status: str = "",
                    assignee: str = "", tags: str = "") -> str:
    """List tasks with optional filters. Returns summary per task.

    project/tags accept project tags from your own project's catalog
    (`<scope>/.orchestra/projects.yaml`); a tag covers the whole project, including
    task numbers inherited from another machine. A tag from another project's own
    catalog is rejected. Each task carries `source`: `#161` and `#161 · ноутбук`
    are different tasks.
    tags: comma-separated, matches any of them."""
    params = {}
    if tags.strip():
        params["tags"] = tags.strip()
        # V-621: scope едет вместе с tags — сервер проверяет каждый тег по
        # собственному каталогу вызывающего, а не по слитому виду всей платформы.
        if SCOPE:
            params["scope"] = SCOPE
    elif project:
        params["project"] = project
    elif SCOPE:
        params["scope"] = SCOPE
    if status:
        params["status"] = status
    if assignee:
        params["assignee"] = assignee
    result = await _api("GET", "/api/tm/tasks", params=params)
    if isinstance(result, dict) and result.get("error"):
        return _present_bounded_output(f"Error: {result['error']}")
    return _present_bounded_output(json.dumps(result, ensure_ascii=False))


@mcp.tool()
async def task_get(par: str, project: str = "") -> str:
    """Get task details. project overrides scope and should come from task_list output."""
    params = {"project": project} if project else ({"scope": SCOPE} if SCOPE else None)
    result = await _api("GET", f"/api/tm/tasks/{par}", params=params)
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def workflow_run(description: str = "", script: str = "", script_path: str = "",
                       args: dict | str | None = None, cwd: str = "",
                       timeout_s: int = 3600, max_workers: int = 8, workflow: str = "") -> dict:
    """Supply exactly one of workflow="council", inline Python script or project script_path.
    Council args require mode A/B/C, brief and 2–4 distinct-family models. Optional repo_path,
    hybrid (C audit only) and synthesizer_seat (zero-based, default -1). Python supports top-level await.

    See skill orchestra-workflow. Returns run_id, bg_job_id and results_path. Parent wakes on
    completion; cancel with bg_cancel(job_id=bg_job_id). No nested workflows or model fallback.
    """
    try:
        validate_workflow_source(workflow, script, script_path)
    except ValueError as error:
        raise ApiToolError(code="invalid_argument", message=str(error), status=400) from error
    if workflow and not description:
        description = "Council review"
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError as error:
            raise ApiToolError(code="invalid_argument", message="args must be a JSON object") from error
    if args is not None and not isinstance(args, dict):
        raise ApiToolError(code="invalid_argument", message="args must be a JSON object")
    return await _api("POST", "/api/workflows/run", json={
        "description": description, "script": script, "script_path": script_path, "workflow": workflow,
        "args": args or {}, "cwd": cwd, "timeout_s": timeout_s, "max_workers": max_workers,
    })


@mcp.tool()
async def bg_create(type: str, message: str = "", target: str = "",
                    delay_seconds: int = 0, path: str = "", pattern: str = "",
                    command: str = "", host: str = "", cron_expr: str = "",
                    interval_seconds: int = 60,
                    timeout_seconds: int = 3600,
                    command_timeout_seconds: int | None = None,
                    progress_command: str = "", progress_from_output: bool = False,
                    progress_interval_seconds: int = 5,
                    request_key: str = "") -> str:
    """Create a durable job and wake its target on trigger; survives hibernate. Returns a job receipt, not command completion. Types: run executes command (optional host); timer uses delay_seconds; file watches path for regex pattern; command checks command output for pattern every interval_seconds; ssh streams host command for pattern; cron uses 5-field UTC cron_expr; cron_command runs on cron_expr and wakes for matching completed output; each run defaults to a 600 s timeout (override via command_timeout_seconds, 1-3600). cron types recur, skip missed downtime fires without backfill. target defaults to caller. timeout_seconds defaults to 3600, max 86400; 0 means no expiry only for file/command/ssh/cron/cron_command. request_key: optional idempotency key (<=128 chars) — on an ambiguous outcome, repeat with the same request_key and inputs to return the existing job without duplicating. Progress (run only; the model starts it once and is not woken per sample): set progress_command (a short read-only command run every progress_interval_seconds, min 5, 10 s limit, same host/cwd/limits as the run) or progress_from_output=True (read the run's own output). Each sample is one JSON object, either the last stdout line or a line `ORCHESTRA_PROGRESS {json}`: {"status":"running|paused|waiting|done|error","label":"text","completed":N,"total":N,"unit":"MB","percent":0-100,"rate":N per second,"eta_seconds":N}; every field is optional, send only what is really known (no guessed total or ETA). The dashboard job card shows percent, rate, approximate ETA and freshness; only job completion or failure wakes the target."""
    config = {}
    if type == "timer":
        config = {"delay_seconds": delay_seconds}
    elif type == "file":
        config = {"path": path, "pattern": pattern}
    elif type == "command":
        config = {"command": command, "pattern": pattern, "interval_seconds": interval_seconds}
    elif type == "ssh":
        config = {"command": command, "host": host, "pattern": pattern}
    elif type == "run":
        config = {"command": command, "host": host} if host else {"command": command}
        if progress_command or progress_from_output:
            progress = {"mode": "command" if progress_command else "output",
                        "interval_seconds": progress_interval_seconds}
            if progress_command:
                progress["command"] = progress_command
            config["progress"] = progress
    elif type == "cron":
        config = {"cron_expr": cron_expr}
    elif type == "cron_command":
        config = {
            "cron_expr": cron_expr,
            "command": command,
            "pattern": pattern,
        }
        if command_timeout_seconds is not None:
            config["command_timeout_seconds"] = command_timeout_seconds
    key = request_key.strip() or uuid.uuid4().hex
    target_name = target or WORKER_NAME
    try:
        result = await _api(
            "POST",
            "/api/bg/jobs",
            json={
                "type": type, "config": config, "message": message,
                "target_name": target_name, "target_scope": SCOPE,
                "timeout_seconds": timeout_seconds, "created_by": WORKER_NAME,
                "request_key": key,
            },
            request_id=key,
            idempotency_key=key,
        )
    except ApiToolError as error:
        if error.status == 400 and error.message == "pattern is required":
            error.details["hint"] = 'Supply a watcher pattern or use type="run" with command for one execution.'
        if error.outcome_unknown:
            error.details = {**error.details, "request_key": key}
            error.result = {
                "request_key": key,
                "next_action": {
                    "code": "REPEAT_BG_CREATE_SAME_KEY",
                    "request_key": key,
                    "message": (
                        "Repeat the same bg_create call with this request_key and "
                        "identical inputs; it returns the existing job without a duplicate."
                    ),
                },
            }
            error.message = (
                f"{error.message}; repeat bg_create with request_key={key} "
                "and the same inputs"
            )
        raise
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    receipt = {
        "id": result.get("id", "?"),
        "type": result.get("type", type),
        "status": result.get("status", "active"),
        "target_name": result.get("target_name", target_name),
        "target_scope": result.get("target_scope", SCOPE),
        "config": result.get("config", config),
        "timeout_seconds": result.get("timeout_seconds"),
        "expires_at": result.get("expires_at"),
        "trigger_at": result.get("trigger_at"),
    }
    if result.get("deduplicated"):
        receipt["deduplicated"] = True
    return f"Background job created: {json.dumps(receipt, ensure_ascii=False, sort_keys=True)}"


@mcp.tool()
async def bg_list() -> str:
    """List active background jobs in your project."""
    from app import bg_progress

    jobs = await _api("GET", "/api/bg/jobs", params={"scope": SCOPE})
    if not isinstance(jobs, list):
        raise ApiToolError(
            code="invalid_response",
            message="Background job API returned a non-list response",
            status=200,
            details={"response_type": type(jobs).__name__},
        )
    if not jobs:
        return "No background jobs"
    icons = {
        "timer": "⏰", "file": "📄", "command": "🖥️", "ssh": "🔗",
        "run": "🚀", "cron": "🔁", "cron_command": "🔎",
        "merge": "🔀",
    }

    def _when(job: dict) -> str:
        """Когда сработает — в абсолютном виде и «через сколько».

        Раньше тул печатал только id, статус, адресата и 60 символов сообщения. Понять
        «что этот джоб делает и когда» по такой строке нельзя, поэтому агенты шли читать
        `bg_jobs` напрямую в боевой БД (21.08, seedon-orchestrator). Все поля ниже API
        отдавал и тогда — их просто выбрасывали.
        """
        raw = job.get("trigger_at")
        if not raw:
            return ""
        try:
            moment = datetime.fromisoformat(str(raw))
        except ValueError:
            return str(raw)[:16]
        left = moment - datetime.now(moment.tzinfo)
        hours = left.total_seconds() / 3600
        if hours < 0:
            near = "просрочен"
        elif hours < 48:
            near = f"через {hours:.1f} ч"
        else:
            near = f"через {hours / 24:.0f} сут"
        return f"{moment.isoformat()[:16]} ({near})"

    lines = []
    for j in jobs:
        icon = icons.get(j["type"], "❓")
        try:
            cfg = json.loads(j.get("config") or "{}")
        except (TypeError, ValueError):
            cfg = {}
        rule = cfg.get("cron_expr") or cfg.get("pattern") or ""
        if not rule and cfg.get("delay_seconds"):
            rule = f"+{int(cfg['delay_seconds']) // 3600} ч"
        head = f"{icon} **{j['id']}** | {j['type']}"
        if rule:
            head += f" `{rule}`"
        when = _when(j)
        if when:
            head += f" | {when}"
        head += f" | {j['status']} | → {j.get('target_name', '?')}"
        lines.append(head)
        command = str(cfg.get("command") or cfg.get("path") or "")
        if command:
            lines.append(f"   ⚙ {command[:110]}")
        progress_line = bg_progress.summary(cfg)
        if progress_line:
            lines.append(f"   📈 {progress_line[:180]}")
        msg = " ".join((j.get("message") or "").split())
        if msg:
            lines.append(f"   {msg[:180]}")
    return _present_bounded_output("\n".join(lines))


@mcp.tool()
async def bg_cancel(job_id: str) -> str:
    """Cancel an active background job."""
    result = await _api("DELETE", f"/api/bg/jobs/{job_id}")
    if isinstance(result, dict) and result.get("error"):
        return f"Cancel failed: {result['error']}"
    return f"Job {job_id} cancelled."


@mcp.tool()
async def set_timer(body: str, idempotency_key: str, kind: str = "follow_up", delay_seconds: float | None = None,
                    due_at: str | float | None = None, interval_seconds: float | None = None,
                    cron_expr: str = "", timezone_name: str = "UTC", max_fires: int | None = None,
                    cancel_on_sender: str = "", cancel_on_scope: str = "",
                    cancel_on_owner_reply: bool = False) -> dict:
    """Durable follow_up (max 8 active). Only *-cron on local luna can schedule."""
    idempotency_key = idempotency_key.strip()
    if not idempotency_key:
        raise ApiToolError(code="invalid_argument", message="idempotency_key must be non-empty")
    return await _api("POST","/api/timers",json={
        "recipient":WORKER_NAME,"scope":SCOPE,"body":body,"kind":kind,
        "delay_seconds":delay_seconds,"due_at":due_at,"interval_seconds":interval_seconds,
        "cron_expr":cron_expr,"timezone_name":timezone_name,"max_fires":max_fires,
        "cancel_on_sender":cancel_on_sender,"cancel_on_scope":cancel_on_scope,
        "cancel_on_owner_reply":cancel_on_owner_reply,"idempotency_key":idempotency_key})


@mcp.tool()
async def list_timers() -> list[dict[str, Any]]:
    """Inspect this agent's durable timers and their fire/cancellation state."""
    return await _api("GET","/api/timers",params={"recipient":WORKER_NAME,"scope":SCOPE})


@mcp.tool()
async def cancel_timer(timer_id: str) -> dict:
    """Cancel one of this agent's active timers."""
    return await _api("POST",f"/api/timers/{quote(timer_id,safe='')}/cancel")


@mcp.tool()
async def request_approval(action: str, summary: str, payload: dict | None = None,
                           risk_level: str = "medium", context_note: str = "",
                           expires_in_seconds: float = 86400, idempotency_key: str = "") -> dict:
    """Create a deferred owner approval card. End your turn; its decision wakes you durably."""
    return await _api("POST","/api/approvals",json={
        "recipient":WORKER_NAME,"scope":SCOPE,"action":action,"summary":summary,
        "payload":payload or {},"risk_level":risk_level,"context_note":context_note,
        "expires_in_seconds":expires_in_seconds,"idempotency_key":idempotency_key})


@mcp.tool()
async def list_approvals() -> list[dict[str, Any]]:
    """Inspect this agent's deferred approval cards."""
    return await _api("GET","/api/approvals",params={"recipient":WORKER_NAME,"scope":SCOPE})


@mcp.tool()
async def cancel_approval(approval_id: str) -> dict:
    """Cancel a pending card owned by this agent."""
    return await _api("POST",f"/api/approvals/{quote(approval_id,safe='')}/cancel")


@mcp.tool()
async def outbox_list(limit: int = 100) -> list[dict[str, Any]]:
    """Inspect this agent's durable outbound queue and dispatch results."""
    return await _api("GET","/api/outbox",params={"recipient":WORKER_NAME,"scope":SCOPE,"limit":limit})


if __name__ == "__main__":
    publish_mcp_identity_canary()
    _apply_access_mode()
    logger.info(f"Orchestra MCP stdio (url={ORCHESTRA_URL}, scope={SCOPE})")
    mcp.run(transport="stdio")
