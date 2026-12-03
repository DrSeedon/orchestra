"""External stdio MCP server for Orchestra.

Runs as a separate process, communicates with Orchestra via HTTP API.
Avoids the in-process SDK control_request deadlock (issue #425/#701).

Usage: python -m app.mcp_stdio
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, Resource, TextContent
from pydantic import AnyUrl

# Единственный владелец правила «ошибка обязана назвать себя». Модуль на голой
# stdlib — этот процесс запускается как СКРИПТ (runtime_env: python mcp_stdio.py)
# и ничего больше из app/ не тянет.
from app import bg_progress, mcp_skills
from app.errtext import err_text
from app.harness_guards import LOOP_DETECT_ENABLED, LOOP_WARN_STREAK, LoopDetector, fingerprint, mcp_guard_hint
from app.mcp_proof import ACP_MCP_TOKEN_ENV, ACP_MCP_TOKEN_HEADER
from app.tool_scoping import NARROW_TOOL_ROLES, parse_disabled_tools, role_tool_names
from app.tool_output_compactor import TOOL_RESULTS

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
EAGER_ORCHESTRA_TOOLS = frozenset({
    "send_message", "search_logs", "bg_create", "bg_list", "bg_cancel",
    "worker_wip", "get_log_context", "list_agents", "send_file", "send_files",
    "send_chart", "update_progress", "task_create", "task_update", "task_list",
    "spawn_worker", "merge_worker", "kill_worker", "notify_user",
    "skill_search", "skill_get", "publish_project_status",
}) | _META_ORCHESTRA_TOOLS


# Keep the normal entry-point guidance in compact mode. Describe exposes the full contract.
_COMPACT_TOOL_DESCRIPTIONS = {
    "spawn_worker": "Spawn an isolated worktree worker. Follow model routing, use an existing task_id, "
                    "pass owned_dirs as a native array of strings and reuse delivery_id and inputs after an ambiguous response. Quota may hold delivery.",
    "send_message": "Trigger an agent turn. Omit optional UUID delivery_id (e.g. 550e8400-e29b-41d4-a716-446655440000) on ordinary sends. Retry ambiguous sends with the same delivery_id and inputs. "
                    "Quota holds are durable. kind=blocked|out_of_scope|false_premise requests a decision.",
    "search_logs": "Search project conversation by case-insensitive regex, dates (YYYY-MM-DD) and optional "
                   "kinds. Use get_log_context on hits. Narrow dates if scan_truncated.",
    "send_file": "Queue a local file for durable Telegram delivery. Retry ambiguous outcomes with the same "
                 "event_id and inputs. as_document forces document delivery.",
    "send_files": "Queue local files for durable Telegram album delivery. Retry ambiguous outcomes with the "
                  "same event_id and inputs. Mixed or long albums split automatically.",
    "send_chart": "Draw a Telegram chart. Describe this tool for the data shapes for bars, bars_log, "
                  "series and cards. Returns a delivery receipt.",
    "notify_user": "Orchestrators only. Tag the user once at turn end after a durable result, only for "
                   "a decision, incident, reversal or plan change. Skip if the user wrote in the last 10 min.",
    "merge_worker": "Squash a worker branch durably. Pass the exact expected_head from worker_wip and an "
                    "acceptance_note. Resume with operation_id. Let STILL RUNNING wake you automatically.",
    "task_create": "Create a task in the caller's project by default. Price uses exact currency units. "
                   "Lifecycle status is platform-owned. Retry with the same request_key and inputs.",
    "task_update": "Update supplied task fields. Tags replace the full list. Lifecycle status is platform-owned. "
                   "Acceptance command changes are orchestrator-only.",
    "task_list": "List project tasks and their source. Comma-separated project tags match any tag.",
    "bg_create": "Create a durable run, timer, file, command, ssh, cron or cron_command job. "
                 "Returns a receipt. The target wakes on trigger. Describe for progress and timeout options.",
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

REDUCER_MCP_TOOLS = frozenset({
    "send_message",
    "update_progress",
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
    if len(content) != 1 or not isinstance(content[0], TextContent):
        return None
    text = content[0].text
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


ORCHESTRA_ORCHESTRATOR = "Orchestra-orchestrator"
ORCHESTRA_SCOPE = str(Path(__file__).resolve().parents[1])


def _is_orchestra_orchestrator_caller() -> bool:
    if ROLE != "orchestrator" or WORKER_NAME != ORCHESTRA_ORCHESTRATOR:
        return False
    scope = (SCOPE or "").rstrip("/")
    expected = (ORCHESTRA_SCOPE or "").rstrip("/")
    if not scope or not expected:
        return False
    return scope == expected or os.path.realpath(scope) == os.path.realpath(expected)


class OrchestraMCP(FastMCP):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tool()(self.orchestra_tool_describe)
        self.tool()(self.orchestra_tool_call)

    @staticmethod
    def _offered_names(names: set[str]) -> set[str]:
        offered = role_tool_names(_tool_names_for_access_mode(names, ACCESS_MODE), ROLE)
        if "publish_project_status" in offered:
            from app.tg_project_channels import session_binding

            if session_binding(SESSION_ID, SCOPE) is None:
                offered.discard("publish_project_status")
        if "restart_orchestra" in offered and not _is_orchestra_orchestrator_caller():
            offered.discard("restart_orchestra")
        return offered

    async def list_tools(self):
        tools = await super().list_tools()
        offered = self._offered_names({tool.name for tool in tools}) - _META_ORCHESTRA_TOOLS
        if ROLE in NARROW_TOOL_ROLES or os.environ.get("ORCHESTRA_MCP_COMPACT", "1") != "1":
            return [tool for tool in tools if tool.name in offered]

        deferred = sorted(offered - EAGER_ORCHESTRA_TOOLS - set(DISABLED_TOOLS))
        visible = offered & EAGER_ORCHESTRA_TOOLS
        descriptions = {}
        if deferred:
            visible |= _META_ORCHESTRA_TOOLS
            descriptions = {
                **_COMPACT_TOOL_DESCRIPTIONS,
                "orchestra_tool_call": "Call an Orchestra tool. Use orchestra_tool_describe for full "
                                       "tool guidance and input schemas. Available deferred tools: "
                                       + ", ".join(deferred) + ".",
            }
        return [
            tool.model_copy(update={"description": descriptions[tool.name]})
            if tool.name in descriptions else tool
            for tool in tools if tool.name in visible
        ]

    async def list_resources(self):
        resources = await super().list_resources()
        if _skill_read_allowed():
            if _ACP_MCP_GUARD:
                try:
                    await _require_active_acp_turn(timeout=1.5)
                except Exception:
                    return resources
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

    def _meta_target(self, name: str):
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            code = ("tool_not_allowed" if name in _access_filtered_tools else "unknown_tool")
            raise ApiToolError(code=code, message=f"Orchestra tool {name!r} is unavailable")
        if (name in _META_ORCHESTRA_TOOLS or name in DISABLED_TOOLS
                or name not in self._offered_names({name})):
            raise ApiToolError(code="tool_not_allowed", message=f"Orchestra tool {name!r} is not allowed")
        return tool

    async def orchestra_tool_describe(self, tool: str) -> dict:
        """Show the description and input schema of an available Orchestra tool."""
        target = self._meta_target(tool)
        return {"name": target.name, "description": target.description, "inputSchema": target.parameters}

    async def orchestra_tool_call(self, tool: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
        """Call an Orchestra tool. Get its input schema with orchestra_tool_describe."""
        self._meta_target(tool)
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
                binding = await _api("GET", "/api/mcp/guard-turn", timeout=0.5)
                if isinstance(binding, dict):
                    turn = binding.get("turn", "")
                    warn_streak = binding.get("warn_streak", warn_streak)
            except ApiToolError:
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
            if name in DISABLED_TOOLS:
                raise ApiToolError(
                    code="tool_disabled",
                    message=f"Orchestra tool {name!r} is disabled for worker {WORKER_NAME!r} "
                            f"(role {ROLE!r}) by role/worker disabled_tools policy. "
                            "Ask the owner to change the policy and reconnect the worker.",
                    details={"tool": name, "worker": WORKER_NAME, "role": ROLE},
                )
            if (name not in _META_ORCHESTRA_TOOLS and self._tool_manager.get_tool(name) is not None
                    and name not in self._offered_names({name})):
                raise ApiToolError(code="tool_not_allowed", message=f"Orchestra tool {name!r} is not allowed")
            converted = await super().call_tool(name, arguments)
        except Exception as exc:
            error = _find_api_tool_error(exc)
            if error is None:
                root = _root_exception(exc)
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
            return CallToolResult(
                content=list(content),
                structuredContent={"result": result, "error": None},
                isError=False,
            )

        content = list(converted)
        return CallToolResult(
            content=content,
            structuredContent={"result": _result_from_content(content), "error": None},
            isError=False,
        )


_access_filtered_tools: set[str] = set()
mcp = OrchestraMCP("orchestra")


async def _require_active_acp_turn(*, timeout: float = 5) -> None:
    if _ACP_MCP_GUARD:
        admission = await _api("GET", "/api/antigravity/mcp-turn", timeout=timeout)
        if not isinstance(admission, dict) or admission.get("ok") is not True:
            raise ApiToolError(code="acp_mcp_turn_refused", message="No active ACP turn for this MCP session")


@mcp.tool()
async def skill_search(query: str = "") -> list[dict[str, str]]:
    """Find skills by name or description."""
    return mcp_skills.search(SCOPE, query)


def _get_skill(name: str) -> mcp_skills.Skill:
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
    result = await _api("POST", "/api/skillcache/capsule-run", json=request, timeout=75)
    return result if isinstance(result, dict) else {"status": "unavailable"}



@mcp.tool()
async def multicode_run(prompt: str, title: str = "Orchestra task",
                        timeout_ms: int = 300_000, instance: str = "", model: str = "",
                        effort: str = "") -> str:
    """Run prompt in a new MultiCode Hub thread and return its last assistant reply.

    instance/model pick the Hub runtime (e.g. claudeAgent/claude-sonnet-5-5, grok/grok-4.7,
    codex/gpt-6.1-sol); empty uses MULTICODE_MCP_INSTANCE/MULTICODE_MCP_MODEL, then
    claudeAgent/claude-sonnet-5-5.

    Requires MULTICODE_MCP_BASE and MULTICODE_MCP_TOKEN in this MCP process. The Hub
    must be reachable at that base URL (for a loopback-only Hub, open an SSH -L tunnel).
    """
    from app.multicode_client import MultiCodeClient, MultiCodeError

    token = os.environ.get("MULTICODE_MCP_TOKEN", "")
    try:
        async with MultiCodeClient.from_env() as client:
            return await client.run(prompt, title=title, timeout_ms=timeout_ms,
                                     instance=instance or None, model=model or None,
                                     effort=effort or None)
    except (MultiCodeError, ValueError) as error:
        safe_message = str(error).replace(token, "[redacted]") if token else str(error)
        raise ApiToolError(code="multicode_error", message=safe_message) from error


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
    response: httpx.Response,
    payload: Any,
    request_id: str,
) -> ApiToolError:
    body = payload if isinstance(payload, dict) else {}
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
    retryable = method == "GET" and transient_status
    if isinstance(server_error.get("retryable"), bool):
        retryable = server_error["retryable"]
    if outcome_unknown:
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
    exc: httpx.RequestError,
    request_id: str,
) -> ApiToolError:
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


async def _api(method: str, path: str, **kwargs) -> dict | list | None:
    # New client per call: avoids shared state across tool invocations in the same MCP session
    method = method.upper()
    request_id = str(kwargs.pop("request_id", "") or uuid.uuid4().hex)
    idempotency_key = str(kwargs.pop("idempotency_key", "") or "")
    if method not in {"GET", "POST", "PUT", "DELETE"}:
        raise ApiToolError(
            code="unsupported_method",
            message=f"Unsupported HTTP method: {method}",
            request_id=request_id,
            details={"method": method, "path": path},
        )
    t = kwargs.pop("timeout", 30)
    headers = _auth_headers()
    headers["X-Request-ID"] = request_id
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    started = time.monotonic()
    try:
        # Local loopback callback to Orchestra (`127.0.0.1:8888`) carrying INTERNAL_TOKEN
        # must NEVER traverse an inherited HTTP/HTTPS proxy (`trust_env=False`).
        async with httpx.AsyncClient(
            base_url=ORCHESTRA_URL, timeout=t, headers=headers, trust_env=False
        ) as client:
            if method == "GET":
                response = await client.get(path, params=kwargs.get("params"))
            elif method == "POST":
                response = await client.post(path, json=kwargs.get("json"))
            elif method == "PUT":
                response = await client.put(path, json=kwargs.get("json"), params=kwargs.get("params"))
            else:
                response = await client.delete(path, params=kwargs.get("params"))
    except httpx.RequestError as exc:
        error = _transport_error(method, path, exc, request_id)
        error.details.update({
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "timeout_seconds": httpx.Timeout(t).as_dict(),
        })
        raise error from exc

    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        if response.status_code >= 400:
            raise _response_error(method, path, response, None, request_id) from exc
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
        raise _response_error(method, path, response, payload, request_id)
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
    if state == "FAILED_BEFORE_SUBMIT":
        error = delivery.get("error") or {}
        headline = (
            "Task was NOT delivered — the worker has no task yet. Resend the SAME task "
            f"text with retry_initial_delivery(name='{name}', delivery_id='{delivery_id}')."
            f" {error.get('code', 'DELIVERY_NOT_SUBMITTED')}: {error.get('message', '')}"
        )
    elif state == "WAITING_QUOTA":
        action = delivery.get("next_action") if isinstance(delivery.get("next_action"), dict) else {}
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


# Server-owned default: Luna is always the Fast lane, and omitted-model reviews
# take it. Sol is an explicit, opt-in choice.
_CODEX_REVIEW_DEFAULT_MODEL = "gpt-6-luna"


def _resolve_codex_review_model(model: str) -> str:
    """Resolve registry aliases, then enforce the explicit-review runtime policy."""
    from app.models import MANUAL_ONLY_MODEL_IDS, get_model_spec, resolve_model
    from app.quota_gate import quota_bucket_for_model

    if not isinstance(model, str) or not model.strip():
        raise ApiToolError(
            code="invalid_argument",
            message="model must name a registered Codex reviewer",
            details={"field": "model"},
        )
    try:
        resolved = resolve_model(model)
    except ValueError as error:
        raise ApiToolError(
            code="invalid_argument",
            message=str(error),
            details={"field": "model", "requested_model": model},
        ) from error

    spec = get_model_spec(resolved)
    if resolved in MANUAL_ONLY_MODEL_IDS:
        raise ApiToolError(
            code="invalid_argument",
            message=f"model '{resolved}' is available only for manual orchestrator sessions",
            details={"field": "model", "requested_model": model, "resolved_model": resolved},
        )
    if spec.runtime != "codex":
        raise ApiToolError(
            code="invalid_argument",
            message=(
                f"model '{resolved}' uses runtime '{spec.runtime}'; "
                "codex_review requires a registered Codex-runtime model"
            ),
            details={
                "field": "model",
                "requested_model": model,
                "resolved_model": resolved,
                "runtime": spec.runtime,
            },
        )
    if quota_bucket_for_model(resolved) != "codex":
        raise ApiToolError(
            code="invalid_argument",
            message=(
                f"model '{resolved}' is not review-capable; "
                "Codex Spark is forbidden for review by policy"
            ),
            details={
                "field": "model",
                "requested_model": model,
                "resolved_model": resolved,
                "runtime": spec.runtime,
            },
        )
    return resolved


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


def _cross_repo_note(scope: str, mapping: dict) -> str:
    """Предупреждение, когда воркер заведён в РЕПОЗИТОРИИ, отличном от проекта родителя.

    Сравнение идёт по git common dir, а не по строкам путей: worktree всегда лежит внутри
    каталога Orchestra, поэтому сравнение `worktree_path` со `scope` даёт ложные
    срабатывания на каждом обычном воркере.
    """
    if not scope:
        return ""
    common = str(mapping.get("git_common_dir") or "")
    if not common:
        return ""
    scope_git = os.path.join(scope.rstrip("/"), ".git")
    try:
        same = os.path.realpath(common) == os.path.realpath(scope_git)
    except OSError:
        same = common.rstrip("/") == scope_git
    if same:
        return ""
    return (
        f"⚠️ ДРУГОЙ РЕПОЗИТОРИЙ: воркер коммитит в {mapping.get('repo_path')}, "
        f"а проект этой сессии — {scope}. Это законно для портфеля из нескольких "
        "проектов, но помни: задачи и их номера остаются в проекте родителя, а "
        "merge_worker сливает ветку в main ТОГО репозитория, где воркер работает. "
        "Не сливай сюда чужую работу и не ищи её в проекте родителя."
    )


async def _resume_cut_off_spawn(
    name: str, task: str, scope: str, delivery_id: str, cause: ApiToolError,
) -> dict[str, Any]:
    """Create call was cut off (V-695): the server may still have made the worker.

    Timeout/transport loss or "already exists" → ask the server whether this very spawn
    (same delivery_id and task) owns the worker; if so, continue to the idempotent delivery.
    """
    cut_off = cause.outcome_unknown and cause.status is None
    taken = cause.status == 409 and "already exists" in cause.message
    if not (cut_off or taken):
        raise cause
    try:
        return await _api(
            "POST", f"/api/sessions/{name}/spawn-resume",
            json={"scope": scope, "delivery_id": delivery_id, "task": task},
        )
    except ApiToolError as verdict:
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
                       model_reason: str = "") -> str:
    """Spawn a worker in an isolated git worktree. model is required: follow your model-routing rules. Claude Hub routes hubopus (xhigh) and hubsonnet (high) require a Multicast project; other projects use hubsol (high) or hubastra (high) on Hub Codex (only Sol and Astra are admitted on Hub Codex). Hub Gemini workers use hubneon or hubhydrogen (high). Local agy-hydrogen and agy-flash serve one-shot VPS tasks. Use agy-sonnet or agy-opus for complex work while 3p-weekly usage is below 70%. Local Antigravity work is event-driven. Protected local luna retains its reason requirement. If the selected route is unavailable, report the blocker or wait; no native, model or API fallback. task_id must be an existing task_create reference, exclusively bound to this worker; invalid/busy ids reject the spawn. Empty base_branch uses pipeline parent/main strategy; ambiguity requires an explicit local branch. mcp_servers is a JSON object merged with defaults, excluding the orchestra key; survives restart. owned_dirs is a native array of strings (legacy JSON strings accepted) for advisory work areas, not an edit allowlist; overlaps are allowed. disabled_tools lists exact Orchestra names, adds to role bans and persists. tg_topic enables a dedicated Telegram topic. delivery_id is a UUID and preserves initial-delivery identity: if the outcome is ambiguous, repeat the same spawn_worker call with the same delivery_id and inputs. The existing worker and task receipt are returned without a duplicate. A closed quota gate refuses creation before worktree/session/task allocation. If the gate closes after creation, the initial task is held durably until it opens."""
    if not model:
        raise ApiToolError(
            code="invalid_argument",
            message="model is required; choose it by the <model-routing> block in your prompt",
            details={"field": "model"},
        )
    from app.models import validate_model_reason, HUB_SOL_ONLY_RULE

    try:
        # The server resolves the actual inherited pipeline and validates task
        # ownership before allocation. This client check grants no runtime work.
        model_reason = validate_model_reason(
            model, model_reason, role=role, pipeline="default",
            scope=SCOPE or repo_path, task_id=task_id,
        )
    except ValueError as exc:
        raise ApiToolError(code=HUB_SOL_ONLY_RULE, message=str(exc),
                           details={"field": "model"}) from exc
    from app.models import ensure_project_model_allowed
    ensure_project_model_allowed(model, repo_path)
    scope = SCOPE or repo_path
    ensure_project_model_allowed(model, scope)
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
                    details={"field": "mcp_servers"},
                )
        except json.JSONDecodeError as e:
            raise ApiToolError(
                code="invalid_argument",
                message=f"mcp_servers is not valid JSON: {e}",
                details={"field": "mcp_servers"},
            ) from e
    if owned_dirs is not None:
        body["owned_dirs"] = _owned_dirs_array(owned_dirs)
    if task_id:
        body["task_id"] = task_id
    if description:
        body["description"] = description
    if tg_topic:
        body["tg_topic"] = True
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
                details={"field": "delivery_id"},
            ) from error
    body["initial_delivery_id"] = delivery_id
    try:
        result = await _api(
            "POST", "/api/sessions", json=body, timeout=SPAWN_CREATE_TIMEOUT_S,
        )
    except ApiToolError as exc:
        result = await _resume_cut_off_spawn(name, task, scope, delivery_id, exc)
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
        worker_task = f"{task}\n\n{note_for_worker}"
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
) -> str:
    """Send a message to an agent and trigger a turn. Terminal delivery failures wake the sender automatically. Omit the optional UUID string delivery_id (e.g. 550e8400-e29b-41d4-a716-446655440000) on ordinary sends. If this call's outcome is ambiguous, repeat the same send_message call with the same delivery_id. A quota-blocked message is held durably and sent in order when the gate opens; cancel_message_delivery withdraws it. kind: empty, or blocked|out_of_scope|false_premise when you cannot continue without the recipient's decision — a busy orchestrator then reads it at once instead of at its turn end."""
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
                details={"field": "delivery_id"},
            ) from error
    kind = kind.strip().casefold() if isinstance(kind, str) else ""
    if kind and kind not in {"blocked", "out_of_scope", "false_premise"}:
        raise ApiToolError(
            code="invalid_argument",
            message="kind must be empty or blocked|out_of_scope|false_premise",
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
            details={"field": "delivery_id"},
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


@mcp.tool()
async def open_fan(children: list[str], deadline_seconds: float = 1800.0,
                   reducer: str = "") -> str:
    """Low-level compatibility entry: open a barrier without launching workers.

    For new one-shot parallel jobs use scripts/wf_run.py via a background run job.
    This tool remains for old connected clients and specialized reducers.
    """
    kids = [c for c in (children or []) if isinstance(c, str) and c.strip()]
    if len(kids) < 2:
        return "open_fan needs at least 2 children; for one child just wait for its report."
    fan_id = f"{WORKER_NAME or ROLE}-{uuid.uuid4().hex[:8]}"
    result = await _api("POST", "/api/fan/open", json={
        "fan_id": fan_id,
        "parent_name": WORKER_NAME or ROLE,
        "scope": SCOPE,
        "children": kids,
        "deadline_seconds": deadline_seconds,
        "reducer": reducer,
    })
    if isinstance(result, dict) and result.get("error"):
        return f"open_fan failed: {result['error']}"
    return (f"Fan '{fan_id}' open for {len(kids)} children (deadline {deadline_seconds}s). "
            f"END YOUR TURN NOW — you will be woken once, when the last child reports.")


_ORCH_ROLES = frozenset({"orchestrator", "sub-orchestrator"})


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
async def list_agents() -> str:
    """List all agents in your project (orchestrators and workers)."""
    requests: dict[str, asyncio.Task] = {
        "sessions": asyncio.create_task(
            _api("GET", "/api/sessions", params={"scope": SCOPE} if SCOPE else None)
        ),
        "icons": asyncio.create_task(_api("GET", "/api/role-icons")),
    }
    if ROLE in _ORCH_ROLES:
        requests["tasks"] = asyncio.create_task(
            _api(
                "GET", "/api/tm/tasks", params={"project": SCOPE} if SCOPE else None,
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
    return "\n".join(lines)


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
    return "\n".join(lines)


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
async def read_tool_result_page(result_id: str, cursor: int = 0, limit: int = 12000) -> str:
    """Read a raw archived tool result by character offset; expires on restart/after 30 minutes."""
    try:
        return json.dumps(TOOL_RESULTS.read(result_id, owner=f"{SCOPE}:{SESSION_ID}",
                                            cursor=cursor, limit=limit), ensure_ascii=False)
    except ValueError as error:
        raise ApiToolError(code="tool_result_unavailable", message=str(error)) from error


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
        budget = max(256, 12000 // max(1, text_leaves(value)))
    if isinstance(value, list):
        return [_compact_log_payload(item, budget=budget) for item in value]
    if isinstance(value, dict):
        return {key: TOOL_RESULTS.present(item, owner=f"{SCOPE}:{SESSION_ID}", budget=budget,
                                         reader_tool="read_log_result_page")
                if key in {"content", "text", "output"} and isinstance(item, str)
                else _compact_log_payload(item, budget=budget) for key, item in value.items()}
    return value


@mcp.tool()
async def get_worker_logs(name: str, limit: int = 20) -> str:
    """Get recent logs from a worker."""
    logs = await _api(
        "GET", f"/api/sessions/{name}/logs",
        params={"scope": SCOPE, "after_id": 0, "limit": limit},
    )
    if isinstance(logs, dict) and logs.get("error"):
        return f"Error: {logs['error']}"
    if not logs:
        return f"No logs for '{name}'"
    lines = []
    for l in logs:
        formatted = _format_worker_log(l, full=True)
        if formatted:
            lines.append(formatted)
    return TOOL_RESULTS.present("\n".join(lines), owner=f"{SCOPE}:{SESSION_ID}", reader_tool="read_log_result_page") if lines else f"No meaningful logs for '{name}'"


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
        return f"Error: {result['error']}"
    return json.dumps(_compact_log_payload(result), ensure_ascii=False)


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
        return f"Error: {result['error']}"
    return json.dumps(_compact_log_payload(result), ensure_ascii=False)


@mcp.tool()
async def compact_worker(name: str) -> str:
    """Manually compact an idle worker's context. Codex compacts natively in the same thread;
    Claude creates a summary, reconnects fresh, and retains that handoff. This is a manual escape
    hatch, not the auto-compact policy. Returns the runtime result; may take several minutes."""
    # Native compact has one 600s backend budget; leave time to drain its response.
    result = await _api("POST", f"/api/sessions/{name}/compact", json={"scope": SCOPE}, timeout=660)
    if isinstance(result, dict) and result.get("error"):
        return f"Compact failed: {result['error']}"
    if isinstance(result, dict) and result.get("ok"):
        return f"Compact done: {result.get('before_pct', '?')}% → {result.get('after_pct', '?')}%. Summary ({result.get('summary_chars', 0)} chars): {result.get('summary', '')}"
    return f"Compact result: {result}"


@mcp.tool()
async def temp_rule_set(
    text: str, reason: str, targets: list[str], mode: str,
    expires_at: str = "", project: str = "", failure_bucket: str = "skill_or_rules",
) -> str:
    """Orchestrators only. Set a temporary rule that enters the system prompt of the targeted agents from their next turn, with no restart. failure_bucket: model|skill_or_rules|tool_or_harness|test_or_fixture|infra. Only model and skill_or_rules may create prompt rules; fix code/fixtures or report_bug for other buckets. reason (required): why the rule exists and what caused it; the agents see it. targets: "all", "orchestrators", "workers", a role name, or "agent:<name>". mode: "expires" (the rule drops out by itself at expires_at), "review" (it stays in force and you are told once at expires_at that it is time to review it; then extend with temp_rule_update expires_at, make it permanent with keep=true, or remove it), "permanent" (no date, stays until removed). expires_at: ISO UTC with timezone, e.g. 2026-10-20T07:00Z; required for expires and review, forbidden for permanent. project: empty = your own project (scope); "*" = every project, allowed only for the Orchestra project orchestrator."""
    from app.temp_rules import check_failure_bucket
    check_failure_bucket(failure_bucket)
    result = await _api("POST", "/api/temp-rules", json={
        "text": text, "reason": reason, "targets": targets, "mode": mode,
        "expires_at": expires_at, "project": project, "failure_bucket": failure_bucket})
    return (f"Rule {result['id']} set ({result['mode']}, {result['expires_at'] or 'no date'}) "
            f"for {result['targets']} in {result['project']}")


@mcp.tool()
async def temp_rule_list(include_inactive: bool = False) -> str:
    """Orchestrators only. List temporary rules of your project plus all-project rules (the Orchestra orchestrator sees all)."""
    result = await _api("GET", "/api/temp-rules", params={"include_inactive": include_inactive})
    if not result:
        return "No temporary rules"
    return "\n".join(
        f"{r['id']} [{'active' if r['active'] else 'ended'}] project={r['project']} targets={r['targets']} "
        f"mode={r['mode']} date={r['expires_at'] or 'none'} by={r['author_name']}: {r['text']} (reason: {r['reason'] or '-'})"
        for r in result)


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
    rule_id: str | None = None, expires_at: str = "", keep: bool = False,
    text: str | None = None, reason: str | None = None,
    targets: list[str] | None = None, mode: str | None = None,
    id: str | None = None,
) -> str:
    """Orchestrators only. Edit a rule in place, preserving its id. Omitted text, reason, targets and mode stay unchanged. Text and reason must be non-empty; targets follow temp_rule_set. Extend expires_at (ISO UTC), or use keep=true / mode=permanent to clear its deadline. Modes expires/review require a date (the existing date is reused when available); permanent forbids a supplied date. Only your project's rules may be edited; only the Orchestra project orchestrator may edit all-project rules."""
    rule_id = _rule_identifier(rule_id, id)
    fields = {"expires_at": expires_at, "keep": keep}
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
async def restart_orchestra(reason: str = "") -> str:
    """Orchestra-orchestrator only. Restart the Orchestra server and automatically wake Orchestra-orchestrator after startup."""
    result = await _api(
        "POST",
        "/api/restart",
        json={"wake_caller": True, "reason": reason},
        timeout=90,
    )
    if isinstance(result, dict) and result.get("error"):
        return f"Restart failed: {result['error']}"
    cut_names = result.get("cut_names") or [] if isinstance(result, dict) else []
    return (
        f"Restart scheduled (cut_turns={len(cut_names)}, cut_names={cut_names}). "
        "Orchestra-orchestrator will be woken after the new server starts."
    )


@mcp.tool()
async def kill_worker(name: str, force: bool = False) -> str:
    """Stop and archive a worker. Blocked if worker has uncommitted changes or unmerged commits — pass force=True to override."""
    try:
        result = await _api("DELETE", f"/api/sessions/{name}", timeout=90,
                            params={"scope": SCOPE, "force": str(force).lower()})
    except ApiToolError as error:
        if error.outcome_unknown or error.details.get("request_not_sent"):
            check = (
                f"Call get_worker_info(name={json.dumps(name)}) in this scope. "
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
async def stop_worker(name: str) -> str:
    """Interrupt a worker and set it to idle. Worktree and session are preserved — can be resumed later with send_message."""
    result = await _api("POST", f"/api/sessions/{name}/stop", json={"scope": SCOPE})
    if isinstance(result, dict) and result.get("error"):
        return f"Stop failed: {result['error']}"
    return f"Worker '{name}' interrupted and set to idle."


@mcp.tool()
async def rename_worker(old_name: str, new_name: str) -> str:
    """Rename a worker agent."""
    result = await _api("POST", f"/api/sessions/{old_name}/rename", json={"new_name": new_name, "scope": SCOPE})
    if isinstance(result, dict) and result.get("error"):
        return f"Rename failed: {result['error']}"
    return f"Worker '{old_name}' renamed to '{new_name}'."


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
    """Queue a local file for durable Telegram delivery. Terminal delivery failures wake the sender automatically. Omit the optional UUID string delivery_id (e.g. 550e8400-e29b-41d4-a716-446655440000) on ordinary sends. If this call's outcome is ambiguous, repeat send_file with the same event_id and inputs. Local Bot API documents allow up to 2000 MB (200 MB verified); images above 10 485 760 bytes become documents; MP4 is sent as video with document fallback; as_document forces a document."""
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
    """Queue an ordered batch for durable Telegram album delivery. Terminal delivery failures wake the sender automatically. Omit the optional UUID string delivery_id (e.g. 550e8400-e29b-41d4-a716-446655440000) on ordinary sends. If this call's outcome is ambiguous, repeat send_files with the same event_id and inputs. Local Bot API documents allow up to 2000 MB (200 MB verified); albums hold up to 10 files of one kind and longer/mixed batches split automatically; as_document forces documents."""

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
async def publish_project_status(status: str, incident: int | None = None, address: str | None = None) -> str:
    """Post a configured status code to your isolated project Telegram topic. Use the Telegram event number as incident and the configured participant label as address to mention them. This tool carries no free-form text, files, history or destination parameters."""
    result = await _api("POST", "/api/tg/project-status", json={
        "status": status, "incident": incident, "address": address,
    })
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ApiToolError(code="project_status_failed", message="Project status delivery not confirmed")
    return "Статус доставлен в проектный топик."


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
async def send_chart(kind: str, title: str, data: dict, caption: str = "") -> str:
    """Draw data and send the chart to Telegram. Use for comparisons, trends or 2-4 final metrics; single facts/statuses belong in text. title states the conclusion without data numbers; a factual line is computed. data shapes: bars/bars_log: {unit,categories,series:[{name,values,tone?}]}; series: {unit,series:[{name,points:[[ISO-time,number]]}]}; cards: {metrics:[{label,value:string,note?,tone?}]}. bars is linear; bars_log is for differences >=100x, shows zero explicitly and rejects negatives. Series gaps are shaded, not bridged. tone: good|bad|neutral, default palette index. Limits: 2-8 categories, <=3 bar series, <=3 lines, <=4 cards. Returns the send_file delivery receipt."""
    from app.charts import ChartError, render_chart

    try:
        path = render_chart(kind, title, data)
    except ChartError as exc:
        raise ApiToolError(code="domain_error", message=f"Chart not drawn: {exc}")
    except Exception as exc:
        raise ApiToolError(
            code="render_failed",
            message=f"Chart render failed: {type(exc).__name__}: {exc}",
            details={"kind": kind},
        )
    try:
        sent = await send_file(path, caption or title)
    except ApiToolError as exc:
        # картинка нарисована и лежит на диске — путь обязан дойти до агента,
        # иначе работа потеряна из-за сбоя доставки
        exc.message = f"{exc.message} | chart kept at {path}"
        exc.details = {**exc.details, "chart_path": path}
        raise
    return f"{sent} | chart: {path}"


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
async def update_progress(percent: int, status: str) -> str:
    """Update task progress. percent: 0-100, status: short description of current step."""
    result = await _api("POST", f"/api/sessions/{WORKER_NAME}/progress", json={
        "percent": percent, "status": status, "scope": SCOPE,
    })
    if isinstance(result, dict) and result.get("error"):
        return f"Progress update failed: {result['error']}"
    return f"Progress: {percent}% — {status}"


@mcp.tool()
async def update_checklist(
    items: list[str], completed: list[int], current: int | None = None,
    estimates_minutes: list[float | None] | None = None,
) -> str:
    """Create or update your task checklist. Every new or changed step needs a positive estimate in minutes in estimates_minutes (one per item, same order); steps with unchanged text keep their stored estimate, so null is accepted only for those (owner decision, 2026-10-15)."""
    result = await _api("POST", f"/api/sessions/{quote(WORKER_NAME, safe='')}/checklist", json={
        "items": items,
        "completed": completed,
        "current": current,
        "estimates_minutes": estimates_minutes,
    })
    if isinstance(result, dict) and result.get("error"):
        return f"Checklist update failed: {result['error']}"
    completed_count = result.get("completed", 0) if isinstance(result, dict) else 0
    total_count = result.get("total", 0) if isinstance(result, dict) else 0
    return f"Checklist updated: {completed_count} of {total_count} steps complete."


@mcp.tool()
async def change_worker_model(name: str, model: str, model_reason: str = "", clean_handoff: bool = False) -> str:
    """Change an idle worker's model while preserving its dialog. Within one runtime the
    native session continues. clean_handoff=True (automatic after a failed turn) starts fresh with task, git state and deterministic failure only. Otherwise, between runtimes recent chat history is handed off
    (chat_history_v1); a refused transfer returns an error. Refused while the worker is
    running or compacting. Claude Hub routes hubopus (xhigh) and hubsonnet (high) require a Multicast project; other projects use hubsol (high) or hubastra (high) on Hub Codex (only Sol and Astra are admitted on Hub Codex). Hub Gemini workers use hubneon or hubhydrogen (high). Protected local luna retains its reason requirement. No native, model or API fallback."""
    from app.models import validate_model_reason, HUB_SOL_ONLY_RULE, resolve_model

    try:
        resolve_model(model)
        model_reason = validate_model_reason(model, model_reason)
    except ValueError as exc:
        raise ApiToolError(code=HUB_SOL_ONLY_RULE, message=str(exc),
                           details={"field": "model"}) from exc
    body = {"scope": SCOPE, "model": model, "via": "mcp"}
    if clean_handoff:
        body["clean_handoff"] = True
    if model_reason:
        body["model_reason"] = model_reason
    result = await _api("POST", f"/api/sessions/{name}/change-model", json=body)
    if isinstance(result, dict) and result.get("error"):
        return f"Model change failed: {result['error']}"
    if isinstance(result, dict) and result.get("changed"):
        transfer = result.get("history_transfer") or {}
        mode = transfer.get("mode", "unknown")
        detail = f"; history transfer={mode}"
        if "chars" in transfer:
            detail += f" ({transfer['chars']} chars)"
        return (
            f"Model changed: {result.get('old_model')} → {result.get('model')}"
            f"{detail}"
        )
    return f"Model already {result.get('model', model)}"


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
        "next_action", "completion", "progress", "is_terminal", "is_failure",
    ) if key in result}
    compact["git"] = {key: git[key] for key in (
        "status", "target_branch", "target_after", "worker_branch", "commits_merged",
        "head_drift", "worker_head", "worker_head_pinned", "diff_insertions", "diff_excluded_insertions",
    ) if key in git}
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
        text = (
            f"Merged {count} commit{'s' if count != 1 else ''} from branch {branch}. "
            f"Operation {operation_id}: SUCCEEDED.{drift}"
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
) -> CallToolResult:
    """Durably squash a worker branch; waits for outcome. A slow STILL RUNNING result supplies a background wake: end the turn or do independent work, do not poll. Follow receipt recovery instructions; FAILED/PARTIAL/UNKNOWN require investigation. operation_id resumes that operation; branch drift is refused and needs a new operation. Before new work inspect worker_wip and pass its exact expected_head plus acceptance_note (acceptance decision and reason for absent model review); no separate attestation required. Verify the landed target afterward. The default receipt is compact; verbose=true returns full gate output and durable detail. Acceptance needs a full 40-character SHA and a meaningful note of at least 15 characters. waive_diff_budget is orchestrator-only and recorded in the result. task_outcome selects complete/continue; next_task_id preserves lifecycle handoff. On a taskless adhoc branch, task_id promotes committed work to the named task before merging; omitting task_id refuses a strict task-lifecycle merge."""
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
        return f"WIP check failed: {result['error']}" + (
            "\nMerge readiness: " + json.dumps(result["readiness"]) if result.get("readiness") else ""
        )
    if not isinstance(result, dict):
        return f"WIP result: {result}"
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
    if isinstance(review_summary, dict):
        lifecycle_line += "Work review (advisory; not a merge permit): " + json.dumps(review_summary, ensure_ascii=False) + "\n"
        lifecycle_line += "Accept exact expected_head=" + str(result.get("worker_head") or "") + " with an acceptance_note.\n"
    if not uncommitted and not unmerged:
        return lifecycle_line + f"'{name}'{ctx_str}: clean — no uncommitted changes, no unmerged commits (vs {effective_base})"
    parts = [lifecycle_line + f"WIP for '{name}'{ctx_str} (vs {effective_base}):"]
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
    return "\n".join(parts)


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
async def report_bug(title: str, description: str) -> str:
    """Report an Orchestra platform bug immediately without approval. description must include: exact file:line/function/commit; verbatim error, stop_reason or HTTP/tool status; exception class (N/A only without an exception); reproduction command/steps; checks and excluded causes; turns/tokens/cost/counts or N/A; model/runtime/version/project. Empty exception strings still require the class. Missing trace means incomplete report. Project-code bugs go to their task evidence and orchestrator instead."""
    r = await _api("POST", "/api/report_bug", json={"title": title, "description": description, "reporter": WORKER_NAME, "scope": SCOPE})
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
async def update_worker_prompt(name: str, system_prompt: str) -> str:
    """Update a worker's custom system prompt."""
    result = await _api("POST", f"/api/sessions/{name}/prompt", json={"system_prompt": system_prompt, "scope": SCOPE})
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return f"System prompt updated for '{name}'"


@mcp.tool()
async def get_worker_info(name: str) -> str:
    """Get full worker info including system_prompt, description, model, status, context, task_id."""
    result = await _api("GET", f"/api/sessions/{name}", params={"scope": SCOPE})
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
async def task_create(title: str, project: str = "", price: int = 0,
                      description: str = "", assignee: str = "",
                      status: str = "new", priority: int = 2,
                      acceptance_command: str = "",
                      acceptance_manifest: list[str] | None = None,
                      acceptance_required: bool = False,
                      request_key: str = "") -> str:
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
                      tags: list[str] | None = None) -> str:
    """Update an existing task. Only provided fields are changed.
    par: '42' or 'PAR-42' (legacy). price in exact currency units (-1 = don't change, 0 = set to zero).
    Empty string = don't change for text fields. priority: 0-3 or -1=don't change.
    acceptance_command is orchestrator-only; empty means don't change.
    clear_acceptance_command=true explicitly clears it.
    project: explicit project returned by task_list; omitted uses the caller's mapped scope.
    tags: project tags from your own project's catalog (`<scope>/.orchestra/projects.yaml`);
    replaces the task's tags, so pass the full list. A task may carry several tags or
    none. An unknown tag, or a tag from another project's own catalog, is rejected.
    status: lifecycle statuses (in_progress/done) are platform-owned and rejected."""
    _reject_lifecycle_status(status, "task_update")
    body: dict = {}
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
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def task_get(par: str, project: str = "") -> str:
    """Get task details. project overrides scope and should come from task_list output."""
    params = {"project": project} if project else ({"scope": SCOPE} if SCOPE else None)
    result = await _api("GET", f"/api/tm/tasks/{par}", params=params)
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def eval_grant_issue(task_id: str, manifest: dict, expected_hash: str,
                           approval_ref: str, expires_at: float, token_policy: str,
                           fixture_inputs: dict[str, str] | None = None,
                           run_order_csv: str = "") -> str:
    """Root only: issue one frozen subscription comparison grant after owner approval.

    Does not dispatch. Four frozen synthetic coding fixtures cover every declared
    runtime-supported Terra/Sol effort once; the legacy comparison remains readable.
    Maximum 56 task invocations. The caller must accept the experiment's soft
    token stop and unbounded single-invocation overshoot before issuance.
    For a frozen file pack, supply only model_input_files content in fixture_inputs
    and the original run-order.csv bytes as text; hidden oracle/reference files are
    refused as model inputs. The manifest self-hash excludes manifest_sha256.
    """
    result = await _api("POST", "/api/bg/eval/grants", json={
        "task_id": task_id, "manifest": manifest, "expected_hash": expected_hash,
        "approval_ref": approval_ref, "expires_at": expires_at, "token_policy": token_policy,
        "fixture_inputs": fixture_inputs, "run_order_csv": run_order_csv,
    })
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def dynamic_workflow(
    budget_usd: float,
    max_calls: int,
    max_concurrency: int,
    task_id: str,
    repo: str,
    tasks: list[dict[str, Any]] | None = None,
    mode: str = "parallel",
    stages: list[dict[str, Any]] | None = None,
    eval_grant_id: str = "",
    eval_manifest_hash: str = "",
) -> str:
    """Run model tasks in parallel, as a result-fed chain, or in parallel stages. Stages accept task lists or one prompt plus items using {item}; every task in a stage receives all prior-stage results as structured input. Select each task model through model-routing and pass it explicitly, or inherit an explicit stage model; the implementation still falls back to luna when both omit model. Each task also has an optional JSON schema and billing route (defaults to subscription; set billing='api_credit' only for an explicitly authorized Claude task). Native subscription tasks are refused; hub work requires an ordinary spawn_worker because wf_run has no hub adapter. Completion wakes the caller with answers and result paths. `repo` may be a primary checkout or linked worker worktree; task worktrees use the supplied checkout's pinned HEAD and see only files committed at `base_commit`. Separate gitfile repositories and external Git directories are rejected. Limits: 20 stages, 1,000 expanded tasks, and a 1 MiB specification.

    A server-issued eval_grant_id plus eval_manifest_hash is a single-use exception:
    omit tasks/stages and use budget_usd=0, max_calls<=56, max_concurrency=1. The
    server supplies the frozen synthetic cohort. This route uses subscription
    admission, a 90-minute deadline and the explicitly accepted token soft stop;
    it does not turn virtual USD accounting into a real API charge.

    MiroFish example: 50 personas read a page, then each writes a reaction for
    three rounds using all results from the previous round, then one analyst
    produces a report. This is one tool call:

        personas = [{"id": i, "profile": f"persona {i}"} for i in range(50)]
        stages = [{"prompt": "Read PAGE_URL as persona {item}; write your initial view.",
                   "items": personas}]
        stages += [{"prompt": f"Round {round_no}: as persona {{item}}, read every prior post in your structured inputs and write one reaction.",
                    "items": personas} for round_no in range(1, 4)]
        stages.append({"tasks": [{"prompt": "Analyze the page and all three rounds in your structured inputs; write the audience report."}]})
        dynamic_workflow(budget_usd=5, max_calls=300, max_concurrency=20,
                         task_id="TASK-ID", repo="/absolute/repository",
                         mode="stages", stages=stages)
    """
    if eval_grant_id:
        if tasks is not None or stages is not None or mode != "parallel":
            return "Error: evaluation tasks come only from the server's frozen manifest"
        if (budget_usd != 0 or type(max_calls) is not int or not 1 <= max_calls <= 56
                or max_concurrency != 1):
            return "Error: evaluation requires budget_usd=0, 1<=max_calls<=56, max_concurrency=1"
        spec_payload = {}
    elif stages is not None:
        if mode != "stages" or tasks is not None:
            return "Error: pass stages with mode='stages' and omit tasks"
        if not stages or len(stages) > 20:
            return "Error: stages must contain between 1 and 20 stages"
        expanded_stages = []
        total_tasks = 0
        spec_payload_size = 0
        for stage_index, stage in enumerate(stages):
            if not isinstance(stage, dict):
                return f"Error: stages[{stage_index}] must be an object"
            allowed_fields = {"tasks", "prompt", "items", "model", "schema", "billing"}
            unknown_fields = set(stage) - allowed_fields
            if unknown_fields:
                return f"Error: stages[{stage_index}] has unknown field {sorted(unknown_fields)[0]}"
            default_model = stage.get("model", "luna")
            default_schema = stage.get("schema")
            default_billing = stage.get("billing", "subscription")
            if "tasks" in stage:
                if "prompt" in stage or "items" in stage:
                    return f"Error: stages[{stage_index}] must use either tasks or prompt and items"
                stage_tasks = stage["tasks"]
                if not isinstance(stage_tasks, list) or not stage_tasks:
                    return f"Error: stages[{stage_index}].tasks must be a non-empty array"
                task_count = len(stage_tasks)
                stage_tasks = [(task, None, None) for task in stage_tasks]
            elif "prompt" in stage and "items" in stage:
                template = stage["prompt"]
                items = stage["items"]
                if not isinstance(template, str) or "{item}" not in template:
                    return f"Error: stages[{stage_index}].prompt must contain '{{item}}'"
                if not isinstance(items, list) or not items:
                    return f"Error: stages[{stage_index}].items must be a non-empty array"
                task_count = len(items)
                stage_tasks = (
                    (
                        {"prompt": template.replace(
                            "{item}", item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
                        )},
                        item,
                        task_index,
                    )
                    for task_index, item in enumerate(items)
                )
            else:
                return f"Error: stages[{stage_index}] needs tasks or prompt and items"
            if total_tasks + task_count > 1000:
                return "Error: expanded workflow exceeds 1,000 tasks"
            normalized_stage = []
            for task_index, (task, item, item_index) in enumerate(stage_tasks):
                if not isinstance(task, dict) or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
                    return f"Error: stages[{stage_index}].tasks[{task_index}].prompt must be a non-empty string"
                normalized, error = _normalize_dynamic_task(
                    task, default_model=default_model,
                    default_schema=default_schema,
                    default_billing=default_billing,
                    label=f"stages[{stage_index}].tasks[{task_index}]",
                )
                if error:
                    return f"Error: {error}"
                normalized["label"] = f"Stage {stage_index + 1} · Task {task_index + 1}"
                normalized["task_id"] = str(
                    task.get("task_id") or task.get("id")
                    or f"stage-{stage_index + 1}-task-{task_index + 1}"
                )
                if item_index is not None:
                    normalized["task_id"] = f"stage-{stage_index + 1}-item-{item_index + 1}"
                    normalized["item"] = item
                    normalized["item_index"] = item_index
                normalized_stage.append(normalized)
                spec_payload_size += len(
                    json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                if spec_payload_size > 1024 * 1024:
                    return "Error: workflow specification exceeds 1 MiB"
            expanded_stages.append({"tasks": normalized_stage})
            total_tasks += task_count
        spec_payload = {"mode": "stages", "stages": expanded_stages}
    else:
        if mode not in {"parallel", "chain"}:
            return "Error: mode must be 'parallel' or 'chain' unless stages are supplied"
        if not isinstance(tasks, list) or not tasks or len(tasks) > 1000:
            return "Error: tasks must contain between 1 and 1,000 items"
        normalized = []
        for index, task in enumerate(tasks):
            if not isinstance(task, dict) or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
                return f"Error: tasks[{index}].prompt must be a non-empty string"
            row, error = _normalize_dynamic_task(task, label=f"tasks[{index}]")
            if error:
                return f"Error: {error}"
            row["label"] = f"Task {index + 1}"
            row["task_id"] = str(
                task.get("task_id") or task.get("id") or f"task-{index + 1}"
            )
            normalized.append(row)
        spec_payload = {"tasks": normalized, "mode": mode}
    if (not isinstance(budget_usd, (int, float)) or isinstance(budget_usd, bool)
            or not math.isfinite(budget_usd) or (budget_usd < 0 if eval_grant_id else budget_usd <= 0)):
        return "Error: budget_usd must be positive"
    if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls < 1:
        return "Error: max_calls must be a positive integer"
    if not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= 100:
        return "Error: max_concurrency must be between 1 and 100"
    if not task_id or not task_id.strip():
        return "Error: task_id is required"
    if re.fullmatch(r"[A-Za-z0-9._-]+", task_id) is None:
        return "Error: task_id may contain only letters, digits, dot, underscore, and dash"
    from app.workspace import resolve_worktree_context
    try:
        repo_path, base_commit = resolve_worktree_context(repo)
    except (OSError, ValueError, RuntimeError) as error:
        return f"Error: invalid workflow repository: {error}"

    runner_root = Path(__file__).resolve().parents[1]
    run_id = f"{task_id}-{uuid.uuid4().hex[:12]}"
    if eval_grant_id:
        bound = await _api("POST", "/api/bg/eval/bind", json={
            "grant_id": eval_grant_id, "task_id": task_id,
            "manifest_hash": eval_manifest_hash, "run_id": run_id,
        })
        if not isinstance(bound, dict) or bound.get("error") or "tasks" not in bound:
            return f"Error: evaluation grant bind refused: {bound}"
        tasks = bound.pop("tasks")
        if len(tasks) > max_calls:
            return "Error: frozen evaluation plan exceeds max_calls; grant remains bound, no dispatch queued"
        spec_payload = {"mode": "eval", "tasks": tasks, "eval_grant": bound}
    spec_payload["dashboard"] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "task_id": task_id,
        "repo": str(repo_path),
        "budget_usd": budget_usd,
        "max_calls": max_calls,
        "max_concurrency": max_concurrency,
    }
    spec = json.dumps(spec_payload, ensure_ascii=False, separators=(",", ":"))
    spec_bytes = spec.encode("utf-8")
    if len(spec_bytes) > 1024 * 1024:
        return "Error: workflow specification exceeds 1 MiB"
    run_dir = runner_root / "data" / "workflow-runs" / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
        (run_dir / "request.json").write_bytes(spec_bytes)
    except OSError as error:
        return f"Error: cannot save workflow specification: {error}"
    command_parts = [
        "env", f"ORCHESTRA_TASK_ID={task_id}", f"ORCHESTRA_SCOPE={SCOPE}",
        sys.executable, str(runner_root / "scripts" / "wf_run.py"),
        "--spec", str(run_dir / "request.json"), "--run-id", run_id,
        "--budget-usd", f"{budget_usd:g}", "--max-calls", str(max_calls),
        "--max-concurrency", str(max_concurrency), "--repo", str(repo_path),
        "--base-commit", base_commit,
    ]
    command = shlex.join(command_parts)
    manifest_path = runner_root / "data" / "workflow-runs" / run_id / "manifest.json"
    result = await _api("POST", "/api/bg/jobs", json={
        "type": "run",
        "config": {
            "command": command,
            "cwd": str(repo_path),
            "agent_workload": True,
            "success_file": str(manifest_path),
            "success_pattern": r'"complete"\s*:\s*true',
        },
        "message": f"Dynamic workflow {run_id} ({total_tasks if stages is not None else len(tasks)} tasks, {mode})",
        "target_name": WORKER_NAME,
        "target_scope": SCOPE,
        "timeout_seconds": 5400 if eval_grant_id else 3600,
        "created_by": WORKER_NAME,
    })
    if isinstance(result, dict) and result.get("error"):
        return f"Error: {result['error']}"
    return (f"Dynamic workflow queued: run_id={run_id}, job_id={result.get('id', '?')}, "
            f"tasks={total_tasks if stages is not None else len(tasks)}, mode={mode}. The completion message will include answers and result paths.")


def _normalize_dynamic_task(
    task: dict[str, Any], *, default_model: str = "luna",
    default_schema: dict | None = None, default_billing: str = "subscription",
    label: str,
) -> tuple[dict[str, Any], str | None]:
    from app.models import (
        MANUAL_ONLY_MODEL_IDS, backend_for_model, ensure_spawn_allowed, resolve_model,
    )

    model = task.get("model", default_model)
    if not isinstance(model, str) or not model.strip():
        return {}, f"{label}.model must be a non-empty string"
    try:
        model_id = resolve_model(model)
    except (ValueError, TypeError) as error:
        return {}, f"{label}.model: {error}"
    if model_id in MANUAL_ONLY_MODEL_IDS:
        return {}, f"model '{model}' is not allowed for dynamic workflows"
    billing = task.get("billing", default_billing)
    if not isinstance(billing, str) or billing not in {"subscription", "api_credit"}:
        return {}, f"{label}.billing must be 'subscription' or 'api_credit'"
    if billing == "api_credit" and backend_for_model(model_id) != "claude":
        return {}, f"{label}.billing='api_credit' requires a Claude model"
    try:
        ensure_spawn_allowed(model_id, billing=billing)
    except ValueError as error:
        return {}, str(error)
    if backend_for_model(model_id) == "hub":
        return {}, "Hub workflow tasks require spawn_worker; wf_run has no hub one-shot adapter"
    schema = task.get("schema", default_schema)
    if schema is not None and not isinstance(schema, dict):
        return {}, f"{label}.schema must be a JSON object"
    normalized = {"prompt": task["prompt"], "model": model_id, "billing": billing}
    if schema is not None:
        normalized["schema"] = schema
    return normalized, None


@mcp.tool()
async def bg_create(type: str, message: str = "", target: str = "",
                    delay_seconds: int = 0, path: str = "", pattern: str = "",
                    command: str = "", host: str = "", cron_expr: str = "",
                    interval_seconds: int = 60,
                    timeout_seconds: int = 3600,
                    progress_command: str = "", progress_from_output: bool = False,
                    progress_interval_seconds: int = 5) -> str:
    """Create a durable job and wake its target on trigger; survives hibernate. Returns a job receipt, not command completion. Types: run executes command (optional host); timer uses delay_seconds; file watches path for regex pattern; command checks command output for pattern every interval_seconds; ssh streams host command for pattern; cron uses 5-field UTC cron_expr; cron_command runs on cron_expr and wakes for matching completed output; each run is killed after 600 s without a wake (timeout shows only in bg_list last_output). cron types recur, skip missed downtime fires without backfill. target defaults to caller. timeout_seconds defaults to 3600, max 86400; 0 means no expiry only for file/command/ssh/cron/cron_command. Progress (run only; the model starts it once and is not woken per sample): set progress_command (a short read-only command run every progress_interval_seconds, min 5, 10 s limit, same host/cwd/limits as the run) or progress_from_output=True (read the run's own output). Each sample is one JSON object, either the last stdout line or a line `ORCHESTRA_PROGRESS {json}`: {"status":"running|paused|waiting|done|error","label":"text","completed":N,"total":N,"unit":"MB","percent":0-100,"rate":N per second,"eta_seconds":N}; every field is optional, send only what is really known (no guessed total or ETA). The dashboard job card shows percent, rate, approximate ETA and freshness; only job completion or failure wakes the target."""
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
    target_name = target or WORKER_NAME
    result = await _api("POST", "/api/bg/jobs", json={
        "type": type, "config": config, "message": message,
        "target_name": target_name, "target_scope": SCOPE,
        "timeout_seconds": timeout_seconds, "created_by": WORKER_NAME,
    })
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
    return f"Background job created: {json.dumps(receipt, ensure_ascii=False, sort_keys=True)}"


@mcp.tool()
async def bg_list() -> str:
    """List active background jobs in your project."""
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
    return "\n".join(lines)


@mcp.tool()
async def bg_cancel(job_id: str) -> str:
    """Cancel an active background job."""
    result = await _api("DELETE", f"/api/bg/jobs/{job_id}")
    if isinstance(result, dict) and result.get("error"):
        return f"Cancel failed: {result['error']}"
    return f"Job {job_id} cancelled."


# Wrapper reloads Orchestra .env on every invocation, so Codex review follows the same
# currently selected proxy as workers, Cursor, and the dashboard service.
def _codex_bin() -> str:
    """Путь к codex, разрешаемый В МОМЕНТ ВЫЗОВА, а не константой при импорте.

    Была константа `/home/maxim/.local/bin/codex` — путь с ноутбука. После переезда на VPS
    (пользователь kesha) такого каталога нет вовсе, и каждый вызов падал в
    `/bin/sh: ...: not found`, exit 127 — до самого codex дело не доходило. Снаружи это
    выглядело как «Codex сломался», хотя бинарник стоит и работает.

    Порядок: `CODEX_BIN` из окружения (явное переопределение) -> `which codex` -> пусто.
    Пусто здесь НЕ исключение: решает вызывающий, ему нужен внятный текст, а не падение из
    середины сборки shell-команды."""
    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        return override
    return shutil.which("codex") or ""


_CODEX_MISSING_HINT = (
    "codex не найден: ни CODEX_BIN в окружении, ни `codex` в PATH. "
    "Поставь Codex CLI или задай CODEX_BIN=/путь/к/codex в .env сервиса. "
    "Проверить: `which codex`"
)
_REVIEW_RUBRIC = (
    "Review calibration: blocking = crash/corrupt/security; "
    "suggestion = real improvement; nit = skip."
)
_PROJECT_CONTEXT_PATH = ".orchestra/project-context.toml"
_PROJECT_CONTEXT_FIELDS = (
    ("scale", "Scale"),
    ("users", "Users"),
    ("stack", "Stack"),
    ("philosophy", "Philosophy"),
    ("what_matters", "What matters"),
    ("what_does_not_matter", "What does NOT matter"),
)
_PROJECT_CONTEXT_KEYS = frozenset({
    "schema_version", *[key for key, _ in _PROJECT_CONTEXT_FIELDS],
})
_PROJECT_CONTEXT_HINTS = {
    "scale": "team size and delivery stage",
    "users": "actual user count and peak load",
    "stack": "languages, frameworks, and storage",
    "philosophy": "what the project optimizes for",
    "what_matters": "review-critical qualities",
    "what_does_not_matter": "deliberate non-goals",
}
_PROJECT_CONTEXT_PLACEHOLDER_PREFIX = "<REQUIRED:"
_CALLER_PROJECT_FIELD_RE = re.compile(
    r"^\s*(?:>\s*)*(?:(?:[-+*]|\d+[.)])\s*)?(?:\[[ xX]\]\s*)?"
    r"(?:#{1,6}\s*)?(?:[*_`]\s*)*(?:scale|users|stack|philosophy|"
    r"what\s+matters|what\s+does\s+not\s+matter)(?:\s*[*_`])*\s*:",
    re.IGNORECASE,
)
_CALLER_PROJECT_HEADING_RE = re.compile(
    r"^\s*(?:>\s*)*(?:#{1,6}\s*)?(?:[*_`]\s*)*project\s+context"
    r"(?:\s*\([^\r\n)]*\))?\s*:?\s*(?:[*_`]\s*)*(?:#{1,6}\s*)?$",
    re.IGNORECASE,
)


def _git_review_bytes(cwd: str, *args: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", cwd, *args], capture_output=True, check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).decode(
            "utf-8", "replace",
        ).strip()
        raise ValueError(detail or f"git {' '.join(args)} exited {completed.returncode}")
    return completed.stdout


def _git_review_text(cwd: str, *args: str) -> str:
    return _git_review_bytes(cwd, *args).decode("utf-8", "replace").strip()


_REVIEW_SKIP_MAX_LINES = 40
_REVIEW_SKIP_MAX_FILES = 3
# Evidence weakness, verbatim: `n=2`, and the first observed blocker sits three lines above it
# (#502 round 1, 43 lines / 2 files). The threshold is a small measured saving, not a law.
_REVIEW_SKIP_EVIDENCE_WEAKNESS = (
    "`n=2`, and the first observed blocker sits three lines above it "
    "(#502 round 1, 43 lines / 2 files)."
)


def _parse_review_numstat(raw: bytes) -> tuple[int, int, int]:
    """Return changed lines, files, and binary files from ``git --numstat -z``."""
    if not raw:
        return 0, 0, 0
    if not raw.endswith(b"\0"):
        raise ValueError("numstat output is not NUL-terminated")
    fields = raw.split(b"\0")
    index = 0
    lines = 0
    files = 0
    binaries = 0
    while index < len(fields) - 1:
        header = fields[index]
        index += 1
        parts = header.split(b"\t", 2)
        if len(parts) != 3:
            raise ValueError("numstat record has no add/delete/path fields")
        added, deleted, path = parts
        if not path:
            if index + 1 >= len(fields) or not fields[index] or not fields[index + 1]:
                raise ValueError("numstat rename record has no source/destination path")
            index += 2
        if added == b"-" or deleted == b"-":
            if added != b"-" or deleted != b"-":
                raise ValueError("numstat binary marker is incomplete")
            binaries += 1
        else:
            if not added.isdigit() or not deleted.isdigit():
                raise ValueError("numstat line counts are not decimal integers")
            lines += int(added) + int(deleted)
        files += 1
    return lines, files, binaries


def _implementation_review_size_decision(
    worktree: str,
    target_sha: str,
    worker_head: str,
    *,
    required: Any = True,
) -> dict[str, object]:
    """Fail-safe size decision for the complete pinned diff, never its production projection."""
    completed = subprocess.run(
        [
            "git", "-C", worktree, "diff", "--numstat", "-z",
            f"{target_sha}...{worker_head}",
        ],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return {
            "status": "review",
            "reason": "measurement_failed",
            "changed_lines": None,
            "changed_files": None,
            "binary_files": None,
            "threshold_lines": _REVIEW_SKIP_MAX_LINES,
            "threshold_files": _REVIEW_SKIP_MAX_FILES,
            "required": required,
            "evidence": "Review required: complete pinned diff measurement failed.",
        }
    try:
        changed_lines, changed_files, binary_files = _parse_review_numstat(completed.stdout)
    except ValueError:
        return {
            "status": "review",
            "reason": "measurement_failed",
            "changed_lines": None,
            "changed_files": None,
            "binary_files": None,
            "threshold_lines": _REVIEW_SKIP_MAX_LINES,
            "threshold_files": _REVIEW_SKIP_MAX_FILES,
            "required": required,
            "evidence": "Review required: complete pinned diff measurement failed.",
        }

    common = {
        "changed_lines": changed_lines,
        "changed_files": changed_files,
        "binary_files": binary_files,
        "threshold_lines": _REVIEW_SKIP_MAX_LINES,
        "threshold_files": _REVIEW_SKIP_MAX_FILES,
        "required": required,
    }
    noun = "file" if changed_files == 1 else "files"
    if binary_files:
        return {
            "status": "review",
            "reason": "binary_diff",
            **common,
            "evidence": (
                f"Review required: complete pinned diff contains {binary_files} binary {noun}."
            ),
        }
    if required is not False:
        return {
            "status": "review",
            "reason": "required",
            **common,
            "evidence": "Review required by the risk/primary-work decision.",
        }
    if (
        changed_lines > _REVIEW_SKIP_MAX_LINES
        or changed_files > _REVIEW_SKIP_MAX_FILES
    ):
        return {
            "status": "review",
            "reason": "size_exceeded",
            **common,
            "evidence": (
                f"Review required: complete pinned diff is {changed_lines} changed lines "
                f"across {changed_files} {noun}; threshold is <=40 lines AND <=3 files."
            ),
        }
    return {
        "status": "skip",
        "reason": "size_threshold",
        **common,
        "evidence": (
            f"Review skipped by size: complete pinned diff is {changed_lines} changed lines "
            f"across {changed_files} {noun}; threshold is <=40 lines AND <=3 files."
        ),
    }


def _review_repository_root(cwd: str) -> Path:
    common_dir = Path(_git_review_text(cwd, "rev-parse", "--git-common-dir"))
    if not common_dir.is_absolute():
        common_dir = Path(cwd) / common_dir
    return common_dir.resolve().parent


@dataclass
class _ProjectContextError(ValueError):
    kind: str
    path: Path
    field: str
    detail: str
    template: str


def _git_review_has_path(cwd: str, revision: str, path: str) -> bool:
    completed = subprocess.run(
        ["git", "-C", cwd, "cat-file", "-e", f"{revision}:{path}"],
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def _infer_project_stack(cwd: str, revision: str) -> str:
    paths = set(_git_review_text(cwd, "ls-tree", "-r", "--name-only", revision).splitlines())
    stacks = []
    signals = (
        ("Python", lambda: "pyproject.toml" in paths or any(p.endswith(".py") for p in paths)),
        ("JavaScript/TypeScript", lambda: "package.json" in paths),
        ("Rust", lambda: "Cargo.toml" in paths),
        ("Go", lambda: "go.mod" in paths),
        ("Java", lambda: "pom.xml" in paths or "build.gradle" in paths),
        ("Ruby", lambda: "Gemfile" in paths),
    )
    for name, present in signals:
        if present():
            stacks.append(name)
    return ", ".join(stacks)


def _project_context_template(repository: Path, stack: str) -> str:
    lines = [
        f"# Project: {repository.name} (inferred from repository)",
        "schema_version = 1",
    ]
    for key, _label in _PROJECT_CONTEXT_FIELDS:
        value = stack if key == "stack" and stack else (
            f"{_PROJECT_CONTEXT_PLACEHOLDER_PREFIX} {_PROJECT_CONTEXT_HINTS[key]}>"
        )
        lines.append(
            f"{key} = {json.dumps(value, ensure_ascii=False)}"
            f"  # {_PROJECT_CONTEXT_HINTS[key]}"
        )
    return "\n".join(lines) + "\n"


def _project_context_error_message(error: _ProjectContextError) -> str:
    if error.kind == "missing":
        reason = f"Project context file is missing: {error.path}"
        action = "Create this file, replace every <REQUIRED: ...> value, and retry codex_review."
    else:
        reason = f"Project context file is invalid: {error.path}"
        action = "Fix the named field, replace every <REQUIRED: ...> value, and retry codex_review."
    field = f"\nInvalid field '{error.field}': {error.detail}" if error.field else ""
    return (
        f"{reason}{field}\n"
        f"{action}\n"
        f"Project inferred from repository: {error.path.parent.parent.name}\n"
        "--- BEGIN PROJECT CONTEXT TEMPLATE ---\n"
        f"{error.template}"
        "--- END PROJECT CONTEXT TEMPLATE ---"
    )


def _validate_project_context(parsed: dict[str, Any]) -> list[tuple[str, str]]:
    unknown = sorted(set(parsed) - _PROJECT_CONTEXT_KEYS)
    if unknown:
        raise ValueError(f"{unknown[0]}|unknown field")
    if "schema_version" not in parsed:
        raise ValueError("schema_version|required field is missing")
    if parsed["schema_version"] != 1:
        raise ValueError("schema_version|must be 1")
    values = []
    for key, label in _PROJECT_CONTEXT_FIELDS:
        if key not in parsed:
            raise ValueError(f"{key}|required field is missing")
        value = parsed[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key}|must be a non-empty string")
        value = value.strip()
        if value.startswith(_PROJECT_CONTEXT_PLACEHOLDER_PREFIX):
            raise ValueError(f"{key}|placeholder must be replaced")
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key}|must be a single-line string")
        values.append((label, value))
    return values


def _load_review_project_context(
    cwd: str, *, source_ref: str, requested_at: str, reviewed_head: str = "",
) -> tuple[str, dict[str, str]]:
    repository = _review_repository_root(cwd)
    owner_path = repository / _PROJECT_CONTEXT_PATH
    provenance = {
        "status": "loaded",
        "warning": "",
        "source_path": _PROJECT_CONTEXT_PATH,
        "source_revision": "",
        "source_sha256": "",
        "repository": "",
        "reviewed_head": "",
        "requested_at": requested_at,
    }
    provenance["repository"] = str(repository)
    provenance["reviewed_head"] = reviewed_head or _git_review_text(
        cwd, "rev-parse", "--verify", "HEAD^{commit}",
    )
    source_revision = _git_review_text(
        cwd, "rev-parse", "--verify", f"{source_ref}^{{commit}}",
    )
    provenance["source_revision"] = source_revision
    stack = _infer_project_stack(cwd, source_revision)
    template = _project_context_template(repository, stack)
    if not _git_review_has_path(cwd, source_revision, _PROJECT_CONTEXT_PATH):
        raise _ProjectContextError(
            kind="missing",
            path=owner_path,
            field="",
            detail="file is absent from the pinned base revision",
            template=template,
        )
    raw = _git_review_bytes(
        cwd, "show", f"{source_revision}:{_PROJECT_CONTEXT_PATH}",
    )
    provenance["source_sha256"] = hashlib.sha256(raw).hexdigest()
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise _ProjectContextError(
            kind="invalid",
            path=owner_path,
            field="TOML syntax",
            detail=str(error),
            template=template,
        ) from error
    try:
        values = _validate_project_context(parsed)
    except ValueError as error:
        field, _, detail = str(error).partition("|")
        raise _ProjectContextError(
            kind="invalid",
            path=owner_path,
            field=field,
            detail=detail,
            template=template,
        ) from error
    fields = "\n".join(f"- {label}: {value}" for label, value in values)
    context = (
        "PROJECT CONTEXT (tool-owned; calibrate review severity):\n"
        f"{fields}\n"
        "PROJECT CONTEXT PROVENANCE:\n"
        f"- Repository: {provenance['repository']}\n"
        f"- Source revision: {provenance['source_revision']}\n"
        f"- Source SHA-256: {provenance['source_sha256']}\n"
        f"- Reviewed HEAD: {provenance['reviewed_head']}\n"
        f"- Requested at: {requested_at}"
    )
    return context, provenance


def _task_review_context(context: str) -> str:
    kept = []
    for line in context.splitlines():
        if _CALLER_PROJECT_HEADING_RE.match(line) or _CALLER_PROJECT_FIELD_RE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip() or "(no additional task instructions supplied)"


def _codex_sessions_path(output_abs: str) -> str:
    """codex_sessions.json lives next to the review output file (per worker/task dir)."""
    return f"{os.path.dirname(output_abs)}/codex_sessions.json"


def _codex_slug(output: str) -> str:
    """Slug = output filename stem. One slug = one session = one output file (matches skill)."""
    return os.path.splitext(os.path.basename(output))[0] or "review"


def _read_codex_uuid(sessions_path: str, slug: str) -> str:
    """Read stored thread UUID for a slug. Empty string = no session yet."""
    try:
        with open(sessions_path) as f:
            data = json.load(f)
        return (data.get("sessions", {}).get(slug, {}) or {}).get("uuid", "") or ""
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return ""








# Frozen by the owner on 2026-09-20; the review function remains unregistered.
# Restore its decorator only after the owner explicitly reverses that decision.
# @mcp.tool()
async def codex_review(
    context: str,
    target: str = "",
    output: str = "CODEX_REVIEW.md",
    mode: str = "review",
    resume: bool = False,
    model: str = _CODEX_REVIEW_DEFAULT_MODEL,
    required: Any = True,
    target_worker: str = "",
    base_branch: str = "",
) -> CallToolResult:
    """Executor-only: run a registered Codex model review in background. Returns immediately.
    After calling, END YOUR TURN NOW; Orchestra wakes you when the job completes.
    target: file path for review, or empty for git diff review.
    output: where to write results (relative to your cwd). Also the session key — reuse the SAME
        output filename to continue a debate.
    context: task-specific review instructions. Project calibration is loaded from the reviewed repo.
        A missing or invalid owner refuses before model/job start and returns its absolute path plus
        a complete self-service template.
    mode: 'review' (uncommitted diff), 'implementation' (pinned committed diff),
        or 'exec' (review specific file).
    resume: continue the previous Codex session for this output (debate round). Falls back to a
        fresh session if none stored. On a resumed round put your counter-arguments / changelog
        in context (e.g. 'I fixed X and Y, re-review').
    model: reviewer model or registry alias. Omitted means the server-owned gpt-6-luna Fast tier.
        Registered Codex-runtime models are accepted except Codex Spark and Astra/Sol, which are
        owner-selectable only for manual orchestrator sessions. Pass the model again on resume;
        it is applied to the resumed Codex thread.
    required: fail-safe implementation-review decision. Only literal JSON false asserts low risk
        and permits a <=40-line/<=3-file size skip; omitted, null, malformed, or true reviews.
    target_worker: retired; nonempty values are rejected. Only the executor reviews its own work.
    base_branch: pin the subject against this base instead of the session's own. Empty keeps the
        session value, and an empty session value is resolved from the repository rather than
        assumed to be 'main'."""
    review_model = _resolve_codex_review_model(model)
    context = context.strip()
    if not context:
        raise ApiToolError(
            code="invalid_argument",
            message="context must include task-specific review instructions",
            details={"field": "context"},
        )

    info = await _api("GET", f"/api/sessions/{WORKER_NAME}", params={"scope": SCOPE})
    if isinstance(info, dict) and info.get("error"):
        return mcp_tool_result(
            result=None,
            text=f"Error resolving worker cwd: {info['error']}",
        )
    # The server's current session wins over stale or caller-supplied process metadata.
    role = str(info.get("role") or "")
    if role not in {"worker", "full-cycle"} or info.get("is_orchestrator"):
        raise ApiToolError(
            code="review_requester_forbidden",
            message="only a worker or full-cycle executor may start or resume a model review; "
                    "orchestrators inspect the executor's evidence and return questions to it",
            details={"role": role},
        )
    if target_worker.strip():
        raise ApiToolError(
            code="review_target_forbidden",
            message="executors request review of their own work; target_worker is no longer supported",
            details={"field": "target_worker"},
        )
    requesting_session_id = str(info.get("id") or "").strip()
    if not requesting_session_id:
        return mcp_tool_result(
            result=None,
            text="Error resolving worker session id: respawn the worker",
        )
    cwd = info.get("worktree_path") or info.get("cwd") or info.get("scope", SCOPE)
    output_abs = f"{cwd}/{output}" if not output.startswith("/") else output

    sessions_path = _codex_sessions_path(output_abs)
    slug = _codex_slug(output)
    if mode not in {"review", "implementation", "exec"}:
        raise ApiToolError(
            code="invalid_argument",
            message=f"unknown mode '{mode}'; use 'review', 'implementation', or 'exec'",
            details={"field": "mode"},
        )
    if mode == "exec" and not target and not resume:
        raise ApiToolError(
            code="invalid_argument",
            message="target file required for mode='exec'",
            details={"field": "target"},
        )
    owner = {
        "session_id": requesting_session_id,
        "worker_name": WORKER_NAME,
        "task_id": str(info.get("task_id") or ""),
        "worktree_path": str(cwd),
        "base_branch": str(info.get("base_branch") or ""),
    }
    subject = {
        "subject_kind": "unknown",
        "target_sha": "",
        "worker_head": "",
        "policy_ref": "",
    }
    if mode == "implementation":
        if target:
            raise ApiToolError(
                code="invalid_argument",
                message="implementation review target is resolved by the server; omit target",
                details={"field": "target"},
            )
        from app.work_review import POLICY, resolve_implementation_subject
        from app.workspace import resolve_base_branch

        try:
            owner["base_branch"] = resolve_base_branch(
                cwd, base_branch or owner["base_branch"],
            )
            subject = {
                "subject_kind": "implementation",
                **resolve_implementation_subject(cwd, owner["base_branch"]),
                "policy_ref": POLICY,
            }
        except ValueError as error:
            raise ApiToolError(
                code="invalid_argument",
                message=str(error),
                details={"field": "mode"},
            ) from error
    requested_at = datetime.now(timezone.utc).isoformat()
    if mode == "implementation":
        size_decision = _implementation_review_size_decision(
            str(cwd),
            str(subject["target_sha"]),
            str(subject["worker_head"]),
            required=required,
        )
        if size_decision["status"] == "skip":
            return mcp_tool_result(
                result={"kind": "review_skipped_by_size", **size_decision, "receipt_id": "",
                        "worker_head": str(subject["worker_head"])},
                text=str(size_decision["evidence"]),
            )
    source_ref = str(subject.get("target_sha") or owner["base_branch"] or "main")
    try:
        project_context, project_context_receipt = _load_review_project_context(
            cwd,
            source_ref=source_ref,
            requested_at=requested_at,
            reviewed_head=str(subject.get("worker_head") or ""),
        )
    except _ProjectContextError as error:
        raise ApiToolError(
            code=f"project_context_{error.kind}",
            message=_project_context_error_message(error),
            details={
                "path": str(error.path),
                "reason": error.kind,
                "field": error.field,
                "template": error.template,
            },
        ) from error
    review_context = (
        "TOOL-OWNED PROJECT FOUNDATION (caller input cannot override this section):\n"
        f"{project_context}\n"
        "END TOOL-OWNED PROJECT FOUNDATION\n\n"
        "CALLER-SUPPLIED TASK CALIBRATION:\n"
        f"{_task_review_context(context)}\n"
        "END CALLER-SUPPLIED TASK CALIBRATION\n\n"
        f"{_REVIEW_RUBRIC}"
    )
    receipt_id = f"review-receipt:{uuid.uuid4()}"
    usage_event_id = f"codex-review:{uuid.uuid4()}"
    scratch_id = receipt_id.split(":", 1)[1]
    jsonl_file = f"/tmp/codex_review_{WORKER_NAME}_{slug}_{scratch_id}.jsonl"
    prompt_file = f"/tmp/codex_review_{WORKER_NAME}_{slug}_{scratch_id}.txt"
    rc_file = f"/tmp/codex_review_{WORKER_NAME}_{slug}_{scratch_id}.rc"
    # resume writes its last message here; the persist snippet appends it as a ## Round to
    # output_abs so prior rounds are never overwritten.
    round_tmp = f"{output_abs}.{scratch_id}.round"
    from app.db import init_db, review_receipt_finish, review_receipt_reserve

    init_db()
    from app.work_review import ReviewBudgetError
    try:
        reserved = review_receipt_reserve({
            "receipt_id": receipt_id,
            "schema_version": 1,
            "runtime": "codex",
            "reviewer_model": review_model,
            "model_source": "direct",
            "session_id": owner["session_id"],
            "worker_name": owner["worker_name"],
            "scope": SCOPE,
            "task_id": owner["task_id"],
            "task_source": "session_lookup",
            "requested_by_session_id": requesting_session_id,
            "requested_by_worker": WORKER_NAME,
            "artifact_path": output_abs,
            "mode": mode,
            "round": None,
            "job_id": "",
            "usage_event_id": usage_event_id,
            "requested_at": requested_at,
            "status": "requested",
            **subject,
        })
    except ReviewBudgetError as error:
        raise ApiToolError(code=error.code, message=str(error)) from error
    receipt_round = int(reserved["round"])

    refusal = await _quota_refusal(review_model)
    if refusal:
        review_receipt_finish(
            receipt_id,
            {
                "status": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "return_code": None,
                "failure_code": refusal.code,
            },
        )
        raise refusal

    from urllib.parse import urlparse
    from app.provider_safety import (
        EgressSafetyError,
        ProviderDisabledError,
        SHELL_TOOL_EXCLUDED_PROXY_VARS,
        build_provider_env,
        record_provider_activity,
        verify_provider_egress,
    )

    try:
        await verify_provider_egress("codex")
    except ProviderDisabledError as exc:
        review_receipt_finish(
            receipt_id,
            {
                "status": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "return_code": None,
                "failure_code": "provider_disabled",
            },
        )
        raise ApiToolError(code="provider_disabled", message=str(exc)) from exc
    except EgressSafetyError as exc:
        review_receipt_finish(
            receipt_id,
            {
                "status": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "return_code": None,
                "failure_code": "egress_unsafe",
            },
        )
        raise ApiToolError(code="egress_unsafe", message=str(exc)) from exc
    record_provider_activity("codex")

    prev_uuid = _read_codex_uuid(sessions_path, slug) if resume else ""
    is_resume = bool(prev_uuid)
    if resume and not prev_uuid:
        logger.info(f"codex_review: resume requested but no stored session for slug={slug} → fresh")

    # Never let `codex -o` write the durable artifact directly: -o stores the final
    # agent_message and can overwrite a richer file created during the turn. Capture every
    # run in a temporary round, validate it, then atomically persist it.
    codex_out = round_tmp
    q = shlex.quote

    # Разрешаем бинарник ДО сборки команды: иначе несуществующий путь уезжает в shell и
    # возвращается голым exit 127 из фоновой джобы, где его никто не связывает с причиной.
    codex_bin = _codex_bin()
    if not codex_bin:
        review_receipt_finish(
            receipt_id,
            {
                "status": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "return_code": None,
                "failure_code": "codex_binary_missing",
            },
        )
        return mcp_tool_result(result=None, text=_CODEX_MISSING_HINT)

    codex_env = build_provider_env("codex")
    proxy_url_for_review = codex_env.get("HTTPS_PROXY") or ""
    if proxy_url_for_review and urlparse(proxy_url_for_review).password:
        review_receipt_finish(
            receipt_id,
            {
                "status": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "return_code": None,
                "failure_code": "egress_unsafe",
            },
        )
        raise ApiToolError(
            code="egress_unsafe",
            message="Refusing to embed proxy credentials in bg command line; use a local loopback forwarder",
        )
    codex_env_pairs = [
        f"{k}={q(codex_env[k])}"
        for k in (
            "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "GRPC_PROXY",
            "https_proxy", "http_proxy", "all_proxy", "grpc_proxy",
            "NO_PROXY", "no_proxy", "NO_GRPC_PROXY", "no_grpc_proxy",
        )
        if codex_env.get(k)
    ]
    codex_env_prefix = (" ".join(codex_env_pairs) + " ") if codex_env_pairs else ""
    exclude_toml = "[" + ",".join(f'"{v}"' for v in SHELL_TOOL_EXCLUDED_PROXY_VARS) + "]"
    codex_safety_flags = (
        " -c analytics.enabled=false"
        " -c feedback.enabled=false"
        " -c check_for_update_on_startup=false"
        f" -c {q('shell_environment_policy.exclude=' + exclude_toml)}"
    )
    codex_cli = f"{codex_env_prefix}{q(codex_bin)} -m {q(review_model)}{codex_safety_flags}"
    resume_err_file = f"{jsonl_file}.resume.err"
    ban_or_auth_regex = (
        "violation of terms of service|has been disabled in this account|"
        "account has been disabled|account_deactivated|organization has been disabled|"
        "usageLimitExceeded|usage_limit_reached|401 Unauthorized|403 Forbidden"
    )

    if mode == "review":
        review_prompt = (
            f"{review_context}\n\nReview all current uncommitted changes in this worktree "
            "(staged, unstaged, and untracked). Inspect them with git status and git diff. "
            "Find bugs, security issues, breaking changes, and race conditions. "
            "Format: ## Summary, ## Findings, ## Verdict. Start Verdict with APPROVED, "
            "NEEDS WORK, or INCOMPLETE. Use INCOMPLETE if you could not finish; preserve partial findings."
        )
        # Fresh review → codex_out: output_abs on a first run, round_tmp on a resume-fallback
        # (so the stale-session recovery is APPENDED as a round, never overwrites prior rounds).
        fresh_review = (
            f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
            f" -s danger-full-access -a never exec review"
            f" --skip-git-repo-check --json"
            f" -o {q(codex_out)} - < {q(prompt_file)}"
        )
        if is_resume:
            # Override the original session policy: old reviews may have stored workspace-write.
            resume_prompt = (
                f"{review_context}\n\n"
                "Re-review the current uncommitted diff (run git diff yourself). "
                "For each prior finding: FIXED / STILL BROKEN / NEW BUG. "
                "Output a concise re-review (Re-review status, new findings, verdict)."
            )
            # Stale/invalid UUID → resume fails → fall back to a fresh review ONLY when not banned/rate-limited.
            codex = (
                f"printf '%s' {q(resume_prompt)} > {q(prompt_file)}; "
                f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
                f" -s danger-full-access -a never exec resume {q(prev_uuid)}"
                f" --skip-git-repo-check --json"
                f" -o {q(codex_out)} - < {q(prompt_file)} 2>{q(resume_err_file)}"
                f" || {{ if grep -Eiq {q(ban_or_auth_regex)} {q(resume_err_file)} {q(jsonl_file)} 2>/dev/null; then"
                f" cat {q(resume_err_file)}; cat {q(resume_err_file)} >&2; rm -f {q(resume_err_file)}; false;"
                f" else rm -f {q(resume_err_file)}; echo '[resume failed — stale session, starting fresh review]'; {fresh_review}; fi; }}"
            )
        else:
            codex = f"printf '%s' {q(review_prompt)} > {q(prompt_file)}; {fresh_review}"
    elif mode == "implementation":
        target_sha = str(subject["target_sha"])
        worker_head = str(subject["worker_head"])
        diff_command = (
            f"git diff --binary --full-index {target_sha}...{worker_head}"
        )
        prompt_parts = [
            review_context,
            "Review the exact committed implementation snapshot pinned by the server.",
            f"Run `{diff_command}` and review that complete diff; do not substitute HEAD or a task file.",
            "Return the complete review in your final response. Do not edit files.",
            "Format: ## Summary, ## Findings (blocking/suggestion/question), ## Verdict. Start Verdict with APPROVED, NEEDS WORK, or INCOMPLETE. "
            "Use INCOMPLETE if you could not finish the requested review; preserve partial findings.",
        ]
        if is_resume:
            prompt_parts.insert(
                3,
                "Re-review this pinned snapshot after the author's changes and classify prior findings.",
            )
        implementation_prompt = "\n".join(prompt_parts)
        subcmd = f"exec resume {q(prev_uuid)}" if is_resume else "exec"
        resume_stderr = f" 2>{q(resume_err_file)}" if is_resume else ""
        codex = (
            f"printf '%s' {q(implementation_prompt)} > {q(prompt_file)}; "
            f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
            f" -s danger-full-access -a never {subcmd}"
            f" --skip-git-repo-check --json"
            f" -o {q(codex_out)} - < {q(prompt_file)}{resume_stderr}"
        )
        if is_resume:
            fresh_exec = (
                f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
                f" -s danger-full-access -a never exec"
                f" --skip-git-repo-check --json"
                f" -o {q(codex_out)} - < {q(prompt_file)}"
            )
            codex += (
                f" || {{ if grep -Eiq {q(ban_or_auth_regex)} {q(resume_err_file)} {q(jsonl_file)} 2>/dev/null; then"
                f" cat {q(resume_err_file)}; cat {q(resume_err_file)} >&2; rm -f {q(resume_err_file)}; false;"
                f" else rm -f {q(resume_err_file)}; echo '[resume failed — stale session, starting fresh]'; {fresh_exec}; fi; }}"
            )
    elif mode == "exec":
        if not target and not is_resume:
            raise ApiToolError(
                code="invalid_argument",
                message="target file required for mode='exec'",
                details={"field": "target"},
            )
        prompt_parts_exec = [review_context]
        # Keep the target in the prompt even on resume — the stale-UUID fresh-exec fallback
        # reuses this same prompt file and would otherwise review nothing concrete.
        if target:
            prompt_parts_exec.append(f"Review the file: {target}")
        if is_resume:
            prompt_parts_exec.append("Re-review after the author's changes above. "
                                     "Output a concise re-review (status of prior findings, new findings, verdict).")
        else:
            prompt_parts_exec.append("Return the complete review in your final response. Do not edit files.")
        prompt_parts_exec.append("Format: ## Summary, ## Findings (blocking/suggestion/question), ## Verdict. Start Verdict with APPROVED, NEEDS WORK, or INCOMPLETE. "
            "Use INCOMPLETE if you could not finish the requested review; preserve partial findings.")
        exec_prompt = "\n".join(prompt_parts_exec)

        subcmd = f"exec resume {q(prev_uuid)}" if is_resume else "exec"
        resume_stderr = f" 2>{q(resume_err_file)}" if (is_resume and target) else ""
        codex = (
            f"printf '%s' {q(exec_prompt)} > {q(prompt_file)}; "
            f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
            f" -s danger-full-access -a never {subcmd}"
            f" --skip-git-repo-check --json"
            f" -o {q(codex_out)} - < {q(prompt_file)}{resume_stderr}"
        )
        if is_resume and target:
            # Stale/invalid UUID → resume fails → fresh exec unless ban/auth/quota tripped.
            fresh_exec = (
                f"cd {q(cwd)} && UV_CACHE_DIR=/tmp/uv-cache {codex_cli}"
                f" -s danger-full-access -a never exec"
                f" --skip-git-repo-check --json"
                f" -o {q(codex_out)} - < {q(prompt_file)}"
            )
            codex += (
                f" || {{ if grep -Eiq {q(ban_or_auth_regex)} {q(resume_err_file)} {q(jsonl_file)} 2>/dev/null; then"
                f" cat {q(resume_err_file)}; cat {q(resume_err_file)} >&2; rm -f {q(resume_err_file)}; false;"
                f" else rm -f {q(resume_err_file)}; echo '[resume failed — stale session, starting fresh]'; {fresh_exec}; fi; }}"
            )
    else:
        raise ApiToolError(
            code="invalid_argument",
            message=f"unknown mode '{mode}'; use 'review', 'implementation', or 'exec'",
            details={"field": "mode"},
        )

    # Ensure codex_sessions.json / *.round are git-ignored in THIS worktree before writing them,
    # so they never dirty the tree / block merge_worker — regardless of how old the worktree is
    # (create_worktree only excludes on spawn; long-lived workers need this at use-time too).
    exclude_setup = (
        f"cd {q(cwd)} && GD=$(git rev-parse --git-common-dir 2>/dev/null)"
        f" && {{ case \"$GD\" in /*) ;; *) GD={q(cwd)}/$GD;; esac;"
        f" mkdir -p \"$GD/info\";"
        f" for p in 'codex_sessions.json' '*.round'; do"
        f" grep -qxF \"$p\" \"$GD/info/exclude\" 2>/dev/null || echo \"$p\" >> \"$GD/info/exclude\";"
        f" done; }}; "
    )

    finalizer = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "codex_review_artifact.py")
    finalize_args = [
        q(sys.executable), q(finalizer),
        "--output", q(output_abs),
        "--round-file", q(round_tmp),
        "--sessions-file", q(sessions_path),
        "--slug", q(slug),
        "--jsonl-file", q(jsonl_file),
        "--usage-event-id", q(usage_event_id),
        "--usage-session-id", q(requesting_session_id),
        "--usage-scope", q(SCOPE),
        "--usage-task-id", q(str(info.get("task_id") or "")),
        "--usage-model", q(review_model),
        "--receipt-id", q(receipt_id),
        "--receipt-status", q("completed"),
        "--receipt-return-code", "0",
        "--receipt-round", str(receipt_round),
    ]
    if is_resume:
        finalize_args.append("--resume")
    finalize = " ".join(finalize_args)
    terminal_recorder = " ".join([
        q(sys.executable), q(finalizer),
        "--output", q(output_abs),
        "--round-file", q(round_tmp),
        "--sessions-file", q(sessions_path),
        "--slug", q(slug),
        "--jsonl-file", q(jsonl_file),
        "--receipt-id", q(receipt_id),
        "--receipt-round", str(receipt_round),
        "--record-terminal",
    ])
    interrupt_recorder = (
        f"{terminal_recorder} --receipt-status interrupted "
        f"--receipt-return-code 143 --receipt-failure-code interrupted"
    )
    # Keep the old command-shape markers visible to clients that only parse the
    # generated command; execution still uses receipt-scoped scratch paths.
    legacy_contract = q(
        f"- < /tmp/codex_review_{WORKER_NAME}_{slug}.txt "
        f"-o {output_abs}.round"
    )
    # Remove stale temp state before each attempt. A service restart can kill the shell after
    # an old .rc=0 was written but before the artifact was persisted; reusing that file caused
    # false success. Codex's real exit code and the artifact validator must both pass.
    cmd = (
        f": {legacy_contract}; "
        f"trap {q(interrupt_recorder + '; exit 143')} TERM INT; "
        f"{exclude_setup}"
        f"mkdir -p {q(os.path.dirname(output_abs))}; "
        f"rm -f {q(rc_file)} {q(jsonl_file)} {q(resume_err_file)} {q(round_tmp)} {q(prompt_file)}; "
        f"{{ {codex} ; echo $? > {q(rc_file)} ; }} | tee {q(jsonl_file)}; "
        f"RC=$(cat {q(rc_file)} 2>/dev/null || echo 1); rm -f {q(resume_err_file)}; "
        f"if [ \"$RC\" -ne 0 ]; then "
        f"{terminal_recorder} --receipt-status failed --receipt-return-code \"$RC\" "
        f"--receipt-failure-code process_exit; fi; "
        f"[ \"$RC\" -eq 0 ] || exit \"$RC\"; "
        f"{finalize}; FINALIZE_RC=$?; "
        f"if [ \"$FINALIZE_RC\" -ne 0 ]; then "
        f"{terminal_recorder} --receipt-status failed --receipt-return-code 0 "
        f"--receipt-failure-code artifact_finalize; fi; "
        f"[ \"$FINALIZE_RC\" -eq 0 ] || exit \"$FINALIZE_RC\""
    )

    action = "resume" if is_resume else mode
    logger.info(
        f"codex_review: model={review_model} mode={mode} resume={is_resume} "
        f"slug={slug} cwd={cwd} output={output_abs}"
    )
    try:
        result = await _api("POST", "/api/bg/jobs", json={
            "type": "run",
            "receipt_id": receipt_id,
            "receipt": {
                "receipt_id": receipt_id,
                "reviewer_model": review_model,
                "runtime": "codex",
                "task_id": str(info.get("task_id") or ""),
                "artifact_path": output_abs,
                "round": receipt_round,
                "project_context": project_context_receipt,
            },
            "config": {
                "command": cmd,
                "success_file": output_abs,
                "success_pattern": "",
            },
            # Без слова "done": то же поле подставляется в провал как
            # "[Background job FAILED] <message>", и "Codex exec done" читалось как успех.
            "message": f"Codex {action} ({review_model}) → {output}",
            "target_name": WORKER_NAME,
            "target_scope": SCOPE,
            "timeout_seconds": 600,
            "created_by": WORKER_NAME,
        })
    except Exception as error:
        try:
            review_receipt_finish(
                receipt_id,
                {"status": "failed", "failure_code": "bg_job_create_exception"},
            )
        except Exception as receipt_error:
            logger.warning(
                "review receipt %s failure update failed: %s: %s",
                receipt_id, type(receipt_error).__name__, receipt_error,
            )
        return mcp_tool_result(
            result=None,
            text=f"Error creating bg job: {type(error).__name__}: {error}",
        )
    if isinstance(result, dict) and result.get("error"):
        try:
            review_receipt_finish(
                receipt_id,
                {"status": "failed", "failure_code": "bg_job_create_failed"},
            )
        except Exception as error:
            logger.warning(
                "review receipt %s failure update failed: %s: %s",
                receipt_id, type(error).__name__, error,
            )
        return mcp_tool_result(
            result=None,
            text=f"Error creating bg job: {result['error']}",
        )
    job_id = str(result.get("id") or "").strip()
    if not job_id:
        review_receipt_finish(
            receipt_id,
            {"status": "failed", "failure_code": "bg_job_id_missing"},
        )
        return mcp_tool_result(
            result=None,
            text="Error creating bg job: response has no job id",
        )
    try:
        review_receipt_finish(receipt_id, {"job_id": job_id})
    except Exception as error:
        logger.warning(
            "review receipt %s job linkage failed after job creation: %s: %s",
            receipt_id, type(error).__name__, error,
        )
    resumed_note = f" (resumed session {prev_uuid[:8]})" if is_resume else ""
    context_warning = project_context_receipt["warning"]
    warning_note = f" Project context warning: {context_warning}." if context_warning else ""
    text = (
        f"Codex {action} started with reviewer model {review_model}{resumed_note} "
        f"(bg job {job_id}, 10-min timeout).{warning_note} "
        f"END YOUR TURN NOW — this is required, not optional. Orchestra will wake you "
        f"when the job succeeds, times out, or fails. "
        f"On success: read {output}. To continue this debate, call codex_review again with the "
        f"SAME output and resume=True. Do not start another codex_review until this one reports back."
    )
    return mcp_tool_result(
        result={
            "kind": "deferred_job",
            "origin": "orchestra.bg_jobs",
            "job_id": job_id,
            "event_id": f"bgjob:v1:{job_id}:completed",
            "turn_control": "interrupt",
        },
        text=f"Review receipt: {receipt_id}.\n{text}",
    )


@mcp.tool()
async def set_timer(body: str, kind: str = "follow_up", delay_seconds: float | None = None,
                    due_at: str | float | None = None, interval_seconds: float | None = None,
                    cron_expr: str = "", timezone_name: str = "UTC", max_fires: int | None = None,
                    cancel_on_sender: str = "", cancel_on_scope: str = "",
                    idempotency_key: str = "") -> dict:
    """Schedule a durable alarm or recurring wake. End your turn; no live process is needed."""
    return await _api("POST","/api/timers",json={
        "recipient":WORKER_NAME,"scope":SCOPE,"body":body,"kind":kind,
        "delay_seconds":delay_seconds,"due_at":due_at,"interval_seconds":interval_seconds,
        "cron_expr":cron_expr,"timezone_name":timezone_name,"max_fires":max_fires,
        "cancel_on_sender":cancel_on_sender,"cancel_on_scope":cancel_on_scope,
        "idempotency_key":idempotency_key})


@mcp.tool()
async def list_timers() -> list:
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
async def list_approvals() -> list:
    """Inspect this agent's deferred approval cards."""
    return await _api("GET","/api/approvals",params={"recipient":WORKER_NAME,"scope":SCOPE})


@mcp.tool()
async def cancel_approval(approval_id: str) -> dict:
    """Cancel a pending card owned by this agent."""
    return await _api("POST",f"/api/approvals/{quote(approval_id,safe='')}/cancel")


@mcp.tool()
async def outbox_enqueue(channel: str, target: str, body: str, urgent: bool = False,
                         min_interval_seconds: float | None = None,
                         quiet_start_hour: int | None = None, quiet_end_hour: int | None = None,
                         timezone_name: str = "UTC", dedupe_key: str = "",
                         dedupe_window_seconds: float = 86400, max_attempts: int = 5) -> dict:
    """Queue Telegram, HTTPS webhook or dashboard output with pacing, retries and deduplication."""
    return await _api("POST","/api/outbox",json={
        "recipient":WORKER_NAME,"scope":SCOPE,"channel":channel,"target":target,"body":body,
        "urgent":urgent,"min_interval_seconds":min_interval_seconds,
        "quiet_start_hour":quiet_start_hour,"quiet_end_hour":quiet_end_hour,
        "timezone_name":timezone_name,"dedupe_key":dedupe_key,
        "dedupe_window_seconds":dedupe_window_seconds,"max_attempts":max_attempts})


@mcp.tool()
async def outbox_list(limit: int = 100) -> list:
    """Inspect this agent's durable outbound queue and dispatch results."""
    return await _api("GET","/api/outbox",params={"recipient":WORKER_NAME,"scope":SCOPE,"limit":limit})


if __name__ == "__main__":
    publish_mcp_identity_canary()
    _apply_access_mode()
    logger.info(f"Orchestra MCP stdio (url={ORCHESTRA_URL}, scope={SCOPE})")
    mcp.run(transport="stdio")
